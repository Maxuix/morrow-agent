"""Thin terminal interface using prompt-toolkit input and Rich output."""

from __future__ import annotations

import asyncio
import inspect
from collections import deque
from dataclasses import dataclass, replace

from prompt_toolkit import PromptSession
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.patch_stdout import patch_stdout
from rich.console import Console
from rich.text import Text

from morrow.application.command_catalog import classify_runtime_slash_input, short_id
from morrow.application.command_types import TaskMutationCommandRequest
from morrow.application.commands import RecoveryCommandRequest
from morrow.application.orchestrator import DispatchResult
from morrow.core.capabilities import CommandToolFact
from morrow.core.learning import LearningReviewStatus
from morrow.core.learning_payloads import ProjectKnowledgeCandidatePayload
from morrow.core.models import (
    AgentEvent,
    AgentStopCode,
    ModelErrorCode,
    ToolApprovalDecision,
    ToolApprovalRequest,
    provider_error_message,
)
from morrow.core.permissions import UNCONFINED_HOST_APPROVAL_LANGUAGE
from morrow.core.runtime_control import RuntimeControlError, RuntimeControlErrorCode

_MODEL_WAIT_MESSAGE = "正在连接模型并等待首个响应…（Ctrl+C 取消）"
_MODEL_CONTINUE_MESSAGE = "正在等待模型继续响应…（Ctrl+C 取消）"
_MODEL_RETRY_MESSAGE = "模型暂时不可用，正在重试…（Ctrl+C 取消）"
_STEERED_MESSAGE = "已接收运行中指引，正在开始新的 Turn。"
_RUNTIME_PROMPT_MESSAGE = "运行中 · Enter 纠偏 · Alt+Enter 追加 · Ctrl+C 取消 > "
_RUNTIME_INTERRUPT = "__morrow_runtime_interrupt__"
_RUNTIME_EOF = "__morrow_runtime_eof__"
_CTRL_C_SCOPE_HINT = (
    "停止优先：运行中 Ctrl+C 取消当前任务；输入 /help 看常用命令，/help all 看完整参数。"
)
_IDLE_KEYS_HINT = "空闲：Enter 发送（/help 看命令）· Ctrl+C 清空当前行 · Ctrl+D 或 /exit 退出"
_APPROVAL_KEYS_HINT = "审批按键：y 允许 · Enter 拒绝并继续 · Ctrl+C 拒绝并中断回合"
_STOP_HINTS = {
    "provider_auth": "请检查 API Key 或重新配置 Provider。",
    "provider_network": "请检查网络后重试。",
    "provider_rate_limit": "请稍后重试。",
    "provider_timeout": "可按 Ctrl+C 取消后重试。",
    "run_timeout": "任务超过总运行时间。",
}

_APPROVAL_REASON_LABELS = {
    "full_access_host_approval_required": "未隔离的 Full Access Host 进程",
    "computer_action_approval_required": "本次桌面动作（独立窗口授权）",
    "host_process_approval_required": "非沙箱 Host 进程",
    "workspace_write_approval_required": "工作区写入",
    "configuration_approval_required": "配置写入",
    "mutation_approval_required": "大范围或高影响修改",
    "network_approval_required": "访问网络",
    "loopback_approval_required": "访问本机网络服务",
    "destructive_approval_required": "破坏性操作",
    "git_write_approval_required": "Git 写入",
    "external_effect_approval_required": "外部副作用",
    "mcp_review_required": "已审查 MCP 风险",
    "skill_script_approval_required": "Skill 脚本执行",
}


@dataclass(frozen=True)
class PendingRuntimeInput:
    """In-memory draft preserved for user confirmation; never written to logs or diagnostics."""

    text: str
    mode: str | None = None
    committed: bool = True


def _format_unsent_notice(mode: str | None) -> str:
    if mode == "follow_up":
        mode_hint = "（原模式：追加 Alt+Enter）"
    elif mode == "steer":
        mode_hint = "（原模式：纠偏 Enter）"
    else:
        mode_hint = ""
    return f"上轮已结束，这条输入尚未发送{mode_hint}，已带回下一提示供编辑确认。"


def _stash_pending_runtime_input(terminal, pending: PendingRuntimeInput) -> None:
    stash = getattr(terminal, "stash_pending_runtime_input", None)
    if callable(stash):
        stash(pending)
        return
    try:
        queue = getattr(terminal, "_pending_runtime_inputs", None)
        if not isinstance(queue, deque):
            queue = deque()
            existing = getattr(terminal, "pending_runtime_input", None)
            if isinstance(existing, PendingRuntimeInput):
                queue.append(existing)
            terminal._pending_runtime_inputs = queue
        queue.append(pending)
        terminal.pending_runtime_input = queue[0]
    except AttributeError:
        pass


def _consume_pending_runtime_input(terminal) -> PendingRuntimeInput | None:
    consume = getattr(terminal, "consume_pending_runtime_input", None)
    if callable(consume):
        return consume()
    queue = getattr(terminal, "_pending_runtime_inputs", None)
    if isinstance(queue, deque) and queue:
        pending = queue.popleft()
        try:
            terminal.pending_runtime_input = queue[0] if queue else None
        except AttributeError:
            pass
        return pending
    pending = getattr(terminal, "pending_runtime_input", None)
    if pending is not None:
        try:
            terminal.pending_runtime_input = None
        except AttributeError:
            pass
    return pending


def _rescue_uncommitted_draft(terminal, prompt_session) -> None:
    if (
        not callable(getattr(terminal, "stash_pending_runtime_input", None))
        and getattr(terminal, "pending_runtime_input", None) is not None
    ):
        return
    buffer = getattr(prompt_session, "default_buffer", None)
    text = getattr(buffer, "text", None)
    if not isinstance(text, str) or not text.strip():
        return
    _stash_pending_runtime_input(
        terminal,
        PendingRuntimeInput(text=text, mode=None, committed=False),
    )
    reset = getattr(buffer, "reset", None)
    if callable(reset):
        try:
            reset()
        except Exception:
            pass
    terminal.console.print(
        "本轮已结束，已保留未提交编辑到下一提示（未排队）。",
        markup=False,
    )


def _cleanup_runtime_prompt_output(terminal, prompt_session) -> None:
    output = getattr(prompt_session, "output", None)
    flush = getattr(output, "flush", None)
    if callable(flush):
        try:
            flush()
        except Exception:
            pass
    if getattr(terminal, "_text_open", False):
        terminal.console.print()
        try:
            terminal._text_open = False
        except AttributeError:
            pass


class Terminal:
    def __init__(self, console: Console | None = None) -> None:
        self.console = console or Console()
        self._text_open = False
        self._tool_activity = False
        self._runtime_input_task: asyncio.Task | None = None
        self._runtime_input_allowed = asyncio.Event()
        self._runtime_input_allowed.set()
        self._pending_runtime_inputs: deque[PendingRuntimeInput] = deque()

    @property
    def pending_runtime_input(self) -> PendingRuntimeInput | None:
        return self._pending_runtime_inputs[0] if self._pending_runtime_inputs else None

    @pending_runtime_input.setter
    def pending_runtime_input(self, value: PendingRuntimeInput | None) -> None:
        self._pending_runtime_inputs.clear()
        if value is not None:
            self._pending_runtime_inputs.append(value)

    def stash_pending_runtime_input(self, pending: PendingRuntimeInput) -> None:
        self._pending_runtime_inputs.append(pending)

    def consume_pending_runtime_input(self) -> PendingRuntimeInput | None:
        if not self._pending_runtime_inputs:
            return None
        return self._pending_runtime_inputs.popleft()

    def show_event(self, event) -> None:
        if event.type == "turn.started":
            self._text_open = False
            self._tool_activity = False
            self.console.print(_MODEL_WAIT_MESSAGE)
        elif event.type == "status.changed" and event.payload.get("status") == "retrying":
            if self._text_open:
                self.console.print()
            self.console.print(_MODEL_RETRY_MESSAGE)
            self._text_open = False
        elif event.type == "status.changed" and event.payload.get("status") == "steered":
            if self._text_open:
                self.console.print()
            self.console.print(_STEERED_MESSAGE)
            self._text_open = False
        elif event.type == "status.changed" and event.payload.get("status") == "response_reset":
            if self._text_open:
                self.console.print()
            self.console.print("模型已修订响应，以接下来的内容为准。")
            self._text_open = False
        elif event.type == "text.delta":
            self.console.print(event.payload.get("text", ""), end="", markup=False)
            self._text_open = True
        elif event.type == "tool.status" and event.payload.get("status") == "running":
            if self._text_open:
                self.console.print()
            ordinal = event.payload.get("ordinal", "?")
            total = event.payload.get("total", "?")
            name = str(event.payload.get("name", "tool"))[:64]
            self.console.print(f"↳ 工具步骤 {ordinal}/{total}：{name}", markup=False)
            self._text_open = False
            self._tool_activity = True
        elif event.type == "tool.status":
            ordinal = event.payload.get("ordinal")
            total = event.payload.get("total")
            if ordinal == total and event.payload.get("status") in {
                "succeeded",
                "failed",
                "cancelled",
                "skipped",
            }:
                if self._text_open:
                    self.console.print()
                self.console.print(_MODEL_CONTINUE_MESSAGE)
                self._text_open = False
        elif event.type == "error":
            if self._text_open:
                self.console.print()
            message = str(event.payload.get("message") or "模型调用失败")
            hint = _STOP_HINTS.get(str(event.payload.get("stop_code") or ""))
            rendered = f"错误：{message}" if not hint else f"错误：{message} {hint}"
            self.console.print(Text.assemble("\n", (rendered, "red")))
            self._text_open = False
        elif event.type == "turn.completed":
            if self._text_open:
                self.console.print()
            if (
                event.payload.get("finish_reason") == "interrupted"
                and event.payload.get("stop_code") == AgentStopCode.PROVIDER_TOOL_REPLAY.value
            ):
                message = provider_error_message(ModelErrorCode.TOOL_REPLAY_UNAVAILABLE)
                self.console.print(message, markup=False)
            elif (
                event.payload.get("finish_reason") == "interrupted"
                and event.payload.get("stop_code") == "model_output_limit"
                and (message := event.payload.get("message"))
            ):
                self.console.print(message, markup=False)
            self._text_open = False
            self._tool_activity = False

    def show_run_summary(self, session) -> None:
        """Render one bounded fact summary without exposing Diff or tool payloads."""

        metrics = getattr(session, "latest_metrics", None)
        facts = getattr(session, "latest_tool_facts", ())
        if metrics is None:
            return

        validation = {
            "not_run": "未运行",
            "passed": "通过",
            "failed": "失败",
            "timeout": "超时",
            "cancelled": "取消",
        }.get(metrics.validation_outcome, "未知")
        markers: list[str] = []
        command_facts = tuple(
            fact for fact in facts if isinstance(fact, CommandToolFact) and not fact.historical
        )
        successful_commands = sum(
            fact.status == "exited" and fact.exit_code == 0 for fact in command_facts
        )
        failed_commands = len(command_facts) - successful_commands
        if any(fact.output_truncated for fact in command_facts):
            markers.append("输出截断")
        if any(fact.redaction_count for fact in command_facts):
            markers.append("输出脱敏")
        suffix = f"；{'、'.join(markers)}" if markers else ""
        line = (
            f"事实摘要：工具 {metrics.tool_calls} 次，成功工具 {metrics.successful_tool_calls}，"
            f"失败工具 {metrics.failed_tool_calls}，成功命令 {successful_commands}，"
            f"失败命令 {failed_commands}，修改 {metrics.changed_file_count} 个文件，"
            f"验证 {validation}{suffix}"
        )
        self.console.print(line[:200], markup=False)

    async def prompt(
        self,
        session: PromptSession,
        message: str = "你 > ",
        *,
        default: str | None = None,
    ) -> str:
        if default is not None:
            prompt_async = getattr(session, "prompt_async", None)
            if callable(prompt_async) and "default" in inspect.signature(prompt_async).parameters:
                return await session.prompt_async(message, default=default)
        return await session.prompt_async(message)

    async def prompt_runtime_control(
        self, session: PromptSession, message: str = _RUNTIME_PROMPT_MESSAGE
    ) -> tuple[str, str]:
        """Pi mapping: Enter steers; Alt+Enter queues a follow-up."""

        mode = "steer"
        bindings = KeyBindings()

        @bindings.add("escape", "enter")
        def follow_up(event) -> None:
            nonlocal mode
            mode = "follow_up"
            event.current_buffer.validate_and_handle()

        task = asyncio.current_task()
        self._runtime_input_task = task
        try:
            await self._runtime_input_allowed.wait()
            text = await session.prompt_async(message, key_bindings=bindings)
            return mode, text
        finally:
            if self._runtime_input_task is task:
                self._runtime_input_task = None

    async def suspend_runtime_input(self) -> None:
        """Stop runtime input and wait until it has released the PromptSession."""

        self._runtime_input_allowed.clear()
        task = self._runtime_input_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def resume_runtime_input(self) -> None:
        self._runtime_input_allowed.set()

    async def wait_runtime_input_allowed(self) -> None:
        await self._runtime_input_allowed.wait()

    def cancel_runtime_input(self) -> None:
        task = self._runtime_input_task
        if task is not None and not task.done():
            task.cancel()


class TerminalApprovalPort:
    """Terminal-only adapter for the generic Core approval boundary."""

    def __init__(self, terminal: Terminal, prompt_session: PromptSession) -> None:
        self.terminal = terminal
        self.prompt_session = prompt_session

    async def request(self, request: ToolApprovalRequest) -> ToolApprovalDecision:
        suspend = getattr(self.terminal, "suspend_runtime_input", None)
        if callable(suspend):
            result = suspend()
            if inspect.isawaitable(result):
                await result
        lines = request.preview or ("未提供额外预览。",)
        self.terminal.console.print("\n".join(lines), markup=False)
        elevated = any(line.startswith("unconfined_host:") for line in lines)
        desktop = "computer_action_approval_required" in request.reason_codes
        if elevated:
            self.terminal.console.print(UNCONFINED_HOST_APPROVAL_LANGUAGE)
        if request.reason_codes:
            reasons = "、".join(
                _APPROVAL_REASON_LABELS.get(str(reason), str(reason))
                for reason in request.reason_codes
            )
            self.terminal.console.print(f"审批原因：{reasons}", markup=False)
        self.terminal.console.print(f"副作用级别：{request.effect.value}", markup=False)
        if request.approval_id:
            self.terminal.console.print(f"审批编号：{request.approval_id}", markup=False)
        self.terminal.console.print(_APPROVAL_KEYS_HINT, markup=False)
        try:
            prompt = (
                "确认执行这条未受操作系统隔离的 Host 命令？ [y/N] "
                if elevated
                else "确认执行这次桌面窗口动作？ [y/N] "
                if desktop
                else "确认执行？ [y/N] "
            )
            answer = await self.terminal.prompt(self.prompt_session, prompt)
        except (EOFError, KeyboardInterrupt):
            raise asyncio.CancelledError from None
        finally:
            resume = getattr(self.terminal, "resume_runtime_input", None)
            if callable(resume):
                resume()
        normalized = answer.strip().casefold()
        approved = normalized in {"y", "yes", "是"}
        if not approved and normalized not in {"", "n", "no", "否"}:
            self.terminal.console.print(
                "当前处于审批确认模式：输入已按拒绝本次工具调用处理，不会发送给模型或执行本地命令。",
                markup=False,
            )
        return ToolApprovalDecision(approved=approved)


def _idle_prompt_message(orchestrator) -> str:
    service = getattr(orchestrator, "command_service", None)
    task_service = getattr(service, "task_service", None) if service is not None else None
    current_task_fn = getattr(service, "_current_task", None) if service is not None else None
    if task_service is None or not callable(current_task_fn):
        return "你 > "
    try:
        current = current_task_fn()
    except Exception:
        return "你 > "
    if current is None:
        return "你 > "
    return f"你 [{short_id(current.task_run_id)} v{current.row_version} {current.status.value}] > "


async def _prompt_idle(terminal, prompt_session, message: str, *, default: str | None) -> str:
    if default is not None and "default" in inspect.signature(terminal.prompt).parameters:
        return await terminal.prompt(prompt_session, message, default=default)
    return await terminal.prompt(prompt_session, message)


async def run_repl(
    orchestrator,
    *,
    session=None,
    terminal: Terminal | None = None,
    prompt_session: PromptSession | None = None,
    resume_current_turn: bool = False,
    review_worker=None,
    computer_picker=None,
) -> int:
    if review_worker is not None:
        await review_worker.start()
    try:
        return await _run_repl_loop(
            orchestrator,
            session=session,
            terminal=terminal,
            prompt_session=prompt_session,
            resume_current_turn=resume_current_turn,
            review_worker=review_worker,
            computer_picker=computer_picker,
        )
    finally:
        try:
            if review_worker is not None:
                await review_worker.stop()
        finally:
            if computer_picker is not None:
                await computer_picker.products.computer_use.shutdown()


async def _run_repl_loop(
    orchestrator,
    *,
    session=None,
    terminal: Terminal | None = None,
    prompt_session: PromptSession | None = None,
    resume_current_turn: bool = False,
    review_worker=None,
    computer_picker=None,
) -> int:
    terminal = terminal or Terminal()
    prompt_session = prompt_session or PromptSession()
    terminal.console.print("Morrow 承序 · Workspace terminal agent.")
    terminal.console.print(_CTRL_C_SCOPE_HINT, markup=False)
    with patch_stdout():
        if resume_current_turn:
            try:
                async for item in orchestrator.resume_recovery():
                    terminal.show_event(item)
            except (RuntimeError, ValueError) as exc:
                terminal.console.print(f"Recovery 继续失败：{exc}", markup=False)
            else:
                if session is not None:
                    terminal.show_run_summary(session)
        show_idle_hint = True
        while True:
            _show_review_notices(terminal, review_worker)
            pending_draft = _consume_pending_runtime_input(terminal)
            prompt_message = _idle_prompt_message(orchestrator)
            if show_idle_hint:
                terminal.console.print(_IDLE_KEYS_HINT, markup=False)
            try:
                text = await _prompt_idle(
                    terminal,
                    prompt_session,
                    prompt_message,
                    default=pending_draft.text if pending_draft is not None else None,
                )
            except EOFError:
                text = "/exit"
            except KeyboardInterrupt:
                terminal.console.print("\n已取消输入。")
                show_idle_hint = True
                continue
            if not text.strip():
                show_idle_hint = False
                continue
            show_idle_hint = True
            try:
                if (
                    callable(getattr(orchestrator, "steer", None))
                    and callable(getattr(orchestrator, "follow_up", None))
                    and callable(getattr(prompt_session, "prompt_async", None))
                ):
                    result = await _consume_dispatch_with_runtime_input(
                        orchestrator,
                        text.strip(),
                        terminal,
                        prompt_session,
                    )
                else:
                    result = await _consume_dispatch(orchestrator, text.strip(), terminal)
            except KeyboardInterrupt:
                terminal.console.print("\n已取消当前操作。")
                continue
            if review_worker is not None:
                try:
                    review_worker.wake()
                except Exception:
                    pass
            if result.action == "computer_use_picker":
                if computer_picker is None:
                    terminal.console.print("本地窗口选择不可用。请在普通交互会话使用 /computer。")
                else:
                    await computer_picker.handle(
                        tuple(result.value or ()), terminal, prompt_session
                    )
                continue
            if result.action == "exit":
                exit_code = await _exit(session, terminal, prompt_session)
                if exit_code is not None:
                    return exit_code
                continue
            if result.action == "new" and session:
                _reset_session(orchestrator)
                terminal.console.print("已切换到新的独立会话。")
            if result.action == "discard_new" and session:
                confirmation = await _confirm(
                    terminal, prompt_session, "确认丢弃当前进程内对话并开始新会话？"
                )
                if confirmation == "closed":
                    return _closed_input(terminal)
                if confirmation != "yes":
                    continue
                _reset_session(orchestrator)
                terminal.console.print("已切换到新的独立会话。")
            if result.action == "task_abandon_preview":
                request = result.value
                if not isinstance(request, TaskMutationCommandRequest):
                    terminal.console.print("Task 请求无效。")
                    continue
                confirmation = await _confirm(
                    terminal,
                    prompt_session,
                    f"确认放弃任务 {request.short_id}（v{request.expected_row_version}）？",
                )
                if confirmation == "closed":
                    return _closed_input(terminal)
                if confirmation != "yes":
                    terminal.console.print("已取消，未放弃任务。")
                    continue
                outcome = _command_service(orchestrator).apply_task_command(request)
                for line in outcome.lines:
                    terminal.console.print(line, markup=False)
                continue
            if result.action == "resolve_recovery":
                request = result.value
                if not isinstance(request, RecoveryCommandRequest):
                    terminal.console.print("Recovery 请求无效。")
                    continue
                confirmation = await _confirm(
                    terminal,
                    prompt_session,
                    f"确认执行 Recovery {request.resolution.value}？",
                )
                if confirmation == "closed":
                    return _closed_input(terminal)
                if confirmation != "yes":
                    continue
                try:
                    saved = _command_service(orchestrator).resolve_recovery(request)
                except (ValueError, RuntimeError) as exc:
                    terminal.console.print(f"Recovery 处理失败：{exc}", markup=False)
                    continue
                terminal.console.print(f"Recovery 已处理：{saved.status.value}。", markup=False)
                if request.resolution.value == "resume":
                    async for item in orchestrator.resume_recovery():
                        terminal.show_event(item)
                    if session is not None:
                        terminal.show_run_summary(session)
            if result.action == "reset_profile":
                confirmation = await _confirm(terminal, prompt_session, "确认重置 Profile？")
                if confirmation == "closed":
                    return _closed_input(terminal)
                if confirmation == "yes":
                    try:
                        reset = _command_service(orchestrator).reset_profile()
                    except (ValueError, RuntimeError) as exc:
                        terminal.console.print(f"Profile 重置失败：{exc}", markup=False)
                    else:
                        terminal.console.print(
                            "Profile 已重置。"
                            if reset.status.value in {"applied", "unchanged"}
                            else "Profile 重置失败。"
                        )
            if result.action == "config_preview":
                confirmation = await _confirm(terminal, prompt_session, "确认保存这项配置？")
                if confirmation == "closed":
                    return _closed_input(terminal)
                if confirmation == "yes":
                    try:
                        _command_service(orchestrator).config_service.apply_command(result.value)
                    except (ValueError, RuntimeError) as exc:
                        terminal.console.print(f"配置保存失败：{exc}", markup=False)
                    else:
                        terminal.console.print("配置已保存。")
            if result.action == "arm_full_access_grant":
                if computer_picker is not None and computer_picker.pending is not None:
                    terminal.console.print(
                        "请先用 /computer clear 清除桌面选择，再授予 Host 权限。"
                    )
                    continue
                confirmation = await _confirm(
                    terminal,
                    prompt_session,
                    "确认在下一次前台 AgentRun 授予未受操作系统隔离的 Host 权限？",
                )
                if confirmation == "closed":
                    return _closed_input(terminal)
                if confirmation == "yes":
                    try:
                        _command_service(orchestrator).arm_full_access_grant()
                    except (ValueError, RuntimeError) as exc:
                        terminal.console.print(f"权限授予准备失败：{exc}", markup=False)
                    else:
                        terminal.console.print("已准备下一次前台 AgentRun 的 Host 权限授予。")
            if result.action == "learning_review_pending":
                terminal.console.print("Learning Review 已排队，继续处理前台输入。")
            if result.action in {"learning_review_run", "learning_review_retry"}:
                await _run_learning_review(
                    orchestrator,
                    terminal,
                    str(result.value),
                    retry=result.action == "learning_review_retry",
                )
            if result.action == "learning_accept_preview":
                if await _handle_learning_accept(
                    orchestrator, terminal, prompt_session, result.value
                ):
                    return _closed_input(terminal)
            if result.action == "learning_edit_preview":
                if await _handle_learning_edit(
                    orchestrator, terminal, prompt_session, result.value
                ):
                    return _closed_input(terminal)
            if result.action == "learning_reject_preview":
                if await _handle_learning_reject(
                    orchestrator, terminal, prompt_session, result.value
                ):
                    return _closed_input(terminal)
            if result.action == "learning_undo_preview":
                confirmation = await _confirm(
                    terminal,
                    prompt_session,
                    "确认撤销这项配置 activation？",
                )
                if confirmation == "closed":
                    return _closed_input(terminal)
                if confirmation != "yes":
                    continue
                try:
                    value = _command_service(orchestrator).undo_learning_activation(result.value)
                except (ValueError, RuntimeError) as exc:
                    terminal.console.print(f"配置撤销失败：{exc}", markup=False)
                else:
                    _show_learning_result(terminal, value)
            if result.action == "learning_promotion_recovery_preview":
                confirmation = await _confirm(
                    terminal,
                    prompt_session,
                    "确认执行这项配置 promotion 恢复动作？",
                )
                if confirmation == "closed":
                    return _closed_input(terminal)
                if confirmation != "yes":
                    terminal.console.print("已取消，未写入状态。")
                    continue
                try:
                    value = _command_service(orchestrator).recover_learning_promotion(result.value)
                except (ValueError, RuntimeError) as exc:
                    terminal.console.print(f"配置 promotion 恢复失败：{exc}", markup=False)
                else:
                    _show_learning_result(
                        terminal, value.value if hasattr(value, "value") else value
                    )
            if result.action == "memory_lifecycle_preview":
                if await _handle_memory_lifecycle(
                    orchestrator, terminal, prompt_session, result.value
                ):
                    return _closed_input(terminal)
            if result.action == "preference_preview":
                confirmation = await _confirm(
                    terminal, prompt_session, "确认执行这项 Preference 生命周期操作？"
                )
                if confirmation == "closed":
                    return _closed_input(terminal)
                if confirmation != "yes":
                    terminal.console.print("已取消，未写入状态。")
                    continue
                try:
                    value = _command_service(orchestrator).apply_preferences(result.value)
                except (ValueError, RuntimeError) as exc:
                    terminal.console.print(f"Preference 操作失败：{exc}", markup=False)
                else:
                    terminal.console.print(
                        f"Preference 已写入：scope={value['scope']}；revision={value['revision']}。",
                        markup=False,
                    )


async def _run_learning_review(orchestrator, terminal: Terminal, review_id: str, *, retry=False):
    service = _command_service(orchestrator)
    terminal.console.print(f"正在审查 Learning Review {review_id}…", markup=False)
    try:
        review_result = await (
            service.retry_learning_review(review_id)
            if retry
            else service.run_learning_review(review_id)
        )
    except (KeyboardInterrupt, asyncio.CancelledError):
        try:
            cancelled = service.cancel_learning_review(review_id)
        except (ValueError, RuntimeError) as exc:
            terminal.console.print(f"Learning Review 取消失败：{exc}", markup=False)
        else:
            status = cancelled.review.status.value
            failure = (
                cancelled.review.failure_code.value
                if cancelled.review.failure_code is not None
                else "lease_expired"
            )
            terminal.console.print(
                f"Learning Review {review_id} 已停止：{status}（{failure}）。",
                markup=False,
            )
    except (ValueError, RuntimeError) as exc:
        terminal.console.print(f"Learning Review 处理失败：{exc}", markup=False)
    else:
        review = review_result.review
        if review.status is not LearningReviewStatus.COMPLETED:
            failure = (
                review.failure_code.value if review.failure_code is not None else "not_completed"
            )
            terminal.console.print(
                f"Learning Review {review_id} 未完成：{review.status.value}（{failure}）。"
                f"可使用 /learn retry {review_id} 重试。",
                markup=False,
            )
        else:
            candidate_count = len(review_result.candidate_ids)
            if candidate_count:
                terminal.console.print(
                    f"Learning Review {review.status.value}：新增候选 "
                    f"{candidate_count} 个；可用 /learn inbox 查看。",
                    markup=False,
                )
            else:
                terminal.console.print(
                    f"Learning Review {review.status.value}：没有生成候选。",
                    markup=False,
                )


def _show_review_notices(terminal: Terminal, review_worker) -> None:
    """Render only bounded worker outcomes; zero-operation completions remain silent."""

    if review_worker is None:
        return
    drain = getattr(review_worker, "drain_notices", None)
    if drain is None:
        return
    try:
        notices = drain()
    except Exception:
        return
    for notice in notices:
        if notice.kind == "proposals":
            terminal.console.print(
                f"Preference Review 已生成 {notice.proposal_count} 个新 proposal；"
                "可用 `morrow preferences inbox list` 查看。",
                markup=False,
            )
        elif notice.kind == "exhausted":
            detail = f"（{notice.error_code}）" if notice.error_code else ""
            terminal.console.print(
                f"Preference Review 重试已耗尽{detail}；job {notice.job_id} 可用 "
                "`morrow preferences inbox retry` 重试。",
                markup=False,
            )


async def _consume_dispatch(orchestrator, text: str, terminal: Terminal) -> DispatchResult:
    result = DispatchResult()
    completed = False
    async for item in orchestrator.stream(text):
        if isinstance(item, AgentEvent):
            terminal.show_event(item)
            completed = item.type == "turn.completed"
        else:
            result = item
            for line in result.lines:
                terminal.console.print(line, markup=False)
    if completed and getattr(orchestrator, "session", None) is not None:
        terminal.show_run_summary(orchestrator.session)
    return result


async def _read_runtime_control(
    terminal: Terminal, prompt_session: PromptSession
) -> tuple[str, str]:
    try:
        return await terminal.prompt_runtime_control(prompt_session)
    except KeyboardInterrupt:
        return _RUNTIME_INTERRUPT, ""
    except EOFError:
        return _RUNTIME_EOF, ""


async def _consume_dispatch_with_runtime_input(
    orchestrator,
    text: str,
    terminal: Terminal,
    prompt_session: PromptSession,
) -> DispatchResult:
    dispatch_task = asyncio.create_task(_consume_dispatch(orchestrator, text, terminal))
    listen = True
    input_task: asyncio.Task | None = None
    wait_task: asyncio.Task | None = None
    try:
        while not dispatch_task.done():
            if not listen:
                return await dispatch_task
            input_task = asyncio.create_task(_read_runtime_control(terminal, prompt_session))
            done, _pending = await asyncio.wait(
                {dispatch_task, input_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if input_task in done:
                current_input = input_task
                input_task = None
                if current_input.cancelled():
                    if dispatch_task in done:
                        _cleanup_runtime_prompt_output(terminal, prompt_session)
                        break
                    # Approval temporarily owns the same PromptSession. Wait until approval
                    # releases it or the foreground dispatch finishes.
                    wait_allowed = getattr(terminal, "wait_runtime_input_allowed", None)
                    if callable(wait_allowed):
                        allowed = wait_allowed()
                        if inspect.isawaitable(allowed):
                            wait_task = asyncio.ensure_future(allowed)
                            await asyncio.wait(
                                {dispatch_task, wait_task},
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            if not wait_task.done():
                                wait_task.cancel()
                                await asyncio.gather(wait_task, return_exceptions=True)
                            wait_task = None
                    continue

                exc = current_input.exception()
                if exc is not None:
                    if isinstance(exc, EOFError):
                        listen = False
                        if dispatch_task in done:
                            break
                        continue
                    if isinstance(exc, KeyboardInterrupt):
                        if not dispatch_task.done():
                            dispatch_task.cancel()
                            await asyncio.gather(dispatch_task, return_exceptions=True)
                            raise exc
                        break
                    listen = False
                    terminal.console.print(
                        f"运行中输入监听已停止（{type(exc).__name__}）。",
                        markup=False,
                    )
                    if dispatch_task in done:
                        break
                    continue

                mode, raw_text = current_input.result()
                if mode == _RUNTIME_EOF:
                    listen = False
                    if dispatch_task in done:
                        break
                    continue
                if mode == _RUNTIME_INTERRUPT:
                    if not dispatch_task.done():
                        dispatch_task.cancel()
                        await asyncio.gather(dispatch_task, return_exceptions=True)
                        raise KeyboardInterrupt
                    break
                if not raw_text.strip():
                    if dispatch_task in done:
                        break
                    continue
                if dispatch_task in done or getattr(orchestrator, "run_active", None) is False:
                    _stash_pending_runtime_input(
                        terminal,
                        PendingRuntimeInput(text=raw_text, mode=mode, committed=True),
                    )
                    terminal.console.print(_format_unsent_notice(mode), markup=False)
                    listen = False
                    break

                kind, token = classify_runtime_slash_input(raw_text)
                if kind == "control_command":
                    _stash_pending_runtime_input(
                        terminal,
                        PendingRuntimeInput(text=raw_text, mode=mode, committed=True),
                    )
                    terminal.console.print(
                        f"当前正在运行中（Enter 纠偏 · Alt+Enter 追加 · Ctrl+C 取消），"
                        f"不会自动发送或执行 {token}；已保留到下一输入提示供确认。",
                        markup=False,
                    )
                    continue
                if kind == "ambiguous_slash":
                    _stash_pending_runtime_input(
                        terminal,
                        PendingRuntimeInput(text=raw_text, mode=mode, committed=True),
                    )
                    terminal.console.print(
                        "当前正在运行中；以 '/' 开头的单段输入未自动送入模型，"
                        "已保留到下一输入提示供编辑确认（如需发送路径请使用完整路径或说明句）。",
                        markup=False,
                    )
                    continue

                submitted = raw_text.strip()
                try:
                    if mode == "follow_up":
                        follow_up_fn = orchestrator.follow_up
                        if "require_active" in inspect.signature(follow_up_fn).parameters:
                            await follow_up_fn(submitted, require_active=True)
                        else:
                            await follow_up_fn(submitted)
                        terminal.console.print(
                            "已排队 follow-up（Agent 正常停止后执行）。", markup=False
                        )
                    else:
                        await orchestrator.steer(submitted)
                        terminal.console.print(
                            "已排队 steering（下一个安全点生效）。", markup=False
                        )
                except RuntimeControlError as control_exc:
                    if control_exc.code is RuntimeControlErrorCode.IDLE:
                        _stash_pending_runtime_input(
                            terminal,
                            PendingRuntimeInput(text=raw_text, mode=mode, committed=True),
                        )
                        terminal.console.print(_format_unsent_notice(mode), markup=False)
                        listen = False
                    else:
                        terminal.console.print(f"运行中输入未排队：{control_exc}", markup=False)
                except ValueError as control_exc:
                    terminal.console.print(f"运行中输入未排队：{control_exc}", markup=False)
                except Exception as control_exc:
                    terminal.console.print(
                        f"运行中控制结果不确定（{type(control_exc).__name__}），"
                        "未自动重发；请核对当前状态后再决定。",
                        markup=False,
                    )
                continue

            if dispatch_task in done:
                pending_input = input_task
                input_task = None
                pending_input.cancel()
                await asyncio.gather(pending_input, return_exceptions=True)
                if not pending_input.cancelled() and pending_input.exception() is None:
                    mode, raw_text = pending_input.result()
                    if mode not in {_RUNTIME_EOF, _RUNTIME_INTERRUPT} and raw_text.strip():
                        _stash_pending_runtime_input(
                            terminal,
                            PendingRuntimeInput(text=raw_text, mode=mode, committed=True),
                        )
                        terminal.console.print(_format_unsent_notice(mode), markup=False)
                else:
                    _rescue_uncommitted_draft(terminal, prompt_session)
                    _cleanup_runtime_prompt_output(terminal, prompt_session)
                break

        return await dispatch_task
    finally:
        if wait_task is not None and not wait_task.done():
            wait_task.cancel()
            await asyncio.gather(wait_task, return_exceptions=True)
        if input_task is not None and not input_task.done():
            input_task.cancel()
            await asyncio.gather(input_task, return_exceptions=True)
        cancel_input = getattr(terminal, "cancel_runtime_input", None)
        if callable(cancel_input):
            result = cancel_input()
            if inspect.isawaitable(result):
                await result
        else:
            suspend = getattr(terminal, "suspend_runtime_input", None)
            if callable(suspend):
                result = suspend()
                if inspect.isawaitable(result):
                    await result
            resume = getattr(terminal, "resume_runtime_input", None)
            if callable(resume):
                resume()
        if not dispatch_task.done():
            dispatch_task.cancel()
            await asyncio.gather(dispatch_task, return_exceptions=True)


def _command_service(orchestrator):
    return orchestrator.command_service


def _show_learning_result(terminal: Terminal, value) -> None:
    if hasattr(value, "outcome"):
        if value.outcome == "candidate_only":
            terminal.console.print(
                "候选已接受为候选/反馈；未创建或激活 Skill、Workflow 或 Orchestration 状态。"
            )
        else:
            if getattr(value, "activation_id", None) is not None:
                action = "撤销" if value.outcome == "reversed" else "激活"
                label = (
                    "Active Preference" if value.target == "preferences" else "Active Profile field"
                )
                terminal.console.print(
                    f"{action}{label}：scope={value.scope.value}；"
                    f"path={value.path}；revision={value.revision}；"
                    f"activation={value.activation_id}。",
                    markup=False,
                )
            else:
                terminal.console.print(
                    f"Learning Candidate 已处理：{value.outcome}；候选 {value.candidate.candidate_id}。",
                    markup=False,
                )
    elif hasattr(value, "operation") and hasattr(value, "head"):
        terminal.console.print(
            f"Project Knowledge 已处理：{value.operation}；状态 {value.head.status.value}。",
            markup=False,
        )
    elif hasattr(value, "candidate"):
        terminal.console.print(
            f"Learning Candidate 已处理：{value.candidate.status.value}；候选 {value.candidate.candidate_id}。",
            markup=False,
        )
    else:
        terminal.console.print("Learning 操作已完成。")


async def _handle_learning_accept(orchestrator, terminal, prompt_session, request) -> bool:
    confirmation = await _confirm(terminal, prompt_session, "确认接受这项 Learning Candidate？")
    if confirmation == "closed":
        return True
    if confirmation != "yes":
        terminal.console.print("已取消，未写入状态。")
        return False
    try:
        value = _command_service(orchestrator).accept_learning_candidate(request)
    except (ValueError, RuntimeError) as exc:
        terminal.console.print(f"Learning 接受失败：{exc}", markup=False)
    else:
        _show_learning_result(terminal, value)
    return False


async def _handle_learning_edit(orchestrator, terminal, prompt_session, request) -> bool:
    service = _command_service(orchestrator)
    view = service.api.get_learning_candidate_view(request.candidate_id)
    if view is None:
        terminal.console.print("Learning Candidate 不存在。")
        return False
    payload = view.candidate.proposed_payload
    final_payload = payload
    if isinstance(payload, ProjectKnowledgeCandidatePayload):
        try:
            statement = await terminal.prompt(
                prompt_session,
                f"Project Knowledge statement（留空保留当前：{payload.statement}）：",
            )
        except EOFError:
            return True
        except KeyboardInterrupt:
            terminal.console.print("已取消编辑。")
            return False
        if statement.strip():
            try:
                final_payload = payload.model_copy(update={"statement": statement})
            except ValueError as exc:
                terminal.console.print(f"编辑值无效：{exc}", markup=False)
                return False
    preview = service.api.preview_learning_candidate_decision(
        request.candidate_id,
        edit=final_payload,
        scope=request.scope,
        conflict_resolution=request.conflict_resolution,
    )
    for line in service._preview_lines(preview):
        terminal.console.print(line, markup=False)
    confirmation = await _confirm(terminal, prompt_session, "确认保存编辑后的 Candidate？")
    if confirmation == "closed":
        return True
    if confirmation != "yes":
        terminal.console.print("已取消，未写入状态。")
        return False
    try:
        value = service.edit_learning_candidate(
            replace(
                request,
                candidate_id=preview.candidate.candidate_id,
                expected_row_version=preview.expected_row_version,
                final_payload=final_payload,
            )
        )
    except (ValueError, RuntimeError) as exc:
        terminal.console.print(f"Learning 编辑失败：{exc}", markup=False)
    else:
        _show_learning_result(terminal, value)
    return False


async def _handle_learning_reject(orchestrator, terminal, prompt_session, request) -> bool:
    confirmation = await _confirm(terminal, prompt_session, "确认拒绝这项 Learning Candidate？")
    if confirmation == "closed":
        return True
    if confirmation != "yes":
        terminal.console.print("已取消，未写入状态。")
        return False
    try:
        value = _command_service(orchestrator).reject_learning_candidate(request)
    except (ValueError, RuntimeError) as exc:
        terminal.console.print(f"Learning 拒绝失败：{exc}", markup=False)
    else:
        _show_learning_result(terminal, value)
    return False


async def _handle_memory_lifecycle(orchestrator, terminal, prompt_session, request) -> bool:
    if request.operation == "delete":
        terminal.console.print(
            "这是逻辑删除：历史修订和备份仍会保留，当前记录将不再参与 Memory 选择。"
        )
    confirmation = await _confirm(
        terminal, prompt_session, f"确认执行 Project Knowledge {request.operation}？"
    )
    if confirmation == "closed":
        return True
    if confirmation != "yes":
        terminal.console.print("已取消，未写入状态。")
        return False
    try:
        value = _command_service(orchestrator).mutate_knowledge(request)
    except (ValueError, RuntimeError) as exc:
        terminal.console.print(f"Project Knowledge 操作失败：{exc}", markup=False)
    else:
        _show_learning_result(terminal, value)
    return False


def _reset_session(orchestrator) -> None:
    orchestrator.reset_session()


def _closed_input(terminal) -> int:
    terminal.console.print(Text("输入已关闭，未执行待确认操作。", style="yellow"))
    return 2


async def _confirm(terminal, prompt_session, question: str) -> str:
    try:
        answer = await terminal.prompt(prompt_session, question + " [y/N] ")
    except EOFError:
        return "closed"
    except KeyboardInterrupt:
        return "no"
    return "yes" if answer.strip().casefold() in {"y", "yes", "是"} else "no"


async def _exit(
    session,
    terminal,
    prompt_session,
) -> int | None:
    if session and session.dirty and not getattr(session, "persisted", False):
        confirmation = await _confirm(terminal, prompt_session, "确认退出并丢弃当前内存内容？")
        if confirmation == "closed":
            return _closed_input(terminal)
        if confirmation != "yes":
            return None
    closer = getattr(getattr(session, "committer", None), "close", None)
    if closer is not None:
        closer()
    terminal.console.print("再见。")
    return 0

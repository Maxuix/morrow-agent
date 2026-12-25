from __future__ import annotations

import asyncio
from contextlib import nullcontext
from io import StringIO
from types import SimpleNamespace

import pytest
from prompt_toolkit import PromptSession
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output.plain_text import PlainTextOutput
from rich.console import Console

from fixtures.credentials import MemoryCredentialStore
from fixtures.testing import FixedIdSource, ScriptedModelProvider, seed_user_turn
from morrow.adapters.state.journal import SqliteOperationalJournal
from morrow.adapters.state.operational import OperationalStore
from morrow.application.orchestrator import DispatchResult
from morrow.bootstrap import build_application, build_session_application
from morrow.core.capabilities import CommandToolFact, PolicyVerdict
from morrow.core.models import AgentEvent, ModelRef, ToolApprovalRequest, ToolEffect
from morrow.core.permissions import UNCONFINED_HOST_WARNING
from morrow.core.runtime_control import RuntimeControlError, RuntimeControlErrorCode
from morrow.core.store import StoreOpenMode
from morrow.interfaces import terminal as terminal_module
from morrow.runtime.session import Session


class ConsoleStub:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def print(self, *values, **kwargs) -> None:
        del kwargs
        self.lines.append(" ".join(str(value) for value in values))


class ScriptedTerminal:
    def __init__(self, inputs) -> None:
        self.inputs = list(inputs)
        self.prompt_count = 0
        self.prompts: list[str] = []
        self.console = ConsoleStub()

    async def prompt(self, session, message="你 > "):
        del session
        self.prompt_count += 1
        self.prompts.append(message)
        if not self.inputs:
            raise EOFError
        value = self.inputs.pop(0)
        if isinstance(value, BaseException):
            raise value
        return value


class OrchestratorStub:
    def __init__(self, actions, session=None, command_service=None) -> None:
        self.actions = actions
        self.session = session
        self.command_service = command_service
        self.reset_count = 0

    async def stream(self, text):
        yield DispatchResult(action=self.actions.get(text))

    def reset_session(self):
        self.reset_count += 1
        if self.session is not None:
            self.session.reset("reset")


@pytest.mark.asyncio
async def test_terminal_approval_renders_only_sanitized_preview_and_accepts_yes():
    terminal = ScriptedTerminal(["y"])
    port = terminal_module.TerminalApprovalPort(terminal, object())

    decision = await port.request(
        ToolApprovalRequest(
            call_id="c1",
            effect=ToolEffect.PERSISTENT_WRITE,
            preview=("配置预览：", "作用域：workspace"),
            reason_codes=("git_write_approval_required", "network_approval_required"),
        )
    )

    assert decision.approved is True
    assert terminal.prompt_count == 1
    assert any("作用域：workspace" in line for line in terminal.console.lines)
    assert any("Git 写入、访问网络" in line for line in terminal.console.lines)
    assert all("c1" not in line for line in terminal.console.lines)


@pytest.mark.asyncio
async def test_terminal_approval_shows_durable_approval_id():
    terminal = ScriptedTerminal(["y"])
    port = terminal_module.TerminalApprovalPort(terminal, object())

    decision = await port.request(
        ToolApprovalRequest(
            call_id="c1",
            effect=ToolEffect.PERSISTENT_WRITE,
            preview=("配置预览：",),
            approval_id="apr_1",
        )
    )

    assert decision.approved is True
    assert any("apr_1" in line for line in terminal.console.lines)


@pytest.mark.asyncio
async def test_terminal_approval_calls_out_unconfined_host_risk():
    terminal = ScriptedTerminal(["y"])
    port = terminal_module.TerminalApprovalPort(terminal, object())

    decision = await port.request(
        ToolApprovalRequest(
            call_id="c1",
            effect=ToolEffect.PERSISTENT_WRITE,
            preview=(UNCONFINED_HOST_WARNING,),
        )
    )

    assert decision.approved is True
    assert any("不会获得操作系统隔离" in line for line in terminal.console.lines)
    assert terminal.prompts == ["确认执行这条未受操作系统隔离的 Host 命令？ [y/N] "]


@pytest.mark.asyncio
@pytest.mark.parametrize("input_value", [EOFError(), KeyboardInterrupt()])
async def test_terminal_approval_eof_or_ctrl_c_cancels_active_turn(input_value):
    terminal = ScriptedTerminal([input_value])
    port = terminal_module.TerminalApprovalPort(terminal, object())

    with pytest.raises(asyncio.CancelledError):
        await port.request(
            ToolApprovalRequest(call_id="c1", effect=ToolEffect.SESSION_WRITE, preview=("preview",))
        )


def install_terminal(monkeypatch, terminal):
    monkeypatch.setattr(terminal_module, "Terminal", lambda: terminal)
    monkeypatch.setattr(terminal_module, "PromptSession", lambda: object())
    monkeypatch.setattr(terminal_module, "patch_stdout", nullcontext)


def test_terminal_segments_mixed_text_tool_and_final_text_without_replay_or_payload_leak():
    class RecordingConsole:
        def __init__(self):
            self.value = ""

        def print(self, *values, **kwargs):
            self.value += " ".join(str(value) for value in values)
            self.value += kwargs.get("end", "\n")

    console = RecordingConsole()
    terminal = terminal_module.Terminal(console=console)

    def event(event_type, sequence, payload):
        return AgentEvent(
            type=event_type,
            event_id=f"e{sequence}",
            session_id="s",
            turn_id="t",
            sequence=sequence,
            payload=payload,
        )

    events = [
        event("turn.started", 1, {}),
        event("text.delta", 2, {"text": "先查"}),
        event(
            "tool.status",
            3,
            {"name": "lookup_record", "status": "running", "ordinal": 1, "total": 1},
        ),
        event("text.delta", 4, {"text": "最终答案"}),
        event("turn.completed", 5, {"finish_reason": "stop"}),
    ]
    for item in events:
        terminal.show_event(item)

    assert console.value == (
        "正在连接模型并等待首个响应…（Ctrl+C 取消）\n"
        "先查\n↳ 工具步骤 1/1：lookup_record\n最终答案\n"
    )


def test_terminal_renders_steered_as_distinct_from_cancelled():
    console = ConsoleStub()
    terminal = terminal_module.Terminal(console=console)
    terminal.show_event(
        AgentEvent(
            type="status.changed",
            event_id="evt_1",
            session_id="ses_1",
            turn_id="turn_1",
            sequence=1,
            payload={"status": "steered"},
        )
    )
    assert any("运行中指引" in line for line in console.lines)
    assert all("取消" not in line for line in console.lines)


@pytest.mark.asyncio
async def test_approval_waits_for_runtime_input_to_release_the_prompt_session():
    class RecordingSession:
        def __init__(self) -> None:
            self.concurrent = 0
            self.max_concurrent = 0
            self.runtime_started = asyncio.Event()

        async def prompt_async(self, message, key_bindings=None):
            del key_bindings
            self.concurrent += 1
            self.max_concurrent = max(self.max_concurrent, self.concurrent)
            try:
                if "运行中" in message:
                    self.runtime_started.set()
                    await asyncio.sleep(3600)
                return "y"
            except asyncio.CancelledError:
                await asyncio.sleep(0)
                raise
            finally:
                self.concurrent -= 1

    terminal = terminal_module.Terminal(console=ConsoleStub())
    session = RecordingSession()
    runtime_task = asyncio.create_task(terminal.prompt_runtime_control(session))
    await session.runtime_started.wait()
    port = terminal_module.TerminalApprovalPort(terminal, session)
    decision = await port.request(
        ToolApprovalRequest(call_id="c1", effect=ToolEffect.SESSION_WRITE, preview=("preview",))
    )
    await asyncio.gather(runtime_task, return_exceptions=True)

    assert decision.approved is True
    assert session.max_concurrent == 1


@pytest.mark.asyncio
async def test_runtime_input_loop_does_not_reopen_prompt_during_approval():
    class RecordingSession:
        def __init__(self) -> None:
            self.concurrent = 0
            self.max_concurrent = 0
            self.prompts: list[str] = []
            self.runtime_started = asyncio.Event()

        async def prompt_async(self, message, key_bindings=None):
            del key_bindings
            self.concurrent += 1
            self.max_concurrent = max(self.max_concurrent, self.concurrent)
            self.prompts.append(message)
            try:
                if "运行中" in message:
                    self.runtime_started.set()
                    await asyncio.sleep(3600)
                return "y"
            except asyncio.CancelledError:
                await asyncio.sleep(0)
                raise
            finally:
                self.concurrent -= 1

    class ApprovalOrchestrator:
        def __init__(self, port, prompt_session) -> None:
            self.port = port
            self.prompt_session = prompt_session
            self.session = None

        async def stream(self, _text):
            await self.prompt_session.runtime_started.wait()
            await self.port.request(
                ToolApprovalRequest(
                    call_id="c1",
                    effect=ToolEffect.SESSION_WRITE,
                    preview=("执行预览",),
                )
            )
            yield DispatchResult()

        async def steer(self, _text) -> None:
            return None

        async def follow_up(self, _text) -> None:
            return None

    terminal = terminal_module.Terminal(console=ConsoleStub())
    session = RecordingSession()
    port = terminal_module.TerminalApprovalPort(terminal, session)
    result = await terminal_module._consume_dispatch_with_runtime_input(
        ApprovalOrchestrator(port, session), "start", terminal, session
    )

    assert result.degraded is False
    assert session.max_concurrent == 1
    assert any("确认执行" in prompt for prompt in session.prompts)


@pytest.mark.asyncio
async def test_runtime_input_enter_steers_and_alt_enter_queues_follow_up():
    class RuntimeInputTerminal:
        def __init__(self) -> None:
            self.console = ConsoleStub()
            self.inputs = [("steer", "correct it"), ("follow_up", "then explain")]

        async def prompt_runtime_control(self, _session):
            await asyncio.sleep(0)
            return self.inputs.pop(0)

        def show_event(self, _event) -> None:
            return None

        def show_run_summary(self, _session) -> None:
            return None

        def suspend_runtime_input(self) -> None:
            return None

    class RuntimeInputOrchestrator:
        def __init__(self) -> None:
            self.controls: list[tuple[str, str]] = []
            self.ready = asyncio.Event()
            self.session = None

        async def stream(self, _text):
            await self.ready.wait()
            yield DispatchResult()

        async def steer(self, text):
            self.controls.append(("steer", text))

        async def follow_up(self, text):
            self.controls.append(("follow_up", text))
            self.ready.set()

    terminal = RuntimeInputTerminal()
    orchestrator = RuntimeInputOrchestrator()
    result = await terminal_module._consume_dispatch_with_runtime_input(
        orchestrator, "start", terminal, object()
    )

    assert result.degraded is False
    assert orchestrator.controls == [
        ("steer", "correct it"),
        ("follow_up", "then explain"),
    ]
    assert any("steering" in line for line in terminal.console.lines)
    assert any("follow-up" in line for line in terminal.console.lines)


def test_terminal_summary_separates_commands_and_validation_telemetry():
    class RecordingConsole:
        def __init__(self):
            self.lines: list[str] = []

        def print(self, *values, **kwargs):
            del kwargs
            self.lines.append(" ".join(str(value) for value in values))

    metrics = SimpleNamespace(
        tool_calls=2,
        successful_tool_calls=1,
        failed_tool_calls=1,
        changed_file_count=1,
        validation_outcome="not_run",
    )
    terminal = terminal_module.Terminal(console=RecordingConsole())
    terminal.show_run_summary(
        SimpleNamespace(
            latest_metrics=metrics,
            latest_tool_facts=(
                CommandToolFact(
                    call_id="call-1",
                    tool_name="run_command",
                    ordinal=1,
                    approval_verdict=PolicyVerdict.ALLOW,
                    command_class="project_command",
                    status="exited",
                    exit_code=0,
                    duration_ms=1,
                ),
            ),
        )
    )

    rendered = terminal.console.lines[0]
    assert "成功工具 1" in rendered
    assert "成功命令 1" in rendered
    assert "失败命令 0" in rendered
    assert "验证 未运行" in rendered
    assert "完成" not in rendered


def test_terminal_explains_timeout_and_shows_waiting_after_last_tool():
    class RecordingConsole:
        def __init__(self):
            self.lines: list[str] = []

        def print(self, *values, **kwargs):
            del kwargs
            self.lines.append(" ".join(str(value) for value in values))

    console = RecordingConsole()
    terminal = terminal_module.Terminal(console=console)

    def event(event_type, sequence, payload):
        return AgentEvent(
            type=event_type,
            event_id=f"e{sequence}",
            session_id="s",
            turn_id="t",
            sequence=sequence,
            payload=payload,
        )

    terminal.show_event(event("turn.started", 1, {}))
    terminal.show_event(
        event(
            "tool.status",
            2,
            {"name": "read_file", "status": "running", "ordinal": 1, "total": 1},
        )
    )
    terminal.show_event(
        event(
            "tool.status",
            3,
            {"name": "read_file", "status": "succeeded", "ordinal": 1, "total": 1},
        )
    )
    terminal.show_event(
        event(
            "error",
            4,
            {"message": "等待模型首个响应超时", "stop_code": "provider_timeout"},
        )
    )

    joined = "\n".join(console.lines)
    assert "正在连接模型并等待首个响应" in joined
    assert "正在等待模型继续响应" in joined
    assert "等待模型首个响应超时" in joined
    assert "Ctrl+C" in joined


@pytest.mark.asyncio
async def test_clean_primary_eof_exits_once(monkeypatch):
    terminal = ScriptedTerminal([EOFError()])
    install_terminal(monkeypatch, terminal)
    code = await terminal_module.run_repl(
        OrchestratorStub({"/exit": "exit"}), session=Session(session_id="s")
    )
    assert code == 0
    assert terminal.prompt_count == 1


@pytest.mark.asyncio
async def test_repl_starts_and_stops_the_process_local_review_worker(monkeypatch):
    class WorkerLifecycle:
        def __init__(self) -> None:
            self.started = 0
            self.stopped = 0

        async def start(self) -> None:
            self.started += 1

        async def stop(self) -> None:
            self.stopped += 1

    terminal = ScriptedTerminal([EOFError()])
    install_terminal(monkeypatch, terminal)
    worker = WorkerLifecycle()

    code = await terminal_module.run_repl(
        OrchestratorStub({"/exit": "exit"}),
        session=Session(session_id="s"),
        review_worker=worker,
    )

    assert code == 0
    assert worker.started == 1
    assert worker.stopped == 1


@pytest.mark.asyncio
async def test_repl_wakes_review_worker_after_dispatch_completes(monkeypatch):
    class WorkerLifecycle:
        def __init__(self) -> None:
            self.wakes = 0

        async def start(self) -> None:
            return None

        def wake(self) -> None:
            self.wakes += 1

        async def stop(self) -> None:
            return None

    terminal = ScriptedTerminal(["ordinary turn", EOFError()])
    install_terminal(monkeypatch, terminal)
    worker = WorkerLifecycle()

    code = await terminal_module.run_repl(
        OrchestratorStub({"ordinary turn": None, "/exit": "exit"}),
        session=Session(session_id="s"),
        review_worker=worker,
    )

    assert code == 0
    assert worker.wakes == 2


@pytest.mark.asyncio
async def test_repl_renders_only_worker_proposal_and_exhaustion_notices(monkeypatch):
    class WorkerWithNotices:
        def __init__(self) -> None:
            self.started = 0
            self.stopped = 0
            self.read = False

        async def start(self) -> None:
            self.started += 1

        async def stop(self) -> None:
            self.stopped += 1

        def drain_notices(self):
            if self.read:
                return ()
            self.read = True
            return (
                SimpleNamespace(kind="proposals", proposal_count=2, job_id="prjob_1"),
                SimpleNamespace(
                    kind="exhausted", proposal_count=0, job_id="prjob_2", error_code="timeout"
                ),
            )

    terminal = ScriptedTerminal([EOFError()])
    install_terminal(monkeypatch, terminal)
    worker = WorkerWithNotices()

    code = await terminal_module.run_repl(
        OrchestratorStub({"/exit": "exit"}),
        session=Session(session_id="s"),
        review_worker=worker,
    )

    assert code == 0
    joined = "\n".join(terminal.console.lines)
    assert "2 个新 proposal" in joined
    assert "重试已耗尽" in joined
    assert "timeout" in joined
    assert worker.started == 1
    assert worker.stopped == 1


@pytest.mark.asyncio
async def test_pending_learning_review_notice_does_not_run_it_in_foreground(monkeypatch):
    class PendingOrchestrator(OrchestratorStub):
        async def stream(self, text):
            if text == "/accept":
                yield DispatchResult(
                    action="learning_review_pending",
                    value=SimpleNamespace(learning_review_id="lrv_1"),
                )
                return
            async for item in super().stream(text):
                yield item

    class CommandServiceSpy:
        def __init__(self) -> None:
            self.run_calls = 0

        async def run_learning_review(self, review_id):
            self.run_calls += 1
            raise AssertionError(review_id)

    terminal = ScriptedTerminal(["/accept", "/exit"])
    install_terminal(monkeypatch, terminal)
    commands = CommandServiceSpy()
    code = await terminal_module.run_repl(
        PendingOrchestrator({"/exit": "exit"}, command_service=commands),
        session=Session(session_id="s"),
    )

    assert code == 0
    assert commands.run_calls == 0
    assert any("继续处理前台输入" in line for line in terminal.console.lines)


@pytest.mark.asyncio
async def test_dirty_confirmation_eof_exits_two_without_reset(monkeypatch):
    terminal = ScriptedTerminal([EOFError(), EOFError()])
    install_terminal(monkeypatch, terminal)
    session = Session(session_id="s")
    seed_user_turn(session, "unsaved")
    orchestrator = OrchestratorStub({"/exit": "exit"}, session)
    code = await terminal_module.run_repl(orchestrator, session=session)
    assert code == 2
    assert orchestrator.reset_count == 0
    assert session.log.messages_view()[0].content == "unsaved"


@pytest.mark.asyncio
async def test_dirty_new_confirmed_discards_only_process_local_session(monkeypatch):
    terminal = ScriptedTerminal(["/new", "y", "/exit"])
    install_terminal(monkeypatch, terminal)
    session = Session(session_id="s")
    seed_user_turn(session, "unsaved")
    orchestrator = OrchestratorStub({"/new": "discard_new", "/exit": "exit"}, session)
    code = await terminal_module.run_repl(orchestrator, session=session)
    assert code == 0
    assert orchestrator.reset_count == 1
    assert session.log.messages_view() == ()


@pytest.mark.asyncio
async def test_dirty_new_cancelled_preserves_session(monkeypatch):
    terminal = ScriptedTerminal(["/new", "n", "/exit", "y"])
    install_terminal(monkeypatch, terminal)
    session = Session(session_id="s")
    seed_user_turn(session, "unsaved")
    orchestrator = OrchestratorStub({"/new": "discard_new", "/exit": "exit"}, session)
    code = await terminal_module.run_repl(orchestrator, session=session)
    assert code == 0
    assert orchestrator.reset_count == 0
    assert session.log.messages_view()[0].content == "unsaved"


@pytest.mark.asyncio
async def test_dirty_exit_cancelled_stays_in_repl_then_confirmed_exits(monkeypatch):
    terminal = ScriptedTerminal(["/exit", "n", "/exit", "y"])
    install_terminal(monkeypatch, terminal)
    session = Session(session_id="s")
    seed_user_turn(session, "unsaved")
    code = await terminal_module.run_repl(
        OrchestratorStub({"/exit": "exit"}, session), session=session
    )
    assert code == 0
    assert terminal.prompt_count == 4
    assert session.log.messages_view()[0].content == "unsaved"


@pytest.mark.asyncio
async def test_profile_reset_failure_is_reported_without_leaving_repl(monkeypatch):
    class FailingCommandService:
        def reset_profile(self):
            raise RuntimeError("磁盘写入失败")

    terminal = ScriptedTerminal(["/workspace reset", "y", "/exit"])
    install_terminal(monkeypatch, terminal)
    orchestrator = OrchestratorStub(
        {"/workspace reset": "reset_profile", "/exit": "exit"},
        command_service=FailingCommandService(),
    )

    code = await terminal_module.run_repl(orchestrator, session=Session(session_id="s"))

    assert code == 0
    assert any("Profile 重置失败：磁盘写入失败" in line for line in terminal.console.lines)


async def test_terminal_desktop_approval_uses_independent_action_language():
    terminal = ScriptedTerminal(["y"])
    port = terminal_module.TerminalApprovalPort(terminal, object())
    decision = await port.request(
        ToolApprovalRequest(
            call_id="desktop_call",
            effect=ToolEffect.PERSISTENT_WRITE,
            preview=("动作：左键单击", "目标窗口：受控笔记", "投递：后台 · 不分享图像"),
            reason_codes=("computer_action_approval_required",),
        )
    )
    assert decision.approved
    assert terminal.prompts == ["确认执行这次桌面窗口动作？ [y/N] "]
    assert "本次桌面动作（独立窗口授权）" in "\n".join(terminal.console.lines)
    assert "未受操作系统隔离的 Host 命令" not in "\n".join(terminal.console.lines)


def test_terminal_shows_output_limit_pause_guidance():
    console = ConsoleStub()
    terminal = terminal_module.Terminal(console=console)
    terminal.show_event(
        AgentEvent(
            type="turn.completed",
            event_id="evt_1",
            session_id="ses_1",
            turn_id="turn_1",
            sequence=1,
            payload={
                "finish_reason": "interrupted",
                "stop_code": "model_output_limit",
                "message": "回复已截断。请先缩小任务范围。",
            },
        )
    )
    assert "回复已截断。请先缩小任务范围。" in console.lines


@pytest.mark.parametrize("finish_reason", ["error", "interrupted"])
def test_terminal_shows_tool_replay_guidance_once(finish_reason):
    console = ConsoleStub()
    terminal = terminal_module.Terminal(console=console)
    guidance = terminal_module.provider_error_message(
        terminal_module.ModelErrorCode.TOOL_REPLAY_UNAVAILABLE
    )

    def event(event_type, sequence, payload):
        return AgentEvent(
            type=event_type,
            event_id=f"evt_{sequence}",
            session_id="ses_1",
            turn_id="turn_1",
            sequence=sequence,
            payload=payload,
        )

    terminal.show_event(event("turn.started", 1, {}))
    assert guidance not in console.lines

    terminal.show_event(event("text.delta", 2, {"text": "部分回复"}))
    if finish_reason == "error":
        terminal.show_event(
            event("error", 3, {"message": guidance, "stop_code": "provider_tool_replay"})
        )
    terminal.show_event(
        event(
            "turn.completed",
            4,
            {"finish_reason": finish_reason, "stop_code": "provider_tool_replay"},
        )
    )

    assert sum(line.count(guidance) for line in console.lines) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["steer", "follow_up"])
async def test_runtime_input_same_round_completion_preserves_draft_and_mode_once(monkeypatch, mode):
    controls: list[tuple[str, str]] = []
    dispatches: list[str] = []

    class SameRoundOrchestrator:
        def __init__(self) -> None:
            self.session = None

        async def stream(self, text):
            dispatches.append(text)
            if text == "/exit":
                yield DispatchResult(action="exit")
                return
            await asyncio.sleep(0)
            yield DispatchResult()

        async def steer(self, text):
            controls.append(("steer", text))

        async def follow_up(self, text, *, require_active: bool = False):
            del require_active
            controls.append(("follow_up", text))

    class SyncTerminal(terminal_module.Terminal):
        def __init__(self) -> None:
            super().__init__(console=ConsoleStub())
            self.idle_prompts: list[tuple[str, str | None]] = []
            self.idle_answers = ["first run", "edited confirmed", "/exit"]
            self.runtime_sent = False

        async def prompt(self, session, message="你 > ", *, default=None):
            del session
            self.idle_prompts.append((message, default))
            if not self.idle_answers:
                raise EOFError
            return self.idle_answers.pop(0)

        async def prompt_runtime_control(
            self, session, message=terminal_module._RUNTIME_PROMPT_MESSAGE
        ):
            del session, message
            if not self.runtime_sent:
                self.runtime_sent = True
                await asyncio.sleep(0)
                return mode, "kept original input"
            await asyncio.Future()

    terminal = SyncTerminal()
    monkeypatch.setattr(terminal_module, "Terminal", lambda: terminal)
    monkeypatch.setattr(
        terminal_module,
        "PromptSession",
        lambda: SimpleNamespace(prompt_async=lambda *_a, **_k: None),
    )
    monkeypatch.setattr(terminal_module, "patch_stdout", nullcontext)

    code = await terminal_module.run_repl(
        SameRoundOrchestrator(),
        session=Session(session_id="s"),
    )

    assert code == 0
    assert controls == []
    assert dispatches == ["first run", "edited confirmed", "/exit"]
    assert any("上轮已结束，这条输入尚未发送" in line for line in terminal.console.lines)
    # Restored to next idle prompt exactly once, without auto-dispatching a new Turn.
    assert terminal.idle_prompts == [
        ("你 > ", None),
        ("你 > ", "kept original input"),
        ("你 > ", None),
    ]


@pytest.mark.asyncio
async def test_runtime_input_idle_rejection_never_starts_new_turn_with_real_orchestrator(
    tmp_path,
):
    project = tmp_path / "project"
    project.mkdir()
    app = build_application(
        state_root=tmp_path / "state",
        credentials=MemoryCredentialStore(),
        id_source=FixedIdSource(),
    )
    identity = app.workspace_service.confirm(app.workspace_service.resolve(project))
    provider = ScriptedModelProvider(["first done", "must not auto-run"])
    products = build_session_application(
        app,
        identity,
        provider=provider,
        model=ModelRef(provider_id="scripted", model_id="test-model"),
    )
    try:
        # Simulate follow_up racing right after _run_active flipped False.
        gate = asyncio.Event()

        class RaceTerminal(terminal_module.Terminal):
            def __init__(self) -> None:
                super().__init__(console=ConsoleStub())
                self.sent = False

            async def prompt_runtime_control(
                self, session, message=terminal_module._RUNTIME_PROMPT_MESSAGE
            ):
                del session, message
                if not self.sent:
                    self.sent = True
                    await gate.wait()
                    return "follow_up", "do not auto dispatch"
                await asyncio.Future()

        race_terminal = RaceTerminal()

        # Use real SessionOrchestrator.follow_up(..., require_active=True) while _run_active is False.
        with pytest.raises(RuntimeControlError) as exc_info:
            await products.orchestrator.follow_up("do not auto dispatch", require_active=True)
        assert exc_info.value.code is RuntimeControlErrorCode.IDLE

        class IdleRejectOrchestrator:
            session = None
            run_active = True

            async def stream(self, _text):
                await asyncio.Future()
                yield DispatchResult()

            async def steer(self, text):
                return await products.orchestrator.steer(text)

            async def follow_up(self, text, *, require_active: bool = False):
                return await products.orchestrator.follow_up(text, require_active=require_active)

        # Trigger IDLE rejection from real orchestrator while dispatch_task is still open.
        gate.set()
        orch = IdleRejectOrchestrator()

        async def fast_finish_stream(_text):
            await gate.wait()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            yield DispatchResult()

        orch.stream = fast_finish_stream
        result = await terminal_module._consume_dispatch_with_runtime_input(
            orch,
            "start",
            race_terminal,
            SimpleNamespace(prompt_async=lambda *_a, **_k: None),
        )
        assert result.degraded is False
        assert race_terminal.pending_runtime_input == terminal_module.PendingRuntimeInput(
            text="do not auto dispatch",
            mode="follow_up",
            committed=True,
        )
        assert any("上轮已结束，这条输入尚未发送" in line for line in race_terminal.console.lines)
        assert provider.stream_calls == []
    finally:
        products.persistence.store_session.close()


@pytest.mark.asyncio
async def test_runtime_input_distinguishes_definite_refusal_and_uncertain_control_outcome():
    class ControlErrorTerminal:
        def __init__(self) -> None:
            self.console = ConsoleStub()
            self.inputs = [("steer", "definite fail"), ("steer", "uncertain fail")]
            self.release_dispatch = asyncio.Event()

        async def prompt_runtime_control(self, _session):
            if self.inputs:
                return self.inputs.pop(0)
            self.release_dispatch.set()
            await asyncio.Future()

        def show_event(self, _event) -> None:
            return None

        def show_run_summary(self, _session) -> None:
            return None

        def suspend_runtime_input(self) -> None:
            return None

    class ControlErrorOrchestrator:
        session = None

        def __init__(self, release_event: asyncio.Event) -> None:
            self.release_event = release_event
            self.calls: list[str] = []

        async def stream(self, _text):
            await self.release_event.wait()
            yield DispatchResult()

        async def steer(self, text):
            self.calls.append(text)
            if text == "definite fail":
                raise RuntimeControlError(RuntimeControlErrorCode.QUEUE_FULL, "queue is full")
            raise TimeoutError("control request timed out")

        async def follow_up(self, _text):
            raise AssertionError("unused")

    terminal = ControlErrorTerminal()
    orch = ControlErrorOrchestrator(terminal.release_dispatch)
    await terminal_module._consume_dispatch_with_runtime_input(orch, "go", terminal, object())

    assert orch.calls == ["definite fail", "uncertain fail"]
    assert any("运行中输入未排队：queue is full" in line for line in terminal.console.lines)
    assert any("运行中控制结果不确定" in line for line in terminal.console.lines)
    assert not any("已排队" in line for line in terminal.console.lines)


@pytest.mark.asyncio
async def test_runtime_input_run_completes_first_cancels_listener_and_rescues_uncommitted_draft():
    listener_started = asyncio.Event()
    listener_cancelled = False
    listener_done = asyncio.Event()

    class UncommittedTerminal(terminal_module.Terminal):
        def __init__(self) -> None:
            super().__init__(console=ConsoleStub())

        async def prompt_runtime_control(
            self, session, message=terminal_module._RUNTIME_PROMPT_MESSAGE
        ):
            del session, message
            listener_started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                nonlocal listener_cancelled
                listener_cancelled = True
                raise
            finally:
                listener_done.set()

    class FastOrchestrator:
        session = None

        async def stream(self, _text):
            await listener_started.wait()
            yield DispatchResult()

        async def steer(self, _text):
            raise AssertionError("uncommitted edit must never steer")

        async def follow_up(self, _text):
            raise AssertionError("uncommitted edit must never follow_up")

    reset_calls = []
    flushed = []
    fake_prompt_session = SimpleNamespace(
        prompt_async=lambda *_a, **_k: None,
        default_buffer=SimpleNamespace(
            text="unsent partial draft",
            reset=lambda: reset_calls.append(True),
        ),
        output=SimpleNamespace(flush=lambda: flushed.append(True)),
    )
    terminal = UncommittedTerminal()
    result = await terminal_module._consume_dispatch_with_runtime_input(
        FastOrchestrator(), "start", terminal, fake_prompt_session
    )

    assert result.degraded is False
    assert listener_cancelled is True
    assert listener_done.is_set()
    assert terminal.pending_runtime_input == terminal_module.PendingRuntimeInput(
        text="unsent partial draft",
        mode=None,
        committed=False,
    )
    assert reset_calls == [True]
    assert flushed == [True]
    assert any("未排队" in line for line in terminal.console.lines)
    assert not any("已排队" in line for line in terminal.console.lines)


@pytest.mark.asyncio
async def test_runtime_input_eof_ctrl_c_and_dispatch_exception_timing():
    # 1. EOF stops runtime listening while allowing dispatch to complete cleanly.
    finish_dispatch = asyncio.Event()

    class EofTerminal:
        def __init__(self) -> None:
            self.console = ConsoleStub()
            self.calls = 0

        async def prompt_runtime_control(self, _session):
            self.calls += 1
            finish_dispatch.set()
            raise EOFError

        def show_event(self, _event) -> None:
            return None

        def show_run_summary(self, _session) -> None:
            return None

        def suspend_runtime_input(self) -> None:
            return None

    class WaitOrchestrator:
        session = None

        async def stream(self, _text):
            await finish_dispatch.wait()
            yield DispatchResult(action="done")

        async def steer(self, _text):
            return None

        async def follow_up(self, _text):
            return None

    eof_terminal = EofTerminal()
    eof_result = await terminal_module._consume_dispatch_with_runtime_input(
        WaitOrchestrator(), "run", eof_terminal, object()
    )
    assert eof_result.action == "done"
    assert eof_terminal.calls == 1

    # 2. KeyboardInterrupt from runtime input cancels active dispatch and propagates.
    dispatch_cancelled = False

    class CtrlCTerminal:
        def __init__(self) -> None:
            self.console = ConsoleStub()
            self.started = asyncio.Event()

        async def prompt_runtime_control(self, _session):
            await self.started.wait()
            raise KeyboardInterrupt

        def show_event(self, _event) -> None:
            return None

        def show_run_summary(self, _session) -> None:
            return None

        def suspend_runtime_input(self) -> None:
            return None

    class BlockingOrchestrator:
        session = None

        def __init__(self, started: asyncio.Event) -> None:
            self.started = started

        async def stream(self, _text):
            self.started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                nonlocal dispatch_cancelled
                dispatch_cancelled = True
                raise
            yield DispatchResult()

        async def steer(self, _text):
            return None

        async def follow_up(self, _text):
            return None

    ctrl_c_terminal = CtrlCTerminal()
    with pytest.raises(KeyboardInterrupt):
        await terminal_module._consume_dispatch_with_runtime_input(
            BlockingOrchestrator(ctrl_c_terminal.started), "run", ctrl_c_terminal, object()
        )
    assert dispatch_cancelled is True

    # 3. Dispatch exception propagates and cleans up pending listener without hanging.
    listener_cleaned = False

    class ExceptionCleanupTerminal:
        def __init__(self) -> None:
            self.console = ConsoleStub()
            self.listening = asyncio.Event()

        async def prompt_runtime_control(self, _session):
            self.listening.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                nonlocal listener_cleaned
                listener_cleaned = True
                raise

        def show_event(self, _event) -> None:
            return None

        def show_run_summary(self, _session) -> None:
            return None

        def suspend_runtime_input(self) -> None:
            return None

    class ExplodingOrchestrator:
        session = None

        def __init__(self, listening: asyncio.Event) -> None:
            self.listening = listening

        async def stream(self, _text):
            await self.listening.wait()
            raise RuntimeError("stream exploded")
            yield DispatchResult()

        async def steer(self, _text):
            return None

        async def follow_up(self, _text):
            return None

    exc_terminal = ExceptionCleanupTerminal()
    with pytest.raises(RuntimeError, match="stream exploded"):
        await terminal_module._consume_dispatch_with_runtime_input(
            ExplodingOrchestrator(exc_terminal.listening), "run", exc_terminal, object()
        )
    assert listener_cleaned is True


@pytest.mark.asyncio
async def test_dispatch_finishing_while_approval_holds_prompt_session_never_hangs():
    class ApprovalRaceTerminal(terminal_module.Terminal):
        def __init__(self) -> None:
            super().__init__(console=ConsoleStub())
            self.started = asyncio.Event()

        async def prompt_runtime_control(
            self, session, message=terminal_module._RUNTIME_PROMPT_MESSAGE
        ):
            del session, message
            self.started.set()
            await self.wait_runtime_input_allowed()
            await asyncio.Future()

    terminal = ApprovalRaceTerminal()

    class RaceOrchestrator:
        session = None

        async def stream(self, _text):
            await terminal.started.wait()
            await terminal.suspend_runtime_input()
            # Dispatch fails/completes before resume_runtime_input() runs.
            yield DispatchResult(degraded=True)

        async def steer(self, _text):
            return None

        async def follow_up(self, _text):
            return None

    result = await asyncio.wait_for(
        terminal_module._consume_dispatch_with_runtime_input(
            RaceOrchestrator(),
            "go",
            terminal,
            SimpleNamespace(prompt_async=lambda *_a, **_k: None),
        ),
        timeout=2.0,
    )
    assert result.degraded is True


@pytest.mark.asyncio
async def test_dynamic_echo_with_rich_markup_brackets_stays_plain_text_and_readable(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    project.mkdir()
    app = build_application(
        state_root=tmp_path / "state",
        credentials=MemoryCredentialStore(),
        id_source=FixedIdSource(),
    )
    identity = app.workspace_service.confirm(app.workspace_service.resolve(project))
    products = build_session_application(
        app,
        identity,
        provider=ScriptedModelProvider(["unused"]),
        model=ModelRef(provider_id="scripted", model_id="test-model"),
    )
    try:
        output = StringIO()
        real_console = Console(file=output, force_terminal=False, color_system=None, width=160)

        class BracketTerminal(terminal_module.Terminal):
            def __init__(self, inputs) -> None:
                super().__init__(console=real_console)
                self._inputs = iter(inputs)

            async def prompt(self, session, message="你 > ", *, default=None):
                del session, message, default
                return next(self._inputs)

        terminal = BracketTerminal(
            [
                "/[/bad]",
                "/workspace edit summary /tmp/[foo]/bar.py",
                "n",
                "/[unclosed",
                "/workspace edit summary 中文输入 [unclosed",
                "n",
                "/status",
                "/exit",
            ]
        )
        monkeypatch.setattr(terminal_module, "Terminal", lambda: terminal)
        monkeypatch.setattr(terminal_module, "PromptSession", lambda: object())
        monkeypatch.setattr(terminal_module, "patch_stdout", nullcontext)

        code = await terminal_module.run_repl(products.orchestrator, session=products.session)
        assert code == 0

        # Also test error event, tool name with brackets, and yellow closed input on real Console.
        terminal.show_event(
            AgentEvent(
                type="tool.status",
                event_id="evt_t",
                session_id="ses_1",
                turn_id="turn_1",
                sequence=1,
                payload={"name": "tool[/bad]", "status": "running", "ordinal": 1, "total": 1},
            )
        )
        terminal.show_event(
            AgentEvent(
                type="error",
                event_id="evt_e",
                session_id="ses_1",
                turn_id="turn_1",
                sequence=2,
                payload={"message": "动态错误 /[/bad] [unclosed"},
            )
        )
        assert terminal_module._closed_input(terminal) == 2

        rendered = output.getvalue()
        assert "未知命令：/[/bad]" in rendered
        assert "/tmp/[foo]/bar.py" in rendered
        assert "未知命令：/[unclosed" in rendered
        assert "中文输入 [unclosed" in rendered
        assert "tool[/bad]" in rendered
        assert "动态错误 /[/bad] [unclosed" in rendered
        assert "输入已关闭，未执行待确认操作。" in rendered
        assert "运行状态：" in rendered
        assert "再见。" in rendered
        assert "Traceback" not in rendered
    finally:
        products.persistence.store_session.close()


@pytest.mark.asyncio
async def test_runtime_control_vs_ordinary_input_across_idle_running_and_approval_modes(
    tmp_path,
):
    assert (
        terminal_module._RUNTIME_PROMPT_MESSAGE
        == "运行中 · Enter 纠偏 · Alt+Enter 追加 · Ctrl+C 取消 > "
    )
    assert "Ctrl+C" in terminal_module._CTRL_C_SCOPE_HINT
    assert "Enter" in terminal_module._IDLE_KEYS_HINT
    assert "Ctrl+C" in terminal_module._IDLE_KEYS_HINT
    assert "Enter" in terminal_module._APPROVAL_KEYS_HINT
    assert "Ctrl+C" in terminal_module._APPROVAL_KEYS_HINT

    project = tmp_path / "project"
    project.mkdir()
    app = build_application(
        state_root=tmp_path / "state",
        credentials=MemoryCredentialStore(),
        id_source=FixedIdSource(),
    )
    identity = app.workspace_service.confirm(app.workspace_service.resolve(project))
    provider = ScriptedModelProvider(["idle answer"])
    products = build_session_application(
        app,
        identity,
        provider=provider,
        model=ModelRef(provider_id="scripted", model_id="test-model"),
    )
    try:
        # Mode 1: Idle REPL runs local commands and refuses /stop locally without model call.
        await products.orchestrator.dispatch("seed task")
        assert products.commands.execute("/status").lines
        assert "attach" in products.commands.execute("/stop").lines[0]
        assert len(provider.stream_calls) == 1

        # Mode 2: Running REPL intercepts /exit, /new, /accept, /stop locally while letting clear
        # paths and ordinary text steer/follow_up once, preserving subsequent queueing semantics.
        steered: list[str] = []
        followed: list[str] = []
        release_run = asyncio.Event()

        class FourModeRuntimeTerminal(terminal_module.Terminal):
            def __init__(self) -> None:
                super().__init__(console=ConsoleStub())
                self.inputs = [
                    ("steer", "/exit"),
                    ("steer", "/new"),
                    ("steer", "/accept"),
                    ("steer", "/stop"),
                    ("steer", "/tmp/a.py 解释一下"),
                    ("follow_up", "then summarize"),
                ]

            async def prompt_runtime_control(
                self, session, message=terminal_module._RUNTIME_PROMPT_MESSAGE
            ):
                del session
                assert message == "运行中 · Enter 纠偏 · Alt+Enter 追加 · Ctrl+C 取消 > "
                if self.inputs:
                    return self.inputs.pop(0)
                release_run.set()
                await asyncio.Future()

        class SpyOrchestrator:
            session = products.session
            command_service = products.commands
            run_active = True

            async def stream(self, _text):
                await release_run.wait()
                yield DispatchResult()

            async def steer(self, text):
                steered.append(text)

            async def follow_up(self, text, *, require_active: bool = False):
                assert require_active is True
                followed.append(text)

        rt_terminal = FourModeRuntimeTerminal()
        await terminal_module._consume_dispatch_with_runtime_input(
            SpyOrchestrator(),
            "running prompt",
            rt_terminal,
            SimpleNamespace(prompt_async=lambda *_a, **_k: None),
        )

        assert steered == ["/tmp/a.py 解释一下"]
        assert followed == ["then summarize"]
        assert rt_terminal.pending_runtime_input == terminal_module.PendingRuntimeInput(
            text="/exit", mode="steer", committed=True
        )
        assert [rt_terminal.consume_pending_runtime_input() for _ in range(5)] == [
            terminal_module.PendingRuntimeInput(text="/exit", mode="steer", committed=True),
            terminal_module.PendingRuntimeInput(text="/new", mode="steer", committed=True),
            terminal_module.PendingRuntimeInput(text="/accept", mode="steer", committed=True),
            terminal_module.PendingRuntimeInput(text="/stop", mode="steer", committed=True),
            None,
        ]
        # Task from idle run was never accepted/modified by runtime /accept.
        task = products.tasks.get(products.persistence.current_task_run_id)
        assert task is not None and task.status.value == "ready_for_acceptance"

        # Mode 3: Approval mode denies /exit, /new, /accept, /stop, and ordinary text without
        # executing commands or sending chat.
        for control_text in ("/exit", "/new", "/accept", "/stop", "ordinary steering"):
            approval_terminal = ScriptedTerminal([control_text])
            port = terminal_module.TerminalApprovalPort(approval_terminal, object())
            decision = await port.request(
                ToolApprovalRequest(
                    call_id="c_mode",
                    effect=ToolEffect.PERSISTENT_WRITE,
                    preview=("预览",),
                )
            )
            assert decision.approved is False
            assert any(
                "审批按键：" in line and "Enter" in line and "Ctrl+C" in line
                for line in approval_terminal.console.lines
            )
            assert any("审批确认模式" in line for line in approval_terminal.console.lines)
    finally:
        products.persistence.store_session.close()


@pytest.mark.asyncio
async def test_prompt_session_key_bindings_for_enter_alt_enter_ctrl_c_and_eof():
    esc = chr(27)
    ctrl_c = chr(3)
    ctrl_d = chr(4)
    with create_pipe_input() as pipe:
        prompt_session = PromptSession(
            input=pipe,
            output=PlainTextOutput(StringIO()),
        )
        terminal = terminal_module.Terminal(console=ConsoleStub())

        task_enter = asyncio.create_task(terminal.prompt_runtime_control(prompt_session))
        await asyncio.sleep(0)
        pipe.send_text("steer line\r")
        assert await asyncio.wait_for(task_enter, timeout=2.0) == ("steer", "steer line")

        task_alt_enter = asyncio.create_task(terminal.prompt_runtime_control(prompt_session))
        await asyncio.sleep(0)
        pipe.send_text(f"follow line{esc}\r")
        assert await asyncio.wait_for(task_alt_enter, timeout=2.0) == (
            "follow_up",
            "follow line",
        )

        loop = asyncio.get_running_loop()
        loop.call_soon(pipe.send_text, ctrl_c)
        with pytest.raises(KeyboardInterrupt):
            await asyncio.wait_for(terminal.prompt_runtime_control(prompt_session), timeout=2.0)

        task_eof = asyncio.create_task(terminal.prompt_runtime_control(prompt_session))
        await asyncio.sleep(0)
        pipe.send_text(ctrl_d)
        with pytest.raises(EOFError):
            await asyncio.wait_for(task_eof, timeout=2.0)


@pytest.mark.asyncio
async def test_repl_abandon_confirmation_binds_pinned_task_and_version(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    app = build_application(
        state_root=tmp_path / "state",
        credentials=MemoryCredentialStore(),
        id_source=FixedIdSource(),
    )
    identity = app.workspace_service.confirm(app.workspace_service.resolve(project))
    products = build_session_application(
        app,
        identity,
        provider=ScriptedModelProvider(["task done"]),
        model=ModelRef(provider_id="scripted", model_id="test-model"),
    )
    try:
        await products.orchestrator.dispatch("start task")
        task_id = products.persistence.current_task_run_id
        assert task_id is not None

        terminal = ScriptedTerminal(["/task abandon", "y", "/exit"])
        install_terminal(monkeypatch, terminal)
        code = await terminal_module.run_repl(products.orchestrator, session=products.session)

        assert code == 0
        assert any("确认放弃任务" in prompt and "v2" in prompt for prompt in terminal.prompts)
        with OperationalStore(app.data_root.root).open(StoreOpenMode.READ_ONLY) as handle:
            reloaded = SqliteOperationalJournal(handle).get_task_run(identity.workspace_id, task_id)
            assert reloaded is not None and reloaded.status.value == "abandoned"
    finally:
        products.persistence.store_session.close()


@pytest.mark.asyncio
async def test_runtime_input_queue_preserves_multiple_stashed_inputs_in_order(monkeypatch):
    dispatches: list[str] = []

    class MultiStashOrchestrator:
        def __init__(self) -> None:
            self.session = None
            self.run_active = True

        async def stream(self, text):
            dispatches.append(text)
            if text == "/exit":
                yield DispatchResult(action="exit")
                return
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            yield DispatchResult()

        async def steer(self, _text):
            raise AssertionError("control and ambiguous slash inputs must not steer")

        async def follow_up(self, _text, *, require_active: bool = False):
            del require_active
            raise AssertionError("follow_up after turn end must stash, not queue")

    class MultiStashTerminal(terminal_module.Terminal):
        def __init__(self) -> None:
            super().__init__(console=ConsoleStub())
            self.idle_prompts: list[tuple[str, str | None]] = []
            self.idle_answers = [
                "first run",
                "confirmed /status",
                "confirmed /ambig",
                "confirmed tail",
                "/exit",
            ]
            self.runtime_inputs = [
                ("steer", "/status"),
                ("steer", "/ambig"),
                ("follow_up", "tail input"),
            ]

        async def prompt(self, session, message="你 > ", *, default=None):
            del session
            self.idle_prompts.append((message, default))
            if not self.idle_answers:
                raise EOFError
            return self.idle_answers.pop(0)

        async def prompt_runtime_control(
            self, session, message=terminal_module._RUNTIME_PROMPT_MESSAGE
        ):
            del session, message
            if self.runtime_inputs:
                mode, raw_text = self.runtime_inputs.pop(0)
                if not self.runtime_inputs:
                    # Let the first dispatch finish before this last input is processed.
                    await asyncio.sleep(0)
                    await asyncio.sleep(0)
                return mode, raw_text
            await asyncio.Future()

    terminal = MultiStashTerminal()
    monkeypatch.setattr(terminal_module, "Terminal", lambda: terminal)
    monkeypatch.setattr(
        terminal_module,
        "PromptSession",
        lambda: SimpleNamespace(prompt_async=lambda *_a, **_k: None),
    )
    monkeypatch.setattr(terminal_module, "patch_stdout", nullcontext)

    code = await terminal_module.run_repl(
        MultiStashOrchestrator(),
        session=Session(session_id="s"),
    )

    assert code == 0
    assert dispatches == [
        "first run",
        "confirmed /status",
        "confirmed /ambig",
        "confirmed tail",
        "/exit",
    ]
    assert terminal.idle_prompts == [
        ("你 > ", None),
        ("你 > ", "/status"),
        ("你 > ", "/ambig"),
        ("你 > ", "tail input"),
        ("你 > ", None),
    ]


@pytest.mark.asyncio
async def test_repl_shows_idle_key_hint_in_place_without_repeating_on_blank_enter(monkeypatch):
    terminal = ScriptedTerminal(["", "   ", "/status", KeyboardInterrupt(), "/exit"])
    install_terminal(monkeypatch, terminal)
    orchestrator = OrchestratorStub(
        {"/status": None, "/exit": "exit"}, session=Session(session_id="s")
    )

    code = await terminal_module.run_repl(orchestrator, session=orchestrator.session)

    assert code == 0
    assert terminal.console.lines[1].startswith("停止优先：")
    assert terminal.console.lines.count(terminal_module._IDLE_KEYS_HINT) == 3
    assert "Enter" in terminal_module._IDLE_KEYS_HINT
    assert "Ctrl+C" in terminal_module._IDLE_KEYS_HINT

"""UI-independent command use cases."""

from __future__ import annotations

from morrow.application.command_catalog import (
    format_repl_help,
    resolve_attach_command,
    resolve_repl_command,
    short_id,
)
from morrow.application.command_types import (
    CommandResult,
    RecoveryCommandRequest,
    TaskMutationCommandRequest,
)
from morrow.application.configuration import ConfigurationCommand, render_configuration_preview
from morrow.application.learning.interaction import LearningCommandMixin
from morrow.application.preferences.tool import (
    ManagePreferenceOperation,
    ManagePreferencesArguments,
    PreferenceManagementService,
)
from morrow.application.tasks import TaskCommandError, TaskCommandResult
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.capabilities import (
    AccessScope,
    ApprovalMode,
    PermissionPreset,
    PermissionProfile,
    ProcessIsolation,
)
from morrow.core.domain import SessionHealth, TaskRunStatus
from morrow.core.permissions import UNCONFINED_HOST_WARNING
from morrow.core.recovery import RecoveryReportStatus, RecoveryResolution

_TASK_OPERATIONS = frozenset({"show", "new", "accept", "cancel", "abandon", "resume", "retry"})
_TASK_TERMINAL_CLEAR = frozenset(
    {TaskRunStatus.ACCEPTED, TaskRunStatus.ABANDONED, TaskRunStatus.CANCELLED}
)


def _permission_preset_label(profile: PermissionProfile) -> str:
    for preset in PermissionPreset:
        if PermissionProfile.from_preset(preset) == profile:
            return preset.value
    return (
        f"{profile.access_scope.value}/"
        f"{profile.approval_mode.value}/"
        f"{profile.process_isolation.value}"
    )


class CommandService(LearningCommandMixin):
    def __init__(
        self,
        *,
        session,
        identity,
        project_store,
        config_service=None,
        task_service=None,
        api=None,
        id_source=None,
        preference_service: PreferenceManagementService | None = None,
    ) -> None:
        self.session = session
        self.identity = identity
        self.project_store = project_store
        self.config_service = config_service
        self.task_service = task_service
        self.api = api
        self.id_source = id_source
        self.preference_service = preference_service

    def _next_command_id(self) -> str | None:
        return self.id_source.new_id("cmd") if self.id_source is not None else None

    def _ensure_workspace_writable(self, *, preferences: bool = False) -> None:
        if self.session.read_only:
            raise RuntimeError("当前工作空间状态不可安全加载，已禁止持久化操作")
        if preferences and self.session.workspace_preferences_read_only:
            raise RuntimeError("工作空间 Preferences 不可安全加载，已禁止覆盖")

    def reset_session(self, session_id: str) -> None:
        self.session.reset(session_id)

    def reset_profile(self):
        self._ensure_workspace_writable()
        if self.config_service is None:
            raise RuntimeError("配置服务尚未就绪")
        return self.config_service.apply_command(
            ConfigurationCommand(scope="workspace", target="profile", operation="reset")
        )

    def apply_preferences(self, arguments: ManagePreferencesArguments):
        if self.preference_service is None:
            raise RuntimeError("Preference 服务尚未就绪")
        if arguments.scope == "workspace":
            self._ensure_workspace_writable(preferences=True)
        return self.preference_service.apply_with_session_sync(
            arguments,
            command_id=self._next_command_id(),
        )

    def _preference_command(self, parts: list[str]) -> CommandResult:
        if len(parts) == 1 or (len(parts) > 1 and parts[1].casefold() == "list"):
            if len(parts) > 3:
                return CommandResult(["用法：/preferences list [global|workspace]"])
            if self.preference_service is None:
                return CommandResult(["Preference 服务尚未就绪。"])
            scope = parts[2] if len(parts) > 2 else "workspace"
            try:
                entries = self.preference_service.queries.list(scope)
            except Exception as exc:
                return CommandResult([f"Preference 查询失败：{exc}"])
            lines = [f"{scope} Preferences：{len(entries)} 条"]
            lines.extend(
                f"{entry.preference_id}\t{entry.status.value}\t{entry.statement}"
                for entry in entries
            )
            return CommandResult(lines)
        operation = parts[1].casefold()
        if operation == "show":
            if len(parts) != 4:
                return CommandResult(["用法：/preferences show [global|workspace] [preference_id]"])
            if self.preference_service is None:
                return CommandResult(["Preference 服务尚未就绪。"])
            scope, preference_id = parts[2], parts[3]
            try:
                entry = self.preference_service.queries.get(
                    scope, preference_id, include_deleted=True
                )
            except Exception as exc:
                return CommandResult([f"Preference 查询失败：{exc}"])
            return CommandResult(
                [
                    f"{entry.preference_id}\t{entry.status.value}\t{entry.statement}"
                    if entry is not None
                    else "Preference 不存在。"
                ]
            )
        if operation not in {"add", "replace", "remove", "enable", "disable"}:
            return CommandResult(
                [
                    "用法：/preferences [list [scope]|show scope id|"
                    "add scope statement|replace scope id statement|remove/enable/disable scope id]"
                ]
            )
        if len(parts) < 4:
            return CommandResult([f"/preferences {operation} 需要作用域和目标。"])
        scope = parts[2]
        if operation == "add":
            statement = " ".join(parts[3:])
            item = ManagePreferenceOperation(operation=operation, statement=statement)
        elif operation == "replace":
            if len(parts) < 5:
                return CommandResult(["/preferences replace 需要 preference_id 和 statement。"])
            item = ManagePreferenceOperation(
                operation=operation,
                preference_id=parts[3],
                statement=" ".join(parts[4:]),
            )
        else:
            if len(parts) != 4:
                return CommandResult([f"/preferences {operation} 需要一个 preference_id。"])
            item = ManagePreferenceOperation(operation=operation, preference_id=parts[3])
        if self.preference_service is None:
            return CommandResult(["Preference 服务尚未就绪。"])
        try:
            arguments = ManagePreferencesArguments(scope=scope, operations=(item,))
            preview = self.preference_service.preflight(arguments)
        except Exception as exc:
            return CommandResult([f"Preference 操作无效：{exc}"])
        return CommandResult(list(preview), action="preference_preview", value=arguments)

    def arm_full_access_grant(self) -> None:
        profile = self.session.permission_profile
        if (
            profile.access_scope is not AccessScope.FULL_ACCESS
            or profile.approval_mode is not ApprovalMode.MANUAL
            or profile.process_isolation is not ProcessIsolation.HOST
        ):
            raise RuntimeError("只有 full-access-manual 预设支持本地 Host 权限授予")
        if self.session.read_only:
            raise RuntimeError("当前工作空间不可安全写入，无法授予权限")
        self.session.pending_full_access_grant = True

    def _grant_command(self, parts: list[str] | None = None) -> CommandResult:
        if parts is not None and len(parts) != 1:
            return CommandResult(["用法：/grant（不接受额外参数）"])
        profile = self.session.permission_profile
        if (
            profile.access_scope is not AccessScope.FULL_ACCESS
            or profile.approval_mode is not ApprovalMode.MANUAL
            or profile.process_isolation is not ProcessIsolation.HOST
        ):
            return CommandResult(["当前回合不是 full-access-manual，未授予任何额外权限。"])
        if self.session.read_only:
            return CommandResult(["当前工作空间不可安全写入，无法授予权限。"])
        if self.session.pending_full_access_grant:
            return CommandResult(["下一次前台 AgentRun 已有待确认的 Host 权限授予。"])
        return CommandResult(
            [
                UNCONFINED_HOST_WARNING,
                "确认后仅为下一次前台 AgentRun 授予 unconfined_host_process；每条 Host 命令仍需单独手动审批。",
            ],
            action="arm_full_access_grant",
        )

    def _recovery_command(self, parts: list[str]) -> CommandResult:
        operation = parts[1].casefold() if len(parts) > 1 else "show"
        usage = "用法：/recovery [show|ack <item_id>|abort [item_id]|quarantine|resume]"
        aliases = {
            "ack": RecoveryResolution.ACKNOWLEDGE,
            "acknowledge": RecoveryResolution.ACKNOWLEDGE,
            "abort": RecoveryResolution.ABORT,
            "quarantine": RecoveryResolution.QUARANTINE,
            "resume": RecoveryResolution.RESUME,
        }
        if operation == "show":
            if len(parts) > 2:
                return CommandResult([usage])
        elif operation == "retry":
            if len(parts) > 3:
                return CommandResult([usage])
            return CommandResult(
                ["Recovery 暂不支持无损 linked retry；请使用 abort 或 quarantine。"]
            )
        else:
            resolution = aliases.get(operation)
            if resolution is None:
                return CommandResult(
                    ["用法：/recovery [show|ack|abort|quarantine|resume] [item_id]"]
                )
            if len(parts) > 3:
                return CommandResult([usage])
            item_id = parts[2] if len(parts) > 2 else None
            if resolution is RecoveryResolution.RESUME and item_id is not None:
                return CommandResult(["resume 是报告级操作，不接受 item_id。"])
            if resolution is RecoveryResolution.ACKNOWLEDGE and item_id is None:
                return CommandResult(["ack 需要 item_id；请先执行 /recovery 查看待处理项。"])
            if resolution is RecoveryResolution.QUARANTINE and item_id is not None:
                return CommandResult(["quarantine 是报告级操作，不接受 item_id。"])

        if self.api is None:
            return CommandResult(["Recovery 服务尚未就绪。"])
        reports = self.api.list_recovery(self.session.session_id)
        report = next(
            (item for item in reversed(reports) if item.status is RecoveryReportStatus.OPEN), None
        )
        if report is None:
            return CommandResult(["当前没有待处理的 Recovery 报告。"])
        if operation == "show":
            lines = [f"Recovery 报告：{report.report_id}", f"状态：{report.status.value}"]
            if not report.items:
                lines.append("没有未闭合的工具项；可执行 /recovery resume。")
            for item in report.items:
                allowed = ", ".join(value.value for value in item.allowed_resolutions)
                item_resolution = item.resolution.value if item.resolution is not None else "open"
                lines.append(
                    f"{item.item_id} {item.tool_name}：{item.classification.value}；"
                    f"resolution={item_resolution}；可选={allowed}"
                )
            return CommandResult(lines)
        resolution = aliases[operation]
        item_id = parts[2] if len(parts) > 2 else None
        return CommandResult(
            [f"将对 Recovery 报告执行 {resolution.value}。"],
            action="resolve_recovery",
            value=RecoveryCommandRequest(report.report_id, resolution, item_id),
        )

    def resolve_recovery(self, request: RecoveryCommandRequest):
        if self.api is None:
            raise RuntimeError("Recovery 服务尚未就绪")
        report = self.api.get_recovery(request.report_id)
        if report is None:
            raise RuntimeError("Recovery 报告不存在")
        committer = self.session.committer
        writer = getattr(committer, "writer", None)
        return self.api.resolve_recovery(
            report,
            command_id=self._next_command_id(),
            resolution=request.resolution,
            item_id=request.item_id,
            log=self.session.log,
            writer=writer,
            close_all=request.resolution is RecoveryResolution.ABORT and request.item_id is None,
        ).value

    def _help_command(self, parts: list[str], _raw: str) -> CommandResult:
        if len(parts) == 1:
            return CommandResult(format_repl_help())
        if len(parts) == 2:
            return CommandResult(format_repl_help(parts[1]))
        return CommandResult(["用法：/help [all|<命令>]"])

    def _compact_command(self, parts: list[str], raw: str) -> CommandResult:
        instructions = raw.strip()[len(parts[0]) :].strip()
        if len(instructions) > 512:
            return CommandResult(["/compact 的说明不能超过 512 个字符。"])
        return CommandResult(
            ["正在请求空闲 Session 的上下文压缩。"],
            action="compact",
            value=instructions,
        )

    def _exit_command(self, parts: list[str], _raw: str) -> CommandResult:
        if len(parts) != 1:
            return CommandResult(["用法：/exit（不接受额外参数）"])
        if self.session.persisted:
            return CommandResult(["正在退出。已保存的对话会保留。"], action="exit")
        return CommandResult(["正在退出。"], action="exit")

    def _new_command(self, parts: list[str], _raw: str) -> CommandResult:
        if len(parts) != 1:
            return CommandResult(["用法：/new（不接受额外参数）"])
        if self.session.persisted:
            if self.session.health is SessionHealth.NEEDS_RECOVERY:
                return CommandResult(
                    ["当前会话有未结束的工作，需要先恢复或如实关闭后才能新建会话。"]
                )
            return CommandResult(["已准备新的独立会话。"], action="new")
        if self.session.dirty:
            return CommandResult(
                ["当前会话有未保存的进程内对话，需要明确确认丢弃。"], action="discard_new"
            )
        return CommandResult(["已准备新的独立会话。"], action="new")

    def _has_open_recovery(self) -> bool:
        if self.api is None:
            return False
        getter = getattr(self.api, "list_recovery", None)
        if not callable(getter):
            return False
        try:
            reports = getter(self.session.session_id)
        except (ApplicationError, RuntimeError, ValueError):
            return False
        return any(item.status is RecoveryReportStatus.OPEN for item in reports)

    def _runtime_status(self, *, open_recovery: bool) -> str:
        if self.session.health is SessionHealth.NEEDS_RECOVERY or open_recovery:
            return "待恢复（存在未闭合运行）"
        if self.session.log.has_active_turn:
            return "有未结束回合"
        durable_runtime = getattr(self.session, "durable_runtime", None)
        agent_run_id = (
            getattr(durable_runtime, "current_agent_run_id", None)
            if durable_runtime is not None
            else None
        ) or getattr(self.session, "latest_run_id", None)
        if (
            agent_run_id is not None
            and self.api is not None
            and callable(getattr(self.api, "get_agent_run_observation", None))
        ):
            try:
                observation = self.api.get_agent_run_observation(agent_run_id)
            except (ApplicationError, RuntimeError, ValueError):
                observation = None
            if observation is not None and observation.session_id == self.session.session_id:
                if observation.terminal_metrics is not None:
                    return f"已结束（{observation.terminal_metrics.finish_reason.value}）"
                return "运行状态未知（尚无终态运行指标）"
        metrics = getattr(self.session, "latest_metrics", None)
        if (
            metrics is not None
            and getattr(metrics, "finish_reason", None) not in {None, "", "unknown"}
            and (
                not self.session.persisted
                or getattr(metrics, "execution_finished", False)
                or (agent_run_id is not None and getattr(metrics, "run_id", None) == agent_run_id)
            )
        ):
            return f"已结束（{metrics.finish_reason}）"
        return "运行状态未知"

    def _status_command(self, parts: list[str], _raw: str) -> CommandResult:
        if len(parts) != 1:
            return CommandResult(["用法：/status（不接受额外参数）"])
        workspace_capability = getattr(self.session, "workspace_capability", None)
        is_read_only = bool(
            self.session.read_only
            or self.session.health is SessionHealth.READ_ONLY
            or getattr(workspace_capability, "read_only", False)
        )
        workspace_label = (
            f"{self.identity.display_name}（只读）" if is_read_only else self.identity.display_name
        )
        session_short = short_id(self.session.session_id)
        lifecycle_note = (
            ""
            if self.session.lifecycle.value == "active"
            else f"（{self.session.lifecycle.value}）"
        )
        if is_read_only:
            persistence_state = (
                "已保存（只读，禁止写入）"
                if self.session.persisted
                else "未持久化（只读，禁止写入）"
            )
        elif self.session.persisted:
            persistence_state = "已保存"
        elif self.session.dirty:
            persistence_state = "未持久化（有进程内对话）"
        else:
            persistence_state = "未持久化（干净）"

        open_recovery = self._has_open_recovery()
        if self.session.health is SessionHealth.NEEDS_RECOVERY or open_recovery:
            recovery_state = "待恢复（请先用 /recovery 查看）"
        elif self.session.health is SessionHealth.QUARANTINED:
            recovery_state = "已隔离"
        elif is_read_only:
            recovery_state = "只读受限"
        else:
            recovery_state = "正常（无需恢复）"

        current_task = self._current_task()
        if current_task is not None:
            task_label = (
                f"{short_id(current_task.task_run_id)}"
                f"（{current_task.status.value} · v{current_task.row_version}）"
            )
        elif (
            self.session.durable_runtime is not None
            and self.session.durable_runtime.current_task_run_id is not None
        ):
            task_label = short_id(self.session.durable_runtime.current_task_run_id)
        else:
            task_label = "无"

        preset_label = _permission_preset_label(self.session.permission_profile)
        if self.session.pending_full_access_grant:
            preset_label += "（已就绪下轮 Host 授权）"
        runtime_state = self._runtime_status(open_recovery=open_recovery)

        return CommandResult(
            [
                f"工作区：{workspace_label}",
                f"会话短号：{session_short}{lifecycle_note}",
                f"保存状态：{persistence_state}",
                f"恢复状态：{recovery_state}",
                f"当前任务：{task_label}",
                f"权限预设：{preset_label}",
                f"运行状态：{runtime_state}",
            ]
        )

    def _workspace_command(self, parts: list[str], _raw: str) -> CommandResult:
        sub = parts[1].casefold() if len(parts) > 1 else "show"
        if sub == "reset":
            if len(parts) != 2:
                return CommandResult(["用法：/workspace reset（不接受额外参数）"])
            if self.session.read_only:
                return CommandResult(["当前工作空间状态不可安全加载，无法重置 Profile。"])
            return CommandResult(["Profile 重置需要预览和确认。"], action="reset_profile")
        if sub == "edit":
            if len(parts) < 4:
                return CommandResult(["用法：/workspace edit <field> <value>"])
            if self.session.read_only:
                return CommandResult(["当前工作空间状态不可安全加载，无法编辑 Profile。"])
            if not self.config_service:
                return CommandResult(["配置服务尚未就绪。"])
            try:
                command = ConfigurationCommand(
                    scope="workspace",
                    target="profile",
                    operation="set",
                    path=parts[2],
                    value=" ".join(parts[3:]),
                )
                return CommandResult(
                    render_configuration_preview(command), action="config_preview", value=command
                )
            except (ValueError, RuntimeError) as exc:
                return CommandResult([f"Profile 更新失败：{exc}"])
        if sub == "show" and len(parts) <= 2:
            profile = self.project_store.load_profile(self.identity.workspace_id)
            lines = [
                f"工作空间：{self.identity.display_name}",
                f"路径：{self.identity.path}",
                f"ID：{self.identity.workspace_id}",
            ]
            if profile.value:
                lines.append(f"简介：{profile.value.profile.summary or '未填写'}")
            return CommandResult(lines)
        return CommandResult(["用法：/workspace [show|edit <field> <value>|reset]"])

    def _config_command(self, parts: list[str], _raw: str) -> CommandResult:
        if not self.config_service:
            return CommandResult(["配置服务尚未就绪。"])
        if len(parts) > 1 and parts[1] in {"edit", "reset"}:
            return CommandResult(
                ["Preferences 的 /config edit/reset 已退役；请使用 /preferences 管理原子规则。"]
            )
        return CommandResult(["Preferences 已迁移到 /preferences；Profile 使用 /workspace。"])

    def _computer_command(self, parts: list[str], _raw: str) -> CommandResult:
        return CommandResult([], action="computer_use_picker", value=tuple(parts[1:]))

    def _accept_command(self, parts: list[str], _raw: str) -> CommandResult:
        return self._task_command(["/task", "accept", *parts[1:]])

    def execute(self, raw: str) -> CommandResult:
        parts = raw.strip().split()
        if not parts:
            return CommandResult([])
        token = parts[0]
        spec = resolve_repl_command(token)
        if spec is None:
            if resolve_attach_command(token) is not None:
                return CommandResult(
                    [
                        f"{token} 仅用于 attach 模式；"
                        "本地运行请使用 Ctrl+C 中断，或输入 /help 查看可用命令。"
                    ]
                )
            return CommandResult([f"未知命令：{token}"])
        handlers = {
            "/help": lambda p, r: self._help_command(p, r),
            "/status": lambda p, r: self._status_command(p, r),
            "/compact": lambda p, r: self._compact_command(p, r),
            "/new": lambda p, r: self._new_command(p, r),
            "/exit": lambda p, r: self._exit_command(p, r),
            "/task": lambda p, _r: self._task_command(p),
            "/accept": lambda p, r: self._accept_command(p, r),
            "/workspace": lambda p, r: self._workspace_command(p, r),
            "/preferences": lambda p, _r: self._preference_command(p),
            "/learn": lambda p, _r: self._learn_command(p),
            "/memory": lambda p, _r: self._memory_command(p),
            "/grant": lambda p, _r: self._grant_command(p),
            "/computer": lambda p, r: self._computer_command(p, r),
            "/recovery": lambda p, _r: self._recovery_command(p),
            "/config": lambda p, r: self._config_command(p, r),
        }
        handler = handlers[spec.name]
        return handler(parts, raw)

    def _task_summary(self, task) -> str:
        outcomes = None
        if self.api is not None and callable(getattr(self.api, "list_outcomes", None)):
            try:
                outcomes = self.api.list_outcomes(task.task_run_id)
            except (ApplicationError, RuntimeError, ValueError):
                outcomes = None
        if not outcomes:
            journal = getattr(self.task_service, "journal", None)
            if journal is not None and callable(getattr(journal, "list_task_outcomes", None)):
                try:
                    outcomes = journal.list_task_outcomes(
                        self.identity.workspace_id, task.task_run_id
                    )
                except (RuntimeError, ValueError):
                    outcomes = None
        if outcomes:
            raw_summary = " ".join(str(outcomes[-1].summary or "").split())
            if raw_summary:
                return raw_summary[:80]
        messages = self.session.log.messages_view()
        for message in reversed(messages):
            if getattr(message, "role", None) == "user":
                excerpt = " ".join(str(getattr(message, "content", "") or "").split())
                if excerpt:
                    return excerpt[:60]
        return f"状态 {task.status.value}（尝试 {task.attempt}）"

    def _execute_task_mutation(
        self,
        *,
        operation: str,
        task_run_id: str,
        expected_row_version: int,
        short_task_id: str,
        target_line: str,
    ) -> CommandResult:
        if self.task_service is None:
            return CommandResult(["Task 服务尚未就绪。"])
        command_id = self._next_command_id()
        action_name = "resume" if operation == "retry" else operation
        try:
            if self.api is not None:
                action = getattr(self.api, f"task_{action_name}")
                result = action(
                    task_run_id,
                    command_id=command_id,
                    expected_row_version=expected_row_version,
                )
                task = result.value
            else:
                action = getattr(self.task_service, action_name)
                result = action(
                    task_run_id,
                    command_id=command_id,
                    expected_row_version=expected_row_version,
                )
                task = result.task
        except ApplicationError as exc:
            if exc.code is ApplicationErrorCode.STALE:
                return CommandResult(
                    [
                        f"目标任务 {short_task_id}（v{expected_row_version}）版本已过时，"
                        "请先用 /task 核对后再操作。",
                        f"Task 操作失败：{exc.message}",
                    ]
                )
            return CommandResult([f"Task 操作失败：{exc.message}"])
        except (TaskCommandError, ValueError, RuntimeError) as exc:
            message = str(exc)
            if "stale" in message.casefold() or "version" in message.casefold():
                return CommandResult(
                    [
                        f"目标任务 {short_task_id}（v{expected_row_version}）版本已过时，"
                        "请先用 /task 核对后再操作。",
                        f"Task 操作失败：{message}",
                    ]
                )
            return CommandResult([f"Task 操作失败：{message}"])

        if self.session.durable_runtime is not None:
            active_task_id = None if task.status in _TASK_TERMINAL_CLEAR else task.task_run_id
            self.session.durable_runtime.synchronize_task_projection(active_task_id)

        if self.api is not None and operation == "accept":
            outcomes = self.api.list_outcomes(task.task_run_id)
            latest = outcomes[-1] if outcomes else None
            reviews = (
                self.api.list_learning_reviews(task_outcome_id=latest.outcome_id).items
                if latest is not None
                else ()
            )
            review = reviews[0] if reviews else None
            ui_result = TaskCommandResult(
                "accepted",
                task,
                learning_review_id=(
                    review.review_id
                    if review is not None and review.status.value == "pending"
                    else None
                ),
            )
            if ui_result.learning_review_id is not None:
                return CommandResult(
                    [
                        target_line,
                        f"TaskRun {task.task_run_id}：{task.status.value}",
                        f"已排入 Learning Review：{ui_result.learning_review_id}",
                    ],
                    action="learning_review_pending",
                    value=ui_result,
                )
        return CommandResult(
            [target_line, f"TaskRun {task.task_run_id}：{task.status.value}"],
            value=(TaskCommandResult("accepted", task) if self.api is not None else result),
        )

    def apply_task_command(self, request: TaskMutationCommandRequest) -> CommandResult:
        target_line = (
            f"目标任务：{request.short_id} · 版本 v{request.expected_row_version} · "
            f"摘要：{request.summary}"
        )
        return self._execute_task_mutation(
            operation=request.operation,
            task_run_id=request.task_run_id,
            expected_row_version=request.expected_row_version,
            short_task_id=request.short_id,
            target_line=target_line,
        )

    def _task_command(self, parts: list[str]) -> CommandResult:
        operation = parts[1].casefold() if len(parts) > 1 else "show"
        if operation not in _TASK_OPERATIONS:
            return CommandResult(
                [
                    f"未知 Task 操作：{parts[1]}",
                    "用法：/task [show|new|accept|cancel|abandon|resume|retry]",
                ]
            )
        if len(parts) > 2:
            return CommandResult(["此命令仅作用于前台任务，请先用 /task 核对"])
        if self.task_service is None:
            return CommandResult(["Task 服务尚未就绪。"])
        if operation == "new":
            try:
                command_id = self._next_command_id()
                result = (
                    self.api.task_new(self.session.session_id, command_id=command_id)
                    if self.api is not None
                    else self.task_service.new_task(self.session.session_id, command_id=command_id)
                )
                task = result.value if self.api is not None else result.task
                if self.session.durable_runtime is not None:
                    self.session.durable_runtime.synchronize_task_projection(task.task_run_id)
                ui_result = TaskCommandResult("accepted", task) if self.api is not None else result
                return CommandResult([f"已创建 TaskRun：{task.task_run_id}"], value=ui_result)
            except (TaskCommandError, ValueError, RuntimeError) as exc:
                return CommandResult([f"Task 操作失败：{exc}"])

        current = self._current_task()
        if operation == "show":
            if current is None:
                return CommandResult(["当前没有前台 TaskRun。"])
            summary = self._task_summary(current)
            return CommandResult(
                [
                    f"TaskRun：{current.task_run_id}",
                    f"短号：{short_id(current.task_run_id)}",
                    f"状态：{current.status.value}",
                    f"版本：{current.row_version}",
                    f"尝试：{current.attempt}",
                    f"摘要：{summary}",
                ],
                value=current,
            )
        if current is None:
            return CommandResult(["当前没有可操作的前台 TaskRun。"])
        short_task = short_id(current.task_run_id)
        summary = self._task_summary(current)
        target_line = (
            f"目标任务：{short_task} · 版本 v{current.row_version} · "
            f"状态 {current.status.value} · 摘要：{summary}"
        )
        if operation == "abandon":
            return CommandResult(
                [
                    target_line,
                    f"放弃任务将关闭 {short_task}（v{current.row_version}），请确认后执行。",
                ],
                action="task_abandon_preview",
                value=TaskMutationCommandRequest(
                    task_run_id=current.task_run_id,
                    expected_row_version=current.row_version,
                    operation="abandon",
                    short_id=short_task,
                    summary=summary,
                ),
            )
        return self._execute_task_mutation(
            operation=operation,
            task_run_id=current.task_run_id,
            expected_row_version=current.row_version,
            short_task_id=short_task,
            target_line=target_line,
        )

    async def run_learning_review(self, review_id: str):
        if self.api is None:
            raise RuntimeError("Learning Review 服务尚未就绪")
        return await self.api.run_learning_review(review_id)

    async def retry_learning_review(self, review_id: str):
        if self.api is None:
            raise RuntimeError("Learning Review 服务尚未就绪")
        return await self.api.retry_learning_review(review_id)

    def cancel_learning_review(self, review_id: str):
        if self.api is None:
            raise RuntimeError("Learning Review 服务尚未就绪")
        return self.api.cancel_learning_review(review_id)

    def _current_task(self):
        if self.task_service is None:
            return None
        task_id = (
            self.session.durable_runtime.current_task_run_id
            if self.session.durable_runtime is not None
            else None
        )
        if task_id is None:
            return None
        return self.task_service.get(task_id)

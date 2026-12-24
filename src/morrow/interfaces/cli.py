"""Typer entry point and local provider/model commands."""

from __future__ import annotations

import asyncio
import getpass
import json
import sys
import warnings
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import typer

from morrow.adapters.credentials.environment import environment_credential
from morrow.adapters.registry import DEFAULT_PROVIDER_PRESET, PRESETS
from morrow.adapters.state.operational import OperationalStore
from morrow.adapters.state.preference_yaml import PreferenceYamlStore
from morrow.application.preferences.inbox import PreferenceInboxError
from morrow.application.preferences.queries import PreferenceQueries
from morrow.application.preferences.tool import (
    ManagePreferenceOperation,
    ManagePreferencesArguments,
    PreferenceManagementService,
)
from morrow.application.preferences.writer import PreferenceWriter
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.capabilities import PermissionPreset, PermissionProfile
from morrow.core.credentials import CredentialAccessError
from morrow.core.learning import LearningReviewStatus
from morrow.core.models import (
    GenerationOptions,
    ModelErrorCode,
    ModelProviderError,
    provider_error_message,
)
from morrow.core.permissions import (
    UNCONFINED_HOST_WARNING,
    UNCONFINED_HOST_WARNING_DIGEST,
    CapabilityName,
)
from morrow.core.recovery import RecoveryResolution
from morrow.core.store import StorageError, StorageErrorCode, StoreOpenMode
from morrow.interfaces.approval_cli import approval_app
from morrow.interfaces.attach_cli import register as _register_attach
from morrow.interfaces.changes_cli import changes_app
from morrow.interfaces.cli_support import build_cli_application
from morrow.interfaces.computer_cli import computer_app
from morrow.interfaces.gui_cli import register as _register_gui
from morrow.interfaces.learning_cli import learning_app, memory_app
from morrow.interfaces.management_cli import context_app, management_app
from morrow.interfaces.mcp_cli import mcp_app
from morrow.interfaces.preferences_cli import preference_inbox_app
from morrow.interfaces.serve_cli import register as _register_serve
from morrow.interfaces.skills_cli import skill_app
from morrow.interfaces.workflow_cli import agent_app, workflow_app
from morrow.runtime.tools import ToolExecutionError
from morrow.services.workspace import (
    WorkspaceError,
    WorkspaceWriterLock,
    capture_directory_entity,
)

app = typer.Typer(help="Morrow（承序）工作空间终端 Agent。")
provider_app = typer.Typer(help="Provider 管理。")
model_app = typer.Typer(help="模型查看。")
workspace_app = typer.Typer(help="工作空间管理。")
session_app = typer.Typer(help="Session 生命周期与历史。")
task_app = typer.Typer(help="TaskRun 操作。")
artifact_app = typer.Typer(help="Artifact 查看与保留。")
recovery_app = typer.Typer(help="恢复报告与决策。")
grant_app = typer.Typer(help="Foreground AgentRun 的手动权限授予与撤销。")
state_app = typer.Typer(help="Operational Store 诊断、事件与备份。")
agent_run_app = typer.Typer(help="AgentRun 观测查询。")
preferences_app = typer.Typer(help="Generic Preference 查询与直接生命周期管理。")

app.add_typer(changes_app, name="changes")
app.add_typer(computer_app, name="computer")
app.add_typer(skill_app, name="skill")
app.add_typer(management_app, name="manage")
app.add_typer(context_app, name="context")
app.add_typer(provider_app, name="provider")
app.add_typer(model_app, name="model")
app.add_typer(workspace_app, name="workspace")
app.add_typer(session_app, name="session")
app.add_typer(task_app, name="task")
app.add_typer(artifact_app, name="artifact")
app.add_typer(recovery_app, name="recovery")
app.add_typer(approval_app, name="approval")
app.add_typer(grant_app, name="grant")
app.add_typer(state_app, name="state")
app.add_typer(agent_run_app, name="agent-run")
app.add_typer(preferences_app, name="preferences")
preferences_app.add_typer(preference_inbox_app, name="inbox")
app.add_typer(learning_app, name="learning")
app.add_typer(memory_app, name="memory")
app.add_typer(mcp_app, name="mcp")
app.add_typer(agent_app, name="agent")
app.add_typer(workflow_app, name="workflow")
_register_serve(app)
_register_attach(app)
_register_gui(app)


def _secret() -> str:
    recovery_message = (
        "无法安全读取凭据；请在交互终端中重试，或通过对应 Provider 的环境变量提供凭据。"
    )
    if sys.stdin is None or not sys.stdin.isatty():
        raise CredentialAccessError("secure_input_unavailable", recovery_message)
    try:
        with warnings.catch_warnings():
            # Abort before getpass falls back to reading with echo enabled.
            warnings.simplefilter("error", getpass.GetPassWarning)
            return getpass.getpass("API Key（输入不回显）：")
    except (getpass.GetPassWarning, EOFError, OSError):
        raise CredentialAccessError("secure_input_unavailable", recovery_message) from None


def _preset_option_help() -> str:
    listed = "、".join(PRESETS)
    return f"可用预设：{listed}。完整列表见 provider presets。"


def _echo_credential_error(exc: CredentialAccessError) -> None:
    typer.echo(exc.message, err=True)


def _echo_provider_failure(prefix: str, code: ModelErrorCode) -> None:
    typer.echo(f"{prefix}（{code.value}）：{provider_error_message(code)}", err=True)


@app.callback(invoke_without_command=True)
def root(
    ctx: typer.Context,
    dir: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
    permission_mode: PermissionPreset = typer.Option(
        PermissionPreset.MANUAL,
        "--permission-mode",
        "--mode",
        help="权限预设：manual、auto-safe、auto-sandboxed 或 full-access-manual。",
    ),
    session_id: str | None = typer.Option(
        None, "--session-id", help="恢复指定 Session；不提供时创建新的前台 Session。"
    ),
) -> None:
    if ctx.invoked_subcommand:
        return
    if permission_mode is PermissionPreset.AUTO_SANDBOXED:
        from morrow.adapters.local.sandbox import default_sandbox_backend

        capability = default_sandbox_backend().probe()
        if not capability.supported:
            typer.echo(
                f"Auto Sandboxed 不可用（{capability.reason}）；不会启动交互 Agent，也不会回退到 Host 执行。",
                err=True,
            )
            raise typer.Exit(code=2)
    application = build_cli_application(state_root=state_root)
    global_state = application.global_store.load()
    if global_state.status.value != "ok":
        typer.echo(
            f"全局状态不可安全加载（{global_state.status.value}），已阻止写入；请先恢复或升级。",
            err=True,
        )
        raise typer.Exit(code=2)
    preview = application.workspace_service.preview_open(dir)
    if preview["outcome"] == "invalid_path":
        resolution = application.workspace_service.resolve(dir)
    else:
        if preview["scope_widened"]:
            typer.echo(
                f"提示：输入路径 {preview['canonical_path']} 解析为项目根目录 {preview['resolved_root']}"
            )
        if preview["outcome"] == "revive_removed" and preview["matched_workspace"]:
            matched = preview["matched_workspace"]
            typer.echo(
                f"将恢复已移除的工作空间：{matched['workspace_id']} ({matched['display_name']})"
            )
        if preview["stale_similar_workspaces"]:
            for similar in preview["stale_similar_workspaces"]:
                typer.echo(
                    f"发现同名失效工作空间 {similar['workspace_id']}（原路径：{similar['path']}）；"
                    f"如需保留原历史请执行：morrow workspace relink {similar['workspace_id']} --dir {preview['resolved_root']}"
                )
        resolution = application.workspace_service.resolve(dir)
    if resolution.status == "candidate":
        candidate = resolution.candidate
        typer.echo(f"发现新工作空间：{candidate.display_name} ({candidate.path})")
        if not typer.confirm("确认登记此工作空间？"):
            raise typer.Exit(code=2)
        expected_root = preview.get("resolved_root")
        expected_input_entity = capture_directory_entity(dir)
        expected_entity = capture_directory_entity(Path(expected_root)) if expected_root else None
        identity = application.workspace_service.confirm(
            resolution,
            input_path=dir,
            expected_revision=preview.get("revision"),
            expected_root=expected_root,
            verify_entity=(
                (
                    lambda p: (
                        capture_directory_entity(p) == expected_entity
                        and capture_directory_entity(dir) == expected_input_entity
                    )
                )
                if expected_entity is not None
                else None
            ),
        )
    else:
        identity = resolution.identity
    try:
        expectation = application.workspace_service.capture_identity_expectation(
            identity, input_path=dir
        )
        with WorkspaceWriterLock(application.data_root, identity.workspace_id):
            verified = application.workspace_service.verify_locked_identity(expectation)
            code = _run_workspace(
                application,
                identity=verified,
                permission_profile=PermissionProfile.from_preset(permission_mode),
                resume_session_id=session_id,
            )
    except WorkspaceError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from exc
    except CredentialAccessError as exc:
        _echo_credential_error(exc)
        raise typer.Exit(code=2) from None
    raise typer.Exit(code=code)


@app.command("run")
def run_headless(
    prompt_arg: str | None = typer.Argument(
        None,
        metavar="[PROMPT]",
        help="普通任务提示词（与 --prompt 二选一；不支持 /accept 等本地命令）。",
    ),
    prompt_option: str | None = typer.Option(
        None,
        "--prompt",
        help="普通任务提示词（与位置参数 [PROMPT] 二选一；不支持本地命令）。",
    ),
    workspace: Path | None = typer.Option(
        None,
        "--workspace",
        help="已注册工作区路径（必填；headless 模式不触发交互式登记确认）。",
    ),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
    permission_mode: PermissionPreset = typer.Option(
        PermissionPreset.MANUAL,
        "--permission-mode",
        "--mode",
        help="权限预设；需要审批的工具在 headless 模式下默认拒绝。",
    ),
    resume_session_id: str | None = typer.Option(
        None, "--resume-session-id", "--session-id", help="恢复指定 Session。"
    ),
    reasoning_effort: str | None = typer.Option(
        None,
        "--reasoning-effort",
        help="模型思考强度：none、minimal、low、medium、high、xhigh 或 max。",
    ),
    run_timeout_seconds: float | None = typer.Option(
        None, "--run-timeout-seconds", help="宿主提供的本次运行总时限（秒）。"
    ),
    diagnostic_log: Path | None = typer.Option(
        None, "--diagnostic-log", help="将脱敏运行诊断持续写入 JSONL 文件。"
    ),
) -> None:
    """非交互运行单次普通提示，仅向 stdout 输出 schema_version=2 的 JSONL 记录。"""

    def _reject(detail: str) -> typer.Exit:
        typer.echo(f"headless_outcome=start_rejected: {detail}", err=True)
        return typer.Exit(code=2)

    if workspace is None:
        raise _reject("headless run requires an explicit --workspace")
    if prompt_arg is not None and prompt_option is not None:
        raise _reject("provide the prompt either as an argument or with --prompt")
    prompt = prompt_option if prompt_option is not None else prompt_arg
    if prompt is None or not prompt.strip():
        raise _reject("headless run requires an explicit prompt")
    from morrow.application.command_catalog import validate_headless_prompt

    if (prompt_error := validate_headless_prompt(prompt)) is not None:
        raise _reject(prompt_error)
    if reasoning_effort is not None:
        try:
            GenerationOptions(reasoning_effort=reasoning_effort)
        except ValueError:
            raise _reject("invalid --reasoning-effort") from None
    if run_timeout_seconds is not None:
        from morrow.runtime.deadline import RunDeadline

        try:
            RunDeadline.from_seconds(run_timeout_seconds)
        except ValueError:
            raise _reject("invalid --run-timeout-seconds") from None
    from morrow.interfaces.headless_cli import run

    run(
        prompt=prompt,
        workspace=workspace,
        state_root=state_root,
        permission_mode=permission_mode,
        resume_session_id=resume_session_id,
        reasoning_effort=reasoning_effort,
        run_timeout_seconds=run_timeout_seconds,
        diagnostic_log=diagnostic_log,
    )


def _run_workspace(
    application,
    identity,
    *,
    permission_profile: PermissionProfile,
    resume_session_id: str | None = None,
) -> int:
    from prompt_toolkit import PromptSession

    from morrow.bootstrap import (
        bind_offline_workflow_tools,
        build_computer_use_lifecycle,
        build_session_application,
    )
    from morrow.interfaces.terminal import Terminal, TerminalApprovalPort, run_repl

    if not application.provider_service.current_model():
        typer.echo("尚未配置模型，开始 Provider 引导。")
        preset = PRESETS[DEFAULT_PROVIDER_PRESET]
        secret = None if environment_credential(preset["provider_id"]) else _secret()
        try:
            application.provider_service.add(DEFAULT_PROVIDER_PRESET, secret)
        except CredentialAccessError as exc:
            _echo_credential_error(exc)
            raise typer.Exit(code=2) from None
        except Exception as exc:
            typer.echo(f"Provider 配置失败：{type(exc).__name__}", err=True)
            raise typer.Exit(code=2) from exc
    inspection = application.workspace_state_service.inspect(identity.workspace_id)
    profile_result = inspection.profile
    read_only_workspace = inspection.read_only
    if read_only_workspace:
        typer.echo("Profile 无法安全加载；本次仅进入只读对话。")
    elif inspection.preferences_read_only:
        typer.echo("工作空间 Preferences 无法安全加载；本次将该层隔离为空且禁止覆盖。")
    if not read_only_workspace and not profile_result.value:
        summary = typer.prompt("项目要达成什么？（可跳过）", default="", show_default=False)
        try:
            application.workspace_state_service.onboard(
                identity.workspace_id,
                display_name=identity.display_name,
                summary=summary,
            )
        except WorkspaceError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=2) from exc
    if resume_session_id is None:
        candidates = _resume_candidates(application, identity.workspace_id)
        if candidates:
            listed = ", ".join(candidates)
            typer.echo(
                f"检测到可恢复 Session：{listed}；如需继续，请使用 --session-id SESSION_ID。"
            )
    terminal = Terminal()
    prompt_session = PromptSession()
    approval_port = TerminalApprovalPort(terminal, prompt_session)
    try:
        session_app = build_session_application(
            application,
            identity,
            approval_port=approval_port,
            permission_profile=permission_profile,
            resume_session_id=resume_session_id,
        )
    except CredentialAccessError as exc:
        _echo_credential_error(exc)
        raise typer.Exit(code=2) from None
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from None
    if resume_session_id is not None:
        bind_offline_workflow_tools(session_app, application, identity)
    session_app.session.read_only = read_only_workspace
    from morrow.adapters.state.operational import SystemStoreClock
    from morrow.application.computer_selection import ComputerUseSelectionService
    from morrow.application.computer_settings import ComputerUseSettingsService
    from morrow.interfaces.computer_picker import TerminalComputerPicker

    desktop_settings = ComputerUseSettingsService(
        application,
        preflight=lambda settings: build_computer_use_lifecycle(application, settings).preflight(),
    )
    computer_picker = TerminalComputerPicker(
        application,
        session_app,
        ComputerUseSelectionService(
            application, session_app.computer_use, desktop_settings, SystemStoreClock()
        ),
    )
    return asyncio.run(
        run_repl(
            session_app.orchestrator,
            session=session_app.session,
            terminal=terminal,
            prompt_session=prompt_session,
            resume_current_turn=session_app.persistence.pending_resume,
            review_worker=session_app.review_worker,
            computer_picker=computer_picker,
        )
    )


def _resume_candidates(application, workspace_id: str) -> tuple[str, ...]:
    """Find resumable Sessions without making the default REPL choose for the user."""
    from morrow.adapters.state.journal import SqliteOperationalJournal
    from morrow.runtime.durable_log import restore_conversation_log

    store = OperationalStore(application.data_root.root)
    try:
        handle = store.open(StoreOpenMode.READ_ONLY)
    except StorageError as exc:
        if exc.code is StorageErrorCode.NOT_FOUND:
            return ()
        return ()
    try:
        journal = SqliteOperationalJournal(handle)
        candidates: list[str] = []
        for session in journal.list_sessions(workspace_id):
            if session.health.value == "needs_recovery":
                candidates.append(session.session_id)
                continue
            active = restore_conversation_log(journal, workspace_id, session.session_id)
            executions = journal.list_session_executions(workspace_id, session.session_id)
            if active.has_active_turn or any(item.state.value != "closed" for item in executions):
                candidates.append(session.session_id)
        return tuple(candidates)
    except (RuntimeError, StorageError, ValueError):
        return ()
    finally:
        handle.close()


@provider_app.command("list")
def provider_list(
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    service = build_cli_application(state_root=state_root).provider_service
    try:
        config = service.list()
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from exc
    for provider_id, provider in config.providers.items():
        typer.echo(f"{provider_id}\t{provider.adapter}\t{provider.base_url}")


@provider_app.command("show")
def provider_show(
    provider_id: str, state_root: Path | None = typer.Option(None, "--state-root", hidden=True)
) -> None:
    service = build_cli_application(state_root=state_root).provider_service
    try:
        provider = service.provider(provider_id)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(f"adapter: {provider.adapter}")
    typer.echo(f"base_url: {provider.base_url}")
    inspection = service.inspect_credential(provider_id)
    if inspection.available:
        typer.echo("credential: 可用")
    elif inspection.code == "missing":
        typer.echo("credential: 不可用")
    else:
        typer.echo(f"credential: 不可用（{inspection.code}）")
    typer.echo("models: " + ", ".join(provider.models))
    if provider.last_test:
        typer.echo(
            "last_test: "
            + ("ok" if provider.last_test.ok else provider.last_test.message or "failed")
        )
    if not inspection.available and inspection.code != "missing":
        typer.echo(inspection.message, err=True)
        raise typer.Exit(code=2)


@provider_app.command("presets")
def provider_presets() -> None:
    for preset_id, preset in PRESETS.items():
        typer.echo(f"{preset_id}\t{preset['provider_id']}/{preset['model_id']}")


@provider_app.command("add")
def provider_add(
    provider_id: str | None = typer.Argument(None),
    preset: str = typer.Option(DEFAULT_PROVIDER_PRESET, "--preset", help=_preset_option_help()),
    provider_name: str | None = typer.Option(None, "--name"),
    adapter: str | None = typer.Option(None, "--adapter"),
    base_url: str | None = typer.Option(None, "--base-url"),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    application = build_cli_application(state_root=state_root)
    service = application.provider_service
    provider_id = provider_name or provider_id
    if provider_id is not None or adapter is not None or base_url is not None:
        if not provider_id or not adapter or not base_url:
            typer.echo("Provider 添加需要 --name、--adapter 和 --base-url", err=True)
            raise typer.Exit(code=2)
        try:
            secret = None if environment_credential(provider_id) else _secret()
            service.add_provider(
                provider_id,
                adapter_id=adapter,
                base_url=base_url,
                secret=secret,
            )
        except CredentialAccessError as exc:
            _echo_credential_error(exc)
            raise typer.Exit(code=2) from None
        except ValueError as exc:
            typer.echo(f"Provider 添加失败：{exc}", err=True)
            raise typer.Exit(code=2) from None
        typer.echo(f"已添加 Provider：{provider_id}")
        return
    try:
        preset_info = PRESETS.get(preset)
        if preset_info is None:
            secret = None
        else:
            secret = None if environment_credential(preset_info["provider_id"]) else _secret()
        model = service.add(preset, secret)
    except CredentialAccessError as exc:
        _echo_credential_error(exc)
        raise typer.Exit(code=2) from None
    except ModelProviderError as exc:
        _echo_provider_failure("Provider 添加失败", exc.code)
        raise typer.Exit(code=2) from None
    except Exception as exc:
        typer.echo(f"Provider 添加失败：{type(exc).__name__}", err=True)
        raise typer.Exit(code=2) from exc
    current = service.current_model()
    typer.echo(f"已配置 {model}")
    if current == model:
        typer.echo(f"当前模型：{current}")
    else:
        typer.echo(f"当前模型未切换：{current}")


@provider_app.command("remove")
def provider_remove(
    provider_id: str,
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    try:
        typer.echo("未检查全部项目和会话，引用此服务的设置需重新选择模型。", err=True)
        build_cli_application(state_root=state_root).provider_service.remove_provider(provider_id)
    except ValueError as exc:
        typer.echo(f"Provider 移除失败：{exc}", err=True)
        raise typer.Exit(code=2) from None
    typer.echo(f"已移除 Provider：{provider_id}")


@provider_app.command("test")
def provider_test(
    provider_id: str, state_root: Path | None = typer.Option(None, "--state-root", hidden=True)
) -> None:
    typer.echo("正在测试模型连接…")
    try:
        result = build_cli_application(state_root=state_root).provider_service.test(provider_id)
    except CredentialAccessError as exc:
        _echo_credential_error(exc)
        raise typer.Exit(code=2) from None
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from exc
    except ModelProviderError as exc:
        _echo_provider_failure("连接失败", exc.code)
        raise typer.Exit(code=2) from None
    except Exception as exc:
        typer.echo(f"连接失败：{type(exc).__name__}", err=True)
        raise typer.Exit(code=2) from exc
    if result.model_id:
        typer.echo(f"测试模型：{provider_id}/{result.model_id}")
    if not result.ok:
        code = result.error_code or ModelErrorCode.INTERNAL
        _echo_provider_failure("连接失败", code)
        raise typer.Exit(code=2)
    typer.echo("连接成功")


@provider_app.command("configure")
def provider_configure(
    provider_id: str,
    base_url: str | None = typer.Option(None, "--base-url"),
    replace_credential: bool = typer.Option(False, "--replace-credential"),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    application = build_cli_application(state_root=state_root)
    try:
        secret = None
        if replace_credential:
            if environment_credential(provider_id):
                typer.echo(
                    "环境变量凭据正在生效；请先取消该环境变量再替换凭据",
                    err=True,
                )
                raise typer.Exit(code=2)
            secret = _secret()
        elif not environment_credential(provider_id):
            inspection = application.provider_service.inspect_credential(provider_id)
            if not inspection.available:
                if inspection.code == "missing":
                    secret = _secret()
                else:
                    typer.echo(inspection.message, err=True)
                    raise typer.Exit(code=2)
        application.provider_service.configure(
            provider_id,
            secret=secret,
            base_url=base_url,
            replace_credential=replace_credential,
        )
    except typer.Exit:
        raise
    except CredentialAccessError as exc:
        _echo_credential_error(exc)
        raise typer.Exit(code=2) from None
    except ModelProviderError as exc:
        _echo_provider_failure("Provider 更新失败", exc.code)
        raise typer.Exit(code=2) from None
    except ValueError as exc:
        typer.echo(f"Provider 更新失败：{exc}", err=True)
        raise typer.Exit(code=2) from None
    except Exception as exc:
        typer.echo(f"Provider 更新失败：{type(exc).__name__}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo("Provider 已更新并通过连接测试")


@model_app.command("list")
def model_list(
    provider: str | None = typer.Option(None, "--provider"),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    try:
        config = build_cli_application(state_root=state_root).provider_service.list()
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from exc
    for provider_id, value in config.providers.items():
        if provider and provider != provider_id:
            continue
        for model_id in value.models:
            typer.echo(f"{provider_id}/{model_id}")


def _split_model_target(target: str, model_id: str | None) -> tuple[str, str]:
    if model_id is not None:
        return target, model_id
    provider_id, separator, parsed_model_id = target.partition("/")
    if not separator or not provider_id or not parsed_model_id:
        raise ValueError("模型目标必须是 provider_id/model_id")
    return provider_id, parsed_model_id


@model_app.command("show")
def model_show(
    model_target: str,
    model_id: str | None = typer.Argument(None),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    try:
        provider_id, model_id = _split_model_target(model_target, model_id)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from None
    try:
        service = build_cli_application(state_root=state_root).provider_service
        provider = service.provider(provider_id)
        model = provider.models[model_id]
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from None
    except KeyError:
        typer.echo(f"未知模型: {provider_id}/{model_id}", err=True)
        raise typer.Exit(code=2) from None
    typer.echo(f"provider: {provider_id}")
    typer.echo(f"model: {model_id}")
    typer.echo(f"api_model_id: {model.api_model_id}")
    if model.capabilities is not None:
        typer.echo("capabilities: " + json.dumps(model.capabilities.model_dump(mode="json")))


@model_app.command("add")
def model_add(
    provider_id: str | None = typer.Argument(None),
    model_id: str | None = typer.Argument(None),
    provider_option: str | None = typer.Option(None, "--provider"),
    model_option: str | None = typer.Option(None, "--model-id", "--model"),
    api_model_id: str | None = typer.Option(None, "--api-model-id"),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    provider_id = provider_option or provider_id
    model_id = model_option or model_id
    if not provider_id or not model_id:
        typer.echo("模型添加需要 --provider 和 model_id", err=True)
        raise typer.Exit(code=2)
    try:
        model = build_cli_application(state_root=state_root).provider_service.add_model(
            provider_id,
            model_id,
            api_model_id=api_model_id,
        )
    except ValueError as exc:
        typer.echo(f"模型添加失败：{exc}", err=True)
        raise typer.Exit(code=2) from None
    typer.echo(f"已添加模型：{model}")


@model_app.command("sync")
def model_sync(
    provider_id: str | None = typer.Argument(None),
    provider_option: str | None = typer.Option(None, "--provider"),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    provider_id = provider_option or provider_id
    if not provider_id:
        typer.echo("模型同步需要 provider_id 或 --provider", err=True)
        raise typer.Exit(code=2)
    try:
        service = build_cli_application(state_root=state_root).provider_service
        existing = set(service.provider(provider_id).models)
        models = service.sync_models(provider_id)
    except ValueError as exc:
        typer.echo(f"模型同步失败：{exc}", err=True)
        raise typer.Exit(code=2) from None
    added = [model.model_id for model in models if model.model_id not in existing]
    typer.echo(f"新增模型：{'、'.join(added) or '无'}。原有模型和映射已保留。", err=True)
    for model in models:
        typer.echo(str(model))


@model_app.command("use")
def model_use(
    model_target: str,
    reset_generation: bool = typer.Option(
        False, "--reset-generation", help="切换并重置全局思考参数"
    ),
    model_id: str | None = typer.Argument(None),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    try:
        provider_id, model_id = _split_model_target(model_target, model_id)
        model = build_cli_application(state_root=state_root).provider_service.use_model(
            provider_id, model_id, reset_generation=reset_generation
        )
    except ValueError as exc:
        typer.echo(f"模型切换失败：{exc}", err=True)
        raise typer.Exit(code=2) from None
    typer.echo(f"当前模型：{model}")


@model_app.command("remove")
def model_remove(
    model_target: str,
    model_id: str | None = typer.Argument(None),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    try:
        provider_id, model_id = _split_model_target(model_target, model_id)
        typer.echo("未检查全部项目和会话，引用此模型的设置需重新选择模型。", err=True)
        build_cli_application(state_root=state_root).provider_service.remove_model(
            provider_id, model_id
        )
    except ValueError as exc:
        typer.echo(f"模型移除失败：{exc}", err=True)
        raise typer.Exit(code=2) from None
    typer.echo(f"已移除模型：{provider_id}/{model_id}")


@model_app.command("current")
def model_current(
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    try:
        current = build_cli_application(state_root=state_root).provider_service.current_model()
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(str(current) if current else "未配置 active_model")


@workspace_app.command("relink")
def workspace_relink(
    workspace_id: str,
    dir: Path = typer.Option(..., "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    application = build_cli_application(state_root=state_root)
    service = application.workspace_service
    preview = service.preview_relink(workspace_id, dir)
    outcome = preview["outcome"]
    if outcome == "missing_target":
        typer.echo(f"未知工作空间: {workspace_id}", err=True)
        raise typer.Exit(code=2)
    if outcome == "blocked_owned_by_other":
        owner = preview["owner_workspace"]
        typer.echo(
            f"目标路径已属于另一个工作空间: {owner['workspace_id']} ({owner['display_name']} · {owner['path']})",
            err=True,
        )
        raise typer.Exit(code=2)
    if outcome == "invalid_path" or not preview["resolved_root"]:
        typer.echo(f"目标路径不可用: {dir}", err=True)
        raise typer.Exit(code=2)

    target = preview["target_workspace"]
    typer.echo(f"工作空间：{workspace_id} ({target['display_name']})")
    typer.echo(f"原根目录：{target['old_path']}")
    typer.echo(f"输入路径：{preview['canonical_path']}")
    typer.echo(f"最终根目录：{preview['resolved_root']}")
    if preview["scope_widened"]:
        typer.echo("提示：最终根目录大于输入路径。")
    if not typer.confirm("确认重连？"):
        raise typer.Exit(code=2)

    expected_revision = preview["revision"]
    expected_old_path = target["old_path"]
    expected_root = preview["resolved_root"]
    expected_input_entity = capture_directory_entity(dir)
    expected_entity = capture_directory_entity(Path(expected_root))

    try:
        lock = WorkspaceWriterLock(application.data_root, workspace_id, timeout=0)
        try:
            lock.__enter__()
        except WorkspaceError:
            typer.echo(
                f"工作空间 {workspace_id} 当前正在被运行中的 Core 或其他 CLI 会话占用，无法重连。"
                "请改用现有 Core 管理，或关闭占用后重试。",
                err=True,
            )
            raise typer.Exit(code=2) from None
        try:
            if application.data_root.store_path.exists():
                from morrow.adapters.state.journal import SqliteOperationalJournal

                store = OperationalStore(application.data_root.root)
                handle = store.open(StoreOpenMode.READ_ONLY)
                try:
                    journal = SqliteOperationalJournal(
                        handle,
                        id_source=application.id_source,
                        clock=handle.now,
                    )
                    if journal.interactions.has_pending_workspace(workspace_id):
                        raise WorkspaceError(
                            "工作空间存在待处理或阻塞的排队输入，请先在会话中处理后再重连",
                            code="busy",
                        )
                    active_uploads = journal.attachments.active_upload_count(workspace_id)
                finally:
                    handle.close()

                if active_uploads > 0:
                    # Exclusive writer lock held and no queued inputs: recover interrupted
                    # uploads from prior process before proceeding with relink.
                    rw_handle = store.open(StoreOpenMode.READ_WRITE)
                    try:
                        rw_journal = SqliteOperationalJournal(
                            rw_handle,
                            id_source=application.id_source,
                            clock=rw_handle.now,
                        )
                        if rw_journal.interactions.has_pending_workspace(workspace_id):
                            raise WorkspaceError(
                                "工作空间存在待处理或阻塞的排队输入，请先在会话中处理后再重连",
                                code="busy",
                            )
                        rw_journal.attachments.restart(workspace_id)
                        if rw_journal.attachments.active_upload_count(workspace_id) > 0:
                            raise WorkspaceError(
                                "工作空间存在未完成的附件上传，无法重连", code="busy"
                            )
                    finally:
                        rw_handle.close()

            identity = service.relink(
                workspace_id,
                dir,
                expected_revision=expected_revision,
                expected_old_path=expected_old_path,
                expected_root=expected_root,
                verify_entity=lambda p: (
                    capture_directory_entity(p) == expected_entity
                    and capture_directory_entity(dir) == expected_input_entity
                ),
            )
        finally:
            lock.__exit__(None, None, None)
    except (WorkspaceError, StorageError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(f"已重连：{identity.path}")


def _state_services(
    *,
    state_root: Path | None,
    workspace_id: str | None,
    directory: Path,
    write: bool,
    with_reviewer: bool = False,
):
    """Build the shared state boundary, optionally with the active no-tool Reviewer."""
    from morrow.bootstrap import build_operational_api, build_operational_services

    application = build_cli_application(state_root=state_root)
    if workspace_id is None:
        resolution = application.workspace_service.resolve(directory)
        if resolution.status == "candidate":
            raise WorkspaceError("工作空间尚未登记；请先用主命令确认，或提供 --workspace-id。")
        workspace_id = resolution.identity.workspace_id
    learning_provider = learning_model = None
    if with_reviewer:
        learning_provider, learning_model, _credential = application.provider_service.build_active()
    store = OperationalStore(application.data_root.root)
    mode = StoreOpenMode.READ_WRITE if write else StoreOpenMode.READ_ONLY
    try:
        handle = store.open(mode)
    except StorageError as exc:
        if write and exc.code is StorageErrorCode.NOT_FOUND:
            handle = store.initialize()
        else:
            raise
    operational = build_operational_services(
        application,
        workspace_id,
        handle=handle,
        write=write,
    )
    preference_writer = PreferenceWriter(
        PreferenceYamlStore(application.data_root.root),
        operational.journal,
        workspace_id,
        id_source=application.id_source,
        clock=operational.journal.now,
    )
    api = build_operational_api(
        application,
        workspace_id,
        operational,
        preference_writer=preference_writer,
        learning_provider=learning_provider,
        learning_model=learning_model,
    )
    return (
        application,
        handle,
        api,
        operational.doctor,
        operational.backup,
    )


@agent_run_app.command("show")
def agent_run_show(
    agent_run_id: str,
    workspace_id: str | None = typer.Option(None, "--workspace-id", "--workspace"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    as_json: bool = typer.Option(False, "--json"),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    """Inspect safe AgentRun metrics and ordered model-request observations."""

    handle = None
    try:
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root,
            workspace_id=workspace_id,
            directory=directory,
            write=False,
        )
        observation = api.get_agent_run_observation(agent_run_id)
        if observation is None:
            typer.echo("AgentRun observation not found", err=True)
            raise typer.Exit(code=2)
        _emit_model(observation, as_json=as_json)
    except typer.Exit:
        raise
    except Exception:
        typer.echo("AgentRun observation is unavailable", err=True)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


def _close_state(handle) -> None:
    if handle is not None:
        handle.close()


def _preference_service(
    *,
    state_root: Path | None,
    workspace_id: str | None,
    directory: Path,
    write: bool,
):
    from morrow.adapters.state.journal import SqliteOperationalJournal

    application, handle, api, _doctor, _backup = _state_services(
        state_root=state_root,
        workspace_id=workspace_id,
        directory=directory,
        write=write,
    )
    yaml_store = PreferenceYamlStore(application.data_root.root)
    journal = SqliteOperationalJournal(handle)
    writer = PreferenceWriter(
        yaml_store,
        journal,
        api.workspace_id,
        id_source=application.id_source,
        clock=journal.now,
    )
    queries = PreferenceQueries(yaml_store, api.workspace_id)
    return application, handle, writer, queries, PreferenceManagementService(writer, queries)


def _emit_model(value, *, as_json: bool = False) -> None:
    payload = value.model_dump(mode="json") if hasattr(value, "model_dump") else value
    if as_json:
        typer.echo(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return
    if isinstance(payload, dict):
        for key, item in payload.items():
            if isinstance(item, (dict, list, tuple)):
                item = json.dumps(item, ensure_ascii=False, sort_keys=True)
            typer.echo(f"{key}: {item}")
    else:
        typer.echo(str(payload))


def _emit_learning_review_result(result) -> None:
    _emit_model(result)
    if result.review.status is not LearningReviewStatus.COMPLETED:
        raise typer.Exit(code=2)


def _emit_page(page, *, render, as_json: bool = False) -> None:
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "items": [
                        item.model_dump(mode="json") if hasattr(item, "model_dump") else item
                        for item in page.items
                    ],
                    "next_cursor": page.next_cursor,
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return
    for item in page.items:
        typer.echo(render(item))
    if page.next_cursor is not None:
        typer.echo(f"next_cursor: {page.next_cursor}")


@preferences_app.command("status")
def preferences_status(
    session_id: str | None = typer.Option(None, "--session-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    as_json: bool = typer.Option(False, "--json"),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    handle = None
    try:
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root,
            workspace_id=workspace_id,
            directory=directory,
            write=False,
        )
        _emit_model(api.preference_context_status(session_id=session_id), as_json=as_json)
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@preferences_app.command("list")
def preferences_list(
    scope: Literal["global", "workspace"] = typer.Option("workspace", "--scope"),
    status: Literal["active", "disabled", "deleted"] | None = typer.Option(None, "--status"),
    include_deleted: bool = typer.Option(False, "--include-deleted"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    as_json: bool = typer.Option(False, "--json"),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    handle = None
    try:
        _application, handle, _writer, queries, _service = _preference_service(
            state_root=state_root,
            workspace_id=workspace_id,
            directory=directory,
            write=False,
        )
        values = queries.list(scope, status=status, include_deleted=include_deleted)
        if as_json:
            typer.echo(
                json.dumps(
                    [entry.model_dump(mode="json") for entry in values],
                    ensure_ascii=False,
                    sort_keys=True,
                )
            )
        else:
            for entry in values:
                typer.echo(f"{entry.preference_id}\t{entry.status.value}\t{entry.statement}")
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@preferences_app.command("write")
def preferences_write(
    operation: Literal["add", "replace", "remove", "enable", "disable"],
    statement: str | None = typer.Option(None, "--statement"),
    preference_id: str | None = typer.Option(None, "--preference-id"),
    scope: Literal["global", "workspace"] = typer.Option("workspace", "--scope"),
    expected_revision: int | None = typer.Option(None, "--expected-revision", min=0),
    command_id: str | None = typer.Option(None, "--command-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    as_json: bool = typer.Option(False, "--json"),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    _preference_write_command(
        operation=operation,
        statement=statement,
        preference_id=preference_id,
        scope=scope,
        expected_revision=expected_revision,
        command_id=command_id,
        workspace_id=workspace_id,
        directory=directory,
        as_json=as_json,
        state_root=state_root,
    )


@preferences_app.command("show")
def preferences_show(
    preference_id: str,
    scope: Literal["global", "workspace"] = typer.Option("workspace", "--scope"),
    include_deleted: bool = typer.Option(False, "--include-deleted"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    as_json: bool = typer.Option(False, "--json"),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    handle = None
    try:
        _application, handle, _writer, queries, _service = _preference_service(
            state_root=state_root,
            workspace_id=workspace_id,
            directory=directory,
            write=False,
        )
        value = queries.get(scope, preference_id, include_deleted=include_deleted)
        if value is None:
            raise ValueError("Preference 不存在")
        _emit_model(value, as_json=as_json)
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


def _preference_write_command(
    *,
    operation: Literal["add", "replace", "remove", "enable", "disable"],
    statement: str | None,
    preference_id: str | None,
    scope: Literal["global", "workspace"],
    expected_revision: int | None,
    command_id: str | None,
    workspace_id: str | None,
    directory: Path,
    as_json: bool,
    state_root: Path | None,
) -> None:
    handle = None
    try:
        _application, handle, _writer, _queries, service = _preference_service(
            state_root=state_root,
            workspace_id=workspace_id,
            directory=directory,
            write=True,
        )
        arguments = ManagePreferencesArguments(
            scope=scope,
            operations=(
                ManagePreferenceOperation(
                    operation=operation,
                    statement=statement,
                    preference_id=preference_id,
                ),
            ),
            expected_revision=expected_revision,
        )
        value = service.apply(arguments, command_id=command_id)
        if as_json:
            typer.echo(json.dumps(value, ensure_ascii=False, sort_keys=True))
        else:
            typer.echo(
                f"Preference 已{operation}：scope={value['scope']}；revision={value['revision']}。"
            )
    except ToolExecutionError as exc:
        typer.echo(f"preference_{exc.code.value}: {exc}", err=True)
        raise typer.Exit(code=2) from None
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@preferences_app.command("add")
def preferences_add(
    statement: str,
    scope: Literal["global", "workspace"] = typer.Option("workspace", "--scope"),
    expected_revision: int | None = typer.Option(None, "--expected-revision", min=0),
    command_id: str | None = typer.Option(None, "--command-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    as_json: bool = typer.Option(False, "--json"),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    _preference_write_command(
        operation="add",
        statement=statement,
        preference_id=None,
        scope=scope,
        expected_revision=expected_revision,
        command_id=command_id,
        workspace_id=workspace_id,
        directory=directory,
        as_json=as_json,
        state_root=state_root,
    )


@preferences_app.command("replace")
def preferences_replace(
    preference_id: str,
    statement: str,
    scope: Literal["global", "workspace"] = typer.Option("workspace", "--scope"),
    expected_revision: int | None = typer.Option(None, "--expected-revision", min=0),
    command_id: str | None = typer.Option(None, "--command-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    as_json: bool = typer.Option(False, "--json"),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    _preference_write_command(
        operation="replace",
        statement=statement,
        preference_id=preference_id,
        scope=scope,
        expected_revision=expected_revision,
        command_id=command_id,
        workspace_id=workspace_id,
        directory=directory,
        as_json=as_json,
        state_root=state_root,
    )


def _preference_lifecycle_command(
    operation: Literal["remove", "enable", "disable"],
    preference_id: str,
    scope: Literal["global", "workspace"],
    expected_revision: int | None,
    command_id: str | None,
    workspace_id: str | None,
    directory: Path,
    as_json: bool,
    state_root: Path | None,
) -> None:
    _preference_write_command(
        operation=operation,
        statement=None,
        preference_id=preference_id,
        scope=scope,
        expected_revision=expected_revision,
        command_id=command_id,
        workspace_id=workspace_id,
        directory=directory,
        as_json=as_json,
        state_root=state_root,
    )


@preferences_app.command("remove")
def preferences_remove(
    preference_id: str,
    scope: Literal["global", "workspace"] = typer.Option("workspace", "--scope"),
    expected_revision: int | None = typer.Option(None, "--expected-revision", min=0),
    command_id: str | None = typer.Option(None, "--command-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    as_json: bool = typer.Option(False, "--json"),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    _preference_lifecycle_command(
        "remove",
        preference_id,
        scope,
        expected_revision,
        command_id,
        workspace_id,
        directory,
        as_json,
        state_root,
    )


@preferences_app.command("enable")
def preferences_enable(
    preference_id: str,
    scope: Literal["global", "workspace"] = typer.Option("workspace", "--scope"),
    expected_revision: int | None = typer.Option(None, "--expected-revision", min=0),
    command_id: str | None = typer.Option(None, "--command-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    as_json: bool = typer.Option(False, "--json"),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    _preference_lifecycle_command(
        "enable",
        preference_id,
        scope,
        expected_revision,
        command_id,
        workspace_id,
        directory,
        as_json,
        state_root,
    )


@preferences_app.command("disable")
def preferences_disable(
    preference_id: str,
    scope: Literal["global", "workspace"] = typer.Option("workspace", "--scope"),
    expected_revision: int | None = typer.Option(None, "--expected-revision", min=0),
    command_id: str | None = typer.Option(None, "--command-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    as_json: bool = typer.Option(False, "--json"),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    _preference_lifecycle_command(
        "disable",
        preference_id,
        scope,
        expected_revision,
        command_id,
        workspace_id,
        directory,
        as_json,
        state_root,
    )


def _cli_error(exc: Exception) -> None:
    from morrow.application.backup import BackupBundleError

    if isinstance(exc, ApplicationError):
        typer.echo(f"{exc.code.value}: {exc.message}", err=True)
    elif isinstance(exc, PreferenceInboxError):
        typer.echo(f"preference_{exc.code}: {exc}", err=True)
    elif isinstance(exc, (WorkspaceError, StorageError, BackupBundleError, ValueError)):
        typer.echo(str(exc), err=True)
    else:
        typer.echo("application command failed", err=True)


@session_app.command("list")
def session_list(
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    include_execution: bool = typer.Option(False, "--include-execution"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    cursor: str | None = typer.Option(None, "--cursor"),
    limit: int = typer.Option(50, "--limit", min=1, max=100),
    as_json: bool = typer.Option(False, "--json"),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    handle = None
    try:
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root, workspace_id=workspace_id, directory=directory, write=False
        )
        page = api.list_sessions(cursor=cursor, limit=limit, include_execution=include_execution)
        _emit_page(
            page,
            as_json=as_json,
            render=lambda session: (
                f"{session.session_id}\t{session.lifecycle.value}\t{session.health.value}\t"
                f"position={session.conversation_position}"
            ),
        )
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@session_app.command("create")
def session_create(
    session_id: str | None = typer.Option(None, "--session-id"),
    command_id: str | None = typer.Option(None, "--command-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    handle = None
    try:
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root, workspace_id=workspace_id, directory=directory, write=True
        )
        result = api.create_session(session_id=session_id, command_id=command_id)
        _emit_model(result.value)
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@session_app.command("status")
def session_status(
    session_id: str,
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    handle = None
    try:
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root, workspace_id=workspace_id, directory=directory, write=False
        )
        value = api.get_session(session_id)
        if value is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Session is missing")
        _emit_model(value)
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@session_app.command("resume")
def session_resume(
    session_id: str,
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    permission_mode: PermissionPreset = typer.Option(
        PermissionPreset.MANUAL,
        "--permission-mode",
        "--mode",
        help="权限预设：manual、auto-safe、auto-sandboxed 或 full-access-manual。",
    ),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    try:
        application = build_cli_application(state_root=state_root)
        global_state = application.global_store.load()
        if global_state.status.value != "ok":
            raise WorkspaceError(
                f"全局状态不可安全加载（{global_state.status.value}），已阻止恢复。"
            )
        resolution = application.workspace_service.resolve(directory)
        if resolution.status != "existing" or resolution.identity is None:
            raise WorkspaceError("工作空间尚未登记；请先用主命令确认工作空间。")
        identity = resolution.identity
        if workspace_id is not None and workspace_id != identity.workspace_id:
            raise WorkspaceError("--workspace-id 与 --dir 不属于同一工作空间。")
        expectation = application.workspace_service.capture_identity_expectation(
            identity, input_path=directory
        )
        with WorkspaceWriterLock(application.data_root, identity.workspace_id):
            verified = application.workspace_service.verify_locked_identity(expectation)
            code = _run_workspace(
                application,
                verified,
                permission_profile=PermissionProfile.from_preset(permission_mode),
                resume_session_id=session_id,
            )
    except (WorkspaceError, CredentialAccessError) as exc:
        if isinstance(exc, CredentialAccessError):
            _echo_credential_error(exc)
        else:
            typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from None
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from None
    raise typer.Exit(code=code)


@session_app.command("archive")
def session_archive(
    session_id: str,
    command_id: str | None = typer.Option(None, "--command-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    handle = None
    try:
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root, workspace_id=workspace_id, directory=directory, write=True
        )
        _emit_model(api.archive_session(session_id, command_id=command_id).value)
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@session_app.command("fork")
def session_fork(
    parent_session_id: str,
    checkpoint_id: str | None = typer.Option(None, "--checkpoint-id"),
    cut_position: int | None = typer.Option(None, "--cut-position", min=1),
    reason: str = typer.Option("context fork", "--reason"),
    command_id: str | None = typer.Option(None, "--command-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    handle = None
    try:
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root, workspace_id=workspace_id, directory=directory, write=True
        )
        _emit_model(
            api.fork_session(
                parent_session_id,
                checkpoint_id=checkpoint_id,
                cut_position=cut_position,
                reason=reason,
                command_id=command_id,
            ).value
        )
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@task_app.command("show")
def task_show(
    task_run_id: str,
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    handle = None
    try:
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root, workspace_id=workspace_id, directory=directory, write=False
        )
        task = api.get_task(task_run_id)
        if task is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "TaskRun is missing")
        _emit_model(task)
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@task_app.command("list")
def task_list(
    session_id: str,
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    cursor: str | None = typer.Option(None, "--cursor"),
    limit: int = typer.Option(50, "--limit", min=1, max=100),
    as_json: bool = typer.Option(False, "--json"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    handle = None
    try:
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root, workspace_id=workspace_id, directory=directory, write=False
        )
        page = api.list_tasks(session_id, cursor=cursor, limit=limit)
        _emit_page(
            page,
            as_json=as_json,
            render=lambda task: (
                f"{task.task_run_id}\t{task.status.value}\t{task.row_version}\t"
                f"attempt={task.attempt}"
            ),
        )
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


def _task_command(
    command,
    task_run_id,
    command_id,
    workspace_id,
    directory,
    state_root,
    expected_row_version,
    *,
    show_learning_review: bool = False,
):
    handle = None
    try:
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root, workspace_id=workspace_id, directory=directory, write=True
        )
        result = command(api, task_run_id, command_id, expected_row_version)
        if show_learning_review:
            outcomes = api.list_outcomes(result.value.task_run_id)
            latest = outcomes[-1] if outcomes else None
            reviews = (
                api.list_learning_reviews(task_outcome_id=latest.outcome_id).items
                if latest is not None
                else ()
            )
            review = reviews[0] if reviews else None
            if review is not None and review.status.value == "pending":
                typer.echo(f"已排入 Learning Review：{review.review_id}")
        _emit_model(result.value)
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@task_app.command("new")
def task_new(
    session_id: str,
    command_id: str | None = typer.Option(None, "--command-id"),
    expected_row_version: int | None = typer.Option(None, "--expected-row-version", min=1),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    handle = None
    try:
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root, workspace_id=workspace_id, directory=directory, write=True
        )
        _emit_model(
            api.task_new(
                session_id, command_id=command_id, expected_row_version=expected_row_version
            ).value
        )
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@task_app.command("accept")
def task_accept(
    task_run_id: str,
    command_id: str | None = typer.Option(None, "--command-id"),
    expected_row_version: int | None = typer.Option(None, "--expected-row-version", min=1),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    _task_command(
        lambda api, task, cmd, ver: api.task_accept(task, command_id=cmd, expected_row_version=ver),
        task_run_id,
        command_id,
        workspace_id,
        directory,
        state_root,
        expected_row_version,
        show_learning_review=True,
    )


@task_app.command("cancel")
def task_cancel(
    task_run_id: str,
    command_id: str | None = typer.Option(None, "--command-id"),
    expected_row_version: int | None = typer.Option(None, "--expected-row-version", min=1),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    _task_command(
        lambda api, task, cmd, ver: api.task_cancel(task, command_id=cmd, expected_row_version=ver),
        task_run_id,
        command_id,
        workspace_id,
        directory,
        state_root,
        expected_row_version,
    )


@task_app.command("resume")
def task_resume(
    task_run_id: str,
    command_id: str | None = typer.Option(None, "--command-id"),
    expected_row_version: int | None = typer.Option(None, "--expected-row-version", min=1),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    _task_command(
        lambda api, task, cmd, ver: api.task_resume(task, command_id=cmd, expected_row_version=ver),
        task_run_id,
        command_id,
        workspace_id,
        directory,
        state_root,
        expected_row_version,
    )


@learning_app.command("review")
def learning_review(
    review_id: str,
    expected_row_version: int | None = typer.Option(None, "--expected-row-version", min=1),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    """Run exactly one identified Review; no worker or scheduler is started."""

    handle = None
    try:
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root,
            workspace_id=workspace_id,
            directory=directory,
            write=True,
            with_reviewer=True,
        )
        _emit_learning_review_result(
            asyncio.run(
                api.run_learning_review(review_id, expected_row_version=expected_row_version)
            )
        )
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@learning_app.command("retry")
def learning_retry(
    review_id: str,
    expected_row_version: int | None = typer.Option(None, "--expected-row-version", min=1),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    """Retry one failed Review through the active no-tool Provider."""

    handle = None
    try:
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root,
            workspace_id=workspace_id,
            directory=directory,
            write=True,
            with_reviewer=True,
        )
        _emit_learning_review_result(
            asyncio.run(
                api.retry_learning_review(review_id, expected_row_version=expected_row_version)
            )
        )
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@learning_app.command("request")
def learning_request(
    outcome_id: str,
    expected_latest_version: int | None = typer.Option(None, "--expected-latest-version", min=0),
    command_id: str | None = typer.Option(None, "--command-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    handle = None
    try:
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root, workspace_id=workspace_id, directory=directory, write=True
        )
        _emit_model(
            api.request_learning_review(
                outcome_id,
                expected_latest_version=expected_latest_version,
                command_id=command_id,
            ).value
        )
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@learning_app.command("list")
def learning_list(
    status: LearningReviewStatus | None = typer.Option(None, "--status"),
    outcome_id: str | None = typer.Option(None, "--outcome-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    handle = None
    try:
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root, workspace_id=workspace_id, directory=directory, write=False
        )
        _emit_page(
            api.list_learning_reviews(status=status, task_outcome_id=outcome_id),
            render=lambda review: (
                f"{review.review_id}\t{review.status.value}\t"
                f"outcome={review.task_outcome_id}\tversion={review.review_version}"
            ),
        )
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@grant_app.command("list")
def grant_list(
    agent_run_id: str | None = typer.Option(None, "--agent-run-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    handle = None
    try:
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root, workspace_id=workspace_id, directory=directory, write=False
        )
        for grant in api.list_grants(agent_run_id=agent_run_id).items:
            typer.echo(
                f"{grant.grant_id}\t{grant.agent_run_id}\t"
                f"{','.join(value.value for value in grant.capabilities)}\t"
                f"expires={grant.expires_at.isoformat()}\t"
                f"revoked={grant.revoked_at.isoformat() if grant.revoked_at else '-'}"
            )
            if grant.computer_use_scope is not None:
                from morrow.application.computer_permissions import computer_scope_lines

                for line in computer_scope_lines(grant.computer_use_scope):
                    typer.echo(line)
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@grant_app.command("show")
def grant_show(
    grant_id: str,
    summary: bool = typer.Option(
        False, "--summary", help="显示安全授权范围摘要，不输出内部窗口引用。"
    ),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    handle = None
    try:
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root, workspace_id=workspace_id, directory=directory, write=False
        )
        value = api.get_grant(grant_id)
        if value is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "CapabilityGrant is missing")
        if summary:
            if value.computer_use_scope is not None:
                from morrow.application.computer_permissions import computer_scope_lines

                for line in computer_scope_lines(value.computer_use_scope):
                    typer.echo(line)
            else:
                typer.echo("Host 进程授权：" + "、".join(item.value for item in value.capabilities))
            typer.echo(f"到期：{value.expires_at.isoformat()}")
            typer.echo("状态：" + ("活动" if value.is_active(api.clock()) else "已撤销或到期"))
        else:
            _emit_model(value)
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@grant_app.command("create")
def grant_create(
    task_run_id: str,
    agent_run_id: str,
    reason: str = typer.Option(..., "--reason"),
    expires_minutes: int = typer.Option(15, "--expires-minutes", min=1, max=1_440),
    preview_digest: str | None = typer.Option(None, "--preview-digest"),
    command_id: str | None = typer.Option(None, "--command-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    """Explicitly grant only unconfined_host_process to one foreground AgentRun."""

    typer.echo(UNCONFINED_HOST_WARNING, err=True)
    if not typer.confirm("确认授予该 AgentRun 一次手动 Host 执行权限？"):
        raise typer.Exit(code=2)
    handle = None
    try:
        if preview_digest is not None and preview_digest != UNCONFINED_HOST_WARNING_DIGEST:
            raise typer.BadParameter(
                "--preview-digest must match the canonical digest of the displayed Host warning"
            )
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root, workspace_id=workspace_id, directory=directory, write=True
        )
        result = api.create_grant(
            task_run_id=task_run_id,
            agent_run_id=agent_run_id,
            capabilities=(CapabilityName.UNCONFINED_HOST_PROCESS,),
            reason=reason,
            preview_digest=UNCONFINED_HOST_WARNING_DIGEST,
            expires_at=datetime.now(UTC) + timedelta(minutes=expires_minutes),
            command_id=command_id,
        )
        _emit_model(result.value)
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@grant_app.command("revoke")
def grant_revoke(
    grant_id: str,
    reason: str = typer.Option("revoked by local interface", "--reason"),
    expected_row_version: int | None = typer.Option(None, "--expected-row-version", min=1),
    command_id: str | None = typer.Option(None, "--command-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    handle = None
    try:
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root, workspace_id=workspace_id, directory=directory, write=True
        )
        _emit_model(
            api.revoke_grant(
                grant_id,
                reason=reason,
                expected_row_version=expected_row_version,
                command_id=command_id,
            ).value
        )
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@artifact_app.command("list")
def artifact_list(
    session_id: str | None = typer.Option(None, "--session-id"),
    task_run_id: str | None = typer.Option(None, "--task-run-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    cursor: str | None = typer.Option(None, "--cursor"),
    limit: int = typer.Option(50, "--limit", min=1, max=100),
    as_json: bool = typer.Option(False, "--json"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    handle = None
    try:
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root, workspace_id=workspace_id, directory=directory, write=False
        )
        page = api.list_artifacts(
            session_id=session_id,
            task_run_id=task_run_id,
            cursor=cursor,
            limit=limit,
        )
        _emit_page(
            page,
            as_json=as_json,
            render=lambda item: (
                f"{item.artifact_id}\t{item.state.value}\t{item.byte_size} bytes\t"
                f"{item.retention.value}"
            ),
        )
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@artifact_app.command("show")
def artifact_show(
    artifact_id: str,
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    handle = None
    try:
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root, workspace_id=workspace_id, directory=directory, write=False
        )
        item = api.get_artifact(artifact_id)
        if item is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Artifact is missing")
        _emit_model(item)
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@artifact_app.command("pin")
def artifact_pin(
    artifact_id: str,
    command_id: str | None = typer.Option(None, "--command-id"),
    expected_row_version: int | None = typer.Option(None, "--expected-row-version", min=1),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    handle = None
    try:
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root, workspace_id=workspace_id, directory=directory, write=True
        )
        _emit_model(
            api.pin_artifact(
                artifact_id, command_id=command_id, expected_row_version=expected_row_version
            ).value
        )
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@artifact_app.command("release")
def artifact_release(
    artifact_id: str,
    command_id: str | None = typer.Option(None, "--command-id"),
    expected_row_version: int | None = typer.Option(None, "--expected-row-version", min=1),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    handle = None
    try:
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root, workspace_id=workspace_id, directory=directory, write=True
        )
        _emit_model(
            api.release_artifact(
                artifact_id, command_id=command_id, expected_row_version=expected_row_version
            ).value
        )
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@recovery_app.command("show")
def recovery_show(
    session_id: str,
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    handle = None
    try:
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root, workspace_id=workspace_id, directory=directory, write=False
        )
        for report in api.list_recovery(session_id):
            _emit_model(report)
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@recovery_app.command("resolve")
def recovery_resolve(
    report_id: str,
    resolution: RecoveryResolution,
    command_id: str | None = typer.Option(
        None,
        "--command-id",
        help="可选幂等键；省略时自动生成，重试同一请求时可显式复用。",
    ),
    item_id: str | None = typer.Option(None, "--item-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    """持久化 Recovery 决策；resume 只准备 AgentRun，不调用 Provider。"""
    handle = None
    try:
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root, workspace_id=workspace_id, directory=directory, write=True
        )
        result = api.resolve_recovery_by_id(
            report_id,
            command_id=command_id,
            resolution=resolution,
            item_id=item_id,
        )
        _emit_model(result.value)
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@state_app.command("doctor")
def state_doctor(
    workspace_id: str = typer.Option(..., "--workspace-id"),
    as_json: bool = typer.Option(False, "--json"),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    from morrow.application.doctor import OperationalDoctor

    try:
        application = build_cli_application(state_root=state_root)
        doctor = OperationalDoctor(OperationalStore(application.data_root.root))
        report = doctor.inspect(workspace_id)
        if as_json:
            typer.echo(report.json_bytes().decode("utf-8"))
        else:
            typer.echo(f"health: {report.health.value}")
            typer.echo(f"schema_version: {report.schema_version}")
            for issue in report.issues:
                typer.echo(f"{issue.severity.value}: {issue.code} ({issue.count}) {issue.summary}")
        if report.health.value != "ok":
            raise typer.Exit(code=2)
    except typer.Exit:
        raise
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None


@state_app.command("events")
def state_events(
    workspace_id: str = typer.Option(..., "--workspace-id"),
    after_cursor: int = typer.Option(0, "--after", min=0),
    limit: int = typer.Option(100, "--limit", min=1, max=100),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    handle = None
    try:
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root, workspace_id=workspace_id, directory=Path("."), write=False
        )
        for event in api.list_events(after_cursor=after_cursor, limit=limit).items:
            typer.echo(
                f"{event.cursor}\t{event.event_type}\t{event.aggregate_kind}\t{event.aggregate_id}"
            )
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@state_app.command("backup")
def state_backup(
    name: str | None = typer.Option(None, "--name"),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    handle = None
    try:
        _application, handle, _api, _doctor, backup = _state_services(
            state_root=state_root, workspace_id="ws_cli", directory=Path("."), write=True
        )
        _emit_model(backup.create(name))
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


@state_app.command("verify-backup")
def state_verify_backup(
    bundle: Path = typer.Argument(
        ...,
        help="待只读校验的完整 .bundle 备份目录（支持绝对路径或相对当前目录的路径）。",
    ),
    state_root: Path | None = typer.Option(
        None,
        "--state-root",
        help="可选：将校验范围限制到指定数据根的 backups/operational 目录（不打开其数据库）。",
    ),
) -> None:
    """只读校验完整 .bundle 备份目录；省略 --state-root 时不访问宿主库或默认状态目录。"""
    from morrow.application.backup import verify_backup_bundle

    try:
        report = verify_backup_bundle(bundle, state_root=state_root)
        _emit_model(report)
        if not report.ok:
            raise typer.Exit(code=2)
    except typer.Exit:
        raise
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None


@state_app.command("cleanup")
def state_cleanup(
    workspace_id: str = typer.Option(
        ...,
        "--workspace-id",
        help="用于打开本地状态与回执的工作区；清理范围始终是整个数据根全部工作区。",
    ),
    apply: bool = typer.Option(
        False,
        "--apply",
        help="将已验证的非托管孤儿文件移入私有隔离区（须同时传 --preview-digest）；不销毁原字节。",
    ),
    preview_digest: str | None = typer.Option(
        None,
        "--preview-digest",
        help="此前预览返回的 64 位小写十六进制摘要；配合 --apply 使用，防止范围漂移。",
    ),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
) -> None:
    import re

    from morrow.application.cleanup import CleanupPreviewChanged

    handle = None
    try:
        if apply and not preview_digest:
            _application, handle, api, _doctor, _backup = _state_services(
                state_root=state_root, workspace_id=workspace_id, directory=Path("."), write=False
            )
            preview = api.cleanup_orphans(dry_run=True)
            _emit_model(preview)
            typer.echo(
                "preview_digest_required: --apply requires --preview-digest "
                f"{preview.preview_digest} (scope: data-root); no files were moved",
                err=True,
            )
            raise typer.Exit(code=2)
        if preview_digest is not None and not re.fullmatch(r"[a-f0-9]{64}", preview_digest):
            raise ValueError("preview_digest must be a 64-character lowercase hex digest")
        _application, handle, api, _doctor, _backup = _state_services(
            state_root=state_root, workspace_id=workspace_id, directory=Path("."), write=apply
        )
        _emit_model(api.cleanup_orphans(dry_run=not apply, expected_digest=preview_digest))
    except typer.Exit:
        raise
    except CleanupPreviewChanged:
        typer.echo(
            "preview_changed: cleanup targets or references changed; re-run preview first",
            err=True,
        )
        raise typer.Exit(code=2) from None
    except Exception as exc:
        _cli_error(exc)
        raise typer.Exit(code=2) from None
    finally:
        _close_state(handle)


def main() -> None:
    app()

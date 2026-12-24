"""Focused Stage 7 Agent-definition and Workflow CLI surfaces."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Mapping
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import fields, is_dataclass, replace
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, urlencode

import typer
import yaml

from morrow.adapters.state.artifacts import FilesystemArtifactStore
from morrow.adapters.state.definition_yaml import (
    AgentDefinitionYamlStore,
    WorkflowDefinitionYamlStore,
)
from morrow.adapters.state.extension_yaml import ExtensionYamlError
from morrow.adapters.state.operational import OperationalStore
from morrow.application.agent_runs.errors import AgentRunPreparationError
from morrow.core.agent_definitions import AgentDefinitionSource
from morrow.core.agent_runs import AgentDefinitionRef
from morrow.core.application import ApplicationCommandDisposition, ApplicationError
from morrow.core.artifacts import ArtifactError
from morrow.core.capabilities import PermissionPreset, PermissionProfile, ProcessIsolation
from morrow.core.store import StorageError, StorageErrorCode, StoreOpenMode
from morrow.core.workflows.contracts import TaskContract
from morrow.core.workflows.definitions import WorkflowDefinitionSource
from morrow.core.workflows.patches import FutureGraphPatch
from morrow.core.workflows.runs import WorkflowStatus
from morrow.interfaces.cli_support import build_cli_application
from morrow.interfaces.cli_support import resolve_registered_workspace as _identity
from morrow.interfaces.core_client import (
    CoreClient,
    CoreConnectionError,
    CoreNotRunningError,
    CoreRequestUncertainError,
)
from morrow.services.workspace import WorkspaceError, WorkspaceWriterLock

agent_app = typer.Typer(help="Agent definition desired state and immutable publication.")
workflow_app = typer.Typer(help="Static Workflow definition, execution and recovery management.")
node_app = typer.Typer(help="Workflow NodeRun inspection.")
patch_app = typer.Typer(help="Validate, save, and apply exact future-only graph patches.")
replan_app = typer.Typer(
    help="Review, approve or reject global replan proposals and audit history."
)
workflow_app.add_typer(replan_app, name="replan")
policy_app = typer.Typer(help="Explicit global/workspace orchestration policy.")
workflow_app.add_typer(node_app, name="node")
workflow_app.add_typer(patch_app, name="patch")
workflow_app.add_typer(policy_app, name="policy")
_CLI_PERMISSION_PROFILE: ContextVar[PermissionProfile | None] = ContextVar(
    "workflow_cli_permission_profile", default=None
)


_CLI_CORE_WORKSPACE: ContextVar[str | None] = ContextVar(
    "workflow_cli_core_workspace_id", default=None
)


_CLI_ERRORS = (
    ApplicationError,
    AgentRunPreparationError,
    ArtifactError,
    CoreConnectionError,
    ExtensionYamlError,
    OSError,
    StorageError,
    ValueError,
    WorkspaceError,
    yaml.YAMLError,
)


@agent_app.callback()
@workflow_app.callback()
def definition_options(
    ctx: typer.Context,
    permission_mode: PermissionPreset = typer.Option(
        PermissionPreset.MANUAL,
        "--permission-mode",
        "--mode",
        help="权限预设：manual、auto-safe、auto-sandboxed 或 full-access-manual。",
    ),
    core_workspace_id: str | None = typer.Option(
        None, "--core-workspace-id", help="Select the running Core by startup workspace ID."
    ),
) -> None:
    """Freeze one permission profile for definition publication and Workflow execution."""

    profile_token = _CLI_PERMISSION_PROFILE.set(PermissionProfile.from_preset(permission_mode))
    core_token = _CLI_CORE_WORKSPACE.set(core_workspace_id)
    ctx.call_on_close(lambda: _CLI_PERMISSION_PROFILE.reset(profile_token))
    ctx.call_on_close(lambda: _CLI_CORE_WORKSPACE.reset(core_token))


def _dump(value) -> None:
    typer.echo(json.dumps(_jsonable(value), ensure_ascii=False, sort_keys=True, allow_nan=False))


def _jsonable(value):
    if isinstance(value, Enum):
        return _jsonable(value.value)
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: _jsonable(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f"unsupported CLI JSON value: {type(value).__name__}")


def _workflow_run_exit_code(run) -> int:
    status = getattr(run.status, "value", run.status)
    return 0 if status == "completed" else 1


_MAX_INPUT_CHARS = 1024 * 1024


def _source(path: Path, model):
    raw = path.read_bytes()
    if len(raw) > _MAX_INPUT_CHARS:
        raise ValueError(f"input file exceeds the {_MAX_INPUT_CHARS}-byte limit: {path}")
    return model.model_validate(yaml.safe_load(raw.decode("utf-8")))


def _permission_profile() -> PermissionProfile:
    return _CLI_PERMISSION_PROFILE.get() or PermissionProfile()


def _native_sandbox(profile: PermissionProfile) -> bool:
    if profile.process_isolation is not ProcessIsolation.NATIVE_SANDBOX:
        return False
    from morrow.adapters.local.sandbox import default_sandbox_backend

    capability = default_sandbox_backend().probe()
    if not capability.supported:
        raise ValueError(
            f"Auto Sandboxed is unavailable ({capability.reason}); refusing Host fallback"
        )
    return True


@contextmanager
def _definition_services(*, state_root, workspace_id, directory, write, target=None):
    if target is None:
        application = build_cli_application(state_root=state_root)
        identity = _identity(application, workspace_id, directory)
        expectation = (
            application.workspace_service.capture_identity_expectation(
                identity,
                input_path=directory if workspace_id is None else None,
            )
            if write and hasattr(application.workspace_service, "capture_identity_expectation")
            else None
        )
        lock = (
            WorkspaceWriterLock(application.data_root, identity.workspace_id)
            if write
            else nullcontext()
        )
    else:
        application, identity = target
        expectation = None
        lock = nullcontext()
    with lock:
        if expectation is not None:
            identity = application.workspace_service.verify_locked_identity(expectation)
        with _definition_store(application, identity, write=write) as services:
            yield services


@contextmanager
def _definition_store(application, identity, *, write):
    from morrow.adapters.state.journal import SqliteOperationalJournal
    from morrow.application.agent_definitions.builtins import builtin_definitions
    from morrow.application.agent_definitions.publication import AgentDefinitionPublicationService
    from morrow.application.workflows.builtins import visible_builtin_workflows
    from morrow.application.workflows.management import WorkflowManagementService
    from morrow.application.workflows.publication import WorkflowCompilationService
    from morrow.application.workflows.queries import WorkflowQueryService
    from morrow.bootstrap import build_definition_catalog

    store = OperationalStore(application.data_root.root)
    try:
        handle = store.open(StoreOpenMode.READ_WRITE if write else StoreOpenMode.READ_ONLY)
    except StorageError as exc:
        if write and exc.code is StorageErrorCode.NOT_FOUND:
            handle = store.initialize()
        else:
            raise
    try:
        journal = SqliteOperationalJournal(handle)
        config = application.global_store.load().value
        active_model = config.active_model if config is not None else None
        profile = _permission_profile()
        native_sandbox = _native_sandbox(profile)
        catalog = build_definition_catalog(
            config=config,
            journal=journal,
            workspace_id=identity.workspace_id,
            process_isolation=profile.process_isolation,
            native_sandbox=native_sandbox,
        )
        agents = AgentDefinitionPublicationService(
            journal,
            workspace_id=identity.workspace_id,
            catalog=catalog,
            id_source=application.id_source,
        )
        compiler = WorkflowCompilationService(
            journal,
            workspace_id=identity.workspace_id,
            catalog=catalog,
            id_source=application.id_source,
        )
        packaged_agents = builtin_definitions(active_model) if active_model is not None else ()
        refs = {}
        for source in packaged_agents:
            head = journal.agent_definitions.get_head(identity.workspace_id, source.definition_id)
            version = (
                journal.agent_definitions.get_version(identity.workspace_id, head.version_id)
                if head is not None
                else None
            )
            if version is not None:
                refs[source.definition_id] = AgentDefinitionRef(
                    definition_id=source.definition_id,
                    version_id=version.version_id,
                    content_hash=version.content_hash,
                )
        packaged_workflows = visible_builtin_workflows(refs, native_sandbox=native_sandbox)
        agent_sources = AgentDefinitionYamlStore(application.data_root.root)
        workflow_sources = WorkflowDefinitionYamlStore(application.data_root.root)
        management = WorkflowManagementService(
            workspace_id=identity.workspace_id,
            agent_sources=agent_sources,
            workflow_sources=workflow_sources,
            agent_publication=agents,
            workflow_publication=compiler,
            runtime=None,
            active_model=active_model,
            agent_builtins=packaged_agents,
            workflow_builtins=packaged_workflows,
        )
        queries = WorkflowQueryService(
            journal,
            workspace_id=identity.workspace_id,
            agent_sources=agent_sources,
            workflow_sources=workflow_sources,
            agent_builtins=packaged_agents,
            workflow_builtins=packaged_workflows,
        )
        yield application, identity, journal, management, queries
    finally:
        handle.close()


def _options(workspace_id, directory, state_root):
    return {"workspace_id": workspace_id, "directory": directory, "state_root": state_root}


def _read_core(options, path, key):
    with _workflow_target(options, write=False) as (_, _, request):
        if request is None:
            raise CoreConnectionError("The selected Core is unavailable")
        payload = request("GET", path)[key]
        typer.echo("workflow_output_format=core-v1", err=True)
        _dump(payload)


def _require_local_command(command):
    if _CLI_CORE_WORKSPACE.get():
        raise CoreConnectionError(f"{command} has no Core endpoint")


def _fail(exc):
    typer.echo(str(exc), err=True)
    raise typer.Exit(code=2) from None


@agent_app.command("list")
def agent_list(
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
):
    try:
        if _CLI_CORE_WORKSPACE.get():
            return _read_core(
                _options(workspace_id, directory, state_root),
                "/catalog/agent-definitions",
                "agent_definitions",
            )
        with _definition_services(
            write=False, **_options(workspace_id, directory, state_root)
        ) as ctx:
            _dump(ctx[4].list_agent_definitions())
    except _CLI_ERRORS as exc:
        _fail(exc)


@agent_app.command("show")
def agent_show(
    definition_id: str,
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
):
    try:
        if _CLI_CORE_WORKSPACE.get():
            return _read_core(
                _options(workspace_id, directory, state_root),
                f"/catalog/agent-definitions/{quote(definition_id, safe='')}",
                "agent_definition",
            )
        with _definition_services(
            write=False, **_options(workspace_id, directory, state_root)
        ) as ctx:
            value = ctx[4].get_agent_definition(definition_id)
            if value is None:
                raise ValueError("Agent definition is missing")
            _dump(value)
    except _CLI_ERRORS as exc:
        _fail(exc)


def _write_definition(kind, operation, path, expected, options, command_id):
    model = AgentDefinitionSource if kind == "agent" else WorkflowDefinitionSource
    source = _source(path, model)
    definition_id = source.definition_id if kind == "agent" else source.workflow_definition_id
    with _workflow_target(options, write=True) as (application, identity, request):
        cid = _command_id(application, command_id)
        if request is not None:
            endpoint = f"/{kind}-definitions"
            method = "POST"
            if operation == "update":
                method = "PUT"
                endpoint += "/" + quote(definition_id, safe="")
            value = request(
                method,
                endpoint,
                {
                    "command_id": cid,
                    "source": source.model_dump(mode="json"),
                    "expected_source_revision": expected,
                },
            )
            definition = value.get("result", value)[kind + "_definition"]
            _dump(
                {"source": definition["source"], "source_revision": definition["source_revision"]}
            )
        else:
            with _definition_services(write=True, target=(application, identity), **options) as ctx:
                method = getattr(ctx[3], f"{operation}_{kind}_source")
                _dump(method(source, expected_source_revision=expected))


def _agent_write(operation, path, expected, workspace_id, directory, state_root, command_id):
    _write_definition(
        "agent",
        operation,
        path,
        expected,
        _options(workspace_id, directory, state_root),
        command_id,
    )


@agent_app.command("create")
def agent_create(
    file: Path = typer.Option(..., "--file", exists=True, dir_okay=False),
    expected_revision: int = typer.Option(..., "--expected-revision", min=0),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
    command_id: str | None = typer.Option(None, "--command-id"),
):
    try:
        _agent_write(
            "create", file, expected_revision, workspace_id, directory, state_root, command_id
        )
    except _CLI_ERRORS as exc:
        _fail(exc)


@agent_app.command("edit")
def agent_edit(
    file: Path = typer.Option(..., "--file", exists=True, dir_okay=False),
    expected_revision: int = typer.Option(..., "--expected-revision", min=0),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
    command_id: str | None = typer.Option(None, "--command-id"),
):
    try:
        _agent_write(
            "update", file, expected_revision, workspace_id, directory, state_root, command_id
        )
    except _CLI_ERRORS as exc:
        _fail(exc)


def _definition_action(kind, action, definition_id, expected, command_id, reason, options):
    if action == "validate":
        _require_local_command(f"{kind.capitalize()} validate")
        with _definition_services(write=False, **options) as ctx:
            _dump(getattr(ctx[3], f"validate_{kind}")(definition_id))
        return
    with _workflow_target(options, write=True) as (application, identity, request):
        cid = _command_id(application, command_id)
        if request is not None:
            body = {"action": action, "command_id": cid, "include_details": True}
            if expected is not None:
                body["expected_head_revision"] = expected
            encoded_id = quote(definition_id, safe="")
            if action == "revoke":
                body.update(version_id=definition_id, reason=reason)
                endpoint = f"/definition-versions/{kind}/{encoded_id}/revoke"
            else:
                endpoint = f"/definition-actions/{kind}/{encoded_id}"
            result = request("POST", endpoint, body)
            _dump(result["details"])
        else:
            with _definition_services(write=True, target=(application, identity), **options) as ctx:
                service = ctx[3]
                if action == "publish":
                    result = getattr(service, f"publish_{kind}")(
                        definition_id, expected_head_revision=expected, command_id=cid
                    )
                elif action in {"enable", "disable"}:
                    result = getattr(service, f"set_{kind}_enabled")(
                        definition_id, enabled=action == "enable", expected_head_revision=expected
                    )
                else:
                    method = (
                        service.revoke_agent_version
                        if kind == "agent"
                        else service.revoke_workflow_revision
                    )
                    result = method(definition_id, reason=reason, command_id=cid)
                _dump(result)


def _agent_action(action, definition_id, expected, command_id, reason, opts):
    _definition_action("agent", action, definition_id, expected, command_id, reason, opts)


def _common_agent_action(
    action, definition_id, expected, command_id, reason, workspace_id, directory, state_root
):
    try:
        _agent_action(
            action,
            definition_id,
            expected,
            command_id,
            reason,
            _options(workspace_id, directory, state_root),
        )
    except _CLI_ERRORS as exc:
        _fail(exc)


@agent_app.command("validate")
def agent_validate(
    definition_id: str,
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
):
    _common_agent_action(
        "validate", definition_id, None, None, None, workspace_id, directory, state_root
    )


@agent_app.command("publish")
def agent_publish(
    definition_id: str,
    expected_head_revision: int = typer.Option(..., "--expected-head-revision", min=0),
    command_id: str = typer.Option(..., "--command-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
):
    _common_agent_action(
        "publish",
        definition_id,
        expected_head_revision,
        command_id,
        None,
        workspace_id,
        directory,
        state_root,
    )


def _agent_toggle(
    enabled, definition_id, expected, workspace_id, directory, state_root, command_id
):
    _common_agent_action(
        "enable" if enabled else "disable",
        definition_id,
        expected,
        command_id,
        None,
        workspace_id,
        directory,
        state_root,
    )


@agent_app.command("enable")
def agent_enable(
    definition_id: str,
    expected_head_revision: int = typer.Option(..., "--expected-head-revision", min=1),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
    command_id: str | None = typer.Option(None, "--command-id"),
):
    _agent_toggle(
        True, definition_id, expected_head_revision, workspace_id, directory, state_root, command_id
    )


@agent_app.command("disable")
def agent_disable(
    definition_id: str,
    expected_head_revision: int = typer.Option(..., "--expected-head-revision", min=1),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
    command_id: str | None = typer.Option(None, "--command-id"),
):
    _agent_toggle(
        False,
        definition_id,
        expected_head_revision,
        workspace_id,
        directory,
        state_root,
        command_id,
    )


@agent_app.command("revoke")
def agent_revoke(
    version_id: str,
    reason: str = typer.Option(..., "--reason"),
    command_id: str = typer.Option(..., "--command-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
):
    _common_agent_action(
        "revoke", version_id, None, command_id, reason, workspace_id, directory, state_root
    )


@workflow_app.command("list")
def workflow_list(
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
):
    try:
        if _CLI_CORE_WORKSPACE.get():
            return _read_core(
                _options(workspace_id, directory, state_root),
                "/catalog/workflow-definitions",
                "workflow_definitions",
            )
        with _definition_services(
            write=False, **_options(workspace_id, directory, state_root)
        ) as ctx:
            _dump(ctx[4].list_workflow_definitions())
    except _CLI_ERRORS as exc:
        _fail(exc)


@workflow_app.command("runs")
def workflow_runs(
    limit: int = typer.Option(100, "--limit", min=1, max=100),
    after: str | None = typer.Option(None, "--after"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
):
    """List durable Workflow runs so interrupted foreground work remains discoverable."""

    try:
        if _CLI_CORE_WORKSPACE.get():
            query = {"limit": limit}
            if after is not None:
                query["after"] = after
            return _read_core(
                _options(workspace_id, directory, state_root),
                f"/workflow-runs?{urlencode(query)}",
                "workflow_runs",
            )
        with _definition_services(
            write=False, **_options(workspace_id, directory, state_root)
        ) as ctx:
            _dump(ctx[4].list_runs(limit=limit, after=after))
    except _CLI_ERRORS as exc:
        _fail(exc)


@workflow_app.command("consistency")
def workflow_consistency(
    session_id: str | None = typer.Option(None, "--session-id"),
    settle: bool = typer.Option(
        False,
        "--settle",
        help="关闭可证明安全的遗留叶子 TaskRun；默认只做只读检查。",
    ),
    command_id: str | None = typer.Option(
        None,
        "--command-id",
        help="幂等键；重试同一检查/收束时复用。省略时自动生成。",
    ),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
):
    """只读检查已结束运行留下的不一致；--settle 只关闭可证明安全的叶子。

    默认不执行任何业务工具，也不把已取消的运行改回 running。
    """
    from morrow.application.workflows.consistency import WorkflowConsistencyService

    try:
        _require_local_command("Workflow consistency")
        with _definition_services(
            write=settle, **_options(workspace_id, directory, state_root)
        ) as ctx:
            application, identity, journal = ctx[0], ctx[1], ctx[2]
            service = WorkflowConsistencyService(
                journal,
                identity.workspace_id,
                id_source=application.id_source,
            )
            if settle:
                report = service.settle(
                    session_id=session_id,
                    command_id=command_id or application.id_source.new_id("cmd"),
                )
            else:
                report = service.scan(session_id=session_id)
            _dump(report.wire())
            if report.findings and not settle:
                raise typer.Exit(code=1)
    except typer.Exit:
        raise
    except _CLI_ERRORS as exc:
        _fail(exc)


@workflow_app.command("show")
def workflow_show(
    definition_id: str,
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
):
    try:
        if _CLI_CORE_WORKSPACE.get():
            return _read_core(
                _options(workspace_id, directory, state_root),
                f"/catalog/workflow-definitions/{quote(definition_id, safe='')}",
                "workflow_definition",
            )
        with _definition_services(
            write=False, **_options(workspace_id, directory, state_root)
        ) as ctx:
            value = ctx[4].get_workflow_definition(definition_id)
            if value is None:
                raise ValueError("Workflow definition is missing")
            _dump(value)
    except _CLI_ERRORS as exc:
        _fail(exc)


def _workflow_write(operation, path, expected, workspace_id, directory, state_root, command_id):
    _write_definition(
        "workflow",
        operation,
        path,
        expected,
        _options(workspace_id, directory, state_root),
        command_id,
    )


@workflow_app.command("create")
def workflow_create(
    file: Path = typer.Option(..., "--file", exists=True, dir_okay=False),
    expected_revision: int = typer.Option(..., "--expected-revision", min=0),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
    command_id: str | None = typer.Option(None, "--command-id"),
):
    try:
        _workflow_write(
            "create", file, expected_revision, workspace_id, directory, state_root, command_id
        )
    except _CLI_ERRORS as exc:
        _fail(exc)


@workflow_app.command("edit")
def workflow_edit(
    file: Path = typer.Option(..., "--file", exists=True, dir_okay=False),
    expected_revision: int = typer.Option(..., "--expected-revision", min=0),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
    command_id: str | None = typer.Option(None, "--command-id"),
):
    try:
        _workflow_write(
            "update", file, expected_revision, workspace_id, directory, state_root, command_id
        )
    except _CLI_ERRORS as exc:
        _fail(exc)


@workflow_app.command("clone")
def workflow_clone(
    definition_id: str,
    new_definition_id: str,
    expected_revision: int = typer.Option(..., "--expected-revision", min=0),
    name: str | None = typer.Option(None, "--name"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
    command_id: str | None = typer.Option(None, "--command-id"),
):
    """Clone a visible Workflow into editable user-owned desired state."""

    options = _options(workspace_id, directory, state_root)
    try:
        with _workflow_target(options, write=True) as (application, identity, request):
            cid = _command_id(application, command_id)
            if request is not None:
                value = request(
                    "POST",
                    f"/definition-actions/workflow/{quote(definition_id, safe='')}",
                    {
                        "action": "clone",
                        "command_id": cid,
                        "include_details": True,
                        "new_definition_id": new_definition_id,
                        "expected_source_revision": expected_revision,
                        "name": name,
                    },
                )
                _dump(value["details"])
            else:
                with _definition_services(
                    write=True, target=(application, identity), **options
                ) as ctx:
                    _dump(
                        ctx[3].clone_workflow_source(
                            definition_id,
                            new_definition_id=new_definition_id,
                            expected_source_revision=expected_revision,
                            name=name,
                        )
                    )
    except _CLI_ERRORS as exc:
        _fail(exc)


def _workflow_action(
    action, identity, expected, command_id, reason, workspace_id, directory, state_root
):
    try:
        _definition_action(
            "workflow",
            action,
            identity,
            expected,
            command_id,
            reason,
            _options(workspace_id, directory, state_root),
        )
    except _CLI_ERRORS as exc:
        _fail(exc)


@workflow_app.command("validate")
def workflow_validate(
    definition_id: str,
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
):
    _workflow_action(
        "validate", definition_id, None, None, None, workspace_id, directory, state_root
    )


@workflow_app.command("publish")
def workflow_publish(
    definition_id: str,
    expected_head_revision: int = typer.Option(..., "--expected-head-revision", min=0),
    command_id: str = typer.Option(..., "--command-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
):
    _workflow_action(
        "publish",
        definition_id,
        expected_head_revision,
        command_id,
        None,
        workspace_id,
        directory,
        state_root,
    )


@workflow_app.command("enable")
def workflow_enable(
    definition_id: str,
    expected_head_revision: int = typer.Option(..., "--expected-head-revision", min=1),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
    command_id: str | None = typer.Option(None, "--command-id"),
):
    _workflow_action(
        "enable",
        definition_id,
        expected_head_revision,
        command_id,
        None,
        workspace_id,
        directory,
        state_root,
    )


@workflow_app.command("disable")
def workflow_disable(
    definition_id: str,
    expected_head_revision: int = typer.Option(..., "--expected-head-revision", min=1),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
    command_id: str | None = typer.Option(None, "--command-id"),
):
    _workflow_action(
        "disable",
        definition_id,
        expected_head_revision,
        command_id,
        None,
        workspace_id,
        directory,
        state_root,
    )


@workflow_app.command("revoke")
def workflow_revoke(
    revision_id: str,
    reason: str = typer.Option(..., "--reason"),
    command_id: str = typer.Option(..., "--command-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
):
    _workflow_action(
        "revoke", revision_id, None, command_id, reason, workspace_id, directory, state_root
    )


def _session_management(state_root, workspace_id, directory, session_id, *, persist_session=True):
    from morrow.bootstrap import bind_offline_workflow_tools, build_session_application

    application = build_cli_application(state_root=state_root)
    identity = _identity(application, workspace_id, directory)
    products = build_session_application(
        application,
        identity,
        resume_session_id=session_id,
        permission_profile=_permission_profile(),
        persist_session=persist_session,
    )
    try:
        bind_offline_workflow_tools(products, application, identity)
        return products
    except BaseException:
        products.persistence.store_session.close()
        raise


@workflow_app.command("plan")
def workflow_plan(
    request_file: Path = typer.Argument(..., exists=True, dir_okay=False),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
    command_id: str | None = typer.Option(
        None, "--command-id", help="Reuse the same ID when retrying Core."
    ),
):
    """Generate an editable Draft from a GraphPlanningRequest JSON/YAML file; never auto-run."""
    from morrow.core.orchestration import GraphPlanningRequest

    options = _options(workspace_id, directory, state_root)
    try:
        planning = _source(request_file, GraphPlanningRequest)
        with _workflow_target(options, write=True) as (application, _, request):
            if request is not None:
                cid = _command_id(application, command_id)
                _dump(
                    request(
                        "POST",
                        "/workflow-planner",
                        {
                            "command_id": cid,
                            "planning": planning.model_dump(mode="json"),
                        },
                    )["result"]
                )
            else:
                with _workflow_session(options) as products:
                    _dump(asyncio.run(products.plan_draft_generator.generate(planning)))
    except _CLI_ERRORS as exc:
        _fail(exc)


def _orchestration_service(state_root, workspace_id, directory):
    from morrow.adapters.state.extension_yaml import ExtensionYamlStore
    from morrow.application.workflows.orchestration_policy import OrchestrationPolicyService

    application = build_cli_application(state_root=state_root)
    identity = _identity(application, workspace_id, directory)
    return OrchestrationPolicyService(
        ExtensionYamlStore(application.data_root.root), workspace_id=identity.workspace_id
    )


@policy_app.command("show")
def orchestration_policy_show(
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
):
    try:
        _require_local_command("Orchestration policy show")
        _dump(_orchestration_service(state_root, workspace_id, directory).view())
    except _CLI_ERRORS as exc:
        _fail(exc)


@policy_app.command("set")
def orchestration_policy_set(
    policy_file: Path = typer.Argument(..., exists=True, dir_okay=False),
    expected_revision: int = typer.Option(..., "--expected-revision", min=0),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
    command_id: str | None = typer.Option(None, "--command-id"),
):
    from morrow.core.orchestration import OrchestrationPolicy

    options = _options(workspace_id, directory, state_root)
    try:
        policy = _source(policy_file, OrchestrationPolicy)
        with _workflow_target(options, write=True) as (application, _, request):
            cid = _command_id(application, command_id)
            if request is not None:
                _dump(
                    request(
                        "PUT",
                        "/orchestration-policies",
                        {
                            "command_id": cid,
                            "policy": policy.model_dump(mode="json"),
                            "expected_revision": expected_revision,
                        },
                    )["result"]
                )
            else:
                service = _orchestration_service(state_root, workspace_id, directory)
                _dump(service.put(policy, expected_revision=expected_revision))
    except _CLI_ERRORS as exc:
        _fail(exc)


@workflow_app.command("run")
def workflow_run(
    definition_id: str,
    revision: str | None = typer.Option(None, "--revision"),
    session: str = typer.Option(..., "--session"),
    root_task: str = typer.Option(..., "--root-task"),
    expected_task_version: int = typer.Option(..., "--expected-task-version", min=1),
    task: str | None = typer.Option(None, "--task"),
    stdin: bool = typer.Option(False, "--stdin"),
    command_id: str | None = typer.Option(None, "--command-id"),
    client_message_id: str | None = typer.Option(None, "--client-message-id"),
    ensure_published: bool = typer.Option(False, "--ensure-published"),
    expected_head_revision: int | None = typer.Option(None, "--expected-head-revision", min=0),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
):
    from morrow.application.workflows.start import StartWorkflowCommand

    resources = ExitStack()
    run_exit_code = 0
    try:
        if (task is None) == (not stdin):
            raise ValueError("choose exactly one bounded input source: --task TEXT or --stdin")
        if ensure_published and revision is not None:
            raise ValueError("omit --revision when using --ensure-published")
        if not ensure_published and revision is None:
            raise ValueError("plain workflow run requires an exact --revision")
        if ensure_published and expected_head_revision is None:
            raise ValueError("--ensure-published requires --expected-head-revision")
        if stdin:
            text = sys.stdin.read(_MAX_INPUT_CHARS + 1)
            if len(text) > _MAX_INPUT_CHARS:
                raise ValueError(f"stdin input exceeds the {_MAX_INPUT_CHARS}-character limit")
        else:
            text = task
        options = _options(workspace_id, directory, state_root)
        resources.enter_context(_workflow_target(options, write=True, foreground=True))
        products = _session_management(state_root, workspace_id, directory, session)
        resources.callback(products.persistence.store_session.close)
        command_id = command_id or products.persistence.id_source.new_id("cmd")
        typer.echo(f"command_id: {command_id}", err=True)
        publication = None
        if ensure_published:
            publish_command_id = products.persistence.id_source.new_id("cmd")
            typer.echo(f"publish_command_id: {publish_command_id}", err=True)
            publication = products.workflow_management.publish_workflow(
                definition_id,
                expected_head_revision=expected_head_revision,
                command_id=publish_command_id,
            )
            revision = publication.revision.workflow_revision_id
            label = "published_revision" if publication.created else "reused_revision"
            typer.echo(f"{label}: {revision}", err=True)
        if (
            products.workflow_management.requires_client_message(
                definition_id, revision_id=revision
            )
            and client_message_id is None
        ):
            client_message_id = products.persistence.id_source.new_id("msg")
            typer.echo(f"client_message_id: {client_message_id}", err=True)
        command = StartWorkflowCommand(
            workflow_definition_id=definition_id,
            workflow_revision_id=revision,
            session_id=session,
            root_task_run_id=root_task,
            expected_root_row_version=expected_task_version,
            contract=TaskContract(objective=text),
            command_id=command_id,
            client_message_id=client_message_id,
        )
        started = products.workflow_management.start_foreground(command)
        typer.echo(f"workflow_run_id: {started.run.workflow_run_id}", err=True)
        result = asyncio.run(products.workflow_management.drive_foreground(started))
        if publication is not None:
            result = replace(result, published=publication.created)
        _dump(result)
        run_exit_code = _workflow_run_exit_code(result.run)
    except _CLI_ERRORS as exc:
        _fail(exc)
    finally:
        resources.close()
    if run_exit_code:
        raise typer.Exit(code=run_exit_code)


@contextmanager
def _runtime_for_run(state_root, workspace_id, directory, workflow_run_id):
    with _definition_services(write=False, **_options(workspace_id, directory, state_root)) as ctx:
        recovery = ctx[4].get_run_recovery_view(workflow_run_id)
        if recovery is None:
            raise ValueError("Workflow run is missing")
    products = _session_management(
        state_root, workspace_id, directory, recovery.session_id, persist_session=False
    )
    try:
        yield products
    finally:
        products.persistence.store_session.close()


def _patch_action(
    action,
    workflow_run_id,
    base_revision,
    expected_parent_version,
    file,
    patch_id,
    requested_by,
    workspace_id,
    directory,
    state_root,
    command_id=None,
):
    from morrow.application.artifacts import ArtifactService
    from morrow.application.workflows.patching import PatchApplicationService
    from morrow.application.workflows.run_authority import WorkflowRunAuthority

    options = _options(workspace_id, directory, state_root)
    try:
        source = _source(file, WorkflowDefinitionSource)
        with _workflow_target(options, write=action != "validate") as (
            application,
            identity,
            request,
        ):
            patch = FutureGraphPatch(
                workflow_patch_id=patch_id,
                workspace_id=identity.workspace_id,
                parent_run_id=workflow_run_id,
                base_workflow_revision_id=base_revision,
                expected_parent_row_version=expected_parent_version,
                source=source,
                requested_by=requested_by,
            )
            cid = _command_id(application, command_id) if action != "validate" else None
            if request is not None:
                result = request(
                    "POST",
                    f"/patches/{action}",
                    {
                        "patch": patch.model_dump(mode="json"),
                        "include_details": True,
                        **({"command_id": cid} if cid else {}),
                    },
                )["result"]
                _dump(result.get("details", result))
            elif action == "validate":
                with _definition_services(
                    write=False, target=(application, identity), **options
                ) as ctx:
                    artifacts = ArtifactService(
                        journal=ctx[2],
                        filesystem=FilesystemArtifactStore(
                            OperationalStore(application.data_root.root).layout
                        ),
                        workspace_id=identity.workspace_id,
                        id_source=application.id_source,
                        clock=ctx[2].now,
                    )
                    patches = PatchApplicationService(
                        ctx[2],
                        workspace_id=identity.workspace_id,
                        catalog=ctx[3].workflow_publication.catalog,
                        id_source=application.id_source,
                        finalizer=None,
                        clock=ctx[2].now,
                        access_guard=WorkflowRunAuthority(
                            application, ctx[2], artifacts, identity.workspace_id
                        ).check_patch_access,
                    )
                    _dump(patches.validate(patch, active_model=ctx[3].active_model))
            else:
                with _workflow_session(options) as products:
                    management = products.workflow_management
                    if action == "save":
                        value, _ = products.workflow_runtime.patches.save_command(
                            patch, active_model=management.active_model, command_id=cid
                        )
                    else:
                        value = management.apply_patch(patch, command_id=cid)
                    _dump(value)
    except _CLI_ERRORS as exc:
        _fail(exc)


@contextmanager
def _workflow_session(options):
    products = _session_management(
        options["state_root"],
        options["workspace_id"],
        options["directory"],
        None,
        persist_session=False,
    )
    try:
        yield products
    finally:
        products.persistence.store_session.close()


@patch_app.command("validate")
def workflow_patch_validate(
    workflow_run_id: str,
    base_revision: str = typer.Option(..., "--base-revision"),
    expected_parent_version: int = typer.Option(..., "--expected-parent-version", min=1),
    file: Path = typer.Option(..., "--file", exists=True, dir_okay=False),
    patch_id: str = typer.Option(..., "--patch-id"),
    requested_by: str = typer.Option(..., "--requested-by"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
):
    _patch_action(
        "validate",
        workflow_run_id,
        base_revision,
        expected_parent_version,
        file,
        patch_id,
        requested_by,
        workspace_id,
        directory,
        state_root,
    )


@patch_app.command("save")
def workflow_patch_save(
    workflow_run_id: str,
    base_revision: str = typer.Option(..., "--base-revision"),
    expected_parent_version: int = typer.Option(..., "--expected-parent-version", min=1),
    file: Path = typer.Option(..., "--file", exists=True, dir_okay=False),
    patch_id: str = typer.Option(..., "--patch-id"),
    requested_by: str = typer.Option(..., "--requested-by"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
    command_id: str | None = typer.Option(
        None, "--command-id", help="Reuse the same ID when retrying."
    ),
):
    _patch_action(
        "save",
        workflow_run_id,
        base_revision,
        expected_parent_version,
        file,
        patch_id,
        requested_by,
        workspace_id,
        directory,
        state_root,
        command_id,
    )


@patch_app.command("apply")
def workflow_patch_apply(
    workflow_run_id: str,
    base_revision: str = typer.Option(..., "--base-revision"),
    expected_parent_version: int = typer.Option(..., "--expected-parent-version", min=1),
    file: Path = typer.Option(..., "--file", exists=True, dir_okay=False),
    patch_id: str = typer.Option(..., "--patch-id"),
    requested_by: str = typer.Option(..., "--requested-by"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
    command_id: str | None = typer.Option(
        None, "--command-id", help="Reuse the same ID when retrying."
    ),
):
    _patch_action(
        "apply",
        workflow_run_id,
        base_revision,
        expected_parent_version,
        file,
        patch_id,
        requested_by,
        workspace_id,
        directory,
        state_root,
        command_id,
    )


@contextmanager
def _control_service(*, state_root, workspace_id, directory):
    """Minimal Workflow control surface: the transition owner, nothing else."""
    from morrow.adapters.state.journal import SqliteOperationalJournal
    from morrow.application.workflows.transitions import WorkflowTransitionService

    application = build_cli_application(state_root=state_root)
    identity = _identity(application, workspace_id, directory)
    store = OperationalStore(application.data_root.root)
    try:
        handle = store.open(StoreOpenMode.READ_WRITE)
    except StorageError as exc:
        if exc.code is StorageErrorCode.NOT_FOUND:
            handle = store.initialize()
        else:
            raise
    try:
        journal = SqliteOperationalJournal(handle)
        yield WorkflowTransitionService(
            journal, workspace_id=identity.workspace_id, clock=journal.now
        )
    finally:
        handle.close()


@contextmanager
def _abandon_service(*, state_root, workspace_id, directory):
    from morrow.adapters.state.journal import SqliteOperationalJournal
    from morrow.application.workflows.finalizer import WorkflowOutcomeFinalizer
    from morrow.application.workflows.recovery import WorkflowAbandonService
    from morrow.application.workflows.transitions import WorkflowTransitionService

    application = build_cli_application(state_root=state_root)
    identity = _identity(application, workspace_id, directory)
    store = OperationalStore(application.data_root.root)
    try:
        handle = store.open(StoreOpenMode.READ_WRITE)
    except StorageError as exc:
        if exc.code is StorageErrorCode.NOT_FOUND:
            handle = store.initialize()
        else:
            raise
    try:
        journal = SqliteOperationalJournal(handle)
        transitions = WorkflowTransitionService(
            journal, workspace_id=identity.workspace_id, clock=journal.now
        )
        finalizer = WorkflowOutcomeFinalizer(
            journal,
            workspace_id=identity.workspace_id,
            transitions=transitions,
            id_source=application.id_source,
            clock=journal.now,
        )
        yield WorkflowAbandonService(transitions=transitions, finalizer=finalizer)
    finally:
        handle.close()


def _offline_run_control(transitions, action, run_id, command_id, *, management=None):
    from morrow.application.workflows.run_controls import WorkflowRunControls

    runtime = (
        management.runtime if management is not None else SimpleNamespace(transitions=transitions)
    )
    context = SimpleNamespace(
        journal=transitions.journal,
        workspace_id=transitions.workspace_id,
        runtime=runtime,
        management=management,
    )
    return WorkflowRunControls(context).command(action, run_id, command_id=command_id)


def _report_control(receipt, stage):
    if receipt is not None:
        typer.echo(
            json.dumps({"stage": stage, "command_receipt": _jsonable(receipt)}, sort_keys=True),
            err=True,
        )


@workflow_app.command("status")
def workflow_status(
    workflow_run_id: str,
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
):
    try:
        if _CLI_CORE_WORKSPACE.get():
            return _read_core(
                _options(workspace_id, directory, state_root),
                f"/workflow-runs/{quote(workflow_run_id, safe='')}",
                "view",
            )
        with _definition_services(
            write=False, **_options(workspace_id, directory, state_root)
        ) as ctx:
            value = ctx[4].get_run_view(workflow_run_id)
            if value is None:
                raise ValueError("Workflow run is missing")
            _dump(value)
    except _CLI_ERRORS as exc:
        _fail(exc)


@workflow_app.command("rerun")
def workflow_rerun(
    workflow_run_id: str,
    full: bool = typer.Option(
        False,
        "--full",
        help="Execute the full graph without inherited outputs; otherwise retry failed nodes.",
    ),
    command_id: str | None = typer.Option(None, "--command-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
):
    """Create a new-budget rerun and reopen an eligible root TaskRun."""

    try:
        options = _options(workspace_id, directory, state_root)
        with _workflow_control_target(workflow_run_id, "rerun", command_id, **options) as (
            submit,
            cid,
        ):
            if submit is not None:
                result = submit(full=full)
                child_id = result["child"]["workflow_run_id"]
            else:
                with _runtime_for_run(
                    state_root, workspace_id, directory, workflow_run_id
                ) as products:
                    result = products.workflow_management.rerun(
                        workflow_run_id, full=full, command_id=cid
                    )
                    child_id = result.child.workflow_run_id
            typer.echo(f"new_budget_root: {child_id}", err=True)
            _dump(result)
    except _CLI_ERRORS as exc:
        _fail(exc)


def _command_id(application, command_id):
    cid = command_id or application.id_source.new_id("cmd")
    if command_id is None:
        typer.echo(f"command_id: {cid}", err=True)
    return cid


@contextmanager
def _workflow_target(options, *, write, foreground=False):
    application = build_cli_application(state_root=options["state_root"])
    identity = _identity(application, options["workspace_id"], options["directory"])
    client = None
    selected_core = _CLI_CORE_WORKSPACE.get()
    if selected_core and foreground:
        raise CoreConnectionError("--core-workspace-id requires an online command")
    if not foreground:
        root = application.data_root.root
        if selected_core:
            client = CoreClient.discover(root, selected_core, identity.workspace_id)
        else:
            try:
                exact = CoreClient.discover(root, identity.workspace_id)
            except CoreNotRunningError:
                exact = None
            if exact is not None and exact.workspace_id == identity.workspace_id:
                client = exact
            else:
                try:
                    candidate = CoreClient.discover(root, None, identity.workspace_id)
                except CoreNotRunningError:
                    candidate = None
                if candidate is not None and (
                    candidate.workspace_id == identity.workspace_id
                    or candidate.workspace_scoped_workflows
                ):
                    client = candidate
    if client is not None:
        prefix = "/v1"
        if client.workspace_id != identity.workspace_id:
            prefix += "/workspaces/" + quote(identity.workspace_id, safe="")

        def request(method, path, body=None):
            try:
                return client.request(method, prefix + path, body)
            except CoreRequestUncertainError:
                cid = body and body.get("command_id")
                if not cid:
                    raise
                # Reconcile against the same Core and immutable command identity.
                try:
                    return client.request(method, prefix + path, body)
                except CoreRequestUncertainError as exc:
                    raise CoreRequestUncertainError(
                        f"Core outcome uncertain for command {cid}. Check its receipt before retrying."
                    ) from exc

        yield application, identity, request
    else:
        expectation = (
            application.workspace_service.capture_identity_expectation(
                identity,
                input_path=options["directory"] if options["workspace_id"] is None else None,
            )
            if write and hasattr(application.workspace_service, "capture_identity_expectation")
            else None
        )
        lock = (
            WorkspaceWriterLock(application.data_root, identity.workspace_id)
            if write
            else nullcontext()
        )
        with lock:
            if expectation is not None:
                identity = application.workspace_service.verify_locked_identity(expectation)
            yield application, identity, None


@contextmanager
def _workflow_control_target(workflow_run_id, action, command_id, **options):
    with _workflow_target(options, write=True) as (application, _identity, request):
        cid = command_id or application.id_source.new_id("cmd")
        typer.echo(f"command_id: {cid}", err=True)
        if request is None:
            yield None, cid
        else:
            path = f"/workflow-runs/{quote(workflow_run_id, safe='')}/{action}"

            def submit(**body):
                response = request("POST", path, {"command_id": cid, **body})
                _report_control(
                    response.get("receipt"), "settled" if action == "abandon" else "accepted"
                )
                return response["result"]

            yield submit, cid


@workflow_app.command("pause")
def workflow_pause(
    workflow_run_id: str,
    command_id: str | None = typer.Option(None, "--command-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
):
    """Record the durable pause fact; a running Workflow drains, then pauses."""

    try:
        options = _options(workspace_id, directory, state_root)
        with _workflow_control_target(workflow_run_id, "pause", command_id, **options) as (
            submit,
            cid,
        ):
            if submit is not None:
                _dump(submit()["run"])
            else:
                with _control_service(**options) as transitions:
                    run, receipt = _offline_run_control(transitions, "pause", workflow_run_id, cid)
                    _report_control(receipt, "accepted")
                    _dump(run)
    except _CLI_ERRORS as exc:
        _fail(exc)


@workflow_app.command("resume")
def workflow_resume(
    workflow_run_id: str,
    command_id: str | None = typer.Option(None, "--command-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
):
    try:
        options = _options(workspace_id, directory, state_root)
        with _workflow_control_target(workflow_run_id, "resume", command_id, **options) as (
            submit,
            cid,
        ):
            if submit is not None:
                _dump(submit()["run"])
            else:
                with _runtime_for_run(
                    state_root, workspace_id, directory, workflow_run_id
                ) as products:
                    management = products.workflow_management
                    runtime = management.runtime
                    run, receipt = _offline_run_control(
                        runtime.transitions, "resume", workflow_run_id, cid, management=management
                    )
                    _report_control(receipt, "accepted")
                    run = asyncio.run(runtime.scheduler.recover(run.workflow_run_id))
                    _dump(run)
                    if _workflow_run_exit_code(run):
                        raise typer.Exit(code=1)
    except _CLI_ERRORS as exc:
        _fail(exc)


@workflow_app.command("cancel")
def workflow_cancel(
    workflow_run_id: str,
    command_id: str | None = typer.Option(None, "--command-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
):
    """Record the durable user-cancel intent; in-flight nodes settle in the owning process."""

    try:
        options = _options(workspace_id, directory, state_root)
        with _workflow_control_target(workflow_run_id, "cancel", command_id, **options) as (
            submit,
            cid,
        ):
            if submit is not None:
                result = submit()
                _dump(
                    {"run": result["run"], "cancel_settled": result["run"]["status"] == "cancelled"}
                )
                return
            with _abandon_service(**options) as service:
                transitions = service.transitions
                run, receipt = _offline_run_control(transitions, "cancel", workflow_run_id, cid)
                _report_control(receipt, "accepted")
                active = any(
                    node.status in {WorkflowStatus.RUNNING, WorkflowStatus.BLOCKED}
                    for node in transitions.journal.workflows.list_nodes(
                        transitions.workspace_id, workflow_run_id
                    )
                )
                if not active and not run.status.terminal:
                    run = service.finalizer.finalize_cancel(workflow_run_id)
            if active and not run.status.terminal:
                with _runtime_for_run(
                    state_root, workspace_id, directory, workflow_run_id
                ) as products:
                    run = asyncio.run(
                        products.workflow_management.runtime.scheduler.recover(workflow_run_id)
                    )
            settled = run.status is WorkflowStatus.CANCELLED
            _dump({"run": run, "cancel_settled": settled})
            if not settled:
                raise typer.Exit(code=1)
    except _CLI_ERRORS as exc:
        _fail(exc)


@workflow_app.command("abandon")
def workflow_abandon(
    workflow_run_id: str,
    expected_row_version: int = typer.Option(..., "--expected-row-version", min=1),
    command_id: str | None = typer.Option(None, "--command-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
):
    try:
        options = _options(workspace_id, directory, state_root)
        with _workflow_control_target(workflow_run_id, "abandon", command_id, **options) as (
            submit,
            cid,
        ):
            if submit is not None:
                settled = submit(expected_row_version=expected_row_version)
                _dump(settled["run"])
                if settled["run"]["status"] != "cancelled":
                    raise typer.Exit(code=1)
            else:
                with _abandon_service(**options) as service:
                    journal = service.transitions.journal
                    ws = service.transitions.workspace_id
                    replayed = journal.get_application_command_receipt(ws, cid) is not None
                    run = service.abandon(
                        workflow_run_id,
                        expected_row_version=expected_row_version,
                        command_id=cid,
                    )
                    receipt = journal.get_application_command_receipt(ws, cid)
                    if replayed and receipt is not None:
                        receipt = receipt.model_copy(
                            update={"disposition": ApplicationCommandDisposition.REPLAY}
                        )
                    _report_control(receipt, "settled")
                    _dump(run)
                    if run.status is not WorkflowStatus.CANCELLED:
                        raise typer.Exit(code=1)
    except _CLI_ERRORS as exc:
        _fail(exc)


@node_app.command("show")
def node_show(
    node_run_id: str,
    run_id: str | None = typer.Option(None, "--run-id", help="Parent run for a Core query."),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
):
    try:
        if _CLI_CORE_WORKSPACE.get():
            if run_id is None:
                raise ValueError("Core node inspection requires --run-id")
            return _read_core(
                _options(workspace_id, directory, state_root),
                f"/workflow-runs/{quote(run_id, safe='')}/nodes/{quote(node_run_id, safe='')}",
                "view",
            )
        with _definition_services(
            write=False, **_options(workspace_id, directory, state_root)
        ) as ctx:
            value = ctx[4].get_node_view(node_run_id)
            if value is None or (run_id is not None and value.node.workflow_run_id != run_id):
                raise ValueError("Workflow node is missing")
            _dump(value)
    except _CLI_ERRORS as exc:
        _fail(exc)


@replan_app.command("list")
def workflow_replan_list(
    run_id: str,
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
):
    """Show exact before/after diff, risk, decisions and auto-applied history."""

    from morrow.adapters.state.journal import SqliteOperationalJournal
    from morrow.application.workflows.replan import replan_views

    options = _options(workspace_id, directory, state_root)
    try:
        with _workflow_target(options, write=False) as (application, identity, request):
            if request is not None:
                _dump(
                    request("GET", f"/workflow-runs/{quote(run_id, safe='')}/replans")["proposals"]
                )
            else:
                store = OperationalStore(application.data_root.root)
                handle = store.open(StoreOpenMode.READ_ONLY)
                try:
                    _dump(
                        replan_views(
                            SqliteOperationalJournal(handle), identity.workspace_id, run_id
                        )
                    )
                finally:
                    handle.close()
    except _CLI_ERRORS as exc:
        _fail(exc)


@replan_app.command("decide")
def workflow_replan_decide(
    proposal_id: str,
    approve: bool = typer.Option(..., "--approve/--reject"),
    expected_row_version: int = typer.Option(..., "--expected-row-version", min=1),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
    command_id: str | None = typer.Option(
        None, "--command-id", help="Reuse the same ID when retrying."
    ),
):
    """Decide the displayed exact proposal; conflicts require a new proposal."""
    options = _options(workspace_id, directory, state_root)
    try:
        with _workflow_target(options, write=True) as (application, _, request):
            cid = _command_id(application, command_id)
            if request is not None:
                path = f"/replans/{quote(proposal_id, safe='')}/decide"
                _dump(
                    request(
                        "POST",
                        path,
                        {
                            "command_id": cid,
                            "approved": approve,
                            "expected_row_version": expected_row_version,
                        },
                    )["result"]
                )
            else:
                with _workflow_session(options) as products:
                    coordinator = products.workflow_runtime.replan
                    result, _ = coordinator.decide_command(
                        proposal_id,
                        approved=approve,
                        expected_row_version=expected_row_version,
                        command_id=cid,
                    )
                    _dump(coordinator.view(result))
    except _CLI_ERRORS as exc:
        _fail(exc)


@replan_app.command("process")
def workflow_replan_process(
    run_id: str,
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    directory: Path = typer.Option(Path("."), "--dir", exists=True, file_okay=False),
    state_root: Path | None = typer.Option(None, "--state-root", hidden=True),
    expected_row_version: int | None = typer.Option(None, "--expected-row-version", min=1),
    command_id: str | None = typer.Option(None, "--command-id"),
):
    """Consume durable settled signals after restart; obey current policy and Pause/Drain."""

    from morrow.application.workflows.replan import replan_views

    options = _options(workspace_id, directory, state_root)
    try:
        with _workflow_target(options, write=True) as (application, identity, request):
            if request is not None:
                path = f"/workflow-runs/{quote(run_id, safe='')}/replans/process"
                cid = _command_id(application, command_id)
                _dump(
                    request(
                        "POST",
                        path,
                        {"command_id": cid, "expected_row_version": expected_row_version},
                    )["result"]["proposals"]
                )
                return

            from morrow.application.workflows.replan import planning_binding_for_run, replan_views

            with _definition_store(application, identity, write=False) as services:
                journal = services[2]
                wid = identity.workspace_id
                run = journal.workflows.get_run(wid, run_id)
                if run is None:
                    raise ValueError("Workflow run is missing")
                if expected_row_version is not None and run.row_version != expected_row_version:
                    raise ValueError("Workflow run version changed; refresh and retry")
                signals = journal.workflows.list_replan_signals(wid, run_id, pending_only=True)
                if not signals:
                    _dump(replan_views(journal, wid, run_id))
                    return
                if planning_binding_for_run(journal, run) is not None:
                    raise CoreConnectionError("Process chat replan signals through the owning Core")
            with _workflow_session(options) as products:
                coordinator = products.workflow_runtime.replan
                coordinator.process_signals(run_id)
                _dump(coordinator.list(run_id))
    except _CLI_ERRORS as exc:
        _fail(exc)

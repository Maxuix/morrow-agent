from __future__ import annotations

import asyncio
import json

import pytest
from pydantic import ValidationError

from fixtures.credentials import MemoryCredentialStore
from fixtures.testing import ScriptedModelProvider, make_context_builder, make_run_policy
from morrow.application.configuration import (
    ConfigurationChangeStatus,
    ConfigurationCommand,
    ProfileSaveStatus,
    UpdateConfigurationArguments,
    make_configuration_tool,
)
from morrow.application.orchestrator import DispatchResult
from morrow.bootstrap import build_application, build_session_application
from morrow.core.models import (
    AgentEvent,
    AssistantMessage,
    FinishReason,
    FunctionToolCall,
    ModelRef,
    Profile,
    StatePresence,
    StateWriteResult,
    StateWriteStatus,
    ToolApprovalDecision,
    ToolApprovalRequest,
)
from morrow.interfaces.terminal import TerminalApprovalPort
from morrow.runtime.agent import AgentLoop
from morrow.runtime.policy import ToolApproval
from morrow.runtime.session import Session
from morrow.runtime.tools import ToolErrorCode, ToolExecutor, ToolRegistry
from morrow.services.profile_configuration import (
    ConfigPatchService,
    ConfigurationConflictError,
    ConfigurationNotFoundError,
    ConfigurationReadOnlyError,
    ConfigurationStateError,
    ConfigurationValidationError,
)


class _Approval:
    def __init__(self, approved: bool) -> None:
        self.approved = approved
        self.requests: list[ToolApprovalRequest] = []

    async def request(self, request: ToolApprovalRequest) -> ToolApprovalDecision:
        self.requests.append(request)
        return ToolApprovalDecision(approved=self.approved)


class _BlockingApproval:
    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def request(self, request: ToolApprovalRequest) -> ToolApprovalDecision:
        del request
        self.started.set()
        await asyncio.Event().wait()
        return ToolApprovalDecision(approved=True)


class _SequenceApproval:
    def __init__(self, decisions: list[bool]) -> None:
        self.decisions = list(decisions)
        self.requests: list[ToolApprovalRequest] = []

    async def request(self, request: ToolApprovalRequest) -> ToolApprovalDecision:
        self.requests.append(request)
        return ToolApprovalDecision(approved=self.decisions.pop(0))


class _ApplyThenBlockApproval:
    def __init__(self) -> None:
        self.calls = 0
        self.second_started = asyncio.Event()

    async def request(self, request: ToolApprovalRequest) -> ToolApprovalDecision:
        del request
        self.calls += 1
        if self.calls == 1:
            return ToolApprovalDecision(approved=True)
        self.second_started.set()
        await asyncio.Event().wait()
        return ToolApprovalDecision(approved=True)


class _BlockingApprovalTerminal:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancelled = False
        self.console = self

    def print(self, *values, **kwargs) -> None:
        del values, kwargs

    async def prompt(self, session, message="你 > "):
        del session, message
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


def _products(tmp_path, *, profile: Profile | None = None):
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    project = tmp_path / "project"
    project.mkdir()
    identity = app.workspace_service.confirm(app.workspace_service.resolve(project))
    if profile is not None:
        app.project_store.write_profile(identity.workspace_id, profile)
    session = Session(
        session_id="s",
        profile=profile,
    )
    service = ConfigPatchService(app.project_store, identity.workspace_id, session)
    return app, identity, session, service


def _configuration_call(call_id: str, payload: dict) -> FunctionToolCall:
    return FunctionToolCall(
        id=call_id,
        name="update_configuration",
        arguments=json.dumps(payload, ensure_ascii=False),
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"scope": "workspace", "target": "profile", "operation": "reset", "path": "name"},
        {"scope": "workspace", "target": "profile", "operation": "set", "path": "name"},
        {
            "scope": "session",
            "target": "preferences",
            "operation": "unset",
            "path": "language",
            "value": "unexpected",
        },
        {
            "scope": "workspace",
            "target": "preferences",
            "operation": "unset",
            "path": "instructions",
        },
        {
            "scope": "global",
            "target": "profile",
            "operation": "set",
            "path": "name",
            "value": "bad",
        },
        {
            "scope": "workspace",
            "target": "preferences",
            "operation": "append",
            "path": "language",
            "value": "bad",
        },
        {
            "scope": "workspace",
            "target": "preferences",
            "operation": "set",
            "path": "workspace_id",
            "value": "bad",
        },
        {
            "scope": "workspace",
            "target": "preferences",
            "operation": "set",
            "path": "language",
            "value": "bad",
            "extra": True,
        },
    ],
)
def test_update_configuration_arguments_reject_invalid_combinations(payload):
    with pytest.raises(ValidationError):
        UpdateConfigurationArguments.model_validate(payload, strict=True)


@pytest.mark.parametrize(
    "payload",
    [
        {
            "scope": "workspace",
            "target": "profile",
            "operation": "reset",
            "path": None,
            "value": None,
        },
    ],
)
def test_update_configuration_arguments_treat_null_unused_fields_as_omitted(payload):
    arguments = UpdateConfigurationArguments.model_validate(payload, strict=True)

    assert arguments.to_command().operation == "reset"


def test_update_configuration_arguments_are_flat_and_sensitive_targets_are_absent():
    schema = UpdateConfigurationArguments.model_json_schema()
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]) == {"scope", "target", "operation", "path", "value"}
    properties = json.dumps(schema["properties"], ensure_ascii=False).casefold()
    assert "workspace_id" not in properties
    assert "provider" not in properties


def test_service_applies_one_typed_command_and_returns_minimal_result(tmp_path):
    app, identity, session, service = _products(tmp_path, profile=Profile(name="demo"))

    result = service.apply_command(
        ConfigurationCommand(
            scope="workspace",
            target="profile",
            operation="set",
            path="summary",
            value="中文项目",
        )
    )

    assert result.model_dump(mode="json") == {
        "status": ConfigurationChangeStatus.APPLIED,
        "scope": "workspace",
        "target": "profile",
        "operation": "set",
        "path": "summary",
        "revision": 2,
    }
    assert session.profile.summary == "中文项目"
    assert app.project_store.load_profile(identity.workspace_id).value.profile.summary == "中文项目"
    assert set(result.model_dump()) == {
        "status",
        "scope",
        "target",
        "operation",
        "path",
        "revision",
    }


def test_service_noop_matrix_does_not_write_or_increment_revision(tmp_path):
    app, identity, session, service = _products(tmp_path, profile=Profile(name="demo"))
    applied = service.apply_command(
        ConfigurationCommand(
            scope="workspace",
            target="profile",
            operation="append",
            path="goals",
            value="先给结论",
        )
    )
    before = app.project_store.load_profile(identity.workspace_id)
    same = service.apply_command(
        ConfigurationCommand(
            scope="workspace",
            target="profile",
            operation="append",
            path="goals",
            value="先给结论",
        )
    )
    empty_unset = service.apply_command(
        ConfigurationCommand(
            scope="workspace",
            target="profile",
            operation="remove",
            path="goals",
            value="不存在",
        )
    )
    assert applied.revision == 2
    assert same.status == ConfigurationChangeStatus.UNCHANGED
    assert same.revision == before.revision == 2
    assert empty_unset.status == ConfigurationChangeStatus.UNCHANGED
    assert app.project_store.load_profile(identity.workspace_id).revision == 2


def test_reset_preserves_tombstone_and_session_projections(tmp_path):
    app, identity, session, service = _products(tmp_path, profile=Profile(name="demo"))
    profile_reset = service.apply_command(
        ConfigurationCommand(scope="workspace", target="profile", operation="reset")
    )

    assert profile_reset.status == ConfigurationChangeStatus.APPLIED
    assert app.project_store.load_profile(identity.workspace_id).presence == StatePresence.CLEARED
    assert session.profile is None
    unchanged = service.apply_command(
        ConfigurationCommand(scope="workspace", target="profile", operation="reset")
    )
    assert unchanged.status == ConfigurationChangeStatus.UNCHANGED
    assert unchanged.revision == profile_reset.revision


def test_profile_save_publishes_one_snapshot_and_reaches_the_next_context(tmp_path):
    app, identity, session, service = _products(tmp_path)
    candidate = Profile(
        name="Morrow",
        summary="当前工程的简要描述",
        tech_stack=["Python 3.12", "React 19"],
        goals=["统一入口"],
        constraints=["不得写入凭据"],
        conventions=["Ruff line-length 100"],
    )

    result = service.save_profile(candidate, expected_revision=0, operation_id="cmd_save_1")

    assert result.model_dump(mode="json") == {
        "status": ProfileSaveStatus.APPLIED,
        "scope": "workspace",
        "target": "profile",
        "revision": 1,
    }
    stored = app.project_store.load_profile(identity.workspace_id)
    assert stored.revision == 1
    assert stored.presence is StatePresence.PRESENT
    assert stored.value.profile == candidate
    assert session.profile == candidate
    assert session.profile_revision == 1
    state = "\n".join(
        message.content
        for message in make_context_builder().build(session, purpose="structured").messages
    )
    assert "Morrow" in state
    assert "Ruff line-length 100" in state

    unchanged = service.save_profile(candidate, expected_revision=1, operation_id="cmd_save_2")

    assert unchanged.status is ProfileSaveStatus.UNCHANGED
    assert unchanged.revision == 1
    assert app.project_store.load_profile(identity.workspace_id).revision == 1


def test_profile_save_conflict_validation_and_failed_publication_change_nothing(
    tmp_path, monkeypatch
):
    app, identity, session, service = _products(tmp_path, profile=Profile(name="demo"))
    candidate = Profile(name="Morrow", tech_stack=["Ruff"])

    with pytest.raises(ConfigurationConflictError):
        service.save_profile(candidate, expected_revision=7, operation_id="cmd_stale")
    assert app.project_store.load_profile(identity.workspace_id).value.profile == Profile(
        name="demo"
    )

    for invalid in (
        Profile(name="   "),
        Profile(name="x" * 2049),
        Profile(name="Morrow", goals=["先给结论", " 先给结论 "]),
        Profile(name="Morrow", tech_stack=["y" * 513]),
        Profile(name="Morrow", summary="api_key: sk-abcdefghijklmnopqrstuvwx"),
    ):
        with pytest.raises(ConfigurationValidationError):
            service.save_profile(invalid, expected_revision=1, operation_id="cmd_invalid")
    assert app.project_store.load_profile(identity.workspace_id).revision == 1

    monkeypatch.setattr(
        app.project_store,
        "write_profile",
        lambda *args, **kwargs: StateWriteResult(status=StateWriteStatus.FAILED),
    )
    with pytest.raises(ConfigurationStateError):
        service.save_profile(candidate, expected_revision=1, operation_id="cmd_fail")
    monkeypatch.undo()

    stored = app.project_store.load_profile(identity.workspace_id)
    assert stored.revision == 1
    assert stored.value.profile == Profile(name="demo")
    assert session.profile == Profile(name="demo")


def test_preflight_has_no_write_and_rejects_missing_or_read_only_state(tmp_path):
    app, identity, _, service = _products(tmp_path / "valid", profile=Profile(name="demo"))
    command = ConfigurationCommand(
        scope="workspace",
        target="profile",
        operation="set",
        path="summary",
        value="summary",
    )
    before = set(app.data_root.root.rglob("*"))
    assert service.preflight(command).status == ConfigurationChangeStatus.APPLIED
    assert set(app.data_root.root.rglob("*")) == before

    _, _, _, missing_service = _products(tmp_path / "missing")
    with pytest.raises(ConfigurationNotFoundError):
        missing_service.preflight(command)

    app.project_store.write_profile(identity.workspace_id, Profile(name="demo"))
    profile_path = app.data_root.workspaces_path / identity.workspace_id / "profile.yaml"
    profile_path.write_text("schema_version: 99\nrevision: 3\n", encoding="utf-8")
    with pytest.raises(ConfigurationReadOnlyError):
        service.preflight(command)


@pytest.mark.parametrize(
    ("path", "value"),
    [("name", 42), ("summary", 42)],
)
def test_assignment_validation_errors_are_mapped_to_configuration_validation(tmp_path, path, value):
    _, _, _, service = _products(tmp_path, profile=Profile(name="demo"))
    command = ConfigurationCommand(
        scope="workspace",
        target="profile",
        operation="set",
        path=path,
        value=value,
    )

    with pytest.raises(ConfigurationValidationError):
        service.apply_command(command)


def test_service_maps_revision_conflict_and_write_failure_without_projection_changes(
    tmp_path, monkeypatch
):
    app, _, session, service = _products(tmp_path, profile=Profile(name="demo"))
    command = ConfigurationCommand(
        scope="workspace",
        target="profile",
        operation="set",
        path="summary",
        value="中文项目",
    )
    monkeypatch.setattr(
        app.project_store,
        "write_profile",
        lambda *args, **kwargs: StateWriteResult(
            status=StateWriteStatus.REVISION_CONFLICT, revision=9
        ),
    )
    with pytest.raises(ConfigurationConflictError):
        service.apply_command(command)
    assert session.profile == Profile(name="demo")

    monkeypatch.setattr(
        app.project_store,
        "write_profile",
        lambda *args, **kwargs: StateWriteResult(status=StateWriteStatus.FAILED, error="injected"),
    )
    with pytest.raises(ConfigurationStateError):
        service.apply_command(command)
    assert session.profile == Profile(name="demo")


@pytest.mark.asyncio
async def test_configuration_tool_approves_and_returns_only_bounded_result(tmp_path):
    app, identity, _, service = _products(tmp_path, profile=Profile(name="demo"))
    tool = make_configuration_tool(service)
    assert tool.execution_policy.approval == ToolApproval.REQUIRED
    assert tool.execution_policy.effect.value == "persistent_write"
    assert tool.definition.function.name == "update_configuration"
    assert "保存" in tool.definition.function.description
    assert "manage_preferences" in tool.definition.function.description

    registry = ToolRegistry()
    registry.register(tool)
    approval = _Approval(approved=True)
    outcome = await ToolExecutor(
        registry.snapshot(), make_run_policy(), approval_port=approval
    ).execute(
        FunctionToolCall(
            id="c1",
            name="update_configuration",
            arguments=json.dumps(
                {
                    "scope": "workspace",
                    "target": "profile",
                    "operation": "set",
                    "path": "summary",
                    "value": "bounded profile",
                }
            ),
        )
    )

    assert outcome.ok is True
    result = json.loads(outcome.envelope)["result"]
    assert result == {
        "operation": "set",
        "path": "summary",
        "revision": 2,
        "scope": "workspace",
        "status": "applied",
        "target": "profile",
    }
    assert not any(key in result for key in ("providers", "profile", "path_on_disk", "arguments"))
    assert len(approval.requests) == 1
    assert app.project_store.load_profile(identity.workspace_id).value.profile.summary == (
        "bounded profile"
    )


@pytest.mark.asyncio
async def test_configuration_tool_denial_unavailability_and_preflight_failure_do_not_write(
    tmp_path,
):
    app, identity, _, service = _products(tmp_path, profile=Profile(name="demo"))
    tool = make_configuration_tool(service)
    registry = ToolRegistry()
    registry.register(tool)
    call = FunctionToolCall(
        id="c1",
        name="update_configuration",
        arguments=json.dumps(
            {
                "scope": "workspace",
                "target": "profile",
                "operation": "set",
                "path": "summary",
                "value": "must not write",
            }
        ),
    )
    denied = await ToolExecutor(
        registry.snapshot(), make_run_policy(), approval_port=_Approval(False)
    ).execute(call)
    unavailable = await ToolExecutor(registry.snapshot(), make_run_policy()).execute(call)
    assert denied.error_code == ToolErrorCode.APPROVAL_REJECTED
    assert unavailable.error_code == ToolErrorCode.APPROVAL_UNAVAILABLE
    assert app.project_store.load_profile(identity.workspace_id).value.profile.summary is None

    profile_path = app.data_root.workspaces_path / identity.workspace_id / "profile.yaml"
    profile_path.write_text("schema_version: 99\nrevision: 3\n", encoding="utf-8")
    blocked_approval = _Approval(True)
    blocked = await ToolExecutor(
        registry.snapshot(), make_run_policy(), approval_port=blocked_approval
    ).execute(
        FunctionToolCall(
            id="c2",
            name="update_configuration",
            arguments=json.dumps(
                {
                    "scope": "workspace",
                    "target": "profile",
                    "operation": "set",
                    "path": "summary",
                    "value": "blocked",
                }
            ),
        )
    )
    assert blocked.error_code == ToolErrorCode.EXECUTION_FAILED
    assert blocked_approval.requests == []


@pytest.mark.asyncio
async def test_configuration_sensitive_path_fails_before_approval(tmp_path):
    app, identity, _, service = _products(tmp_path, profile=Profile(name="demo"))
    tool = make_configuration_tool(service)
    registry = ToolRegistry()
    registry.register(tool)
    approval = _Approval(approved=True)

    outcome = await ToolExecutor(
        registry.snapshot(), make_run_policy(), approval_port=approval
    ).execute(
        FunctionToolCall(
            id="sensitive",
            name="update_configuration",
            arguments=(
                '{"scope":"workspace","target":"preferences","operation":"set",'
                '"path":"workspace_id","value":"secret"}'
            ),
        )
    )

    assert outcome.error_code == ToolErrorCode.INVALID_ARGUMENTS
    assert approval.requests == []
    assert app.project_store.load_profile(identity.workspace_id).value.profile == Profile(
        name="demo"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user_input, reply",
    [
        ("解释一下当前工作空间的状态", "当前状态是……"),
        ("这次回答请简洁一点", "好的，我会在本次回答中简洁说明。"),
        ("不要把中文偏好保存下来", "好的，不会保存这项偏好。"),
        ("“请记住中文”只是一个例子，不要执行", "这是一个例子，不会执行配置。"),
        ("假设我想把默认语言改成中文，会发生什么？", "这只是一个假设，不会修改配置。"),
        ("把默认回复改成中文", "你希望只在本次会话还是当前工作空间保存？"),
    ],
)
async def test_non_persistence_or_ambiguous_inputs_stay_in_ordinary_chat(
    tmp_path, user_input, reply
):
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    project = tmp_path / "project"
    project.mkdir()
    identity = app.workspace_service.confirm(app.workspace_service.resolve(project))
    provider = ScriptedModelProvider([AssistantMessage(content=reply)])
    approval = _Approval(approved=True)
    session_app = build_session_application(
        app,
        identity,
        provider=provider,
        model=ModelRef(provider_id="p", model_id="m"),
        approval_port=approval,
    )

    items = [item async for item in session_app.orchestrator.stream(user_input)]

    assert items[-1].action is None
    assert provider.stream_tools[0]
    assert approval.requests == []
    assert session_app.session.session_preferences == ()
    assert app.project_store.load_preferences(identity.workspace_id).value is None


@pytest.mark.asyncio
async def test_mixed_work_and_configuration_calls_share_one_public_turn(tmp_path):
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    project = tmp_path / "project"
    project.mkdir()
    identity = app.workspace_service.confirm(app.workspace_service.resolve(project))
    provider = ScriptedModelProvider(
        [
            AssistantMessage(
                tool_calls=(
                    FunctionToolCall(
                        id="lookup",
                        name="lookup_record",
                        arguments='{"dataset":"plans","key":"pro"}',
                    ),
                    _configuration_call(
                        "config",
                        {
                            "scope": "workspace",
                            "target": "profile",
                            "operation": "set",
                            "path": "name",
                            "value": "Pro workspace",
                        },
                    ),
                )
            ),
            AssistantMessage(content="已查询方案并更新工作空间简介。"),
        ]
    )
    approval = _Approval(approved=True)
    session_app = build_session_application(
        app,
        identity,
        provider=provider,
        model=ModelRef(provider_id="p", model_id="m"),
        approval_port=approval,
    )

    items = [
        item async for item in session_app.orchestrator.stream("查询 Pro 方案，并更新工作空间简介")
    ]

    assert items[-1].action is None
    assert session_app.session.profile is not None, session_app.session.log.messages_view()
    assert session_app.session.profile.name == "Pro workspace"
    assert len(approval.requests) == 1
    assert [message.role for message in session_app.session.log.messages_view()] == [
        "user",
        "assistant",
        "tool",
        "tool",
        "assistant",
    ]


@pytest.mark.asyncio
async def test_configuration_tool_cancellation_does_not_reach_handler(tmp_path):
    _, _, _, service = _products(tmp_path, profile=Profile(name="demo"))
    tool = make_configuration_tool(service)
    registry = ToolRegistry()
    registry.register(tool)
    approval = _BlockingApproval()
    executor = ToolExecutor(registry.snapshot(), make_run_policy(), approval_port=approval)
    call = FunctionToolCall(
        id="c1",
        name="update_configuration",
        arguments=(
            '{"scope":"workspace","target":"profile","operation":"set",'
            '"path":"summary","value":"cancelled"}'
        ),
    )
    task = asyncio.create_task(executor.execute(call))
    await approval.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_terminal_approval_timeout_cancels_prompt_and_returns_ordinary_timeout(tmp_path):
    _, _, session, service = _products(tmp_path, profile=Profile(name="demo"))
    builder = make_context_builder(tool_timeout_seconds=0.01)
    registry = ToolRegistry()
    registry.register(make_configuration_tool(service))
    terminal = _BlockingApprovalTerminal()
    provider = ScriptedModelProvider(
        [
            AssistantMessage(
                tool_calls=(
                    _configuration_call(
                        "timeout",
                        {
                            "scope": "workspace",
                            "target": "profile",
                            "operation": "set",
                            "path": "summary",
                            "value": "审批超时",
                        },
                    ),
                )
            ),
            AssistantMessage(content="审批超时后恢复。"),
        ]
    )
    executor = ToolExecutor(
        registry.snapshot(),
        builder.run_policy,
        approval_port=TerminalApprovalPort(terminal, object()),
    )

    events = [
        item
        async for item in AgentLoop(
            provider,
            ModelRef(provider_id="p", model_id="m"),
            builder,
            tool_executor=executor,
        ).run_task(session, "请更新工作空间简介")
    ]

    tool_messages = [message for message in session.log.messages_view() if message.role == "tool"]
    assert terminal.cancelled is True
    assert json.loads(tool_messages[0].content)["error"]["code"] == "timeout"
    assert events[-1].payload["finish_reason"] == FinishReason.STOP.value


@pytest.mark.asyncio
async def test_production_composition_uses_one_agent_loop_and_refreshes_state_projection(tmp_path):
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    project = tmp_path / "project"
    project.mkdir()
    identity = app.workspace_service.confirm(app.workspace_service.resolve(project))
    provider = ScriptedModelProvider(
        [
            AssistantMessage(
                tool_calls=(
                    _configuration_call(
                        "c1",
                        {
                            "scope": "workspace",
                            "target": "profile",
                            "operation": "set",
                            "path": "name",
                            "value": "中文项目",
                        },
                    ),
                )
            ),
            AssistantMessage(content="已更新工作空间简介。"),
        ]
    )
    approval = _Approval(True)
    session_app = build_session_application(
        app,
        identity,
        provider=provider,
        model=ModelRef(provider_id="p", model_id="m"),
        approval_port=approval,
    )

    items = [item async for item in session_app.orchestrator.stream("请更新工作空间简介")]
    events = [item for item in items if isinstance(item, AgentEvent)]

    assert events[-1].payload["finish_reason"] == FinishReason.STOP.value
    assert session_app.session.profile is not None
    assert session_app.session.profile.name == "中文项目"
    assert session_app.session.dirty is False
    assert session_app.session.persisted is True
    assert [message.role for message in session_app.session.log.messages_view()] == [
        "user",
        "assistant",
        "tool",
        "assistant",
    ]
    assert {tool.function.name for tool in provider.stream_tools[0]} == {
        "ls",
        "read",
        "read_artifact",
        "find",
        "grep",
        "code_symbols",
        "code_references",
        "code_related_tests",
        "update_configuration",
        "edit",
        "write",
        "bash",
        "run_skill_script",
        "manage_preferences",
    }
    assert "中文项目" in str(provider.stream_calls[1])
    assert len(approval.requests) == 1
    assert '"scope"' not in str(approval.requests[0])
    assert not any(
        isinstance(item, DispatchResult) and item.action == "config_preview" for item in items
    )


@pytest.mark.asyncio
async def test_multiple_configuration_calls_are_serial_and_partially_persistent(tmp_path):
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    project = tmp_path / "project"
    project.mkdir()
    identity = app.workspace_service.confirm(app.workspace_service.resolve(project))
    app.project_store.write_profile(identity.workspace_id, Profile(name="demo"))
    provider = ScriptedModelProvider(
        [
            AssistantMessage(
                tool_calls=(
                    _configuration_call(
                        "c1",
                        {
                            "scope": "workspace",
                            "target": "profile",
                            "operation": "set",
                            "path": "name",
                            "value": "已写入",
                        },
                    ),
                    _configuration_call(
                        "c2",
                        {
                            "scope": "workspace",
                            "target": "profile",
                            "operation": "append",
                            "path": "goals",
                            "value": "不会写入",
                        },
                    ),
                )
            ),
            AssistantMessage(content="第一项已应用，第二项未获批准。"),
        ]
    )
    approval = _SequenceApproval([True, False])
    session_app = build_session_application(
        app,
        identity,
        provider=provider,
        model=ModelRef(provider_id="p", model_id="m"),
        approval_port=approval,
    )

    items = [item async for item in session_app.orchestrator.stream("完成两项配置")]
    tool_messages = [
        message for message in session_app.session.log.messages_view() if message.role == "tool"
    ]

    assert len(approval.requests) == 2
    assert len(tool_messages) == 2
    assert json.loads(tool_messages[0].content)["result"]["status"] == "applied"
    assert json.loads(tool_messages[1].content)["error"]["code"] == "approval_rejected"
    profile = app.project_store.load_profile(identity.workspace_id).value.profile
    assert profile.name == "已写入"
    assert profile.goals == []
    assert session_app.session.log.unresolved_call_ids == ()
    assert any(isinstance(item, DispatchResult) for item in items)


@pytest.mark.asyncio
async def test_configuration_cancellation_after_first_call_closes_only_pending_call(tmp_path):
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    project = tmp_path / "project"
    project.mkdir()
    identity = app.workspace_service.confirm(app.workspace_service.resolve(project))
    # Both calls must pass preflight before the batch starts. A missing Profile
    # makes the append invalid at preparation time, independently of cancellation.
    app.project_store.write_profile(identity.workspace_id, Profile(name="demo"))
    provider = ScriptedModelProvider(
        [
            AssistantMessage(
                tool_calls=(
                    _configuration_call(
                        "c1",
                        {
                            "scope": "workspace",
                            "target": "profile",
                            "operation": "set",
                            "path": "name",
                            "value": "已写入",
                        },
                    ),
                    _configuration_call(
                        "c2",
                        {
                            "scope": "workspace",
                            "target": "profile",
                            "operation": "append",
                            "path": "goals",
                            "value": "待取消",
                        },
                    ),
                )
            )
        ]
    )
    approval = _ApplyThenBlockApproval()
    session_app = build_session_application(
        app,
        identity,
        provider=provider,
        model=ModelRef(provider_id="p", model_id="m"),
        approval_port=approval,
    )

    async def collect():
        return [item async for item in session_app.orchestrator.stream("执行两项工作空间配置")]

    task = asyncio.create_task(collect())
    await approval.second_started.wait()
    task.cancel()
    items = await task
    events = [item for item in items if isinstance(item, AgentEvent)]
    assert events[-1].payload["finish_reason"] == FinishReason.CANCELLED.value
    assert session_app.session.profile is not None
    assert session_app.session.profile.name == "已写入"
    assert session_app.session.profile.goals == []
    tool_messages = [
        message for message in session_app.session.log.messages_view() if message.role == "tool"
    ]
    assert json.loads(tool_messages[0].content)["result"]["status"] == "applied"
    assert json.loads(tool_messages[1].content)["error"]["code"] == "cancelled"
    assert session_app.session.log.unresolved_call_ids == ()


@pytest.mark.asyncio
async def test_failed_batch_preflight_cannot_become_an_unapproved_write(tmp_path):
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    project = tmp_path / "project"
    project.mkdir()
    identity = app.workspace_service.confirm(app.workspace_service.resolve(project))
    approval = _Approval(approved=True)
    provider = ScriptedModelProvider(
        [
            AssistantMessage(
                tool_calls=tuple(
                    _configuration_call(
                        call_id,
                        {
                            "scope": "workspace",
                            "target": "profile",
                            "operation": operation,
                            "path": path,
                            "value": value,
                        },
                    )
                    for call_id, operation, path, value in (
                        ("c1", "set", "name", "created"),
                        ("c2", "append", "goals", "must not commit"),
                    )
                )
            ),
            AssistantMessage(content="done"),
        ]
    )
    session_app = build_session_application(
        app,
        identity,
        provider=provider,
        model=ModelRef(provider_id="p", model_id="m"),
        approval_port=approval,
    )
    await session_app.orchestrator.dispatch("update profile")
    assert session_app.session.profile.name == "created"
    assert session_app.session.profile.goals == []
    messages = [m for m in session_app.session.log.messages_view() if m.role == "tool"]
    assert json.loads(messages[1].content)["error"]["code"] == "permission_denied"


def test_service_error_types_are_stable():
    assert ConfigurationConflictError.__name__
    assert ConfigurationValidationError.__name__


def test_config_patch_service_rejects_removed_and_unknown_arguments(tmp_path):
    app, identity, session, service = _products(tmp_path)
    with pytest.raises(TypeError):
        ConfigPatchService(app.project_store, app.global_store, identity.workspace_id, session)
    with pytest.raises(TypeError):
        ConfigPatchService(app.project_store, identity.workspace_id, unexpected=True)
    command = ConfigurationCommand(
        scope="workspace",
        target="profile",
        operation="set",
        path="name",
        value="demo",
    )
    with pytest.raises(TypeError):
        service.prepare(command, unexpected=True)

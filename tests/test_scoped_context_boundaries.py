"""M2 boundary checks: budgets, crash, approvals, opaque tools and compaction."""

from __future__ import annotations

from dataclasses import replace

import pytest
from pydantic import BaseModel, ConfigDict

from fixtures.repository_context import materialize
from fixtures.testing import make_run_policy, seed_user_turn
from morrow.adapters.models.openai_compatible import estimate_request_chars
from morrow.application.context import ContextBudgetError, ContextBuilder
from morrow.application.prompt import DirectCodingPromptAssembler
from morrow.bootstrap import build_session_application
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.capabilities import OperationIntent, OperationKind
from morrow.core.compaction import CompactionSummary
from morrow.core.context_manifest import ContextRevision
from morrow.core.execution import ToolExecutionDisposition
from morrow.core.faults import FaultPoint, InjectedFault, OnceFaultInjector
from morrow.core.models import (
    AssistantMessage,
    ModelRef,
    ToolApprovalDecision,
    ToolEffect,
    ToolMessage,
    UserMessage,
)
from morrow.runtime.agent import AgentLoop
from morrow.runtime.policy import ToolApproval, ToolExecutionPolicy
from morrow.runtime.session import Session
from morrow.runtime.tools import ToolExecutor, ToolRegistry, make_tool
from test_runtime_scoped_context import CheckedProvider, call, open_app, requests, system


@pytest.mark.asyncio
async def test_same_run_restore_preserves_inherited_parent_digest(tmp_path):
    provider = CheckedProvider(["done"])
    _, _, _, identity, app = open_app(tmp_path, provider)
    try:
        await app.orchestrator.dispatch("Review `gui/src/Card/view.tsx`.")
        runs, rows = requests(app, identity)
        manifest = rows[-1].context_manifest
        inherited = ContextRevision.create(
            **{
                **manifest.revision.model_dump(exclude={"digest"}),
                "parent_run_digest": "a" * 64,
            }
        )
        app.session.run_context_projection = replace(
            app.session.run_context_projection,
            context_manifest=manifest.model_copy(update={"revision": inherited}),
        )
        app.session.project_context = None
        app.context_builder.refresh_project_context(app.session, runs[-1].agent_run_id)
        resumed = app.session.project_context.revision
        assert resumed.previous_digest == inherited.digest
        assert resumed.parent_run_digest == inherited.parent_run_digest
        assert resumed.reason == "resume"
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_duplicate_read_paths_share_one_revision_and_scope(tmp_path):
    provider = CheckedProvider(
        [
            AssistantMessage(
                tool_calls=(
                    call("a", "read", path="gui/src/Card/view.tsx"),
                    call("b", "read", path="gui/src/Card/view.tsx"),
                )
            ),
            "done",
        ]
    )
    _, _, _, identity, app = open_app(tmp_path, provider)
    try:
        await app.orchestrator.dispatch("Inspect the implementation.")
        _, rows = requests(app, identity)
        assert rows[1].context_manifest.revision.number == 2
        assert [target.path for target in rows[1].context_manifest.revision.targets].count(
            "gui/src/Card/view.tsx"
        ) == 1
        assert system(provider.stream_calls[1]).count("Use pnpm") == 1
        assert (
            len(
                [
                    message
                    for message in provider.stream_calls[1]
                    if isinstance(message, ToolMessage)
                ]
            )
            == 2
        )
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_new_sessions_in_one_workspace_do_not_share_activated_scopes(tmp_path):
    provider = CheckedProvider(["done"])
    _, _, application, identity, first = open_app(tmp_path, provider)
    second = None
    try:
        await first.orchestrator.dispatch("Review `gui/src/Card/view.tsx`.")
        other = CheckedProvider(["done"])
        second = build_session_application(
            application, identity, provider=other, model=ModelRef(provider_id="p", model_id="m")
        )
        await second.orchestrator.dispatch("Describe the project.")
        assert "Use pnpm" not in system(other.stream_calls[0])
        assert "Use pnpm" in system(provider.stream_calls[0])
        assert (
            first.session.project_context.agent_run_id
            != second.session.project_context.agent_run_id
        )
    finally:
        if second is not None:
            second.persistence.close()
        first.persistence.close()


@pytest.mark.asyncio
async def test_authoritative_budget_exhaustion_after_refresh_does_not_execute_old_write(
    tmp_path, monkeypatch
):
    target = "gui/src/Card/new.ts"
    provider = CheckedProvider(
        [AssistantMessage(tool_calls=(call("old", "write", path=target, content="never"),)), "done"]
    )
    root, _, _, identity, app = open_app(tmp_path, provider)
    original = app.persistence.admit_model_request
    admitted = 0

    def admit(**kwargs):
        nonlocal admitted
        if admitted:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "budget_exhausted: Agent generation request limit reached",
            )
        admitted += 1
        return original(**kwargs)

    monkeypatch.setattr(app.persistence, "admit_model_request", admit)
    try:
        result = await app.orchestrator.dispatch("Make the requested change.")
        assert result.events[-1].payload["finish_reason"] == "error"
        assert len(provider.stream_calls) == 1
        assert not (root / target).exists()
        runs, rows = requests(app, identity)
        assert len(rows) == 1
        (execution,) = app.persistence.journal.list_executions(
            identity.workspace_id, agent_run_id=runs[-1].agent_run_id
        )
        assert execution.disposition == ToolExecutionDisposition.DENIED
        assert execution.handler_completed_at is None
    finally:
        app.persistence.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault_point",
    [
        FaultPoint.EXECUTION_AFTER_HANDLER_COMPLETED,
        FaultPoint.CONVERSATION_BEFORE_TOOL_MESSAGE_COMMIT,
        FaultPoint.CONVERSATION_AFTER_TOOL_MESSAGE_COMMIT,
    ],
)
@pytest.mark.parametrize("tool_name", ["read", "grep"])
async def test_restart_recovers_scope_from_tool_execution_before_next_request(
    tmp_path, fault_point, tool_name, monkeypatch
):
    tool_call = (
        call("read", "read", path="gui/src/Card/view.tsx")
        if tool_name == "read"
        else call("grep", "grep", pattern="calculate", glob="gui/src/Card/api.ts", literal=True)
    )
    provider = CheckedProvider([AssistantMessage(tool_calls=(tool_call,)), "done"])
    _, _, application, identity, app = open_app(tmp_path, provider)
    fault = OnceFaultInjector(fault_point)
    app.persistence.tool_conversation.faults = fault
    app.persistence.tool_executions.faults = fault
    session_id = app.session.session_id
    try:
        try:
            await app.orchestrator.dispatch("Inspect the implementation.")
        except InjectedFault:
            pass
        assert fault.fired
        assert len(provider.stream_calls) == 1
        runs, rows = requests(app, identity)
        assert len(rows) == 1
        assert [ref.path for ref in rows[0].prompt_evidence.project_instruction_sources] == [
            "AGENTS.md"
        ]
        (execution,) = app.persistence.journal.list_executions(
            identity.workspace_id, agent_run_id=runs[-1].agent_run_id
        )
        assert execution.intent.context_paths == (
            ("gui/src/Card/view.tsx",) if tool_name == "read" else (".",)
        )
        if tool_name == "grep":
            metadata = execution.result_envelope.context_result
            assert [target.path for target in metadata.targets] == ["gui/src/Card/api.ts"]
            assert not metadata.unavailable
            assert "calculate" not in metadata.model_dump_json()
    finally:
        app.persistence.close()
    restored = build_session_application(
        application,
        identity,
        provider=CheckedProvider(["done"]),
        model=ModelRef(provider_id="p", model_id="m"),
        resume_session_id=session_id,
    )
    try:
        # Rehydrate through production checks; credential and SDK ports remain scripted.
        preparation = restored.orchestrator.preparation
        monkeypatch.setattr(
            preparation,
            "frozen_credential_resolver",
            lambda *_args, **_kwargs: "unit-test-credential",
        )
        monkeypatch.setattr(
            preparation.registry,
            "create",
            lambda *_args, **_kwargs: restored.orchestrator.runtime.loop.runner.provider,
        )
        projection = restored.session.run_context_projection
        assert projection is not None
        assert "Use pnpm" in "\n".join(
            source.text for source in projection.prompt_projection.project_instructions
        )
        assert projection.context_manifest.revision.number == 1
        assert (
            restored.persistence.journal.get_model_request(
                identity.workspace_id, rows[0].model_request_id
            )
            == rows[0]
        )
        assert execution.handler_completed_at is not None
        old_snapshot = runs[-1].snapshot.model_dump_json()
        if restored.persistence.open_report is not None:
            for item in restored.persistence.open_report.items:
                if item.blocking and item.resolution is None:
                    acknowledgement = restored.commands.execute(f"/recovery ack {item.item_id}")
                    assert acknowledgement.value is not None, acknowledgement.lines
                    restored.commands.resolve_recovery(acknowledgement.value)
            command = restored.commands.execute("/recovery resume")
            assert command.value is not None, command.lines
            resolved = restored.commands.resolve_recovery(command.value)
            assert resolved.status.value == "resolved"
        _ = [event async for event in restored.orchestrator.resume_recovery()]
        all_runs = restored.persistence.journal.list_session_agent_runs(
            identity.workspace_id, session_id
        )
        all_requests = [
            request
            for run in all_runs
            for request in restored.persistence.journal.list_model_requests(
                identity.workspace_id, run.agent_run_id
            )
        ]
        newest = next(
            request
            for request in all_requests
            if request.model_request_id != rows[0].model_request_id
            and request.context_manifest is not None
        )
        assert (
            newest.context_manifest.revision.parent_run_digest
            or newest.context_manifest.revision.previous_digest
        ) == rows[0].context_manifest.revision.digest
        assert "Use pnpm" in system(
            restored.orchestrator.runtime.loop.runner.provider.stream_calls[-1]
        )
        assert (
            restored.persistence.journal.get_agent_run(
                identity.workspace_id, runs[-1].agent_run_id
            ).snapshot.model_dump_json()
            == old_snapshot
        )
    finally:
        restored.persistence.close()


class EmptyArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


def memory_loop(root, provider, tool, *, approval=None):
    policy = make_run_policy()
    registry = ToolRegistry()
    registry.register(tool)
    executor = ToolExecutor(registry.snapshot(), policy, approval_port=approval)
    assembler = DirectCodingPromptAssembler(root)
    builder = ContextBuilder(
        run_policy=policy, estimate_request_chars=estimate_request_chars, prompt_assembler=assembler
    )
    return AgentLoop(
        provider, ModelRef(provider_id="p", model_id="m"), builder, tool_executor=executor
    ), builder


@pytest.mark.asyncio
async def test_opaque_tool_output_never_activates_paths_and_reports_unknown(tmp_path):
    root, _ = materialize(tmp_path)

    async def handler(_):
        return {"path": "gui/src/Card/view.tsx", "text": "untrusted mention"}

    tool = make_tool(
        name="opaque", arguments_model=EmptyArguments, description="opaque", handler=handler
    )
    provider = CheckedProvider([AssistantMessage(tool_calls=(call("opaque", "opaque"),)), "done"])
    loop, _ = memory_loop(root, provider, tool)
    session = Session(session_id="ses_opaque")
    _ = [event async for event in loop.run_task(session, "Inspect the project.")]
    assert "Use pnpm" not in system(provider.stream_calls[1])
    assert session.project_context.revision.coverage == "unknown"
    assert session.project_context.revision.unknown_access_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("approval_changes_rule", [False, True])
async def test_generic_multi_path_write_and_post_approval_recheck_use_common_guard(
    tmp_path, approval_changes_rule
):
    root, _ = materialize(tmp_path)
    paths = ("gui/new.ts", "src/new.py")
    performed = []

    async def handler(_):
        performed.append("handler")
        for path in paths:
            (root / path).write_text("new\n")
        return {"changed": True}

    class Approval:
        async def request(self, request):
            (root / "gui/AGENTS.md").write_text("after approval\n")
            return ToolApprovalDecision(approved=True)

    tool = make_tool(
        name="multi_write",
        arguments_model=EmptyArguments,
        description="multi",
        handler=handler,
        intent_resolver=lambda *_: OperationIntent(
            kind=OperationKind.WORKSPACE_WRITE,
            effect=ToolEffect.PERSISTENT_WRITE,
            relative_paths=paths,
        ),
        execution_policy=ToolExecutionPolicy(
            approval=ToolApproval.REQUIRED if approval_changes_rule else ToolApproval.NEVER
        ),
    )
    provider = CheckedProvider(
        [
            AssistantMessage(tool_calls=(call("old", "multi_write"),)),
            AssistantMessage(tool_calls=(call("new", "multi_write"),)),
            "done",
        ]
    )
    loop, _ = memory_loop(
        root, provider, tool, approval=Approval() if approval_changes_rule else None
    )
    session = Session(session_id="ses_multi")
    prompt = (
        "Update `gui/new.ts` and `src/new.py`."
        if approval_changes_rule
        else "Make the requested change."
    )

    def check(index, messages):
        if index == 1:
            assert not any((root / path).exists() for path in paths)
            assert "Use Python 3.12" in system(messages)
            assert ("after approval" if approval_changes_rule else "Use pnpm") in system(messages)

    provider.check = check
    _ = [event async for event in loop.run_task(session, prompt)]
    assert performed == ["handler"]
    assert all((root / path).read_text() == "new\n" for path in paths)
    session.log.snapshot().public_turns(require_closed=True)


def test_compaction_projection_keeps_active_rules_without_rewriting_history(tmp_path):
    root, _ = materialize(tmp_path)
    assembler = DirectCodingPromptAssembler(root)
    builder = ContextBuilder(
        run_policy=make_run_policy(),
        estimate_request_chars=estimate_request_chars,
        prompt_assembler=assembler,
    )
    session = Session(session_id="ses_compaction")
    seed_user_turn(session, "old request", assistant="old result")
    boundary = session.log.snapshot().public_turns()[0].terminal.sequence + 1
    session.log.begin_turn(UserMessage(content="continue"))
    session.pending_prompt_projection = assembler.prepare_for_user_input(
        "Review `gui/src/Card/view.tsx`."
    )
    builder.refresh_project_context(session, "arun_compaction")
    before = session.log.snapshot()
    session.compaction_boundary_sequence = boundary
    session.compaction_summary = CompactionSummary(goal="continue safely")
    pack = builder.build(session)
    assert "Use pnpm" in system(pack.messages)
    assert "old result" not in "\n".join(message.content or "" for message in pack.messages)
    assert session.log.snapshot() == before
    manifest = builder.project_context_manifest(session, list(pack.messages), pack)
    assert manifest.compaction_boundary == boundary
    assert len([source for source in manifest.sources if source.kind == "project_instruction"]) == 3
    assert any(
        source.kind == "compaction_summary" and source.state == "included"
        for source in manifest.sources
    )


def test_mandatory_manifest_metadata_overflow_is_explicit(tmp_path):
    root, _ = materialize(tmp_path)
    assembler = DirectCodingPromptAssembler(root)
    prefix = "/".join(["p" * 100] * 4)
    paths = [f"{prefix}/file_{index:03d}.py" for index in range(128)]
    session = Session(session_id="ses_large_manifest")
    session.log.begin_turn(UserMessage(content="current request"))
    session.pending_prompt_projection = assembler.prepare_for_task(paths=paths)
    builder = ContextBuilder(
        run_policy=make_run_policy(),
        estimate_request_chars=estimate_request_chars,
        prompt_assembler=assembler,
    )
    builder.refresh_project_context(session, "arun_large_manifest")
    pack = builder.build(session)
    with pytest.raises(ContextBudgetError, match="来源清单"):
        builder.project_context_manifest(session, list(pack.messages), pack)


@pytest.mark.asyncio
async def test_declared_process_directory_is_only_a_hint_and_coverage_stays_unknown(tmp_path):
    root, _ = materialize(tmp_path)

    async def handler(_):
        return "script output"

    tool = make_tool(
        name="opaque_process",
        arguments_model=EmptyArguments,
        description="process",
        handler=handler,
        intent_resolver=lambda *_: OperationIntent(
            kind=OperationKind.PROCESS, relative_paths=("gui",), requires_host=True
        ),
    )
    provider = CheckedProvider(
        [AssistantMessage(tool_calls=(call("hint", "opaque_process"),)), "done"]
    )
    loop, _ = memory_loop(root, provider, tool)
    session = Session(session_id="ses_hint")
    _ = [event async for event in loop.run_task(session, "Inspect the project.")]
    assert "Use pnpm" in system(provider.stream_calls[1])
    assert "Keep accessible labels" not in system(provider.stream_calls[1])
    assert session.project_context.revision.coverage == "unknown"
    assert (
        next(
            target for target in session.project_context.revision.targets if target.path == "gui"
        ).origin
        == "directory_hint"
    )

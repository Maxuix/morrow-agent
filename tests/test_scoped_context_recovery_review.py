"""Regressions for the M2 review's durable context recovery boundaries."""

from __future__ import annotations

import json

import pytest

from morrow.adapters.state.journal import SqliteOperationalJournal
from morrow.adapters.state.operational import OperationalStore
from morrow.application.context import ContextBudgetError
from morrow.application.learning.memory_run_projection import load_run_context_projection
from morrow.core.context_manifest import ContextRevision
from morrow.core.domain import DurableAgentRun, DurableTurn
from morrow.core.execution import HandlerResultEnvelope
from morrow.core.faults import FaultPoint, InjectedFault, OnceFaultInjector
from morrow.core.models import AssistantMessage, UserMessage
from morrow.core.project_context import InstructionTarget
from morrow.core.store import StorageError, StorageErrorCode, StoreOpenMode
from morrow.runtime.session import Session
from test_runtime_scoped_context import CheckedProvider, call, open_app, requests


async def admitted_continuation(tmp_path, child_input, provider=None):
    provider = provider or CheckedProvider(["done"])
    _, _, _, identity, app = open_app(tmp_path, provider)
    await app.orchestrator.dispatch("Review `gui/src/Card/view.tsx`.")
    runs, rows = requests(app, identity)
    parent = runs[-1]
    journal = app.persistence.journal
    assembler = app.context_builder.prompt_assembler
    fresh = assembler.prepare_for_user_input(child_input)
    evidence = fresh.evidence
    snapshot = parent.snapshot.model_copy(
        update={
            "project_instruction_sources": evidence.project_instruction_sources,
            "project_instruction_selection_digest": evidence.project_instruction_selection_digest,
        }
    )
    turn = journal.create_turn(
        identity.workspace_id,
        DurableTurn(
            turn_id="turn_review_child",
            session_id=parent.session_id,
            task_run_id=journal.get_turn(identity.workspace_id, parent.turn_id).task_run_id,
            client_message_id="cmsg_review_child",
        ),
    )
    child = journal.create_agent_run(
        identity.workspace_id,
        DurableAgentRun(
            agent_run_id="arun_review_child",
            turn_id=turn.turn_id,
            session_id=parent.session_id,
            resume_of_agent_run_id=parent.agent_run_id,
            snapshot=snapshot,
        ),
    )
    return app, identity, child, rows[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("child_input", ["Continue.", "Review `src/engine/deep/worker.py`."])
async def test_cold_continuation_before_first_request_uses_its_own_admission(tmp_path, child_input):
    app, identity, child, parent_request = await admitted_continuation(tmp_path, child_input)
    builder = app.context_builder
    old_snapshot = child.snapshot.model_dump_json()
    old_request = parent_request.model_dump_json()
    app.persistence.close()
    with OperationalStore(tmp_path / "state").open(StoreOpenMode.READ_WRITE) as handle:
        journal = SqliteOperationalJournal(handle)
        projection = load_run_context_projection(
            journal,
            identity.workspace_id,
            child.agent_run_id,
            prompt_assembler=builder.prompt_assembler,
        )
        rules = {
            ref.path for ref in projection.prompt_projection.evidence.project_instruction_sources
        }
        assert {"AGENTS.md", "gui/AGENTS.md", "gui/src/Card/AGENTS.md"} <= rules
        if "src/" in child_input:
            assert {"src/AGENTS.md", "src/engine/AGENTS.md", "src/engine/deep/AGENTS.md"} <= rules
        session = Session(session_id=child.session_id, run_context_projection=projection)
        session.log.begin_turn(UserMessage(content=child_input))
        builder.refresh_project_context(session, child.agent_run_id)
        pack = builder.build(session)
        manifest = builder.project_context_manifest(session, list(pack.messages), pack)
        request = journal.admit_model_request(
            identity.workspace_id,
            agent_run_id=child.agent_run_id,
            attempt_ordinal=1,
            estimated_request_chars=1000,
            request_char_budget=100000,
            prompt_evidence=session.project_context.projection.evidence,
            context_manifest=manifest,
        )
        assert request.context_manifest.revision.parent_run_digest == (
            parent_request.context_manifest.revision.digest
        )
        journal.verify_context_history(identity.workspace_id, child.agent_run_id)
        assert (
            journal.get_agent_run(
                identity.workspace_id, child.agent_run_id
            ).snapshot.model_dump_json()
            == old_snapshot
        )
        assert (
            journal.get_model_request(
                identity.workspace_id, parent_request.model_request_id
            ).model_dump_json()
            == old_request
        )


@pytest.mark.asyncio
async def test_inherited_request_still_requires_its_original_admission_anchor(tmp_path):
    app, identity, child, parent_request = await admitted_continuation(tmp_path, "Continue.")
    try:
        manifest = parent_request.context_manifest
        revision = ContextRevision.create(
            **{
                **manifest.revision.model_dump(exclude={"digest"}),
                "admission_digest": "0" * 64,
            }
        )
        forged = manifest.model_copy(update={"revision": revision})
        app.persistence.journal.transact(
            lambda _txn: app.persistence.journal._backend.executor().execute(
                "UPDATE agent_run_model_requests SET context_manifest_json=? WHERE model_request_id=?",
                (json.dumps(forged.model_dump(mode="json")), parent_request.model_request_id),
            )
        )
        with pytest.raises(StorageError) as error:
            load_run_context_projection(
                app.persistence.journal,
                identity.workspace_id,
                child.agent_run_id,
                prompt_assembler=app.context_builder.prompt_assembler,
            )
        assert error.value.code is StorageErrorCode.NEEDS_REPAIR
    finally:
        app.persistence.close()


def test_legacy_handler_envelope_wire_stays_unchanged():
    wire = HandlerResultEnvelope(ok=True, summary={"chars": 20}).model_dump_json()
    assert "context_result" not in wire
    assert HandlerResultEnvelope.model_validate_json(wire).model_dump_json() == wire
    with pytest.raises(ValueError):
        HandlerResultEnvelope.model_validate(
            {"ok": True, "context_result": {"targets": [], "body": "must not persist"}}
        )


@pytest.mark.asyncio
async def test_result_context_overflow_remains_explicit_after_recovery(tmp_path, monkeypatch):
    prefix = "/".join(["p" * 100] * 4)
    metadata = tuple(
        InstructionTarget(path=f"{prefix}/file_{index:03d}.py") for index in range(128)
    )
    monkeypatch.setattr(
        "morrow.application.local_tools._grep_context_paths", lambda _envelope: metadata
    )
    provider = CheckedProvider(
        [AssistantMessage(tool_calls=(call("grep", "grep", pattern="calculate"),)), "done"]
    )
    _, _, _, identity, app = open_app(tmp_path, provider)
    try:
        result = await app.orchestrator.dispatch("Locate the implementation.")
        assert result.events[-1].payload["finish_reason"] == "error"
        assert len(provider.stream_calls) == 1
        runs, _ = requests(app, identity)
        (execution,) = app.persistence.journal.list_executions(
            identity.workspace_id, agent_run_id=runs[-1].agent_run_id
        )
        assert execution.result_envelope.ok
        assert execution.result_envelope.context_result.unavailable
        assert not execution.result_envelope.context_result.targets
        projection = load_run_context_projection(
            app.persistence.journal,
            identity.workspace_id,
            runs[-1].agent_run_id,
            prompt_assembler=app.context_builder.prompt_assembler,
        )
        assert projection.project_scope_error
        session = Session(session_id=app.session.session_id, run_context_projection=projection)
        with pytest.raises(ContextBudgetError):
            app.context_builder.refresh_project_context(session, runs[-1].agent_run_id)
    finally:
        app.persistence.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown_calls", [1, 3])
@pytest.mark.parametrize("recorded", [False, True])
async def test_unknown_access_count_recovers_each_execution_once(tmp_path, unknown_calls, recorded):
    provider = CheckedProvider(
        [
            AssistantMessage(
                tool_calls=tuple(
                    call(f"process{index}", "bash", command="true")
                    for index in range(unknown_calls)
                )
            ),
            "done",
        ]
    )
    _, _, _, identity, app = open_app(tmp_path, provider)
    if not recorded:
        app.persistence.tool_conversation.faults = OnceFaultInjector(
            FaultPoint.CONVERSATION_AFTER_TOOL_MESSAGE_COMMIT
        )
    try:
        try:
            await app.orchestrator.dispatch("Inspect the environment.")
        except InjectedFault:
            assert not recorded
        runs, rows = requests(app, identity)
        old_requests = [row.model_dump_json() for row in rows]
        if recorded:
            assert rows[-1].context_manifest.revision.unknown_access_count == unknown_calls
        else:
            assert rows[-1].context_manifest.revision.unknown_access_count == 0
        for _ in range(3):
            projection = load_run_context_projection(
                app.persistence.journal,
                identity.workspace_id,
                runs[-1].agent_run_id,
                prompt_assembler=app.context_builder.prompt_assembler,
            )
            app.session.run_context_projection = projection
            app.session.project_context = None
            app.context_builder.refresh_project_context(app.session, runs[-1].agent_run_id)
            revision = app.session.project_context.revision
            assert revision.unknown_access_count == unknown_calls
            assert revision.coverage == "unknown"
        assert [row.model_dump_json() for row in requests(app, identity)[1]] == old_requests
        assert len(provider.stream_calls) == (2 if recorded else 1)
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_unknown_access_count_inherits_parent_without_recounting_it(tmp_path):
    provider = CheckedProvider(
        [
            AssistantMessage(
                tool_calls=tuple(call(f"process{i}", "bash", command="true") for i in range(2))
            ),
            "done",
        ]
    )
    app, identity, child, parent_request = await admitted_continuation(
        tmp_path, "Continue.", provider
    )
    try:
        projection = load_run_context_projection(
            app.persistence.journal,
            identity.workspace_id,
            child.agent_run_id,
            prompt_assembler=app.context_builder.prompt_assembler,
        )
        session = Session(session_id=child.session_id, run_context_projection=projection)
        app.context_builder.refresh_project_context(session, child.agent_run_id)
        assert session.project_context.revision.unknown_access_count == 2
        assert session.project_context.revision.parent_run_digest == (
            parent_request.context_manifest.revision.digest
        )
    finally:
        app.persistence.close()

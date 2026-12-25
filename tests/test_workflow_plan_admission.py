"""Task-plan Revision admission: provenance, start gates, and runtime projection."""

import json

import pytest

from fixtures.testing import FixedClock
from morrow.adapters.state.journal import SqliteOperationalJournal
from morrow.adapters.state.operational import OperationalStore
from morrow.application.backup import OperationalBackupService
from morrow.application.doctor import OperationalDoctor
from morrow.application.workflows.integrity import verify_workflow_rows
from morrow.core.agent_definitions import AgentDefinitionSource, AgentDefinitionVersion
from morrow.core.agent_runs import AgentDefinitionRef
from morrow.core.domain import DurableSession, DurableTaskRun, canonical_json_bytes, sha256_digest
from morrow.core.models import ModelRef
from morrow.core.store import StoreOpenMode
from morrow.core.workflows.definitions import (
    WorkflowDefinitionHead,
    WorkflowRevision,
    compiled_content_hash,
)
from morrow.core.workflows.drafts import WorkflowDraft
from morrow.core.workflows.planning import (
    FrozenNodeSelection,
    PlanDecision,
    PlanningBinding,
    PlanningContextRef,
    TaskPlanProvenance,
    visible_version_digest,
)
from test_stage7_workflow_domain import NOW, candidate, node, revision, source

WS = "ws_one"
SID = "ses_root"
BINDING = "wplan_one"
DRAFT = "wdraft_one"
DEFINITION = "task_" + sha256_digest(canonical_json_bytes(BINDING))[:32]


def agent_source():
    return AgentDefinitionSource(definition_id="helper", name="Helper", role_prompt="Inspect tests")


def frozen_selection(content_hash):
    return FrozenNodeSelection(
        node_id="worker",
        version_id="adev_one",
        content_hash=content_hash,
        resolved_model=ModelRef(provider_id="fake", model_id="m1"),
        model_source="adapter_default",
        generation_source="adapter_default",
    )


def task_revision(content_hash, *, revision_id="wrev_task", number=-1, parent=None):
    compiled = candidate(
        workflow_definition_id=DEFINITION,
        nodes=(
            node(
                agent_definition_ref=AgentDefinitionRef(
                    definition_id="helper", version_id="adev_one", content_hash=content_hash
                )
            ),
        ),
    )
    return WorkflowRevision(
        **compiled.model_dump(),
        workflow_revision_id=revision_id,
        workspace_id=WS,
        revision=number,
        parent_workflow_revision_id=parent,
        content_hash=compiled_content_hash(compiled),
        source_revision=0,
        source_hash=source(workflow_definition_id=DEFINITION).content_hash,
        created_by="cmd_start",
        created_at=NOW,
    )


@pytest.fixture
def state(tmp_path):
    store = OperationalStore(tmp_path / "state", clock=FixedClock())
    handle = store.initialize()
    journal = SqliteOperationalJournal(handle, clock=FixedClock().now)
    journal.create_session(
        DurableSession(session_id=SID, workspace_id=WS),
        task=DurableTaskRun(task_run_id="task_root", session_id=SID, workspace_id=WS),
    )
    src = agent_source()
    journal.transact(
        lambda _: journal.agent_definitions.put_version(
            AgentDefinitionVersion(
                version_id="adev_one",
                workspace_id=WS,
                version=1,
                source=src,
                content_hash=src.content_hash,
                source_revision=0,
                created_at=NOW,
            )
        )
    )
    draft_source = source(workflow_definition_id=DEFINITION)
    journal.workflows.create_draft(
        WorkflowDraft(
            draft_id=DRAFT,
            workspace_id=WS,
            source=draft_source,
            source_hash=draft_source.content_hash,
            row_version=1,
            created_at=NOW,
            updated_at=NOW,
        )
    )
    journal.workflows.planning.save_binding(
        PlanningBinding(
            planning_binding_id=BINDING,
            workspace_id=WS,
            session_id=SID,
            origin_interaction_id="message1",
            current_draft_id=DRAFT,
            context_ref=PlanningContextRef(
                conversation_position=0,
                model=ModelRef(provider_id="fake", model_id="m1"),
                settings_digest="a" * 64,
            ),
            row_version=1,
            created_at=NOW,
            updated_at=NOW,
        )
    )
    yield store, handle, journal, src.content_hash
    handle.close()


def _decision(content_hash, *, decision_id="wdec_one", command_id="cmd_start"):
    return PlanDecision(
        plan_decision_id=decision_id,
        workspace_id=WS,
        session_id=SID,
        command_id=command_id,
        decision="start",
        action_source="button",
        interaction_id="message1",
        draft_id=DRAFT,
        draft_version=1,
        visible_version_binding=visible_version_digest(DRAFT, 1),
        execution_digest="b" * 64,
        result_id="wrun_task",
        created_at=NOW,
    )


def _provenance(
    content_hash,
    *,
    revision_id="wrev_task",
    origin="initial",
    planning_operation_ids: tuple[str, ...] = (),
):
    return TaskPlanProvenance(
        workspace_id=WS,
        workflow_revision_id=revision_id,
        origin=origin,
        planning_binding_id=BINDING,
        draft_id=DRAFT,
        draft_version=1,
        plan_decision_id="wdec_one",
        planning_operation_ids=planning_operation_ids,
        root_task_run_id="task_root",
        context_digest="c" * 64,
        settings_digest="a" * 64,
        frozen_selections=(frozen_selection(content_hash),),
        created_at=NOW,
        command_id="cmd_start",
    )


def test_parentless_detached_revision_still_requires_provenance(state):
    _, _, journal, digest = state
    with pytest.raises(ValueError, match="lineage mismatch"):
        journal.workflows.store_detached_revision(task_revision(digest))


def test_continuation_detached_revision_keeps_parent_and_negative_namespace(state):
    _, handle, journal, _ = state
    published = revision(
        nodes=(
            node(
                agent_definition_ref=AgentDefinitionRef(
                    definition_id="helper",
                    version_id="adev_one",
                    content_hash=agent_source().content_hash,
                )
            ),
        )
    )
    journal.workflows.store_compiled_revision(
        published,
        WorkflowDefinitionHead(
            workspace_id=WS,
            workflow_definition_id="pipeline",
            workflow_revision_id=published.workflow_revision_id,
            source_revision=0,
            source_hash=source().content_hash,
            row_version=1,
        ),
        expected_row_version=0,
    )
    child = published.model_copy(
        update={
            "workflow_revision_id": "wrev_child",
            "revision": -1,
            "parent_workflow_revision_id": published.workflow_revision_id,
            "created_by": "cmd_patch",
        }
    )
    stored = journal.workflows.store_detached_revision(child)
    assert stored.revision == -1
    assert stored.parent_workflow_revision_id == published.workflow_revision_id
    assert journal.workflows.get_task_plan_provenance(WS, stored.workflow_revision_id) is None
    assert journal.workflows.list_revisions(WS) == (published,)
    assert journal.workflows.get_head(WS, "pipeline") is not None
    assert handle.run_read(verify_workflow_rows) == (True, ())


def test_task_plan_revision_stores_with_verified_provenance(state):
    _, handle, journal, digest = state
    journal.workflows.planning.save_decision(_decision(digest))
    stored = journal.workflows.store_detached_revision(
        task_revision(digest), provenance=_provenance(digest)
    )
    assert stored.revision == -1
    assert stored.parent_workflow_revision_id is None
    assert stored.workflow_definition_id == DEFINITION
    assert journal.workflows.get_head(WS, DEFINITION) is None
    assert journal.workflows.list_revisions(WS) == ()
    origin = journal.workflows.get_task_plan_provenance(WS, stored.workflow_revision_id)
    assert origin.origin == "initial"
    assert origin.planning_binding_id == BINDING
    assert origin.plan_decision_id == "wdec_one"
    assert handle.run_read(verify_workflow_rows) == (True, ())
    replay = journal.workflows.store_detached_revision(
        task_revision(digest), provenance=_provenance(digest)
    )
    assert replay == stored


def test_task_plan_revision_rejects_forged_or_incomplete_origin(state):
    _, _, journal, digest = state
    journal.workflows.planning.save_decision(_decision(digest))
    with pytest.raises(ValueError, match="lineage mismatch"):
        journal.workflows.store_detached_revision(
            task_revision(digest, revision_id="wrev_other"), provenance=_provenance(digest)
        )
    compiled = candidate(
        workflow_definition_id="pipeline",
        nodes=(
            node(
                agent_definition_ref=AgentDefinitionRef(
                    definition_id="helper", version_id="adev_one", content_hash=digest
                )
            ),
        ),
    )
    pipeline = WorkflowRevision(
        **compiled.model_dump(),
        workflow_revision_id="wrev_pipe",
        workspace_id=WS,
        revision=-1,
        content_hash=compiled_content_hash(compiled),
        source_revision=0,
        source_hash=source().content_hash,
        created_by="cmd_start",
        created_at=NOW,
    )
    with pytest.raises(ValueError, match="lineage mismatch"):
        journal.workflows.store_detached_revision(pipeline, provenance=_provenance(digest))
    with pytest.raises(ValueError, match="lineage mismatch"):
        journal.workflows.store_detached_revision(
            task_revision(digest),
            provenance=_provenance(digest).model_copy(
                update={"planning_binding_id": "wplan_other"}
            ),
        )


def test_task_plan_revision_idempotent_conflict_and_continuation_cannot_carry_provenance(state):
    _, handle, journal, digest = state
    journal.workflows.planning.save_decision(_decision(digest))
    journal.workflows.store_detached_revision(task_revision(digest), provenance=_provenance(digest))
    other = _provenance(digest).model_copy(update={"context_digest": "d" * 64})
    with pytest.raises(ValueError, match="identifier conflict"):
        journal.workflows.store_detached_revision(task_revision(digest), provenance=other)
    published = revision(
        nodes=(
            node(
                agent_definition_ref=AgentDefinitionRef(
                    definition_id="helper",
                    version_id="adev_one",
                    content_hash=digest,
                )
            ),
        )
    )
    journal.workflows.store_compiled_revision(
        published,
        WorkflowDefinitionHead(
            workspace_id=WS,
            workflow_definition_id="pipeline",
            workflow_revision_id=published.workflow_revision_id,
            source_revision=0,
            source_hash=source().content_hash,
            row_version=1,
        ),
        expected_row_version=0,
    )
    child = published.model_copy(
        update={
            "workflow_revision_id": "wrev_child",
            "revision": -1,
            "parent_workflow_revision_id": published.workflow_revision_id,
        }
    )
    with pytest.raises(ValueError, match="lineage mismatch"):
        journal.workflows.store_detached_revision(child, provenance=_provenance(digest))
    assert handle.run_read(verify_workflow_rows) == (True, ())


def test_integrity_rejects_parentless_run_local_revision_without_provenance(state):
    from morrow.application.backup import BackupBundleError
    from morrow.application.workflows.integrity import diagnose_workflow_rows

    store, handle, journal, digest = state
    value = task_revision(digest)
    assigned = value.model_copy(update={"revision": -1})
    handle.run_write(
        lambda ex: ex.execute(
            "INSERT INTO workflow_revisions VALUES(?,?,?,?,?,?)",
            (
                assigned.workflow_revision_id,
                assigned.workspace_id,
                assigned.workflow_definition_id,
                assigned.revision,
                assigned.content_hash,
                assigned.model_dump_json(),
            ),
        )
    )
    for item in assigned.nodes:
        handle.run_write(
            lambda ex, node=item: ex.execute(
                "INSERT INTO workflow_revision_nodes VALUES(?,?,?)",
                (assigned.workflow_revision_id, node.node_id, node.agent_definition_ref.version_id),
            )
        )
    assert handle.run_read(verify_workflow_rows) == (False, ("workflow_integrity",))
    ok, diagnostics = handle.run_read(diagnose_workflow_rows)
    assert not ok
    assert [item.code for item in diagnostics] == ["workflow_task_plan_provenance_invalid"]
    report = OperationalDoctor(store).inspect(WS)
    assert report.health.value == "needs_repair"
    assert {"workflow_integrity", "workflow_task_plan_provenance_invalid"} <= {
        issue.code for issue in report.issues
    }
    with pytest.raises(BackupBundleError):
        OperationalBackupService(store, journal=journal).create("missing-provenance")


def test_backup_restore_and_doctor_recognize_task_plan_provenance(state, tmp_path):
    store, handle, journal, digest = state
    journal.workflows.planning.save_decision(_decision(digest))
    stored = journal.workflows.store_detached_revision(
        task_revision(digest), provenance=_provenance(digest)
    )
    report = OperationalDoctor(store).inspect(WS)
    assert not any(issue.code == "workflow_integrity" for issue in report.issues)
    backup = OperationalBackupService(store, journal=journal)
    created = backup.create("task-plan-provenance")
    bundle = store.layout.backups_dir / created.bundle_name
    assert backup.verify(bundle).ok
    target = tmp_path / "restored"
    assert backup.restore(bundle, target).ok
    with OperationalStore(target).open(StoreOpenMode.READ_ONLY) as restored:
        restored_journal = SqliteOperationalJournal(restored)
        assert restored_journal.workflows.get_revision(WS, stored.workflow_revision_id) == stored
        origin = restored_journal.workflows.get_task_plan_provenance(
            WS, stored.workflow_revision_id
        )
        assert origin is not None and origin.origin == "initial"
        assert restored.run_read(verify_workflow_rows) == (True, ())


def _plan_scripts(*nodes):
    from test_workflow_task_planning import spec

    return [[[json.dumps(spec(*nodes))]], [["node complete"]]]


async def _planned(tmp_path, *nodes):
    from test_stage8_chat_submission import new_session
    from test_stage8_core_api import ServerFixture
    from test_workflow_task_planning import request

    fx = ServerFixture(tmp_path, scripts=_plan_scripts(*nodes))
    sid, root = await new_session(fx)
    reply = await fx.client.post(root + "/task-plan", request(sid, command_id="cmd_plan"))
    assert reply.status == 200 and reply.json()["status"] == "succeeded", reply.body
    assert "observation_start" not in reply.json()
    view = (await fx.client.get(root + "/task-plan")).json()
    assert "observation_start" not in view["operations"][0]
    return fx, sid, root, view


@pytest.mark.asyncio
async def test_explicit_start_admits_once_without_publishing(tmp_path):
    fx, sid, root, view = await _planned(tmp_path, "work")
    try:
        execution = view["execution"]
        assert execution["allowed"] is True and execution["digest"]
        assert "start" in view["allowed_actions"]
        body = {
            "command_id": "cmd_start",
            "session_id": sid,
            "draft_id": execution["draft_id"],
            "draft_version": execution["draft_version"],
            "execution_digest": execution["digest"],
            "action_source": "button",
            "interaction_id": "message1",
        }
        started = await fx.client.post(root + "/task-plan/start", body)
        assert started.status == 200, started.body
        run_id = started.json()["run"]["workflow_run_id"]
        assert started.json()["replayed"] is False
        replay = await fx.client.post(root + "/task-plan/start", body)
        assert replay.status == 200 and replay.json()["run"]["workflow_run_id"] == run_id
        stale = await fx.client.post(
            root + "/task-plan/start",
            {**body, "command_id": "cmd_stale", "execution_digest": "e" * 64},
        )
        assert stale.status == 409

        def facts():
            journal = fx.host.context.journal
            run = journal.workflows.get_run(fx.workspace_id, run_id)
            revision = journal.workflows.get_revision(fx.workspace_id, run.workflow_revision_id)
            origin = journal.workflows.get_task_plan_provenance(
                fx.workspace_id, run.workflow_revision_id
            )
            return {
                "runs": journal._backend.read_one("SELECT count(*) FROM workflow_runs", ())[0],
                "origin": origin.origin if origin else None,
                "definition": revision.workflow_definition_id,
                "head": journal.workflows.get_head(
                    fx.workspace_id, revision.workflow_definition_id
                ),
                "published": journal.workflows.list_revisions(fx.workspace_id),
            }

        counts = await fx.on_core(facts)
        assert counts["runs"] == 1 and counts["origin"] == "initial"
        assert counts["definition"].startswith("task_")
        assert counts["head"] is None and counts["published"] == ()

        def reject_old_start():
            from morrow.application.workflows.start import StartWorkflowCommand
            from morrow.core.application import ApplicationError
            from morrow.core.workflows.contracts import TaskContract

            run = fx.host.context.journal.workflows.get_run(fx.workspace_id, run_id)
            session = fx.host.context.api.get_session(sid)
            try:
                fx.host.context.runtime.start.start(
                    StartWorkflowCommand(
                        workflow_definition_id=fx.host.context.journal.workflows.get_revision(
                            fx.workspace_id, run.workflow_revision_id
                        ).workflow_definition_id,
                        workflow_revision_id=run.workflow_revision_id,
                        session_id=sid,
                        root_task_run_id=session.current_task_run_id,
                        expected_root_row_version=1,
                        contract=TaskContract(objective="reuse"),
                        command_id="cmd_old_start",
                    )
                )
            except ApplicationError as exc:
                return exc.message
            return "started"

        assert "start_workflow_plan" in await fx.host.execute_command(reject_old_start)
        projection = (await fx.client.get(root + "/task-plan")).json()
        assert projection["run"]["workflow_run_id"] == run_id
        assert projection["run"]["origin"] == "initial"
    finally:
        fx.close()


@pytest.mark.asyncio
async def test_default_send_stays_single_agent_until_explicit_start(tmp_path):
    from test_stage8_chat_submission import drain, new_session
    from test_stage8_core_api import ServerFixture
    from test_workflow_task_planning import request

    fx = ServerFixture(tmp_path, scripts=_plan_scripts("work") + [[["chat answer"]]])
    try:
        sid, root = await new_session(fx)
        planned = await fx.client.post(root + "/task-plan", request(sid, command_id="cmd_plan"))
        assert planned.status == 200 and planned.json()["status"] == "succeeded"
        sent = await fx.client.post(
            root + "/interactions", {"client_message_id": "client.1", "text": "just chat"}
        )
        assert sent.status == 202, sent.body
        await drain(fx, sid)

        def counts():
            backend = fx.host.context.journal._backend
            return {
                "runs": backend.read_one("SELECT count(*) FROM workflow_runs", ())[0],
                "nodes": backend.read_one("SELECT count(*) FROM workflow_node_runs", ())[0],
            }

        assert await fx.on_core(counts) == {"runs": 0, "nodes": 0}
    finally:
        fx.close()


@pytest.mark.asyncio
async def test_single_node_task_plan_run_completes(tmp_path):
    from test_stage8_core_api import wait_for_run

    fx, sid, root, view = await _planned(tmp_path, "work")
    try:
        execution = view["execution"]
        started = await fx.client.post(
            root + "/task-plan/start",
            {
                "command_id": "cmd_start",
                "session_id": sid,
                "draft_id": execution["draft_id"],
                "draft_version": execution["draft_version"],
                "execution_digest": execution["digest"],
                "action_source": "button",
                "interaction_id": "message1",
            },
        )
        assert started.status == 200, started.body
        run_id = started.json()["run"]["workflow_run_id"]
        completed = await wait_for_run(fx.client, run_id, "completed", "failed", "blocked")
        assert completed["run"]["status"] == "completed"
        assert completed["run"]["result_status"] == "succeeded"
        assert len(completed["nodes"]) == 1
        from test_stage8_chat_submission import drain

        follow = await fx.client.post(
            root + "/interactions", {"client_message_id": "client.follow", "text": "what next"}
        )
        assert follow.status == 202, follow.body
        await drain(fx, sid)

        def after():
            backend = fx.host.context.journal._backend
            return backend.read_one("SELECT count(*) FROM workflow_runs", ())[0]

        assert await fx.on_core(after) == 1
    finally:
        fx.close()


@pytest.mark.asyncio
async def test_missing_review_report_does_not_succeed(tmp_path):
    from test_stage8_core_api import wait_for_run

    fx, sid, root, view = await _planned(tmp_path, "build", "audit")
    try:
        required = {
            (item["node_id"], item["output_slot"])
            for item in view["draft"]["draft"]["source"]["required_outputs"]
        }
        assert ("audit", "review") in required
        execution = view["execution"]
        started = await fx.client.post(
            root + "/task-plan/start",
            {
                "command_id": "cmd_start_review",
                "session_id": sid,
                "draft_id": execution["draft_id"],
                "draft_version": execution["draft_version"],
                "execution_digest": execution["digest"],
                "action_source": "chat_command",
                "interaction_id": "message1",
            },
        )
        assert started.status == 200, started.body
        run_id = started.json()["run"]["workflow_run_id"]
        finished = await wait_for_run(fx.client, run_id, "completed", "failed", "blocked")
        result = finished["run"].get("result_status")
        assert finished["run"]["status"] != "completed" or result != "succeeded"
    finally:
        fx.close()


def _planning_operation(
    op_id: str,
    *,
    command_id: str,
    created_at=NOW,
    binding_id=BINDING,
    draft_id=DRAFT,
):
    from morrow.core.workflows.planning import PlanningOperation

    return PlanningOperation(
        planning_operation_id=op_id,
        workspace_id=WS,
        session_id=SID,
        planning_binding_id=binding_id,
        operation="generate",
        command_id=command_id,
        request_digest=sha256_digest(canonical_json_bytes({"op": op_id})),
        base_draft_id=draft_id,
        base_draft_version=1,
        status="failed",
        error_code="unavailable",
        row_version=1,
        created_at=created_at,
        updated_at=created_at,
    )


def _store_task_with_provenance(
    store,
    journal,
    content_hash,
    *,
    task_id: str,
    revision_id: str,
    decision_id: str,
    command_id: str,
    planning_operation_ids: tuple[str, ...],
    created_at=NOW,
    origin="initial",
    binding_id=BINDING,
    draft_id=DRAFT,
    repair_of_run_id=None,
    repair_of_revision_id=None,
    id_source=None,
):
    from datetime import timedelta

    from fixtures.testing import FixedIdSource
    from morrow.adapters.state.artifacts import FilesystemArtifactStore
    from morrow.application.artifacts import ArtifactService
    from morrow.core.workflows.contracts import ArtifactBinding, TaskContract
    from morrow.core.workflows.runs import NodeRun, WorkflowRun
    from test_stage7_workflow_domain import BUDGET

    if task_id != "task_root":
        journal.transact(
            lambda txn: txn.create_task_run(
                WS,
                DurableTaskRun(
                    task_run_id=task_id,
                    session_id=SID,
                    workspace_id=WS,
                    created_at=created_at,
                ),
            )
        )
    artifacts = ArtifactService(
        journal=journal,
        filesystem=FilesystemArtifactStore(store.layout),
        workspace_id=WS,
        id_source=id_source or FixedIdSource(),
        clock=FixedClock().now,
    )
    artifact = artifacts.publish_workflow_payload(
        TaskContract(objective=f"Run {task_id}"),
        session_id=SID,
        task_run_id=task_id,
    )
    rev = task_revision(content_hash, revision_id=revision_id)
    run_id = f"wrun_{task_id}"
    prov = TaskPlanProvenance(
        workspace_id=WS,
        workflow_revision_id=revision_id,
        origin=origin,
        planning_binding_id=binding_id,
        draft_id=draft_id,
        draft_version=1,
        plan_decision_id=decision_id,
        planning_operation_ids=planning_operation_ids,
        root_task_run_id=task_id,
        context_digest="c" * 64,
        settings_digest="a" * 64,
        frozen_selections=(frozen_selection(content_hash),),
        repair_of_run_id=repair_of_run_id,
        repair_of_revision_id=repair_of_revision_id,
        created_at=created_at,
        command_id=command_id,
    )
    decision = _decision(content_hash, decision_id=decision_id, command_id=command_id).model_copy(
        update={
            "draft_id": draft_id,
            "visible_version_binding": visible_version_digest(draft_id, 1),
            "result_id": run_id,
            "created_at": created_at,
        }
    )
    run = WorkflowRun(
        workflow_run_id=run_id,
        workspace_id=WS,
        workflow_revision_id=rev.workflow_revision_id,
        root_task_run_id=task_id,
        budget_snapshot=BUDGET,
        started_at=created_at,
        admission_deadline_at=created_at + timedelta(seconds=BUDGET.admission_timeout_seconds),
        input_artifacts=(
            ArtifactBinding(
                name="task", artifact_id=artifact.artifact_id, contract={"kind": "TaskContract"}
            ),
        ),
    )
    leaf = NodeRun(
        node_run_id=f"nrun_{task_id}",
        workspace_id=WS,
        workflow_run_id=run_id,
        node_id="worker",
    )

    def write(txn):
        txn.workflows.planning.save_decision(decision)
        txn.workflows.store_detached_revision(rev, provenance=prov)
        txn.workflows.create_run(run, (leaf,))

    journal.transact(write)
    return run


def test_task_plan_provenance_model_requires_unique_planning_operation_ids(state):
    from pydantic import ValidationError

    _, _, _, digest = state
    base = _provenance(digest, planning_operation_ids=("wop_1",)).model_dump(mode="python")

    assert (
        TaskPlanProvenance.model_validate(
            {**base, "planning_operation_ids": ()}
        ).planning_operation_ids
        == ()
    )
    json_empty = TaskPlanProvenance.model_validate(
        {**base, "planning_operation_ids": ()}
    ).model_dump(mode="json")
    assert (
        TaskPlanProvenance.model_validate_json(json.dumps(json_empty)).planning_operation_ids == ()
    )

    missing = dict(base)
    missing.pop("planning_operation_ids")
    with pytest.raises(ValidationError):
        TaskPlanProvenance.model_validate(missing)
    missing_json = dict(json_empty)
    missing_json.pop("planning_operation_ids")
    with pytest.raises(ValidationError):
        TaskPlanProvenance.model_validate_json(json.dumps(missing_json))
    with pytest.raises(ValidationError):
        TaskPlanProvenance.model_validate({**base, "planning_operation_ids": None})
    with pytest.raises(ValidationError):
        TaskPlanProvenance.model_validate_json(
            json.dumps({**json_empty, "planning_operation_ids": None})
        )
    with pytest.raises(ValidationError):
        TaskPlanProvenance.model_validate({**base, "planning_operation_ids": ("wop_1", "wop_1")})
    with pytest.raises(ValidationError):
        TaskPlanProvenance.model_validate({**base, "planning_operation_ids": ("bad_1",)})


@pytest.mark.parametrize("mutation", ["missing", "null"])
def test_legacy_provenance_row_without_operation_ids_is_rejected(state, tmp_path, mutation):
    from morrow.core.store import StorageError, StorageErrorCode

    store, handle, journal, digest = state
    journal.transact(
        lambda txn: txn.workflows.planning.save_operation(
            _planning_operation("wop_legacy_early", command_id="cmd_legacy_early", created_at=NOW)
        )
    )
    _store_task_with_provenance(
        store,
        journal,
        digest,
        task_id="task_root",
        revision_id="wrev_task",
        decision_id="wdec_one",
        command_id="cmd_start",
        planning_operation_ids=(),
    )
    row = handle.run_read(
        lambda exec_: exec_.execute(
            "SELECT body_json FROM workflow_task_plan_provenance "
            "WHERE workspace_id=? AND workflow_revision_id=?",
            (WS, "wrev_task"),
        )[0]
    )
    payload = json.loads(row[0])
    if mutation == "missing":
        payload.pop("planning_operation_ids")
    else:
        payload["planning_operation_ids"] = None
    handle.run_write(
        lambda exec_: exec_.execute(
            "UPDATE workflow_task_plan_provenance SET body_json=? "
            "WHERE workspace_id=? AND workflow_revision_id=?",
            (json.dumps(payload), WS, "wrev_task"),
        )
    )

    with pytest.raises(StorageError) as exc_info:
        journal.workflows.get_task_plan_provenance(WS, "wrev_task")
    assert exc_info.value.code is StorageErrorCode.NEEDS_REPAIR

    from morrow.application.workflows.integrity import diagnose_workflow_rows

    ok, issues = handle.run_read(verify_workflow_rows)
    assert not ok
    assert issues == ("workflow_integrity",)
    diag_ok, diagnostics = handle.run_read(diagnose_workflow_rows)
    assert not diag_ok
    assert any(item.code == "workflow_task_plan_provenance_invalid" for item in diagnostics)
    doctor = OperationalDoctor(store).inspect(WS)
    assert any(issue.code == "workflow_task_plan_provenance_invalid" for issue in doctor.issues)

    from morrow.application.backup import BackupBundleError

    backup = OperationalBackupService(store, journal=journal)
    with pytest.raises(BackupBundleError):
        backup.create(f"legacy-prov-{mutation}")

    with pytest.raises(StorageError) as acc_exc:
        journal.accounting.root_task(WS, "task_root")
    assert acc_exc.value.code is StorageErrorCode.NEEDS_REPAIR


def test_accounting_attributes_planning_operations_strictly_by_frozen_ids(state):
    from datetime import timedelta

    from fixtures.testing import FixedIdSource

    store, _, journal, digest = state
    ids = FixedIdSource()
    earlier = NOW - timedelta(seconds=10)
    op1 = _planning_operation("wop_1", command_id="cmd_op1", created_at=NOW)
    op2 = _planning_operation("wop_2", command_id="cmd_op2", created_at=NOW)
    op_earlier = _planning_operation("wop_early", command_id="cmd_op0", created_at=earlier)

    def seed_ops(txn):
        for op in (op_earlier, op1, op2):
            txn.workflows.planning.save_operation(op)
            txn.workflows.planning.begin_model_request(
                op.planning_operation_id,
                1,
                {
                    "request_sequence": 1,
                    "status": "failed",
                    "started_at": op.created_at.isoformat(),
                    "ended_at": op.created_at.isoformat(),
                },
            )

    journal.transact(seed_ops)

    # Same timestamp and earlier op exist, but only wop_1 is frozen for task_1.
    _store_task_with_provenance(
        store,
        journal,
        digest,
        task_id="task_1",
        revision_id="wrev_1",
        decision_id="wdec_1",
        command_id="cmd_1",
        planning_operation_ids=("wop_1",),
        created_at=NOW,
        id_source=ids,
    )
    # Empty set is legal and must attribute zero planning operations even with earlier ops.
    _store_task_with_provenance(
        store,
        journal,
        digest,
        task_id="task_empty",
        revision_id="wrev_empty",
        decision_id="wdec_empty",
        command_id="cmd_empty",
        planning_operation_ids=(),
        created_at=NOW,
        id_source=ids,
    )
    # Second start freezes (wop_1, wop_2); wop_1 must stay attributed only to task_1.
    _store_task_with_provenance(
        store,
        journal,
        digest,
        task_id="task_2",
        revision_id="wrev_2",
        decision_id="wdec_2",
        command_id="cmd_2",
        planning_operation_ids=("wop_1", "wop_2"),
        created_at=NOW,
        id_source=ids,
    )

    ledger_1 = journal.accounting.root_task(WS, "task_1")
    ledger_empty = journal.accounting.root_task(WS, "task_empty")
    ledger_2 = journal.accounting.root_task(WS, "task_2")
    assert [r.request_id for r in ledger_1.requests] == ["wop_1.1"]
    assert [r.request_id for r in ledger_empty.requests] == []
    assert ledger_empty.admitted_at == NOW
    assert [r.request_id for r in ledger_2.requests] == ["wop_2.1"]

    # Repair binding with parent run attributes planning op to parent root task, not child.
    repair_draft_source = source(workflow_definition_id=DEFINITION)
    journal.workflows.create_draft(
        WorkflowDraft(
            draft_id="wdraft_repair",
            workspace_id=WS,
            source=repair_draft_source,
            source_hash=repair_draft_source.content_hash,
            row_version=1,
            created_at=NOW,
            updated_at=NOW,
        )
    )
    repair_binding = PlanningBinding(
        planning_binding_id="wplan_repair",
        workspace_id=WS,
        session_id=SID,
        origin_interaction_id="message2",
        mode="repair",
        parent_run_id="wrun_task_1",
        parent_revision_id="wrev_1",
        current_draft_id="wdraft_repair",
        context_ref=PlanningContextRef(
            conversation_position=0,
            model=ModelRef(provider_id="fake", model_id="m1"),
            settings_digest="a" * 64,
        ),
        row_version=1,
        created_at=NOW,
        updated_at=NOW,
    )
    repair_op = _planning_operation(
        "wop_repair",
        command_id="cmd_rep_op",
        created_at=NOW,
        binding_id="wplan_repair",
        draft_id="wdraft_repair",
    )

    def seed_repair_op(txn):
        txn.workflows.planning.save_binding(repair_binding)
        txn.workflows.planning.save_operation(repair_op)
        txn.workflows.planning.begin_model_request(
            "wop_repair",
            1,
            {
                "request_sequence": 1,
                "status": "failed",
                "started_at": NOW.isoformat(),
                "ended_at": NOW.isoformat(),
            },
        )

    journal.transact(seed_repair_op)
    _store_task_with_provenance(
        store,
        journal,
        digest,
        task_id="task_repair",
        revision_id="wrev_repair",
        decision_id="wdec_repair",
        command_id="cmd_repair_start",
        planning_operation_ids=("wop_repair",),
        created_at=NOW,
        origin="repair",
        binding_id="wplan_repair",
        draft_id="wdraft_repair",
        repair_of_run_id="wrun_task_1",
        repair_of_revision_id="wrev_1",
        id_source=ids,
    )
    assert [r.request_id for r in journal.accounting.root_task(WS, "task_1").requests] == [
        "wop_1.1",
        "wop_repair.1",
    ]
    assert [r.request_id for r in journal.accounting.root_task(WS, "task_repair").requests] == []

    # Direct repair binding with zero planning operations is also valid.
    journal.workflows.create_draft(
        WorkflowDraft(
            draft_id="wdraft_repair_empty",
            workspace_id=WS,
            source=repair_draft_source,
            source_hash=repair_draft_source.content_hash,
            row_version=1,
            created_at=NOW,
            updated_at=NOW,
        )
    )
    repair_empty_binding = repair_binding.model_copy(
        update={
            "planning_binding_id": "wplan_repair_empty",
            "current_draft_id": "wdraft_repair_empty",
            "parent_run_id": "wrun_task_2",
            "parent_revision_id": "wrev_2",
        }
    )
    journal.transact(lambda txn: txn.workflows.planning.save_binding(repair_empty_binding))
    _store_task_with_provenance(
        store,
        journal,
        digest,
        task_id="task_repair_empty",
        revision_id="wrev_repair_empty",
        decision_id="wdec_repair_empty",
        command_id="cmd_repair_empty_start",
        planning_operation_ids=(),
        created_at=NOW,
        origin="repair",
        binding_id="wplan_repair_empty",
        draft_id="wdraft_repair_empty",
        repair_of_run_id="wrun_task_2",
        repair_of_revision_id="wrev_2",
        id_source=ids,
    )
    assert [
        r.request_id for r in journal.accounting.root_task(WS, "task_repair_empty").requests
    ] == []
    assert journal.accounting.root_task(WS, "task_repair_empty").admitted_at == NOW
    assert [r.request_id for r in journal.accounting.root_task(WS, "task_2").requests] == [
        "wop_2.1"
    ]

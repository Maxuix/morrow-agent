"""Phase 4 regressions for handoff, cross-store replay, and independent audits."""

import pytest

from morrow.adapters.state.definition_yaml import (
    AgentDefinitionYamlStore,
    WorkflowDefinitionYamlStore,
)
from morrow.adapters.state.operational import OperationalStore
from morrow.application.doctor import OperationalDoctor
from morrow.application.execution_pause import ExecutionPauseService
from morrow.application.workflows.drafts import WorkflowDraftService
from morrow.application.workflows.integrity import inspect_workflow_controls
from morrow.application.workflows.management import WorkflowManagementService
from morrow.application.workflows.replan import revision_source
from morrow.core.application import (
    ApplicationCommandDisposition,
    ApplicationError,
    ApplicationErrorCode,
)
from morrow.core.doctor import DOCTOR_REPORT_MAX_BYTES, DoctorSeverity
from morrow.core.domain import TaskRunStatus
from morrow.core.execution import StaleRowVersionError
from morrow.core.models import ModelRef
from morrow.core.store import StorageError, StorageErrorCode
from morrow.core.workflows.definitions import (
    WorkflowRevision,
    compiled_content_hash,
)
from morrow.core.workflows.runs import WorkflowStatus
from test_stage7_direct_adapter import (
    SliceFixture,
    only_node,
    publish_direct,
    start_direct,
)
from test_stage7_serial_scheduler import (
    MODEL,
    WS,
    DagFixture,
    chain_source,
    pair_source,
    publish,
    root,
)
from test_stage8_core_api import wait_for_run
from test_stage8_patch_continuation import _patch, _paused_after_first_node
from test_workflow_plan_change import _change_view, _planned, _start_body

OTHER_MODEL = ModelRef(provider_id=MODEL.provider_id, model_id="m2")


@pytest.mark.asyncio
async def test_patch_replay_preserves_per_node_models_and_past_is_immutable(tmp_path):
    fixture, base, parent = await _paused_after_first_node(tmp_path)
    try:
        patches = fixture.runtime.patches
        patch = _patch(parent, base, source=revision_source(base)).model_copy(
            update={"node_models": {"gamma": MODEL, "alpha": OTHER_MODEL}}
        )
        preview = patches.validate(patch, active_model=OTHER_MODEL)
        assert preview.past_node_ids == ("gamma",)
        assert "provider_model_boundary_changed" in preview.risk.reasons
        assert {n.node_id: n.resolved_model_ref for n in preview.compilation.candidate.nodes} == {
            "gamma": MODEL,
            "alpha": OTHER_MODEL,
        }
        forged = patch.model_copy(update={"node_models": {"gamma": OTHER_MODEL}})
        with pytest.raises(ApplicationError, match="past_forgery"):
            patches.validate(forged)
        applied = patches.apply(patch, command_id="cmd_apply_multimodel")
        replay = patches.apply(patch, command_id="cmd_apply_multimodel", active_model=OTHER_MODEL)
        assert replay.child == applied.child
        assert replay.revision.nodes == preview.compilation.candidate.nodes
        with pytest.raises(ApplicationError, match="different request"):
            patches.apply(forged, command_id="cmd_apply_multimodel")
    finally:
        fixture.close()


@pytest.mark.asyncio
async def test_future_model_only_edit_invalidates_confirmed_change(tmp_path):
    fx, sid, path, run_id, view = await _change_view(tmp_path, "work", "audit")
    try:
        draft_id = view["draft"]["draft"]["draft_id"]
        past = set(view["candidate"]["past_node_ids"])

        def edit_model():
            planning = fx.host.context.chat.planning
            draft = planning.drafts.get(draft_id).draft
            version = planning.repo.version(fx.workspace_id, draft_id, draft.row_version)
            selections = {
                key: {**value, "model": OTHER_MODEL.model_dump(mode="json")}
                if key not in past
                else value
                for key, value in version.execution_selections.items()
            }
            assert selections != version.execution_selections
            planning.journal.transact(
                lambda _: planning.save_candidate_version(
                    draft.source,
                    version.node_metadata,
                    selections,
                    "cmd_only_model",
                    "manual_edit",
                    base=draft,
                )
            )

        await fx.on_core(edit_model)
        refreshed = (await fx.client.get(path + "/task-plan")).json()["candidate"]
        assert refreshed["source_hash"] == view["candidate"]["source_hash"]
        assert refreshed["digest"] != view["candidate"]["digest"]
        response = await fx.client.post(
            path + "/task-plan/apply-change",
            {
                "command_id": "cmd_old_confirmation",
                "session_id": sid,
                "decision": "accept_change",
                "action_source": "button",
                "interaction_id": "msg_prior_confirm",
                "candidate_digest": view["candidate"]["digest"],
                "expected_parent_row_version": refreshed["expected_parent_row_version"],
            },
        )
        assert response.status == 409, response.body
        applied = await fx.client.post(
            path + "/task-plan/apply-change",
            {
                "command_id": "cmd_fresh_confirmation",
                "session_id": sid,
                "decision": "accept_change",
                "action_source": "button",
                "interaction_id": "msg_fresh_confirm",
                "candidate_digest": refreshed["digest"],
                "expected_parent_row_version": refreshed["expected_parent_row_version"],
            },
        )
        assert applied.status == 200, applied.body
        child_id = applied.json()["child"]["workflow_run_id"]

        def child_models():
            workflows = fx.host.context.journal.workflows
            parent = workflows.get_run(fx.workspace_id, run_id)
            child = workflows.get_run(fx.workspace_id, child_id)
            prior = workflows.get_revision(fx.workspace_id, parent.workflow_revision_id)
            revised = workflows.get_revision(fx.workspace_id, child.workflow_revision_id)
            return prior.nodes, revised.nodes

        prior, revised = await fx.on_core(child_models)
        assert {n.node_id: n.resolved_model_ref for n in revised} == {
            n.node_id: n.resolved_model_ref if n.node_id in past else OTHER_MODEL for n in prior
        }
    finally:
        fx.close()


@pytest.mark.asyncio
async def test_partial_rerun_inherits_ancestor_and_rolls_back_root_reopen(tmp_path, monkeypatch):
    fixture, base, parent = await _paused_after_first_node(tmp_path, chain_source)
    try:
        patches = fixture.runtime.patches
        child = patches.apply(_patch(parent, base, source=revision_source(base))).child
        fixture.bank.scripts.clear()
        fixture.bank.scripts.extend([["second finished"], [RuntimeError("third failed")]])
        failed = await fixture.runtime.scheduler.run(child.workflow_run_id)
        assert failed.status is WorkflowStatus.FAILED
        failed_root = root(fixture)
        assert failed_root.status is TaskRunStatus.FAILED
        run_repo = fixture.journal.workflows
        create = run_repo.create_rerun

        def fail_after_create(*args):
            create(*args)
            raise RuntimeError("lost transaction before commit")

        with monkeypatch.context() as patch:
            patch.setattr(run_repo, "create_rerun", fail_after_create)
            with pytest.raises(RuntimeError, match="lost transaction"):
                patches.rerun(failed.workflow_run_id, full=False, command_id="cmd_rerun_closed")
        assert root(fixture) == failed_root
        assert run_repo.successor_after(failed) is None
        assert fixture.journal.get_application_command_receipt(WS, "cmd_rerun_closed") is None

        rerun = patches.rerun(failed.workflow_run_id, full=False, command_id="cmd_rerun_closed")
        assert root(fixture).attempt == failed_root.attempt + 1
        assert rerun.inherited_node_ids == ("gamma", "beta")
        assert rerun.execution_node_ids == ("alpha",)
        imported = run_repo.list_artifact_imports(WS, rerun.child.workflow_run_id)
        assert {item.source_workflow_run_id for item in imported} == {
            parent.workflow_run_id,
            failed.workflow_run_id,
        }
        assert (
            patches.rerun(failed.workflow_run_id, full=False, command_id="cmd_rerun_closed")
            == rerun
        )
        fixture.bank.scripts.append(["third now finished"])
        result = await fixture.runtime.scheduler.run(rerun.child.workflow_run_id)
        assert result.status is WorkflowStatus.COMPLETED
        old = fixture.runtime.queries.get_run_view(failed.workflow_run_id)
        new = fixture.runtime.queries.get_run_view(result.workflow_run_id)
        assert old.terminal_outcome.task_status is TaskRunStatus.FAILED
        assert new.terminal_outcome.task_status is TaskRunStatus.READY_FOR_ACCEPTANCE
    finally:
        fixture.close()


@pytest.mark.asyncio
async def test_direct_rerun_refreshes_turn_identity(tmp_path):
    fixture = SliceFixture(tmp_path)
    try:
        fixture.bank.scripts.extend([[["first answer"]], [["second answer"]]])
        _, revision = publish_direct(fixture)
        started = start_direct(fixture, revision).run
        original = await fixture.runtime.scheduler.run(started.workflow_run_id)
        assert original.status is WorkflowStatus.COMPLETED
        rerun = fixture.runtime.patches.rerun(original.workflow_run_id, full=True).child
        assert rerun.invoking_client_message_id != original.invoking_client_message_id
        current_root = fixture.journal.get_task_run(rerun.workspace_id, rerun.root_task_run_id)
        assert rerun.invoking_root_row_version == current_root.row_version
        result = await fixture.runtime.scheduler.run(rerun.workflow_run_id)
        assert result.status is WorkflowStatus.COMPLETED
        assert (
            only_node(fixture, original.workflow_run_id).agent_run_id
            != only_node(fixture, result.workflow_run_id).agent_run_id
        )
    finally:
        fixture.close()


def test_freeze_recovers_after_yaml_replace_and_lost_sqlite_response(tmp_path, monkeypatch):
    fixture = DagFixture(tmp_path)
    try:
        _, publication = publish(fixture, pair_source)
        source = revision_source(publication.revision).model_copy(
            update={"workflow_definition_id": "template_phase4"}
        )
        yaml_store = WorkflowDefinitionYamlStore(fixture.app.data_root.root)
        management = WorkflowManagementService(
            workspace_id=WS,
            agent_sources=AgentDefinitionYamlStore(fixture.app.data_root.root),
            workflow_sources=yaml_store,
            agent_publication=fixture.agents,
            workflow_publication=fixture.compiler,
            runtime=fixture.runtime,
            active_model=MODEL,
        )
        drafts = WorkflowDraftService(
            fixture.journal, workspace_id=WS, management=management, id_source=fixture.ids
        )
        draft = drafts.create(source, expected_source_revision=0).draft
        args = {"expected_row_version": draft.row_version, "command_id": "cmd_freeze"}
        replace_file = yaml_store._publish

        def lose_yaml_response(*values):
            replace_file(*values)
            raise RuntimeError("lost YAML response")

        with monkeypatch.context() as patch:
            patch.setattr(yaml_store, "_publish", lose_yaml_response)
            with pytest.raises(RuntimeError, match="lost YAML response"):
                drafts.freeze(draft.draft_id, **args)
        assert yaml_store.load(WS).revision == 1
        assert drafts.get(draft.draft_id).draft == draft
        assert fixture.journal.workflows.get_head(WS, source.workflow_definition_id) is None

        commit = fixture.journal.transact

        def lose_commit_response(work):
            result = commit(work)
            if work.__name__ == "commit":
                raise RuntimeError("lost SQLite response")
            return result

        with monkeypatch.context() as patch:
            patch.setattr(fixture.journal, "transact", lose_commit_response)
            with pytest.raises(RuntimeError, match="lost SQLite response"):
                drafts.freeze(draft.draft_id, **args)
        replay = drafts.freeze(draft.draft_id, **args)
        assert replay.receipt.disposition is ApplicationCommandDisposition.REPLAY
        assert replay.revision.source_hash == source.content_hash
        assert yaml_store.load(WS).revision == 1
        with pytest.raises(ApplicationError) as conflict:
            drafts.freeze(draft.draft_id, **{**args, "expected_row_version": draft.row_version + 1})
        assert conflict.value.code is ApplicationErrorCode.CONFLICT
        with pytest.raises(StaleRowVersionError):
            drafts.freeze(
                draft.draft_id,
                expected_row_version=draft.row_version + 1,
                command_id="cmd_other_freeze",
            )
        with pytest.raises(StaleRowVersionError):
            drafts.update(draft.draft_id, source, expected_row_version=draft.row_version)

        concurrent = drafts.create(
            source.model_copy(update={"workflow_definition_id": "template_concurrent"}),
            expected_source_revision=yaml_store.load(WS).revision,
        ).draft
        args = {
            "expected_row_version": concurrent.row_version,
            "command_id": "cmd_concurrent_freeze",
        }
        original = None

        def finish_competing_freeze(work):
            nonlocal original
            monkeypatch.setattr(fixture.journal, "transact", commit)
            original = drafts.freeze(concurrent.draft_id, **args)
            return commit(work)

        monkeypatch.setattr(fixture.journal, "transact", finish_competing_freeze)
        replay = drafts.freeze(concurrent.draft_id, **args)
        assert replay.receipt.disposition is ApplicationCommandDisposition.REPLAY
        assert replay.revision == original.revision
    finally:
        fixture.close()


@pytest.mark.asyncio
async def test_doctor_counts_independent_planning_corruption_in_one_report(tmp_path):
    fixture, _, _, _ = await _planned(tmp_path, "one")
    try:

        def corrupt():
            def work(txn):
                sql = txn._backend.executor()
                sql.execute("UPDATE workflow_planning_events SET body_json='[]'")
                sql.execute("UPDATE workflow_planning_requests SET body_json='[]'")
                sql.execute("UPDATE workflow_planning_request_outcomes SET outcome='unknown'")
                sql.execute("UPDATE workflow_planning_operations SET status='unknown'")

            fixture.host.context.journal.transact(work)

        store = OperationalStore(fixture.state_root)
        doctor = OperationalDoctor(store)
        clean = doctor.inspect(fixture.workspace_id)
        assert all(issue.severity != DoctorSeverity.ERROR for issue in clean.issues)
        await fixture.on_core(corrupt)
        report = doctor.inspect(fixture.workspace_id)
        counts = {issue.code: issue.count for issue in report.issues}
        assert counts["workflow_planning_events_invalid"] > 1
        assert counts["workflow_planning_requests_invalid"] >= 1
        assert counts["workflow_planning_request_outcomes_invalid"] >= 1
        assert counts["workflow_planning_operations_invalid"] == 1
        assert len(report.json_bytes()) < DOCTOR_REPORT_MAX_BYTES
    finally:
        fixture.close()


def test_doctor_checks_chat_pause_session_ownership(tmp_path):
    fixture = DagFixture(tmp_path)
    try:
        journal = fixture.journal
        service = ExecutionPauseService(journal, workspace_id=WS)
        service.accept_chat_pause("ses_root", command_id="cmd_pause_chat")
        doctor = OperationalDoctor(fixture.store)
        assert fixture.handle.run_read(inspect_workflow_controls) == {}
        assert not any(
            issue.severity is DoctorSeverity.ERROR for issue in doctor.inspect(WS).issues
        )

        service.accept_chat_pause("ses_missing", command_id="cmd_pause_missing_chat")
        assert fixture.handle.run_read(inspect_workflow_controls) == {"workflow_pause_points": 1}
        (issue,) = [
            issue
            for issue in doctor.inspect(WS).issues
            if issue.code == "workflow_pause_points_invalid"
        ]
        assert issue.severity is DoctorSeverity.ERROR and issue.count == 1
    finally:
        fixture.close()


def test_doctor_rejects_retired_planning_operation_pause_owner(tmp_path):
    import json

    fixture = DagFixture(tmp_path)
    try:
        journal = fixture.journal
        service = ExecutionPauseService(journal, workspace_id=WS)
        service.accept_chat_pause("ses_root", command_id="cmd_pause_retired_owner")
        raw = fixture.handle.run_read(
            lambda db: db.execute("SELECT body_json FROM workflow_pause_points")[0][0]
        )
        payload = json.loads(str(raw))
        payload["fact"]["owner"] = "planning_operation"
        payload["fact"]["owner_id"] = "wop_retired"
        fixture.handle.run_write(
            lambda db: db.execute(
                "UPDATE workflow_pause_points SET owner='planning_operation', "
                "owner_id='wop_retired', body_json=?",
                (json.dumps(payload),),
            )
        )
        assert fixture.handle.run_read(inspect_workflow_controls) == {"workflow_pause_points": 1}
        doctor = OperationalDoctor(fixture.store)
        (issue,) = [
            issue
            for issue in doctor.inspect(WS).issues
            if issue.code == "workflow_pause_points_invalid"
        ]
        assert issue.severity is DoctorSeverity.ERROR and issue.count == 1
    finally:
        fixture.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("inherited_at", ["not a timestamp", float(10**20), float("inf")])
async def test_doctor_reports_malformed_workflow_payloads_together(tmp_path, inherited_at):
    fx, sid, path, view = await _planned(tmp_path, "one")
    try:
        fx.bank.scripts.append(["node complete"])
        start_reply = await fx.client.post(path + "/task-plan/start", _start_body(sid, view))
        assert start_reply.status == 200, start_reply.body
        run_id = start_reply.json()["run"]["workflow_run_id"]
        await wait_for_run(fx.client, run_id, "completed")
        doctor = OperationalDoctor(OperationalStore(fx.state_root))
        assert not any(
            issue.severity is DoctorSeverity.ERROR
            for issue in doctor.inspect(fx.workspace_id).issues
        )

        def corrupt():
            journal = fx.host.context.journal

            def work(txn):
                sql = txn._backend.executor()
                sql.execute("UPDATE workflow_planning_bindings SET body_json='null'")
                sql.execute("UPDATE workflow_planning_operations SET body_json='null'")
                sql.execute("UPDATE agent_runs SET snapshot_json='null'")
                sql.execute(
                    "INSERT INTO workflow_run_artifact_imports "
                    "SELECT n.workflow_run_id,n.workflow_run_id,n.node_run_id,n.node_id,"
                    "a.output_slot,a.artifact_id,a.contract_json,? FROM artifacts a "
                    "JOIN workflow_node_runs n ON n.node_run_id=a.producer_node_run_id LIMIT 1",
                    (inherited_at,),
                )
                assert sql.execute("SELECT count(*) FROM workflow_run_artifact_imports") == ((1,),)

            journal.transact(work)

        await fx.on_core(corrupt)
        counts = {issue.code: issue.count for issue in doctor.inspect(fx.workspace_id).issues}
        for code in (
            "workflow_planning_binding_invalid",
            "workflow_planning_operation_invalid",
            "workflow_artifact_import_invalid",
            "workflow_node_agent_run_invalid",
        ):
            assert counts.get(code) == 1, counts
    finally:
        fx.close()


def test_revision_rejects_timeout_beyond_admission_limit(tmp_path):
    fixture = DagFixture(tmp_path)
    try:
        _, publication = publish(fixture, pair_source)
        base = publication.revision
        budget = base.budget.model_copy(update={"admission_timeout_seconds": 1e100})
        legacy = base.model_copy(update={"budget": budget})
        legacy = legacy.model_copy(update={"content_hash": compiled_content_hash(legacy)})
        with pytest.raises(ValueError, match="admission_timeout_seconds"):
            WorkflowRevision.model_validate_json(legacy.model_dump_json())
    finally:
        fixture.close()


@pytest.mark.asyncio
async def test_boundary_resume_rejects_text_without_receiver(tmp_path):
    fixture, _, parent = await _paused_after_first_node(tmp_path)
    try:
        with pytest.raises(ApplicationError) as error:
            fixture.runtime.transitions.request_resume(
                parent.workflow_run_id, command_id="cmd_resume_text", text="One more check"
            )
        assert error.value.code is ApplicationErrorCode.INVALID
        assert fixture.journal.workflows.get_run(WS, parent.workflow_run_id) == parent
    finally:
        fixture.close()


@pytest.mark.asyncio
async def test_direct_patch_apply_rejects_suspended_parent_without_storing_revision(tmp_path):
    from test_workflow_pause_continue_repair import RepairFixture

    fixture = RepairFixture(tmp_path)
    try:
        sid, path = await fixture.plan()
        run_id = await fixture.start(sid, path)
        await fixture.wait_entered()
        assert (await fixture.pause(sid, path)).status == 200
        await fixture.release_gate()
        await fixture.wait_status(path, "paused")

        def attempt():
            context = fixture.fx.host.context
            journal = context.journal
            parent = journal.workflows.get_run(context.workspace_id, run_id)
            revision = journal.workflows.get_revision(
                context.workspace_id, parent.workflow_revision_id
            )
            patch = _patch(parent, revision, source=revision_source(revision)).model_copy(
                update={"workspace_id": context.workspace_id}
            )
            patches = context.runtime.patches
            revision_id = patches._revision_id(patch)
            with pytest.raises(ApplicationError, match="suspended segment"):
                patches.apply(patch, command_id="cmd_suspended_apply")
            assert journal.workflows.get_revision(context.workspace_id, revision_id) is None
            assert (
                journal.get_application_command_receipt(context.workspace_id, "cmd_suspended_apply")
                is None
            )
            saved = patches.save(patch)
            assert saved.child is None
            assert saved.revision.workflow_revision_id == revision_id

        await fixture.fx.on_core(attempt)
    finally:
        fixture.close()


def test_definition_yaml_rejects_oversize_bytes_before_replacing(tmp_path):
    from morrow.adapters.state.extension_yaml import ExtensionYamlError
    from morrow.core.agent_definitions import AgentDefinitionDocument, AgentDefinitionSource

    store = AgentDefinitionYamlStore(tmp_path)
    original = AgentDefinitionSource(
        definition_id="original", name="Original", role_prompt="Inspect."
    )
    initial = store.write(WS, AgentDefinitionDocument(definitions=(original,)), expected_revision=0)
    before = store.workspace_path(WS).read_bytes()
    large = AgentDefinitionDocument(
        definitions=tuple(
            original.model_copy(
                update={"definition_id": f"large_{index}", "role_prompt": "审" * 8192}
            )
            for index in range(100)
        )
    )
    with pytest.raises(ExtensionYamlError) as rejected:
        store.write(WS, large, expected_revision=initial.revision)
    assert rejected.value.code == "definition_too_large"
    assert store.workspace_path(WS).read_bytes() == before


def test_publication_replays_legacy_environment_digest_and_binds_explicit_model(tmp_path):
    fixture = DagFixture(tmp_path)
    try:
        _, publication = publish(fixture, pair_source)
        source = revision_source(publication.revision)
        replay = fixture.compiler.publish(
            source,
            source_revision=0,
            expected_head_revision=0,
            command_id=publication.revision.created_by,
            active_model=OTHER_MODEL,
        )
        assert replay.revision == publication.revision
        explicit = {
            "source_revision": 0,
            "expected_head_revision": 1,
            "command_id": "cmd_explicit_model",
            "explicit_model": OTHER_MODEL,
        }
        revision = fixture.compiler.publish(source, **explicit).revision
        assert all(node.resolved_model_ref == OTHER_MODEL for node in revision.nodes)
        assert fixture.compiler.publish(source, **explicit, active_model=MODEL).revision == revision
        with pytest.raises(ValueError, match="conflicts with prior receipt"):
            fixture.compiler.publish(source, **{**explicit, "explicit_model": MODEL})
    finally:
        fixture.close()


@pytest.mark.asyncio
async def test_completed_32_node_run_view_stays_within_query_budget(tmp_path):
    from morrow.core.workflows.contracts import NodeOutputRef
    from morrow.core.workflows.definitions import (
        WorkflowBudget,
        WorkflowDefinitionSource,
        WorkflowEdge,
    )
    from test_stage7_serial_scheduler import chain_node, start

    def source(ref):
        ids = [f"node_{index:02d}" for index in range(32)]
        return WorkflowDefinitionSource(
            workflow_definition_id="pipeline",
            name="Workflow query budget",
            default_budget=WorkflowBudget(default_node_max_agent_generation_requests=3),
            nodes=tuple(chain_node(ref, node_id, f"Inspect {node_id}") for node_id in ids),
            edges=tuple(
                WorkflowEdge(from_node_id=left, to_node_id=right)
                for left, right in zip(ids[:-1], ids[1:], strict=True)
            ),
            required_outputs=(NodeOutputRef(node_id=ids[-1], output_slot="result"),),
        )

    fixture = DagFixture(tmp_path, scripts=[["Complete"]] * 32)
    try:
        _, publication = publish(fixture, source)
        run = start(fixture, publication.revision).run
        finished = await fixture.runtime.scheduler.run(run.workflow_run_id)
        assert finished.status is WorkflowStatus.COMPLETED
        statements = []
        fixture.handle._connection.set_trace_callback(statements.append)
        view = fixture.runtime.queries.get_run_view(run.workflow_run_id)
        fixture.handle._connection.set_trace_callback(None)
        assert len(view.nodes) == 32
        reads = [sql for sql in statements if sql.lstrip().upper().startswith(("SELECT", "WITH"))]
        assert len(reads) <= 12, reads
    finally:
        fixture.close()


@pytest.mark.asyncio
async def test_saved_legacy_replan_can_approve_new_invoking_model_node(tmp_path):
    from morrow.core.workflows.definitions import WorkflowEdge
    from test_stage7_serial_scheduler import chain_node

    fixture, base, parent = await _paused_after_first_node(tmp_path)
    try:
        prior = revision_source(base)
        source = prior.model_copy(
            update={
                "nodes": (
                    *prior.nodes,
                    chain_node(base.nodes[0].agent_definition_ref, "extra", "Check the result"),
                ),
                "edges": (*prior.edges, WorkflowEdge(from_node_id="alpha", to_node_id="extra")),
            }
        )
        coordinator = fixture.runtime.replan
        proposal = coordinator.propose(parent.workflow_run_id, source)
        assert proposal.status == "pending"
        assert coordinator.active_model is None
        fixture.journal.transact(
            lambda txn: txn._backend.executor().execute(
                "UPDATE workflow_replan_proposals SET body_json=json_remove(body_json,'$.patch.node_models') "
                "WHERE proposal_id=?",
                (proposal.proposal_id,),
            )
        )
        outcome = coordinator.decide(proposal.proposal_id, approved=True, expected_row_version=1)
        assert outcome.status == "applied"
        child = fixture.journal.workflows.get_run(WS, outcome.child_run_id)
        revision = fixture.journal.workflows.get_revision(WS, child.workflow_revision_id)
        assert (
            next(node for node in revision.nodes if node.node_id == "extra").resolved_model_ref
            == MODEL
        )
    finally:
        fixture.close()


@pytest.mark.parametrize("legacy_residue", [False, True])
def test_cancelled_before_admission_keeps_leaf_discoverable_for_settlement(
    tmp_path, monkeypatch, legacy_residue
):
    from morrow.application.workflows.consistency import WorkflowConsistencyService
    from morrow.core.domain import DurableSession, DurableTaskRun, TaskRunPurpose
    from test_stage7_serial_scheduler import start

    fixture = DagFixture(tmp_path)
    try:
        _, publication = publish(fixture, pair_source)
        run = start(fixture, publication.revision).run
        journal = fixture.journal
        node = next(
            n for n in journal.workflows.list_nodes(WS, run.workflow_run_id) if n.node_id == "gamma"
        )
        leaf = DurableTaskRun(
            workspace_id=WS,
            session_id="ses_preallocated",
            task_run_id="task_preallocated",
            purpose=TaskRunPurpose.WORKFLOW_NODE,
        )
        journal.create_workflow_leaf(
            WS, node.node_run_id, DurableSession(workspace_id=WS, session_id=leaf.session_id), leaf
        )
        assert journal.workflows.active_runs_for_leaf_session(WS, leaf.session_id) == ()
        assert journal.workflows.nodes_for_conversation_session(WS, leaf.session_id) == ()
        plan = fixture.handle.run_read(
            lambda sql: sql.execute(
                "EXPLAIN QUERY PLAN SELECT node_run_id,body_json FROM workflow_node_runs "
                "WHERE workspace_id=? AND leaf_session_id=? ORDER BY node_run_id",
                (WS, leaf.session_id),
            )
        )
        assert "workflow_node_runs_leaf_session" in str(plan)
        if legacy_residue:
            monkeypatch.setattr(fixture.runtime.finalizer, "close_unadmitted_leaf", lambda *_: None)
        fixture.runtime.finalizer.finalize_cancel(run.workflow_run_id)
        assert journal.workflows.nodes_for_conversation_session(WS, leaf.session_id) == ()
        assert journal.workflows.get_leaf_ownership(WS, node.node_run_id) == (
            leaf.session_id,
            leaf.task_run_id,
        )
        consistency = WorkflowConsistencyService(journal, WS, id_source=fixture.ids)
        report = consistency.scan()
        if legacy_residue:
            assert any(
                item.kind == "open_leaf_task" and item.task_run_id == leaf.task_run_id
                for item in report.findings
            )
            consistency.settle(command_id="cmd_settle_preallocated")
        else:
            assert not report.findings
        assert journal.get_task_run(WS, leaf.task_run_id).status is TaskRunStatus.CANCELLED
        assert not consistency.scan().findings
        assert all(
            item.severity is not DoctorSeverity.ERROR
            for item in OperationalDoctor(fixture.store).inspect(WS).issues
        )
    finally:
        fixture.close()


@pytest.mark.asyncio
async def test_admitted_leaf_lookup_rejects_corrupt_indexed_facts(tmp_path):
    fixture, revision, run = await _paused_after_first_node(tmp_path)
    try:
        journal = fixture.journal
        node = next(
            n
            for n in journal.workflows.list_nodes(WS, run.workflow_run_id)
            if n.status is WorkflowStatus.COMPLETED
        )
        session_id = node.conversation_session_id
        assert session_id is not None
        assert journal.workflows.nodes_for_conversation_session(WS, session_id) == (node,)
        mismatched = node.model_copy(update={"conversation_session_id": "ses_other"})
        for body in (mismatched.model_dump_json(), "{"):
            journal.transact(
                lambda txn, body=body: txn._backend.executor().execute(
                    "UPDATE workflow_node_runs SET body_json=? WHERE node_run_id=?",
                    (body, node.node_run_id),
                )
            )
            with pytest.raises(StorageError) as failure:
                journal.workflows.nodes_for_conversation_session(WS, session_id)
            assert failure.value.code is StorageErrorCode.NEEDS_REPAIR

        def corrupt_revision(txn):
            sql = txn._backend.executor()
            sql.execute(
                "UPDATE workflow_node_runs SET body_json=? WHERE node_run_id=?",
                (node.model_dump_json(), node.node_run_id),
            )
            sql.execute(
                "UPDATE workflow_revisions SET body_json='{' WHERE workflow_revision_id=?",
                (revision.workflow_revision_id,),
            )

        journal.transact(corrupt_revision)
        with pytest.raises(StorageError, match="revision payload") as failure:
            journal.workflows.get_leaf_ownership(WS, node.node_run_id)
        assert failure.value.code is StorageErrorCode.NEEDS_REPAIR
    finally:
        fixture.close()

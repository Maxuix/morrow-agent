"""Phase 2 Workflow remediation regressions.

Covers T2.1 (Direct continuation admission, multi-segment evidence/call_id/budget/
finalizer/queries), T2.2 (pause point columns, strict OCC, query indexes), T2.3 (node steer
HTTP mapping, pause preservation, terminal expiry + after_commit activity ID,
Direct session-reuse scoping), and T2.4 (P0-07 planning attempt counting,
parallel read-only resume + ProviderUnavailableError, structured handoff + 65-item
bounded truncation, ReplanSignal disposition + blocking review rejection exit,
_suspend_node_segment + USER_PAUSE + crash shortcut metrics).
"""

from __future__ import annotations

import asyncio
import json
import re
from types import SimpleNamespace

import pytest

from morrow.adapters.state.operational import OperationalStore
from morrow.application import execution_pause
from morrow.application.doctor import OperationalDoctor
from morrow.application.execution_pause import ExecutionPauseService
from morrow.application.workflows.integrity import inspect_workflow_controls, verify_workflow_rows
from morrow.application.workflows.leaf import WorkflowLeafHooks
from morrow.application.workflows.leaf_outputs import LeafOutputCommitter
from morrow.core.activity import ACTIVITY_ID_PATTERN
from morrow.core.agent_definitions import ToolRequirement
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.artifacts import ArtifactKind
from morrow.core.domain import (
    ArtifactReference,
    DurableSession,
    DurableTaskRun,
    TaskOutcomeEvidenceKind,
    TaskOutcomeTrigger,
    TaskRunStatus,
)
from morrow.core.models import (
    AssistantMessage,
    FunctionToolCall,
    ModelCost,
    ModelEvent,
)
from morrow.core.store import SUPPORTED_SCHEMA_VERSION, StoreOpenMode
from morrow.core.workflows.contracts import (
    CAPTURE_SCHEMA_VERSION,
    ChangeCapture,
    EvidenceBundle,
    ImplementationPatch,
    NodeOutputRef,
    OutputContract,
    ReviewReport,
    TaskContract,
    capture_artifact_id,
    render_workflow_handoff,
)
from morrow.core.workflows.contracts import (
    TestReport as WorkflowTestReport,
)
from morrow.core.workflows.contracts import (
    TestReportItem as WorkflowTestReportItem,
)
from morrow.core.workflows.definitions import (
    AgentNodeSource,
    WorkflowDefinitionSource,
)
from morrow.core.workflows.planning import (
    PlanSpec,
    PlanWorkflowRequest,
)
from morrow.core.workflows.runs import WorkflowStatus
from test_stage7_direct_adapter import (
    WS as DIRECT_WS,
)
from test_stage7_direct_adapter import (
    SliceFixture,
    only_node,
    publish_direct,
    start_direct,
)
from test_stage7_direct_adapter import (
    root as direct_root,
)
from test_stage7_serial_scheduler import (
    WS,
    DagFixture,
    agent_source,
    pair_source,
    publish,
    reader_agent,
    start,
)
from test_stage8_chat_submission import new_session
from test_stage8_core_api import (
    WRITE_CALL_SCRIPT,
    ServerFixture,
    create_session_and_task,
    publish_pipeline,
    start_run,
    wait_for_run,
    write_pair_source,
)
from test_stage8_readonly_parallel import fanout
from test_workflow_interrupt_continuation import READ_CALL_MSG
from test_workflow_pause_continue_repair import RepairFixture
from test_workflow_repeat_interruption import (
    ALPHA_SCRIPT,
    BUDGET,
    GAMMA_DRIVE1,
    GAMMA_DRIVE2,
    _start,
    _wait_status,
)
from test_workflow_task_planning import request as plan_request
from test_workflow_task_planning import spec as plan_spec

# ---------------------------------------------------------------------------
# T2.1: Direct continuation admission, finalizer, multi-segment evidence & cap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_t21_direct_interruption_resumes_into_segment_2_and_completes(tmp_path):
    """Direct workflow survives interruption, enters segment 2, completes, and rejects stale/cross-root calls."""

    fx = SliceFixture(tmp_path)
    try:
        fx.bank.scripts.extend([GAMMA_DRIVE2, [["direct second segment done"]]])
        _, rev = publish_direct(fx)
        rid = start_direct(fx, rev).run.workflow_run_id

        paused = await fx.runtime.scheduler.run(rid)
        assert paused.status is WorkflowStatus.PAUSED
        assert direct_root(fx).status is TaskRunStatus.OPEN
        node = only_node(fx, rid)
        repo = fx.journal.workflows
        # Direct nodes have no isolated leaf ownership even though SQL columns store root refs.
        assert repo.get_leaf_ownership(DIRECT_WS, node.node_run_id) is None

        fx.runtime.transitions.request_resume(rid, command_id="cmd_direct_resume")
        completed = await fx.runtime.scheduler.run(rid)
        assert completed.status is WorkflowStatus.COMPLETED
        assert direct_root(fx).status is TaskRunStatus.READY_FOR_ACCEPTANCE

        segments = repo.segments_for_node(DIRECT_WS, node.node_run_id)
        assert len(segments) == 2
        assert [seg.ordinal for seg in segments] == [1, 2]
        assert [seg.status for seg in segments] == ["interrupted", "completed"]
        seg2 = segments[1]
        assert seg2.turn_id is not None and seg2.turn_id != segments[0].turn_id

        # Root TaskOutcome evidence must reference the completing segment-2 Turn and marker transition.
        outcomes = fx.journal.list_task_outcomes(DIRECT_WS, completed.root_task_run_id)
        snapshot = [item for item in outcomes if item.trigger is TaskOutcomeTrigger.SNAPSHOT][-1]
        turn_refs = {
            ref.reference_id
            for ref in snapshot.evidence_refs
            if ref.kind is TaskOutcomeEvidenceKind.TURN
        }
        assert seg2.turn_id in turn_refs
        transitions = fx.journal.list_task_transitions(DIRECT_WS, completed.root_task_run_id)
        assert transitions[-1].turn_id == seg2.turn_id
        assert transitions[-1].to_status is TaskRunStatus.READY_FOR_ACCEPTANCE

        # Same-command replay returns the existing segment 2 without creating a 3rd segment.
        pause_service = ExecutionPauseService(
            fx.journal, workspace_id=DIRECT_WS, clock=fx.journal.now
        )
        replayed_seg, _, _, replayed = pause_service.accept_continuation(
            command_id="cmd_direct_resume",
            workflow_run_id=rid,
            node_run_id=node.node_run_id,
            leaf_session_id=seg2.leaf_session_id,
            leaf_task_run_id=seg2.leaf_task_run_id,
            agent_run_id=seg2.agent_run_id,
            turn_id=seg2.turn_id,
        )
        assert replayed is True
        assert replayed_seg.segment_id == seg2.segment_id
        assert len(repo.segments_for_node(DIRECT_WS, node.node_run_id)) == 2
        assert fx.handle.run_read(verify_workflow_rows) == (True, ())
    finally:
        fx.close()


@pytest.mark.asyncio
async def test_t21_direct_continuation_rejects_cross_session_swapped_root_and_stale(tmp_path):
    """Direct continuation strictly enforces root ownership, session/task match, generation, and version."""

    fx = SliceFixture(tmp_path)
    try:
        fx.bank.scripts.append(GAMMA_DRIVE2)
        _, rev = publish_direct(fx)
        rid = start_direct(fx, rev).run.workflow_run_id
        paused = await fx.runtime.scheduler.run(rid)
        assert paused.status is WorkflowStatus.PAUSED
        node = only_node(fx, rid)
        root_task = direct_root(fx)
        pause_service = ExecutionPauseService(
            fx.journal, workspace_id=DIRECT_WS, clock=fx.journal.now
        )

        # Wrong session rejected.
        with pytest.raises(ApplicationError) as err:
            pause_service.accept_continuation(
                command_id="cmd_wrong_session",
                workflow_run_id=rid,
                node_run_id=node.node_run_id,
                leaf_session_id="ses_other",
                leaf_task_run_id=root_task.task_run_id,
                agent_run_id="arun_bad_1",
            )
        assert err.value.code is ApplicationErrorCode.INVALID

        # Wrong task rejected.
        with pytest.raises(ApplicationError) as err:
            pause_service.accept_continuation(
                command_id="cmd_wrong_task",
                workflow_run_id=rid,
                node_run_id=node.node_run_id,
                leaf_session_id=root_task.session_id,
                leaf_task_run_id="task_other",
                agent_run_id="arun_bad_2",
            )
        assert err.value.code is ApplicationErrorCode.INVALID

        # Stale control generation rejected.
        with pytest.raises(ApplicationError) as err:
            pause_service.accept_continuation(
                command_id="cmd_stale_gen",
                workflow_run_id=rid,
                node_run_id=node.node_run_id,
                leaf_session_id=root_task.session_id,
                leaf_task_run_id=root_task.task_run_id,
                agent_run_id="arun_bad_3",
                expected_control_generation=999,
            )
        assert err.value.code is ApplicationErrorCode.STALE

        # Stale run row_version rejected.
        with pytest.raises(ApplicationError) as err:
            pause_service.accept_continuation(
                command_id="cmd_stale_ver",
                workflow_run_id=rid,
                node_run_id=node.node_run_id,
                leaf_session_id=root_task.session_id,
                leaf_task_run_id=root_task.task_run_id,
                agent_run_id="arun_bad_4",
                expected_run_row_version=999,
            )
        assert err.value.code is ApplicationErrorCode.STALE

        # Stale command_id after resume command is bound rejected.
        fx.runtime.transitions.request_resume(rid, command_id="cmd_real_resume")
        with pytest.raises(ApplicationError) as err:
            pause_service.accept_continuation(
                command_id="cmd_expired_old",
                workflow_run_id=rid,
                node_run_id=node.node_run_id,
                leaf_session_id=root_task.session_id,
                leaf_task_run_id=root_task.task_run_id,
                agent_run_id="arun_bad_5",
            )
        assert err.value.code is ApplicationErrorCode.STALE
        assert len(fx.journal.workflows.segments_for_node(DIRECT_WS, node.node_run_id)) == 1
    finally:
        fx.close()


@pytest.mark.asyncio
async def test_t21_parallel_resume_enforces_lineage_cap_4_and_readonly_permissions(tmp_path):
    """Two parallel read-only siblings competing under total cap 4 never exceed 4 and keep read_only=True."""

    fx = ServerFixture(tmp_path)
    loop = asyncio.get_running_loop()
    parked = asyncio.Event()
    count = 0
    resumed_calls = 0
    second = asyncio.Event()
    admitted = set()

    def gate_first(index):
        provider = fx.bank.providers[index - 1]
        original = provider.stream

        async def stream(*args, **kwargs):
            nonlocal count
            count += 1
            if count == 2:
                loop.call_soon_threadsafe(parked.set)
            await asyncio.Event().wait()
            async for event in original(*args, **kwargs):
                yield event

        provider.stream = stream

    def gate_second(index):
        provider = fx.bank.providers[index - 1]
        original = provider.stream

        async def stream(*args, **kwargs):
            nonlocal resumed_calls
            resumed_calls += 1
            admitted.add(index)
            if len(admitted) >= 2:
                second.set()
            await second.wait()
            async for event in original(*args, **kwargs):
                yield event

        provider.stream = stream

    try:
        (fx.workspace_dir / "notes.txt").write_text("offline")
        rev = await publish_pipeline(
            fx, agent=reader_agent(), make_source=fanout, count=2, concurrency=2, cap=4
        )
        ids = await create_session_and_task(fx.client)
        await fx.on_core(lambda: setattr(fx.bank, "on_create", gate_first))
        response = await start_run(fx.client, rev.workflow_revision_id, *ids)
        rid = response.json()["result"]["run"]["workflow_run_id"]
        await asyncio.wait_for(parked.wait(), 10)
        assert (
            await fx.client.post(f"/v1/workflow-runs/{rid}/pause", {"command_id": "cmd_pause"})
        ).status == 200
        await wait_for_run(fx.client, rid, "paused")

        def arm():
            paid_read = ModelEvent(
                kind="completed",
                finish_reason="tool_calls",
                message=READ_CALL_MSG,
                cost=ModelCost(
                    availability="available", amount_minor=3, currency="USD", source="fixture"
                ),
            )
            fx.bank.scripts.extend([[paid_read, ["done"]], [paid_read, ["done"]]])
            fx.bank.on_create = gate_second

        await fx.on_core(arm)
        assert (
            await fx.client.post(f"/v1/workflow-runs/{rid}/resume", {"command_id": "cmd_resume"})
        ).status == 200
        await wait_for_run(fx.client, rid, "failed", "completed", "blocked")

        def observe():
            j, ws = fx.host.context.journal, fx.workspace_id
            requests = j.count_lineage_agent_requests(ws, rid)
            segments = [
                j.workflows.segments_for_node(ws, n.node_run_id)
                for n in j.workflows.list_nodes(ws, rid)
                if n.parallel_read_digest
            ]
            assert requests == count + resumed_calls == 4
            for history in segments:
                assert len(history) == 2
                assert all(
                    j.get_permission_snapshot_for_run(ws, s.agent_run_id).workspace_read_only
                    for s in history
                )
                (request,) = j.list_model_requests(ws, history[-1].agent_run_id)
                assert request.cost.amount_minor == 3

        await fx.on_core(observe)
    finally:
        fx.close()


@pytest.mark.asyncio
async def test_t21_run_view_shows_live_approval_on_continuation(tmp_path):
    fx = ServerFixture(tmp_path, scripts=[GAMMA_DRIVE2, WRITE_CALL_SCRIPT, ["done"]])
    try:
        agent = agent_source(
            access_mode_ceiling="write",
            tool_requirements=(
                ToolRequirement(name="update_configuration", requirement="required"),
            ),
        )
        revision = await publish_pipeline(fx, agent=agent, make_source=write_pair_source)
        ids = await create_session_and_task(fx.client)
        started = await start_run(fx.client, revision.workflow_revision_id, *ids)
        assert started.status == 200, started.body
        run_id = started.json()["result"]["run"]["workflow_run_id"]
        path = f"/v1/workflow-runs/{run_id}"
        await wait_for_run(fx.client, run_id, "paused")
        assert (await fx.client.post(path + "/resume", {"command_id": "cmd_resume"})).status == 200

        for _ in range(4000):
            view = (await fx.client.get(path)).json()["view"]
            gamma = next(node for node in view["nodes"] if node["node"]["node_id"] == "gamma")
            if gamma["approval_pending"]:
                break
            await asyncio.sleep(0)
        else:
            pytest.fail("approval on the continued segment was not projected")

        assert gamma["agent_generation_request_count"] == 2
        approvals = (await fx.client.get("/v1/approvals")).json()["approvals"]
        (approval,) = approvals
        assert approval["agent_run_id"] != gamma["node"]["agent_run_id"]
        directory = f"/v1/workspaces/{fx.workspace_id}/sessions?search={ids[0]}"
        (directory_item,) = (await fx.client.get(directory)).json()["sessions"]
        assert directory_item["execution_status"] == "awaiting_approval"
        denied = await fx.client.post(
            f"/v1/approvals/{approval['approval_id']}/resolve",
            {"command_id": "cmd_deny_continuation", "decision": "deny"},
        )
        assert denied.status == 200, denied.body
        view = await wait_for_run(fx.client, run_id, "completed")
        assert not any(node["approval_pending"] for node in view["nodes"])
    finally:
        fx.close()


@pytest.mark.asyncio
async def test_t21_multi_segment_evidence_and_duplicate_call_id_attribution(tmp_path, monkeypatch):
    """Two segments with 3 tool executions aggregate completely; duplicate call_id resolves to current segment."""

    def read_call(key):
        call = READ_CALL_MSG.tool_calls[0].model_copy(update={"id": key})
        return READ_CALL_MSG.model_copy(update={"tool_calls": (call,)})

    shared_call_id = READ_CALL_MSG.tool_calls[0].id
    second = [read_call(shared_call_id), read_call("call_third"), ["gamma done"]]
    fx = ServerFixture(tmp_path, scripts=[GAMMA_DRIVE1, second, ALPHA_SCRIPT])
    try:
        rid = await _start(fx, budget=BUDGET)
        await _wait_status(fx, rid, "paused")
        reply = await fx.client.post(
            f"/v1/workflow-runs/{rid}/resume", {"command_id": "cmd_resume"}
        )
        assert reply.status == 200
        await _wait_status(fx, rid, "completed")

        def inspect():
            j, ws = fx.host.context.journal, fx.workspace_id
            node = next(n for n in j.workflows.list_nodes(ws, rid) if n.node_id == "gamma")
            segments = j.workflows.segments_for_node(ws, node.node_run_id)
            assert len(segments) == 2
            hook = SimpleNamespace(journal=j, workspace_id=ws, context=node)
            visible = LeafOutputCommitter._node_executions(hook)
            assert len(visible) == 3

            # The runtime normalizes Provider call IDs. Use a historical
            # ledger shape with the same submission call ID on both AgentRuns.
            first, second = (
                next(item for item in visible if item.agent_run_id == segment.agent_run_id)
                for segment in segments
            )
            assert first.tool_execution_id != second.tool_execution_id
            list_executions = j.list_executions

            def historical_executions(workspace_id, *, agent_run_id):
                return tuple(
                    item.model_copy(
                        update={"call_id": shared_call_id, "tool_name": "submit_node_result"}
                    )
                    if item.tool_execution_id in {first.tool_execution_id, second.tool_execution_id}
                    else item
                    for item in list_executions(workspace_id, agent_run_id=agent_run_id)
                )

            monkeypatch.setattr(j, "list_executions", historical_executions)
            hook = WorkflowLeafHooks(
                j,
                workspace_id=ws,
                context=SimpleNamespace(workflow_run_id=rid, node_run_id=node.node_run_id),
                artifacts=fx.host.context.runtime.finalizer.artifacts,
                transitions=fx.host.context.runtime.transitions,
                id_source=fx.host.context.application.id_source,
                clock=j.now,
            )
            assert (
                hook.output_committer._submission_execution_id(
                    shared_call_id, agent_run_id="arun_outside_node"
                )
                is None
            )
            for execution in (first, second):
                assert (
                    hook.output_committer._submission_execution_id(
                        shared_call_id, agent_run_id=execution.agent_run_id
                    )
                    == execution.tool_execution_id
                )

        await fx.on_core(inspect)
    finally:
        fx.close()


# ---------------------------------------------------------------------------
# T2.2: Pause point columns, strict OCC, and query indexes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_segment_cannot_be_reconstructed_on_resume(tmp_path):
    repair = RepairFixture(tmp_path, nodes=("one",))
    fx, ws = repair.fx, repair.fx.workspace_id
    try:
        sid, path = await repair.plan()
        view = await repair.view(path)
        draft = view["draft"]["draft"]
        source = draft["source"]
        source["nodes"][0]["output_contracts"][0]["kind"] = "EvidenceBundle"
        edited = await fx.client.post(
            path + "/task-plan/edit",
            {
                "binding_id": view["binding"]["planning_binding_id"],
                "expected_version": draft["row_version"],
                "command_id": "cmd_legacy_evidence_plan",
                "source": source,
            },
        )
        assert edited.status == 200, edited.body
        run_id = await repair.start(sid, path)
        await repair.wait_entered()
        assert (await repair.pause(sid, path)).status == 200
        await repair.release_gate()
        await repair.wait_status(path, "paused")

        def remove_segment():
            journal = fx.host.context.journal
            repo = journal.workflows
            (node,) = repo.list_nodes(ws, run_id)
            (first,) = repo.segments_for_node(ws, node.node_run_id)
            point = repo.execution_pause.latest_pause_point(
                ws, owner="workflow_run", owner_id=run_id
            )

            def work(txn):
                sql = txn._backend.executor()
                sql.execute(
                    "UPDATE workflow_pause_points SET segment_id=NULL, reason='provider_failure', "
                    "body_json=? WHERE pause_point_id=?",
                    (
                        point.model_copy(
                            update={
                                "segment_id": None,
                                "fact": point.fact.model_copy(
                                    update={"reason": "provider_failure"}
                                ),
                            }
                        ).model_dump_json(),
                        point.pause_point_id,
                    ),
                )
                sql.execute(
                    "DELETE FROM workflow_node_segments WHERE segment_id=?", (first.segment_id,)
                )

            journal.transact(work)
            return first

        original = await fx.on_core(remove_segment)

        def verify():
            journal = fx.host.context.journal
            with pytest.raises(ApplicationError) as error:
                journal.transact(
                    lambda txn: execution_pause.accept_continuation_in_txn(
                        txn,
                        workspace_id=ws,
                        command_id="cmd_resume_missing",
                        workflow_run_id=run_id,
                        node_run_id=original.node_run_id,
                        leaf_session_id=original.leaf_session_id,
                        leaf_task_run_id=original.leaf_task_run_id,
                        agent_run_id="arun_next",
                        clock=journal.now,
                    )
                )
            assert error.value.code == ApplicationErrorCode.NEEDS_RECOVERY
            assert not journal.workflows.segments_for_node(ws, original.node_run_id)

        await fx.on_core(verify)
    finally:
        repair.close()


@pytest.mark.asyncio
async def test_t22_mid_node_pause_zero_doctor_errors_and_strict_occ(tmp_path):
    """Mid-node pause keeps pause-point SQL columns synced (0 Doctor ERRORs) and rejects stale/tampered saves."""

    repair = RepairFixture(tmp_path)
    fx = repair.fx
    ws = fx.workspace_id
    try:
        sid, root = await repair.plan()
        run_id = await repair.start(sid, root)
        await repair.wait_entered()
        assert (await repair.pause(sid, root)).status == 200
        await repair.release_gate()
        await repair.wait_status(root, "paused")

        def verify():
            journal = fx.host.context.journal
            backend = journal._backend
            invalid = backend.session.run_read(inspect_workflow_controls)
            assert invalid == {}
            doctor = OperationalDoctor(OperationalStore(fx.app.data_root.root)).inspect(ws)
            assert not any(issue.severity.value == "error" for issue in doctor.issues), (
                doctor.issues
            )

            point = journal.workflows.execution_pause.latest_pause_point(
                ws, owner="workflow_run", owner_id=run_id
            )
            assert point is not None
            assert point.node_run_id is not None and point.segment_id is not None
            # Rejects missing row_version increment.
            with pytest.raises(ValueError, match="revision conflict"):
                journal.workflows.execution_pause.save_pause_point(
                    point.model_copy(update={"updated_at": journal.now()}),
                    expected_row_version=point.row_version,
                )
            # Rejects wrong expected_row_version.
            with pytest.raises(ValueError, match="revision conflict"):
                journal.workflows.execution_pause.save_pause_point(
                    point.model_copy(update={"row_version": point.row_version + 1}),
                    expected_row_version=point.row_version + 5,
                )
            # Rejects mutating immutable fields.
            with pytest.raises(ValueError, match="immutable"):
                journal.workflows.execution_pause.save_pause_point(
                    point.model_copy(
                        update={
                            "row_version": point.row_version + 1,
                            "fact": point.fact.model_copy(update={"command_id": "cmd_tampered"}),
                        }
                    ),
                    expected_row_version=point.row_version,
                )

        await fx.on_core(verify)
        await repair.cancel(run_id)
    finally:
        repair.close()


def test_t22_current_workflow_indexes(tmp_path):
    clean_store = OperationalStore(tmp_path)
    clean_store.initialize().close()
    with clean_store.open(StoreOpenMode.READ_WRITE) as session:
        assert session.schema_version == SUPPORTED_SCHEMA_VERSION
        plans = {
            "leaf_session": session.run_read(
                lambda x: x.execute(
                    "EXPLAIN QUERY PLAN SELECT node_run_id FROM workflow_node_runs "
                    "WHERE workspace_id='ws' AND leaf_session_id='ses'"
                )
            ),
            "planning_draft": session.run_read(
                lambda x: x.execute(
                    "EXPLAIN QUERY PLAN SELECT planning_binding_id FROM workflow_planning_bindings "
                    "WHERE workspace_id='ws' AND current_draft_id='wdraft_1'"
                )
            ),
            "runs_parent": session.run_read(
                lambda x: x.execute(
                    "EXPLAIN QUERY PLAN SELECT workflow_run_id FROM workflow_runs "
                    "WHERE workspace_id='ws' AND parent_run_id='wrun_1'"
                )
            ),
            "segments_agent": session.run_read(
                lambda x: x.execute(
                    "EXPLAIN QUERY PLAN SELECT segment_id FROM workflow_node_segments "
                    "WHERE workspace_id='ws' AND agent_run_id='arun_1'"
                )
            ),
        }
        assert "workflow_node_runs_leaf_session" in str(plans["leaf_session"])
        assert "workflow_planning_bindings_draft" in str(plans["planning_draft"])
        assert "workflow_runs_parent" in str(plans["runs_parent"])
        assert "workflow_node_segments_agent_run" in str(plans["segments_agent"])


# ---------------------------------------------------------------------------
# T2.3: Node steer HTTP mapping, pause retention, terminal expiry, Direct scope
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_t23_node_steer_http_errors_pause_retention_expiry_and_scoping(tmp_path):
    """Blank steer -> 400 JSON; conflict -> 409; pause keeps pending steer; terminal expires it with valid activity_id."""

    repair = RepairFixture(tmp_path)
    fx = repair.fx
    ws = fx.workspace_id
    try:
        sid, root = await repair.plan()
        run_id = await repair.start(sid, root)
        await repair.wait_entered()
        node = await fx.on_core(lambda: fx.host.context.journal.workflows.list_nodes(ws, run_id)[0])
        node_id = node.node_run_id

        # Blank whitespace text must return 400 JSON (not 500 AttributeError).
        blank = await fx.client.post(
            root + "/task-plan/node-steer",
            {
                "command_id": "cmd_spaces",
                "session_id": sid,
                "workflow_run_id": run_id,
                "node_run_id": node_id,
                "text": "   ",
            },
        )
        assert blank.status == 400
        assert blank.json()["error"]["code"] == "invalid"

        # Accept one steer, then reuse same command_id with different text -> 409 CONFLICT.
        ok = await fx.client.post(
            root + "/task-plan/node-steer",
            {
                "command_id": "cmd_steer_keep",
                "session_id": sid,
                "workflow_run_id": run_id,
                "node_run_id": node_id,
                "text": "保留到续跑时消费",
            },
        )
        assert ok.status == 200
        conflict = await fx.client.post(
            root + "/task-plan/node-steer",
            {
                "command_id": "cmd_steer_keep",
                "session_id": sid,
                "workflow_run_id": run_id,
                "node_run_id": node_id,
                "text": "不同文本冲突",
            },
        )
        assert conflict.status == 409

        # Pause the node: pending steer MUST NOT be prematurely expired!
        assert (await repair.pause(sid, root)).status == 200
        await repair.release_gate()
        await repair.wait_status(root, "paused")

        def check_retained_and_scoping():
            j = fx.host.context.journal
            n = j.workflows.get_node(ws, node_id)
            run = j.workflows.get_run(ws, run_id)
            pending = j.peek_pending_node_steer(
                ws,
                n.conversation_session_id,
                workflow_run_id=run_id,
                node_run_id=node_id,
                graph_revision_id=run.workflow_revision_id,
            )
            assert pending is not None and pending["status"] == "pending"
            # Direct/session reuse guard: different run/node/revision sees None.
            assert (
                j.peek_pending_node_steer(
                    ws,
                    n.conversation_session_id,
                    workflow_run_id="wrun_other",
                    node_run_id=node_id,
                    graph_revision_id=run.workflow_revision_id,
                )
                is None
            )
            assert (
                j.peek_pending_node_steer(
                    ws,
                    n.conversation_session_id,
                    workflow_run_id=run_id,
                    node_run_id="nrun_other",
                    graph_revision_id=run.workflow_revision_id,
                )
                is None
            )

        await fx.on_core(check_retained_and_scoping)

        # Cancel run -> node reaches terminal state -> pending steer expires atomically in txn.
        await repair.cancel(run_id)

        def check_expired_and_activity():
            j = fx.host.context.journal
            n = j.workflows.get_node(ws, node_id)
            entry = j.get_node_steer(ws, n.conversation_session_id, "cmd_steer_keep")
            assert entry is not None and entry["status"] == "expired"
            # Direct call to expire_node_steers returns int (no tuple.rowcount AttributeError).
            assert j.expire_node_steers(ws, n.conversation_session_id) == 0

        await fx.on_core(check_expired_and_activity)
        # Verify steer_expired activity ID matches ACTIVITY_ID_PATTERN (no ISO punctuation).
        snap = (
            await fx.client.get(f"/v1/workspaces/{ws}/sessions/{sid}/snapshot?activity_schema=1")
        ).json()
        expired_acts = [
            item
            for item in snap.get("activities", [])
            if item.get("payload", {}).get("receipt") == "expired"
        ]
        for act in expired_acts:
            assert re.match(ACTIVITY_ID_PATTERN, act["activity_id"]), act["activity_id"]
    finally:
        repair.close()


# ---------------------------------------------------------------------------
# T2.4: P0-07 planning counts, handoff renderer, 65-item truncation, signals
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_t24_planning_two_graph_validation_failures_then_success(tmp_path, monkeypatch):
    fx = ServerFixture(tmp_path, scripts=[[[json.dumps(plan_spec("work"))]]] * 3)
    try:
        sid, root = await new_session(fx)

        def fail_first_two_validations():
            service = fx.host.context.chat.planning
            validate = service.drafts.validate
            attempts = 0

            def fail_twice(source):
                nonlocal attempts
                attempts += 1
                if attempts <= 2:
                    return SimpleNamespace(candidate=None), ()
                return validate(source)

            monkeypatch.setattr(service.drafts, "validate", fail_twice)

        await fx.on_core(fail_first_two_validations)
        generated = await fx.client.post(root + "/task-plan", plan_request(sid))
        assert generated.status == 200, generated.body
        assert generated.json()["status"] == "succeeded"

        def verify():
            service = fx.host.context.chat.planning
            identity = generated.json()["planning_operation_id"]
            model_rows = service.repo.outcomes(fx.workspace_id, identity, layer="model_request")
            validations = service.repo.outcomes(
                fx.workspace_id, identity, layer="candidate_validation"
            )
            assert [(row[1], row[2]) for row in model_rows] == [(1, 1), (2, 2), (3, 3)]
            assert [row[1:4] for row in validations] == [
                (1, 1, "invalid"),
                (2, 2, "invalid"),
                (3, 3, "valid"),
            ]

        await fx.on_core(verify)
    finally:
        fx.close()


@pytest.mark.asyncio
async def test_t24_planning_attempt_ledger_single_success_and_exhaustion(tmp_path, monkeypatch):
    """P0-07: single success records attempt=1 on both layers; validation exhausts at 3."""

    fx = ServerFixture(tmp_path, scripts=[[[json.dumps(plan_spec("work"))]]])
    try:
        sid, root = await new_session(fx)
        assert (await fx.client.post(root + "/task-plan", plan_request(sid))).status == 200

        def check_single_success():
            rows = fx.host.context.journal._backend.read_all(
                "SELECT layer, attempt, request_sequence FROM workflow_planning_request_outcomes "
                "WHERE layer IN ('model_request', 'candidate_validation') ORDER BY layer",
                (),
            )
            assert rows == (("candidate_validation", 1, 1), ("model_request", 1, 1))

        await fx.on_core(check_single_success)

        # Second session: 3 validation refusals must advance 0->1->2->3.
        sid2, _ = await new_session(fx, "cmd_second_session")

        def check_exhaustion():
            svc = fx.host.context.chat.planning
            prepared = svc.begin(
                PlanWorkflowRequest.model_validate(plan_request(sid2, command_id="cmd_plan_second"))
            )
            oid = prepared.operation.planning_operation_id
            monkeypatch.setattr(
                svc.drafts, "validate", lambda _: (SimpleNamespace(candidate=None), ())
            )
            seen_attempts = []
            for sequence in range(1, 4):
                attempt, _ = svc.generation._attempt_progress(oid)
                seen_attempts.append(attempt)
                svc.request_started(oid, attempt, prepared.context.model, sid2, sequence)
                svc.request_settled(oid, attempt, sequence, None, None, "succeeded")
                assert svc.complete(prepared, PlanSpec.model_validate(plan_spec("work"))) == (
                    "invalid_graph",
                )
            assert seen_attempts == [0, 1, 2]
            next_attempt, _ = svc.generation._attempt_progress(oid)
            assert next_attempt == 3
            rows = svc.repo.outcomes(fx.workspace_id, oid, layer="candidate_validation")
            assert [row[1] for row in rows] == [1, 2, 3]

        await fx.host.execute_command(check_exhaustion)
    finally:
        fx.close()


def test_t24_structured_handoff_renderer_preserves_fields_and_budget():
    """Structured handoff renderer keeps multiple test items, patch paths/refs, review changes, and artifact pointer."""

    patch = ImplementationPatch(
        changed_paths=("src/a.py", "src/b.py"),
        change_refs=("art_chg_1", "art_chg_2"),
        content_complete=False,
        rationale="Refactored scheduler",
        omission_reason="change_refs_truncated:3_omitted",
    )
    rendered_patch = render_workflow_handoff(
        patch, artifact_id="art_patch_0", source_node_id="coder", output_slot="patch"
    )
    assert "art_patch_0" in rendered_patch
    assert "src/a.py" in rendered_patch and "src/b.py" in rendered_patch
    assert "art_chg_1" in rendered_patch and "art_chg_2" in rendered_patch
    assert "change_refs_truncated:3_omitted" in rendered_patch

    report = WorkflowTestReport(
        items=(
            WorkflowTestReportItem(
                validator_kind="pytest",
                scope="tests/a.py",
                status="passed",
                exit_code=0,
                evidence_summary="12 passed",
                output_ref="art_out_1",
                content_complete=True,
                tool_execution_id="tex_1",
            ),
            WorkflowTestReportItem(
                validator_kind="ruff",
                scope="src/",
                status="failed",
                exit_code=1,
                evidence_summary="2 lint errors",
                output_ref="art_out_2",
                content_complete=True,
                tool_execution_id="tex_2",
            ),
        ),
        content_complete=True,
    )
    rendered_report = render_workflow_handoff(
        report, artifact_id="art_test_0", source_node_id="tester", output_slot="tests"
    )
    assert "12 passed" in rendered_report and "2 lint errors" in rendered_report
    assert "art_out_2" in rendered_report and "art_test_0" in rendered_report

    review = ReviewReport(
        verdict="request_changes",
        severity="blocking",
        findings=("Missing edge check",),
        required_changes=("Handle empty input",),
        evidence_refs=("tex_1",),
    )
    rendered_review = render_workflow_handoff(
        review, artifact_id="art_rev_0", source_node_id="reviewer", output_slot="audit_verdict"
    )
    assert "Handle empty input" in rendered_review and "Missing edge check" in rendered_review
    assert "art_rev_0" in rendered_review

    # Hard budget enforcement keeps trailer pointing back to original artifact.
    bounded = render_workflow_handoff(
        EvidenceBundle(findings=tuple(f"finding {i} " + ("x" * 200) for i in range(20))),
        artifact_id="art_big_0",
        source_node_id="explorer",
        output_slot="evidence",
        max_chars=500,
    )
    assert len(bounded) <= 500
    assert "art_big_0" in bounded


def test_t24_leaf_truncates_65_change_refs_and_65_test_items_with_omission_metadata(tmp_path):
    """Leaf aggregation bounds >64 change_refs and >64 TestReport items cleanly instead of crashing."""

    fx = DagFixture(tmp_path)
    try:
        now = fx.journal.now()
        fx.journal.create_session(
            DurableSession(session_id="ses_trunc", workspace_id=WS, created_at=now, updated_at=now),
            task=DurableTaskRun(
                task_run_id="task_trunc",
                session_id="ses_trunc",
                workspace_id=WS,
                created_at=now,
                updated_at=now,
            ),
        )
        # Publish 65 distinct ChangeCapture artifacts and 65 TestReport artifacts.
        change_execs = []
        test_execs = []
        for i in range(65):
            tex_id = f"tex_chg_{i}"
            path = f"src/file_{i}.py"
            art_id = capture_artifact_id(
                tex_id, "change_capture", CAPTURE_SCHEMA_VERSION, path=path
            )
            cap = ChangeCapture(
                path=path,
                operation="write",
                status="applied",
                content_complete=True,
            )
            fx.artifacts.publish_bytes(
                cap.model_dump_json().encode(),
                kind=ArtifactKind.DIFF,
                session_id="ses_trunc",
                task_run_id="task_trunc",
                artifact_id=art_id,
            )
            change_execs.append(
                SimpleNamespace(
                    tool_execution_id=tex_id,
                    facts=None,
                    intent=SimpleNamespace(file_evidence=()),
                    artifact_refs=(ArtifactReference(artifact_id=art_id, role="change_capture"),),
                )
            )
            t_art_id = f"art_val_{i}"
            tr = WorkflowTestReport(
                items=(
                    WorkflowTestReportItem(
                        validator_kind="pytest",
                        scope=f"tests/t_{i}.py",
                        status="passed",
                        exit_code=0,
                        evidence_summary=f"ok {i}",
                        content_complete=True,
                        tool_execution_id=f"tex_val_{i}",
                    ),
                ),
                content_complete=True,
            )
            fx.artifacts.publish_bytes(
                tr.model_dump_json().encode(),
                kind=ArtifactKind.TEST_REPORT,
                session_id="ses_trunc",
                task_run_id="task_trunc",
                artifact_id=t_art_id,
            )
            test_execs.append(
                SimpleNamespace(
                    artifact_refs=(
                        ArtifactReference(artifact_id=t_art_id, role="validation_report"),
                    )
                )
            )

        hook = WorkflowLeafHooks(
            fx.journal,
            workspace_id=WS,
            context=SimpleNamespace(
                workflow_run_id="wrun_1",
                node_run_id="nrun_1",
                leaf_session_id="ses_trunc",
            ),
            artifacts=fx.artifacts,
            transitions=fx.runtime.transitions,
            id_source=fx.ids,
            clock=fx.journal.now,
        )
        patch = hook.output_committer._implementation_patch(change_execs)
        assert len(patch.change_refs) == 64
        assert len(patch.changed_paths) == 65
        assert patch.content_complete is False
        assert patch.omission_reason and "change_refs_truncated:1_omitted" in patch.omission_reason

        agg_report = hook.output_committer._aggregate_test_report(test_execs)
        assert len(agg_report.items) == 64
        assert agg_report.content_complete is False
        assert (
            agg_report.omission_reason
            and "test_report_items_truncated:1_omitted" in agg_report.omission_reason
        )
    finally:
        fx.close()


@pytest.mark.asyncio
async def test_t24_unbound_replan_signal_resumes_with_auditable_disposition(tmp_path):
    """Non-chat ReplanSignal pauses with node_boundary, then resume disposes it auditable by Doctor and completes."""

    submission = AssistantMessage(
        tool_calls=(
            FunctionToolCall(
                id="call_replan",
                name="submit_node_result",
                arguments=json.dumps(
                    {
                        "schema_version": 2,
                        "outputs": {},
                        "replan": {
                            "schema_version": 2,
                            "reason": "new_evidence",
                            "evidence_refs": [{"kind": "submitted_slot", "slot": "result"}],
                            "affected_facts": [
                                {
                                    "node_id": "alpha",
                                    "summary": "Adjust alpha",
                                    "impact": "invalidate",
                                }
                            ],
                        },
                    }
                ),
            ),
        )
    )
    fx = DagFixture(tmp_path)
    try:
        fx.bank.scripts.extend([[submission, "gamma finished"], ["alpha finished"]])
        _, pub = publish(fx, pair_source)
        run = start(fx, pub.revision).run
        paused = await fx.runtime.scheduler.run(run.workflow_run_id)
        assert paused.status is WorkflowStatus.PAUSED
        point = fx.journal.workflows.execution_pause.latest_pause_point(
            WS, owner="workflow_run", owner_id=run.workflow_run_id
        )
        assert point is not None
        assert point.fact.reason == "node_boundary"
        assert point.fact.command_id.startswith("auto_pause_sig_")

        # Resume without replanning -> disposes pending signal auditable by Doctor, finishes alpha.
        fx.runtime.transitions.request_resume(run.workflow_run_id, command_id="cmd_resume_bypass")
        completed = await fx.runtime.scheduler.run(run.workflow_run_id)
        assert completed.status is WorkflowStatus.COMPLETED
        signals = fx.journal.workflows.list_replan_signals(WS, run.workflow_run_id)
        assert len(signals) == 1
        assert signals[0].disposition is not None
        assert signals[0].disposition.status == "dismissed"
        assert signals[0].disposition.command_id == "cmd_resume_bypass"
        assert (
            fx.journal.workflows.list_replan_signals(WS, run.workflow_run_id, pending_only=True)
            == ()
        )
        # consumed_by stays NULL and full Doctor/integrity checks pass cleanly.
        consumed = fx.journal._backend.read_one(
            "SELECT consumed_by FROM workflow_replan_signals WHERE signal_id=?",
            (signals[0].signal_id,),
        )
        assert consumed == (None,)
        assert fx.handle.run_read(verify_workflow_rows) == (True, ())
        report = OperationalDoctor(fx.store).inspect(WS)
        assert not any(issue.severity.value == "error" for issue in report.issues), report.issues
    finally:
        fx.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "verdict, user_cancel", [("block", False), ("block", True), ("approve", True)]
)
async def test_t24_blocking_review_custom_slot_and_reject_finishes_needs_revision(
    tmp_path, monkeypatch, verdict, user_cancel
):
    """Blocking ReviewReport on non-'review' slot resolves dynamically; dismissing avoids loop and preserves needs_revision."""

    fx = DagFixture(tmp_path)
    try:

        def custom_review_source(agent_ref):
            return WorkflowDefinitionSource(
                workflow_definition_id="pipeline",
                name="Custom review slot flow",
                nodes=(
                    AgentNodeSource(
                        node_id="auditor",
                        agent_definition_ref=agent_ref,
                        task_contract=TaskContract(objective="Audit work"),
                        output_contracts=(
                            OutputContract(
                                slot="audit_verdict",
                                kind="ReviewReport",
                                required_for_node_completion=True,
                            ),
                        ),
                        access_mode="read",
                    ),
                ),
                edges=(),
                required_outputs=(NodeOutputRef(node_id="auditor", output_slot="audit_verdict"),),
            )

        review_call = AssistantMessage(
            tool_calls=(
                FunctionToolCall(
                    id="call_audit",
                    name="submit_node_result",
                    arguments=json.dumps(
                        {
                            "schema_version": 2,
                            "outputs": {
                                "audit_verdict": {
                                    "verdict": verdict,
                                    "severity": "blocking" if verdict == "block" else "info",
                                    "findings": ["Critical bug"] if verdict == "block" else [],
                                    "required_changes": ["Fix bug"] if verdict == "block" else [],
                                }
                            },
                        }
                    ),
                ),
            )
        )
        fx.bank.scripts.append([review_call, "audit complete"])
        _, pub = publish(fx, custom_review_source)
        run = start(fx, pub.revision).run
        # Pretend this run has a planning binding so _pause_for_blocking_review activates.
        fx.runtime.replan.planning = SimpleNamespace()
        fx.runtime.replan.planning_binding = lambda _r: SimpleNamespace(
            planning_binding_id="wplan_fake", session_id="ses_root"
        )
        # Skip _begin_fact_plan since we only test the scheduler's blocking review pause + dismissal exit.
        fx.runtime.replan.process_signals = lambda _rid: ()

        if user_cancel:
            runtime = fx.runtime
            settlement = runtime.scheduler.settlement
            finish = settlement.settle

            def cancel_after_commit(run_id, node, error, cancelled):
                admitted = runtime.transitions.get_node(node.node_run_id)
                leaf = fx.journal.get_task_run(WS, admitted.leaf_task_run_id)
                assert leaf.status is TaskRunStatus.READY_FOR_ACCEPTANCE
                runtime.transitions.set_pending_user_cancel(run_id)
                return finish(run_id, node, error, cancelled)

            monkeypatch.setattr(settlement, "settle", cancel_after_commit)
            cancelled = await runtime.scheduler.run(run.workflow_run_id)
            assert cancelled.status is WorkflowStatus.CANCELLED
            (node,) = fx.journal.workflows.list_nodes(WS, run.workflow_run_id)
            assert node.status is WorkflowStatus.COMPLETED
            assert fx.journal.workflows.get_effective_output(
                WS, run.workflow_run_id, node.node_id, "audit_verdict"
            )
            assert not fx.journal.workflows.list_replan_signals(WS, run.workflow_run_id)
            return

        paused = await fx.runtime.scheduler.run(run.workflow_run_id)
        assert paused.status is WorkflowStatus.PAUSED
        signals = fx.journal.workflows.list_replan_signals(WS, run.workflow_run_id)
        assert len(signals) == 1
        assert signals[0].request.evidence_refs[0].slot == "audit_verdict"

        # Dismiss/reject repair and resume -> must NOT loop into pause; must finalize with needs_revision.
        fx.runtime.replan.dismiss_signals(
            run.workflow_run_id,
            status="rejected",
            reason="user_rejected_change",
            decided_by="user",
            command_id="cmd_reject_rev",
        )
        fx.runtime.transitions.request_resume(run.workflow_run_id, command_id="cmd_finish_rev")
        final = await fx.runtime.scheduler.run(run.workflow_run_id)
        assert final.status is WorkflowStatus.COMPLETED
        assert final.result_status == "needs_revision"
        assert fx.handle.run_read(verify_workflow_rows) == (True, ())
    finally:
        fx.close()

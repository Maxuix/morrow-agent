"""Workflow consistency dry-run and safe settlement (plan S5.1/S5.2)."""

from __future__ import annotations

import pytest

from morrow.application.workflows.consistency import WorkflowConsistencyService
from morrow.core.domain import DurableSession, DurableTaskRun, TaskRunStatus
from test_stage7_direct_adapter import publish_direct, start_direct
from test_stage7_isolated_workflow_slice import WS, SliceFixture, only_node, root, start
from test_workflow_pause_continue_repair import RepairFixture


@pytest.fixture
def repair(tmp_path):
    fixture = RepairFixture(tmp_path)
    yield fixture
    fixture.close()


def _service(repair: RepairFixture) -> WorkflowConsistencyService:
    context = repair.fx.host.context
    return WorkflowConsistencyService(
        context.journal,
        repair.fx.workspace_id,
        id_source=context.application.id_source,
    )


async def _cancelled_run(repair: RepairFixture):
    sid, root = await repair.plan()
    run_id = await repair.start(sid, root)
    await repair.bind_gate()
    await repair.wait_entered()
    assert (await repair.cancel(run_id)).status == 200
    await repair.release_gate()
    await repair.wait_status(root, "cancelled")
    return sid, root, run_id


async def test_consistency_scans_both_isolated_origin_and_execution_root(repair, monkeypatch):
    from morrow.core.workflows.planning import StartWorkflowPlanRequest
    from test_workflow_plan_change import _start_body

    fx = repair.fx
    sid, path = await repair.plan()
    request = StartWorkflowPlanRequest.model_validate(
        _start_body(sid, await repair.view(path), "cmd_start_isolated_consistency")
    )

    def inspect():
        ctx = fx.host.context
        monkeypatch.setattr(ctx.workflow_drivers, "reconcile", lambda *_: None)
        run = ctx.chat.admission.start(request, isolated=True).run
        ctx.runtime.finalizer.finalize_cancel(run.workflow_run_id)
        execution = ctx.journal.get_task_run(fx.workspace_id, run.root_task_run_id)
        assert execution.session_id != sid and run.origin_session_id == sid
        service = _service(repair)
        examined = []

        def has_report(_journal, session_id):
            examined.append(session_id)
            return True

        monkeypatch.setattr(service, "_has_blocking_recovery", has_report)
        report = service.scan(session_id=sid)
        assert {
            item.session_id for item in report.findings if item.kind == "blocking_recovery"
        } == {
            sid,
            execution.session_id,
        }
        assert examined == [sid, execution.session_id]

    await fx.on_core(inspect)


async def test_consistency_scan_is_clean_after_a_cancelled_run(repair):
    """S3 收束后，已取消运行不再留下 open 叶子或未闭合 turn。"""

    sid, _root, run_id = await _cancelled_run(repair)
    report = await repair.fx.on_core(lambda: _service(repair).scan(session_id=sid))
    assert report.runs_scanned >= 1, report.wire()
    assert report.findings == [], report.wire()

    def runs():
        return [
            run.workflow_run_id
            for run in repair.fx.host.context.journal.workflows.list_runs(repair.fx.workspace_id)
        ]

    assert run_id in await repair.fx.on_core(runs)


async def test_consistency_settles_isolated_residue_without_closing_direct_root(tmp_path):
    fixture = SliceFixture(tmp_path, scripts=[[["Direct result"]], [["Isolated result"]]])
    try:
        _, direct = publish_direct(fixture)
        direct_run = await fixture.runtime.scheduler.run(
            start_direct(fixture, direct).run.workflow_run_id
        )
        direct_root = root(fixture)
        assert direct_root.status is TaskRunStatus.READY_FOR_ACCEPTANCE
        assert (
            only_node(fixture, direct_run.workflow_run_id).leaf_task_run_id
            == direct_root.task_run_id
        )

        journal = fixture.journal
        journal.create_session(
            DurableSession(workspace_id=WS, session_id="ses_other"),
            task=DurableTaskRun(workspace_id=WS, session_id="ses_other", task_run_id="task_other"),
        )
        isolated = next(
            revision for revision in journal.workflows.list_revisions(WS) if revision.revision == 1
        )
        isolated_run = await fixture.runtime.scheduler.run(
            start(
                fixture, isolated, session_id="ses_other", root_id="task_other"
            ).run.workflow_run_id
        )
        leaf = only_node(fixture, isolated_run.workflow_run_id)
        service = WorkflowConsistencyService(journal, WS)
        completed_leaf = journal.get_task_run(WS, leaf.leaf_task_run_id)
        assert completed_leaf.status is TaskRunStatus.READY_FOR_ACCEPTANCE
        assert service.settle(command_id="cmd_check_completed_leaf").findings == []
        assert journal.get_task_run(WS, leaf.leaf_task_run_id) == completed_leaf

        fixture.handle.run_write(
            lambda ex: ex.execute(
                "UPDATE task_runs SET status='open', closed_at_unix=NULL WHERE task_run_id=?",
                (leaf.leaf_task_run_id,),
            )
        )

        assert service.scan(session_id=direct_root.session_id).findings == []
        report = service.settle(command_id="cmd_mixed_settlement")
        assert [item["task_run_id"] for item in report.settled] == [leaf.leaf_task_run_id]
        assert journal.get_application_command_receipt(WS, "cmd_mixed_settlement") is not None
        assert root(fixture) == direct_root
        assert journal.get_task_run(WS, leaf.leaf_task_run_id).status is TaskRunStatus.CANCELLED
    finally:
        fixture.close()


async def test_consistency_settles_a_legacy_open_leaf_idempotently(repair):
    """旧库遗留的 open 叶子被正式 API 收束；重放同一 command_id 不再执行。"""

    sid, _root, run_id = await _cancelled_run(repair)

    def plant_legacy_residue():
        journal = repair.fx.host.context.journal
        node = journal.workflows.list_nodes(repair.fx.workspace_id, run_id)[0]

        # Simulate a store written before the cancellation closure fix: the
        # leaf TaskRun row is open even though its owner run is terminal.
        def work(_):
            journal._backend.executor().execute(
                "UPDATE task_runs SET status='open', closed_at_unix=NULL WHERE task_run_id=?",
                (node.leaf_task_run_id,),
            )

        journal.transact(work)
        return node.node_run_id, node.leaf_task_run_id

    node_run_id, leaf_task_run_id = await repair.fx.on_core(plant_legacy_residue)

    def scan():
        return _service(repair).scan(session_id=sid).wire()

    findings = await repair.fx.on_core(scan)
    kinds = [item["kind"] for item in findings["findings"]]
    assert "open_leaf_task" in kinds, findings

    def settle():
        return _service(repair).settle(session_id=sid, command_id="cmd_consistency_1").wire()

    report = await repair.fx.on_core(settle)
    assert [item["task_run_id"] for item in report["settled"]] == [leaf_task_run_id], report
    assert report["settled"][0]["to_status"] == "cancelled", report
    assert report["settled"][0]["reason"] == "consistency_settle", report

    def leaf_status():
        leaf = repair.fx.host.context.journal.get_task_run(repair.fx.workspace_id, leaf_task_run_id)
        return leaf.status.value

    assert await repair.fx.on_core(leaf_status) == "cancelled"
    assert await repair.fx.on_core(scan) == {
        "runs_scanned": report["runs_scanned"],
        "findings": [],
        "settled": [],
        "skipped": [],
        "replayed": False,
    }

    # The same command ID replays instead of settling again; nothing is left
    # to close, and the receipt marks the call as a replay.
    replayed = await repair.fx.on_core(settle)
    assert replayed["replayed"] is True, replayed
    assert replayed["settled"] == [], replayed
    assert node_run_id


async def test_consistency_never_reopens_a_cancelled_run(repair):
    """已取消运行不能改回 running；收束只动可证明安全的叶子。"""

    sid, _root, run_id = await _cancelled_run(repair)

    def settle_and_status():
        _service(repair).settle(session_id=sid, command_id="cmd_consistency_2")
        run = repair.fx.host.context.journal.workflows.get_run(repair.fx.workspace_id, run_id)
        return run.status.value

    assert await repair.fx.on_core(settle_and_status) == "cancelled"


async def test_consistency_settle_rolls_back_atomically_when_receipt_write_fails(
    repair, monkeypatch
):
    """回执写入失败时，已执行的叶子任务转换与状态一起回滚；恢复后同 ID 完成修复并可重放。"""

    sid, _root, run_id = await _cancelled_run(repair)

    def plant_legacy_residue():
        journal = repair.fx.host.context.journal
        node = journal.workflows.list_nodes(repair.fx.workspace_id, run_id)[0]

        def work(_):
            journal._backend.executor().execute(
                "UPDATE task_runs SET status='open', closed_at_unix=NULL WHERE task_run_id=?",
                (node.leaf_task_run_id,),
            )

        journal.transact(work)
        leaf = journal.get_task_run(repair.fx.workspace_id, node.leaf_task_run_id)
        transitions = journal.list_task_transitions(repair.fx.workspace_id, node.leaf_task_run_id)
        return node.leaf_task_run_id, leaf, transitions

    leaf_task_run_id, before_leaf, before_transitions = await repair.fx.on_core(
        plant_legacy_residue
    )
    command_id = "cmd_consistency_atomic"

    def fail_on_receipt():
        journal = repair.fx.host.context.journal
        real_transition = journal.transition_workflow_task
        real_put_receipt = journal.put_application_command_receipt
        transition_calls = 0

        def tracking_transition(*args, **kwargs):
            nonlocal transition_calls
            transition_calls += 1
            return real_transition(*args, **kwargs)

        def failing_put_receipt(*args, **kwargs):
            raise RuntimeError("injected receipt write failure")

        monkeypatch.setattr(journal, "transition_workflow_task", tracking_transition)
        monkeypatch.setattr(journal, "put_application_command_receipt", failing_put_receipt)
        try:
            with pytest.raises(RuntimeError, match="injected receipt write failure"):
                _service(repair).settle(session_id=sid, command_id=command_id)
        finally:
            monkeypatch.setattr(journal, "transition_workflow_task", real_transition)
            monkeypatch.setattr(journal, "put_application_command_receipt", real_put_receipt)
        return (
            transition_calls,
            journal.get_task_run(repair.fx.workspace_id, leaf_task_run_id),
            journal.list_task_transitions(repair.fx.workspace_id, leaf_task_run_id),
            journal.get_application_command_receipt(repair.fx.workspace_id, command_id),
        )

    calls, after_leaf, after_transitions, after_receipt = await repair.fx.on_core(fail_on_receipt)
    assert calls == 1
    assert after_leaf == before_leaf
    assert after_transitions == before_transitions
    assert after_receipt is None

    def recover_and_replay():
        service = _service(repair)
        settled = service.settle(session_id=sid, command_id=command_id).wire()
        replayed = service.settle(session_id=sid, command_id=command_id).wire()
        with pytest.raises(ValueError, match="different request"):
            service.settle(session_id=None, command_id=command_id)
        leaf = repair.fx.host.context.journal.get_task_run(repair.fx.workspace_id, leaf_task_run_id)
        receipt = repair.fx.host.context.journal.get_application_command_receipt(
            repair.fx.workspace_id, command_id
        )
        return settled, replayed, leaf.status.value, receipt is not None

    settled, replayed, final_status, has_receipt = await repair.fx.on_core(recover_and_replay)
    assert [item["task_run_id"] for item in settled["settled"]] == [leaf_task_run_id], settled
    assert settled["replayed"] is False
    assert replayed["replayed"] is True
    assert replayed["settled"] == []
    assert final_status == "cancelled"
    assert has_receipt is True


async def test_consistency_settle_skips_open_leaf_turn_and_blocking_recovery(repair):
    """存在开放叶子 Turn 或阻塞恢复项时，叶子保持 open 并出现在跳过列表里。"""
    from morrow.core.domain import (
        TurnSubmitDisposition,
        TurnSubmitReceipt,
        canonical_json_bytes,
        sha256_digest,
    )
    from morrow.core.execution import EffectClass, ToolExecutionState
    from morrow.core.recovery import (
        RecoveryClassification,
        RecoveryEvidence,
        RecoveryItem,
        RecoveryReport,
        RecoveryReportStatus,
        RecoveryResolution,
    )

    sid, _root, run_id = await _cancelled_run(repair)

    def setup_open_leaf_and_turn():
        journal = repair.fx.host.context.journal
        node = journal.workflows.list_nodes(repair.fx.workspace_id, run_id)[0]

        def work(_):
            journal._backend.executor().execute(
                "UPDATE task_runs SET status='open', closed_at_unix=NULL WHERE task_run_id=?",
                (node.leaf_task_run_id,),
            )

        journal.transact(work)
        receipt = TurnSubmitReceipt(
            session_id=node.conversation_session_id,
            client_message_id="cmsg_open_leaf_turn",
            request_digest=sha256_digest(canonical_json_bytes({"k": "open"})),
            disposition=TurnSubmitDisposition.ACCEPTED_OPEN,
        )
        journal.put_receipt(repair.fx.workspace_id, receipt)
        return node.conversation_session_id, node.leaf_task_run_id, receipt

    leaf_sid, leaf_task_run_id, open_receipt = await repair.fx.on_core(setup_open_leaf_and_turn)

    def settle_open_turn():
        report = _service(repair).settle(session_id=sid, command_id="cmd_skip_turn").wire()
        leaf = repair.fx.host.context.journal.get_task_run(repair.fx.workspace_id, leaf_task_run_id)
        return report, leaf.status.value

    turn_report, status_after_turn = await repair.fx.on_core(settle_open_turn)
    assert turn_report["settled"] == [], turn_report
    assert any(
        item["task_run_id"] == leaf_task_run_id and item["reason"] == "open_turn_needs_recovery"
        for item in turn_report["skipped"]
    ), turn_report
    assert status_after_turn == "open"

    def swap_to_blocking_recovery():
        journal = repair.fx.host.context.journal
        journal.update_receipt(
            repair.fx.workspace_id,
            open_receipt.model_copy(update={"disposition": TurnSubmitDisposition.ACCEPTED_CLOSED}),
        )
        journal.put_report(
            repair.fx.workspace_id,
            RecoveryReport(
                report_id="rrp_leaf_block",
                workspace_id=repair.fx.workspace_id,
                session_id=leaf_sid,
                status=RecoveryReportStatus.OPEN,
                items=(
                    RecoveryItem(
                        item_id="rit_leaf_block",
                        report_id="rrp_leaf_block",
                        tool_execution_id="tex_leaf_block",
                        tool_name="write_file",
                        classification=RecoveryClassification.OUTCOME_UNKNOWN,
                        allowed_resolutions=(
                            RecoveryResolution.ABORT,
                            RecoveryResolution.QUARANTINE,
                        ),
                        evidence=RecoveryEvidence(
                            execution_state=ToolExecutionState.EXECUTING,
                            effect_class=EffectClass.RECONCILEABLE_FILE_WRITE,
                        ),
                        blocking=True,
                    ),
                ),
            ),
        )
        report = _service(repair).settle(session_id=sid, command_id="cmd_skip_recovery").wire()
        leaf = journal.get_task_run(repair.fx.workspace_id, leaf_task_run_id)
        return report, leaf.status.value

    rec_report, status_after_rec = await repair.fx.on_core(swap_to_blocking_recovery)
    assert rec_report["settled"] == [], rec_report
    assert any(
        item["task_run_id"] == leaf_task_run_id and item["reason"] == "blocking_recovery"
        for item in rec_report["skipped"]
    ), rec_report
    assert status_after_rec == "open"

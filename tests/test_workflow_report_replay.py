"""Workflow report decisions require the exact report identity."""

from __future__ import annotations

from test_stage7_serial_scheduler import pair_source, reader_agent
from test_stage8_core_api import (
    ServerFixture,
    create_session_and_task,
    publish_pipeline,
    start_run,
)
from test_workflow_interrupt_continuation import READ_CALL_MSG
from test_workflow_repeat_interruption import (
    _net,
    _wait_status,
)

INTERRUPTED_DRIVE = [READ_CALL_MSG, _net(retryable=False)]


async def _start(fx):
    from morrow.core.workflows.definitions import WorkflowBudget

    budget = WorkflowBudget(
        max_agent_generation_requests=40,
        default_node_max_agent_generation_requests=15,
        admission_timeout_seconds=300,
        max_concurrency=1,
    )
    revision = await publish_pipeline(
        fx, agent=reader_agent(), make_source=pair_source, budget=budget
    )
    session_id, task_id, task_version = await create_session_and_task(fx.client)
    started = await start_run(
        fx.client, revision.workflow_revision_id, session_id, task_id, task_version
    )
    assert started.status == 200, started.body
    run_id = started.json()["result"]["run"]["workflow_run_id"]
    await _wait_status(fx, run_id, "running")
    return run_id


async def test_workflow_recovery_requires_report_id_and_replays(tmp_path):
    from morrow.core.recovery import RecoveryReport, RecoveryReportStatus

    fx = ServerFixture(tmp_path, scripts=[INTERRUPTED_DRIVE])
    run_id = await _start(fx)
    try:
        await _wait_status(fx, run_id, "paused")

        def seed_one_report():
            j = fx.host.context.journal
            run = j.workflows.get_run(fx.workspace_id, run_id)
            root_task = j.get_task_run(fx.workspace_id, run.root_task_run_id)
            gamma = next(
                n for n in j.workflows.list_nodes(fx.workspace_id, run_id) if n.node_id == "gamma"
            )
            j.put_report(
                fx.workspace_id,
                RecoveryReport(
                    report_id="rrp_wf_replay",
                    workspace_id=fx.workspace_id,
                    session_id=gamma.conversation_session_id,
                    status=RecoveryReportStatus.OPEN,
                ),
            )
            return root_task.session_id, gamma.conversation_session_id

        root_sid, _ = await fx.on_core(seed_one_report)
        status = (
            await fx.client.get(
                f"/v1/workspaces/{fx.workspace_id}/sessions/{root_sid}/recovery/status"
            )
        ).json()
        assert status["opaque_report_target"] == "rrp_wf_replay"
        route = f"/v1/workspaces/{fx.workspace_id}/sessions/{root_sid}/workflow-recovery/{run_id}"
        body = {"command_id": "cmd_wf_omitted", "resolution": "resume"}
        assert (await fx.client.post(route, body)).status == 400
        body["report_id"] = status["opaque_report_target"]
        first = await fx.client.post(route, body)
        assert first.status == 200, first.body
        assert first.json()["disposition"] == "accepted"
        replay = await fx.client.post(route, body)
        assert replay.status == 200, replay.body
        assert replay.json()["disposition"] == "replay"
        assert replay.json()["driving"] is False
        assert replay.json()["report"]["report_id"] == "rrp_wf_replay"

    finally:
        fx.close()

"""Historical control receipts and typed Workflow controls through Core."""

import json

from test_chat_execution_projection import install_stream_gate
from test_stage8_chat_submission import new_session
from test_stage8_core_api import ServerFixture, publish_pipeline
from test_workflow_task_planning import request, spec


def _plan_scripts(*nodes):
    return [[[json.dumps(spec(*nodes))]], [["node complete"]]]


async def _started_direct_run(tmp_path):
    """A published-workflow run (explicit_workflow) with no planning binding,
    parked on its first node model call until ``release``."""

    fx = ServerFixture(tmp_path)
    revision = await publish_pipeline(fx)
    sid, root = await new_session(fx)
    install, wait_parked, release = install_stream_gate(fx, expected=1)
    await fx.on_core(install)
    sent = await fx.client.post(
        root + "/interactions",
        {
            "client_message_id": "workflow.input",
            "intent": "explicit_workflow",
            "text": "Inspect project structure",
            "workflow": {
                "workflow_definition_id": "pipeline",
                "workflow_revision_id": revision.workflow_revision_id,
            },
        },
    )
    assert sent.status == 202, sent.body
    assert await fx.host.execute_preparation(wait_parked)
    execution = (await fx.client.get(root + "/snapshot")).json()["execution"]
    assert execution["owner"] == "workflow" and execution["state"] == "running"
    run_id = execution["workflow_run_id"]
    # No planning binding, yet the control projection resolves the active run.
    view = (await fx.client.get(root + "/task-plan")).json()
    assert view["binding"] is None
    assert view["control"]["state"] == "running"
    assert view["control"]["target"]["workflow_run_id"] == run_id
    return fx, sid, root, run_id, release


async def _planned(tmp_path, *nodes):
    fx = ServerFixture(tmp_path, scripts=_plan_scripts(*nodes))
    sid, root = await new_session(fx)
    reply = await fx.client.post(root + "/task-plan", request(sid, command_id="cmd_plan"))
    assert reply.status == 200 and reply.json()["status"] == "succeeded", reply.body
    return fx, sid, root


async def test_start_api_rejects_missing_user_action_source(tmp_path):
    """A bypassing client cannot start a task plan without a real action source."""
    fx, sid, root = await _planned(tmp_path, "work")
    try:
        view = (await fx.client.get(root + "/task-plan")).json()
        execution = view["execution"]
        assert execution["allowed"] is True
        body = {
            "command_id": "cmd_start_bypass",
            "session_id": sid,
            "draft_id": execution["draft_id"],
            "draft_version": execution["draft_version"],
            "execution_digest": execution["digest"],
            "action_source": "button",
            "interaction_id": "",
        }
        assert (await fx.client.post(root + "/task-plan/start", body)).status == 400
        no_source = {key: value for key, value in body.items() if key != "action_source"}
        no_source["interaction_id"] = "message1"
        assert (await fx.client.post(root + "/task-plan/start", no_source)).status in {400, 422}

        def counts():
            backend = fx.host.context.journal._backend
            return backend.read_one("SELECT count(*) FROM workflow_runs", ())[0]

        assert await fx.on_core(counts) == 0
    finally:
        fx.close()


async def test_planning_summary_revision_tracks_queue_pause_continue_and_target_version(tmp_path):
    fx = ServerFixture(tmp_path)
    try:
        sid, root = await new_session(fx)

        async def read_state():
            workbench = await fx.client.get(root + "/task-plan?view=workbench")
            summary = await fx.client.get(root + "/task-plan/summary")
            assert workbench.status == 200, workbench.body
            assert summary.status == 200, summary.body
            wb_json, sum_json = workbench.json(), summary.json()
            assert wb_json["summary_revision"] == sum_json["revision"]
            return wb_json, sum_json["revision"]

        _, rev_initial = await read_state()

        await fx.host.execute_command(lambda: fx.host.context.chat.interactions.records.pause(sid))
        _, rev_paused = await read_state()
        assert rev_paused != rev_initial

        continued = await fx.client.post(
            root + "/control",
            {
                "command_id": "cmd_continue_queue_rev",
                "action": "continue_queue",
                "expected_revision": 2,
            },
        )
        assert continued.status == 200, continued.body
        _, rev_resumed = await read_state()
        assert rev_resumed not in {rev_initial, rev_paused}

        await fx.host.execute_command(lambda: fx.host.context.chat.interactions.records.pause(sid))
        _, rev_repaused = await read_state()
        assert rev_repaused not in {rev_initial, rev_paused, rev_resumed}
    finally:
        fx.close()

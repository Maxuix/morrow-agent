"""Acceptance for workflow-c controls with real scheduling and durable observations."""

import asyncio
import json

import pytest

from fixtures.workflow_chat import send, tool_call
from morrow.adapters.state.operational import OperationalStore
from morrow.application.doctor import OperationalDoctor
from morrow.core.workflow_operations import WorkflowInspectArgumentsV2
from morrow.runtime.ids import RandomIdSource
from test_chat_execution_projection import fanout_source
from test_stage7_serial_scheduler import reader_agent
from test_stage8_chat_submission import new_session
from test_stage8_core_api import ServerFixture, publish_pipeline, wait_for_run
from test_workflow_plan_change import _change_body, _planned, _start_body
from test_workflow_task_planning import request as plan_request
from test_workflow_task_planning import spec as plan_spec

CORRECTION = "重点检查缓存过期的边界。"


async def operations(fx, endpoint):
    response = await fx.client.get(endpoint)
    assert response.status == 200, response.body
    return response.json()["operations"]


async def chat_proposal(fx, sid, path, key, tool, **arguments):
    fx.bank.scripts.append([tool_call(tool, **arguments), ["Review this operation."]])
    await send(fx, sid, path, key, "Prepare the selected operation.")
    return [
        item
        for item in await operations(fx, path + "/workflow-operations")
        if item["client_message_id"] == key
    ]


async def resolve(fx, path, card, choice):
    endpoint = path + "/workflow-operations/" + card["command_id"]
    payload = {"choice": choice, "expected_revision": card["revision"]}
    result = await fx.client.post(endpoint, payload)
    assert result.status == 200, result.body
    return result.json()["operation"]


def workflow_facts(fx):
    """Stable durable facts used to fence the effects of a rejected command."""
    journal = fx.host.context.journal
    ws = fx.workspace_id
    repo = journal.workflows
    runs = repo.list_runs(ws)
    nodes = [node for run in runs for node in repo.list_nodes(ws, run.workflow_run_id)]
    segments = [
        segment for node in nodes for segment in repo.segments_for_node(ws, node.node_run_id)
    ]
    sessions = {node.conversation_session_id for node in nodes if node.conversation_session_id}
    return {
        "runs": {
            run.workflow_run_id: (run.row_version, run.status, run.workflow_revision_id)
            for run in runs
        },
        "nodes": {
            node.node_run_id: (node.row_version, node.status, node.agent_run_id) for node in nodes
        },
        "segments": {segment.segment_id: segment.status for segment in segments},
        "leaf_requests": sum(
            len(journal.list_model_requests(ws, key))
            for key in {segment.agent_run_id for segment in segments if segment.agent_run_id}
        ),
        "leaf_calls": sum(
            row.executing_at is not None
            for session in sessions
            for row in journal.list_session_executions(ws, session)
        ),
        "steers": journal._backend.read_one(
            "SELECT COUNT(*) FROM workflow_node_steers WHERE workspace_id=?", (ws,)
        )[0],
        "files": {
            file.relative_to(fx.workspace_dir): file.read_bytes()
            for file in fx.workspace_dir.rglob("*")
            if file.is_file()
        },
    }


def doctor(fx):
    return OperationalDoctor(OperationalStore(fx.state_root)).inspect(fx.workspace_id).health.value


async def pause_isolated_plan(fx, sid, path, plan, *, interrupt):
    seed = plan["execution"]
    (proposal,) = await chat_proposal(
        fx,
        sid,
        path,
        "start-parent",
        "workflow_start",
        selection={
            "draft_id": seed["draft_id"],
            "expected_draft_version": seed["draft_version"],
        },
    )
    outer = asyncio.get_running_loop()
    entered = asyncio.Event()
    last = len(fx.bank.providers) + 2

    def gate(index):
        if index != last:
            return

        if not interrupt:
            context = fx.host.context
            (run,) = context.journal.workflows.runs_for_origin_session(fx.workspace_id, sid)
            context.runtime.transitions.request_pause(run.workflow_run_id)
            return

        async def stream(*args, **kwargs):
            outer.call_soon_threadsafe(entered.set)
            await asyncio.Event().wait()
            yield

        fx.bank.providers[-1].stream = stream

    await fx.on_core(lambda: setattr(fx.bank, "on_create", gate))
    try:
        started = await resolve(fx, path, proposal, "confirm")
        assert started["state"] == "applied"
        run_id = started["result_run_id"]
        if interrupt:
            await asyncio.wait_for(entered.wait(), timeout=10)
            active = (await wait_for_run(fx.client, run_id, "running"))["run"]
            await panel_control(fx, path, active, "pause", "cmd_pause_parent")
        paused = (await wait_for_run(fx.client, run_id, "paused"))["run"]
        return paused
    finally:
        await fx.on_core(lambda: setattr(fx.bank, "on_create", None))


async def test_plan_admission_refuses_a_colliding_legacy_revision_id(tmp_path, monkeypatch, caplog):
    fx, sid, path, view = await _planned(tmp_path, "work")
    try:
        colliding_id = "wrev_-ghp123456789012"
        new_id = RandomIdSource.new_id

        def legacy_revision_id(source, prefix):
            return colliding_id if prefix == "wrev" else new_id(source, prefix)

        monkeypatch.setattr(RandomIdSource, "new_id", legacy_revision_id)
        rejected = await fx.client.post(path + "/task-plan/start", _start_body(sid, view))
        assert rejected.status == 400, rejected.body
        assert rejected.json() == {"error": {"code": "invalid", "message": "request is invalid"}}
        assert not (await fx.on_core(lambda: workflow_facts(fx)))["runs"]
        assert "unmapped ValueError in API: ValidationError" in caplog.messages
        assert colliding_id not in caplog.text
        assert "cannot contain secret material" not in caplog.text
    finally:
        fx.close()


@pytest.mark.parametrize("mode", ["change", "repair"])
async def test_candidate_confirmation_bounds_parent_mutation_and_execution(tmp_path, mode):
    fx = ServerFixture(tmp_path, workflow_mode="3")
    try:
        sid, path = await new_session(fx)
        fx.bank.scripts.append([[json.dumps(plan_spec("work", "audit"))]])
        planned = await fx.client.post(
            path + "/task-plan",
            plan_request(
                sid,
                task={"objective": "Explain the audit checklist. Read-only."},
            ),
        )
        assert planned.status == 200 and planned.json()["status"] == "succeeded", planned.body
        await publish_pipeline(fx)
        await send(fx, sid, path, "goal", "Explain the audit checklist. Read-only.")
        plan = (await fx.client.get(path + "/task-plan")).json()
        sentinel = fx.workspace_dir / "guard.txt"
        sentinel.write_text("retain original workspace bytes")
        parent = await pause_isolated_plan(fx, sid, path, plan, interrupt=mode == "repair")
        run_id = parent["workflow_run_id"]
        if mode == "repair":
            await panel_control(fx, path, parent, "cancel", "cmd_cancel_parent")
            parent = (await wait_for_run(fx.client, run_id, "cancelled"))["run"]

        plan_path = path + "/task-plan"
        initial = await fx.on_core(lambda: workflow_facts(fx))
        wrong_mode = "repair" if mode == "change" else "change"
        wrong = await fx.client.post(
            plan_path + "/" + wrong_mode, _change_body(sid, parent, "cmd_wrong_status")
        )
        assert wrong.status == 400, wrong.body
        assert await fx.on_core(lambda: workflow_facts(fx)) == initial
        prepared = await fx.client.post(
            plan_path + "/" + mode, _change_body(sid, parent, "cmd_prepare_candidate")
        )
        assert prepared.status == 200, prepared.body

        before = (await fx.client.get(plan_path)).json()
        assert before["binding"]["mode"] == mode
        assert before["binding"]["parent_run_id"] == run_id
        past = set(before["candidate"]["past_node_ids"])
        assert bool(past) is (mode == "change")
        draft = before["draft"]["draft"]
        edited = await fx.client.post(
            plan_path + "/nodes",
            {
                "command_id": "cmd_acceptance_edit",
                "binding_id": before["binding"]["planning_binding_id"],
                "expected_version": draft["row_version"],
                "action": "add",
                "node": {
                    "node_id": "followup",
                    "title": "Follow-up review",
                    "task": "Verify the evidence.",
                    "agent": "preset:general",
                    "responsibility": "research",
                    "depends_on": ["audit"],
                    "completion": ["Summarize any discrepancies"],
                },
            },
        )
        assert edited.status == 200 and edited.json()["status"] == "succeeded", edited.body
        current = (await fx.client.get(plan_path)).json()
        assert current["draft"]["draft"]["row_version"] == draft["row_version"] + 1
        selection = {
            "draft_id": draft["draft_id"],
            "expected_draft_version": draft["row_version"] + 1,
            "parent_run_id": run_id,
            "parent_row_version": parent["row_version"],
        }
        for key, fields in (
            ("wrong-parent", {"parent_run_id": "wrun_unrelated"}),
            ("old-parent", {"parent_row_version": parent["row_version"] - 1}),
            ("old-draft", {"expected_draft_version": draft["row_version"]}),
        ):
            assert not await chat_proposal(
                fx, sid, path, key, "workflow_start", selection=selection | fields
            )
        assert await fx.on_core(lambda: workflow_facts(fx)) == initial

        (unapproved,) = await chat_proposal(
            fx, sid, path, "candidate-rejected", "workflow_start", selection=selection
        )
        assert unapproved["state"] == "pending"
        assert unapproved["action"] == ("apply_change" if mode == "change" else "start_draft")
        assert unapproved["parent_run_id"] == run_id
        assert unapproved["target_row_version"] == parent["row_version"]
        assert unapproved["draft_version"] == selection["expected_draft_version"]
        if mode == "change":
            assert unapproved["plan_impact"]["added_node_ids"] == ["followup"]
        assert await fx.on_core(lambda: workflow_facts(fx)) == initial
        rejected = await resolve(fx, path, unapproved, "reject")
        assert rejected["state"] == "rejected"
        rejected_replay = await resolve(fx, path, unapproved, "reject")
        assert rejected_replay == rejected
        conflict = await fx.client.post(
            path + "/workflow-operations/" + unapproved["command_id"],
            {"choice": "confirm", "expected_revision": unapproved["revision"]},
        )
        assert conflict.status == 409, conflict.body
        assert await fx.on_core(lambda: workflow_facts(fx)) == initial

        (approved,) = await chat_proposal(
            fx, sid, path, "candidate-approved", "workflow_start", selection=selection
        )
        if mode == "repair":
            fx.bank.scripts.append(["Work verified."])
        fx.bank.scripts.extend(
            [
                [
                    tool_call("submit_node_result", outputs={"review": {"verdict": "approve"}}),
                    ["Audit complete."],
                ],
                ["Follow-up complete."],
            ]
        )
        applied = await resolve(fx, path, approved, "confirm")
        assert applied["state"] == "applied"
        child_id = applied["result_run_id"]
        child = await wait_for_run(fx.client, child_id, "completed", "failed")
        assert child["run"]["status"] == "completed"
        after = await fx.on_core(lambda: workflow_facts(fx))
        replayed = await resolve(fx, path, approved, "confirm")
        assert replayed["result_run_id"] == child_id
        assert await fx.on_core(lambda: workflow_facts(fx)) == after
        assert child_id != run_id and after["runs"].keys() == {run_id, child_id}
        assert after["leaf_requests"] > initial["leaf_requests"]
        assert after["files"] == initial["files"]
        if mode == "change":
            assert child["run"]["parent_run_id"] == run_id
            assert after["runs"][run_id][1].value == "superseded"
            execution = await fx.on_core(
                lambda: fx.host.context.journal.workflows.list_execution_nodes(
                    fx.workspace_id, child_id
                )
            )
            executions = {item.node_id for item in execution}
            child_nodes = {item["node"]["node_id"] for item in child["nodes"]}
            assert executions == child_nodes - past
            assert "followup" in executions
        else:
            assert child["run"]["parent_run_id"] is None
            assert child["run"]["root_task_run_id"] != parent["root_task_run_id"]
            assert after["runs"][run_id] == initial["runs"][run_id]
        assert "followup" in {item["node"]["node_id"] for item in child["nodes"]}
        assert doctor(fx) == "ok"
    finally:
        fx.close()


async def start_parallel(fx, sid, path):
    revision = await publish_pipeline(fx, make_source=fanout_source, agent=reader_agent())
    source = await send(fx, sid, path, "task", "Inspect the two areas, read-only.")
    (card,) = await chat_proposal(
        fx,
        sid,
        path,
        "start",
        "workflow_start",
        selection={
            "workflow_revision_id": revision.workflow_revision_id,
            "source_record_ids": [source["user_record_id"]],
        },
    )
    assert card["state"] == "pending"
    assert not (await fx.on_core(lambda: workflow_facts(fx)))["runs"]
    outside = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = asyncio.Event()
    holds = []
    parked_count = 0

    def hold(index):
        provider = fx.bank.providers[index - 1]
        stream = provider.stream
        holds.append(provider)

        async def parked(*args, **kwargs):
            nonlocal parked_count
            if not provider.stream_calls:
                parked_count += 1
                if parked_count == 2:
                    outside.call_soon_threadsafe(entered.set)
                await release.wait()
            async for event in stream(*args, **kwargs):
                yield event

        provider.stream = parked

    fixture_read = tool_call("read", path="guard.txt")
    fx.bank.scripts.extend([[fixture_read, ["Read complete."]], [fixture_read, ["Read complete."]]])
    await fx.on_core(lambda: setattr(fx.bank, "on_create", hold))
    launched = await resolve(fx, path, card, "confirm")
    assert launched["state"] == "applied"
    await asyncio.wait_for(entered.wait(), timeout=10)
    await fx.on_core(lambda: setattr(fx.bank, "on_create", None))
    return launched["result_run_id"], release, holds


async def target_for(fx, sid, run_id, action, node_id="reader_0"):
    def inspect():
        return fx.host.context.chat.workflow_operations.inspect(
            sid, WorkflowInspectArgumentsV2(kind="run", target_id=run_id)
        )

    run = await fx.on_core(inspect)
    (target,) = [
        item
        for item in run["input_targets"]
        if item["action"] == action and item["node_id"] == node_id
    ]
    return {
        "action": action,
        "workflow_run_id": run_id,
        "expected_row_version": run["row_version"],
        "node_run_id": target["node_run_id"],
        "segment_id": target["segment_id"],
    }


async def panel_control(fx, path, run, action, key):
    result = await fx.client.post(
        path + "/workflow-operations",
        {
            "action": action,
            "workflow_run_id": run["workflow_run_id"],
            "expected_row_version": run["row_version"],
            "command_id": key,
        },
    )
    assert result.status == 200, result.body
    return result


@pytest.mark.parametrize("action", ["steer", "resume_with_input"])
async def test_targeted_chat_input_checks_ownership_and_delivers_once(tmp_path, action):
    fx = ServerFixture(tmp_path, workflow_mode="3")
    try:
        (fx.workspace_dir / "guard.txt").write_text("unchanged")
        sid, path = await new_session(fx)
        other_sid, other_path = await new_session(fx, "cmd_unrelated_session")
        outside = await send(fx, other_sid, other_path, "outside", "Foreign user input.")
        source = await send(fx, sid, path, "correction", CORRECTION)
        run_id, release, held_providers = await start_parallel(fx, sid, path)
        if action == "resume_with_input":
            running = (await wait_for_run(fx.client, run_id, "running"))["run"]
            await panel_control(fx, path, running, "pause", "cmd_pause_target")
            await wait_for_run(fx.client, run_id, "paused")
        selection = await target_for(fx, sid, run_id, action)
        selection["source_record_id"] = source["user_record_id"]
        before = await fx.on_core(lambda: workflow_facts(fx))

        def find_assistant():
            return next(
                record.record_id
                for record in fx.host.context.journal.load_records(fx.workspace_id, sid)
                if record.payload.get("role") == "assistant"
            )

        nonuser = await fx.on_core(find_assistant)
        sibling = await target_for(fx, sid, run_id, action, "reader_1")
        for key, fields in (
            ("sibling-segment", {"segment_id": sibling["segment_id"]}),
            ("old-segment", {"segment_id": "wseg_old"}),
            ("old-version", {"expected_row_version": selection["expected_row_version"] - 1}),
            ("foreign-source", {"source_record_id": outside["user_record_id"]}),
            ("non-user-source", {"source_record_id": nonuser}),
        ):
            assert not await chat_proposal(
                fx, sid, path, key, "workflow_control", selection=selection | fields
            )
        forbidden = await fx.client.post(
            other_path + "/workflow-operations",
            {
                **selection,
                "source_record_id": outside["user_record_id"],
            },
        )
        assert forbidden.status == 404, forbidden.body
        assert await fx.on_core(lambda: workflow_facts(fx)) == before

        (rejected,) = await chat_proposal(
            fx, sid, path, "reject-target", "workflow_control", selection=selection
        )
        assert rejected["state"] == "pending" and rejected["input_preview"] == CORRECTION
        assert await fx.on_core(lambda: workflow_facts(fx)) == before
        assert (await resolve(fx, path, rejected, "reject"))["state"] == "rejected"
        assert await fx.on_core(lambda: workflow_facts(fx)) == before

        if action == "resume_with_input":
            (stale,) = await chat_proposal(
                fx, sid, path, "old-generation", "workflow_control", selection=selection
            )

            def next_generation_before_readmission():
                transitions = fx.host.context.runtime.transitions
                transitions.request_resume(run_id, command_id="cmd_first_continuation")
                transitions.request_pause(run_id, command_id="cmd_next_pause")
                assert transitions.complete_drain(run_id).status.value == "paused"

            await fx.host.execute_command(next_generation_before_readmission)
            before = await fx.on_core(lambda: workflow_facts(fx))
            assert (await resolve(fx, path, stale, "confirm"))["state"] == "stale"
            assert await fx.on_core(lambda: workflow_facts(fx)) == before
            selection = await target_for(fx, sid, run_id, action) | {
                "source_record_id": source["user_record_id"]
            }

        (pending,) = await chat_proposal(
            fx, sid, path, "apply-target", "workflow_control", selection=selection
        )
        assert pending["target_id"] == run_id
        assert pending["target_row_version"] == selection["expected_row_version"]
        assert pending["node_run_id"] == selection["node_run_id"]
        assert pending["segment_id"] == selection["segment_id"]
        assert pending["source_record_ids"] == [source["user_record_id"]]
        if action == "resume_with_input":
            assert pending["control_generation"] > stale["control_generation"]
        assert await fx.on_core(lambda: workflow_facts(fx)) == before

        bank_offset = len(fx.bank.providers)
        assert (await resolve(fx, path, pending, "confirm"))["state"] == "applied"
        await fx.on_core(release.set)
        completed = await wait_for_run(fx.client, run_id, "completed")
        durable = await fx.on_core(lambda: workflow_facts(fx))
        assert (await resolve(fx, path, pending, "confirm"))["state"] == "applied"
        assert await fx.on_core(lambda: workflow_facts(fx)) == durable
        leaf_providers = [*held_providers, *fx.bank.providers[bank_offset:]]
        terminal = await fx.client.post(
            path + "/workflow-operations",
            {
                "action": "pause",
                "command_id": "cmd_terminal_refused",
                "workflow_run_id": run_id,
                "expected_row_version": completed["run"]["row_version"],
            },
        )
        assert terminal.status == 409 and terminal.json()["error"]["code"] == "stale"
        cards_before = await operations(fx, path + "/workflow-operations")
        fx.bank.scripts.append([["The run is complete. Pause is unavailable."]])
        await send(fx, sid, path, "model-refusal", "Pause the completed run.")
        assert await operations(fx, path + "/workflow-operations") == cards_before
        after = await fx.on_core(lambda: workflow_facts(fx))
        assert after["runs"].keys() == {run_id}
        assert after["files"] == before["files"]
        assert after["steers"] - before["steers"] == int(action == "steer")
        deliveries = [
            item
            for item in await operations(fx, path + "/workflow-operations")
            if item["command_id"] == pending["command_id"]
        ]
        assert deliveries[0]["input_delivery"] == "consumed"

        # Provider requests demonstrate delivery rather than just queued input.
        recipients = [
            provider
            for provider in leaf_providers
            if any(
                message.role == "user" and message.content == CORRECTION
                for call in provider.stream_calls
                for message in call
            )
        ]
        (recipient,) = recipients
        assert (
            sum(
                message.role == "user" and message.content == CORRECTION
                for call in recipient.stream_calls
                for message in call
            )
            == 1
        )
        assert any(
            "Inspect area 0" in getattr(message, "content", "")
            for call in recipient.stream_calls
            for message in call
            if isinstance(getattr(message, "content", None), str)
        )
        assert {item["node"]["node_id"]: item["node"]["status"] for item in completed["nodes"]} == {
            "reader_0": "completed",
            "reader_1": "completed",
            "summary": "completed",
        }
        assert doctor(fx) == "ok"
    finally:
        fx.close()

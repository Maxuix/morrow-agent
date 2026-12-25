"""Pause/continue/cancel repair: control contract and end-to-end repro harness.

Plan: docs/reviews/workflow-pause-continue-repair-plan-2026-09-09.md (steps A/B).
Every Provider is scripted; model-call synchronization uses a durable gate
(Core-loop ``asyncio.Event``) instead of wall-clock sleeps.
"""

from __future__ import annotations

import asyncio
import json
import threading

import pytest

from test_stage8_chat_submission import drain, new_session
from test_stage8_core_api import ServerFixture
from test_workflow_task_planning import request, spec

# A node whose scripted reply is this sentinel parks until the test releases it.
GATE_SENTINEL = "GATED_NODE_REPLY"


class ModelGate:
    """Deterministic model-call gate shared between the test and the Core loop."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self._release: asyncio.Event | None = None

    def bind(self) -> None:
        """Create the release event on the Core loop (inside a Core callback)."""

        if self._release is None:
            self._release = asyncio.Event()

    async def wait(self) -> None:
        # The event is created on the Core loop at first use: the node's model
        # request may already be in flight before the test can bind the gate.
        self.bind()
        self.entered.set()
        await self._release.wait()

    def release(self) -> None:
        assert self._release is not None
        self._release.set()


class RepairFixture:
    """A three-node plan whose first node blocks until the gate is released."""

    def __init__(self, tmp_path, nodes=("one", "two", "three")) -> None:
        self.nodes = tuple(nodes)
        self.gate = ModelGate()
        scripts = [[[json.dumps(spec(*self.nodes))]]]
        scripts.append([[GATE_SENTINEL]])
        scripts.extend([[f"{name} done"]] for name in self.nodes[1:])
        self.holder: dict = {}
        self.fx = ServerFixture(tmp_path, scripts=scripts, on_create=self._on_create)
        # ServerFixture stores carry workflow_node_segments/workflow_pause_points
        # natively; no manual schema construction is needed here.
        self.holder["fx"] = self.fx

    def _on_create(self, _count: int) -> None:
        fixture = self.holder.get("fx")
        if fixture is None:
            return
        provider = fixture.bank.providers[-1]
        if provider.responses != [[GATE_SENTINEL]]:
            return
        original = provider.stream

        async def stream(*args, **kwargs):
            await self.gate.wait()
            async for event in original(*args, **kwargs):
                yield event

        provider.stream = stream

    def close(self) -> None:
        self.fx.close()

    async def bind_gate(self) -> None:
        await self.fx.on_core(self.gate.bind)

    async def release_gate(self) -> None:
        await self.fx.on_core(self.gate.release)

    async def wait_entered(self) -> None:
        for _ in range(4000):
            if self.gate.entered.is_set():
                return
            await asyncio.sleep(0)
        raise AssertionError("the gated node never reached its model request")

    async def plan(self):
        sid, root = await new_session(self.fx)
        reply = await self.fx.client.post(root + "/task-plan", request(sid, command_id="cmd_plan"))
        assert reply.status == 200 and reply.json()["status"] == "succeeded", reply.body
        return sid, root

    async def view(self, root):
        response = await self.fx.client.get(root + "/task-plan")
        assert response.status == 200, response.body
        return response.json()

    async def start(self, sid, root, *, key="cmd_start"):
        execution = (await self.view(root))["execution"]
        response = await self.fx.client.post(
            root + "/task-plan/start",
            {
                "command_id": key,
                "session_id": sid,
                "draft_id": execution["draft_id"],
                "draft_version": execution["draft_version"],
                "execution_digest": execution["digest"],
                "action_source": "button",
                "interaction_id": "message1",
            },
        )
        assert response.status == 200, response.body
        return response.json()["run"]["workflow_run_id"]

    async def pause(self, sid, root, *, key="cmd_pause", expected=None):
        run = (await self.view(root))["run"]
        body = {
            "command_id": key,
            "session_id": sid,
            "workflow_run_id": run["workflow_run_id"],
            "expected_row_version": expected if expected is not None else run["row_version"],
        }
        return await self.fx.client.post(root + "/task-plan/pause", body)

    async def cancel(self, run_id, *, key="cmd_cancel"):
        return await self.fx.client.post(f"/v1/workflow-runs/{run_id}/cancel", {"command_id": key})

    async def wait_status(self, root, *statuses):
        for _ in range(600):
            view = await self.view(root)
            run = view["run"]
            if run is not None and run["status"] in statuses:
                return view
            await asyncio.sleep(0)
        raise AssertionError(f"run never reached {statuses}")

    async def counts(self):
        def read():
            backend = self.fx.host.context.journal._backend
            return {
                "runs": backend.read_one("SELECT count(*) FROM workflow_runs", ())[0],
                "agent_runs": backend.read_one("SELECT count(*) FROM agent_runs", ())[0],
            }

        return await self.fx.on_core(read)


@pytest.fixture
def repair(tmp_path):
    fixture = RepairFixture(tmp_path)
    yield fixture
    fixture.close()


async def _start_request(repair, sid, url, command_id="cmd_start"):
    execution = (await repair.view(url))["execution"]
    return {
        "command_id": command_id,
        "session_id": sid,
        "draft_id": execution["draft_id"],
        "draft_version": execution["draft_version"],
        "execution_digest": execution["digest"],
        "action_source": "button",
        "interaction_id": "message1",
    }


async def test_plan_start_is_consumed_once_and_keeps_its_paused_root(repair):
    from morrow.core.store import StorageError

    sid, url = await repair.plan()
    request = await _start_request(repair, sid, url)
    endpoint = url + "/task-plan/start"
    replies = await asyncio.gather(
        repair.fx.client.post(endpoint, request),
        repair.fx.client.post(endpoint, {**request, "command_id": "cmd_competing_start"}),
    )
    assert sorted(reply.status for reply in replies) == [200, 409]
    winner = next(i for i, reply in enumerate(replies) if reply.status == 200)
    command = request if winner == 0 else {**request, "command_id": "cmd_competing_start"}
    run_id = replies[winner].json()["run"]["workflow_run_id"]
    try:
        await repair.wait_entered()
        duplicate = await repair.fx.client.post(
            endpoint, {**request, "command_id": "cmd_while_running"}
        )
        assert duplicate.status == 409, duplicate.body
        assert (await repair.pause(sid, url)).status == 200
        await repair.release_gate()
        await repair.wait_status(url, "paused")
        duplicate = await repair.fx.client.post(
            endpoint, {**request, "command_id": "cmd_while_paused"}
        )
        assert duplicate.status == 409, duplicate.body
        replay = await repair.fx.client.post(endpoint, command)
        assert replay.status == 200 and replay.json()["replayed"] is True
        assert replay.json()["run"]["workflow_run_id"] == run_id

        def verify():
            journal = repair.fx.host.context.journal
            ws = repair.fx.workspace_id
            (run,) = journal.workflows.list_runs(ws)
            root = journal.get_task_run(ws, run.root_task_run_id)
            assert (run.status.value, root.status.value) == ("paused", "open")
            with pytest.raises(StorageError, match="owned by Workflow"):
                journal.require_user_task(ws, root.task_run_id)

        await repair.fx.on_core(verify)
    finally:
        await repair.release_gate()


@pytest.mark.parametrize("with_attachment", [False, True])
async def test_fresh_plan_can_be_generated_after_consuming_an_initial_binding(
    repair, with_attachment
):
    from test_stage8_attachments import upload

    sid, url = await repair.plan()
    original = (await repair.view(url))["binding"]
    try:
        await repair.start(sid, url)
        await repair.wait_entered()
        await repair.release_gate()
        await repair.wait_status(url, "completed")
        current = await repair.view(url)
        assert current["execution"]["allowed"] is False
        assert current["execution"]["binding_started"] is True
        attachment = []
        if with_attachment:

            async def attach():
                return await upload(
                    repair.fx.host.context.chat.attachments, b"New requirements", sid=sid
                )

            attachment = [(await repair.fx.host.execute_preparation(attach))["reference"]]
        new_task = {
            "task": {"objective": "Review a new independent task"},
            "attachments": attachment,
        }
        repair.fx.bank.scripts.append([[json.dumps(spec("new_work"))]])
        response = await repair.fx.client.post(
            url + "/task-plan",
            request(
                sid,
                command_id="cmd_new_plan",
                base_draft_version=0,
                **new_task,
            ),
        )
        assert response.status == 200 and response.json()["status"] == "succeeded", response.body
        latest = await repair.view(url)
        assert latest["binding"]["planning_binding_id"] != original["planning_binding_id"]
        assert latest["execution"]["allowed"] is True
        assert latest["execution"]["binding_started"] is False
        assert latest["run"]["workflow_run_id"] == current["run"]["workflow_run_id"]
        assert "start" in latest["allowed_actions"]
        assert latest["control"]["start_available"] is True
        assert latest["control"]["state"] == "draft"
        repair.fx.bank.scripts.append([[json.dumps(spec("revised_work"))]])
        revised = await repair.fx.client.post(
            url + "/task-plan",
            request(
                sid,
                command_id="cmd_revise_new_plan",
                operation="revise",
                planning_binding_id=latest["binding"]["planning_binding_id"],
                base_draft_version=latest["draft"]["draft"]["row_version"],
                **new_task,
            ),
        )
        assert revised.status == 200 and revised.json()["status"] == "succeeded", revised.body
        repair.fx.bank.scripts.append(["second run complete"])
        other_run_id = await repair.start(sid, url, key="cmd_start_second_plan")
        assert other_run_id != current["run"]["workflow_run_id"]
        completed = await repair.wait_status(url, "completed")
        assert completed["run"]["workflow_run_id"] == other_run_id
    finally:
        await repair.release_gate()


async def test_second_plan_control_follows_generation_and_blocked_draft(repair):
    from morrow.core.workflows.planning import PlanWorkflowRequest

    sid, path = await repair.plan()
    prior_run_id = await repair.start(sid, path)
    await repair.wait_entered()
    await repair.release_gate()
    await repair.wait_status(path, "completed")
    body = request(
        sid, command_id="cmd_second_pending", task={"objective": "Inspect the calculator."}
    )
    planning = repair.fx.host.context.chat.planning
    prepared = await repair.fx.on_core(
        lambda: planning.begin(PlanWorkflowRequest.model_validate(body))
    )
    pending = await repair.view(path)
    assert pending["generation"]["status"] in {"queued", "running"}
    assert pending["run"]["workflow_run_id"] == prior_run_id
    assert pending["control"]["state"] == "generating"
    assert pending["control"]["repair_available"] is False

    await repair.fx.on_core(lambda: planning.fail(prepared, "unavailable", ("fixture",)))
    failed = await repair.view(path)
    assert failed["control"]["state"] == "generate_failed"
    assert failed["control"]["allowed_intents"] == ["ordinary_send"]

    repair.fx.bank.scripts.append([[json.dumps(spec("new_work"))]])
    reply = await repair.fx.client.post(
        path + "/task-plan", {**body, "command_id": "cmd_second_retry"}
    )
    assert reply.status == 200 and reply.json()["status"] == "succeeded", reply.body
    latest = await repair.view(path)
    draft = latest["draft"]["draft"]
    source = draft["source"]
    source["nodes"][0]["access_mode"] = "write"
    edited = await repair.fx.client.post(
        path + "/task-plan/edit",
        {
            "binding_id": latest["binding"]["planning_binding_id"],
            "expected_version": draft["row_version"],
            "command_id": "cmd_second_edit",
            "source": source,
        },
    )
    assert edited.status == 200, edited.body
    blocked = await repair.view(path)
    assert not blocked["execution"]["allowed"]
    assert blocked["control"]["state"] == "draft"
    assert blocked["control"]["start_available"] is False
    assert blocked["control"]["repair_available"] is False


async def test_failed_plan_admission_rolls_back_new_root(repair, monkeypatch):
    from morrow.application.tasks import TaskService
    from morrow.core.workflows.planning import StartWorkflowPlanRequest

    sid, url = await repair.plan()
    request = StartWorkflowPlanRequest.model_validate(await _start_request(repair, sid, url))

    def verify():
        context = repair.fx.host.context
        journal = context.journal
        ws = repair.fx.workspace_id
        tasks = TaskService(
            journal=journal, workspace_id=ws, id_source=context.application.id_source
        )
        original_root = tasks.new_task(sid, command_id="cmd_root_before_start").task.task_run_id
        tasks.cancel(original_root, command_id="cmd_close_before_start")
        before = journal.list_task_runs(ws, sid)
        before_session = journal.get_session(ws, sid)

        def fail_after_root_creation(run, _nodes):
            assert run.root_task_run_id != original_root
            assert journal.get_task_run(ws, run.root_task_run_id) is not None
            raise RuntimeError("injected admission failure")

        with monkeypatch.context() as patch:
            patch.setattr(journal.workflows, "create_run", fail_after_root_creation)
            with pytest.raises(RuntimeError, match="injected admission failure"):
                context.chat.admission.start(request)
        assert journal.list_task_runs(ws, sid) == before
        assert journal.get_session(ws, sid) == before_session
        assert journal.get_application_command_receipt(ws, request.command_id) is None
        assert context.chat.admission.preview(sid).allowed

    await repair.fx.on_core(verify)


async def test_control_projection_exposes_state_and_allowed_intents(repair):
    sid, root = await repair.plan()
    draft = await repair.view(root)
    assert draft["control"]["state"] == "draft"
    assert draft["control"]["start_available"] is True
    assert "start" in draft["control"]["allowed_intents"]
    assert draft["control"]["resume_available"] is False

    run_id = await repair.start(sid, root)
    await repair.bind_gate()
    running = await repair.wait_status(root, "running")
    assert running["control"]["state"] == "running"
    assert running["control"]["target"]["workflow_run_id"] == run_id
    assert running["control"]["target"]["run_row_version"] == running["run"]["row_version"]
    assert set(running["control"]["allowed_intents"]) >= {"pause_run", "cancel_run", "steer"}
    assert "resume_run" not in running["control"]["allowed_intents"]

    paused = await repair.pause(sid, root)
    assert paused.status == 200, paused.body
    draining = await repair.view(root)
    assert draining["control"]["state"] == "draining"
    assert draining["control"]["resume_available"] is True
    assert "resume_run" in draining["control"]["allowed_intents"]


async def test_recovery_status_projects_workflow_owner_after_pause(repair):
    sid, root = await repair.plan()
    run_id = await repair.start(sid, root)
    await repair.bind_gate()
    await repair.wait_entered()

    assert (await repair.pause(sid, root)).status == 200
    await repair.release_gate()
    await repair.wait_status(root, "paused")

    response = await repair.fx.client.get(root + "/recovery/status")
    assert response.status == 200, response.body
    status = response.json()
    assert status["display_state"] == "paused"
    assert status["owner"] == "workflow"
    assert status["opaque_target_kind"] == "workflow_run"
    assert status["opaque_target"] == run_id
    assert status["allowed_actions"] == ["continue", "new_session"]
    assert status["decision_required"] is False

    replay = await repair.fx.client.get(root + "/recovery/status")
    assert replay.json()["revision"] == status["revision"]

    _other_sid, other_root = await new_session(repair.fx, "cmd_other_recovery")
    outside = await repair.fx.client.post(
        other_root + f"/workflow-recovery/{run_id}",
        {
            "command_id": "cmd_outside_recovery",
            "report_id": "rrp_other",
            "resolution": "acknowledge",
        },
    )
    assert outside.status == 404, outside.body


async def test_true_pause_then_continue_resumes_the_same_run(repair):
    """running → real pause interrupts the node's turn → continue resumes in place.

    Updated for P03/P04 (D02/D04): the user pause interrupts the gated model
    request inside the node; the node parks at its suspended segment and the
    continue word resumes the same run, node, Session and TaskRun with a new
    execution segment — the run never restarts and nothing is cancelled.
    """

    sid, root = await repair.plan()
    run_id = await repair.start(sid, root)
    await repair.bind_gate()
    await repair.wait_entered()

    paused = await repair.pause(sid, root, expected=None)
    assert paused.status == 200, paused.body
    assert paused.json()["run"]["pause_requested"] is True

    # The gated model request is interrupted before its first token; the run
    # settles to paused with the node still open at its suspended segment.
    await repair.release_gate()
    settled = await repair.wait_status(root, "paused")
    assert settled["run"]["workflow_run_id"] == run_id
    assert [node["status"] for node in settled["run"]["nodes"]][0] == "running"

    continued = await repair.fx.client.post(
        root + "/task-plan/resume",
        {
            "command_id": "cmd_continue",
            "session_id": sid,
            "workflow_run_id": run_id,
            "expected_row_version": settled["run"]["row_version"],
        },
    )
    assert continued.status == 200, continued.body
    assert continued.json()["run"]["workflow_run_id"] == run_id

    finished = await repair.wait_status(root, "completed")
    assert finished["run"]["workflow_run_id"] == run_id
    assert [node["status"] for node in finished["run"]["nodes"]] == [
        "completed",
        "completed",
        "completed",
    ]
    await drain(repair.fx, sid)


@pytest.mark.parametrize("failure", [None, "budget_exhausted", "blocking_recovery"])
async def test_durable_cancel_wins_over_interruption_or_budget_and_preserves_recovery(
    repair, monkeypatch, failure
):
    from types import SimpleNamespace

    sid, path = await repair.plan()
    run_id = await repair.start(sid, path)
    await repair.wait_entered()
    assert (await repair.pause(sid, path)).status == 200
    await repair.release_gate()
    await repair.wait_status(path, "paused")

    def settle():
        ctx = repair.fx.host.context
        ws = repair.fx.workspace_id
        (node, *_) = ctx.journal.workflows.list_nodes(ws, run_id)
        settlement = ctx.runtime.scheduler.settlement
        assert settlement.latest_interruption(node.conversation_session_id) is not None
        ctx.runtime.transitions.set_pending_user_cancel(run_id)
        if failure == "blocking_recovery":
            report = SimpleNamespace(items=(SimpleNamespace(blocking=True),))
            monkeypatch.setattr(settlement, "leaf_report", lambda _: report)
        else:
            monkeypatch.setattr(
                ctx.runtime.transitions,
                "request_pause",
                lambda *_, **__: pytest.fail("cancellation must not request another pause"),
            )
        outcome = settlement.settle(run_id, node, failure, False)
        run = ctx.journal.workflows.get_run(ws, run_id)
        if failure == "blocking_recovery":
            assert (outcome, run.status.value, run.pending_terminal_intent) == (
                "blocked",
                "blocked",
                "user_cancel",
            )
        else:
            assert (outcome, run.status.value) == ("terminal", "cancelled")

    await repair.fx.on_core(settle)


async def test_user_cancel_closes_the_leaf_turn_task_run_and_metrics(repair):
    """模型等待中取消：叶子 turn/TaskRun/metrics、NodeRun、root run 终态一致。"""

    sid, root = await repair.plan()
    run_id = await repair.start(sid, root)
    await repair.bind_gate()
    await repair.wait_entered()

    assert (await repair.cancel(run_id)).status == 200
    await repair.release_gate()
    await repair.wait_status(root, "cancelled")

    def facts():
        journal = repair.fx.host.context.journal
        workspace = repair.fx.workspace_id
        run = journal.workflows.get_run(workspace, run_id)
        root_task = journal.get_task_run(workspace, run.root_task_run_id)
        nodes = []
        for node in journal.workflows.list_nodes(workspace, run_id):
            leaf = (
                journal.get_task_run(workspace, node.leaf_task_run_id)
                if node.leaf_task_run_id
                else None
            )
            nodes.append(
                {
                    "node": node.status.value,
                    "leaf": leaf.status.value if leaf is not None else None,
                    "open_turn": (
                        journal.has_open_turn_submission(workspace, node.conversation_session_id)
                        if node.conversation_session_id
                        else None
                    ),
                    "metrics": (
                        journal.get_agent_run_terminal_metrics(workspace, node.agent_run_id)
                        if node.agent_run_id
                        else None
                    ),
                }
            )
        return {"run": run.status.value, "root": root_task.status.value, "nodes": nodes}

    data = await repair.fx.on_core(facts)
    assert data["run"] == "cancelled", data
    assert data["root"] == "cancelled", data
    assert all(item["node"] == "cancelled" for item in data["nodes"]), data
    admitted = [item for item in data["nodes"] if item["leaf"] is not None]
    assert admitted, data
    assert all(item["leaf"] == "cancelled" for item in admitted), data
    assert all(item["open_turn"] is False for item in admitted), data
    assert all(item["metrics"] is not None for item in admitted), data


async def activity_snapshot(fixture, root):
    response = await fixture.client.get(root + "/snapshot?activity_schema=1")
    assert response.status == 200, response.body
    return response.json()


async def test_planning_attempts_are_distinct_and_never_left_running(tmp_path):
    """规划三次 attempt：三个不冲突 identity，owner 结束后无 active 幽灵项。"""

    scripts = [
        ["not json"],
        ["not json"],
        [[json.dumps(spec("work"))]],
        [["work done"]],
    ]
    fx = ServerFixture(tmp_path, scripts=scripts)
    try:
        sid, root = await new_session(fx)
        reply = await fx.client.post(root + "/task-plan", request(sid, command_id="cmd_plan"))
        assert reply.status == 200, reply.body
        assert reply.json()["status"] == "succeeded", reply.body
        operation_id = reply.json()["planning_operation_id"]

        snapshot = await activity_snapshot(fx, root)
        models = [
            item
            for item in snapshot["activities"]
            if (item.get("identity") or {}).get("planning_operation_id") == operation_id
        ]
        assert [item["activity_id"] for item in models] == [
            f"act_model_plop_{operation_id}_1",
            f"act_model_plop_{operation_id}_2",
            f"act_model_plop_{operation_id}_3",
        ], models
        assert all(item["ended_at"] is not None for item in models), models
        assert all(item["state"] in {"succeeded", "failed", "cancelled"} for item in models), models
        assert [item["revision"] for item in models] == [2, 2, 2], models
    finally:
        fx.close()


async def test_cancel_leaves_no_running_activity(repair):
    """取消后同一 session 不再有活动显示为运行中，已完成工具保持原结果。"""

    sid, root = await repair.plan()
    run_id = await repair.start(sid, root)
    await repair.bind_gate()
    await repair.wait_entered()
    assert (await repair.cancel(run_id)).status == 200
    await repair.release_gate()
    await repair.wait_status(root, "cancelled")
    await drain(repair.fx, sid)

    snapshot = await activity_snapshot(repair.fx, root)
    items = snapshot["activities"]
    assert items, snapshot
    assert all(item["ended_at"] is not None for item in items), items
    assert all(item["state"] not in {"running", "preparing", "waiting"} for item in items), items


async def test_activity_snapshot_reconciles_terminal_owner(repair):
    """旧内存 activity 漏过实时结束事件时，snapshot 仍按所属运行终态收束（S3.6）。"""

    sid, root = await repair.plan()
    run_id = await repair.start(sid, root)
    await repair.bind_gate()
    await repair.wait_entered()
    assert (await repair.cancel(run_id)).status == 200
    await repair.release_gate()
    await repair.wait_status(root, "cancelled")

    def seed():
        streams = repair.fx.host.context.chat.streams
        streams.activity_upsert(
            sid,
            {
                "schema_version": 1,
                "activity_id": "act_model_orphan_1",
                "revision": 1,
                "kind": "model",
                "state": "running",
                "origin": "agent_loop",
                "identity": {
                    "workspace_id": repair.fx.workspace_id,
                    "root_session_id": sid,
                    "source_session_id": sid,
                    "workflow_run_id": run_id,
                },
                "payload": {"kind": "model", "stage": "awaiting_model"},
                "started_at": "2026-09-09T00:00:00+00:00",
                "updated_at": "2026-09-09T00:00:00+00:00",
                "ended_at": None,
                "last_activity_at": None,
                "safe_title": "等待模型响应",
                "safe_summary": None,
                "preview_ref": None,
                "truncated": False,
                "availability": "none",
            },
        )

    await repair.fx.on_core(seed)
    snapshot = await activity_snapshot(repair.fx, root)
    orphan = next(
        item for item in snapshot["activities"] if item["activity_id"] == "act_model_orphan_1"
    )
    assert orphan["state"] == "cancelled", orphan
    assert orphan["ended_at"] is not None, orphan
    assert orphan["revision"] == 2, orphan

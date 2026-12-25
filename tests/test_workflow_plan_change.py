"""Task-plan pause and change-mode binding: durable drain, no in-place rewrite."""

import json

import pytest

from morrow.core.application import (
    ApplicationError,
    ApplicationErrorCode,
)
from morrow.core.domain import derived_command_id
from test_stage8_chat_submission import new_session
from test_stage8_core_api import ServerFixture, wait_for_run
from test_workflow_pause_continue_repair import RepairFixture
from test_workflow_task_planning import request, spec


def _plan_scripts(*nodes):
    return [[[json.dumps(spec(*nodes))]]]


async def _planned(tmp_path, *nodes):
    fx = ServerFixture(tmp_path, scripts=_plan_scripts(*nodes))
    sid, root = await new_session(fx)
    reply = await fx.client.post(root + "/task-plan", request(sid, command_id="cmd_plan"))
    assert reply.status == 200 and reply.json()["status"] == "succeeded", reply.body
    view = (await fx.client.get(root + "/task-plan")).json()
    return fx, sid, root, view


def _start_body(sid, view, key="cmd_start"):
    execution = view["execution"]
    return {
        "command_id": key,
        "session_id": sid,
        "draft_id": execution["draft_id"],
        "draft_version": execution["draft_version"],
        "execution_digest": execution["digest"],
        "action_source": "button",
        "interaction_id": "message1",
    }


def _control_body(sid, run, key):
    return {
        "command_id": key,
        "session_id": sid,
        "workflow_run_id": run["workflow_run_id"],
        "expected_row_version": run["row_version"],
    }


def _change_body(sid, run, key):
    return {
        **_control_body(sid, run, key),
        "origin_interaction_id": "message_change",
        "action_source": "button",
    }


@pytest.mark.asyncio
async def test_patch_access_guard_honors_read_only_task_contract(tmp_path, monkeypatch):
    from morrow.core.workflows.planning import StartWorkflowPlanRequest

    fx = ServerFixture(tmp_path, scripts=_plan_scripts("work"))
    try:
        sid, path = await new_session(fx)
        planned = await fx.client.post(
            path + "/task-plan",
            request(
                sid, task={"objective": "Inspect calculator.py.", "constraints": ["Read-only"]}
            ),
        )
        assert planned.status == 200, planned.body
        ctx = fx.host.context
        monkeypatch.setattr(ctx.workflow_drivers, "reconcile", lambda *_: None)
        view = (await fx.client.get(path + "/task-plan")).json()

        def check_access():
            start = StartWorkflowPlanRequest.model_validate(_start_body(sid, view))
            run = ctx.chat.admission.start(start).run
            revision = ctx.journal.workflows.get_revision(fx.workspace_id, run.workflow_revision_id)
            (node,) = revision.nodes
            guard = ctx.runtime.patches.access_guard
            guard(run, (node,))
            with pytest.raises(ApplicationError, match="Read-only task") as rejected:
                guard(run, (node.model_copy(update={"access_mode": "write"}),))
            assert rejected.value.code == ApplicationErrorCode.STALE

        await fx.on_core(check_access)
    finally:
        fx.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["change", "repair"])
async def test_run_authority_honors_exact_write_confirmation_and_current_constraints(
    tmp_path, monkeypatch, mode
):
    fx = ServerFixture(tmp_path, scripts=_plan_scripts("work"))
    try:
        sid, path = await new_session(fx)
        planned = await fx.client.post(
            path + "/task-plan", request(sid, task={"objective": "Inspect the calculator."})
        )
        assert planned.status == 200, planned.body
        before = (await fx.client.get(path + "/task-plan")).json()
        draft = before["draft"]["draft"]
        source = draft["source"]
        source["nodes"][0]["access_mode"] = "write"
        edited = await fx.client.post(
            path + "/task-plan/edit",
            {
                "binding_id": before["binding"]["planning_binding_id"],
                "expected_version": draft["row_version"],
                "command_id": "cmd_confirm_authority",
                "source": source,
                "confirm_write_access": True,
            },
        )
        assert edited.status == 200, edited.body
        confirmed = (await fx.client.get(path + "/task-plan")).json()
        ctx = fx.host.context
        monkeypatch.setattr(ctx.workflow_drivers, "reconcile", lambda *_: None)
        projection = await fx.on_core(
            lambda: ctx.chat.workflow_operations.drafts.view(
                sid, confirmed["execution"]["draft_id"]
            )
        )
        assert projection["access_mode"] == "write"
        started = await fx.client.post(path + "/task-plan/start", _start_body(sid, confirmed))
        assert started.status == 200, started.body
        run = started.json()["run"]

        async def prepare(run, attempt, *, access="write"):
            run_id = run["workflow_run_id"]
            body = _change_body(sid, run, f"cmd_prepare_authority_{attempt}")
            if mode == "repair":
                cancelled = await fx.on_core(lambda: ctx.runtime.finalizer.finalize_cancel(run_id))
                body["expected_row_version"] = cancelled.row_version
            prepared = await fx.client.post(path + "/task-plan/" + mode, body)
            assert prepared.status == 200, prepared.body
            assert prepared.json()["binding"]["context_ref"]["task_access_mode"] == access
            view = (await fx.client.get(path + "/task-plan")).json()
            assert view["execution"]["allowed"], view["execution"]
            if mode == "repair":
                action = "/start"
                final_body = _start_body(sid, view, f"cmd_start_repaired_authority_{attempt}")
            else:
                action = "/apply-change"
                final_body = {
                    "command_id": f"cmd_apply_authority_{attempt}",
                    "session_id": sid,
                    "decision": "accept_change",
                    "action_source": "button",
                    "interaction_id": f"message_apply_{attempt}",
                    "candidate_digest": view["candidate"]["digest"],
                    "expected_parent_row_version": view["run"]["row_version"],
                }
            return action, final_body, view["draft"]["draft"]["draft_id"]

        action, first_body, _ = await prepare(run, 1)
        accepted = await fx.client.post(path + "/task-plan" + action, first_body)
        assert accepted.status == 200, accepted.body
        child = accepted.json()["run" if mode == "repair" else "child"]
        action, final_body, draft_id = await prepare(child, 2)
        profiles = fx.app.project_store
        current = profiles.load_profile(fx.workspace_id)
        profile = current.value.profile.model_copy(update={"constraints": ["Read-only workspace"]})
        assert (
            profiles.write_profile(
                fx.workspace_id, profile, expected_revision=current.revision
            ).status.value
            == "ok"
        )
        blocked = (await fx.client.get(path + "/task-plan")).json()
        assert blocked["execution"]["blockers"] == ["invalid"], blocked["execution"]
        projection = await fx.on_core(
            lambda: ctx.chat.workflow_operations.drafts.view(sid, draft_id)
        )
        assert projection["access_mode"] == "read"
        rejected = await fx.client.post(path + "/task-plan" + action, final_body)
        assert rejected.status in {400, 409}, rejected.body
        assert len(await fx.on_core(lambda: ctx.journal.workflows.list_runs(fx.workspace_id))) == 2

        if mode == "change":
            endpoint = path + "/task-plan/apply-change"
            discarded = await fx.client.post(
                endpoint,
                {**final_body, "command_id": "cmd_discard_change", "decision": "reject_change"},
            )
            assert discarded.status == 200, discarded.body
            prepared = await fx.client.post(
                path + "/task-plan/change",
                _change_body(sid, blocked["run"], "cmd_prepare_under_read_constraint"),
            )
            assert prepared.status == 200, prepared.body
            assert "Read-only workspace" in prepared.json()["binding"]["context_ref"]["constraints"]
            frozen = (await fx.client.get(path + "/task-plan")).json()
            draft = frozen["draft"]["draft"]
            draft["source"]["nodes"][0]["access_mode"] = "read"
            edited = await fx.client.post(
                path + "/task-plan/edit",
                {
                    "binding_id": frozen["binding"]["planning_binding_id"],
                    "expected_version": draft["row_version"],
                    "command_id": "cmd_edit_under_read_constraint",
                    "source": draft["source"],
                },
            )
            assert edited.status == 200, edited.body
            read_view = (await fx.client.get(path + "/task-plan")).json()
            accepted = await fx.client.post(
                endpoint,
                {
                    **final_body,
                    "command_id": "cmd_apply_under_read_constraint",
                    "candidate_digest": read_view["candidate"]["digest"],
                    "expected_parent_row_version": read_view["run"]["row_version"],
                },
            )
            assert accepted.status == 200, accepted.body
            latest = profiles.load_profile(fx.workspace_id)
            assert (
                profiles.write_profile(
                    fx.workspace_id, current.value.profile, expected_revision=latest.revision
                ).status.value
                == "ok"
            )
            await prepare(accepted.json()["child"], 3, access="read")
            view = (await fx.client.get(path + "/task-plan")).json()
            assert "Read-only workspace" in view["binding"]["context_ref"]["constraints"]
    finally:
        fx.close()


async def test_read_only_change_draft_can_be_fixed_one_node_at_a_time(tmp_path, monkeypatch):
    fx, sid, root, view = await _planned(tmp_path, "work", "later")
    try:
        endpoint = root + "/task-plan"

        async def edit(view, source, key, *, confirm_write_access=False):
            response = await fx.client.post(
                endpoint + "/edit",
                {
                    "binding_id": view["binding"]["planning_binding_id"],
                    "expected_version": view["draft"]["draft"]["row_version"],
                    "command_id": key,
                    "source": source,
                    "confirm_write_access": confirm_write_access,
                },
            )
            assert response.status == 200, response.body
            return (await fx.client.get(endpoint)).json()

        source = view["draft"]["draft"]["source"]
        for node in source["nodes"]:
            node["access_mode"] = "write"
        view = await edit(view, source, "cmd_confirm_writers", confirm_write_access=True)
        ctx = fx.host.context
        monkeypatch.setattr(ctx.workflow_drivers, "reconcile", lambda *_: None)
        started = await fx.client.post(endpoint + "/start", _start_body(sid, view))
        assert started.status == 200, started.body

        profiles = fx.app.project_store
        profile = profiles.load_profile(fx.workspace_id)
        limited = profile.value.profile.model_copy(update={"constraints": ["Read-only workspace"]})
        assert (
            profiles.write_profile(
                fx.workspace_id, limited, expected_revision=profile.revision
            ).status.value
            == "ok"
        )
        prepared = await fx.client.post(
            endpoint + "/change", _change_body(sid, started.json()["run"], "cmd_prepare_read_only")
        )
        assert prepared.status == 200, prepared.body
        view = (await fx.client.get(endpoint)).json()

        async def apply(view, key):
            candidate = view["candidate"]
            return await fx.client.post(
                endpoint + "/apply-change",
                {
                    "command_id": key,
                    "session_id": sid,
                    "decision": "accept_change",
                    "action_source": "button",
                    "interaction_id": key,
                    "candidate_digest": candidate["digest"],
                    "expected_parent_row_version": candidate["expected_parent_row_version"],
                },
            )

        source = view["draft"]["draft"]["source"]
        assert [node["access_mode"] for node in source["nodes"]] == ["write", "write"]
        source["nodes"][0]["access_mode"] = "read"
        partial = await edit(view, source, "cmd_reduce_one_writer")
        source = partial["draft"]["draft"]["source"]
        assert [node["access_mode"] for node in source["nodes"]] == ["read", "write"]
        assert not partial["execution"]["allowed"]
        rejected = await apply(partial, "cmd_apply_partial")
        assert rejected.status == 409 and b"Read-only task" in rejected.body

        source["nodes"][1]["access_mode"] = "read"
        ready = await edit(partial, source, "cmd_reduce_other_writer")
        assert ready["execution"]["allowed"], ready["execution"]
        accepted = await apply(ready, "cmd_apply_readers")
        assert accepted.status == 200 and accepted.json()["child"] is not None, accepted.body
    finally:
        fx.close()


async def _started(tmp_path, *nodes, pause_at_first=False, pause_after=0):
    fx, sid, root, view = await _planned(tmp_path, *nodes)
    existing = len(fx.bank.providers)
    target = 1 if pause_at_first else pause_after
    if target:

        def hold(count):
            if count < existing + target:
                return
            run = fx.host.context.chat.admission._current_run(sid)
            if run is not None and not run.pause_requested and not run.status.terminal:
                fx.host.context.runtime.transitions.request_pause(run.workflow_run_id)

        fx.bank.on_create = hold
    for _ in nodes:
        fx.bank.scripts.append(["node complete"])
    started = await fx.client.post(root + "/task-plan/start", _start_body(sid, view))
    assert started.status == 200, started.body
    return fx, sid, root, started.json()["run"]["workflow_run_id"]


@pytest.mark.asyncio
async def test_pause_closes_admission_and_does_not_pretend_stopped(tmp_path):
    fx, sid, root, run_id = await _started(tmp_path, "work", "audit", pause_at_first=True)
    try:
        detail = await wait_for_run(fx.client, run_id, "paused", "draining", "running", "queued")
        body = _control_body(sid, detail["run"], "cmd_pause")
        paused = await fx.client.post(root + "/task-plan/pause", body)
        assert paused.status == 200, paused.body
        run = paused.json()["run"]
        assert run["pause_requested"] is True
        assert run["status"] in {"draining", "paused"}
        if run["status"] == "draining":
            assert run["status"] != "paused"
            assert run["active_node_ids"] or any(
                node["status"] in {"running", "blocked"} for node in run["nodes"]
            )
        replay = await fx.client.post(root + "/task-plan/pause", body)
        assert replay.status == 200 and replay.json()["replayed"] is True

        settled = await wait_for_run(fx.client, run_id, "paused", "completed", "failed")
        assert settled["run"]["pause_requested"] is True
        if settled["run"]["status"] == "paused":
            nodes = {item["node"]["node_id"]: item["node"]["status"] for item in settled["nodes"]}
            queued = [status for status in nodes.values() if status == "queued"]
            running = [status for status in nodes.values() if status == "running"]
            assert running == []
            assert queued or "completed" in nodes.values()

        view = (await fx.client.get(root + "/task-plan")).json()
        assert view["run"]["pause_requested"] is True
        assert "change" in view["allowed_actions"]
        assert "pause" not in view["allowed_actions"] or view["run"]["status"] != "paused"
    finally:
        fx.close()


@pytest.mark.asyncio
async def test_prepare_change_pauses_and_opens_change_binding(tmp_path):
    fx, sid, root, run_id = await _started(tmp_path, "work", "verify", "audit", pause_at_first=True)
    try:
        detail = await wait_for_run(fx.client, run_id, "paused", "draining", "running", "queued")
        await fx.client.post(
            root + "/task-plan/pause", _control_body(sid, detail["run"], "cmd_pause_first")
        )
        detail = await wait_for_run(fx.client, run_id, "paused", "draining")
        body = _change_body(sid, detail["run"], "cmd_change")
        changed = await fx.client.post(root + "/task-plan/change", body)
        assert changed.status == 200, changed.body
        payload = changed.json()
        assert payload["run"]["pause_requested"] is True
        binding = payload["binding"]
        assert binding["mode"] == "change"
        assert binding["parent_run_id"] == run_id
        assert binding["parent_revision_id"] == payload["run"]["workflow_revision_id"]
        assert binding["status"] == "active"
        replay = await fx.client.post(root + "/task-plan/change", body)
        assert replay.status == 200 and replay.json()["replayed"] is True
        assert replay.json()["binding"]["planning_binding_id"] == binding["planning_binding_id"]

        view = (await fx.client.get(root + "/task-plan")).json()
        assert view["binding"]["mode"] == "change"
        assert view["binding"]["planning_binding_id"] == binding["planning_binding_id"]
        assert view["binding"]["parent_run_id"] == run_id
        assert view["draft"] is not None
        assert view["candidate"]["parent_run_id"] == run_id
        assert view["candidate"]["digest"]
        assert "save_candidate" in view["allowed_actions"]

        def facts():
            journal = fx.host.context.journal
            active = journal.workflows.planning.binding(fx.workspace_id, sid)
            initial = journal._backend.read_one(
                "SELECT count(*) FROM workflow_planning_bindings "
                "WHERE workspace_id=? AND session_id=? AND status='superseded'",
                (fx.workspace_id, sid),
            )[0]
            return active.mode, active.parent_run_id, initial

        mode, parent, superseded = await fx.on_core(facts)
        assert mode == "change" and parent == run_id and superseded >= 1
    finally:
        fx.close()


@pytest.mark.asyncio
async def test_terminal_run_cannot_pause_or_open_change_binding(tmp_path):
    fx, sid, root, run_id = await _started(tmp_path, "work")
    try:
        finished = await wait_for_run(fx.client, run_id, "completed", "failed")
        assert finished["run"]["status"] in {"completed", "failed"}
        pause = await fx.client.post(
            root + "/task-plan/pause", _control_body(sid, finished["run"], "cmd_pause_done")
        )
        assert pause.status == 400, pause.body
        change = await fx.client.post(
            root + "/task-plan/change",
            _change_body(sid, finished["run"], "cmd_change_done"),
        )
        assert change.status == 400, change.body
        view = (await fx.client.get(root + "/task-plan")).json()
        assert view["binding"]["mode"] == "initial"
        assert "change" not in view["allowed_actions"]
    finally:
        fx.close()


async def _change_view(tmp_path, *nodes):
    fx, sid, root, run_id = await _started(tmp_path, *nodes, pause_after=2)
    detail = await wait_for_run(fx.client, run_id, "paused", "draining")
    pause = await fx.client.post(
        root + "/task-plan/pause", _control_body(sid, detail["run"], "cmd_pause_change")
    )
    assert pause.status == 200, pause.body
    changed = await fx.client.post(
        root + "/task-plan/change",
        _change_body(sid, pause.json()["run"], "cmd_open_change"),
    )
    assert changed.status == 200, changed.body
    view = (await fx.client.get(root + "/task-plan")).json()
    return fx, sid, root, run_id, view


@pytest.mark.asyncio
async def test_past_nodes_cannot_be_rewritten_on_change_draft(tmp_path):
    fx, sid, root, run_id, view = await _change_view(tmp_path, "work", "audit")
    try:
        past = view["candidate"]["past_node_ids"]
        assert past
        node_id = past[0]
        edit = await fx.client.post(
            root + "/task-plan/nodes",
            {
                "command_id": "cmd_edit_past",
                "binding_id": view["binding"]["planning_binding_id"],
                "expected_version": view["draft"]["draft"]["row_version"],
                "action": "replace",
                "node": {
                    "node_id": node_id,
                    "title": node_id,
                    "task": "rewrite an admitted node",
                    "agent": "preset:general",
                    "responsibility": "implementation",
                    "depends_on": [],
                    "completion": ["rewritten"],
                },
            },
        )
        assert edit.status == 400, edit.body
        added = await fx.client.post(
            root + "/task-plan/nodes",
            {
                "command_id": "cmd_edit_future",
                "binding_id": view["binding"]["planning_binding_id"],
                "expected_version": view["draft"]["draft"]["row_version"],
                "action": "add",
                "node": {
                    "node_id": "followup",
                    "title": "followup",
                    "task": "Verify remaining work against the inherited result",
                    "agent": "preset:general",
                    "responsibility": "implementation",
                    "depends_on": [past[0]],
                    "completion": ["follow-up is verified"],
                },
            },
        )
        assert added.status == 200, added.body
        assert added.json()["status"] == "succeeded"
    finally:
        fx.close()


@pytest.mark.asyncio
async def test_save_discard_and_resume_do_not_handoff(tmp_path):
    fx, sid, root, run_id, view = await _change_view(tmp_path, "work", "audit")
    try:
        saved = await fx.client.post(
            root + "/task-plan/apply-change",
            {
                "command_id": "cmd_save_only",
                "session_id": sid,
                "decision": "save_candidate",
                "action_source": "button",
                "interaction_id": "message_save",
                "candidate_digest": view["candidate"]["digest"],
                "expected_parent_row_version": view["candidate"]["expected_parent_row_version"],
            },
        )
        assert saved.status == 200, saved.body
        assert saved.json()["decision"] == "save_candidate"
        assert saved.json()["child"] is None

        def run_count():
            return fx.host.context.journal._backend.read_one(
                "SELECT count(*) FROM workflow_runs", ()
            )[0]

        assert await fx.on_core(run_count) == 1
        parent = await wait_for_run(fx.client, run_id, "paused", "draining")
        assert parent["run"]["pause_requested"] is True

        discarded = await fx.client.post(
            root + "/task-plan/apply-change",
            {
                "command_id": "cmd_discard",
                "session_id": sid,
                "decision": "reject_change",
                "action_source": "button",
                "interaction_id": "message_discard",
                "candidate_digest": view["candidate"]["digest"],
                "expected_parent_row_version": (await fx.client.get(root + "/task-plan")).json()[
                    "candidate"
                ]["expected_parent_row_version"]
                if (await fx.client.get(root + "/task-plan")).json()["candidate"]
                else view["candidate"]["expected_parent_row_version"],
            },
        )
        # Row version may have moved during drain; refresh once on stale.
        if discarded.status == 409:
            latest = (await fx.client.get(root + "/task-plan")).json()
            discarded = await fx.client.post(
                root + "/task-plan/apply-change",
                {
                    "command_id": "cmd_discard_retry",
                    "session_id": sid,
                    "decision": "reject_change",
                    "action_source": "button",
                    "interaction_id": "message_discard",
                    "candidate_digest": latest["candidate"]["digest"],
                    "expected_parent_row_version": latest["candidate"][
                        "expected_parent_row_version"
                    ],
                },
            )
        assert discarded.status == 200, discarded.body
        after = (await fx.client.get(root + "/task-plan")).json()
        assert after["binding"] is None or after["binding"]["mode"] != "change"
        resumed = await fx.client.post(
            root + "/task-plan/resume",
            _control_body(sid, after["run"], "cmd_resume_original"),
        )
        assert resumed.status == 200, resumed.body
        assert resumed.json()["run"]["pause_requested"] is False
        assert await fx.on_core(run_count) == 1
    finally:
        fx.close()


@pytest.mark.asyncio
async def test_accept_change_creates_one_child_and_replays(tmp_path):
    fx, sid, root, run_id, view = await _change_view(tmp_path, "work", "audit")
    try:
        await wait_for_run(fx.client, run_id, "paused")
        latest = (await fx.client.get(root + "/task-plan")).json()
        assert latest["candidate"]["stable"] is True
        fx.bank.scripts.extend([["continued work"], ["continued audit"]])
        body = {
            "command_id": "cmd_" + "a" * 124,
            "session_id": sid,
            "decision": "accept_change",
            "action_source": "button",
            "interaction_id": "message_accept",
            "candidate_digest": latest["candidate"]["digest"],
            "expected_parent_row_version": latest["candidate"]["expected_parent_row_version"],
        }
        accepted = await fx.client.post(root + "/task-plan/apply-change", body)
        assert accepted.status == 200, accepted.body
        child = accepted.json()["child"]
        assert child is not None and child["workflow_run_id"] != run_id
        replay = await fx.client.post(root + "/task-plan/apply-change", body)
        assert replay.status == 200 and replay.json()["replayed"] is True
        assert replay.json()["child"]["workflow_run_id"] == child["workflow_run_id"]

        def facts():
            journal = fx.host.context.journal
            receipt = journal.get_application_command_receipt(
                fx.workspace_id, derived_command_id(body["command_id"], "apply")
            )
            assert receipt.result_id == child["workflow_run_id"]
            parent = journal.workflows.get_run(fx.workspace_id, run_id)
            child_run = journal.workflows.get_run(fx.workspace_id, child["workflow_run_id"])
            return (
                parent.status.value,
                child_run.parent_run_id,
                child_run.effective_lineage_budget_root_run_id,
                child_run.admission_deadline_at == parent.admission_deadline_at,
                journal._backend.read_one("SELECT count(*) FROM workflow_runs", ())[0],
            )

        status, parent_id, lineage, same_deadline, runs = await fx.on_core(facts)
        assert status == "superseded"
        assert parent_id == run_id
        assert lineage == view["run"]["lineage_root_run_id"]
        assert same_deadline is True
        assert runs == 2
    finally:
        fx.close()


@pytest.mark.asyncio
async def test_stale_plan_controls_cannot_touch_a_successor_with_same_version(
    tmp_path, monkeypatch
):
    fx, sid, root, view = await _planned(tmp_path, "work", "audit")
    try:
        ctx = fx.host.context
        monkeypatch.setattr(ctx.workflow_drivers, "reconcile", lambda _run_id: False)
        started = await fx.client.post(root + "/task-plan/start", _start_body(sid, view))
        assert started.status == 200, started.body
        parent = (await fx.client.get(root + "/task-plan")).json()["run"]
        assert parent["status"] == "queued"
        parent_id = parent["workflow_run_id"]
        stale = {
            "pause": _control_body(sid, parent, "cmd_tab_a_pause"),
            "resume": _control_body(sid, parent, "cmd_tab_a_resume"),
            "change": _change_body(sid, parent, "cmd_tab_a_change"),
        }
        resume = _control_body(sid, parent, "cmd_tab_b_resume")
        assert (await fx.client.post(root + "/task-plan/resume", resume)).status == 200
        # Tab B pauses through the explicit run API; the plan endpoint can replay it.
        pause = _control_body(sid, parent, "cmd_tab_b_pause")
        versioned = {key: pause[key] for key in ("command_id", "expected_row_version")}
        explicit_path = f"/v1/workflow-runs/{parent_id}/pause"
        assert (await fx.client.post(explicit_path, versioned)).status == 200
        paused = await fx.client.post(root + "/task-plan/pause", pause)
        assert paused.status == 200 and paused.json()["replayed"], paused.body

        open_change = _change_body(sid, paused.json()["run"], "cmd_tab_b_change")
        opened = await fx.client.post(root + "/task-plan/change", open_change)
        assert opened.status == 200, opened.body

        async def decide(action, key):
            candidate = (await fx.client.get(root + "/task-plan")).json()["candidate"]
            body = {
                "command_id": key,
                "session_id": sid,
                "decision": action,
                "action_source": "button",
                "interaction_id": key,
                "candidate_digest": candidate["digest"],
                "expected_parent_row_version": candidate["expected_parent_row_version"],
            }
            response = await fx.client.post(root + "/task-plan/apply-change", body)
            assert response.status == 200, response.body
            return body, response.json()

        reject, _ = await decide("reject_change", "cmd_tab_b_reject")
        open_change["command_id"] = "cmd_tab_b_change_again"
        assert (await fx.client.post(root + "/task-plan/change", open_change)).status == 200
        _, applied = await decide("accept_change", "cmd_tab_b_accept")
        child = applied["child"]
        child_id = child["workflow_run_id"]
        assert child["row_version"] == parent["row_version"] == 1
        assert child["status"] == "running"
        before = (await fx.client.get(f"/v1/workflow-runs/{child_id}")).json()
        for action, body in stale.items():
            response = await fx.client.post(root + f"/task-plan/{action}", body)
            assert response.status == 409 and response.json()["error"]["code"] == "stale"
        legacy = {"command_id": "cmd_unbound", "session_id": sid, "expected_run_row_version": 1}
        assert (await fx.client.post(root + "/task-plan/pause", legacy)).status == 400
        other_sid, other_root = await new_session(fx, "cmd_tab_other_session")
        foreign = await fx.client.post(
            other_root + "/task-plan/pause", _control_body(other_sid, child, "cmd_foreign_pause")
        )
        assert foreign.status == 404, foreign.body

        for action, body in (
            ("pause", pause),
            ("resume", resume),
            ("change", open_change),
            ("apply-change", reject),
        ):
            replay = await fx.client.post(root + f"/task-plan/{action}", body)
            assert replay.status == 200 and replay.json()["replayed"], replay.body
            assert replay.json()["run"]["workflow_run_id"] == parent_id
        explicit_resume = await fx.client.post(
            f"/v1/workflow-runs/{parent_id}/resume",
            {key: resume[key] for key in ("command_id", "expected_row_version")},
        )
        assert explicit_resume.status == 200, explicit_resume.body
        assert explicit_resume.json()["receipt"]["disposition"] == "replay"
        assert (await fx.client.get(f"/v1/workflow-runs/{child_id}")).json() == before
    finally:
        fx.close()


@pytest.mark.asyncio
async def test_succeeded_run_cannot_open_repair_plan(tmp_path):
    fx, sid, root, run_id = await _started(tmp_path, "work")
    try:
        finished = await wait_for_run(fx.client, run_id, "completed", "failed")
        assert finished["run"]["status"] == "completed"
        repair = await fx.client.post(
            root + "/task-plan/repair",
            {
                "command_id": "cmd_repair_ok",
                "session_id": sid,
                "workflow_run_id": run_id,
                "expected_row_version": finished["run"]["row_version"],
                "origin_interaction_id": "message_repair",
                "action_source": "button",
            },
        )
        assert repair.status == 400, repair.body
        view = (await fx.client.get(root + "/task-plan")).json()
        assert "repair" not in view["allowed_actions"]
    finally:
        fx.close()


@pytest.mark.asyncio
async def test_repair_plan_is_new_root_not_continuation(tmp_path):
    fx, sid, root, run_id = await _started(tmp_path, "build", "audit")
    try:
        finished = await wait_for_run(fx.client, run_id, "completed", "failed")
        assert (
            finished["run"]["status"] != "completed"
            or finished["run"]["result_status"] != "succeeded"
        )
        repaired = await fx.client.post(
            root + "/task-plan/repair",
            {
                "command_id": "cmd_repair",
                "session_id": sid,
                "workflow_run_id": run_id,
                "expected_row_version": finished["run"]["row_version"],
                "origin_interaction_id": "message_repair",
                "action_source": "button",
            },
        )
        assert repaired.status == 200, repaired.body
        assert repaired.json()["binding"]["mode"] == "repair"
        assert repaired.json()["binding"]["parent_run_id"] == run_id
        view = (await fx.client.get(root + "/task-plan")).json()
        assert view["binding"]["mode"] == "repair"
        assert view["draft"] is not None
        assert view["candidate"]["past_node_ids"] == []
        assert "start" in view["allowed_actions"]
        command_id = "cmd_" + "r" * 124
        child_command = derived_command_id(command_id, "root")
        fx.bank.scripts.extend([["repair work"], ["repair audit"]])
        started = await fx.client.post(
            root + "/task-plan/start",
            {
                "command_id": command_id,
                "session_id": sid,
                "draft_id": view["execution"]["draft_id"],
                "draft_version": view["execution"]["draft_version"],
                "execution_digest": view["execution"]["digest"],
                "action_source": "button",
                "interaction_id": "message_start_repair",
            },
        )
        assert started.status == 200, started.body
        child_id = started.json()["run"]["workflow_run_id"]
        assert child_id != run_id

        def lineage():
            journal = fx.host.context.journal
            parent = journal.workflows.get_run(fx.workspace_id, run_id)
            child = journal.workflows.get_run(fx.workspace_id, child_id)
            root_receipt = journal.get_task_command_receipt(fx.workspace_id, child_command)
            assert root_receipt.result_task_run_id == child.root_task_run_id
            origin = journal.workflows.get_task_plan_provenance(
                fx.workspace_id, child.workflow_revision_id
            )
            return {
                "parent_status": parent.status.value,
                "child_parent": child.parent_run_id,
                "child_relation": child.run_relation,
                "child_root": child.root_task_run_id,
                "parent_root": parent.root_task_run_id,
                "origin": origin.origin if origin else None,
                "repair_of": origin.repair_of_run_id if origin else None,
                "imports": journal._backend.read_one(
                    "SELECT count(*) FROM workflow_run_artifact_imports WHERE workflow_run_id=?",
                    (child_id,),
                )[0],
            }

        facts = await fx.on_core(lineage)
        assert facts["parent_status"] in {"failed", "cancelled"}
        assert facts["child_parent"] is None
        assert facts["child_relation"] == "initial"
        assert facts["child_root"] != facts["parent_root"]
        assert facts["origin"] == "repair"
        assert facts["repair_of"] == run_id
        assert facts["imports"] == 0
    finally:
        fx.close()


async def test_choose_plan_change_keeps_suspended_segment_paused(tmp_path):
    repair = RepairFixture(tmp_path)
    fx = repair.fx
    try:
        sid, root = await repair.plan()
        await repair.start(sid, root)
        await repair.wait_entered()
        assert (await repair.pause(sid, root)).status == 200
        await repair.release_gate()
        before = await repair.wait_status(root, "paused")
        counts = await repair.counts()
        path = root + "/task-plan"
        prepared = await fx.client.post(
            path + "/change", _change_body(sid, before["run"], "cmd_change_output")
        )
        assert prepared.status == 200, prepared.body
        changed = await repair.view(root)
        revised = spec("one", "two", "three")
        revised["nodes"][2]["task"] = "Return the result as JSON"
        fx.bank.scripts = [[[json.dumps(revised)]]]
        decided = await fx.client.post(
            path,
            request(
                sid,
                command_id="cmd_change_revision",
                operation="revise",
                planning_binding_id=changed["binding"]["planning_binding_id"],
                base_draft_version=changed["draft"]["draft"]["row_version"],
            ),
        )
        assert decided.json()["status"] == "succeeded", decided.body
        view = await repair.view(root)
        assert view["run"]["workflow_run_id"] == before["run"]["workflow_run_id"]
        assert view["run"]["status"] == "paused"
        assert view["candidate"]["changed_node_ids"] == ["three"]
        assert view["candidate"]["stable"] is False
        assert view["candidate"]["handoff_wait"] == "suspended_node"
        apply_body = {
            "command_id": "cmd_apply_suspended",
            "session_id": sid,
            "decision": "accept_change",
            "action_source": "button",
            "interaction_id": "review_output",
            "candidate_digest": view["candidate"]["digest"],
            "expected_parent_row_version": view["candidate"]["expected_parent_row_version"],
        }
        replied = await fx.client.post(path + "/apply-change", apply_body)
        assert replied.status == 400 and "suspended segment" in replied.json()["error"]["message"]
        rejected = await fx.client.post(
            path + "/apply-change",
            {**apply_body, "command_id": "cmd_reject_candidate", "decision": "reject_change"},
        )
        assert rejected.status == 200, rejected.body
        assert (await repair.view(root))["run"] == before["run"]
        assert await repair.counts() == counts
    finally:
        repair.close()

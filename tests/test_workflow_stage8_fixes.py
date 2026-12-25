"""Cross-entry regression checks for the P3 workflow review."""

import pytest

from fixtures.workflow_chat import send, tool_call
from test_stage8_chat_submission import new_session
from test_stage8_core_api import publish_pipeline, wait_for_run
from test_workflow_plan_change import _planned, _start_body


async def disable(fx, definition_id):
    def apply():
        ctx = fx.host.context
        head = ctx.journal.agent_definitions.get_head(fx.workspace_id, definition_id)
        ctx.management.set_agent_enabled(
            definition_id, enabled=False, expected_head_revision=head.row_version
        )

    await fx.host.execute_command(apply)


async def test_plan_and_proposal_show_disabled_agents_before_decision(tmp_path):
    fx, sid, path, view = await _planned(tmp_path, "work")
    try:
        await disable(
            fx,
            view["draft"]["draft"]["source"]["nodes"][0]["agent_definition_ref"]["definition_id"],
        )
        fresh = (await fx.client.get(path + "/task-plan")).json()
        assert "start" not in fresh["allowed_actions"] and not fresh["execution"]["allowed"]
        assert (
            await fx.client.post(path + "/task-plan/start", _start_body(sid, view))
        ).status != 200

        revision = await publish_pipeline(fx)
        sid, path = await new_session(fx)
        goal = await send(fx, sid, path, "goal", "Review the report. Read-only.")
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_start",
                    selection={
                        "workflow_revision_id": revision.workflow_revision_id,
                        "source_record_ids": [goal["user_record_id"]],
                    },
                ),
                ["Review the pending workflow"],
            ]
        )
        await send(fx, sid, path, "open", "Use this workflow")
        url = path + "/workflow-operations"
        assert (await fx.client.get(url)).json()["operations"][0]["state"] == "pending"
        await disable(fx, "helper")
        card = (await fx.client.get(url)).json()["operations"][0]
        assert card["state"] == "stale" and "disabled" in card["message"]
        assert not await fx.on_core(
            lambda: fx.host.context.journal.workflows.list_runs(fx.workspace_id)
        )
    finally:
        fx.close()


async def test_basic_replace_keeps_scope_constraints_selection_and_layout(tmp_path):
    from test_workflow_task_planning import spec

    fx, _, path, view = await _planned(tmp_path, "work")
    try:
        endpoint = path + "/task-plan"
        meta = view["version"]["node_metadata"]["work"]
        meta.update(
            x=30,
            y=40,
            model_choice={
                "mode": "explicit",
                "value": {"provider_id": "fake-provider", "model_id": "m2"},
            },
        )
        source = view["draft"]["draft"]["source"]
        contract = source["nodes"][0]["task_contract"]
        contract["scope"] = ["src/"]
        contract["constraints"].append("Include API limitations")
        binding = view["binding"]["planning_binding_id"]
        assert (
            await fx.client.post(
                endpoint + "/edit",
                dict(
                    command_id="cmd_meta",
                    binding_id=binding,
                    expected_version=1,
                    metadata={"work": meta},
                    source=source,
                ),
            )
        ).status == 200
        item = spec("work")["nodes"][0]
        item["task"] = "Perform revised work"
        assert (
            await fx.client.post(
                endpoint + "/nodes",
                dict(
                    command_id="cmd_replace",
                    binding_id=binding,
                    expected_version=2,
                    action="replace",
                    node=item,
                ),
            )
        ).status == 200
        updated = (await fx.client.get(endpoint)).json()
        actual = updated["draft"]["draft"]["source"]["nodes"][0]["task_contract"]
        assert actual["scope"] == contract["scope"] and actual["objective"] == item["task"]
        assert "Include API limitations" in actual["constraints"]
        assert updated["version"]["node_metadata"]["work"] == meta
        assert updated["execution"]["frozen_selections"][0]["resolved_model"]["model_id"] == "m2"
    finally:
        fx.close()


def constrain(fx):
    store = fx.app.project_store
    old = store.load_profile(fx.workspace_id)
    value = old.value.profile.model_copy(update={"constraints": ["Read-only workspace"]})
    assert (
        store.write_profile(fx.workspace_id, value, expected_revision=old.revision).status == "ok"
    )


@pytest.mark.parametrize(
    "project,task", [(False, False), (False, True), (True, False), (True, True)]
)
async def test_direct_start_checks_explicit_read_only_before_creating_a_run(
    tmp_path, project, task
):
    from morrow.core.agent_definitions import ToolRequirement
    from test_stage7_isolated_workflow_slice import node_source, workflow_source
    from test_stage8_core_api import ServerFixture, agent_source, create_session_and_task

    fx = ServerFixture(tmp_path)
    try:

        def make(ref):
            return workflow_source(
                ref, nodes=(node_source(ref).model_copy(update={"access_mode": "write"}),)
            )

        rev = await publish_pipeline(
            fx,
            make_source=make,
            agent=agent_source(
                access_mode_ceiling="write",
                tool_requirements=(ToolRequirement(name="write", requirement="required"),),
            ),
        )
        sid, tid, rv = await create_session_and_task(fx.client)
        if project:
            constrain(fx)
        fx.bank.scripts.append(
            [tool_call("write", path="probe.txt", content="probe"), ["finished"]]
        )
        result = await fx.client.post(
            "/v1/workflow-runs",
            dict(
                workflow_definition_id="pipeline",
                workflow_revision_id=rev.workflow_revision_id,
                session_id=sid,
                root_task_run_id=tid,
                expected_root_row_version=rv,
                objective="Review this project." + (" Read-only." if task else ""),
            ),
        )
        target = fx.workspace_dir / "probe.txt"
        if project or task:
            assert result.status == 400 and not target.exists()
            assert not await fx.on_core(
                lambda: fx.host.context.journal.workflows.list_runs(fx.workspace_id)
            )
        else:
            assert result.status == 200
            await wait_for_run(
                fx.client, result.json()["result"]["run"]["workflow_run_id"], "completed"
            )
            assert target.read_text() == "probe"
    finally:
        fx.close()


@pytest.mark.parametrize("resume", [False, True])
async def test_read_only_change_blocks_pending_writer_and_rerun(tmp_path, resume):
    from test_workflow_plan_change import _control_body, _started

    if resume:
        fx, sid, root, rid = await _started(tmp_path, "work", "verify", pause_after=2)
    else:
        fx, sid, root, rid = await _started(tmp_path, "work")
    try:
        state = "paused" if resume else "completed"
        view = await wait_for_run(fx.client, rid, state)
        fx.bank.on_create = None
        constrain(fx)
        fx.bank.scripts[:] = [[tool_call("write", path="probe.txt", content="probe"), ["finished"]]]
        if resume:
            r = await fx.client.post(
                root + "/task-plan/resume", _control_body(sid, view["run"], "cmd_resume")
            )
        else:
            r = await fx.client.post(
                f"/v1/workflow-runs/{rid}/rerun", dict(full=True, command_id="cmd_repeat")
            )
        assert r.status == 409 and b"Read-only" in r.body
        runs = await fx.on_core(
            lambda: fx.host.context.journal.workflows.list_runs(fx.workspace_id)
        )
        assert len(runs) == 1 and runs[0].status.value == state
        assert not (fx.workspace_dir / "probe.txt").exists()
    finally:
        fx.close()


@pytest.mark.parametrize("mode", ["invalid", "effort", "preference"])
async def test_change_admission_checks_frozen_settings_and_preserves_them_on_rerun(tmp_path, mode):
    from morrow.core.agent_runs import ProviderCapabilities
    from morrow.core.models import ModelCapabilityOverrides
    from test_workflow_plan_change import _change_view

    fx, sid, path, rid, view = await _change_view(tmp_path, "work", "verify")
    try:
        fx.bank.on_create = None
        base = path + "/task-plan"

        def accept(candidate, key):
            return fx.client.post(
                base + "/apply-change",
                {
                    "session_id": sid,
                    "command_id": key,
                    "decision": "accept_change",
                    "action_source": "button",
                    "interaction_id": "msg_confirm",
                    "candidate_digest": candidate["digest"],
                    "expected_parent_row_version": candidate["expected_parent_row_version"],
                },
            )

        if mode == "preference":
            url = f"/v1/workspaces/{fx.workspace_id}/agent-presets/builtin_general"
            response = await fx.client.request(
                "PUT",
                url,
                body={
                    "command_id": "cmd_pref",
                    "definition_id": "builtin_general",
                    "expected_revision": 0,
                    "preference": {
                        "definition_id": "builtin_general",
                        "model": {"provider_id": "fake-provider", "model_id": "m2"},
                    },
                },
            )
            assert response.status == 200
        else:
            meta = view["version"]["node_metadata"]["verify"]
            if mode == "effort":

                def configure():
                    efforts = ("low", "high")
                    fx.app.registry.register(
                        "fake-adapter",
                        fx.bank,
                        capabilities=ProviderCapabilities(
                            tool_protocol="openai_function",
                            multiple_tool_calls=True,
                            reasoning_efforts=efforts,
                        ),
                        reasoning_implementation=efforts,
                    )
                    fx.app.provider_service.configure_model(
                        "fake-provider",
                        "m1",
                        capabilities=ModelCapabilityOverrides(reasoning_efforts=efforts),
                    )

                await fx.on_core(configure)
                meta["generation_choice"] = {"mode": "explicit", "value": "high"}
            else:
                meta["model_choice"] = {
                    "mode": "explicit",
                    "value": {"provider_id": "fake-provider", "model_id": "m3"},
                }
            edit = await fx.client.post(
                base + "/edit",
                {
                    "binding_id": view["binding"]["planning_binding_id"],
                    "command_id": "cmd_edit",
                    "expected_version": 1,
                    "source": view["draft"]["draft"]["source"],
                    "metadata": {"verify": meta},
                },
            )
            assert edit.status == 200
        current = (await fx.client.get(base)).json()
        if mode == "invalid":
            assert not current["execution"]["allowed"]
            assert "accept_change" not in current["allowed_actions"]
            assert "save_candidate" in current["allowed_actions"]
            assert (await accept(current["candidate"], "cmd_invalid")).status == 409
            assert (await wait_for_run(fx.client, rid, "paused"))["run"]["status"] == "paused"
            assert (
                len(
                    await fx.on_core(
                        lambda: fx.host.context.journal.workflows.list_runs(fx.workspace_id)
                    )
                )
                == 1
            )
            return
        if mode == "effort":
            assert current["candidate"]["digest"] != view["candidate"]["digest"]
            assert "verify" in current["candidate"]["changed_node_ids"]
            assert (await accept(view["candidate"], "cmd_earlier")).status == 409
        for item in current["execution"]["frozen_selections"]:
            assert item["resolved_model"] == current["candidate"]["node_models"][item["node_id"]]
            assert item["resolved_model"]["model_id"] == "m1"
        accepted = await accept(current["candidate"], "cmd_accept")
        assert accepted.status == 200, accepted.body
        child = accepted.json()["child"]["workflow_run_id"]
        await wait_for_run(fx.client, child, "completed")
        if mode == "effort":
            assert fx.bank.providers[-1].stream_generations[0].reasoning_effort == "high"
            again = await fx.client.post(
                f"/v1/workflow-runs/{child}/rerun", dict(command_id="cmd_repeat", full=True)
            )
            assert again.status == 200
            await wait_for_run(
                fx.client, again.json()["result"]["child"]["workflow_run_id"], "completed"
            )
            assert fx.bank.providers[-1].stream_generations[0].reasoning_effort == "high"
    finally:
        fx.close()


def test_direct_patch_inherits_only_uninterrupted_frozen_identities():
    from types import SimpleNamespace as Row

    from morrow.application.workflows.frozen_selections import revision_selections

    def node(name, model="m1", agent="helper"):
        return Row(node_id=name, resolved_model_ref=model, agent_definition_ref=agent)

    def revision(key, parent, nodes):
        return Row(
            workspace_id="ws_test",
            workflow_revision_id=key,
            parent_workflow_revision_id=parent,
            created_by="patch",
            nodes=nodes,
        )

    nodes = [node(name) for name in ("keep", "removed", "changed", "rebound")]
    original = revision("initial", None, nodes)
    patch = revision(
        "patch", "initial", [node("keep"), node("changed", "m2"), node("rebound", agent="other")]
    )
    child = revision("next", "patch", nodes)
    settings = tuple(Row(node_id=n.node_id, resolved_generation="medium") for n in nodes)
    store = Row(
        get_task_plan_provenance=lambda ws, key: (
            Row(frozen_selections=settings) if key == "initial" else None
        ),
        planning=Row(decision_command=lambda ws, key: None),
        get_revision=lambda ws, key: {"initial": original, "patch": patch}[key],
    )
    assert revision_selections(Row(workflows=store), child) == (settings[0],)

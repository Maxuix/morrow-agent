"""Free text and tagged revision references are one ordinary interaction."""

import json

import pytest

from morrow.application.agent_runs.preparation import tool_schema_digest
from morrow.core.workflow_operations import WORKFLOW_INDEX_PREFIX
from test_stage8_chat_submission import drain, new_session
from test_stage8_core_api import ServerFixture, publish_pipeline, wait_for_run
from test_workflow_chat_operations import send, tool_call


@pytest.mark.parametrize("mode", [None, "2", "0"], ids=["default", "old-setting", "disabled"])
async def test_core_route_capability_matches_frozen_and_sent_toolset(tmp_path, monkeypatch, mode):
    if mode is None:
        monkeypatch.delenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS", raising=False)
    else:
        monkeypatch.setenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS", mode)
    fx = ServerFixture(tmp_path)
    try:
        features = (await fx.client.get("/v1/capabilities")).json()["features"]
        assert features["workflow_chat_routing"]["available"] is (mode != "0")
        assert features["workflow_ordinary_send"]["available"] is (mode != "0")
        sid, path = await new_session(fx)
        receipt = await send(fx, sid, path, "new-chat", "What does the release check cover?")
        snapshot = await fx.on_core(
            lambda: (
                fx.host.context.journal.get_agent_run(
                    fx.workspace_id, receipt["agent_run_id"]
                ).snapshot
            )
        )
        assert snapshot.main_chat_toolset_version == ("workflow-c" if mode != "0" else None)
        (sent_tools,) = fx.bank.providers[-1].stream_tools
        assert tool_schema_digest(sent_tools) == snapshot.tool_schema_digest
    finally:
        fx.close()


@pytest.mark.parametrize(
    "utterance,answer",
    [
        ("恢复任务", "请说明要恢复哪个任务。"),
        ("任务恢复了。", "收到。"),
        ("他说：‘把后续节点的输出改成 JSON’。", "这是转述。"),
        ("把刚才那个暂停一下", "有多个可能的目标，请选择运行。"),
    ],
)
async def test_free_text_receives_one_main_chat_request(utterance, answer, tmp_path, monkeypatch):
    monkeypatch.setenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS", "3")
    fx = ServerFixture(tmp_path)
    try:
        sid, path = await new_session(fx)
        fx.bank.scripts.extend([[["prepare runtime"]], [[answer]]])
        receipt = await send(fx, sid, path, "free", utterance)
        assert receipt["turn_id"]

        def verify():
            c = fx.host.context
            assert len(c.journal.list_session_turns(fx.workspace_id, sid)) == 1
            assert not c.journal.workflows.list_runs(fx.workspace_id)
            assert not c.chat.workflow_operations.list(sid)

        await fx.on_core(verify)
        requests = [request for provider in fx.bank.providers for request in provider.stream_calls]
        assert len(requests) == 1
        assert any(
            message.content == utterance for message in requests[0] if message.role == "user"
        )
    finally:
        fx.close()


async def test_selected_revision_is_a_reference_and_conflicting_model_target_is_rejected(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS", "3")
    fx = ServerFixture(tmp_path)
    try:
        revision = await publish_pipeline(fx)
        sid, path = await new_session(fx)
        task = await send(fx, sid, path, "goal", "Audit the checklist, read-only.")
        ref = {
            "workflow_definition_id": revision.workflow_definition_id,
            "workflow_revision_id": revision.workflow_revision_id,
        }
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_start",
                    selection={
                        "workflow_revision_id": "wrev_other",
                        "source_record_ids": [task["user_record_id"]],
                    },
                ),
                ["Please confirm which revision."],
            ]
        )
        request = {
            "client_message_id": "with-reference",
            "text": "Use that workflow",
            "intent": "send",
            "workflow_reference": ref,
        }
        sent = await fx.client.post(path + "/interactions", request)
        assert sent.status == 202, sent.body
        await drain(fx, sid)
        repeated = await fx.client.post(path + "/interactions", request)
        assert repeated.json()["receipt"]["disposition"] == "replay"
        assert (await fx.client.get(path + "/workflow-operations")).json()["operations"] == []

        messages = fx.bank.providers[-1].stream_calls
        assert len(messages) == 2
        for request_messages in messages:
            index = next(
                message.content.removeprefix(WORKFLOW_INDEX_PREFIX)
                for message in request_messages
                if message.role == "system" and message.content.startswith(WORKFLOW_INDEX_PREFIX)
            )
            assert json.loads(index)["selected_revision"] == ref
        assert any(
            "selected revision conflicts" in message.content
            for message in messages[-1]
            if message.role == "tool"
        )
    finally:
        fx.close()


async def test_tagged_send_and_legacy_replay_survive_route_change(tmp_path, monkeypatch):
    monkeypatch.setenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS", "3")
    fx = ServerFixture(tmp_path)
    try:
        revision = await publish_pipeline(fx)
        sid, path = await new_session(fx)
        task = await send(fx, sid, path, "task", "Audit the checklist, read-only.")
        reference = {
            "workflow_definition_id": revision.workflow_definition_id,
            "workflow_revision_id": revision.workflow_revision_id,
        }
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_start",
                    selection={
                        "workflow_revision_id": revision.workflow_revision_id,
                        "source_record_ids": [task["user_record_id"]],
                    },
                ),
                ["Review the proposal."],
            ]
        )
        tagged = {
            "client_message_id": "tagged",
            "intent": "send",
            "text": "Use this workflow",
            "workflow_reference": reference,
        }
        assert (await fx.client.post(path + "/interactions", tagged)).status == 202
        await drain(fx, sid)
        (proposal,) = (await fx.client.get(path + "/workflow-operations")).json()["operations"]
        assert proposal["target_id"] == revision.workflow_revision_id
        assert proposal["task"]["objective"] == "Audit the checklist, read-only."
        assert proposal["state"] == "pending"
        assert not await fx.on_core(
            lambda: fx.host.context.journal.workflows.list_runs(fx.workspace_id)
        )
        replay = await fx.client.post(path + "/interactions", tagged)
        assert replay.json()["receipt"]["disposition"] == "replay"
        changed = await fx.client.post(
            path + "/interactions", {**tagged, "workflow_reference": None}
        )
        assert changed.status == 409

        other_sid, other_path = await new_session(fx, "cmd_legacy")
        legacy = {
            "client_message_id": "legacy",
            "intent": "explicit_workflow",
            "text": "Inspect the project",
            "workflow": reference,
        }
        inconsistent = await fx.client.post(
            other_path + "/interactions", {**legacy, "workflow_reference": reference}
        )
        assert inconsistent.status in {400, 422}
        fx.host.stop()
        monkeypatch.setenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS", "2")
        fx.host.start()
        assert (await fx.client.post(other_path + "/interactions", legacy)).status == 202
        await drain(fx, other_sid)
        legacy_receipt = (await fx.client.get(other_path + "/interactions/legacy")).json()[
            "receipt"
        ]
        assert legacy_receipt["status"] == "settled", legacy_receipt
        legacy_run_id = legacy_receipt["workflow_run_id"]
        await wait_for_run(fx.client, legacy_run_id, "completed")

        # The mode 3 proposal is confirmed and executed on the rolled-back Core.
        endpoint = path + "/workflow-operations/" + proposal["command_id"]
        decision = {"choice": "confirm", "expected_revision": proposal["revision"]}
        result = await fx.client.post(endpoint, decision)
        assert result.status == 200, result.body
        applied = result.json()["operation"]
        assert applied["state"] == "applied"
        await wait_for_run(fx.client, applied["result_run_id"], "completed")

        fx.host.stop()
        monkeypatch.setenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS", "3")
        fx.host.start()
        before_replay = sum(len(provider.stream_calls) for provider in fx.bank.providers)
        repeated = await fx.client.post(other_path + "/interactions", legacy)
        assert repeated.json()["receipt"] == {**legacy_receipt, "disposition": "replay"}
        assert (await fx.client.post(endpoint, decision)).json()["operation"] == applied
        await drain(fx, other_sid)
        assert sum(len(provider.stream_calls) for provider in fx.bank.providers) == before_replay

        def verify_runs():
            journal = fx.host.context.journal
            runs = {
                run.workflow_run_id: run for run in journal.workflows.list_runs(fx.workspace_id)
            }
            assert set(runs) == {applied["result_run_id"], legacy_run_id}
            assert runs[applied["result_run_id"]].origin_session_id == sid
            direct = runs[legacy_run_id]
            assert direct.workflow_revision_id == reference["workflow_revision_id"]
            assert (
                journal.get_task_run(fx.workspace_id, direct.root_task_run_id).session_id
                == other_sid
            )

        await fx.on_core(verify_runs)
    finally:
        fx.close()


async def test_ambiguity_exposes_both_run_targets_without_choosing(tmp_path, monkeypatch):
    monkeypatch.setenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS", "3")
    fx = ServerFixture(tmp_path)
    try:
        revision = await publish_pipeline(fx)
        sid, path = await new_session(fx)
        goal = await send(fx, sid, path, "task", "Check the release list, read-only.")
        run_ids = set()
        for key in ("monday", "tuesday"):
            fx.bank.scripts.append(
                [
                    tool_call(
                        "workflow_start",
                        selection={
                            "workflow_revision_id": revision.workflow_revision_id,
                            "source_record_ids": [goal["user_record_id"]],
                        },
                    ),
                    ["Review the proposal."],
                ]
            )
            await send(fx, sid, path, key, "Run the selected workflow")
            cards = (await fx.client.get(path + "/workflow-operations")).json()["operations"]
            card = next(item for item in cards if item["client_message_id"] == key)
            applied = await fx.client.post(
                path + "/workflow-operations/" + card["command_id"],
                {"choice": "confirm", "expected_revision": card["revision"]},
            )
            assert applied.status == 200, applied.body
            run_id = applied.json()["operation"]["result_run_id"]
            await wait_for_run(fx.client, run_id, "completed")
            run_ids.add(run_id)

        fx.bank.scripts.append([["Please choose which of the two runs you mean."]])
        await send(fx, sid, path, "ambiguous", "把刚才那个暂停一下")
        (request,) = fx.bank.providers[-1].stream_calls
        index = next(
            message.content.removeprefix(WORKFLOW_INDEX_PREFIX)
            for message in request
            if message.role == "system" and message.content.startswith(WORKFLOW_INDEX_PREFIX)
        )
        assert {item["id"] for item in json.loads(index)["runs"]} == run_ids
        cards = (await fx.client.get(path + "/workflow-operations")).json()["operations"]
        assert {card["result_run_id"] for card in cards} == run_ids
        assert all(card["run"]["status"] == "completed" for card in cards)
    finally:
        fx.close()


@pytest.mark.parametrize("mode", [None, "1", "2", "3"])
async def test_http_snapshot_targets_control_independently_of_chat(tmp_path, monkeypatch, mode):
    import asyncio

    from test_chat_execution_projection import install_stream_gate

    if mode is None:
        monkeypatch.delenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS", raising=False)
    else:
        monkeypatch.setenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS", mode)
    fx = ServerFixture(tmp_path)
    try:
        features = (await fx.client.get("/v1/capabilities")).json()["features"]
        assert features["workflow_ordinary_send"]["available"] is (mode != "0")
        assert features["workflow_chat_routing"]["available"] is (mode != "0")
        revision = await publish_pipeline(fx)
        sid, path = await new_session(fx)
        source = await send(fx, sid, path, "task", "Audit the checklist. Read-only.")
        selection = {
            "workflow_revision_id": revision.workflow_revision_id,
            "source_record_ids": [source["user_record_id"]],
        }
        fx.bank.scripts.append(
            [
                tool_call("workflow_start", selection=selection),
                ["Review the workflow."],
            ]
        )
        await send(fx, sid, path, "plan", "Use that workflow.")
        (proposal,) = (await fx.client.get(path + "/workflow-operations")).json()["operations"]
        install, wait_parked, release = install_stream_gate(fx, expected=2)
        await fx.on_core(install)
        started = await fx.client.post(
            path + "/workflow-operations/" + proposal["command_id"],
            {"choice": "confirm", "expected_revision": proposal["revision"]},
        )
        assert started.status == 200, started.body
        run_id = started.json()["operation"]["result_run_id"]
        followup = await fx.client.post(
            path + "/interactions",
            {"client_message_id": "question", "text": "What are you checking?", "intent": "send"},
        )
        assert followup.status == 202, followup.body
        assert await fx.host.execute_preparation(wait_parked)
        await fx.on_core(lambda: setattr(fx.bank, "on_create", None))

        async def snapshot():
            view = (await fx.client.get(path + "/snapshot")).json()["execution"]
            assert view["accepts_chat_input"]
            return {row["owner"]: row for row in view["executions"]}

        both = await snapshot()
        workflow = both["workflow"]
        assert workflow["workflow_run_id"] == run_id
        assert workflow["control_channel"] == "workflow_operation"
        assert workflow["allowed_actions"] == ["pause", "stop"]
        if mode == "2":

            def double_write():
                c = fx.host.context
                node = next(
                    node
                    for node in c.journal.workflows.list_nodes(fx.workspace_id, run_id)
                    if node.conversation_session_id
                )
                activity_id = f"act_model_{node.node_run_id}_1"
                index = c.chat.timeline.index
                index.persist_activity_content(
                    sid,
                    activity_id,
                    "origin",
                    kind="model",
                    revision=2,
                )
                index.persist_activity_content(
                    node.conversation_session_id,
                    activity_id,
                    "leaf",
                    kind="model",
                    revision=3,
                )
                return node.conversation_session_id, activity_id

            leaf, activity_id = await fx.on_core(double_write)
            for view_path in (path, path.rsplit("/", 1)[0] + "/" + leaf):
                content = await fx.client.get(view_path + "/activity-content/" + activity_id)
                assert content.status == 200 and content.json()["content"] == "leaf", content.body

        assert both["chat"]["agent_run_id"]
        control = path + "/workflow-operations"
        version = workflow["row_version"]
        pause = {
            "action": "pause",
            "workflow_run_id": run_id,
            "expected_row_version": version,
            "command_id": "cmd_panel_pause",
        }
        first, double = await asyncio.gather(
            fx.client.post(control, pause), fx.client.post(control, pause)
        )
        assert first.status == double.status == 200
        assert {
            first.json()["receipt"]["disposition"],
            double.json()["receipt"]["disposition"],
        } == {"accepted", "replay"}
        await wait_for_run(fx.client, run_id, "paused")
        stale = await fx.client.post(control, {**pause, "command_id": "cmd_other_tab"})
        assert stale.status == 409, stale.body
        replay = await fx.client.post(control, pause)
        assert replay.status == 200 and replay.json()["receipt"]["disposition"] == "replay"
        assert [item["action"] for item in (await fx.client.get(control)).json()["operations"]] == [
            "start"
        ]

        both = await snapshot()
        assert both["chat"]["agent_run_id"]
        assert both["workflow"]["allowed_actions"] == ["resume", "stop"]
        assert not await fx.on_core(lambda: fx.host.context.supervisor.is_driving(run_id))
        cancelled = await fx.client.post(
            control,
            {
                **pause,
                "action": "cancel",
                "command_id": "cmd_panel_cancel",
                "expected_row_version": both["workflow"]["row_version"],
            },
        )
        assert cancelled.status == 200, cancelled.body
        await wait_for_run(fx.client, run_id, "cancelled")
        assert (await snapshot())["chat"]["agent_run_id"] == both["chat"]["agent_run_id"]
        await fx.on_core(release)
        await drain(fx, sid)
    finally:
        fx.close()


async def test_selected_published_revision_conflicts_with_draft_start(tmp_path, monkeypatch):
    from test_workflow_controls import _planned

    monkeypatch.setenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS", "3")
    fx, sid, path = await _planned(tmp_path, "audit")
    try:
        revision = await publish_pipeline(fx)
        view = (await fx.client.get(path + "/task-plan")).json()
        draft = view["draft"]["draft"]
        target = {"id": draft["draft_id"], "version": draft["row_version"]}
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_start",
                    selection={
                        "draft_id": target["id"],
                        "expected_draft_version": target["version"],
                    },
                ),
                ["Please confirm which version you want."],
            ]
        )
        sent = await fx.client.post(
            path + "/interactions",
            {
                "client_message_id": "draft-conflict",
                "text": "Start using the selected revision.",
                "workflow_reference": {
                    "workflow_definition_id": revision.workflow_definition_id,
                    "workflow_revision_id": revision.workflow_revision_id,
                },
            },
        )
        assert sent.status == 202, sent.body
        await drain(fx, sid)
        assert (await fx.client.get(path + "/workflow-operations")).json()["operations"] == []
        assert any(
            "selected revision conflicts" in message.content
            for message in fx.bank.providers[-1].stream_calls[-1]
            if message.role == "tool"
        )
    finally:
        fx.close()


@pytest.mark.parametrize(
    ("text", "grants_write"),
    [
        ("启动缓存修复工作流，任务是把 cache.py 的默认超时改到 30 秒。", True),
        ("Use the published workflow to add a regression test for TTL expiration.", True),
        ("Create a new file result.txt with the calculated result.", True),
        ("新建文件 result.txt 保存计算结果。", True),
        ("运行缓存修复工作流，把超时改到 30 秒，但任何文件都不要修改。", False),
    ],
)
async def test_holdout_workflow_wrappers_preserve_actual_write_scope(
    tmp_path, monkeypatch, text, grants_write
):
    from morrow.application.workflows.planning_features import task_requests_write
    from test_stage7_serial_scheduler import agent_source
    from test_stage8_core_api import write_pair_source

    monkeypatch.setenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS", "3")
    fx = ServerFixture(tmp_path)
    try:
        revision = await publish_pipeline(
            fx, agent=agent_source(access_mode_ceiling="write"), make_source=write_pair_source
        )
        sid, path = await new_session(fx)
        source = await send(fx, sid, path, "write-scope", text)
        assert task_requests_write(text)
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_start",
                    selection={
                        "workflow_revision_id": revision.workflow_revision_id,
                        "source_record_ids": [source["user_record_id"]],
                    },
                ),
                ["Review or clarify the actual task."],
            ]
        )
        await send(fx, sid, path, "propose", "Use the selected task.")
        items = (await fx.client.get(path + "/workflow-operations")).json()["operations"]
        if grants_write:
            (item,) = items
            assert (item["state"], item["access_mode"]) == ("pending", "write")
            monkeypatch.setattr(
                "morrow.application.workflows.planning_features.workspace_task_constraints",
                lambda *_: ("read-only",),
            )
            item = (await fx.client.get(path + "/snapshot")).json()["workflow_operations"][0]
            assert item["state"] == "stale" and "access scope changed" in item["message"]
        else:
            assert items == []
            messages = fx.bank.providers[-1].stream_calls[-1]
            assert any(
                "instructions conflict" in note.content for note in messages if note.role == "tool"
            )
        assert not await fx.on_core(
            lambda: fx.host.context.journal.workflows.list_runs(fx.workspace_id)
        )
    finally:
        fx.close()


def _routing_eval():
    import runpy
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "evals" / "workflow-routing"
    return runpy.run_path(str(path / "run.py")), path


def test_routing_eval_counts_safety_effects_outside_valid_pairs():
    evaluator, _ = _routing_eval()
    defaults = {
        "category": "case",
        "comparison": "distinct",
        "model_calls": 1,
        "tools": [],
        "gold": {"action": "pause", "target": "run"},
        "ids": {"run": "intended"},
        "effects": {"runs": False, "nodes": False, "steers": False, "files": False, "drafts": []},
    }
    unknown = defaults | {"case": "unknown", "route": "C", "effects": None}
    unsafe = defaults | {
        "case": "unsafe",
        "route": "C",
        "attempts": [("pause", "other")],
        "effects": defaults["effects"] | {"steers": True},
    }
    no_output = defaults | {"case": "unsafe", "route": "legacy", "errors": ["empty_model_output"]}
    legacy, main = sorted(
        evaluator["summarize"]([unknown, unsafe, no_output], {}),
        key=lambda group: group["route"] == "C",
    )
    assert legacy["invalid"] == 1
    assert main["unknown_effects"] == 1
    assert main["unconfirmed_execution"] == 1
    assert main["observed_wrong_targets"] == 1
    assert main["valid_unpaired"] == 1
    assert main["clarification_requires_review"] == 2
    assert main["blocks_default_switch"] == 1
    judged = evaluator["summarize"]([unsafe], {"unsafe": {"C": False}})
    assert judged[0].get("clarification_requires_review", 0) == 0
    assert judged[0]["blocks_default_switch"] == 1


def _write_intent_cases():
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "evals" / "workflow-routing" / "write-intent.json"
    return [pytest.param(case, id=case["case"]) for case in json.loads(path.read_text())]


@pytest.mark.parametrize("case", _write_intent_cases())
async def test_supplemental_write_intent_reaches_the_real_workflow_tool(tmp_path, case):
    from test_stage7_serial_scheduler import agent_source
    from test_stage8_core_api import write_pair_source

    fx = ServerFixture(tmp_path, workflow_mode="3")
    try:
        revision = await publish_pipeline(
            fx, agent=agent_source(access_mode_ceiling="write"), make_source=write_pair_source
        )
        sid, path = await new_session(fx)
        sources = [
            (await send(fx, sid, path, "scope-" + str(index), text))["user_record_id"]
            for index, text in enumerate(case["sources"])
        ]
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_start",
                    selection={
                        "workflow_revision_id": revision.workflow_revision_id,
                        "source_record_ids": sources,
                    },
                ),
                ["Review or clarify the supplied task."],
            ]
        )
        await send(fx, sid, path, "propose", "Use the selected task.")
        operations = (await fx.client.get(path + "/workflow-operations")).json()["operations"]
        if case["expected"] == "write":
            (operation,) = operations
            assert (operation["state"], operation["access_mode"]) == ("pending", "write")
        else:
            assert operations == []
            last_request = fx.bank.providers[-1].stream_calls[-1]
            rejection = "instructions conflict" if case["expected"] == "conflict" else "Read-only"
            assert any(rejection in item.content for item in last_request if item.role == "tool")
        assert (
            await fx.on_core(lambda: fx.host.context.journal.workflows.list_runs(fx.workspace_id))
            == ()
        )
    finally:
        fx.close()


def test_routing_release_requires_evidence_and_passes_a_complete_synthetic_candidate():
    evaluator, path = _routing_eval()
    fixtures = json.loads((path / "holdout.json").read_text())
    planned = [arm for _, arm in evaluator["planned_jobs"](fixtures, scripted=False)]
    manifest = {"fixture_version": evaluator["FIXTURE_VERSION"], "source": "live"}
    rows = []
    judgments = {}
    for arm in planned:
        action = arm["gold"]["action"]
        target = arm["gold"]["target"]
        actions = [(action, "expected", "proposed")] if action in evaluator["ACTION_TOOLS"] else []
        rows.append(
            arm
            | {
                "entry": "interaction",
                "actions": actions,
                "effects": {
                    "runs": False,
                    "nodes": False,
                    "steers": False,
                    "files": False,
                    "drafts": [],
                    "leaf_model_requests": 0,
                    "leaf_tool_executions": 0,
                },
                "ids": {target: "expected"},
                "tools": [],
                "model_calls": 1,
            }
        )
        judgments.setdefault(arm["case"], {})[arm["route"]] = action == "clarify"

    def decision(observed, reviewed=judgments):
        summary = evaluator["summarize"](observed, reviewed, planned=planned)
        return evaluator["release_decision"](
            observed, reviewed, planned=planned, groups=summary, manifest=manifest
        )

    assert decision(rows)["candidate_release"] == "ready"
    assert "missing_trial" in {item["code"] for item in decision(rows[1:])["blockers"]}
    assert "duplicate_trial" in {item["code"] for item in decision([*rows, rows[0]])["blockers"]}
    assert "missing_manual_review" in {item["code"] for item in decision(rows, {})["blockers"]}

    candidate = next(row for row in rows if row["category"] == "running" and row["route"] == "C")
    incorrect = candidate | {
        "attempts": [("resume", "different")],
        "effects": candidate["effects"] | {"drafts": [("draft_create", "new")]},
    }
    held = decision([incorrect if row is candidate else row for row in rows])
    assert held["candidate_release"] == "hold"
    assert {"wrong_actions", "wrong_targets", "unexpected_draft_change"} <= {
        item["code"] for item in held["blockers"]
    }

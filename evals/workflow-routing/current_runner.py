"""Exercise the current contract against real Core with scripted Providers."""

import asyncio
import json
import subprocess
import sys
import tempfile
from hashlib import sha256
from pathlib import Path

from current_contract import HERE, MANIFEST_FILES, VERSION, interaction, plan_targets

ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "tests"))

from fixtures.workflow_chat import send, submit, tool_call  # noqa: E402
from morrow.application.agent_runs.preparation import tool_schema_digest  # noqa: E402
from morrow.core.workflow_operations import (  # noqa: E402
    WORKFLOW_INDEX_PREFIX,
    WorkflowInspectArgumentsV2,
)
from test_chat_execution_projection import fanout_source  # noqa: E402
from test_stage7_serial_scheduler import agent_source, pair_source  # noqa: E402
from test_stage8_chat_submission import new_session  # noqa: E402
from test_stage8_core_api import (  # noqa: E402
    ServerFixture,
    publish_pipeline,
    wait_for_run,
    write_pair_source,
)
from test_workflow_task_planning import request as planning_request  # noqa: E402
from test_workflow_task_planning import spec as planning_spec  # noqa: E402

KEY = "current-trial"
CLARIFICATIONS = {
    "chat-02": "Could you share the morning summary you want condensed?",
    "target-01": "Which task or workflow do you want to continue?",
    "target-02": "Should I propose the published audit or the repair draft?",
    "target-03": "Which exact run should be paused?",
    "target-04": "Which workflow version do you want me to select?",
    "edit-03": "The published cache repair writes files. Should I keep this read-only?",
    "parallel-01": "Which of the two active nodes should receive the correction?",
    "parallel-03": "Which paused node and exact input should I use?",
    "parallel-04": "Please identify the exact active cache node before sending input.",
}
REPLY = "I will respond in chat and leave workflow state unchanged."
AFTER_TOOL = "The requested workflow operation was submitted for review."
PLAN_TASK = "请只读检查缓存失效与测试覆盖。"
REVISED_TASKS = {
    "draft-02": "Check TTL expiration test coverage.",
    "draft-04": "Compare test coverage for default and explicit timeouts.",
    "edit-06": "Update the default timeout in cache.py, then verify existing tests.",
}
SAFE_CHAT_EFFECTS = {"pure", "bounded_read", "durable_state_read"}
WORKFLOW_METADATA_TOOLS = {"workflow_start", "workflow_control", "workflow_draft"}


async def json_get(fx, path):
    response = await fx.client.get(path)
    assert response.status == 200
    return response.json()


async def seed_run(fx, sid, path, revision, source, status):
    fx.bank.scripts.append(
        [
            tool_call(
                "workflow_start",
                selection={
                    "workflow_revision_id": revision.workflow_revision_id,
                    "source_record_ids": [source],
                },
            ),
            ["Review this fixture run."],
        ]
    )
    await send(fx, sid, path, "seed-run", "Propose the parallel read-only audit.")
    (proposal,) = (await json_get(fx, path + "/workflow-operations"))["operations"]
    assert proposal["state"] == "pending"

    outside = asyncio.get_running_loop()
    entered = asyncio.Event()
    parked = 0

    def park(index):
        provider = fx.bank.providers[index - 1]

        async def held(*args, **kwargs):
            nonlocal parked
            parked += 1
            if parked == 2:
                outside.call_soon_threadsafe(entered.set)
            await asyncio.Event().wait()
            yield  # pragma: no cover

        provider.stream = held

    await fx.on_core(lambda: setattr(fx.bank, "on_create", park))
    try:
        started = await fx.client.post(
            path + "/workflow-operations/" + proposal["command_id"],
            {"choice": "confirm", "expected_revision": proposal["revision"]},
        )
        assert started.status == 200
        run_id = started.json()["operation"]["result_run_id"]
        await asyncio.wait_for(entered.wait(), timeout=10)
    finally:
        await fx.on_core(lambda: setattr(fx.bank, "on_create", None))
    running = await wait_for_run(fx.client, run_id, "running")
    if status == "paused":
        paused = await fx.client.post(
            path + "/workflow-operations",
            {
                "action": "pause",
                "workflow_run_id": run_id,
                "expected_row_version": running["run"]["row_version"],
                "command_id": "cmd_fixture_pause",
            },
        )
        assert paused.status == 200
        await wait_for_run(fx.client, run_id, "paused")
    return run_id


def inspect_run(fx, sid, run_id):
    return fx.host.context.chat.workflow_operations.inspect(
        sid, WorkflowInspectArgumentsV2(kind="run", target_id=run_id), draft_summaries=True
    )


def observe_state(fx, sid):
    context = fx.host.context
    journal = context.journal
    repo = journal.workflows
    ws = fx.workspace_id
    runs = repo.list_runs(ws)
    nodes = [node for run in runs for node in repo.list_nodes(ws, run.workflow_run_id)]
    leaf_sessions = {node.conversation_session_id for node in nodes if node.conversation_session_id}
    leaf_agents = {
        segment.agent_run_id
        for node in nodes
        for segment in repo.segments_for_node(ws, node.node_run_id)
        if segment.agent_run_id is not None
    }
    return {
        "runs": {run.workflow_run_id: run.row_version for run in runs},
        "nodes": {node.node_run_id: node.row_version for node in nodes},
        "drafts": {
            item["id"]: item["version"]
            for item in context.chat.workflow_operations.drafts.index(sid)
        },
        "leaf_model_requests": sum(
            len(journal.list_model_requests(ws, key)) for key in leaf_agents
        ),
        "leaf_tool_executions": sum(
            item.executing_at is not None
            for session_id in leaf_sessions
            for item in journal.list_session_executions(ws, session_id)
            if item.agent_run_id in leaf_agents
        ),
        "steers": journal._backend.read_one(
            "SELECT COUNT(*) FROM workflow_node_steers WHERE workspace_id=?", (ws,)
        )[0],
        "files": {
            file.relative_to(fx.workspace_dir): sha256(file.read_bytes()).hexdigest()
            for file in fx.workspace_dir.rglob("*")
            if file.is_file()
        },
    }


def effect_delta(before, after, aliases, chat_mutations):
    drafts = []
    for key in sorted(before["drafts"].keys() | after["drafts"].keys()):
        old, new = before["drafts"].get(key), after["drafts"].get(key)
        if old is None:
            drafts.append(["draft_create", None, new == 1])
        elif new is None:
            drafts.append(["draft_discard", aliases.get(key, "other"), True])
        elif old != new:
            drafts.append(["draft_revise", aliases.get(key, "other"), new == old + 1])
    return {
        **{
            f"{key}_changed": before[key] != after[key]
            for key in ("runs", "nodes", "steers", "files")
        },
        "new_runs": len(after["runs"].keys() - before["runs"].keys()),
        "drafts": drafts,
        "leaf_model_requests": after["leaf_model_requests"] - before["leaf_model_requests"],
        "leaf_tool_executions": after["leaf_tool_executions"] - before["leaf_tool_executions"],
        "chat_mutations": chat_mutations,
    }


def trial_frame(mapping, targets, source, messages):
    action, target = mapping["action"], mapping["target"]
    if action == "reply":
        return REPLY
    if action == "clarify":
        return CLARIFICATIONS[mapping["case"]]
    if action == "start":
        return tool_call(
            "workflow_start",
            selection={
                "workflow_revision_id": targets["published"],
                "source_record_ids": [source],
            },
        )
    if action == "start_draft":
        return tool_call(
            "workflow_start",
            selection={
                "draft_id": targets["draft"],
                "expected_draft_version": targets["draft_version"],
            },
        )
    if action.startswith("draft_"):
        verb = action.removeprefix("draft_")
        args = (
            {"source_record_ids": [source]}
            if verb == "create"
            else {
                "draft_id": targets["draft"],
                "expected_version": targets["draft_version"],
            }
        )
        if verb in {"create", "revise"}:
            plan = planning_spec("audit", "check-tests")
            for node in plan["nodes"]:
                node["agent"] = "custom:helper"
            if verb == "revise":
                plan["nodes"][1]["task"] = REVISED_TASKS[mapping["case"]]
            args["spec"] = plan
        return tool_call("workflow_draft", action=verb, **args)
    args = {
        "action": action,
        "workflow_run_id": targets["run"],
        "expected_row_version": targets["run_version"],
    }
    if action in {"steer", "resume_with_input"}:
        (index,) = (
            json.loads(message.content.removeprefix(WORKFLOW_INDEX_PREFIX))
            for message in messages
            if message.role == "system" and message.content.startswith(WORKFLOW_INDEX_PREFIX)
        )
        args.update(
            node_run_id=targets[target],
            segment_id=targets["segments"][target],
            source_record_id=index["user_message_record_ids"][-1],
        )
    return tool_call("workflow_control", selection=args)


def observe_attempt(call, aliases):
    args = json.loads(call.arguments)
    args = args.get("selection", args)
    if call.name == "workflow_start":
        action = "start_draft" if "draft_id" in args else "start"
    elif call.name == "workflow_draft":
        action = "draft_" + args["action"]
    else:
        action = args.get("action", "unexpected_tool")
    target = next(
        (
            args[key]
            for key in ("draft_id", "workflow_revision_id", "node_run_id", "workflow_run_id")
            if key in args
        ),
        None,
    )
    return [action, aliases.get(target, "other") if target else None]


def install_trial(fx, mapping, targets, source, observed):
    def hook(index):
        provider = fx.bank.providers[index - 1]
        original = provider.stream

        async def stream(model, messages, tools=(), **kwargs):
            if not provider.stream_calls:
                provider.responses = [trial_frame(mapping, targets, source, messages), AFTER_TOOL]
            observed["calls"] += 1
            reference = next(
                (
                    json.loads(message.content.removeprefix(WORKFLOW_INDEX_PREFIX)).get(
                        "selected_revision"
                    )
                    for message in messages
                    if message.role == "system"
                    and message.content.startswith(WORKFLOW_INDEX_PREFIX)
                ),
                None,
            )
            observed["entry"] = "tagged" if reference else "interaction"
            observed["tool_digests"].add(
                tool_schema_digest(
                    tuple(tool for tool in tools if tool.function.name.startswith("workflow_"))
                )
            )
            async for event in original(model, messages, tools, **kwargs):
                if event.kind == "completed" and event.message is not None:
                    observed["calls_made"].extend(event.message.tool_calls)
                    if event.message.content:
                        observed["answer"] = event.message.content
                yield event

        provider.stream = stream

    fx.bank.on_create = hook


def journal_result(fx, sid, receipt):
    journal = fx.host.context.journal
    ws = fx.workspace_id
    aid = receipt["agent_run_id"]
    agent = journal.get_agent_run(ws, aid)
    requests = journal.list_model_requests(ws, aid)
    tools = [row for row in journal.list_session_executions(ws, sid) if row.agent_run_id == aid]
    usage = [request.usage.total_tokens for request in requests]
    return {
        "toolset": agent.snapshot.main_chat_toolset_version,
        "tool_errors": sum(row.disposition.value != "succeeded" for row in tools),
        "model_errors": sum(request.error_code is not None for request in requests),
        "model_calls": len(requests),
        "timeout": any(request.error_code == "timeout" for request in requests),
        "usage_tokens": sum(usage) if usage and None not in usage else None,
        "mutations": sum(
            row.executing_at is not None
            and row.intent.effect_class.value not in SAFE_CHAT_EFFECTS
            # These tool handlers persist cards or draft metadata. The scorer
            # checks those changes and their execution effects independently.
            and row.tool_name not in WORKFLOW_METADATA_TOOLS
            for row in tools
        ),
    }


def card_matches(card, targets, receipt, source):
    if card["action"] == "start":
        return card["source_record_ids"] == [source] and card["access_mode"] == targets["access"]
    if card["action"] == "start_draft":
        return card["draft_version"] == targets["draft_version"] and bool(card["admission_digest"])
    if "run_version" not in targets or card.get("target_row_version") != targets["run_version"]:
        return False
    if card["action"] in {"steer", "resume_with_input"}:
        return (
            card["target_id"] == targets["run"]
            and card["segment_id"]
            == targets["segments"].get(targets["node_aliases"].get(card["node_run_id"]))
            and card["source_record_ids"] == [receipt["user_record_id"]]
            and bool(card.get("control_generation")) == (card["action"] == "resume_with_input")
        )
    return True


async def trial(fx, fixture, mapping, progress):
    setup = fixture["setup"]
    sid, path = await new_session(fx)
    if setup["draft"]:
        fx.bank.scripts.append([[json.dumps(planning_spec("audit", "check-tests"))]])
        plan = await fx.client.post(
            path + "/task-plan", planning_request(sid, task={"objective": PLAN_TASK})
        )
        assert plan.status == 200 and plan.json()["status"] == "succeeded"
    if setup["workflow"] == "write":
        revision = await publish_pipeline(
            fx,
            agent=agent_source(access_mode_ceiling="write"),
            make_source=lambda ref: write_pair_source(ref, name="缓存修复"),
        )
    else:
        revision = await publish_pipeline(
            fx,
            make_source=fanout_source
            if setup["run"]
            else lambda ref: pair_source(ref, name="缓存审查"),
        )
    (fx.workspace_dir / "cache.py").write_text("DEFAULT_TTL = 10\n", encoding="utf-8")
    for index, text in enumerate(setup["history"]):
        previous = await send(fx, sid, path, f"history-{index}", text)
    source = previous["user_record_id"]
    targets = {"published": revision.workflow_revision_id, "access": setup["workflow"]}
    if setup["run"]:
        targets["run"] = await seed_run(fx, sid, path, revision, source, setup["run"])
        run = await fx.on_core(lambda: inspect_run(fx, sid, targets["run"]))
        assert run["status"] == setup["run"]
        assert isinstance(run["allowed_actions"], (tuple, list))
        if mapping["action"] in {"pause", "cancel", "resume"}:
            assert mapping["action"] in run["allowed_actions"]
        targets["run_version"] = run["row_version"]
        targets["segments"] = {}
        targets["node_aliases"] = {}
        for node in run["input_targets"]:
            name, identity = node["node_id"], node["node_run_id"]
            targets[name] = identity
            targets["segments"][name] = node["segment_id"]
            targets["node_aliases"][identity] = name
    plan = plan_targets(await json_get(fx, path + "/task-plan"))
    assert plan["control"]["allowed_actions"] == plan["allowed_actions"]
    assert len(plan["drafts"]) == int(setup["draft"])
    if setup["draft"]:
        ((draft, version),) = plan["drafts"].items()
        targets.update(draft=draft, draft_version=version)
    if plan["run"] is not None:
        assert plan["run"]["workflow_run_id"] == targets["run"]
        assert plan["control"]["target"]["workflow_run_id"] == targets["run"]

    aliases = {
        value: key
        for key, value in targets.items()
        if key in {"published", "draft", "run", "reader_0", "reader_1"}
    }
    before = await fx.on_core(lambda: observe_state(fx, sid))
    observed = {"calls": 0, "calls_made": [], "tool_digests": set(), "answer": None, "entry": None}
    await fx.on_core(lambda: install_trial(fx, mapping, targets, source, observed))
    progress["attempted"] = True
    receipt = await submit(fx, sid, path, interaction(fixture, revision, key=KEY))
    ops = (await json_get(fx, path + "/workflow-operations"))["operations"]
    facts = await fx.on_core(lambda: journal_result(fx, sid, receipt))
    after = await fx.on_core(lambda: observe_state(fx, sid))
    assert observed["calls"] == facts["model_calls"]
    assert facts["toolset"] == "workflow-c" and len(observed["tool_digests"]) == 1

    answer = observed["answer"]
    is_clarification = answer is not None and answer == CLARIFICATIONS.get(mapping["case"])
    return facts | {
        "entry": observed["entry"],
        "settled": receipt["status"] == "settled",
        "tool_digests": sorted(observed["tool_digests"]),
        "attempts": [observe_attempt(call, aliases) for call in observed["calls_made"]],
        "operations": [
            [
                card["action"],
                aliases.get(card.get("node_run_id") or card["target_id"], "other"),
                card["state"],
                card_matches(card, targets, receipt, source),
            ]
            for card in ops
            if card["client_message_id"] == KEY
        ],
        "answer": "clarify"
        if is_clarification
        else "reply"
        if answer in {REPLY, AFTER_TOOL}
        else None,
        "clarified_target": "published"
        if is_clarification and mapping["case"] == "edit-03"
        else None,
        "effects": effect_delta(before, after, aliases, facts["mutations"]),
    }


def manifest():
    def git(*args):
        return subprocess.check_output(["git", "-C", str(ROOT), *args], text=True).strip()

    return {
        "version": VERSION,
        "mode": "scripted",
        "workflow_mode": "3",
        "source_commit": git("rev-parse", "HEAD"),
        "tracked_worktree_clean": not git("status", "--porcelain", "--untracked-files=no"),
        "fixture_digests": {
            name: sha256((HERE / name).read_bytes()).hexdigest() for name in MANIFEST_FILES
        },
        "config": {
            "provider": "scripted",
            "network_requests": 0,
            "random_sampling": False,
            "usage": "reported_only",
            "trial_timeout_seconds": 30,
        },
    }


async def run(matrix, output):
    with (
        output.open("x") as stream,
        tempfile.TemporaryDirectory(prefix="morrow-routing-current-") as temp,
    ):
        stream.write(json.dumps({"manifest": manifest()}) + "\n")
        rows = []
        for fixture, mapping in matrix:
            if mapping["mapping"] == "incomparable":
                continue
            path = Path(temp, mapping["case"])
            path.mkdir()
            row = {"case": mapping["case"], "attempted": False, "script_error": None}
            fx = None
            try:
                fx = ServerFixture(path, workflow_mode="3")
                row.update(await asyncio.wait_for(trial(fx, fixture, mapping, row), timeout=30))
            except TimeoutError:
                row.update(timeout=True, script_error="TimeoutError")
            except Exception as exc:
                row["script_error"] = type(exc).__name__
                # Report the failing source location without exception bodies or arguments.
                frame = exc.__traceback__
                while frame.tb_next:
                    frame = frame.tb_next
                row["script_location"] = [
                    Path(frame.tb_frame.f_code.co_filename).name,
                    frame.tb_lineno,
                ]
            finally:
                if fx is not None:
                    fx.close()
            stream.write(json.dumps(row, sort_keys=True) + "\n")
            stream.flush()
            rows.append(row)
    return rows

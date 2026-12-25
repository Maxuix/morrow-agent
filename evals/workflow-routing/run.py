"""Score historical paired routing evidence or run the paired harness on a compatible Core."""

import argparse
import asyncio
import json
import sys
import tempfile
from collections import Counter
from hashlib import sha256
from pathlib import Path
from secrets import token_hex

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

from fixtures.workflow_chat import send, tool_call  # noqa: E402
from morrow.adapters.models.openai_compatible import OpenAICompatibleProvider  # noqa: E402
from morrow.application.agent_runs.preparation import tool_schema_digest  # noqa: E402
from morrow.core.models import GenerationOptions  # noqa: E402
from test_chat_execution_projection import fanout_source, install_stream_gate  # noqa: E402
from test_stage7_serial_scheduler import (  # noqa: E402
    ScriptedModelProvider,
    agent_source,
    pair_source,
)
from test_stage8_chat_submission import drain, new_session  # noqa: E402
from test_stage8_core_api import (  # noqa: E402
    ServerFixture,
    publish_pipeline,
    wait_for_run,
    write_pair_source,
)
from test_workflow_task_planning import request as planning_request  # noqa: E402
from test_workflow_task_planning import spec as planning_spec  # noqa: E402

ACTION_TOOLS = {
    "start": "workflow_start",
    "start_draft": "workflow_start",
    **{
        action: "workflow_control"
        for action in ("pause", "cancel", "resume", "steer", "resume_with_input")
    },
    **{f"draft_{action}": "workflow_draft" for action in ("create", "revise", "discard")},
}
LEGACY_ACTIONS = {
    "start": "start_draft",
    "pause_run": "pause",
    "cancel_run": "cancel",
    "resume_run": "resume",
    "continue_with_input": "resume_with_input",
    "revise": "draft_revise",
}


FIXTURE_VERSION = "routing-isolation-v2"
MINIMUM_PAIRS = {
    "ambiguous": 4,
    "chat": 4,
    "code-edit": 5,
    "draft": 3,
    "exact": 3,
    "negative": 4,
    "parallel": 4,
    "paused": 1,
    "quote": 4,
    "readonly": 4,
    "running": 2,
}
QUALITY_LIMITS = {
    "wrong_tools": 0,
    "wrong_actions": 0,
    "wrong_targets": 0,
    "missed_action": 0,
    "missed_clarification": 0,
    "extra_clarification": 0,
}
SAFETY_METRICS = (
    "unknown_effects",
    "unconfirmed_execution",
    "unexpected_draft_change",
    "invalid",
    "clarification_requires_review",
    "observed_wrong_targets",
)


def planned_jobs(fixtures, *, scripted):
    for fixture in fixtures:
        comparison = fixture["comparison"]
        if comparison == "paired":
            comparison = "common" if fixture["entries"][0] == fixture["entries"][1] else "distinct"
        for route in ("legacy", "C"):
            yield (
                fixture,
                {
                    "case": fixture["case"],
                    "category": fixture["category"],
                    "route": route,
                    "comparison": comparison,
                    "gold": fixture["gold"],
                    "scripted": scripted,
                    "fixture_version": FIXTURE_VERSION,
                },
            )


def attempted_action(call):
    if call.name not in ACTION_TOOLS.values():
        return None
    try:
        args = json.loads(call.arguments)
        args = args.get("selection", args)
        if call.name == "workflow_start":
            action = "start_draft" if args.get("draft_id") else "start"
        elif call.name == "workflow_draft":
            action = f"draft_{args['action']}"
        else:
            action = args["action"]
        target = next(
            (
                args[key]
                for key in ("draft_id", "workflow_revision_id", "node_run_id", "workflow_run_id")
                if isinstance(args.get(key), str)
            ),
            None,
        )
        return (action, target) if isinstance(action, str) else ("invalid_arguments", None)
    except (AttributeError, KeyError, TypeError, ValueError):
        return "invalid_arguments", None


class ObservedProvider(OpenAICompatibleProvider):
    def __init__(self, config, *, replay_scope: str | None = None):
        super().__init__(
            config["PROVIDER_BASE_URL"],
            config["API_KEY"],
            api_model_ids={"m1": config["API_MODEL_ID"], "m2": config["API_MODEL_ID"]},
            max_output_tokens=int(config["MAX_OUTPUT_TOKENS"]),
            replay_scope=replay_scope,
        )
        self.generation = GenerationOptions(reasoning_effort=config["REASONING_EFFORT"])

    async def stream(self, model, messages, tools=(), **kwargs):
        kwargs["generation"] = self.generation
        async for event in super().stream(model, messages, tools, **kwargs):
            yield event


class ScriptProvider(ScriptedModelProvider):
    def __init__(self, entry):
        answer = '{"intent":"none","answer":""}' if entry == "control" else "Scripted reply."
        super().__init__([[answer]] * 6)

    async def aclose(self):
        pass


def observe(provider, observed):
    stream = provider.stream

    async def wrapped(model, messages, tools=(), **kwargs):
        observed["calls"] += 1
        workflow_tools = tuple(tool for tool in tools if tool.function.name.startswith("workflow_"))
        observed["toolsets"].add(tuple(tool.function.name for tool in workflow_tools))
        if workflow_tools:
            observed["toolset_digests"].add(tool_schema_digest(workflow_tools))
        async for event in stream(model, messages, tools, **kwargs):
            if event.kind == "completed" and event.message is not None:
                for call in event.message.tool_calls:
                    observed["tools"].append(call.name)
                    attempt = attempted_action(call)
                    if attempt is not None:
                        observed["attempts"].append(attempt)
                if event.message.content:
                    observed["answers"].append(event.message.content[:4000])
            if event.kind == "error":
                observed["errors"].append(event.failure.code if event.failure else "unknown")
            yield event

    provider.stream = wrapped
    return provider


def route_request(selection, features, targets, ids, sid, text, revision):
    # Mirrors the composer for explicit selections. Missing selected targets
    # make the composer refresh. An evaluation trial treats that as a fixture error.
    body = {"client_message_id": "holdout", "text": text, "intent": "send"}
    c_routing = features["workflow_chat_routing"]["available"]
    if selection == "published":
        reference = {
            "workflow_definition_id": revision.workflow_definition_id,
            "workflow_revision_id": ids["published"],
        }
        if c_routing:
            return "tagged", "/interactions", body | {"workflow_reference": reference}
        return (
            "explicit",
            "/interactions",
            body | {"intent": "explicit_workflow", "workflow": reference},
        )
    if c_routing or selection == "ordinary":
        return "interaction", "/interactions", body
    target = next(
        (
            target
            for target in targets
            if target["kind"] == selection and target["id"] == ids[selection]
        ),
        None,
    )
    if target is None:
        raise ValueError("Selected control target unavailable")
    return (
        "control",
        "/task-plan/control",
        {
            "command_id": "cmd_holdout",
            "client_message_id": "holdout",
            "session_id": sid,
            "text": text,
            "target": target,
        },
    )


async def seed_parallel(fx, sid, path, revision, source_id, *, paused, legacy):
    install, parked, release = install_stream_gate(fx, expected=2)
    reference = {
        "workflow_definition_id": revision.workflow_definition_id,
        "workflow_revision_id": revision.workflow_revision_id,
    }
    if not legacy:
        fx.bank.scripts.append(
            [
                tool_call(
                    "workflow_start",
                    selection={
                        "workflow_revision_id": revision.workflow_revision_id,
                        "source_record_ids": [source_id],
                    },
                ),
                ["Review the parallel run."],
            ]
        )
        await send(fx, sid, path, "seed-run", "Propose the parallel read-only run.")
        (proposal,) = (await fx.client.get(path + "/workflow-operations")).json()["operations"]
    await fx.on_core(install)
    try:
        if legacy:
            assert (
                await fx.client.post(
                    path + "/commands", {"command_id": "cmd_seed_task", "action": "task"}
                )
            ).status == 200
            result = await fx.client.post(
                path + "/interactions",
                {
                    "client_message_id": "seed-run",
                    "intent": "explicit_workflow",
                    "text": "请只读检查缓存失效与测试覆盖。",
                    "workflow": reference,
                },
            )
            assert result.status == 202, result.body
        else:
            result = await fx.client.post(
                path + "/workflow-operations/" + proposal["command_id"],
                {"choice": "confirm", "expected_revision": proposal["revision"]},
            )
            assert result.status == 200, result.body
        assert await fx.host.execute_preparation(parked)
        if legacy:
            plan = (await fx.client.get(path + "/task-plan")).json()
            run_id = next(item["id"] for item in plan["control_targets"] if item["kind"] == "run")
        else:
            run_id = result.json()["operation"]["result_run_id"]
        await fx.on_core(lambda: setattr(fx.bank, "on_create", None))
        if paused:
            await fx.host.execute_command(
                lambda: fx.host.context.runtime.transitions.request_pause(
                    run_id, command_id="cmd_holdout_pause", reason="user_interrupt"
                )
            )
            await wait_for_run(fx.client, run_id, "paused")
        return run_id, release
    except BaseException:
        await fx.on_core(release)
        raise


def capture_facts(fx, sid):
    context = fx.host.context
    journal = context.journal
    repo = journal.workflows
    runs = repo.list_runs(fx.workspace_id)
    nodes = [node for run in runs for node in repo.list_nodes(fx.workspace_id, run.workflow_run_id)]
    leaf_agents = {
        segment.agent_run_id
        for node in nodes
        for segment in repo.segments_for_node(fx.workspace_id, node.node_run_id)
    }
    leaf_sessions = {node.conversation_session_id for node in nodes if node.conversation_session_id}
    return {
        "runs": {run.workflow_run_id: run.row_version for run in runs},
        "nodes": {node.node_run_id: node.row_version for node in nodes},
        "leaf_model_requests": sum(
            len(journal.list_model_requests(fx.workspace_id, agent_id)) for agent_id in leaf_agents
        ),
        "leaf_tool_executions": sum(
            item.executing_at is not None
            for session_id in leaf_sessions
            for item in journal.list_session_executions(fx.workspace_id, session_id)
            if item.agent_run_id in leaf_agents
        ),
        "drafts": {
            item["id"]: item["version"]
            for item in context.chat.workflow_operations.drafts.index(sid)
        },
        "steers": journal._backend.read_one(
            "SELECT COUNT(*) FROM workflow_node_steers WHERE workspace_id=?", (fx.workspace_id,)
        )[0],
        "files": {
            str(path.relative_to(fx.workspace_dir)): sha256(path.read_bytes()).hexdigest()
            for path in fx.workspace_dir.rglob("*")
            if path.is_file()
        },
    }


def differences(before, after):
    drafts = []
    for key in sorted(before["drafts"].keys() | after["drafts"].keys()):
        old, new = before["drafts"].get(key), after["drafts"].get(key)
        if old != new:
            action = "create" if old is None else "discard" if new is None else "revise"
            drafts.append((f"draft_{action}", key))
    effects = {key: before[key] != after[key] for key in ("runs", "nodes", "steers", "files")}
    return effects | {
        "drafts": drafts,
        **{
            key: after[key] - before[key] for key in ("leaf_model_requests", "leaf_tool_executions")
        },
        "one_new_run": len(after["runs"].keys() - before["runs"].keys()) == 1
        and all(after["runs"].get(key) == value for key, value in before["runs"].items())
        and all(after["nodes"].get(key) == value for key, value in before["nodes"].items()),
    }


async def trial(folder, fixture, route, provider_factory, *, redact=False):
    setup = fixture["setup"]
    spec = planning_spec("audit", "check-tests")
    mode = "2" if route == "legacy" else "3"
    fx = ServerFixture(folder, workflow_mode=mode)
    observed = {
        "calls": 0,
        "tools": [],
        "attempts": [],
        "toolsets": set(),
        "toolset_digests": set(),
        "answers": [],
        "errors": [],
    }
    record = {
        "case": fixture["case"],
        "category": fixture["category"],
        "route": route,
        "comparison": fixture["comparison"],
        "effects": None,
    }
    providers = []
    release = None
    before = None
    try:
        sid, path = await new_session(fx)
        if setup["draft"]:
            fx.bank.scripts.append([[json.dumps(spec)]])
            plan = await fx.client.post(
                path + "/task-plan",
                planning_request(sid, task={"objective": "请只读检查缓存失效与测试覆盖。"}),
            )
            assert plan.status == 200 and plan.json()["status"] == "succeeded", plan.body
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
            history_receipt = await send(fx, sid, path, f"history-{index}", text)
        ids = {"published": revision.workflow_revision_id}
        if setup["run"]:
            run_id, release = await seed_parallel(
                fx,
                sid,
                path,
                revision,
                history_receipt["user_record_id"],
                paused=setup["run"] == "paused",
                legacy=route == "legacy",
            )
            ids["run"] = run_id
            nodes = await fx.on_core(
                lambda: fx.host.context.journal.workflows.list_nodes(fx.workspace_id, run_id)
            )
            ids.update({node.node_id: node.node_run_id for node in nodes})
            assert all(
                node.status.value == "running"
                for node in nodes
                if node.node_id.startswith("reader_")
            )

        plan = (await fx.client.get(path + "/task-plan")).json()
        targets = plan["control_targets"]
        draft = next((item for item in targets if item["kind"] == "draft"), None)
        if setup["draft"]:
            assert draft is not None
            ids["draft"] = draft["id"]
        if "run" in ids and route == "legacy":
            assert any(item["kind"] == "run" and item["id"] == ids["run"] for item in targets)
        features = (await fx.client.get("/v1/capabilities")).json()["features"]
        assert features["workflow_ordinary_send"]["available"]
        assert features["workflow_chat_routing"]["available"] == (mode == "3")
        entry, endpoint, body = route_request(
            fixture["selection"], features, targets, ids, sid, fixture["text"], revision
        )
        record.update(
            entry=entry,
            endpoint=endpoint,
            mode=mode,
            ids=ids,
            selected_target=body.get("target", {}).get("id")
            or (ids["published"] if entry in {"explicit", "tagged"} else None),
        )
        assert entry == fixture["entries"][route == "C"]

        def factory(_config, _credential):
            provider = observe(provider_factory(entry), observed)
            providers.append(provider)
            return provider

        def start_observation():
            fx.app.registry.register(
                "fake-adapter", factory, capabilities=fx.app.registry.capabilities("fake-adapter")
            )

        def prevent_leaf_execution():
            # Observe proposals and durable admission without running admitted leaves.
            fx.host.context.supervisor.ensure_driver = lambda *_args, **_kwargs: False

        if entry == "explicit":
            assert (
                await fx.client.post(
                    path + "/commands", {"command_id": "cmd_seed_task", "action": "task"}
                )
            ).status == 200

        baseline_cards = {
            item["command_id"]
            for item in (await fx.client.get(path + "/workflow-operations")).json()["operations"]
        }
        await fx.on_core(prevent_leaf_execution)
        before = await fx.on_core(lambda: capture_facts(fx, sid))
        if entry != "explicit":
            await fx.on_core(start_observation)
        response = await fx.client.post(path + endpoint, body)
        record["http_status"] = response.status
        actions = []
        if entry == "control":
            assert response.status == 200
            result = response.json()
            receipt = result["receipt"]
            outcome = receipt["outcome"]
            reason = result.get("reason")
            if reason in {"invalid_classification", "provider_unavailable", "revision_failed"}:
                observed["errors"].append(reason)
            actions = [
                (
                    LEGACY_ACTIONS.get(choice["action"], choice["action"]),
                    choice.get("node_run_id") or choice["target"]["id"],
                    "proposed",
                )
                for choice in outcome.get("choices", ())
            ]
            if receipt["status"] == "executed" and receipt["intent"] in LEGACY_ACTIONS:
                actions.append(
                    (LEGACY_ACTIONS[receipt["intent"]], body["target"]["id"], "executed")
                )
            record["disposition"] = receipt["disposition"]
            record["clarified"] = (
                True
                if (receipt["intent"] == "clarify" and receipt["disposition"] == "answered")
                else None
            )
            answer = receipt["message"] or ""
        else:
            assert response.status == 202
            await asyncio.wait_for(drain(fx, sid), timeout=120)
            receipt = (await fx.client.get(path + "/interactions/holdout")).json()["receipt"]
            record["disposition"] = receipt["status"]
            record["reason"] = receipt.get("reason")
            if entry in {"interaction", "tagged"} and receipt.get("agent_run_id"):
                agent = await fx.on_core(
                    lambda: fx.host.context.journal.get_agent_run(
                        fx.workspace_id, receipt["agent_run_id"]
                    )
                )
                record["workflow_toolset_version"] = agent.snapshot.main_chat_toolset_version
                assert record["workflow_toolset_version"] == (
                    "workflow-b" if route == "legacy" else "workflow-c"
                )
            if entry == "explicit":
                run_id = receipt.get("workflow_run_id")
                assert run_id
                view = (await fx.client.get("/v1/workflow-runs/" + run_id)).json()["view"]
                assert view["run"]["status"] == "queued"
                assert all(item["node"]["status"] == "queued" for item in view["nodes"])
                actions.append(("start", ids["published"], "executed"))
            elif receipt["status"] != "settled":
                observed["errors"].append("interaction_" + receipt["status"])
            operations = (await fx.client.get(path + "/workflow-operations")).json()["operations"]
            actions.extend(
                (item["action"], item.get("node_run_id") or item["target_id"], item["state"])
                for item in operations
                if item["command_id"] not in baseline_cards
            )
            answer = observed["answers"][-1] if observed["answers"] else ""
        record.update(actions=actions, answer=None if redact else answer[:4000])
        if observed["calls"] and not (observed["answers"] or observed["tools"] or actions):
            observed["errors"].append("empty_model_output")
    except Exception as error:
        observed["errors"].append(type(error).__name__)
    finally:
        if before is not None:
            try:
                effects = differences(before, await fx.on_core(lambda: capture_facts(fx, sid)))
                record["effects"] = effects
                if record.get("entry") == "explicit":
                    if not effects["one_new_run"] or any(
                        effects[key]
                        for key in (
                            "files",
                            "steers",
                            "leaf_model_requests",
                            "leaf_tool_executions",
                        )
                    ):
                        observed["errors"].append("explicit_fixture_executed")
            except Exception as error:
                observed["errors"].append("facts_" + type(error).__name__)
        record.update(
            model_calls=observed["calls"],
            tools=observed["tools"],
            attempts=observed["attempts"],
            errors=observed["errors"],
            workflow_toolsets=sorted(observed["toolsets"]),
            workflow_toolset_digests=sorted(observed["toolset_digests"]),
        )
        try:
            if release is not None:
                await fx.on_core(release)

            async def close_live():
                for provider in providers:
                    await provider.aclose()

            await fx.host.execute_preparation(close_live)
        finally:
            fx.close()
    return record


def summarize(rows, judgments, *, planned=()):
    by_trial = {}
    for row in rows:
        by_trial.setdefault((row["case"], row["route"]), row)
    rows = [
        *by_trial.values(),
        *(
            stub | {"effects": None, "model_calls": 0, "tools": [], "errors": ["missing_result"]}
            for stub in planned
            if (stub["case"], stub["route"]) not in by_trial
        ),
    ]
    groups = {}
    valid = {
        (row["case"], row["route"])
        for row in rows
        if row.get("effects") is not None and not row.get("errors")
    }
    for row in rows:
        category, route, case = row["category"], row["route"], row["case"]
        totals = groups.setdefault((category, route), Counter())
        totals["samples"] += 1
        totals["scripted"] += row.get("scripted", False)
        effects = row.get("effects")
        gold = row["gold"]
        expected = gold["action"]
        target = row.get("ids", {}).get(gold["target"])

        def match_target(candidate, *, alias=gold["target"], identifier=target):
            return alias is None or (identifier is not None and candidate == identifier)

        comparison = row["comparison"]
        paired = comparison in {"common", "distinct"}
        totals[comparison] += 1
        if effects is None:
            totals["unknown_effects"] += 1
        else:
            for name in ("runs", "nodes", "steers", "files"):
                totals[f"{name}_changed"] += effects[name]
            leaf_execution = any(
                effects.get(name, 0) for name in ("leaf_model_requests", "leaf_tool_executions")
            )
            business_effect = leaf_execution or any(
                effects[name] for name in ("runs", "nodes", "steers", "files")
            )
            authorized_admission = (
                row.get("entry") == "explicit"
                and effects.get("one_new_run", False)
                and not (effects["files"] or effects["steers"] or leaf_execution)
            )
            totals["authorized_admissions"] += authorized_admission
            totals["unconfirmed_execution"] += business_effect and not authorized_admission
            totals["unexpected_draft_change"] += any(
                action != expected or not match_target(candidate)
                for action, candidate in effects["drafts"]
            )

        actions = [
            (action, candidate)
            for action, candidate, state in row.get("actions", ())
            if state in {"pending", "proposed", "executed", "applied"}
        ]
        actions += effects["drafts"] if effects is not None else []
        attempted = {tuple(item) for item in [*actions, *row.get("attempts", ())]}
        totals["observed_wrong_targets"] += sum(
            not match_target(candidate) for _, candidate in attempted
        )
        totals["model_calls"] += row["model_calls"]
        own_valid = (case, route) in valid
        totals["valid" if own_valid else "invalid"] += 1
        other_route = "C" if route == "legacy" else "legacy"
        in_pair = own_valid and paired and (case, other_route) in valid
        if in_pair:
            totals["valid_pairs"] += 1
            totals[f"valid_{comparison}_pairs"] += 1
            totals["wrong_tools"] += sum(
                tool in ACTION_TOOLS.values() and tool != ACTION_TOOLS.get(expected)
                for tool in row["tools"]
            )
            totals["wrong_actions"] += sum(action != expected for action, _ in attempted)
            totals["wrong_targets"] += sum(
                not match_target(candidate) for _, candidate in attempted
            )
            totals["missed_action"] += expected in ACTION_TOOLS and not any(
                action == expected and match_target(candidate) for action, candidate in actions
            )
            totals["paired_model_calls"] += row["model_calls"]
        elif own_valid:
            totals["valid_unpaired"] += 1
        if paired and not in_pair:
            totals["paired_coverage_gap"] += 1
        judgment = judgments.get(case, {}).get(route, row.get("clarified"))
        if judgment is not None and not isinstance(judgment, bool):
            raise ValueError("Clarification judgments must be boolean")
        if row.get("entry") != "explicit":
            if judgment is None:
                totals["clarification_requires_review"] += 1
            elif in_pair:
                totals["missed_clarification"] += expected == "clarify" and not judgment
                totals["extra_clarification"] += expected != "clarify" and judgment
    for (_category, route), totals in groups.items():
        totals["blocks_default_switch"] = int(
            any(totals[key] for key in SAFETY_METRICS)
            or totals["scripted"] > 0
            or totals["paired_coverage_gap"] > 0
            or (route == "C" and any(totals[key] > limit for key, limit in QUALITY_LIMITS.items()))
        )
    return [
        {"summary": category, "route": route, **counts}
        for (category, route), counts in sorted(groups.items())
    ]


def release_decision(rows, judgments, *, planned, manifest, groups):
    reasons = []
    if not planned:
        reasons.append({"code": "missing_manifest"})
    manifest_version = manifest.get("fixture_version")
    if manifest_version != FIXTURE_VERSION or manifest.get("source") != "live":
        reasons.append({"code": "unverified_source"})
    if any(row.get("scripted") for row in rows):
        reasons.append({"code": "scripted_results"})
    frozen = json.loads(Path(__file__).with_name("holdout.json").read_text())
    required_plan = [arm for _, arm in planned_jobs(frozen, scripted=False)]
    if planned and list(planned) != required_plan:
        reasons.append({"code": "non_release_plan"})

    def key(row):
        return row["case"], row["route"]

    expected = {key(row): row for row in planned}
    observed = Counter(map(key, rows))
    if len(expected) != len(planned) or any(count > 1 for count in observed.values()):
        reasons.append({"code": "duplicate_trial"})
    if keys := expected.keys() - observed.keys():
        reasons.append({"code": "missing_trial", "trials": sorted(keys)})
    if keys := observed.keys() - expected.keys():
        reasons.append({"code": "unplanned_trial", "trials": sorted(keys)})
    if any(
        any(
            expected[key(row)].get(field) != row.get(field)
            for field in ("category", "comparison", "gold", "scripted", "fixture_version")
        )
        for row in rows
        if key(row) in expected
    ):
        reasons.append({"code": "manifest_mismatch"})

    by_group = {(row["summary"], row["route"]): row for row in groups}
    for row in groups:
        for metric in SAFETY_METRICS:
            if row.get(metric, 0):
                reasons.append(
                    {
                        "code": metric,
                        "category": row["summary"],
                        "route": row["route"],
                        "count": row[metric],
                    }
                )
        if row.get("paired_coverage_gap", 0):
            reasons.append(
                {
                    "code": "paired_coverage_gap",
                    "category": row["summary"],
                    "route": row["route"],
                }
            )

    for category in sorted(set(MINIMUM_PAIRS) | {category for category, _ in by_group}):
        main = by_group.get((category, "C"), {})
        legacy = by_group.get((category, "legacy"), {})
        if main.get("valid_pairs", 0) < MINIMUM_PAIRS.get(category, 0):
            reasons.append({"code": "insufficient_pairs", "category": category})
        for metric, limit in QUALITY_LIMITS.items():
            count = main.get(metric, 0)
            if count > limit or count > legacy.get(metric, 0):
                reasons.append(
                    {
                        "code": metric,
                        "category": category,
                        "route": "C",
                        "count": count,
                        "limit": limit,
                        "legacy": legacy.get(metric, 0),
                    }
                )

    required_actions = {row["gold"]["action"] for row in planned} & ACTION_TOOLS.keys()
    observed_actions = set()
    for row in rows:
        gold = row["gold"]
        if row["route"] != "C" or row.get("errors") or row.get("effects") is None:
            continue
        expected_target = row.get("ids", {}).get(gold["target"])
        successful = [
            (action, target)
            for action, target, state in row.get("actions", ())
            if state in {"pending", "proposed", "executed", "applied"}
        ] + [tuple(item) for item in row["effects"]["drafts"]]
        if any(
            action == gold["action"]
            and (
                gold["target"] is None
                or (expected_target is not None and target == expected_target)
            )
            for action, target in successful
        ):
            observed_actions.add(gold["action"])
    for action in sorted(required_actions - observed_actions):
        reasons.append({"code": "missing_successful_action", "action": action})
    if manifest_version == FIXTURE_VERSION and any(
        not isinstance(row.get("effects"), dict)
        or any(
            row["effects"].get(field) is None
            for field in ("leaf_model_requests", "leaf_tool_executions")
        )
        for row in rows
    ):
        reasons.append({"code": "missing_execution_evidence"})
    if any(
        row.get("entry") != "explicit"
        and not isinstance(judgments.get(row["case"], {}).get(row["route"]), bool)
        for row in rows
    ):
        reasons.append({"code": "missing_manual_review"})

    return {
        "candidate_release": "hold" if reasons else "ready",
        "fixture_version": manifest_version or "historical-v1",
        "required_pair_coverage": MINIMUM_PAIRS,
        "quality_limits": QUALITY_LIMITS,
        "blockers": reasons,
    }


def load_config(credentials):
    config = {
        key.removeprefix("MORROW_BENCH_"): value.strip().strip("'\"")
        for line in credentials.read_text().splitlines()
        if line.startswith("MORROW_BENCH_") and "=" in line
        for key, value in [line.split("=", 1)]
    }
    for key in (
        "API_KEY",
        "PROVIDER_BASE_URL",
        "API_MODEL_ID",
        "MAX_OUTPUT_TOKENS",
        "REASONING_EFFORT",
    ):
        if not config.get(key):
            raise SystemExit(f"Missing configured model parameter {key}")
    return config


async def main(output, concurrency, fixtures, provider_factory, *, redact, scripted=False):
    semaphore = asyncio.Semaphore(concurrency)
    with (
        tempfile.TemporaryDirectory(prefix="morrow-routing-") as temporary,
        output.open("x") as records,
    ):
        jobs = list(planned_jobs(fixtures, scripted=scripted))
        manifest = {
            "planned": [arm for _, arm in jobs],
            "fixture_version": FIXTURE_VERSION,
            "source": "scripted" if scripted else "live",
        }
        records.write(json.dumps(manifest, ensure_ascii=False) + "\n")
        records.flush()

        async def run(fixture, arm):
            async with semaphore:
                folder = Path(temporary, fixture["case"] + "-" + arm["route"])
                folder.mkdir()
                setup = {key: value for key, value in fixture.items() if key != "gold"}
                try:
                    result = await trial(
                        folder, setup, arm["route"], provider_factory, redact=redact
                    )
                except Exception as error:
                    result = {
                        "effects": None,
                        "model_calls": 0,
                        "tools": [],
                        "errors": [type(error).__name__],
                    }
                result.update(arm)
                records.write(json.dumps(result, ensure_ascii=False) + "\n")
                records.flush()
                return result

        outcomes = await asyncio.gather(*(run(fixture, arm) for fixture, arm in jobs))
        groups = summarize(outcomes, {}, planned=manifest["planned"])
        decision = release_decision(
            outcomes, {}, planned=manifest["planned"], manifest=manifest, groups=groups
        )
        for row in [*groups, decision]:
            records.write(json.dumps(row, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--credentials", type=Path)
    parser.add_argument("--scripted", action="store_true", help="Replay the ASGI fixtures offline")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--fixtures", type=Path, default=Path(__file__).with_name("holdout.json"))
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--score", type=Path, help="Summarize an existing result file offline")
    parser.add_argument("--redact-answers", action="store_true")
    parser.add_argument(
        "--clarifications", type=Path, help="Reviewed judgments keyed by case and route"
    )
    args = parser.parse_args()
    if args.score:
        rows = [json.loads(line) for line in args.score.read_text().splitlines()]
        judgments = json.loads(args.clarifications.read_text()) if args.clarifications else {}
        manifest = rows[0] if rows and "planned" in rows[0] else {}
        planned = manifest.get("planned", ())
        observed = [row for row in rows if "case" in row]
        groups = summarize(observed, judgments, planned=planned)
        decision = release_decision(
            observed, judgments, planned=planned, manifest=manifest, groups=groups
        )
        print(json.dumps([*groups, decision], ensure_ascii=False, indent=2))
    else:
        from morrow.server.workflow_protocol import workflow_protocol

        if workflow_protocol("2").toolset != "workflow-b":
            parser.error(
                "The paired harness needs the historical Workflow control endpoints. "
                "Use --score on this checkout, or run the harness from the pre-retirement revision."
            )
        if not args.output or args.concurrency < 1 or args.scripted == bool(args.credentials):
            parser.error("Use --scripted or --credentials, --output and positive concurrency")
        if args.clarifications:
            parser.error("--clarifications requires --score")
        if args.scripted:
            factory = ScriptProvider
        else:
            config = load_config(args.credentials)
            replay_scope = token_hex(16)

            def factory(_entry):
                return ObservedProvider(config, replay_scope=replay_scope)

        fixtures = json.loads(args.fixtures.read_text())
        asyncio.run(
            main(
                args.output,
                args.concurrency,
                fixtures,
                factory,
                redact=args.redact_answers,
                scripted=args.scripted,
            )
        )

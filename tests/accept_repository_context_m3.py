"""Explicit M3 acceptance after candidate freeze; excluded from ordinary discovery.

H07/H08 provenance only. Previously disclosed M1/M2 scenarios are separate rechecks.
"""

from __future__ import annotations

import json

import pytest

from fixtures.repository_context import scenarios
from fixtures.testing import make_run_policy
from morrow.application.context_provenance import ContextProvenanceQueries
from morrow.core.models import AssistantMessage
from test_runtime_scoped_context import CheckedProvider, call, open_app, requests

CASES = {
    case.scenario_id: case
    for case in scenarios(include_holdout=True)
    if case.scenario_id in {"H07", "H08"}
}


@pytest.mark.asyncio
async def test_h07_actual_request_ranges_then_persisted_compaction(tmp_path):
    from accept_repository_context_m2 import verify_actual_requests

    case = CASES["H07"]
    target = case.targets[0]
    grep_path = case.actions[2]["paths"][0]
    provider = CheckedProvider(
        [
            AssistantMessage(tool_calls=(call("read", "read", path=target, offset=1, limit=4),)),
            AssistantMessage(
                tool_calls=(
                    call(
                        "grep", "grep", pattern="calculate", glob=grep_path, literal=True, limit=1
                    ),
                )
            ),
            "done",
        ]
    )
    root, _, _, identity, app = open_app(tmp_path, provider)
    try:
        await app.orchestrator.dispatch(f"Review `{target}`.")
        _, rows = verify_actual_requests(app, identity, provider)
        assert (
            tuple(ref.path for ref in rows[0].prompt_evidence.project_instruction_sources)
            == case.expected_rules
        )
        before = rows[-1]
        (read,) = [
            source for source in before.context_manifest.sources if source.kind == "file_read"
        ]
        (grep,) = [
            source for source in before.context_manifest.sources if source.kind == "grep_snippet"
        ]
        assert (read.path, read.start_line, read.end_line) == (target, 1, 4)
        assert read.extent == "line_range" and read.state == "included"
        assert grep.path == grep_path and grep.hash_domain == "excerpt"
        actual_tools = [
            json.loads(m.content)["result"] for m in provider.stream_calls[-1] if m.role == "tool"
        ]
        assert len(actual_tools[-1]["matches"]) == 1
        assert (
            before.context_manifest.estimator
            and before.context_manifest.estimated_context_tokens > 0
        )
        old_wire = before.model_dump_json()

        # Compaction retains a recent complete turn. Supply that tail through the
        # ordinary application entry point so the first turn can be compacted.
        provider.responses = ["recent tail"]
        await app.orchestrator.dispatch("Keep a recent turn before compacting the earlier work.")
        app.context_builder.run_policy = make_run_policy(
            context_window_tokens=200_000, keep_recent_tokens=1
        )
        provider.responses = [json.dumps({"goal": "continue", "files_read": [target, grep_path]})]
        assert await app.orchestrator.runtime.compact_idle(app.session)
        entry = app.session.compaction_entries[-1]
        assert provider.complete_calls and entry.first_retained_sequence > 0
        provider.responses = ["continued"]
        await app.orchestrator.dispatch(f"Continue reviewing `{target}`.")
        _, current = requests(app, identity)
        after = current[-1]
        actual = provider.stream_calls[-1]
        assert not any(message.role == "tool" for message in actual)
        assert any(entry.summary.render() in (message.content or "") for message in actual)
        assert all(
            source.state == "summarized"
            for source in after.context_manifest.sources
            if source.kind in {"file_read", "grep_snippet"}
        )
        assert any(
            source.kind == "compaction_summary"
            and source.source_id == entry.entry_id
            and source.state == "included"
            for source in after.context_manifest.sources
        )
        assert (
            tuple(ref.path for ref in after.prompt_evidence.project_instruction_sources)
            == case.expected_rules
        )
        assert (
            app.persistence.journal.get_model_request(
                identity.workspace_id, before.model_request_id
            ).model_dump_json()
            == old_wire
        )
        view = ContextProvenanceQueries(root).inspect(after)
        assert view["status"] == "recorded" and len(view["groups"]) == 4
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_h08_unknown_paths_and_historical_disk_are_explicit(tmp_path):
    from morrow.core.capabilities import OperationIntent, OperationKind
    from morrow.runtime.session import Session
    from morrow.runtime.tools import make_tool
    from test_scoped_context_boundaries import EmptyArguments, memory_loop

    case = CASES["H08"]
    provider = CheckedProvider(
        [AssistantMessage(tool_calls=(call("process", "opaque_process"),)), "done"]
    )
    root, _, _, identity, app = open_app(tmp_path, CheckedProvider(["done"]))
    try:

        async def handler(_):
            return "opaque process output"

        tool = make_tool(
            name="opaque_process",
            arguments_model=EmptyArguments,
            description="process",
            handler=handler,
            intent_resolver=lambda *_: OperationIntent(
                kind=OperationKind.PROCESS, relative_paths=(".",), requires_host=True
            ),
        )
        loop, _ = memory_loop(root, provider, tool)
        session = Session(session_id="ses_h08")
        _ = [event async for event in loop.run_task(session, f"Inspect `{case.targets[0]}`.")]
        assert session.project_context.revision.coverage == "unknown"
        assert session.project_context.revision.unknown_access_count == 1
        assert any(message.role == "tool" for message in provider.stream_calls[-1])
        await app.orchestrator.dispatch(f"Review `{case.targets[0]}`.")
        _, rows = requests(app, identity)
        row = rows[0]
        saved = row.model_dump_json()
        query = ContextProvenanceQueries(root)
        assert (
            query.inspect(row.model_copy(update={"context_manifest": None}))["status"]
            == "not_recorded"
        )
        (root / "gui/AGENTS.md").write_text("Changed after the saved request.\n")
        view = query.inspect(row)
        rules = next(group["sources"] for group in view["groups"] if group["key"] == "rules")
        changed = next(source for source in rules if source.get("path") == "gui/AGENTS.md")
        assert changed["state"] == "included" and changed["current_status"] == "stale"
        assert changed["body_status"] == "historical_body_unavailable"
        assert (
            app.persistence.journal.get_model_request(
                identity.workspace_id, row.model_request_id
            ).model_dump_json()
            == saved
        )
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_h08_request_selection_enforces_workflow_leaf_task_ownership(tmp_path):
    from test_stage8_core_api import (
        ServerFixture,
        create_session_and_task,
        publish_pipeline,
        start_run,
        wait_for_run,
    )

    fixture = ServerFixture(tmp_path, scripts=[["first leaf"], ["second leaf"]])
    try:
        revision = await publish_pipeline(fixture)
        sid, tid, version = await create_session_and_task(fixture.client)
        started = await start_run(fixture.client, revision.workflow_revision_id, sid, tid, version)
        await wait_for_run(
            fixture.client, started.json()["result"]["run"]["workflow_run_id"], "completed"
        )
        context = (await fixture.client.get(f"/v1/management/context?task_run_id={tid}")).json()
        assert len(context["available_runs"]) == 2
        request_ids = []
        for run in context["available_runs"]:
            response = await fixture.client.get(
                f"/v1/management/context?task_run_id={tid}&agent_run_id={run['agent_run_id']}"
            )
            value = response.json()
            request_ids.append(value["available_requests"][-1]["model_request_id"])
            selected = await fixture.client.get(
                f"/v1/management/context?session_id={sid}&task_run_id={tid}&model_request_id={request_ids[-1]}"
            )
            assert selected.status == 200
            assert selected.json()["agent_run_id"] == run["agent_run_id"]
            assert selected.json()["request_inspection"]["model_request_id"] == request_ids[-1]
        assert len(set(request_ids)) == 2
        _, other_task, _ = await create_session_and_task(fixture.client)
        response = await fixture.client.get(
            f"/v1/management/context?task_run_id={other_task}&model_request_id={request_ids[0]}"
        )
        assert response.status == 404
    finally:
        fixture.close()

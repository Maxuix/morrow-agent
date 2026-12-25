"""Explicit final M4 checks; ordinary test_* discovery never opens this input.

H11 is the reserved continuity case. H12 rule variants were disclosed in M2;
the compaction and restart checks reuse those known cases.
"""

from __future__ import annotations

import json

import pytest

from fixtures.repository_context import scenarios
from fixtures.testing import make_run_policy
from morrow.application.compaction_evidence import evidence_view
from morrow.application.compaction_persistence import entry_from_compaction_checkpoint
from morrow.bootstrap import build_session_application
from morrow.core.compaction import CompactionSummary
from morrow.core.domain import sha256_digest
from morrow.core.models import AssistantMessage, ModelRef
from test_compaction_evidence import SuccessfulProcess, compact
from test_runtime_scoped_context import CheckedProvider, call, open_app, requests

CASES = {
    case.scenario_id: case
    for case in scenarios(include_holdout=True)
    if case.scenario_id in {"H11", "H12"}
}


@pytest.mark.asyncio
async def test_h11_three_compactions_restart_original_ids_and_stale_test(tmp_path):
    case = CASES["H11"]
    target = case.targets[0]
    goal = case.actions[1]
    test_label = case.actions[2]["id"]
    provider = CheckedProvider(
        [
            AssistantMessage(
                tool_calls=(
                    call(
                        test_label,
                        "bash",
                        command="pytest -q tests/engine_worker_test.py",
                        observe_paths=[target],
                    ),
                )
            ),
            "done",
        ]
    )
    root, _, application, identity, app = open_app(tmp_path, provider)
    app.process.adapter = SuccessfulProcess()
    sid = app.session.session_id
    try:
        await app.orchestrator.dispatch(
            f"Review `{target}`. {goal['text']}", client_message_id=goal["id"]
        )
        runs, rows = requests(app, identity)
        assert (
            tuple(ref.path for ref in rows[0].prompt_evidence.project_instruction_sources)
            == case.expected_rules
        )
        (execution,) = app.persistence.journal.list_executions(
            identity.workspace_id, agent_run_id=runs[-1].agent_run_id
        )
        original_record = next(
            record
            for record in app.persistence.journal.load_effective_records(identity.workspace_id, sid)
            if record.payload.get("role") == "user"
        )
        original_hash = sha256_digest((root / target).read_bytes())
        first = None
        for index in range(3):
            provider.responses = ["recent tail"]
            await app.orchestrator.dispatch(
                f"Keep the requested cancellation semantics for `{target}`. Tail {index}."
            )
            entry = await compact(
                app,
                provider,
                "unverified model interpretation",
                next_steps=["Model suggestion only"],
            )
            if first is None:
                first = entry
            (fact,) = entry.evidence.facts
            assert fact.kind == "test_result" and fact.status == "passed"
            assert fact.execution_id == execution.tool_execution_id
            assert fact.files[0].path == target and fact.files[0].sha256 == original_hash
            assert any(
                anchor.record_id == original_record.record_id for anchor in entry.evidence.goals
            )
            assert any(item.kind == "task" for item in entry.evidence.pending)
        assert len(app.session.compaction_entries) == 3
        saved = first.model_dump_json()
    finally:
        app.persistence.close()
    resumed_provider = CheckedProvider(["after restart"])
    restored = build_session_application(
        application,
        identity,
        provider=resumed_provider,
        model=ModelRef(provider_id="p", model_id="m"),
        resume_session_id=sid,
    )
    try:
        assert len(restored.session.compaction_entries) == 3
        assert restored.session.compaction_entries[0].model_dump_json() == saved
        (root / target).write_text("changed verified file version\n")
        await restored.orchestrator.dispatch(
            f"Continue inspecting `{target}` without further changes."
        )
        messages = resumed_provider.stream_calls[-1]
        raw = next(
            message.content
            for message in messages
            if message.role == "user" and message.content.startswith("程序保留的压缩证据：")
        )
        projected = json.loads(raw.split("\n", 1)[1])
        assert projected["facts"][0]["current_status"] == "stale"
        assert projected["facts"][0]["status"] == "passed"
        assert any(goal["text"] in item["content"] for item in projected["goals"])
        _, rows = requests(restored, identity)
        assert (
            tuple(ref.path for ref in rows[-1].prompt_evidence.project_instruction_sources)
            == case.expected_rules
        )
        assert (
            evidence_view(restored.session.compaction_entries[-1].evidence, root)["facts"][0][
                "outside_observed_files"
            ]
            == "unverified"
        )
    finally:
        restored.persistence.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["modify", "delete", "add_override"])
async def test_h12_checkpoint_correction_preserves_original_bytes(tmp_path, variant):
    case = CASES["H12"]
    target = case.targets[0]
    provider = CheckedProvider(["initial"])
    root, _, application, identity, app = open_app(tmp_path, provider)
    sid = app.session.session_id
    try:
        await app.orchestrator.dispatch(f"Review `{target}` before renaming the label.")
        _, rows = requests(app, identity)
        old_request = rows[0]
        old_wire = old_request.model_dump_json()
        assert (
            tuple(ref.path for ref in old_request.prompt_evidence.project_instruction_sources)
            == case.expected_rules
        )
        provider.responses = ["tail"]
        await app.orchestrator.dispatch("Keep recent context.")
        app.context_builder.run_policy = make_run_policy(
            context_window_tokens=200_000, keep_recent_tokens=1
        )
        candidate = app.context_builder.prepare_compaction(app.session)
        original = app.context_builder.apply_compaction(
            app.session,
            candidate,
            CompactionSummary(goal="Earlier rename suggestion, unverified"),
            entry_id="cmp_original_h12",
            model=ModelRef(provider_id="p", model_id="m"),
        )
        original_wire = original.model_dump_json()
        (checkpoint,) = app.persistence.journal.list_context_checkpoints(identity.workspace_id, sid)
        assert checkpoint.method_version == "v3"
    finally:
        app.persistence.close()
    if variant == "modify":
        (root / "gui/AGENTS.md").write_text("Changed frontend rule.\n")
        middle = "gui/AGENTS.md"
    elif variant == "delete":
        (root / "gui/AGENTS.md").unlink()
        middle = "gui/CLAUDE.md"
    else:
        (root / "gui/AGENTS.override.md").write_text("Frontend override rule.\n")
        middle = "gui/AGENTS.override.md"
    resumed_provider = CheckedProvider(["correction acknowledged"])
    restored = build_session_application(
        application,
        identity,
        provider=resumed_provider,
        model=ModelRef(provider_id="p", model_id="m"),
        resume_session_id=sid,
    )
    try:
        assert restored.session.compaction_entries[-1].model_dump_json() == original_wire
        correction = case.actions[2]
        text = f"{correction['text']} Target `{target}`."
        await restored.orchestrator.dispatch(text, client_message_id=correction["id"])
        assert resumed_provider.stream_calls[-1][-1].content == text
        _, rows = requests(restored, identity)
        assert tuple(ref.path for ref in rows[-1].prompt_evidence.project_instruction_sources) == (
            "AGENTS.md",
            middle,
            "gui/src/Badge/AGENTS.md",
        )
        assert (
            restored.persistence.journal.get_model_request(
                identity.workspace_id, old_request.model_request_id
            ).model_dump_json()
            == old_wire
        )
        resumed_provider.responses = ["recent"]
        await restored.orchestrator.dispatch("Keep recent context after the correction.")
        entry = await compact(
            restored, resumed_provider, "model suggestion cannot override correction"
        )
        original_records = restored.persistence.journal.load_effective_records(
            identity.workspace_id, sid
        )
        anchor = next(
            record for record in original_records if record.payload.get("content") == text
        )
        assert any(goal.record_id == anchor.record_id for goal in entry.evidence.goals)
        checkpoints = restored.persistence.journal.list_context_checkpoints(
            identity.workspace_id, sid
        )
        assert entry_from_compaction_checkpoint(checkpoints[0]).model_dump_json() == original_wire
        assert checkpoints[-1].method_version == "v3"
    finally:
        restored.persistence.close()

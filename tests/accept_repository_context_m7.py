"""Explicit M7 integration; all corpus scenarios were disclosed by M1–M6.

No live providers, credentials, supplier usage or real-model effect claims.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from fixtures.repository_context import materialize, scenarios
from morrow.application.compaction_evidence import validate_saved_evidence
from morrow.application.context_provenance import ContextProvenanceQueries
from morrow.application.project_instructions import ProjectInstructionResolver
from morrow.bootstrap import build_session_application
from morrow.core.context_manifest import verify_context_request_chain
from morrow.core.domain import canonical_json_bytes, sha256_digest
from morrow.core.models import AssistantMessage, ModelRef
from test_compaction_evidence import compact
from test_runtime_scoped_context import CheckedProvider, call, open_app, requests, system

CASES = scenarios(include_holdout=True)


def record(name, value):
    if directory := os.environ.get("MORROW_M7_EVIDENCE"):
        destination = Path(directory)
        destination.mkdir(parents=True, exist_ok=True)
        (destination / (name + ".json")).write_text(
            json.dumps(value, ensure_ascii=False, indent=2) + "\n"
        )


def request_trace(rows):
    return [
        {
            "attempt_ordinal": row.attempt_ordinal,
            "estimated_context_tokens": row.estimated_context_tokens,
            "estimate_is_supplier_usage": False,
            "usage": row.usage.model_dump(mode="json"),
            "cost": row.cost.model_dump(mode="json"),
            "scripted_timing": row.timing.model_dump(mode="json") if row.timing else None,
            "manifest_bytes": len(
                canonical_json_bytes(row.context_manifest.model_dump(mode="json"))
            ),
            "omitted_count": row.context_manifest.omitted_count,
        }
        for row in rows
    ]


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.scenario_id)
def test_all_24_static_rule_selections_bindings_and_boundary_status(tmp_path, case):
    root, _ = materialize(tmp_path)
    selected = ProjectInstructionResolver(root).resolve_for_paths(case.targets)
    assert tuple(ref.path for ref in selected.references) == case.expected_rules
    assert {binding.path: binding.targets for binding in selected.bindings} == {
        path: tuple(sorted(targets)) for path, targets in case.bindings.items()
    }
    assert selected.complete == (case.scenario_id not in {"D03", "H03"})
    assert "OUTSIDE_RULE_MUST_NEVER_LOAD" not in selected.rendered_block
    record(
        "selection-" + case.scenario_id,
        {
            "scenario": case.scenario_id,
            "partition": case.partition,
            "scope": "static selection only; runtime/retrieval/continuity actions are verified separately",
            "rules": [ref.path for ref in selected.references],
            "complete": selected.complete,
            "diagnostics": [note.code for note in selected.diagnostics],
            "matched_golden": True,
        },
    )


@pytest.mark.asyncio
async def test_cross_layer_queries_refresh_write_sources_compaction_and_cold_resume(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("MORROW_CODE_LSP_ROOT", raising=False)
    target = "src/mixed/m7.py"
    body = "def adjust(value: int) -> int:\n    return value + 2\n"
    provider = CheckedProvider(
        [
            AssistantMessage(
                tool_calls=(
                    call(
                        "symbols", "code_symbols", query="calculate", path="gui/src/Card", limit=1
                    ),
                )
            ),
            AssistantMessage(tool_calls=(call("old", "write", path=target, content=body),)),
            AssistantMessage(tool_calls=(call("new", "write", path=target, content=body),)),
            AssistantMessage(tool_calls=(call("read", "read", path=target),)),
            AssistantMessage(
                tool_calls=(
                    call(
                        "tests",
                        "code_related_tests",
                        path="gui/src/Card/api.ts",
                        symbol="calculate",
                        limit=1,
                    ),
                )
            ),
            "done",
        ]
    )
    root, _, application, identity, app = open_app(tmp_path, provider)
    try:
        await app.orchestrator.dispatch(
            "Inspect the calculation and make the requested adjustment."
        )
        assert (root / target).read_text() == body
        assert len(provider.stream_calls) == 6
        assert "context_refresh_required" in str(provider.stream_calls[2])
        assert "Use Python 3.12" in system(provider.stream_calls[2])
        runs, rows = requests(app, identity)
        verify_context_request_chain(runs[-1].snapshot, rows)
        assert (
            runs[-1].snapshot.project_instruction_sources
            == rows[0].prompt_evidence.project_instruction_sources
        )
        assert tuple(ref.path for ref in rows[0].prompt_evidence.project_instruction_sources) == (
            "AGENTS.md",
        )
        sources = rows[-1].context_manifest.sources
        assert {"code_query", "code_symbol", "file_read", "related_test"} <= {
            item.kind for item in sources
        }
        assert not any(
            item.kind == "code_symbol" and item.path == "src/mixed/other.py" for item in sources
        )
        for row in rows:
            assert (
                len(canonical_json_bytes(row.context_manifest.model_dump(mode="json"))) <= 64 * 1024
            )
            assert row.usage.availability.value == "unavailable"
            assert row.cost.availability.value == "unavailable"
        assert all(
            len(message.content.encode()) <= 16 * 1024
            for message in provider.stream_calls[-1]
            if message.role == "tool"
        )
        old_request, old_wire = rows[-1], rows[-1].model_dump_json()
        trace = request_trace(rows)
        provider.responses = ["recent tail"]
        provider._index = 0
        await app.orchestrator.dispatch("Keep the original requirement and its evidence.")
        entry = await compact(app, provider, "Unverified summary, no test pass claim")
        assert entry.evidence.facts == ()
        assert target in {item.path for item in entry.evidence.files}
        validate_saved_evidence(entry.evidence, app.persistence.journal, identity.workspace_id)
        wire, session_id = entry.model_dump_json(), app.session.session_id
    finally:
        app.persistence.close()
    (root / target).write_text(body + "# changed after compaction\n")
    resumed_provider = CheckedProvider(["continued from evidence"])
    restored = build_session_application(
        application,
        identity,
        provider=resumed_provider,
        model=ModelRef(provider_id="p", model_id="m"),
        resume_session_id=session_id,
    )
    try:
        assert restored.session.compaction_entries[-1].model_dump_json() == wire
        await restored.orchestrator.dispatch("Continue from the saved evidence.")
        historical = restored.persistence.journal.get_model_request(
            identity.workspace_id, old_request.model_request_id
        )
        assert historical.model_dump_json() == old_wire
        view = ContextProvenanceQueries(root).inspect(historical)
        assert any(
            source["path"] == target and source["current_status"] == "stale"
            for group in view["groups"]
            for source in group["sources"]
            if source.get("path")
        )
        assert body not in "\n".join(
            message.content or "" for message in resumed_provider.stream_calls[-1]
        )
        # Read/write activities retain version anchors; dynamic status belongs to
        # Inspector (above). Only versioned command facts receive stale status in
        # the compacted prompt. A code/test candidate never creates such a fact.
        assert any(
            item.path == target and item.sha256 == sha256_digest(body.encode())
            for item in restored.session.compaction_entries[-1].evidence.files
        )
        record(
            "cross-layer",
            {
                "scripted_provider_requests": len(trace),
                "context_refresh_extra_requests": 1,
                "trace": trace,
                "cold_resume": True,
                "historical_wire_unchanged": True,
                "compacted_original_file_body_included": False,
                "historical_inspector_file_status": "stale",
                "file_activity_version_anchor_preserved": True,
                "compacted_file_activity_dynamic_status": "not provided; command facts are separate",
                "test_pass_fact_created": False,
                "real_model_effect": "excluded by user",
            },
        )
    finally:
        restored.persistence.close()


@pytest.mark.asyncio
async def test_supported_batch_writes_preflight_both_scopes_before_any_handler(tmp_path):
    gui, python = "gui/src/Card/m7.tsx", "src/mixed/deep/m7.py"

    def calls(prefix):
        return (
            call(prefix + "-gui", "write", path=gui, content="export const m7 = 1;\n"),
            call(prefix + "-py", "write", path=python, content="value = 1\n"),
        )

    provider = CheckedProvider(
        [
            AssistantMessage(tool_calls=calls("old")),
            AssistantMessage(tool_calls=calls("new")),
            "done",
        ]
    )
    root, _, _, identity, app = open_app(tmp_path, provider)

    def check(index, messages):
        if index == 1:
            assert not (root / gui).exists() and not (root / python).exists()
            assert "Use pnpm" in system(messages) and "Use Python 3.12" in system(messages)

    provider.check = check
    try:
        await app.orchestrator.dispatch("Create the requested frontend and backend changes.")
        assert (root / gui).exists() and (root / python).exists()
        _, rows = requests(app, identity)
        expected = next(case.expected_rules for case in CASES if case.scenario_id == "D02")
        assert (
            tuple(ref.path for ref in rows[1].prompt_evidence.project_instruction_sources)
            == expected
        )
        names = {tool.function.name for tool in provider.stream_tools[0]}
        assert not {"rename", "multi_file_patch"} & names
        record(
            "supported-mutations",
            {
                "write_batch_supported": True,
                "all_scopes_visible_before_executed_writes": True,
                "standalone_rename_tool": "not registered; resolver endpoint tests only",
                "standalone_multi_file_patch_tool": "not registered; actual write batch tested",
                "shell_paths": "unknown unless explicitly observed; excluded from structured visibility denominator",
            },
        )
    finally:
        app.persistence.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [False, True], ids=["refresh", "paths-visible"])
async def test_scripted_refresh_turn_accounting_never_invents_usage_or_cost(tmp_path, explicit):
    target = "src/mixed/m7-cost.py"
    sequence = [
        AssistantMessage(
            tool_calls=(
                call(
                    "symbols",
                    "code_symbols",
                    query="calculate",
                    path="gui/src/Card/api.ts",
                    limit=1,
                ),
            )
        ),
        AssistantMessage(tool_calls=(call("write", "write", path=target, content="value = 1\n"),)),
    ]
    if not explicit:
        sequence.append(
            AssistantMessage(
                tool_calls=(call("retry", "write", path=target, content="value = 1\n"),)
            )
        )
    provider = CheckedProvider([*sequence, "done", "reviewed"])
    root, _, _, identity, app = open_app(tmp_path, provider)
    try:
        task = (
            f"按指定输出路径审查 `gui/src/Card/api.ts` 并新建 `{target}`。"
            if explicit
            else "按指定输出路径审查计算并新建文件。"
        )
        await app.orchestrator.dispatch(task)
        _, rows = requests(app, identity)
        assert (root / target).read_text() == "value = 1\n"
        assert len(rows) == (4 if explicit else 5)
        review_requests = sum(
            messages[-1].role == "user" and (messages[-1].content or "").startswith("交付前复核")
            for messages in provider.stream_calls
        )
        assert review_requests == 1
        refresh_requests = sum(
            messages[-1].role == "tool"
            and json.loads(messages[-1].content).get("error", {}).get("code")
            == "context_refresh_required"
            for messages in provider.stream_calls
        )
        assert refresh_requests == (0 if explicit else 1)
        assert all(
            row.usage.availability.value == "unavailable"
            and row.cost.availability.value == "unavailable"
            for row in rows
        )
        record(
            "turns-" + ("visible" if explicit else "refresh"),
            {
                "provider_kind": "scripted",
                "requests": len(rows),
                "extra_refresh_requests": 0 if explicit else 1,
                "delivery_review_requests": review_requests,
                "trace": request_trace(rows),
                "real_model_turns_tokens_latency_cost": "not measured; explicitly excluded",
                "real_model_effect_trial_count": 0,
            },
        )
    finally:
        app.persistence.close()

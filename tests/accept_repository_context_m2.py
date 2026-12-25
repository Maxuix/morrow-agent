"""Explicit final M2 holdout checks; never part of ordinary test_* discovery."""

from __future__ import annotations

import json

import pytest

from fixtures.repository_context import scenarios
from morrow.application.project_instructions import ProjectInstructionResolver
from morrow.application.prompt import DirectCodingPromptAssembler
from morrow.core.domain import sha256_digest
from morrow.core.models import AssistantMessage, ToolMessage
from test_runtime_scoped_context import CheckedProvider, call, open_app, requests

CASES = {
    case.scenario_id: case
    for case in scenarios(include_holdout=True)
    if case.partition == "holdout"
}


def verify_actual_requests(app, identity, provider):
    runs, rows = requests(app, identity)
    assert len(rows) == len(provider.stream_calls)
    for row, messages in zip(rows, provider.stream_calls, strict=True):
        manifest = row.context_manifest
        assert manifest is not None
        manifest.verify_evidence(row.prompt_evidence)
        for ref in row.prompt_evidence.project_instruction_sources:
            marker = f"[scope={ref.scope}; source={ref.path}"
            matches = [
                message.content.split("\n", 2)[2]
                for message in messages
                if message.role == "system"
                and len(message.content.split("\n", 2)) == 3
                and message.content.split("\n", 2)[1].startswith(marker)
            ]
            assert len(matches) == 1
            assert sha256_digest(matches[0].encode("utf-8")) == ref.content_sha256
            assert len(matches[0].encode("utf-8")) == ref.byte_count
    return runs, rows


@pytest.mark.asyncio
@pytest.mark.parametrize("case_id", ["H01", "H02"])
async def test_holdout_initial_rules_precede_actual_edits(tmp_path, case_id):
    case = CASES[case_id]
    provider = CheckedProvider([])
    root, _, _, identity, app = open_app(tmp_path, provider)
    edits = {
        path: (root / path).read_text()
        + ("\n# accepted\n" if path.endswith(".py") else "\n// accepted\n")
        for path in case.targets
    }
    provider.responses = [
        AssistantMessage(
            tool_calls=tuple(
                call(f"write{index}", "write", path=path, content=body)
                for index, (path, body) in enumerate(edits.items())
            )
        ),
        "done",
    ]
    try:
        await app.orchestrator.dispatch(
            "Update " + " and ".join(f"`{path}`" for path in case.targets)
        )
        runs, rows = verify_actual_requests(app, identity, provider)
        assert (
            tuple(ref.path for ref in rows[0].prompt_evidence.project_instruction_sources)
            == case.expected_rules
        )
        assert {
            binding.path: binding.targets for binding in rows[0].context_manifest.revision.bindings
        } == {path: tuple(sorted(targets)) for path, targets in case.bindings.items()}
        assert all((root / path).read_text() == body for path, body in edits.items())
        assert (
            runs[-1].snapshot.project_instruction_sources
            == rows[0].prompt_evidence.project_instruction_sources
        )
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_holdout_h05_same_batch_new_file_requires_a_new_proposal(tmp_path):
    case = CASES["H05"]
    read_path, new_path = case.targets
    provider = CheckedProvider(
        [
            AssistantMessage(
                tool_calls=(
                    call("read", "read", path=read_path),
                    call("old", "write", path=new_path, content="VALUE = 1\n"),
                )
            ),
            AssistantMessage(
                tool_calls=(call("new", "write", path=new_path, content="VALUE = 2\n"),)
            ),
            "done",
        ]
    )
    root, _, _, identity, app = open_app(tmp_path, provider)

    def check(index, messages):
        if index == 1:
            assert not (root / new_path).exists()
            outcomes = {
                message.tool_call_id: json.loads(message.content)
                for message in messages
                if isinstance(message, ToolMessage)
            }
            assert outcomes["old"]["error"]["code"] == "context_refresh_required"
            assert outcomes["old"]["error"]["executed"] is False

    provider.check = check
    try:
        await app.orchestrator.dispatch("Make the requested change.")
        runs, rows = verify_actual_requests(app, identity, provider)
        assert (
            tuple(ref.path for ref in rows[1].prompt_evidence.project_instruction_sources)
            == case.expected_rules
        )
        assert (
            rows[1].context_manifest.revision.previous_digest
            == rows[0].context_manifest.revision.digest
        )
        assert [ref.path for ref in runs[-1].snapshot.project_instruction_sources] == ["AGENTS.md"]
        assert (root / new_path).read_text() == "VALUE = 2\n"
    finally:
        app.persistence.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "limits", [{"max_sources": 2}, {"max_total_bytes": 1}], ids=["count", "bytes"]
)
async def test_holdout_h04_scope_budget_refuses_edits_with_explicit_diagnostics(tmp_path, limits):
    case = CASES["H04"]
    target = case.targets[0]
    provider = CheckedProvider(
        [
            AssistantMessage(tool_calls=(call("write", "write", path=target, content="never"),)),
            "done",
        ]
    )
    root, _, _, identity, app = open_app(tmp_path, provider)
    original = (root / target).read_bytes()
    assembler = DirectCodingPromptAssembler(resolver=ProjectInstructionResolver(root, **limits))
    app.context_builder.prompt_assembler = assembler
    app.persistence.bind_prompt_assembler(assembler)
    try:
        await app.orchestrator.dispatch(f"Update `{target}`.")
        _, rows = verify_actual_requests(app, identity, provider)
        assert (root / target).read_bytes() == original
        assert rows[0].context_manifest.revision.coverage == "partial"
        assert rows[0].context_manifest.revision.diagnostics
        errors = [
            json.loads(message.content)["error"]
            for message in provider.stream_calls[1]
            if isinstance(message, ToolMessage)
        ]
        assert errors[0]["code"] == "context_unavailable" and errors[0]["executed"] is False
    finally:
        app.persistence.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["modify", "delete", "add_override"])
async def test_holdout_h12_current_rule_versions_and_historical_hashes_do_not_mix(tmp_path, change):
    target = CASES["H12"].targets[0]
    provider = CheckedProvider([])
    root, _, _, identity, app = open_app(tmp_path, provider)
    original = (root / target).read_text()
    provider.responses = [
        AssistantMessage(
            tool_calls=(call("old", "write", path=target, content=original + "\n// accepted\n"),)
        ),
        AssistantMessage(
            tool_calls=(call("new", "write", path=target, content=original + "\n// accepted\n"),)
        ),
        "done",
    ]

    def check(index, messages):
        if index == 0:
            if change == "modify":
                (root / "gui/AGENTS.md").write_text("Updated frontend scope\n")
            elif change == "delete":
                (root / "gui/AGENTS.md").unlink()
            else:
                (root / "gui/AGENTS.override.md").write_text("Updated override scope\n")
        if index == 1:
            assert (root / target).read_text() == original

    provider.check = check
    try:
        await app.orchestrator.dispatch(f"Update `{target}`.")
        runs, rows = verify_actual_requests(app, identity, provider)
        assert rows[0].context_manifest.revision.number == 1
        assert rows[1].context_manifest.revision.number == 2
        assert (
            rows[0].prompt_evidence.project_instruction_selection_digest
            != rows[1].prompt_evidence.project_instruction_selection_digest
        )
        assert (
            runs[-1].snapshot.project_instruction_selection_digest
            == rows[0].prompt_evidence.project_instruction_selection_digest
        )
        assert (root / target).read_text() == original + "\n// accepted\n"
    finally:
        app.persistence.close()

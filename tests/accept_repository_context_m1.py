"""Explicit final M1 holdout acceptance; excluded from ordinary test_* discovery.

Run once after development checks: uv run pytest -q tests/accept_repository_context_m1.py
This accepts only static M1 portions, never the later Provider/edit-refresh checkpoints.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from fixtures.repository_context import materialize, scenarios
from morrow.adapters.local.filesystem import FileSystemAdapter
from morrow.application.project_instructions import ProjectInstructionResolver
from morrow.services.files import LocalFileError

CASES = {
    case.scenario_id: case
    for case in scenarios(include_holdout=True)
    if case.partition == "holdout"
}


@pytest.mark.parametrize("case_id", ["H01", "H02", "H03", "H05"])
def test_holdout_static_chains_bindings_and_boundaries(tmp_path: Path, case_id: str) -> None:
    root, _ = materialize(tmp_path)
    case = CASES[case_id]
    result = ProjectInstructionResolver(root).resolve_for_paths(case.targets)
    assert tuple(ref.path for ref in result.references) == case.expected_rules
    assert {binding.path: binding.targets for binding in result.bindings} == {
        path: tuple(sorted(targets)) for path, targets in case.bindings.items()
    }
    assert result.complete == (case_id != "H03")
    if case_id == "H03":
        assert {
            note.path: note.code for note in result.diagnostics if not note.scope_complete
        } == case.checkpoints[0]["diagnostics"]
    assert "OUTSIDE_RULE_MUST_NEVER_LOAD" not in result.rendered_block
    assert "OUTSIDE_SOURCE_MUST_NEVER_LOAD" not in result.rendered_block


@pytest.mark.parametrize(
    "limit,code",
    [
        ({"max_sources": 2}, "source_count_exceeded"),
        ({"max_total_bytes": 1}, "total_bytes_exceeded"),
    ],
)
def test_holdout_h04_selection_limits(tmp_path: Path, limit, code: str) -> None:
    root, _ = materialize(tmp_path)
    result = ProjectInstructionResolver(root, **limit).resolve_for_paths(CASES["H04"].targets)
    assert not result.complete
    assert all(note.code == code for note in result.diagnostics if not note.scope_complete)
    assert result.incomplete_targets == CASES["H04"].targets


@pytest.mark.parametrize(
    "variant,payload",
    [
        ("unreadable", b"unreadable"),
        ("invalid_utf8", b"\xff"),
        ("control_text", b"\x00"),
        ("oversize", b"x" * 16385),
        ("empty", b""),
    ],
    ids=["unreadable", "invalid_utf8", "control_text", "oversize", "empty"],
)
def test_holdout_h04_candidate_variants(tmp_path: Path, variant: str, payload: bytes) -> None:
    root, _ = materialize(tmp_path)
    (root / "gui/AGENTS.override.md").write_bytes(payload)

    class CandidateFiles(FileSystemAdapter):
        def read_bytes(self, path, *, max_bytes):
            if variant == "unreadable" and path == root / "gui/AGENTS.override.md":
                raise LocalFileError("read_failed", "unavailable")
            return super().read_bytes(path, max_bytes=max_bytes)

    resolver = ProjectInstructionResolver(root, filesystem=CandidateFiles())
    if variant == "empty":
        result = resolver.resolve_for_paths(CASES["H04"].targets)
    else:
        with pytest.warns(RuntimeWarning):
            result = resolver.resolve_for_paths(CASES["H04"].targets)
    assert result.complete
    expected = list(CASES["H04"].expected_rules)
    if variant == "empty":
        expected[expected.index("gui/AGENTS.md")] = "gui/AGENTS.override.md"
        assert next(item.text for item in result.sources if item.reference.scope == "gui") == ""
    else:
        assert any(
            note.path == "gui/AGENTS.override.md" and note.scope_complete
            for note in result.diagnostics
        )
    assert [ref.path for ref in result.references] == expected

"""M1 static scoped selection, boundary and budget acceptance; no runtime trigger claims."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from fixtures.repository_context import materialize, scenarios
from morrow.adapters.local.filesystem import FileSystemAdapter
from morrow.application.project_instructions import (
    ProjectInstructionError,
    ProjectInstructionResolver,
)
from morrow.core.project_context import InstructionTarget
from morrow.core.prompt import (
    PROMPT_MAX_PROJECT_SOURCE_BYTES,
    PROMPT_MAX_PROJECT_SOURCES,
    PROMPT_MAX_PROJECT_TOTAL_BYTES,
)
from morrow.services.files import LocalFileError


def _write(root: Path, path: str, value: str | bytes) -> Path:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(value.encode("utf-8") if isinstance(value, str) else value)
    return target


@pytest.mark.parametrize(
    "case",
    [c for c in scenarios() if c.scenario_id in {"D01", "D02", "D03"}],
    ids=lambda c: c.scenario_id,
)
def test_development_golden_static_selection(tmp_path: Path, case) -> None:
    root, _ = materialize(tmp_path)
    result = ProjectInstructionResolver(root).resolve_for_paths(case.targets)
    assert tuple(ref.path for ref in result.references) == case.expected_rules
    assert {binding.path: binding.targets for binding in result.bindings} == {
        path: tuple(sorted(targets)) for path, targets in case.bindings.items()
    }
    assert result.complete == (case.stratum != "boundary")
    assert result.resolver_version == "v2"
    if case.stratum == "boundary":
        assert {
            note.path: note.code for note in result.diagnostics if not note.scope_complete
        } == case.checkpoints[0]["diagnostics"]


def test_path_order_repetition_and_previous_resolution_do_not_change_selection(
    tmp_path: Path,
) -> None:
    root, _ = materialize(tmp_path)
    resolver = ProjectInstructionResolver(root)
    paths = ["gui/src/Card/view.tsx", "src/mixed/deep/worker.py"]
    first = resolver.resolve_for_paths(paths)
    second = resolver.resolve_for_paths([paths[1], paths[0], paths[0]])
    assert second == first
    isolated = resolver.resolve_for_paths([paths[1]])
    assert all(not ref.path.startswith("gui/") for ref in isolated.references)
    assert first.bindings[0].targets == tuple(sorted(paths))


@pytest.mark.parametrize("kind", ["auto", "file", "new_file"])
def test_new_file_with_missing_parent_uses_existing_ancestor_chain(tmp_path: Path, kind) -> None:
    _write(tmp_path, "AGENTS.md", "root")
    _write(tmp_path, "src/AGENTS.md", "backend")
    result = ProjectInstructionResolver(tmp_path).resolve_for_paths(
        [InstructionTarget(path="src/new/deep/file.py", kind=kind)]
    )
    assert [ref.path for ref in result.references] == ["AGENTS.md", "src/AGENTS.md"]
    assert result.complete


def test_directory_targets_and_rename_endpoints_keep_both_chains(tmp_path: Path) -> None:
    _write(tmp_path, "AGENTS.md", "root")
    _write(tmp_path, "gui/AGENTS.md", "frontend")
    _write(tmp_path, "src/AGENTS.md", "backend")
    resolver = ProjectInstructionResolver(tmp_path)
    directory = resolver.resolve_for_paths(["gui"])
    explicit = resolver.resolve_for_paths([InstructionTarget(path="gui", kind="directory")])
    assert directory.references == explicit.references
    renamed = resolver.resolve_for_paths(["gui/old.ts", "src/new/deep/file.py"])
    assert [ref.path for ref in renamed.references] == [
        "AGENTS.md",
        "gui/AGENTS.md",
        "src/AGENTS.md",
    ]
    assert renamed.bindings[1].targets == ("gui/old.ts",)
    assert renamed.bindings[2].targets == ("src/new/deep/file.py",)


def test_aliases_share_one_read_but_retain_scope_and_budget(tmp_path: Path) -> None:
    class CountingFiles(FileSystemAdapter):
        def __init__(self):
            super().__init__()
            self.reads = []

        def read_bytes(self, path, *, max_bytes):
            self.reads.append(path)
            return super().read_bytes(path, max_bytes=max_bytes)

    _write(tmp_path, "src/AGENTS.md", "same")
    (tmp_path / "alias").mkdir()
    (tmp_path / "alias/AGENTS.md").symlink_to("../src/AGENTS.md")
    files = CountingFiles()
    resolver = ProjectInstructionResolver(tmp_path, filesystem=files)
    result = resolver.resolve_for_paths(["alias/new.py", "src/new.py"])
    assert len(result.sources) == 2
    assert len(files.reads) == 1
    assert {binding.canonical_path for binding in result.bindings} == {"src/AGENTS.md"}
    assert {binding.scope for binding in result.bindings} == {"alias", "src"}
    assert result.references[0].content_sha256 == result.references[1].content_sha256
    assert result.references[0].digest != result.references[1].digest
    limited = ProjectInstructionResolver(tmp_path, max_total_bytes=4).resolve_for_paths(
        ["alias/new.py", "src/new.py"]
    )
    assert not limited.complete
    assert len(limited.sources) == 1
    assert limited.incomplete_targets == ("src/new.py",)


def test_equal_content_in_distinct_scopes_is_not_deduplicated(tmp_path: Path) -> None:
    _write(tmp_path, "a/AGENTS.md", "identical")
    _write(tmp_path, "b/AGENTS.md", "identical")
    result = ProjectInstructionResolver(tmp_path).resolve_for_paths(["a/new.py", "b/new.py"])
    assert [ref.scope for ref in result.references] == ["a", "b"]


def test_file_alias_retains_actual_unicode_target_identity(tmp_path: Path) -> None:
    name = "guidance-e\u0301.md"
    _write(tmp_path, name, "linked guidance")
    (tmp_path / "AGENTS.md").symlink_to(name)
    result = ProjectInstructionResolver(tmp_path).resolve()
    assert result.complete
    assert result.sources[0].text == "linked guidance"
    assert result.bindings[0].canonical_path == name


@pytest.mark.parametrize("blocked", ["gui/AGENTS.md", "gui"])
def test_metadata_permission_failure_is_not_treated_as_absent_rule(
    tmp_path: Path, monkeypatch, blocked: str
) -> None:
    _write(tmp_path, "gui/AGENTS.md", "unreadable")
    original = os.lstat

    def denied(path, *args, **kwargs):
        if Path(path) == tmp_path / blocked:
            raise PermissionError("synthetic permission failure")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", denied)
    result = ProjectInstructionResolver(tmp_path).resolve_for_paths(["gui/new.ts"])
    assert not result.complete
    assert result.incomplete_targets == ("gui/new.ts",)
    assert all(note.code == "candidate_unreadable" for note in result.diagnostics)


def test_rule_symlink_swap_before_read_never_follows_the_new_target(tmp_path: Path) -> None:
    class ReplacingFiles(FileSystemAdapter):
        def read_bytes(self, path, *, max_bytes):
            path.unlink()
            path.symlink_to("../outside.md")
            return super().read_bytes(path, max_bytes=max_bytes)

    root = tmp_path / "workspace"
    root.mkdir()
    _write(tmp_path, "outside.md", "must never be loaded")
    _write(root, "AGENTS.md", "before")
    with pytest.warns(RuntimeWarning, match="could not be read"):
        result = ProjectInstructionResolver(root, filesystem=ReplacingFiles()).resolve()
    assert not result.complete
    assert result.sources == ()
    assert result.diagnostics[0].code == "candidate_unreadable"


@pytest.mark.parametrize(
    "path",
    [
        "../outside",
        "/absolute",
        "~/.config",
        "a/../b",
        "a//b",
        "a\\b",
        "x\x00y",
        "e\u0301/file.py",
        "x\u200by",
    ],
)
def test_invalid_targets_report_index_without_disclosing_raw_path(
    tmp_path: Path, path: str
) -> None:
    _write(tmp_path, "AGENTS.md", "root")
    result = ProjectInstructionResolver(tmp_path).resolve_for_paths([path])
    assert not result.complete
    assert result.diagnostics[0].code == "invalid_path"
    assert result.diagnostics[0].path is None
    assert result.diagnostics[0].input_index == 0


def test_symlink_directory_and_new_path_with_symlink_parent_are_rejected(tmp_path: Path) -> None:
    _write(tmp_path, "real/AGENTS.md", "must not load through directory link")
    (tmp_path / "alias").symlink_to("real", target_is_directory=True)
    (tmp_path / "cycle").symlink_to("cycle")
    resolver = ProjectInstructionResolver(tmp_path)
    result = resolver.resolve_for_paths(["alias", "alias/new/file.py", "cycle"])
    assert result.sources == ()
    assert not result.complete
    assert all(note.code == "invalid_path" for note in result.diagnostics)


@pytest.mark.parametrize(
    "payload,code",
    [
        (b"\xff", "candidate_invalid_utf8"),
        (b"x\x00", "candidate_control_text"),
        (b"x" * 16385, "candidate_too_large"),
    ],
)
def test_nested_invalid_candidate_falls_back_with_scope_complete(
    tmp_path: Path, payload, code
) -> None:
    _write(tmp_path, "gui/AGENTS.override.md", payload)
    _write(tmp_path, "gui/AGENTS.md", "fallback")
    _write(tmp_path, "gui/CLAUDE.md", "unused")
    with pytest.warns(RuntimeWarning):
        result = ProjectInstructionResolver(tmp_path).resolve_for_paths(["gui/new.ts"])
    assert result.complete
    assert result.references[0].path == "gui/AGENTS.md"
    assert [(note.code, note.selected_path) for note in result.diagnostics] == [
        (code, "gui/AGENTS.md"),
        ("candidate_lower_priority", "gui/AGENTS.md"),
    ]
    assert all(
        note.targets == ("gui/new.ts",) and note.scope_complete for note in result.diagnostics
    )


def test_unreadable_rule_does_not_disappear_and_valid_fallback_completes_scope(
    tmp_path: Path,
) -> None:
    class UnreadableFiles(FileSystemAdapter):
        def read_bytes(self, path, *, max_bytes):
            if path.name == "AGENTS.md":
                raise LocalFileError("read_failed", "unavailable")
            return super().read_bytes(path, max_bytes=max_bytes)

    _write(tmp_path, "gui/AGENTS.md", "unreadable")
    resolver = ProjectInstructionResolver(tmp_path, filesystem=UnreadableFiles())
    with pytest.warns(RuntimeWarning):
        result = resolver.resolve_for_paths(["gui/new.ts"])
    assert result.sources == ()
    assert result.incomplete_targets == ("gui/new.ts",)
    _write(tmp_path, "gui/CLAUDE.md", "fallback")
    with pytest.warns(RuntimeWarning):
        fallback = resolver.resolve_for_paths(["gui/new.ts"])
    assert fallback.complete
    assert fallback.diagnostics[0].selected_path == "gui/CLAUDE.md"


def test_nonregular_empty_and_absent_candidates_are_distinct(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.override.md").mkdir()
    _write(tmp_path, "AGENTS.md", "")
    _write(tmp_path, "CLAUDE.md", "unused")
    with pytest.warns(RuntimeWarning, match="not a regular file"):
        result = ProjectInstructionResolver(tmp_path, max_file_bytes=0).resolve()
    assert result.complete
    assert result.sources[0].text == ""
    assert [note.code for note in result.diagnostics] == [
        "candidate_not_regular",
        "candidate_lower_priority",
    ]
    assert ProjectInstructionResolver(tmp_path / "AGENTS.override.md").resolve().complete


def test_file_budget_checks_raw_and_normalized_utf8_before_reference_creation(
    tmp_path: Path,
) -> None:
    rule = _write(tmp_path, "AGENTS.md", "a" * PROMPT_MAX_PROJECT_SOURCE_BYTES)
    resolver = ProjectInstructionResolver(tmp_path)
    assert resolver.resolve().references[0].byte_count == 16384
    rule.write_bytes(b"a" * 16385)
    with pytest.warns(RuntimeWarning):
        overflow = resolver.resolve()
    assert not overflow.complete
    assert overflow.diagnostics[0].code == "candidate_too_large"
    # U+0344 canonically decomposes to two combining characters: raw 16KiB -> NFC 32KiB.
    rule.write_text("\u0344" * 8192, encoding="utf-8")
    with pytest.warns(RuntimeWarning):
        normalized_overflow = resolver.resolve()
    assert normalized_overflow.sources == ()
    assert normalized_overflow.diagnostics[0].code == "candidate_too_large"


def test_source_count_exact_boundary_plus_one_and_config_cannot_raise_hard_limits(
    tmp_path: Path,
) -> None:
    directory = tmp_path
    for _ in range(PROMPT_MAX_PROJECT_SOURCES + 1):
        _write(directory, "AGENTS.md", "x")
        directory = directory / "d"
    path = directory.relative_to(tmp_path).as_posix() + "/new.py"
    resolver = ProjectInstructionResolver(
        tmp_path, max_sources=1000, max_total_bytes=1_000_000, max_file_bytes=1_000_000
    )
    result = resolver.resolve_for_paths([path])
    assert len(result.sources) == 32
    assert not result.complete
    assert [note.code for note in result.diagnostics] == ["source_count_exceeded"]
    assert (resolver.max_sources, resolver.max_file_bytes, resolver.max_total_bytes) == (
        32,
        16384,
        65536,
    )
    exact = resolver.resolve_for_paths(["/".join(["d"] * 31) + "/new.py"])
    assert len(exact.sources) == 32
    assert exact.complete


def test_total_budget_exact_boundary_plus_one_and_smaller_candidate_not_truncated(
    tmp_path: Path,
) -> None:
    for path in ["AGENTS.md", "d/AGENTS.md", "d/d/AGENTS.md", "d/d/d/AGENTS.md"]:
        _write(tmp_path, path, "x" * 16384)
    resolver = ProjectInstructionResolver(tmp_path)
    exact = resolver.resolve_for_paths(["d/d/d/new.py"])
    assert sum(ref.byte_count for ref in exact.references) == PROMPT_MAX_PROJECT_TOTAL_BYTES
    assert exact.complete
    _write(tmp_path, "d/d/d/d/AGENTS.md", "y")
    overflow = resolver.resolve_for_paths(["d/d/d/d/new.py"])
    assert len(overflow.sources) == 4
    assert not overflow.complete
    assert overflow.diagnostics[0].code == "total_bytes_exceeded"


@pytest.mark.parametrize("value", [-1, True, 1.5])
def test_invalid_constructor_limits_are_rejected(tmp_path: Path, value) -> None:
    with pytest.raises(ValueError, match="nonnegative integers"):
        ProjectInstructionResolver(tmp_path, max_sources=value)


def test_old_and_unknown_resolver_versions_are_rejected(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "AGENTS.md", "root")
    _write(tmp_path, "src/AGENTS.md", "nested")
    resolver = ProjectInstructionResolver(tmp_path)
    selected = resolver.resolve()
    with pytest.raises(ProjectInstructionError, match="unsupported_resolver_version"):
        resolver.rehydrate(selected.references, expected_resolver_version="v999")
    with pytest.raises(ProjectInstructionError, match="invalid_selection_evidence"):
        resolver.rehydrate(selected.references, expected_selection_digest="0" * 64)
    nested = resolver.resolve_for_paths(["src/new.py"])
    with pytest.raises(ProjectInstructionError, match="unsupported_resolver_version"):
        resolver.rehydrate(nested.references, expected_resolver_version="v1")
    with pytest.raises(ProjectInstructionError, match="scope_restore_required"):
        resolver.rehydrate(nested.references, expected_resolver_version="v2")

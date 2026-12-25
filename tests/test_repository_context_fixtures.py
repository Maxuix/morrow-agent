"""Integrity of the M0 acceptance corpus, deliberately independent of future engines."""

from __future__ import annotations

import ast
import json
from collections import Counter
from pathlib import Path, PurePosixPath

import pytest

from fixtures.repository_context import (
    DATA,
    digest,
    materialize,
    materialize_large,
    read_frozen,
    scenarios,
)
from morrow.services.files import LocalFileError, WorkspacePathResolver


def test_frozen_corpus_has_balanced_disjoint_partitions_and_default_is_development() -> None:
    development = scenarios()
    all_cases = scenarios(include_holdout=True)
    assert len(development) == 12
    assert {case.partition for case in development} == {"development"}
    assert len(all_cases) == 24
    assert len({case.scenario_id for case in all_cases}) == 24
    for partition in ("development", "holdout"):
        selected = [case for case in all_cases if case.partition == partition]
        assert Counter(case.stratum for case in selected) == {
            "selection": 2,
            "boundary": 2,
            "runtime": 2,
            "provenance": 2,
            "retrieval": 2,
            "continuity": 2,
        }
    assert set(read_frozen("repository.json")["files"]) == set(
        json.loads((DATA / "freeze.json").read_text())["file_sha256"]
    )


@pytest.mark.parametrize("case", scenarios(include_holdout=True), ids=lambda c: c.scenario_id)
def test_goldens_reference_frozen_sources_scopes_and_exact_locations(case) -> None:
    repository = read_frozen("repository.json")
    files = repository["files"]
    links = repository["symlinks"]
    rules = case.expected_rules
    assert len(rules) == len(set(rules))
    assert list(rules) == sorted(rules, key=lambda path: (len(PurePosixPath(path).parts) - 1, path))
    for rule, targets in case.bindings.items():
        assert rule in files or rule in links
        scope = PurePosixPath(rule).parent
        for target in targets:
            assert scope == PurePosixPath(".") or PurePosixPath(target).is_relative_to(scope)
    for location in case.locations:
        assert files[location.path].splitlines()[location.line - 1] == location.text
        if location.target_path is not None:
            assert location.target_path in files
        if location.relation == "definition" and location.path.endswith(".py"):
            definitions = {
                (node.name, node.lineno)
                for node in ast.walk(ast.parse(files[location.path]))
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            }
            assert (location.symbol, location.line) in definitions
    for checkpoint in case.checkpoints:
        assert 1 <= checkpoint["after_action"] <= len(case.actions)


def test_materialized_repository_has_exact_bytes_and_confined_symlink_behavior(
    tmp_path: Path,
) -> None:
    workspace, outside = materialize(tmp_path)
    seal = json.loads((DATA / "freeze.json").read_text())
    for relative, expected in seal["file_sha256"].items():
        assert digest((workspace / relative).read_bytes()) == expected
    assert outside != workspace
    resolver = WorkspacePathResolver(workspace)
    assert resolver.resolve_file("aliases/target.py").target == workspace / "src/mixed/service.py"
    with pytest.raises(LocalFileError) as escaped:
        resolver.resolve_file("outside-file.py")
    assert escaped.value.code == "outside_workspace"
    for relative in ("outside-dir/secret.py", "loop/loop/AGENTS.md"):
        with pytest.raises(LocalFileError) as directory_link:
            resolver.resolve_file(relative)
        assert directory_link.value.code == "invalid_path"
    with pytest.raises(LocalFileError) as mutation:
        resolver.resolve_mutation("aliases/target.py")
    assert mutation.value.code == "symlink_not_allowed"
    assert resolver.resolve_mutation("src/mixed/new/package.py").kind == "missing"


def test_large_fixture_is_exactly_10k_stable_sources_and_has_valid_queries(tmp_path: Path) -> None:
    root = materialize_large(tmp_path)
    spec = read_frozen("performance.json")
    files = sorted(path for path in root.rglob("*") if path.is_file())
    assert len(files) == spec["file_count"] == 10_000
    assert Counter(path.suffix for path in files) == {
        ".py": 2500,
        ".js": 2500,
        ".ts": 2500,
        ".tsx": 2500,
    }
    for query in spec["hot_query"]["queries"]:
        assert query["symbol"] in (root / query["path"]).read_text(encoding="utf-8")
    update = spec["single_file_update"]
    assert update["old"] in (root / update["path"]).read_text()
    assert len(update["old"]) == len(update["new"])


def test_frozen_input_drift_is_rejected_without_resealing(tmp_path: Path, monkeypatch) -> None:
    from fixtures import repository_context

    (tmp_path / "freeze.json").write_bytes((DATA / "freeze.json").read_bytes())
    (tmp_path / "development.json").write_text("[]\n")
    monkeypatch.setattr(repository_context, "DATA", tmp_path)
    with pytest.raises(ValueError, match="frozen repository-context input changed"):
        read_frozen("development.json")

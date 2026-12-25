"""Explicit H09/H10 checks after candidate f2333fca was frozen.

Ordinary test_* discovery does not open holdout goldens. M6 backend scenarios
are outside M5; every reference here remains an unresolved candidate.
"""

from __future__ import annotations

import os
import subprocess

import pytest

from fixtures.repository_context import materialize, scenarios
from morrow.core.domain import sha256_digest
from morrow.core.models import AssistantMessage
from test_code_intelligence import service, write
from test_runtime_scoped_context import CheckedProvider, call, open_app, requests

CASES = {
    s.scenario_id: s for s in scenarios(include_holdout=True) if s.scenario_id in {"H09", "H10"}
}
SYMBOLS = CASES["H09"].actions[0]["queries"]
REFERENCES = CASES["H10"].actions[0]["queries"]
TESTS = tuple(zip(CASES["H10"].actions[1]["queries"], (0, 2, 4, 3), strict=True))


@pytest.mark.parametrize("query", SYMBOLS)
def test_h09_definitions_hit_at_five_with_current_raw_hash(tmp_path, query):
    root, _ = materialize(tmp_path)
    result = service(root).query(
        "code_symbols", query=query["symbol"], path=query["path"], limit=query["limit"]
    )
    golden = next(location for location in CASES["H09"].locations if location.path == query["path"])
    assert any(item.path == golden.path and item.start_line == golden.line for item in result.items)
    assert result.precision == "syntactic" and not result.complete
    assert result.items[0].file_sha256 == sha256_digest((root / golden.path).read_bytes())


@pytest.mark.parametrize("query", REFERENCES)
def test_h10_references_keep_target_identity_and_never_claim_resolution(tmp_path, query):
    root, _ = materialize(tmp_path)
    result = service(root).query("code_references", **query)
    assert result.target.path == query["path"]
    expected = [
        location
        for location in CASES["H10"].locations
        if location.relation == "reference" and location.target_path == query["path"]
    ]
    for location in expected:
        assert any(
            item.path == location.path
            and item.start_line == location.line
            and item.relation == location.reference_kind
            for item in result.items
        )
    assert not result.complete and result.unresolved_count == result.total_candidates
    assert result.precision == "heuristic"
    assert all(item.precision == "heuristic" for item in result.items)


@pytest.mark.parametrize(("query", "source_index"), TESTS)
def test_h10_related_tests_hit_at_five_with_rank_reason(tmp_path, query, source_index):
    root, _ = materialize(tmp_path)
    source = SYMBOLS[source_index]["path"]
    result = service(root).query(
        "code_related_tests", path=source, symbol=query["symbol"], limit=query["limit"]
    )
    golden = next(
        location
        for location in CASES["H10"].locations
        if location.path == query["golden_path"] and location.relation == "related_test"
    )
    assert any(item.path == golden.path and item.start_line == golden.line for item in result.items)
    assert result.items[0].reason in {"import_reference", "naming_convention"}
    assert result.items[0].file_sha256 == sha256_digest((root / result.items[0].path).read_bytes())
    assert not result.complete


@pytest.mark.parametrize("variant", CASES["H09"].actions[1]["variants"])
def test_h09_cache_invalidation_and_fallback_variants(tmp_path, monkeypatch, variant):
    root, _ = materialize(tmp_path)
    code = service(root, cache_path=tmp_path / "index.sqlite3")
    source = SYMBOLS[0]["path"]
    path = root / source
    original = path.read_bytes()
    first = code.query("code_symbols", query="calculate", path=source)
    assert first.items
    if variant == "dirty_same_size_same_mtime":
        stat = path.stat()
        path.write_bytes(original.replace(b"value + 1", b"value - 1"))
        assert path.read_bytes() != original and len(path.read_bytes()) == len(original)
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        assert (
            code.query("code_symbols", query="calculate", path=source).items[0].file_sha256
            != first.items[0].file_sha256
        )
    elif variant == "untracked":
        write(root, "src/engine/new.py", "def newly_added(): pass\n")
        assert code.query("code_symbols", query="newly_added").items[0].path == "src/engine/new.py"
    elif variant in {"rename", "delete"}:
        if variant == "rename":
            path.rename(path.with_name("moved.py"))
        else:
            path.unlink()
        result = code.query("code_symbols", query="calculate", path="src/engine")
        assert source not in {item.path for item in result.items}
        if variant == "rename":
            assert "src/engine/moved.py" in {item.path for item in result.items}
    elif variant == "branch_switch":

        def git(*args):
            return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

        git("init", "-b", "main")
        git("add", source)
        git("-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-m", "initial")
        git("checkout", "-b", "changed")
        path.write_bytes(original.replace(b"calculate", b"different"))
        git("add", source)
        git("-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-m", "changed")
        assert not code.query("code_symbols", query="calculate", path=source).items
        git("checkout", "main")
        assert (
            code.query("code_symbols", query="calculate", path=source).items[0].file_sha256
            == first.items[0].file_sha256
        )
    elif variant == "ignore_change":
        write(root, "src/engine/.gitignore", "service.py\n")
        assert source not in {
            item.path for item in code.query("code_symbols", query="calculate").items
        }
        assert code.query("code_symbols", query="calculate", path=source).items
    else:
        if variant == "parser_error":
            path.write_text("def calculate(:\n    pass\n")
        else:

            def unavailable(*_):
                raise ImportError("unavailable")

            monkeypatch.setattr(code.parser, "_parser", unavailable)
        result = code.query("code_symbols", query="calculate", path=source)
        assert result.status == "degraded" and not result.index_complete
        assert result.items[0].engine == "lexical"


@pytest.mark.asyncio
async def test_h09_actual_provider_manifest_contains_only_selected_signatures(tmp_path):
    provider = CheckedProvider(
        [
            AssistantMessage(
                tool_calls=(
                    call(
                        "symbol",
                        "code_symbols",
                        query="calculate",
                        path=SYMBOLS[3]["path"],
                        limit=1,
                    ),
                )
            ),
            "done",
        ]
    )
    _, _, _, identity, app = open_app(tmp_path, provider)
    try:
        await app.orchestrator.dispatch(
            "Inspect " + " and ".join(f"`{path}`" for path in CASES["H09"].targets)
        )
        _, rows = requests(app, identity)
        assert (
            tuple(ref.path for ref in rows[0].prompt_evidence.project_instruction_sources)
            == CASES["H09"].expected_rules
        )
        selected = [s for s in rows[-1].context_manifest.sources if s.kind == "code_symbol"]
        assert len(selected) == 1 and selected[0].path == SYMBOLS[3]["path"]
        assert selected[0].extent == "signature"
        assert any(s.kind == "code_query" for s in rows[-1].context_manifest.sources)
    finally:
        app.persistence.close()

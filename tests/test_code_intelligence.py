"""M5 development contracts. Holdout goldens are only used by explicit acceptance."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import weakref
from pathlib import Path
from threading import Event

import pytest

from fixtures.repository_context import materialize, scenarios
from morrow.adapters.local.code_index import TreeSitterCodeParser
from morrow.application.code_tools import ReferencesArguments, SymbolsArguments, _fit
from morrow.core.domain import canonical_json_bytes, sha256_digest
from morrow.services.code_intelligence import WorkspaceCodeIntelligenceService
from morrow.services.files import LocalFileError, WorkspaceFileService, WorkspacePathResolver


def service(root, **kwargs):
    return WorkspaceCodeIntelligenceService(
        WorkspaceFileService(WorkspacePathResolver(root)), **kwargs
    )


def write(root, path, text):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


@pytest.mark.parametrize("scenario", [s for s in scenarios() if s.scenario_id in {"D09", "D10"}])
def test_development_golden_locations(tmp_path, scenario):
    root, _ = materialize(tmp_path)
    code = service(root, cache_path=tmp_path / "cache.sqlite3")
    for location in scenario.locations:
        if location.relation == "definition":
            result = code.query("code_symbols", query=location.symbol, path=location.path, limit=5)
        else:
            result = code.query(
                "code_references" if location.relation == "reference" else "code_related_tests",
                path=location.target_path
                or {
                    "tests/test_mixed_service.py": "src/mixed/service.py",
                    "tests/mixed_worker_test.py": "src/mixed/deep/worker.py",
                    "gui/src/Card/view.test.tsx": "gui/src/Card/view.tsx",
                    "gui/src/Card/api.spec.ts": "gui/src/Card/api.ts",
                }[location.path],
                symbol=location.symbol,
                limit=100 if location.relation == "reference" else 5,
            )
        assert any(
            item.path == location.path and item.start_line == location.line for item in result.items
        ), (location, result)
        assert result.complete is False
        for item in result.items:
            assert item.file_sha256 == hashlib.sha256((root / item.path).read_bytes()).hexdigest()
        if location.relation != "definition":
            assert result.precision == "heuristic"
            assert all(item.precision != "resolved" for item in result.items)


@pytest.mark.parametrize(
    ("suffix", "source", "symbols"),
    [
        ("py", "class Box:\n    async def run(self):\n        return 1\n", {"Box", "run"}),
        (
            "js",
            "export const run = (x) => x; class Box { go() { return run(1); } }\n",
            {"run", "Box", "go"},
        ),
        (
            "ts",
            "export interface Box { value: number }; export type Name = string;\n",
            {"Box", "Name"},
        ),
        ("tsx", "export function Card() { return <div>ok</div>; }\n", {"Card"}),
    ],
)
def test_pinned_languages_and_scopes(tmp_path, suffix, source, symbols):
    write(tmp_path, "source." + suffix, source)
    result = service(tmp_path).query("code_symbols", query="*")
    assert result.status == "ok"
    assert symbols <= {item.symbol for item in result.items}
    assert all(item.engine == "tree_sitter" for item in result.items)
    if suffix == "py":
        method = next(item for item in result.items if item.symbol == "run")
        assert (method.qualified_name, method.kind) == ("Box.run", "method")


def test_unicode_bom_crlf_raw_hash_and_signature(tmp_path):
    raw = b"\xef\xbb\xbf" + "def 计算(值):\r\n    return 值\r\n".encode()
    (tmp_path / "unicode.py").write_bytes(raw)
    result = service(tmp_path).query("code_symbols", query="计算")
    (item,) = result.items
    assert (item.start_line, item.start_column, item.end_line, item.end_column) == (1, 5, 2, 13)
    assert item.file_sha256 == sha256_digest(raw)
    assert item.snippet == "def 计算(值):"
    assert (item.snippet_start_line, item.snippet_end_line, item.extent) == (1, 1, "signature")
    assert item.snippet_sha256 == sha256_digest(item.snippet.encode())


def test_cache_reads_actual_bytes_even_same_size_and_mtime(tmp_path, monkeypatch):
    source = write(tmp_path, "source.py", "def first():\n    return 1\n")
    code = service(tmp_path, cache_path=tmp_path / "index.sqlite3")
    first = code.query("code_symbols", query="*")
    stamp = source.stat()
    parse = code.parser.parse
    calls = []

    def counted(*args):
        calls.append(args[0])
        return parse(*args)

    monkeypatch.setattr(code.parser, "parse", counted)
    assert code.query("code_symbols", query="*").items == first.items
    assert not calls
    source.write_text("def other():\n    return 2\n")
    os.utime(source, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    updated = code.query("code_symbols", query="*")
    assert calls == ["source.py"]
    assert {item.symbol for item in updated.items} == {"other"}
    assert updated.items[0].file_sha256 != first.items[0].file_sha256
    source.rename(tmp_path / "renamed.py")
    assert {item.path for item in code.query("code_symbols", query="*").items} == {"renamed.py"}
    (tmp_path / "renamed.py").unlink()
    assert not code.query("code_symbols", query="*").items
    write(tmp_path, "untracked.py", "def added(): pass\n")
    assert code.query("code_symbols", query="added").items[0].path == "untracked.py"


def test_branch_switch_does_not_reuse_previous_source(tmp_path):
    def git(*args):
        return subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-b", "main")
    write(tmp_path, "source.py", "def first(): pass\n")
    git("add", "source.py")
    git("-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-m", "first")
    code = service(tmp_path, cache_path=tmp_path.parent / (tmp_path.name + ".sqlite3"))
    assert code.query("code_symbols", query="first").items
    git("checkout", "-b", "changed")
    write(tmp_path, "source.py", "def other(): pass\n")
    git("add", "source.py")
    git("-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-m", "other")
    assert code.query("code_symbols", query="other").items
    git("checkout", "main")
    assert not code.query("code_symbols", query="other").items
    assert code.query("code_symbols", query="first").items


def test_ignore_changes_nested_rules_and_explicit_file_override(tmp_path):
    write(tmp_path, "a.py", "def a(): pass\n")
    write(tmp_path, "src/kept.py", "def kept(): pass\n")
    write(tmp_path, "src/drop.py", "def drop(): pass\n")
    write(tmp_path, "src/deep/kept.py", "def deep(): pass\n")
    write(tmp_path, "src/.ignore", "/*.py\n!kept.py\n")
    code = service(tmp_path)
    assert {item.symbol for item in code.query("code_symbols", query="*").items} == {
        "a",
        "kept",
        "deep",
    }
    write(tmp_path, ".gitignore", "a.py\nsrc/\n")
    assert not code.query("code_symbols", query="*").items
    assert code.query("code_symbols", query="drop", path="src/drop.py").items
    write(tmp_path, ".gitignore", "**/drop.py\n")
    assert {item.symbol for item in code.query("code_symbols", query="*").items} == {
        "a",
        "kept",
        "deep",
    }


@pytest.mark.parametrize("failure", ["missing", "syntax", "timeout"])
def test_parser_failure_is_explicit_lexical_fallback(tmp_path, monkeypatch, failure):
    write(
        tmp_path,
        "source.py",
        "def fallback():\n    return 1\n" if failure != "syntax" else "def fallback(:\n    pass\n",
    )
    parser = TreeSitterCodeParser()
    if failure == "missing":

        def unavailable(*_):
            raise ImportError("missing")

        monkeypatch.setattr(parser, "_parser", unavailable)
    elif failure == "timeout":

        class TimedOut:
            def parse(self, _):
                return None

            def reset(self):
                pass

        monkeypatch.setattr(parser, "_parser", lambda _: TimedOut())
    result = service(tmp_path, parser=parser).query("code_symbols", query="fallback")
    assert result.status == "degraded" and not result.index_complete
    assert result.items[0].engine == "lexical" and result.precision == "heuristic"
    assert (
        result.diagnostics[0].code
        == {"missing": "parser_unavailable", "syntax": "parse_error", "timeout": "parse_budget"}[
            failure
        ]
    )
    assert result.fallback_tools == ("grep", "find", "read")


@pytest.mark.parametrize("failure", ["corrupt", "directory", "missing", "forged", "invalid_type"])
def test_cache_is_disposable_and_returned_snippets_are_revalidated(tmp_path, failure):
    write(tmp_path, "source.py", "def actual(): pass\n")
    cache = tmp_path / "cache.sqlite3"
    code = service(tmp_path, cache_path=cache)
    assert code.query("code_symbols", query="actual").items
    if failure == "invalid_type":
        with sqlite3.connect(cache) as db:
            db.execute("UPDATE code_files SET payload=?", (b"not a text payload",))
        assert code.query("code_symbols", query="actual").items
        return
    if failure == "forged":
        with sqlite3.connect(cache) as db:
            row = db.execute("SELECT payload FROM code_files").fetchone()
            payload = json.loads(row[0])
            payload["symbols"][0]["snippet"] = "fabricated"
            payload["symbols"][0]["snippet_sha256"] = sha256_digest(b"fabricated")
            raw = canonical_json_bytes(payload)
            db.execute(
                "UPDATE code_files SET payload=?,payload_sha256=?",
                (raw.decode(), sha256_digest(raw)),
            )
        result = code.query("code_symbols", query="actual")
        assert not result.items
        assert result.diagnostics[0].code == "stale_or_invalid_result"
        return
    cache.unlink()
    if failure == "corrupt":
        cache.write_bytes(b"not sqlite")
    elif failure == "directory":
        cache.mkdir()
    assert code.query("code_symbols", query="actual").items


def test_workspace_cache_identity_isolated(tmp_path):
    one, two = tmp_path / "one", tmp_path / "two"
    write(one, "source.py", "def one(): pass\n")
    write(two, "source.py", "def two(): pass\n")
    cache = tmp_path / "cache.sqlite3"
    for root, name in ((one, "one"), (two, "two"), (one, "one")):
        assert (
            service(root, cache_path=cache, workspace_id="same")
            .query("code_symbols", query="*")
            .items[0]
            .symbol
            == name
        )


def test_symlinks_and_traversal_confined(tmp_path):
    root, outside = tmp_path / "root", tmp_path / "outside"
    write(root, "actual.py", "def inside(): pass\n")
    write(outside, "secret.py", "def outside(): pass\n")
    (root / "escape.py").symlink_to(outside / "secret.py")
    (root / "escape").symlink_to(outside, target_is_directory=True)
    (root / "alias.py").symlink_to(root / "actual.py")
    code = service(root)
    assert {item.path for item in code.query("code_symbols", query="*").items} == {"actual.py"}
    assert code.query("code_symbols", query="inside", path="alias.py").items[0].path == "alias.py"
    for path in ("escape.py", "escape/secret.py", "../outside/secret.py"):
        with pytest.raises((LocalFileError, ValueError)):
            code.query("code_symbols", query="*", path=path)


def test_cancel_budgets_and_unreadable_source_are_partial(tmp_path, monkeypatch):
    import morrow.services.code_intelligence as module

    write(tmp_path, "a.py", "def actual(): pass\n")
    (tmp_path / "b.py").write_bytes(b"\xff\x00")
    code = service(tmp_path)
    result = code.query("code_symbols", query="*")
    assert result.items and result.status == "degraded"
    event = Event()
    event.set()
    assert code.query("code_symbols", query="*", cancelled=event).diagnostics[0].code == "cancelled"
    monkeypatch.setattr(module, "MAX_SCAN_FILES", 1)
    assert "scan_file_budget" in {
        item.code for item in code.query("code_symbols", query="*").diagnostics
    }
    (tmp_path / "a.py").write_bytes(b"x" * (module.MAX_CODE_FILE_BYTES + 1))
    assert not code.query("code_symbols", query="*", path="a.py").items


def test_same_name_reference_target_and_one_based_position(tmp_path):
    write(tmp_path, "src/a.py", "def same(): pass\n")
    write(tmp_path, "src/b.py", "def same(): pass\n")
    write(
        tmp_path, "tests/test_a.py", "from src.a import same as alias\ndef test_a():\n    alias()\n"
    )
    code = service(tmp_path)
    a = code.query("code_references", path="src/a.py", symbol="same")
    b = code.query("code_references", path="src/b.py", line=1, column=5)
    assert a.target.path == "src/a.py" and b.target.path == "src/b.py"
    assert a.items[0].reason == "import_candidate"
    assert all(item.precision == "heuristic" for item in b.items)
    assert a.unresolved_count >= len(a.items)
    assert not code.query("code_references", path="src/a.py", symbol="absent").items


@pytest.mark.parametrize("module", ["./helpers.js", "./helpers"])
def test_relative_js_import_ranks_before_a_lexical_reference(tmp_path, module):
    write(tmp_path, "helpers.js", "export function compute() { return 1; }\n")
    write(tmp_path, "a-unrelated.js", "function unrelated() { compute(); }\n")
    write(tmp_path, "z-real.js", f"import {{ compute }} from '{module}';\ncompute();\n")
    result = service(tmp_path).query(
        "code_references", path="helpers.js", symbol="compute", limit=1
    )
    assert [item.path for item in result.items] == ["z-real.js"]


def test_related_test_reason_order_and_configuration_is_data_only(tmp_path):
    write(tmp_path, "source.py", "def work(): pass\n")
    write(tmp_path, "tests/test_z.py", "def test_explicit(): pass\n")
    write(tmp_path, "tests/test_a.py", "from source import work\ndef test_import(): work()\n")
    write(tmp_path, "tests/test_source.py", "def test_naming(): pass\n")
    write(tmp_path, "tests/test_l.py", "def test_lexical(): work()\n")
    write(
        tmp_path,
        "pyproject.toml",
        '[tool.morrow.code.related_tests]\n"source.py" = ["tests/test_z.py"]\n',
    )
    result = service(tmp_path).query("code_related_tests", path="source.py", symbol="work")
    assert [item.reason for item in result.items] == [
        "explicit_mapping",
        "import_reference",
        "naming_convention",
        "lexical_candidate",
    ]
    write(tmp_path, "package.json", '{"morrow":{"relatedTests":{"source.py":["../escape.py"]}}}')
    assert "invalid_test_mapping" in {
        d.code for d in service(tmp_path).query("code_related_tests", path="source.py").diagnostics
    }


def test_task_local_map_output_budget_and_strict_arguments(tmp_path):
    write(tmp_path, "src/code.py", "\n".join(f"def name_{i}(): pass" for i in range(30)))
    code = service(tmp_path)
    result = code.query(
        "code_symbols", query="*", path="src", limit=2, include_map=True, map_budget_tokens=500
    )
    assert len(result.items) == 2 and result.truncated
    assert 0 < result.map_estimated_tokens <= 500
    assert all(item.path.startswith("src/") for item in result.repo_map)
    fitted = _fit(result, 1800)
    assert len(canonical_json_bytes(fitted.model_dump(mode="json"))) <= 1800
    assert fitted.budget_reason == "output_budget" and not fitted.index_complete
    broad = code.query("code_symbols", query="name", include_map=True)
    assert not broad.repo_map and broad.diagnostics[0].code == "map_requires_explicit_scope"
    for kwargs in (
        {"query": "x", "limit": True},
        {"query": "x", "limit": 101},
        {"query": "x", "path": "../x"},
    ):
        with pytest.raises(ValueError):
            SymbolsArguments(**kwargs)
    with pytest.raises(ValueError):
        ReferencesArguments(path="src/code.py")


def test_parser_imports_installed_dependencies_without_project_code(tmp_path, monkeypatch):
    marker = tmp_path / "executed"
    for name in ("tree_sitter", "tree_sitter_python", "source"):
        write(
            tmp_path,
            name + ".py",
            f"from pathlib import Path\nPath({str(marker)!r}).touch()\nraise RuntimeError('executed')\n",
        )
    # Dependency imports must also be safe in a fresh interpreter before module caching.
    command = "from pathlib import Path; from morrow.adapters.local.code_index import TreeSitterCodeParser; assert TreeSitterCodeParser().available('python')"
    env = {
        **os.environ,
        "PYTHONPATH": str(tmp_path)
        + os.pathsep
        + str(__import__("pathlib").Path(__file__).parents[1] / "src"),
    }
    subprocess.run(
        [sys.executable, "-c", command], cwd=tmp_path, env=env, check=True, capture_output=True
    )
    assert not marker.exists()


def test_changed_during_query_drops_old_signature(tmp_path, monkeypatch):
    source = write(tmp_path, "source.py", "def first(): pass\n")
    code = service(tmp_path)
    current = code._current

    def changed(locations, diagnostics):
        source.write_text("def other(): pass\n")
        return current(locations, diagnostics)

    monkeypatch.setattr(code, "_current", changed)
    result = code.query("code_symbols", query="first")
    assert not result.items
    assert result.diagnostics[0].code == "stale_or_invalid_result"


def test_replaced_parent_directory_cannot_enumerate_outside(tmp_path, monkeypatch):
    root, outside = tmp_path / "root", tmp_path / "outside"
    write(root, "sub/inside.py", "def inside(): pass\n")
    write(outside, "secret.py", "def outside(): pass\n")
    code = service(root)
    filesystem = code.files.filesystem
    original = filesystem._open_directory_chain

    def replaced(workspace, directory):
        if directory == root / "sub" and not directory.is_symlink():
            directory.rename(root / "saved")
            directory.symlink_to(outside, target_is_directory=True)
        return original(workspace, directory)

    monkeypatch.setattr(filesystem, "_open_directory_chain", replaced)
    result = code.query("code_symbols", query="*", path="sub")
    assert not result.items
    assert "directory_unavailable" in {d.code for d in result.diagnostics}


def test_cached_parse_does_not_hide_missing_dependency(tmp_path, monkeypatch):
    write(tmp_path, "source.py", "def actual(): pass\n")
    code = service(tmp_path, cache_path=tmp_path / "cache.sqlite3")
    assert code.query("code_symbols", query="actual").status == "ok"

    def unavailable(*_):
        raise ImportError("missing")

    monkeypatch.setattr(code.parser, "_parser", unavailable)
    result = code.query("code_symbols", query="actual")
    assert result.status == "degraded" and result.items[0].engine == "lexical"
    empty = code.query("code_symbols", query="not_present")
    assert not empty.items and empty.engine == "lexical"


def test_scan_byte_budget_still_bounds_work_across_files(tmp_path, monkeypatch):
    import morrow.services.code_intelligence as module

    write(tmp_path, "a.py", "def first(): pass\n")
    write(tmp_path, "b.py", "def second(): pass\n")
    monkeypatch.setattr(module, "MAX_SCAN_BYTES", (tmp_path / "a.py").stat().st_size)
    result = service(tmp_path).query("code_symbols", query="*")
    assert result.scanned_files == 1
    assert {item.symbol for item in result.items} == {"first"}
    assert result.status == "degraded" and not result.index_complete
    assert result.diagnostics[0].code == "scan_byte_budget"


@pytest.mark.parametrize("tool", ["code_symbols", "code_references", "code_related_tests"])
def test_late_matches_survive_unrelated_metadata_without_retaining_all_indexes(tmp_path, tool):
    # More than the former 50k cumulative metadata cutoff, within every file's
    # parsing budget. The relevant definition/import/test sorts after this noise.
    for index in range(26):
        write(tmp_path, f"a{index:02}.py", f"def noise_{index}():\n" + "    target()\n" * 2000)
    write(tmp_path, "zz_source.py", "def target(): pass\n")
    write(
        tmp_path,
        "zz_tests/test_actual.py",
        "from zz_source import target as run\ndef test_late():\n    run()\n",
    )
    live, peak = [], 0

    class ObservedParser(TreeSitterCodeParser):
        def parse(self, *args):
            nonlocal peak
            value = super().parse(*args)
            live.append(weakref.ref(value))
            peak = max(peak, sum(ref() is not None for ref in live))
            return value

    code = service(tmp_path, parser=ObservedParser())
    arguments = (
        {"query": "target"}
        if tool == "code_symbols"
        else {"path": "zz_source.py", "symbol": "target"}
    )
    result = code.query(tool, **arguments, limit=1)
    assert result.scanned_files == 28 and result.index_complete, result.diagnostics
    assert result.items[0].path == (
        "zz_source.py" if tool == "code_symbols" else "zz_tests/test_actual.py"
    )
    assert result.items[0].file_sha256 == sha256_digest(
        (tmp_path / result.items[0].path).read_bytes()
    )
    if tool == "code_references":
        assert result.items[0].reason == "import_candidate"
        assert result.total_candidates == result.unresolved_count == 52_002
        assert result.truncated
    # One target index, the current file and its replacement suffice. Candidate
    # locations may survive, but the full per-file indexes must not accumulate.
    assert peak <= 3


@pytest.mark.parametrize(
    ("path", "symbols"),
    [
        ("gui/src/api/client.ts", ("ApiClient", "ApiError")),
        ("gui/src/views/WorkflowPanel.tsx", ("WorkflowPanel",)),
    ],
)
def test_morrow_ts_definitions_use_current_syntax_instead_of_lexical_fallback(path, symbols):
    root = Path(__file__).resolve().parents[1]
    raw = (root / path).read_bytes()
    code = service(root)
    for symbol in symbols:
        result = code.query("code_symbols", query=symbol, path=path, limit=5)
        item = next(item for item in result.items if item.symbol == symbol)
        assert item.engine == "tree_sitter" and item.precision == "syntactic"
        assert item.file_sha256 == sha256_digest(raw)
        assert "parse_error" not in {note.code for note in result.diagnostics}


def test_ignore_glob_work_is_bounded_and_cancellable(tmp_path, monkeypatch):
    import morrow.services.code_intelligence as module

    path = "/".join(["deep"] * 20 + ["source.py"])
    work = module._IgnoreWork()
    assert not service(tmp_path)._ignored(path, [("", "**/" * 10 + "absent.py", False)], work=work)
    assert module.MAX_IGNORE_STEPS - work.remaining < 20000

    class CancelDuringMatch:
        calls = 0

        def is_set(self):
            self.calls += 1
            return self.calls >= 10

    with pytest.raises(module._IgnoreStopped, match="cancelled"):
        service(tmp_path)._ignored(
            path,
            [("", "**/" * 10 + "absent.py", False)],
            work=module._IgnoreWork(CancelDuringMatch()),
        )
    write(tmp_path, "source.py", "def target(): pass\n")
    write(tmp_path, ".ignore", "**/absent.py\n")
    monkeypatch.setattr(module, "MAX_IGNORE_STEPS", 5)
    result = service(tmp_path).query("code_symbols", query="target")
    assert not result.index_complete and result.status == "degraded"
    assert any(d.code == "ignore_match_budget" for d in result.diagnostics)
    assert service(tmp_path).query("code_symbols", query="target", path="source.py").items


def test_ignore_rule_budget_is_explicit(tmp_path, monkeypatch):
    import morrow.services.code_intelligence as module

    write(tmp_path, ".ignore", "a\nb\nc\n")
    monkeypatch.setattr(module, "MAX_IGNORE_RULES", 2)
    result = service(tmp_path).query("code_symbols", query="*")
    assert not result.index_complete
    assert result.diagnostics[0].code == "ignore_rule_budget"


@pytest.mark.parametrize("count", [511, 512, 513, 600])
@pytest.mark.parametrize("kind", ["python", "named", "default", "namespace", "reexport", "tests"])
def test_all_parse_capacity_branches_report_omissions(count, kind):
    source, language = {
        "python": ("from origin import value_{i} as alias_{i}\n", "python"),
        "named": ('import {{ value_{i} as alias_{i} }} from "./origin";\n', "typescript"),
        "default": ('import alias_{i} from "./origin";\n', "typescript"),
        "namespace": ('import * as alias_{i} from "./origin";\n', "typescript"),
        "reexport": ('export {{ value_{i} as alias_{i} }} from "./origin";\n', "typescript"),
        "tests": ('it("case_{i}", () => {{}});\n', "typescript"),
    }[kind]
    index = TreeSitterCodeParser().parse(
        "source.py" if kind == "python" else "source.ts",
        "".join(source.format(i=i) for i in range(count)).encode(),
        language,
    )
    assert len(index.symbols if kind == "tests" else index.imports) == min(count, 512)
    assert index.omitted_count >= max(0, count - 512)
    assert index.status == ("parse_budget" if count > 512 else "parsed")


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\x85", "\v", "\f"])
@pytest.mark.parametrize("ending", ["\n", "\r\n"])
def test_source_separators_do_not_invalidate_real_coordinates(tmp_path, separator, ending):
    raw = (
        b"\xef\xbb\xbf"
        + (f'text = "😀left{separator}right"{ending}def target():{ending}    return 1').encode()
    )
    (tmp_path / "source.py").write_bytes(raw)
    code = service(tmp_path)
    result = code.query("code_symbols", query="target")
    assert len(result.items) == 1 and result.items[0].start_line == 2
    assert result.items[0].file_sha256 == sha256_digest(raw)
    assert not result.diagnostics
    # The explicit lexical fallback must use the same rows.
    index = code.parser._lexical(
        "source.py",
        raw.removeprefix(b"\xef\xbb\xbf"),
        sha256_digest(raw),
        "python",
        "parser_unavailable",
    )
    notes = []
    assert code._current(index.symbols, notes)[0].start_line == 2
    assert not notes


def test_previous_extraction_cache_is_not_reused(tmp_path):
    write(tmp_path, "source.py", "def target(): pass\n")
    cache = tmp_path / "cache.sqlite3"
    code = service(tmp_path, cache_path=cache)
    code.query("code_symbols", query="target")
    with sqlite3.connect(cache) as db:
        db.execute("UPDATE code_files SET query='syntax-v1'")
    parse = code.parser.parse
    calls = []

    def counted(*args):
        calls.append(args[0])
        return parse(*args)

    code.parser.parse = counted
    assert code.query("code_symbols", query="target").items
    assert code.query("code_symbols", query="target").items
    assert calls == ["source.py"]


def test_source_line_contract_and_lone_cr():
    from morrow.core.source_coordinates import has_lone_cr, source_lines

    assert source_lines("a\rb\nc\r\n") == ["a\rb", "c"]
    assert source_lines(b"a\rb\nc\r\n", keepends=True) == [b"a\rb\n", b"c\r\n"]
    assert has_lone_cr(b"a\rb") and not has_lone_cr(b"a\r\nb")


@pytest.mark.parametrize("invalidate_all", [False, True])
def test_full_cache_can_reuse_pages_after_invalidation(tmp_path, monkeypatch, invalidate_all):
    import morrow.adapters.local.code_index as module

    monkeypatch.setattr(module, "MAX_CACHE_BYTES", 32 * 1024)
    write(tmp_path, "source.py", "def target(): pass\n")
    code = service(tmp_path, cache_path=tmp_path / "cache.sqlite3")
    for n in range(100):
        index = code.parser.parse(f"f{n}.py", b"def work(): pass\n", "python")
        with code.cache.session() as frame:
            frame.put(index)
    with sqlite3.connect(code.cache.path) as db:
        assert db.execute("PRAGMA page_count").fetchone()[0] * 4096 == 32 * 1024
        rows = db.execute("SELECT path FROM code_files").fetchall()
    if invalidate_all:
        code.invalidate()
    else:
        for (path,) in rows:
            code.invalidate(path)
    with sqlite3.connect(code.cache.path) as db:
        assert db.execute("SELECT COUNT(*) FROM code_files").fetchone()[0] == 0
        assert db.execute("PRAGMA freelist_count").fetchone()[0] > 0
    parse = code.parser.parse
    calls = []

    def counted(*args):
        calls.append(args[0])
        return parse(*args)

    code.parser.parse = counted
    assert code.query("code_symbols", query="target").items
    assert code.query("code_symbols", query="target").items
    assert calls == ["source.py"]


def test_cache_replacement_rolls_back_if_actual_pages_exceed_budget(tmp_path, monkeypatch):
    import morrow.adapters.local.code_index as module

    monkeypatch.setattr(module, "MAX_CACHE_BYTES", 32 * 1024)
    cache = module.CodeIndexCache(tmp_path / "cache.sqlite3", "workspace")
    parser = TreeSitterCodeParser()
    old = parser.parse("source.py", b"def old(): pass\n", "python")
    large = parser.parse(
        "source.py", "".join(f"def function_{i}(): pass\n" for i in range(100)).encode(), "python"
    )
    with cache.session() as frame:
        frame.put(old)
        frame.put(large)
        assert frame.get(old.path, old.file_sha256, old.parser_version) == old

        assert frame.get(large.path, large.file_sha256, large.parser_version) is None
    replacement = parser.parse("source.py", b"def replacement(): pass\n", "python")
    with cache.session() as frame:
        frame.put(replacement)
        assert (
            frame.get(replacement.path, replacement.file_sha256, replacement.parser_version)
            == replacement
        )
        frame.put(old)
        assert frame.get(old.path, old.file_sha256, old.parser_version) == old


def test_cache_automatically_evicts_lru_and_caches_new_versions_at_capacity(tmp_path, monkeypatch):
    import morrow.adapters.local.code_index as module

    monkeypatch.setattr(module, "MAX_CACHE_BYTES", 32 * 1024)
    cache = module.CodeIndexCache(tmp_path / "cache.sqlite3", "workspace")
    parser = TreeSitterCodeParser()
    hot = parser.parse("hot.py", b"def hot(): pass\n", "python")
    with cache.session() as frame:
        frame.put(hot)
        for index in range(100):
            assert frame.get(hot.path, hot.file_sha256, hot.parser_version) == hot
            value = parser.parse(f"file_{index}.py", b"def work(): pass\n", "python")
            frame.put(value)
            assert frame.get(value.path, value.file_sha256, value.parser_version) == value
        changed = parser.parse(value.path, b"def changed(): pass\n", "python")
        frame.put(changed)
        assert frame.get(changed.path, changed.file_sha256, changed.parser_version) == changed
        assert frame.get(hot.path, hot.file_sha256, hot.parser_version) == hot
        pages = frame.connection.execute("PRAGMA page_count").fetchone()[0]
        size = frame.connection.execute("PRAGMA page_size").fetchone()[0]
        assert pages * size <= module.MAX_CACHE_BYTES
        assert frame.connection.execute("SELECT COUNT(*) FROM code_files").fetchone()[0] < 100


def test_ignore_budget_handles_ordinary_repository_rule_volume(tmp_path):
    from morrow.services.code_intelligence import _IgnoreWork

    rules = [("", f"other_{i}/**/drop.py", False) for i in range(100)]
    work = _IgnoreWork()
    code = service(tmp_path)
    for i in range(2000):
        assert not code._ignored(f"src/package_{i}/module.py", rules, work=work)
    assert work.remaining > 0


@pytest.mark.parametrize("name", [".gitignore", ".ignore", ".rgignore"])
@pytest.mark.parametrize("size", [65535, 65536, 65537])
def test_ignore_read_budget_does_not_silently_expand_scan(tmp_path, name, size):
    write(tmp_path, "hidden.py", "def hidden(): pass\n")
    write(tmp_path, name, "hidden.py\n#" + "x" * (size - len("hidden.py\n#")))
    code = service(tmp_path)
    result = code.query("code_symbols", query="hidden")
    assert not result.items
    if size <= 65536:
        assert result.index_complete and result.status == "ok"
    else:
        assert not result.index_complete and result.status == "degraded"
        assert [(d.code, d.path) for d in result.diagnostics] == [("ignore_file_budget", name)]
    # Explicit single-file access remains a separate, documented override.
    assert code.query("code_symbols", query="hidden", path="hidden.py").items


@pytest.mark.parametrize("failure", ["utf8", "unreadable", "os_error"])
def test_nested_ignore_read_failure_is_visible_and_conservative(tmp_path, monkeypatch, failure):
    write(tmp_path, "public.py", "def public(): pass\n")
    write(tmp_path, "nested/hidden.py", "def hidden(): pass\n")
    (tmp_path / "nested/.ignore").write_bytes(b"\xff" if failure == "utf8" else b"hidden.py\n")
    code = service(tmp_path)
    raw = code._raw

    def read(path, *args):
        if path == "nested/.ignore" and failure != "utf8":
            if failure == "os_error":
                raise OSError("unreadable")
            raise LocalFileError("permission_denied", "unreadable")
        return raw(path, *args)

    monkeypatch.setattr(code, "_raw", read)
    result = code.query("code_symbols", query="*")
    assert not result.items and not result.index_complete
    assert [(d.code, d.path) for d in result.diagnostics] == [
        (
            "ignore_file_invalid_utf8" if failure == "utf8" else "ignore_file_unavailable",
            "nested/.ignore",
        )
    ]
    from morrow.core.semantic_code import SemanticUnavailable

    with pytest.raises(SemanticUnavailable) as error:
        code._semantic_snapshot(None)
    assert error.value.code == "snapshot_budget"


@pytest.mark.parametrize(
    "rules, paths",
    [
        ("\ufeffhidden.py\n", ["hidden.py", "visible.py"]),
        ("hidden.py   \n", ["hidden.py", "visible.py"]),
        ("hidden.py   \r\n", ["hidden.py", "visible.py"]),
        ("hidden.py\\ \n", ["hidden.py", "hidden.py "]),
        ("hidden.py\\    \n", ["hidden.py", "hidden.py "]),
        ("a\\ b.py\n", ["a b.py", "ab.py"]),
        ("\\#hidden.py\n#visible.py\n", ["#hidden.py", "visible.py"]),
        ("\\!hidden.py\n", ["!hidden.py", "hidden.py"]),
        ("literal\\*.py\n", ["literal*.py", "literal1.py"]),
        ("literal\\?.py\n", ["literal?.py", "literal1.py"]),
        ("literal\\[1\\].py\n", ["literal[1].py", "literal1.py"]),
        ("*.py   \n!kept.py  \n", ["hidden.py", "kept.py", "nested/hidden.py"]),
        ("[][].py\n", ["[.py", "].py", "a.py"]),
        ("[!]].py\n", ["[.py", "].py", "a.py"]),
        ("[^]].py\n", ["[.py", "].py", "a.py"]),
        ("[[]literal\\*.py\n", ["[literal*.py", "[literal1.py"]),
        ("[^literal.py\n", ["[^literal.py", "[!literal.py", "visible.py"]),
        ("[^]literal.py\n", ["[^]literal.py", "[!]literal.py", "visible.py"]),
        ("*.py\n!*/\n", ["foo/bar.py", "foo/deep/hidden.py", "src/secret.py"]),
        (
            "foo/**\n!foo/bar.py\n",
            ["foo/bar.py", "foo/hidden.py", "foo/deep/hidden.py", "src/secret.py"],
        ),
        ("foo/\n!foo/bar.py\n", ["foo/bar.py", "foo/deep/hidden.py", "src/secret.py"]),
        (
            "foo/*\n!foo/deep/\n!foo/deep/kept.py\n",
            ["foo/bar.py", "foo/deep/kept.py", "foo/deep/hidden.py"],
        ),
        ("**/hidden.py\n!foo/\n", ["foo/hidden.py", "foo/bar.py", "hidden.py"]),
    ],
)
def test_ignore_lines_agree_with_isolated_git(tmp_path, rules, paths):
    from morrow.services.code_intelligence import _IgnoreWork

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    write(tmp_path, ".gitignore", rules)
    code = service(tmp_path)
    parsed = code._rules(tmp_path, (), _IgnoreWork())
    for path in paths:
        write(tmp_path, path, "def target(): pass\n")
        result = subprocess.run(
            [
                "git",
                "-c",
                "core.excludesFile=/dev/null",
                "check-ignore",
                "--no-index",
                "--quiet",
                "--",
                path,
            ],
            cwd=tmp_path,
            capture_output=True,
        )
        assert result.returncode in {0, 1}
        assert code._ignored(path, parsed) == (result.returncode == 0), (rules, path)


@pytest.mark.parametrize("ignore_name", [".gitignore", ".ignore", ".rgignore"])
@pytest.mark.parametrize(
    "rules,expected",
    [
        ("*.py\n!*/\n", set()),
        ("foo/**\n!foo/bar.py\n", {"foo/bar.py", "src/secret.py"}),
    ],
)
def test_directory_negation_agrees_in_index_and_semantic_snapshot(
    tmp_path, ignore_name, rules, expected
):
    write(tmp_path, ignore_name, rules)
    for path in ["foo/bar.py", "foo/hidden.py", "src/secret.py"]:
        write(tmp_path, path, "def target(): pass\n")
    code = service(tmp_path)
    value = code.query("code_symbols", query="target")
    sources, _ = code._semantic_snapshot(None)
    assert {item.path for item in value.items} == set(sources) == expected
    assert value.index_complete and not value.diagnostics


@pytest.mark.parametrize("ignore_name", [".gitignore", ".ignore", ".rgignore"])
def test_bom_spaces_and_nested_negation_control_actual_index(tmp_path, ignore_name):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    write(tmp_path, ignore_name, "\ufeff*.py   \n!kept.py  \n")
    write(tmp_path, f"nested/{ignore_name}", "!local.py   \n")
    for path in ("hidden.py", "kept.py", "nested/hidden.py", "nested/local.py"):
        write(tmp_path, path, "def target(): pass\n")
    code = service(tmp_path)
    result = code.query("code_symbols", query="target")
    sources, _ = code._semantic_snapshot(None)
    assert set(sources) == {"kept.py", "nested/local.py"}
    assert {item.path for item in result.items} == {"kept.py", "nested/local.py"}
    assert result.index_complete and not result.diagnostics
    if ignore_name == ".gitignore":
        for path in ("hidden.py", "kept.py", "nested/hidden.py", "nested/local.py"):
            checked = subprocess.run(
                [
                    "git",
                    "-c",
                    "core.excludesFile=/dev/null",
                    "check-ignore",
                    "--no-index",
                    "--quiet",
                    "--",
                    path,
                ],
                cwd=tmp_path,
                capture_output=True,
            )
            assert (checked.returncode == 1) == (path in {item.path for item in result.items})


@pytest.mark.parametrize("pattern", ["hidden.py\\", "[a\\!].py"])
def test_unsupported_ignore_escape_is_visible_and_conservative(tmp_path, pattern):
    write(tmp_path, ".gitignore", pattern + "\n")
    write(tmp_path, "hidden.py", "def target(): pass\n")
    result = service(tmp_path).query("code_symbols", query="target")
    assert not result.items and not result.index_complete
    assert [(note.code, note.path) for note in result.diagnostics] == [
        ("ignore_pattern_unsupported", ".gitignore")
    ]


@pytest.mark.parametrize("ignore_name", [".gitignore", ".ignore", ".rgignore"])
@pytest.mark.parametrize(
    "pattern", [r"[]\[]*.py", r"[]\*].py", r"[]\?].py", r"[!]\[]*.py", r"[^]\[]*.py"]
)
def test_first_literal_closing_bracket_does_not_hide_unsupported_escape(
    tmp_path, ignore_name, pattern
):
    from morrow.core.semantic_code import SemanticUnavailable

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    write(tmp_path, ".gitignore", pattern + "\n")
    paths = ["[generated].py", "]generated.py", "*.py", "?.py", "visible.py"]
    for path in paths:
        write(tmp_path, path, "def probe_target(): pass\n")
    # Git accepts the reported pattern and excludes at least one actual file.
    ignored = []
    for path in paths:
        checked = subprocess.run(
            [
                "git",
                "-c",
                "core.excludesFile=/dev/null",
                "check-ignore",
                "--no-index",
                "-q",
                "--",
                path,
            ],
            cwd=tmp_path,
            capture_output=True,
        )
        assert checked.returncode in {0, 1}
        if checked.returncode == 0:
            ignored.append(path)
    assert ignored
    if ignore_name != ".gitignore":
        (tmp_path / ".gitignore").rename(tmp_path / ignore_name)
    code = service(tmp_path)
    result = code.query("code_symbols", query="probe_target")
    assert not result.items and not result.index_complete and result.status == "degraded"
    assert [(note.code, note.path) for note in result.diagnostics] == [
        ("ignore_pattern_unsupported", ignore_name)
    ]
    with pytest.raises(SemanticUnavailable, match="snapshot_budget"):
        code._semantic_snapshot(None)


def test_first_literal_closing_bracket_nested_rules_and_negation_match_git(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    write(tmp_path, ".gitignore", "[][].py\n")
    write(tmp_path, "nested/.gitignore", "!].py\n")
    paths = ["[.py", "].py", "visible.py", "nested/[.py", "nested/].py"]
    expected = set()
    for path in paths:
        write(tmp_path, path, "def probe_target(): pass\n")
        checked = subprocess.run(
            [
                "git",
                "-c",
                "core.excludesFile=/dev/null",
                "check-ignore",
                "--no-index",
                "-q",
                "--",
                path,
            ],
            cwd=tmp_path,
            capture_output=True,
        )
        assert checked.returncode in {0, 1}
        if checked.returncode == 1:
            expected.add(path)
    assert expected == {"visible.py", "nested/].py"}
    code = service(tmp_path)
    result = code.query("code_symbols", query="probe_target")
    assert {item.path for item in result.items} == expected
    assert result.index_complete and not result.diagnostics
    sources, _ = code._semantic_snapshot(None)
    assert set(sources) == expected


def test_git_ignore_byte_wildcards_and_unsupported_named_classes(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for path in ("7.py", "xé.py", "x1.py", "ok.py"):
        write(tmp_path, path, "def result(): pass\n")
    rules = write(tmp_path, ".gitignore", "x?.py\n")
    ignored = subprocess.run(
        ["git", "-C", str(tmp_path), "check-ignore", "xé.py", "x1.py"],
        check=True,
        text=True,
        capture_output=True,
    )
    assert ignored.stdout.splitlines() == ["x1.py"]
    code = service(tmp_path)
    hits = code.query("code_symbols", query="result")
    assert {item.path for item in hits.items} == {"7.py", "xé.py", "ok.py"}
    assert hits.index_complete
    rules.write_text("[[:digit:]].py\nx?.py\n")
    ignored = subprocess.run(
        ["git", "-C", str(tmp_path), "check-ignore", "7.py"],
        check=True,
        capture_output=True,
    )
    assert ignored.stdout == b"7.py\n"
    hits = code.query("code_symbols", query="result")
    assert not hits.index_complete
    assert [(item.code, item.path) for item in hits.diagnostics] == [
        ("ignore_pattern_unsupported", ".gitignore")
    ]
    explicit = code.query("code_symbols", path="7.py", query="result")
    assert [item.path for item in explicit.items] == ["7.py"]


def _seed_legacy_code_cache(path: Path) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE code_files(workspace TEXT,path TEXT,sha256 TEXT,parser TEXT,"
            "query TEXT,payload TEXT,payload_sha256 TEXT,"
            "PRIMARY KEY(workspace,path,sha256,parser,query))"
        )
        db.execute("INSERT INTO code_files VALUES('ws_old','a.py','0','ts','q','{}','1')")
        db.commit()
    return path.read_bytes()


def test_code_index_cache_cold_builds_v2_and_leaves_legacy_untouched(tmp_path):
    from morrow.adapters.local.code_index import code_index_cache_path

    data_root = tmp_path / "data"
    old_path = data_root / "cache" / "code" / "ws_1.sqlite3"
    before_bytes = _seed_legacy_code_cache(old_path)
    before_sha = hashlib.sha256(before_bytes).hexdigest()
    before_entries = sorted(p.name for p in old_path.parent.iterdir())

    repo = tmp_path / "repo"
    write(repo, "app.py", "def hello():\n    return 1\n")
    v2_path = code_index_cache_path(data_root, "ws_1")
    assert v2_path == data_root / "cache" / "code" / "v2" / "ws_1.sqlite3"
    code = service(repo, workspace_id="ws_1", cache_path=v2_path)
    hits = code.query("code_symbols", query="hello")
    assert any(item.symbol == "hello" for item in hits.items)
    assert v2_path.is_file()
    with sqlite3.connect(v2_path) as db:
        cols = {row[1] for row in db.execute("PRAGMA table_info(code_files)")}
        indexes = {
            row[1] for row in db.execute("SELECT type, name FROM sqlite_master WHERE type='index'")
        }
    assert "recency" in cols
    assert "code_files_recency" in indexes
    assert hashlib.sha256(old_path.read_bytes()).hexdigest() == before_sha
    assert sorted(p.name for p in old_path.parent.iterdir()) == sorted([*before_entries, "v2"])
    assert not old_path.with_name(old_path.name + "-wal").exists()
    assert not old_path.with_name(old_path.name + "-shm").exists()

    # Directly pointing CodeIndexCache at a legacy file must not ALTER TABLE or create WAL sidecars.
    direct = service(repo, workspace_id="ws_1", cache_path=old_path)
    direct_hits = direct.query("code_symbols", query="hello")
    assert any(item.symbol == "hello" for item in direct_hits.items)
    assert hashlib.sha256(old_path.read_bytes()).hexdigest() == before_sha
    assert not old_path.with_name(old_path.name + "-wal").exists()
    assert not old_path.with_name(old_path.name + "-shm").exists()
    with sqlite3.connect(old_path) as db:
        assert "recency" not in {row[1] for row in db.execute("PRAGMA table_info(code_files)")}

    # Concurrent cold open/write, invalidation, and size cap work cleanly on v2 cache.
    import threading

    cold_v2_path = code_index_cache_path(data_root, "ws_cold")
    assert not cold_v2_path.exists()
    barrier = threading.Barrier(4)
    errors: list[BaseException] = []

    def worker():
        try:
            barrier.wait()
            local = service(repo, workspace_id="ws_cold", cache_path=cold_v2_path)
            found = local.query("code_symbols", query="hello")
            assert any(item.symbol == "hello" for item in found.items)
        except BaseException as exc:  # pragma: no cover - captured for assertion
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []

    cache = code.cache
    cache.invalidate("app.py")
    with sqlite3.connect(v2_path) as db:
        assert db.execute("SELECT COUNT(*) FROM code_files WHERE path='app.py'").fetchone()[0] == 0
    write(repo, "app.py", "def goodbye():\n    return 2\n")
    updated = code.query("code_symbols", query="goodbye")
    assert any(item.symbol == "goodbye" for item in updated.items)
    cache.invalidate(None)
    with sqlite3.connect(v2_path) as db:
        assert db.execute("SELECT COUNT(*) FROM code_files").fetchone()[0] == 0


def test_code_index_legacy_wal_cache_is_probed_readonly_without_checkpoint(tmp_path):
    wal_legacy = tmp_path / "legacy #wal?.sqlite3"
    wal_file = wal_legacy.with_name(wal_legacy.name + "-wal")
    db = sqlite3.connect(wal_legacy)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA wal_autocheckpoint=0")
    db.execute(
        "CREATE TABLE code_files(workspace TEXT,path TEXT,sha256 TEXT,parser TEXT,"
        "query TEXT,payload TEXT,payload_sha256 TEXT,"
        "PRIMARY KEY(workspace,path,sha256,parser,query))"
    )
    db.execute("INSERT INTO code_files VALUES('ws_old','a.py','0','ts','q','{}','1')")
    db.commit()
    snap_dir = tmp_path / "snap"
    snap_dir.mkdir()
    snap_db = snap_dir / wal_legacy.name
    snap_wal = snap_dir / wal_file.name
    snap_db.write_bytes(wal_legacy.read_bytes())
    snap_wal.write_bytes(wal_file.read_bytes())
    db.close()

    before_db_sha = hashlib.sha256(snap_db.read_bytes()).hexdigest()
    before_wal_sha = hashlib.sha256(snap_wal.read_bytes()).hexdigest()

    repo = tmp_path / "repo"
    write(repo, "app.py", "def hello():\n    return 1\n")
    hits = service(repo, workspace_id="ws_1", cache_path=snap_db).query(
        "code_symbols", query="hello"
    )
    assert any(item.symbol == "hello" for item in hits.items)
    assert hashlib.sha256(snap_db.read_bytes()).hexdigest() == before_db_sha
    assert snap_wal.exists()
    assert hashlib.sha256(snap_wal.read_bytes()).hexdigest() == before_wal_sha


def test_code_index_v2_cache_enforces_size_cap_and_bootstrap_wiring(tmp_path, monkeypatch):
    import morrow.adapters.local.code_index as module
    from fixtures.credentials import MemoryCredentialStore
    from fixtures.testing import FixedIdSource, ScriptedModelProvider
    from morrow.bootstrap import build_application, build_session_application
    from morrow.core.models import ModelRef

    monkeypatch.setattr(module, "MAX_CACHE_BYTES", 32 * 1024)
    project = tmp_path / "project"
    write(project, "app.py", "def bootstrap_fn():\n    return 1\n")
    app = build_application(
        state_root=tmp_path / "state",
        credentials=MemoryCredentialStore(),
        id_source=FixedIdSource(),
    )
    identity = app.workspace_service.confirm(app.workspace_service.resolve(project))
    legacy = app.data_root.root / "cache" / "code" / f"{identity.workspace_id}.sqlite3"
    legacy_bytes = _seed_legacy_code_cache(legacy)
    legacy_sha = hashlib.sha256(legacy_bytes).hexdigest()

    products = build_session_application(
        app,
        identity,
        provider=ScriptedModelProvider(["ok"]),
        model=ModelRef(provider_id="p", model_id="m"),
    )
    try:
        expected_v2 = module.code_index_cache_path(app.data_root.root, identity.workspace_id)
        assert products.code.cache.path == expected_v2
        assert any(
            item.symbol == "bootstrap_fn"
            for item in products.code.query("code_symbols", query="bootstrap_fn").items
        )
        assert expected_v2.is_file()
        assert hashlib.sha256(legacy.read_bytes()).hexdigest() == legacy_sha
        parser = TreeSitterCodeParser()
        with products.code.cache.session() as frame:
            for index in range(100):
                frame.put(parser.parse(f"f{index}.py", b"def work(): pass\n", "python"))
            pages = frame.connection.execute("PRAGMA page_count").fetchone()[0]
            size = frame.connection.execute("PRAGMA page_size").fetchone()[0]
            assert pages * size <= module.MAX_CACHE_BYTES
            assert frame.connection.execute("SELECT COUNT(*) FROM code_files").fetchone()[0] < 100
    finally:
        products.persistence.store_session.close()

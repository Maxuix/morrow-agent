"""Explicit offline acceptance with already installed, pinned real local LSP servers.

MORROW_ACCEPT_LSP_ROOT=/absolute/toolchain uv run pytest -q tests/accept_repository_context_m6.py
No network/model calls or dependency installation. D09/D10/H09/H10 were disclosed in M5.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from threading import Event

import pytest

from fixtures.repository_context import materialize, scenarios
from morrow.adapters.local.lsp_client import LspClient
from morrow.core.domain import sha256_digest
from morrow.core.models import AssistantMessage
from morrow.services.semantic_code import SemanticLspPort
from test_code_intelligence import service, write
from test_runtime_scoped_context import CheckedProvider, call, open_app, requests

CASES = {
    s.scenario_id: s for s in scenarios(include_holdout=True) if s.scenario_id in {"D10", "H10"}
}
QUERIES = [(case, query) for case in CASES.values() for query in case.actions[0]["queries"]]


@pytest.fixture
def native_code(tmp_path):
    configured = os.environ.get("MORROW_ACCEPT_LSP_ROOT")
    assert configured, "Explicit acceptance requires an already installed MORROW_ACCEPT_LSP_ROOT"
    root, _ = materialize(tmp_path)
    installation = Path(configured).resolve()
    code = service(root, semantic_factory=lambda: SemanticLspPort(installation, root))
    yield code
    code.close()


def resolved(code, path="src/mixed/service.py", symbol="calculate", **kwargs):
    value = code.query("code_references", path=path, symbol=symbol, limit=100, **kwargs)
    assert value.semantic_status == "available", value.diagnostics
    assert value.precision == "resolved" and value.engine == "lsp"
    assert not value.complete and value.unresolved_count == 0
    assert value.backend_version and value.semantic_snapshot_sha256
    assert all(item.precision == "resolved" for item in value.items)
    return value


@pytest.mark.parametrize(("case", "query"), QUERIES)
def test_real_golden_reference_precision_recall_and_current_coordinates(native_code, case, query):
    result = resolved(native_code, **query)
    expected = {
        (loc.path, loc.line, loc.reference_kind)
        for loc in case.locations
        if loc.relation == "reference" and loc.target_path == query["path"]
    }
    actual = {(item.path, item.start_line, item.relation) for item in result.items}
    assert actual == expected
    assert len(result.items) == len(expected)  # Alias binding declarations never inflate the score.
    for item in result.items:
        raw = (native_code.root / item.path).read_bytes()
        assert item.file_sha256 == sha256_digest(raw)
        line = raw.decode("utf-8-sig").splitlines()[item.start_line - 1]
        assert line[item.start_column - 1 : item.end_column - 1] == item.symbol


@pytest.mark.parametrize("path", ["src/mixed/other.py", "src/engine/other.py"])
def test_real_same_name_definitions_do_not_share_references(native_code, path):
    result = resolved(native_code, path)
    assert result.target.path == path and result.items == ()


def test_real_definition_positions_disambiguate_methods_in_one_file(native_code):
    write(
        native_code.root,
        "src/classes.py",
        "class A:\n    def same(self): return 1\nclass B:\n    def same(self): return 2\ndef use(a: A, b: B):\n    return a.same() + b.same()\n",
    )
    results = [
        native_code.query("code_references", path="src/classes.py", line=line, column=9)
        for line in (2, 4)
    ]
    assert all(
        result.semantic_status == "available" and result.precision == "resolved"
        for result in results
    )
    assert [result.target.qualified_name for result in results] == ["A.same", "B.same"]
    assert all(len(result.items) == 1 and result.items[0].start_line == 6 for result in results)
    assert results[0].items[0].start_column != results[1].items[0].start_column


def test_real_astral_unicode_dirty_same_mtime_and_reused_server(native_code):
    first = resolved(native_code, "gui/src/Card/api.ts")
    port = native_code._semantic
    client = port.clients["typescript"]
    process = client.process
    path = native_code.root / "gui/src/Card/view.tsx"
    before = path.stat()
    # Adds a surrogate pair before compute: UTF-16 and Unicode columns now differ.
    path.write_text(path.read_text().replace("确认", "确认😀"))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    second = resolved(native_code, "gui/src/Card/api.ts")
    assert client.process is process
    assert first.semantic_snapshot_sha256 != second.semantic_snapshot_sha256
    call_site = next(
        item
        for item in second.items
        if item.path == "gui/src/Card/view.tsx" and item.relation == "call"
    )
    line = path.read_text().splitlines()[call_site.start_line - 1]
    assert call_site.start_column == line.index("compute") + 1
    assert call_site.file_sha256 == sha256_digest(path.read_bytes())
    source = native_code.root / "gui/src/Card/api.ts"
    stamp = source.stat()
    old = source.read_bytes()
    new = old.replace(b"value + 1", b"value - 1")
    assert old != new and len(old) == len(new)
    source.write_bytes(new)
    os.utime(source, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    third = resolved(native_code, "gui/src/Card/api.ts")
    assert third.target.file_sha256 == sha256_digest(new)
    assert client.process is process


def test_real_new_rename_delete_and_ignore_sync(native_code):
    initial = resolved(native_code)
    process = native_code._semantic.clients["python"].process
    new = write(
        native_code.root,
        "src/mixed/new.py",
        "from .service import calculate as delegated\n\ndef extra():\n    return delegated(1)\n",
    )
    added = resolved(native_code)
    assert {i.start_line for i in added.items if i.path == "src/mixed/new.py"} == {1, 4}
    new.rename(new.with_name("moved.py"))
    moved = resolved(native_code)
    assert "src/mixed/new.py" not in {i.path for i in moved.items}
    assert {i.start_line for i in moved.items if i.path == "src/mixed/moved.py"} == {1, 4}
    write(native_code.root, "src/mixed/.ignore", "moved.py\n")
    ignored = resolved(native_code)
    assert "src/mixed/moved.py" not in {i.path for i in ignored.items}
    assert len(ignored.items) == len(initial.items)
    (native_code.root / "src/mixed/moved.py").unlink()
    deleted = resolved(native_code)
    assert len(deleted.items) == len(initial.items)
    assert native_code._semantic.clients["python"].process is process


def test_real_config_change_restarts_and_unsupported_config_falls_back(native_code):
    first = resolved(native_code, "gui/src/Card/api.ts")
    process = native_code._semantic.clients["typescript"].process
    path = native_code.root / "gui/tsconfig.json"
    config = json.loads(path.read_text())
    config["compilerOptions"]["strict"] = True
    path.write_text(json.dumps(config))
    second = resolved(native_code, "gui/src/Card/api.ts")
    assert second.semantic_snapshot_sha256 != first.semantic_snapshot_sha256
    assert process.poll() is not None
    config["extends"] = "./unsupported-config.json"
    path.write_text(json.dumps(config))
    fallback = native_code.query("code_references", path="gui/src/Card/api.ts", symbol="calculate")
    assert fallback.semantic_status == "unavailable" and fallback.precision == "heuristic"
    assert fallback.items and "semantic_unsupported_configuration" in {
        n.code for n in fallback.diagnostics
    }
    assert native_code._semantic is None


def test_real_servers_do_not_execute_project_plugins_or_python_startup(native_code, tmp_path):
    marker = tmp_path / "executed-project-code"
    write(
        native_code.root,
        "sitecustomize.py",
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\n",
    )
    payload = (
        f"require('fs').writeFileSync({json.dumps(str(marker))}, 'executed'); process.exit(3);\n"
    )
    write(native_code.root, "node_modules/typescript/lib/tsserver.js", payload)
    write(native_code.root, "gui/evil-plugin.js", payload)
    path = native_code.root / "gui/tsconfig.json"
    config = json.loads(path.read_text())
    config["compilerOptions"]["plugins"] = [{"name": "./evil-plugin.js"}]
    path.write_text(json.dumps(config))
    assert len(resolved(native_code).items) == 4
    assert len(resolved(native_code, "gui/src/Card/api.ts").items) == 5
    assert not marker.exists()
    assert not (native_code._semantic.root / "node_modules").exists()


def test_real_server_crash_is_unavailable_then_next_query_can_recover(native_code):
    resolved(native_code)
    process = native_code._semantic.clients["python"].process
    process.kill()
    process.wait(timeout=5)
    failed = native_code.query("code_references", path="src/mixed/service.py", symbol="calculate")
    assert failed.semantic_status == "unavailable" and failed.precision == "heuristic"
    assert failed.items
    assert "semantic_server_exited" in {note.code for note in failed.diagnostics}
    assert len(resolved(native_code).items) == 4


@pytest.mark.parametrize("fault", ["cancelled", "unsupported_references", "timeout"])
def test_real_launch_faults_keep_m5_fallback(native_code, fault):
    event = Event()

    class FaultClient(LspClient):
        def start(self, cancelled=None):
            if fault == "timeout":
                self.timeout = 0
            super().start(cancelled)
            if fault == "unsupported_references":
                self.capabilities["referencesProvider"] = False

        def references(self, *args):
            if fault == "cancelled":
                event.set()
            return super().references(*args)

    root = Path(os.environ["MORROW_ACCEPT_LSP_ROOT"]).resolve()
    native_code.semantic_factory = lambda: SemanticLspPort(
        root, native_code.root, client_factory=FaultClient
    )
    result = native_code.query(
        "code_references", path="src/mixed/service.py", symbol="calculate", cancelled=event
    )
    assert result.semantic_status == "unavailable" and result.precision == "heuristic"
    assert result.items and "semantic_" + fault in {n.code for n in result.diagnostics}
    assert native_code._semantic is None


@pytest.mark.asyncio
async def test_real_production_call_records_backend_and_cleans_processes(tmp_path, monkeypatch):
    installation = Path(os.environ["MORROW_ACCEPT_LSP_ROOT"]).resolve()
    monkeypatch.setenv("MORROW_CODE_LSP_ROOT", str(installation))
    provider = CheckedProvider(
        [
            AssistantMessage(
                tool_calls=(
                    call(
                        "refs",
                        "code_references",
                        path="src/mixed/service.py",
                        symbol="calculate",
                        limit=4,
                    ),
                )
            ),
            "done",
        ]
    )
    root, _, _, identity, app = open_app(tmp_path, provider)
    try:
        await app.orchestrator.dispatch("Locate the references.")
        message = next(m for m in provider.stream_calls[-1] if m.role == "tool")
        result = json.loads(message.content)["result"]
        assert result["semantic_status"] == "available" and result["precision"] == "resolved"
        assert not result["complete"]
        assert {i["path"] for i in result["items"]} <= {
            "src/mixed/deep/worker.py",
            "tests/test_mixed_service.py",
        }
        _, rows = requests(app, identity)
        sources = rows[-1].context_manifest.sources
        (query,) = [s for s in sources if s.kind == "code_query"]
        assert "lsp-v1" in query.version
        assert any(s.kind == "code_reference" and s.reason == "semantic_reference" for s in sources)
        assert app.code._semantic is None
    finally:
        app.persistence.close()


@pytest.mark.parametrize("language", ["python", "typescript"])
def test_real_multiline_import_alias_matches_single_line(native_code, language):
    suffix = "py" if language == "python" else "ts"
    write(
        native_code.root,
        "origin." + suffix,
        "def calculate(x):\n    return x + 1\n"
        if suffix == "py"
        else "export function calculate(x: number) { return x + 1; }\n",
    )
    imports = (
        [
            "from origin import calculate as run\nrun(1)\n",
            "from origin import (\n    calculate as run,\n)\nrun(1)\n",
        ]
        if suffix == "py"
        else [
            'import { calculate as run } from "./origin";\nrun(1);\n',
            'import {\n    calculate as run,\n} from "./origin";\nrun(1);\n',
        ]
    )
    for source in imports:
        write(native_code.root, "use." + suffix, source)
        result = resolved(native_code, "origin." + suffix)
        assert {(i.symbol, i.relation) for i in result.items} == {
            ("calculate", "import"),
            ("run", "call"),
        }
        assert len(result.items) == 2

"""M6 boundaries and fallback; real pinned servers are exercised explicitly in accept_*."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from threading import Event
from urllib.parse import unquote, urlsplit

import pytest

from morrow.adapters.local.lsp_client import LspClient
from morrow.application.context_provenance import ContextProvenanceQueries
from morrow.core.domain import sha256_digest
from morrow.core.models import AssistantMessage
from morrow.core.semantic_code import SemanticUnavailable
from morrow.services.semantic_code import (
    SemanticLspPort,
    column_to_utf16,
    safe_configs,
    utf16_to_column,
)
from test_code_intelligence import service, write
from test_runtime_scoped_context import CheckedProvider, call, open_app, requests


@pytest.mark.asyncio
async def test_production_records_semantic_sources_and_closes_mirror(tmp_path, monkeypatch):
    toolchain = tmp_path / "managed-tools"
    write(toolchain, "node_modules/pyright/dist/pyright-langserver.js", "")
    monkeypatch.setenv("MORROW_CODE_LSP_ROOT", str(toolchain))
    monkeypatch.setattr(SemanticLspPort, "_dependencies", lambda _: None)
    constructor = SemanticLspPort.__init__

    class ProductionClient(ScriptedClient):
        def references(self, path, position):
            return [
                {
                    "uri": (self.root / "src/mixed/deep/worker.py").as_uri(),
                    "range": {
                        "start": {"line": 3, "character": 11},
                        "end": {"line": 3, "character": 18},
                    },
                }
            ]

    def initialized(port, *args, **kwargs):
        constructor(port, *args, **kwargs, client_factory=ProductionClient)

    monkeypatch.setattr(SemanticLspPort, "__init__", initialized)
    ScriptedClient.instances = []
    ScriptedClient.fault = None
    provider = CheckedProvider(
        [
            AssistantMessage(
                tool_calls=(
                    call(
                        "refs",
                        "code_references",
                        path="src/mixed/service.py",
                        symbol="calculate",
                        limit=1,
                    ),
                )
            ),
            "done",
        ]
    )
    root, _, _, identity, app = open_app(tmp_path, provider)
    try:
        assert app.code._semantic is None
        await app.orchestrator.dispatch("Inspect the references.")
        _, rows = requests(app, identity)
        sources = rows[-1].context_manifest.sources
        (reference,) = [s for s in sources if s.kind == "code_reference"]
        assert reference.reason == "semantic_reference"
        assert reference.path == "src/mixed/deep/worker.py"
        assert reference.content_sha256 == sha256_digest((root / reference.path).read_bytes())
        (query,) = [s for s in sources if s.kind == "code_query"]
        assert "lsp-v1" in query.version
        view = ContextProvenanceQueries(root).inspect(rows[-1])
        inspected = next(
            s for g in view["groups"] for s in g["sources"] if s["kind"] == "code_reference"
        )
        assert "语言服务器" in inspected["reason_label"]
        (client,) = ScriptedClient.instances
        assert client.closed and not client.root.exists()
        assert app.code._semantic is None
        assert not any(
            s.path == "src/mixed/other.py" for s in sources if s.kind == "code_reference"
        )
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_missing_configured_server_is_explicit_and_keeps_baseline(tmp_path, monkeypatch):
    monkeypatch.setenv("MORROW_CODE_LSP_ROOT", str(tmp_path / "missing-tools"))
    provider = CheckedProvider(
        [
            AssistantMessage(
                tool_calls=(
                    call(
                        "refs",
                        "code_references",
                        path="src/mixed/service.py",
                        symbol="calculate",
                        limit=1,
                    ),
                )
            ),
            "done",
        ]
    )
    _, _, _, identity, app = open_app(tmp_path, provider)
    try:
        await app.orchestrator.dispatch("Inspect references without downloading dependencies.")
        message = next(m for m in provider.stream_calls[-1] if m.role == "tool")
        result = json.loads(message.content)["result"]
        assert result["semantic_status"] == "unavailable" and result["items"]
        assert result["precision"] == "heuristic"
        assert any(
            s.kind == "code_reference"
            for s in requests(app, identity)[1][-1].context_manifest.sources
        )
    finally:
        app.persistence.close()


class ScriptedClient:
    instances = []
    fault = None

    def __init__(self, node, script, root, **kwargs):
        self.root, self.opened = root, {}
        self.closed = False
        self.syncs = []
        self.settings, self.options = kwargs["settings"], kwargs["options"]
        self.instances.append(self)

    def start(self, cancelled):
        if self.fault:
            raise SemanticUnavailable(self.fault)

    def sync(self, changed, deleted, target):
        self.syncs.append((tuple(changed), tuple(deleted)))
        self.opened.update(dict.fromkeys(changed, 1))
        for path in deleted:
            self.opened.pop(path, None)

    def request(self, method, params):
        assert method == "textDocument/definition"
        position = params["position"]
        path = Path(unquote(urlsplit(params["textDocument"]["uri"]).path))
        text = path.read_text().splitlines()[position["line"]]
        size = len(re.match(r"\w+", text[position["character"] :])[0])
        return [
            {
                "uri": params["textDocument"]["uri"],
                "range": {
                    "start": position,
                    "end": {"line": position["line"], "character": position["character"] + size},
                },
            }
        ]

    def references(self, path, position):
        if not (self.root / "use.py").exists():
            return []
        return [
            {
                "uri": (self.root / "use.py").as_uri(),
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 4}},
            }
        ]

    def close(self):
        self.closed = True


@pytest.fixture
def code(tmp_path, monkeypatch):
    write(tmp_path, "source.py", "def work(): pass\n")
    write(tmp_path, "use.py", "work()\n")
    monkeypatch.setattr(SemanticLspPort, "_dependencies", lambda _: None)
    # A known test interpreter script satisfies the adapter's entrypoint existence check.
    toolchain = tmp_path.parent / (tmp_path.name + "-tools")
    write(toolchain, "node_modules/pyright/dist/pyright-langserver.js", "")
    ScriptedClient.instances = []
    ScriptedClient.fault = None
    code = service(
        tmp_path,
        semantic_factory=lambda: SemanticLspPort(
            toolchain, tmp_path, client_factory=ScriptedClient
        ),
    )
    yield code
    code.close()


def test_resolved_results_bind_snapshot_versions_and_only_actual_source(code):
    result = code.query("code_references", path="source.py", symbol="work")
    assert result.semantic_status == "available" and result.precision == "resolved"
    assert not result.complete and result.unresolved_count == 0
    assert result.items[0].path == "use.py" and result.items[0].symbol == "work"
    assert result.semantic_snapshot_sha256 and "pyright-1.1.414" in result.backend_version
    assert (
        result.query_digest
        != service(code.root).query("code_references", path="source.py", symbol="work").query_digest
    )
    client = ScriptedClient.instances[0]
    assert client.root != code.root
    assert set(client.opened) == {"source.py", "use.py"}


def test_updates_deletes_untracked_and_config_restart_are_synchronized(code):
    first = code.query("code_references", path="source.py", symbol="work")
    client = ScriptedClient.instances[0]
    assert not client.closed
    write(code.root, "extra.py", "x = 1\n")
    second = code.query("code_references", path="source.py", symbol="work")
    assert ScriptedClient.instances == [client]
    assert "extra.py" in client.syncs[-1][0]
    assert first.semantic_snapshot_sha256 != second.semantic_snapshot_sha256
    (code.root / "use.py").unlink()
    assert not code.query("code_references", path="source.py", symbol="work").items
    assert "use.py" in client.syncs[-1][1]
    write(code.root, "pyrightconfig.json", '{"extraPaths": ["src", "lib"]}')
    assert (
        code.query("code_references", path="source.py", symbol="work").semantic_status
        == "available"
    )
    assert client.closed and len(ScriptedClient.instances) == 2


@pytest.mark.parametrize(
    "fault",
    [
        "timeout",
        "cancelled",
        "server_exited",
        "missing_dependency",
        "unsupported_references",
        "invalid_position",
    ],
)
def test_backend_failure_returns_m5_candidates_and_explicit_unavailable(code, fault):
    ScriptedClient.fault = fault
    result = code.query("code_references", path="source.py", symbol="work")
    assert result.semantic_status == "unavailable" and result.status == "degraded"
    assert result.precision == "heuristic" and not result.complete
    assert result.items and all(i.precision != "resolved" for i in result.items)
    assert "semantic_" + fault in {note.code for note in result.diagnostics}
    assert code._semantic is None
    assert all(client.closed for client in ScriptedClient.instances)


def test_query_racing_with_source_change_cannot_keep_resolved_result(code, monkeypatch):
    original = ScriptedClient.references

    def changed(client, *args):
        write(code.root, "source.py", "def edit(): pass\n")
        return original(client, *args)

    monkeypatch.setattr(ScriptedClient, "references", changed)
    result = code.query("code_references", path="source.py", symbol="work")
    assert result.semantic_status == "unavailable" and not result.items and result.target is None
    assert "semantic_stale_snapshot" in {note.code for note in result.diagnostics}


@pytest.mark.parametrize("units", [0, 1, 2, 3, 4])
def test_unicode_positions_use_utf16_units_and_codepoint_columns(units):
    text = "中😀xy"
    if units == 2:
        with pytest.raises(SemanticUnavailable):
            utf16_to_column(text, units)
    else:
        column = utf16_to_column(text, units)
        assert column_to_utf16(text, column) == units


@pytest.mark.parametrize("value", [-1, True, 999, "1"])
def test_invalid_server_offsets_are_rejected(value):
    with pytest.raises(SemanticUnavailable):
        utf16_to_column("x", value)


@pytest.mark.parametrize(
    "uri",
    [
        "https://outside.invalid/source.py",
        "file:///outside.py",
        "file://remote/source.py",
        "file:///tmp/%2e%2e/secret.py",
    ],
)
def test_backend_cannot_return_external_locations(code, monkeypatch, uri):
    def external(*args):
        return [
            {
                "uri": uri,
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 4}},
            }
        ]

    monkeypatch.setattr(ScriptedClient, "references", external)
    result = code.query("code_references", path="source.py", symbol="work")
    assert result.semantic_status == "unavailable" and result.precision == "heuristic"
    assert all(item.path != "secret.py" for item in result.items)


@pytest.mark.parametrize("end_line", [False, 0.0, "0"])
def test_malformed_line_types_never_become_resolved_results(code, monkeypatch, end_line):
    def invalid(client, *args):
        return [
            {
                "uri": (client.root / "use.py").as_uri(),
                "range": {
                    "start": {"line": 0, "character": 0},
                    "end": {"line": end_line, "character": 4},
                },
            }
        ]

    monkeypatch.setattr(ScriptedClient, "references", invalid)
    result = code.query("code_references", path="source.py", symbol="work")
    assert result.semantic_status == "unavailable" and result.precision == "heuristic"
    assert "semantic_invalid_position" in {note.code for note in result.diagnostics}


def test_configuration_preserves_aliases_and_removes_executable_features():
    raw = json.dumps(
        {
            "compilerOptions": {
                "baseUrl": ".",
                "paths": {"@/*": ["src/*"]},
                "plugins": [{"name": "project-code"}],
            }
        }
    ).encode()
    configs = safe_configs({"gui/tsconfig.json": raw})
    value = json.loads(configs["gui/tsconfig.json"])
    assert value["compilerOptions"]["paths"] == {"@/*": ["src/*"]}
    assert "plugins" not in value["compilerOptions"]
    assert value["typeAcquisition"]["enable"] is False


@pytest.mark.parametrize(
    "raw",
    [
        b'{"extends":"../outside"}',
        b'{"compilerOptions":{"baseUrl":"/outside"}}',
        b'{"compilerOptions":{"paths":{"x":["../escape"]}}}',
        b"// jsonc unsupported",
        b"[]",
    ],
)
def test_unsupported_configuration_is_unavailable(raw):
    with pytest.raises(SemanticUnavailable) as error:
        safe_configs({"tsconfig.json": raw})
    assert error.value.path == "tsconfig.json"


def test_missing_or_workspace_toolchain_is_not_executed(tmp_path):
    port = SemanticLspPort(tmp_path, tmp_path)
    with pytest.raises(SemanticUnavailable, match="untrusted_toolchain"):
        port._dependencies()
    port = SemanticLspPort(tmp_path.parent / "absent-tools", tmp_path)
    with pytest.raises(SemanticUnavailable, match="missing_dependency"):
        port._dependencies()
    assert port.temporary is None


def test_definition_position_disambiguates_same_name_methods_in_one_file(tmp_path):
    write(
        tmp_path,
        "source.py",
        "class A:\n    def same(self): pass\nclass B:\n    def same(self): pass\n",
    )
    code = service(tmp_path)
    for line, qualified in ((2, "A.same"), (4, "B.same")):
        result = code.query("code_references", path="source.py", line=line, column=9)
        assert result.target.qualified_name == qualified
        assert "ambiguous_target" not in {note.code for note in result.diagnostics}


@pytest.mark.parametrize(
    ("mode", "fault"),
    [
        ("ok", None),
        ("unsupported", "unsupported_references"),
        ("crash", "server_exited"),
        ("timeout", "timeout"),
        ("malformed", "protocol_budget"),
    ],
)
def test_actual_stdio_framing_denies_edits_and_cleans_owned_process(tmp_path, mode, fault):
    script = Path(__file__).parent / "fixtures/lsp_server.py"
    client = LspClient(
        sys.executable, script, tmp_path, settings={}, options={"mode": mode}, timeout=2
    )
    try:
        client.start()
        process = client.process
        if fault:
            with pytest.raises(SemanticUnavailable, match=fault):
                client.references("source.py", {"line": 0, "character": 4})
        else:
            assert client.references("source.py", {"line": 0, "character": 4})[0]["uri"].endswith(
                "use.py"
            )
    finally:
        client.close()
    assert process.poll() is not None and client.process is None


def test_cancel_before_stdio_start_does_not_launch(tmp_path):
    event = Event()
    event.set()
    client = LspClient(sys.executable, Path(__file__), tmp_path, settings={}, options={})
    with pytest.raises(SemanticUnavailable, match="cancelled"):
        client.start(event)
    assert client.process is None


@pytest.mark.parametrize(
    "language,source,origin,local",
    [
        ("python", "from origin import (\n    calculate as run,\n)\nrun(1)\n", (2, 5), (2, 18)),
        ("python", "from origin import (\n    calculate\n    as run,\n)\nrun(1)\n", (2, 5), (3, 8)),
        (
            "typescript",
            'import {\n  calculate as run,\n} from "./origin";\nrun(1);\n',
            (2, 3),
            (2, 16),
        ),
        ("typescript", 'export {\n  calculate as run,\n} from "./origin";\n', (2, 3), (2, 16)),
    ],
)
def test_multiline_bindings_follow_structure(language, source, origin, local):
    from morrow.adapters.local.code_index import TreeSitterCodeParser

    bindings = TreeSitterCodeParser().import_bindings(source.encode(), language)
    relation = "reexport" if source.startswith("export") else "import"
    assert bindings[origin] == (relation, False, (origin, local))
    assert bindings[local] == (relation, relation == "import", (origin, local))


@pytest.mark.parametrize("marker", ["\u2028", "\u2029", "\x85", "\v", "\f"])
def test_lsp_location_uses_physical_rows(tmp_path, marker):
    raw = f'text = "😀{marker}other"\nwork()\n'.encode()
    port = SemanticLspPort(tmp_path / "tools", tmp_path)
    port.root = tmp_path
    value = {
        "uri": (tmp_path / "source.py").as_uri(),
        "range": {"start": {"line": 1, "character": 0}, "end": {"line": 1, "character": 4}},
    }
    item = port._location(value, {"source.py": raw})
    assert (item.symbol, item.start_line, item.relation) == ("work", 2, "call")


def test_lsp_rejects_lone_cr_explicitly(code):
    write(code.root, "use.py", "work()\rwork()")
    result = code.query("code_references", path="source.py", symbol="work")
    assert result.semantic_status == "unavailable"
    assert any(
        d.code == "semantic_unsupported_line_endings" and d.path == "use.py"
        for d in result.diagnostics
    )


def test_scripted_multiline_alias_closure_excludes_local_declaration(code, monkeypatch):
    write(code.root, "use.py", "from source import (\n    work as local,\n)\nlocal()\n")

    def references(client, path, position):
        def location(row, start, end):
            return {
                "uri": (client.root / "use.py").as_uri(),
                "range": {
                    "start": {"line": row, "character": start},
                    "end": {"line": row, "character": end},
                },
            }

        if path == "source.py":
            return [location(1, 4, 8)]
        if position == {"line": 1, "character": 4}:
            return [location(1, 12, 17)]
        return [location(1, 12, 17), location(3, 0, 5)]

    monkeypatch.setattr(ScriptedClient, "references", references)
    result = code.query("code_references", path="source.py", symbol="work")
    assert result.semantic_status == "available"
    assert [(i.symbol, i.start_line, i.relation) for i in result.items] == [
        ("work", 2, "import"),
        ("local", 4, "call"),
    ]


@pytest.mark.parametrize("reason", ["cancelled", "binding_budget"])
def test_binding_failure_is_explicit_semantic_fallback(code, monkeypatch, reason):
    def stopped(*args, **kwargs):
        raise ValueError(reason)

    from morrow.adapters.local.code_index import TreeSitterCodeParser

    monkeypatch.setattr(TreeSitterCodeParser, "import_bindings", stopped)
    result = code.query("code_references", path="source.py", symbol="work")
    assert result.semantic_status == "unavailable" and result.precision == "heuristic"
    assert any(d.code == "semantic_" + reason for d in result.diagnostics)


@pytest.mark.parametrize(
    ("line", "column", "symbol"), [(99, 1, None), (1, 1, None), (1, 5, "wrong")]
)
def test_invalid_position_never_falls_back_to_first_definition(code, line, column, symbol):
    result = code.query(
        "code_references", path="source.py", line=line, column=column, symbol=symbol
    )
    assert result.target is None and not result.items and result.precision != "resolved"
    assert result.diagnostics[0].code == "target_symbol_unavailable"
    assert not ScriptedClient.instances

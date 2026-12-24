"""A single optional LSP backend over a bounded, executable-free source mirror."""

from __future__ import annotations

import json
import re
import shutil
import tempfile
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit

from morrow.adapters.local.code_index import TreeSitterCodeParser
from morrow.adapters.local.lsp_client import LspClient
from morrow.core.code_intelligence import CODE_SUFFIXES, CodeLocation
from morrow.core.domain import canonical_json_bytes, redact_workflow_text, sha256_digest
from morrow.core.project_context import instruction_path
from morrow.core.semantic_code import SemanticReferences, SemanticUnavailable
from morrow.core.source_coordinates import has_lone_cr, source_lines

VERSIONS = {"pyright": "1.1.414", "typescript-language-server": "5.1.3", "typescript": "5.9.3"}
BACKEND_VERSION = "lsp-v1/bindings-v2/pyright-1.1.414/tls-5.1.3/ts-5.9.3"


def utf16_to_column(text, units):
    if isinstance(units, bool) or not isinstance(units, int) or units < 0:
        raise SemanticUnavailable("invalid_position")
    encoded = text.encode("utf-16-le")
    if units * 2 > len(encoded):
        raise SemanticUnavailable("invalid_position")
    try:
        return len(encoded[: units * 2].decode("utf-16-le")) + 1
    except UnicodeError as exc:
        raise SemanticUnavailable("invalid_position") from exc


def column_to_utf16(text, column):
    if not 1 <= column <= len(text) + 1:
        raise SemanticUnavailable("invalid_position")
    return len(text[: column - 1].encode("utf-16-le")) // 2


def _relative(value):
    if value == ".":
        return value
    try:
        return instruction_path(value)
    except (ValueError, TypeError) as exc:
        raise SemanticUnavailable("unsupported_configuration") from exc


def safe_configs(configs):
    """Preserve supported aliases as data; never load plugins, extends, or project commands."""
    result = {}
    pyright = {
        "include": ["."],
        "extraPaths": ["src"],
        "exclude": ["**/node_modules", "**/.git"],
        "typeCheckingMode": "off",
        "pythonVersion": "3.12",
    }
    for path, raw in configs.items():
        try:
            try:
                value = json.loads(raw)
            except (ValueError, UnicodeError) as exc:
                raise SemanticUnavailable("unsupported_configuration") from exc
            if not isinstance(value, dict) or any(
                key in value for key in ("extends", "references")
            ):
                raise SemanticUnavailable("unsupported_configuration")
            if Path(path).name == "pyrightconfig.json":
                if path != "pyrightconfig.json" or any(
                    key in value
                    for key in (
                        "executionEnvironments",
                        "venv",
                        "venvPath",
                        "stubPath",
                        "typeshedPath",
                    )
                ):
                    raise SemanticUnavailable("unsupported_configuration")
                paths = value.get("extraPaths", [])
                if not isinstance(paths, list) or len(paths) > 32:
                    raise SemanticUnavailable("unsupported_configuration")
                pyright["extraPaths"] = [_relative(item) for item in paths]
            else:
                options = value.get("compilerOptions", {})
                if not isinstance(options, dict):
                    raise SemanticUnavailable("unsupported_configuration")
                safe = {
                    key: options[key]
                    for key in (
                        "target",
                        "module",
                        "moduleResolution",
                        "jsx",
                        "allowJs",
                        "checkJs",
                        "strict",
                        "esModuleInterop",
                        "resolveJsonModule",
                        "allowImportingTsExtensions",
                        "noEmit",
                    )
                    if key in options
                }
                for key, item in safe.items():
                    if key in {"target", "module", "moduleResolution", "jsx"}:
                        if not isinstance(item, str) or len(item) > 128:
                            raise SemanticUnavailable("unsupported_configuration")
                    elif not isinstance(item, bool):
                        raise SemanticUnavailable("unsupported_configuration")
                if "baseUrl" in options:
                    safe["baseUrl"] = _relative(options["baseUrl"])
                mappings = options.get("paths", {})
                if not isinstance(mappings, dict) or len(mappings) > 100:
                    raise SemanticUnavailable("unsupported_configuration")
                for targets in mappings.values():
                    if not isinstance(targets, list) or not 1 <= len(targets) <= 32:
                        raise SemanticUnavailable("unsupported_configuration")
                    for target in targets:
                        _relative(target)
                if mappings:
                    safe["paths"] = mappings
                safe["allowJs"] = True
                result[path] = canonical_json_bytes(
                    {
                        "compilerOptions": safe,
                        "include": ["**/*.ts", "**/*.tsx", "**/*.js", "**/*.jsx"],
                        "typeAcquisition": {"enable": False},
                    }
                )
        except SemanticUnavailable as error:
            raise SemanticUnavailable(error.code, path=path) from error
    result["pyrightconfig.json"] = canonical_json_bytes(pyright)
    if not any(Path(path).name in {"tsconfig.json", "jsconfig.json"} for path in result):
        result["tsconfig.json"] = canonical_json_bytes(
            {
                "compilerOptions": {"allowJs": True, "jsx": "preserve", "noEmit": True},
                "typeAcquisition": {"enable": False},
            }
        )
    return result


class SemanticLspPort:
    def __init__(self, toolchain_root, workspace_root, *, node=None, client_factory=LspClient):
        self.workspace_root = workspace_root.resolve()
        self.toolchain = Path(toolchain_root).resolve()
        self.node = Path(node or shutil.which("node") or "/nonexistent").resolve()
        self.factory = client_factory
        self.temporary = None
        self.root = None
        self.clients = {}
        self.sources, self.configs = {}, {}
        self.binding_parser = TreeSitterCodeParser()
        self.location_sources = {}
        self.bindings = {}

    def _dependencies(self):
        if self.toolchain.is_relative_to(self.workspace_root) or self.node.is_relative_to(
            self.workspace_root
        ):
            raise SemanticUnavailable("untrusted_toolchain")
        if not self.node.is_file():
            raise SemanticUnavailable("missing_dependency")
        for name, version in VERSIONS.items():
            directory = self.toolchain / "node_modules" / name
            if not directory.resolve().is_relative_to(self.toolchain):
                raise SemanticUnavailable("untrusted_toolchain")
            try:
                package = json.loads((directory / "package.json").read_bytes())
                if package.get("version") != version:
                    raise SemanticUnavailable("dependency_version")
            except (OSError, ValueError, AttributeError) as exc:
                raise SemanticUnavailable("missing_dependency") from exc

    def _client(self, language):
        key = "python" if language == "python" else "typescript"
        if key not in self.clients:
            if key == "python":
                script = self.toolchain / "node_modules/pyright/dist/pyright-langserver.js"
                settings = {
                    "python": {
                        "pythonPath": "/nonexistent/morrow-no-interpreter",
                        "analysis": {
                            "autoSearchPaths": False,
                            "extraPaths": [str(self.root / "src")],
                            "diagnosticMode": "openFilesOnly",
                            "typeCheckingMode": "off",
                        },
                    }
                }
                options = {}
            else:
                script = self.toolchain / "node_modules/typescript-language-server/lib/cli.mjs"
                settings = {}
                options = {
                    "disableAutomaticTypingAcquisition": True,
                    "tsserver": {
                        "path": str(self.toolchain / "node_modules/typescript/lib/tsserver.js")
                    },
                    "plugins": [],
                }
            if not script.is_file() or not script.resolve().is_relative_to(self.toolchain):
                raise SemanticUnavailable("missing_dependency")
            self.clients[key] = self.factory(
                self.node, script, self.root, settings=settings, options=options
            )
        return self.clients[key]

    def references(self, sources, configs, target, *, cancelled=None):
        deadline = time.monotonic() + 30
        self.location_sources = {}
        self.bindings = {}
        self._dependencies()
        if target.path not in sources:
            raise SemanticUnavailable("target_unavailable")
        if len(sources) > 5000 or sum(map(len, sources.values())) > 32 * 1024 * 1024:
            raise SemanticUnavailable("snapshot_budget")
        for path, raw in sources.items():
            if has_lone_cr(raw):
                raise SemanticUnavailable("unsupported_line_endings", path=path)
        transformed = safe_configs(configs)
        if self.temporary is None:
            self.temporary = tempfile.TemporaryDirectory(prefix="morrow-code-lsp-")
            self.root = Path(self.temporary.name).resolve()
        if self.configs != transformed:
            for client in self.clients.values():
                client.close()
            self.clients.clear()
        changed = [path for path, raw in sources.items() if raw != self.sources.get(path)]
        deleted = [path for path in self.sources if path not in sources]
        for path in (*deleted, *(path for path in self.configs if path not in transformed)):
            (self.root / path).unlink(missing_ok=True)
        config_changes = (
            (path, raw) for path, raw in transformed.items() if raw != self.configs.get(path)
        )
        for path, raw in (*((path, sources[path]) for path in changed), *config_changes):
            _relative(path)
            destination = self.root / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(raw.removeprefix(b"\xef\xbb\xbf"))
        self.sources, self.configs = dict(sources), transformed
        client = self._client(target.language)
        try:
            client.start(cancelled)

            def family(path):
                return path.endswith(".py") == (target.language == "python")

            synchronized = changed if client.opened else sources
            client.sync([p for p in synchronized if family(p)], deleted, target.path)
            text = source_lines(sources[target.path].decode("utf-8-sig"))
            position = {
                "line": target.start_line - 1,
                "character": column_to_utf16(text[target.start_line - 1], target.start_column),
            }
            target_identity = (target.path, target.start_line, target.start_column)
            definition = client.request(
                "textDocument/definition",
                {"textDocument": {"uri": (self.root / target.path).as_uri()}, "position": position},
            )
            definitions = (
                [self._location(value, sources, cancelled) for value in definition]
                if isinstance(definition, list)
                else []
            )
            if not any(
                (item.path, item.start_line, item.start_column) == target_identity
                and item.symbol == target.symbol
                for item in definitions
            ):
                raise SemanticUnavailable("target_unresolved")
            pending, visited, values = [(target.path, position)], set(), {}
            while pending:
                path, current_position = pending.pop(0)
                identity = (path, current_position["line"], current_position["character"])
                if identity in visited:
                    continue
                if len(visited) >= 64:
                    raise SemanticUnavailable("alias_budget")
                visited.add(identity)
                for location in client.references(path, current_position):
                    if cancelled is not None and cancelled.is_set():
                        raise SemanticUnavailable("cancelled")
                    if time.monotonic() > deadline:
                        raise SemanticUnavailable("timeout")
                    item = self._location(location, sources, cancelled)
                    key = (item.path, item.start_line, item.start_column)
                    if key == target_identity:
                        continue
                    binding = self._bindings(item.path, sources, cancelled).get(
                        (item.start_line, item.start_column)
                    )
                    if binding is None or not binding[1]:
                        values.setdefault(key, item)
                    if binding is not None:
                        for row, column in binding[2]:
                            line = source_lines(sources[item.path].decode("utf-8-sig"))[row - 1]
                            pending.append(
                                (
                                    item.path,
                                    {"line": row - 1, "character": column_to_utf16(line, column)},
                                )
                            )
                    if len(values) > 10_000 or len(pending) > 1024:
                        raise SemanticUnavailable("reference_budget")
            items = tuple(value for _, value in sorted(values.items()))
            digest = sha256_digest(
                canonical_json_bytes(
                    {
                        "files": {p: sha256_digest(raw) for p, raw in sorted(sources.items())},
                        "configuration": {
                            p: sha256_digest(raw) for p, raw in sorted(transformed.items())
                        },
                        "backend": BACKEND_VERSION,
                    }
                )
            )
            return SemanticReferences(items, BACKEND_VERSION, digest, len(items))
        except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
            self.close()
            raise SemanticUnavailable("invalid_response") from exc
        except SemanticUnavailable:
            self.close()
            raise

    def _bindings(self, path, sources, cancelled=None):
        if path not in self.bindings:
            try:
                self.bindings[path] = self.binding_parser.import_bindings(
                    sources[path], CODE_SUFFIXES[Path(path).suffix], cancelled=cancelled
                )
            except (ImportError, AttributeError, ValueError, RuntimeError, OSError) as error:
                reason = (
                    str(error)
                    if isinstance(error, ValueError)
                    and str(error) in {"cancelled", "binding_budget"}
                    else "binding_structure_unavailable"
                )
                raise SemanticUnavailable(reason) from error
        return self.bindings[path]

    def _location(self, value, sources, cancelled=None):
        uri = urlsplit(value["uri"])
        if uri.scheme != "file" or uri.netloc or uri.query or uri.fragment:
            raise SemanticUnavailable("outside_workspace")
        absolute = Path(unquote(uri.path))
        try:
            path = absolute.relative_to(self.root).as_posix()
            _relative(path)
        except ValueError as exc:
            raise SemanticUnavailable("outside_workspace") from exc
        if path not in sources:
            raise SemanticUnavailable("outside_workspace")
        start, end = value["range"]["start"], value["range"]["end"]
        row = start["line"]
        if (
            isinstance(row, bool)
            or not isinstance(row, int)
            or row < 0
            or type(end["line"]) is not int
            or end["line"] != row
        ):
            raise SemanticUnavailable("invalid_position")
        if path not in self.location_sources:
            self.location_sources[path] = (
                sha256_digest(sources[path]),
                source_lines(sources[path].decode("utf-8-sig")),
            )
        digest, lines = self.location_sources[path]
        line = lines[row]
        column, finish = (
            utf16_to_column(line, start["character"]),
            utf16_to_column(line, end["character"]),
        )
        if finish <= column or finish - column > 256:
            raise SemanticUnavailable("invalid_position")
        symbol = line[column - 1 : finish - 1]
        snippet = redact_workflow_text(line[:512])[0]
        binding = self._bindings(path, sources, cancelled).get((row + 1, column))
        relation = (
            binding[0]
            if binding is not None
            else "call"
            if re.match(r"\s*\(", line[finish - 1 :])
            else "read"
        )
        return CodeLocation(
            path=path,
            file_sha256=digest,
            language=CODE_SUFFIXES[Path(path).suffix],
            symbol=symbol,
            qualified_name=symbol,
            kind="identifier",
            relation=relation,
            start_line=row + 1,
            end_line=row + 1,
            start_column=column,
            end_column=finish,
            snippet=snippet,
            snippet_start_line=row + 1,
            snippet_end_line=row + 1,
            snippet_sha256=sha256_digest(snippet.encode()),
            snippet_truncated=len(line) > 512,
            extent="line_prefix",
            engine="lsp",
            precision="resolved",
            reason="semantic_reference",
        )

    def close(self):
        for client in self.clients.values():
            client.close()
        self.clients.clear()
        if self.temporary is not None:
            self.temporary.cleanup()
        self.temporary, self.root = None, None
        self.sources, self.configs = {}, {}
        self.location_sources = {}
        self.bindings = {}

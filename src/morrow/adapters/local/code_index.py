"""Lazy Tree-sitter extraction and a disposable cache outside the operational store."""

from __future__ import annotations

import hashlib
import importlib
import importlib.machinery
import importlib.util
import re
import sqlite3
import sys
import sysconfig
import warnings
from contextlib import contextmanager
from importlib.metadata import Distribution
from pathlib import Path
from threading import RLock

from morrow.core.code_intelligence import (
    CODE_QUERY_VERSION,
    PARSER_VERSIONS,
    CodeEdge,
    CodeFileIndex,
    CodeImport,
    CodeLocation,
)
from morrow.core.domain import canonical_json_bytes, redact_workflow_text, sha256_digest
from morrow.core.source_coordinates import source_lines

MAX_NODES = 50_000
MAX_SYMBOLS = 512
MAX_EDGES = 2048
MAX_IMPORTS = 512
MAX_CACHE_ROW_BYTES = 2 * 1024 * 1024
MAX_CACHE_BYTES = 64 * 1024 * 1024
_IMPORT_LOCK = RLock()
# Extraction semantics are independent of grammar and public query wire versions.
EXTRACTION_VERSION = "extract-v2"
CACHE_SCHEMA_VERSION = "v2"


def code_index_cache_path(data_root: Path, workspace_id: str) -> Path:
    return data_root / "cache" / "code" / CACHE_SCHEMA_VERSION / f"{workspace_id}.sqlite3"


def _installed_module(name, expected_version):
    """Load pinned dependencies from the interpreter environment, never a project shadow."""
    with _IMPORT_LOCK:
        paths = tuple(dict.fromkeys(sysconfig.get_path(key) for key in ("purelib", "platlib")))
        normalized = name.replace("_", "-")
        distribution = next(
            (
                item
                for item in Distribution.discover(path=paths)
                if item.metadata["Name"].lower().replace("_", "-") == normalized
                and item.version == expected_version
            ),
            None,
        )
        if distribution is None:
            raise ImportError("pinned parser distribution unavailable")
        spec = importlib.machinery.PathFinder.find_spec(name, [str(distribution.locate_file(""))])
        if spec is None or spec.loader is None or spec.origin is None:
            raise ImportError("parser package unavailable")
        if name in sys.modules:
            module = sys.modules[name]
            if getattr(module, "__file__", None) != spec.origin:
                raise ImportError("parser module provenance differs")
            return module
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(name, None)
            raise
        return module


class _BoundedItems(list):
    """Omissions count rejected items; node-budget omissions are a lower bound."""

    def __init__(self, limit):
        super().__init__()
        self.limit = limit
        self.omitted = 0

    def append(self, value):
        if len(self) < self.limit:
            super().append(value)
        else:
            self.omitted += 1


class _CacheFrame:
    def __init__(self, connection, workspace):
        self.connection, self.workspace = connection, workspace
        self.recency = (
            connection.execute("SELECT COALESCE(MAX(recency),0) FROM code_files").fetchone()[0]
            if connection
            else 0
        )

    def get(self, path, digest, parser):
        if self.connection is None:
            return None
        try:
            row = self.connection.execute(
                "SELECT payload,payload_sha256 FROM code_files WHERE workspace=? AND path=? AND sha256=? AND parser=? AND query=? AND length(payload)<=?",
                (
                    self.workspace,
                    path,
                    digest,
                    parser,
                    CODE_QUERY_VERSION + "/" + EXTRACTION_VERSION,
                    MAX_CACHE_ROW_BYTES,
                ),
            ).fetchone()
            if (
                row is None
                or not isinstance(row[0], str)
                or not isinstance(row[1], str)
                or sha256_digest(row[0].encode()) != row[1]
            ):
                return None
            value = CodeFileIndex.model_validate_json(row[0])
            if (value.path, value.file_sha256, value.parser_version, value.query_version) != (
                path,
                digest,
                parser,
                CODE_QUERY_VERSION,
            ):
                return None
            self.recency += 1
            self.connection.execute(
                "UPDATE code_files SET recency=? WHERE workspace=? AND path=?",
                (self.recency, self.workspace, path),
            )
            return value
        except (sqlite3.Error, ValueError, TypeError):
            return None

    def put(self, value):
        if self.connection is None:
            return
        raw = canonical_json_bytes(value.model_dump(mode="json"))
        if len(raw) > MAX_CACHE_ROW_BYTES:
            return
        try:
            # Measure actual allocation after replacement, allowing freelist and
            # old-row reuse. Roll back the entire replacement if it cannot fit.
            self.connection.execute("SAVEPOINT cache_put")
            self.connection.execute(
                "DELETE FROM code_files WHERE workspace=? AND path=?", (self.workspace, value.path)
            )
            self.recency += 1
            values = (
                self.workspace,
                value.path,
                value.file_sha256,
                value.parser_version,
                CODE_QUERY_VERSION + "/" + EXTRACTION_VERSION,
                raw.decode(),
                sha256_digest(raw),
                self.recency,
            )
            for _ in range(2048):
                self.connection.execute("SAVEPOINT cache_candidate")
                self.connection.execute(
                    "INSERT INTO code_files(workspace,path,sha256,parser,query,payload,payload_sha256,recency) VALUES(?,?,?,?,?,?,?,?)",
                    values,
                )
                pages = self.connection.execute("PRAGMA page_count").fetchone()[0]
                page_size = self.connection.execute("PRAGMA page_size").fetchone()[0]
                if pages * page_size <= MAX_CACHE_BYTES:
                    self.connection.execute("RELEASE cache_candidate")
                    break
                self.connection.execute("ROLLBACK TO cache_candidate")
                self.connection.execute("RELEASE cache_candidate")
                victims = self.connection.execute(
                    "SELECT rowid FROM code_files WHERE workspace=? ORDER BY recency,rowid LIMIT 1",
                    (self.workspace,),
                ).fetchall()
                if not victims:
                    self.connection.execute("ROLLBACK TO cache_put")
                    break
                self.connection.executemany("DELETE FROM code_files WHERE rowid=?", victims)
            else:
                self.connection.execute("ROLLBACK TO cache_put")
            self.connection.execute("RELEASE cache_put")
        except sqlite3.Error:
            try:
                self.connection.execute("ROLLBACK TO cache_put")
                self.connection.execute("RELEASE cache_put")
            except sqlite3.Error:
                pass


class CodeIndexCache:
    """Each query owns one short-lived connection; cache loss never blocks source reads."""

    def __init__(self, path: Path | None, workspace: str):
        self.path, self.workspace = path, workspace

    @contextmanager
    def session(self):
        connection = None
        if self.path is not None:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                if self.path.is_symlink() or (
                    self.path.exists() and self.path.stat().st_size > MAX_CACHE_BYTES
                ):
                    raise OSError("cache unavailable")
                if self.path.exists():
                    # Probe read-only before PRAGMA journal_mode=WAL so legacy
                    # main DB and -wal files are never checkpointed or rewritten.
                    probe = sqlite3.connect(
                        f"{self.path.resolve().as_uri()}?mode=ro",
                        uri=True,
                        timeout=0.1,
                    )
                    try:
                        has_table = probe.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='code_files'"
                        ).fetchone()
                        if has_table and "recency" not in {
                            row[1] for row in probe.execute("PRAGMA table_info(code_files)")
                        }:
                            raise sqlite3.OperationalError("unsupported code index cache schema")
                    finally:
                        probe.close()
                connection = sqlite3.connect(self.path, timeout=0.1)
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("PRAGMA synchronous=NORMAL")
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS code_files(workspace TEXT,path TEXT,sha256 TEXT,parser TEXT,query TEXT,payload TEXT,payload_sha256 TEXT,recency INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(workspace,path,sha256,parser,query))"
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS code_files_recency ON code_files(workspace,recency)"
                )
                # Budget covers allocated database pages. WAL is transient
                # transaction overhead, checkpointed by SQLite independently.
                connection.execute("BEGIN")
            except (OSError, sqlite3.Error):
                if connection is not None:
                    connection.close()
                connection = None
        try:
            yield _CacheFrame(connection, self.workspace)
        finally:
            if connection is not None:
                try:
                    connection.commit()
                except sqlite3.Error:
                    pass
                connection.close()

    def invalidate(self, path=None):
        with self.session() as frame:
            if frame.connection is not None:
                try:
                    if path is None:
                        frame.connection.execute(
                            "DELETE FROM code_files WHERE workspace=?", (self.workspace,)
                        )
                    else:
                        frame.connection.execute(
                            "DELETE FROM code_files WHERE workspace=? AND path=?",
                            (self.workspace, path),
                        )
                except sqlite3.Error:
                    pass


class TreeSitterCodeParser:
    def __init__(self):
        self.parsers = {}

    def _parser(self, language):
        if language not in self.parsers:
            package = "typescript" if language == "tsx" else language
            api = _installed_module("tree_sitter", "0.25.2")
            module = _installed_module(
                "tree_sitter_" + package, "0.23.2" if package == "typescript" else "0.25.0"
            )
            factory = (
                module.language_tsx
                if language == "tsx"
                else module.language_typescript
                if language == "typescript"
                else module.language
            )
            parser = api.Parser(api.Language(factory()))
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                parser.timeout_micros = 100_000
            self.parsers[language] = parser
        return self.parsers[language]

    def available(self, language):
        try:
            self._parser(language)
            return True
        except (ImportError, AttributeError, ValueError, RuntimeError, OSError):
            return False

    def parse(self, path, raw, language):
        digest = hashlib.sha256(raw).hexdigest()
        source = raw.removeprefix(b"\xef\xbb\xbf")
        try:
            parser = self._parser(language)
            tree = parser.parse(source)
            if tree is None:
                parser.reset()
                return self._lexical(path, source, digest, language, "parse_budget")
            root = tree.root_node
        except (ImportError, AttributeError, ValueError, RuntimeError, OSError):
            return self._lexical(path, source, digest, language, "parser_unavailable")
        if root.has_error:
            return self._lexical(path, source, digest, language, "parse_error")
        lines = source_lines(source, keepends=True) or [b""]
        symbols, edges, imports = (
            _BoundedItems(MAX_SYMBOLS),
            _BoundedItems(MAX_EDGES),
            _BoundedItems(MAX_IMPORTS),
        )
        declaration_names = set()
        nodes, stack = [], [root]
        while stack and len(nodes) < MAX_NODES:
            node = stack.pop()
            nodes.append(node)
            if node.type not in {"string", "string_literal", "comment", "template_string"}:
                stack.extend(reversed(node.named_children))
        omitted = len(stack)

        def text(node):
            return (
                source[node.start_byte : node.end_byte].decode("utf-8") if node is not None else ""
            )

        def safe(value, limit):
            return redact_workflow_text(value[:limit])[0]

        def location(node, name, kind, relation="definition", body=None, signature_start=None):
            start = name.start_point
            end = node.end_point
            end_row = end.row if end.column or end.row == start.row else end.row - 1
            end_col = end.column if end_row == end.row else len(lines[end_row].rstrip(b"\r\n"))
            column = len(lines[start.row][: start.column].decode("utf-8")) + 1
            end_column = len(lines[end_row][:end_col].decode("utf-8")) + 1
            if relation == "definition":
                offset = signature_start if signature_start is not None else node.start_byte
                snippet_raw = (
                    source[offset : (body.start_byte if body is not None else node.end_byte)]
                    .decode("utf-8")
                    .strip()
                )
                snippet_row = node.start_point.row
                extent = "signature"
            else:
                snippet_raw = lines[start.row].decode("utf-8").rstrip("\r\n")
                snippet_row, extent = start.row, "line_prefix"
            snippet = safe(snippet_raw, 512)
            symbol = safe(text(name), 256) or "<anonymous>"
            names = [symbol]
            parent = node.parent
            while parent is not None:
                if parent.type in {
                    "function_definition",
                    "class_definition",
                    "class_declaration",
                    "function_declaration",
                    "method_definition",
                }:
                    ancestor = parent.child_by_field_name("name")
                    if ancestor is not None:
                        names.insert(0, safe(text(ancestor), 256))
                parent = parent.parent
            return CodeLocation(
                path=path,
                file_sha256=digest,
                language=language,
                symbol=symbol,
                qualified_name=".".join(names)[-512:],
                kind=kind,
                relation=relation,
                start_line=start.row + 1,
                end_line=end_row + 1,
                start_column=column,
                end_column=end_column,
                snippet=snippet,
                snippet_start_line=snippet_row + 1,
                snippet_end_line=snippet_row + 1 + snippet.count("\n"),
                snippet_sha256=sha256_digest(snippet.encode()),
                snippet_truncated=len(snippet_raw) > 512,
                extent=extent,
                engine="tree_sitter",
                precision="syntactic" if relation == "definition" else "heuristic",
            )

        definitions = {
            "function_definition": "function",
            "function_declaration": "function",
            "generator_function_declaration": "function",
            "class_definition": "class",
            "class_declaration": "class",
            "method_definition": "method",
            "interface_declaration": "interface",
            "type_alias_declaration": "type",
            "enum_declaration": "enum",
        }
        import_ranges = []
        for node in nodes:
            kind = definitions.get(node.type)
            name = node.child_by_field_name("name")
            body = node.child_by_field_name("body")
            if (
                node.type == "variable_declarator"
                and name is not None
                and name.type == "identifier"
            ):
                value = node.child_by_field_name("value")
                kind = (
                    "function"
                    if value is not None
                    and value.type
                    in {"arrow_function", "function_expression", "generator_function"}
                    else "variable"
                )
                body = (
                    value.child_by_field_name("body")
                    if value is not None and kind == "function"
                    else value
                )
            if node.type == "assignment":
                name = node.child_by_field_name("left")
                if name is not None and name.type == "identifier":
                    kind, body = "variable", node.child_by_field_name("right")
            if kind and name is not None:
                if kind == "function" and node.type == "function_definition":
                    parent = node.parent
                    while parent is not None and parent.type not in {
                        "function_definition",
                        "class_definition",
                        "module",
                    }:
                        parent = parent.parent
                    if parent is not None and parent.type == "class_definition":
                        kind = "method"
                declaration_names.add(name.start_byte)
                if kind in {"function", "method"} and text(name).startswith("test_"):
                    kind = "test"
                symbols.append(location(node, name, kind, body=body))
            if node.type in {"call", "call_expression"}:
                function = node.child_by_field_name("function")
                if text(function) in {"test", "it", "test.only", "it.only", "test.skip", "it.skip"}:
                    symbols.append(
                        location(node, function, "test", relation="read").model_copy(
                            update={"relation": "definition"}
                        )
                    )
            if node.type in {"import_from_statement", "import_statement", "export_statement"}:
                module_node = (
                    node.child_by_field_name("module_name")
                    if language == "python"
                    else node.child_by_field_name("source")
                )
                if language != "python" and module_node is None:
                    continue
                import_ranges.append((node.start_byte, node.end_byte))
                module_name = text(module_node).strip("\"'")
                if language == "python":
                    entries = [child for child in node.named_children if child != module_node]
                    for entry in entries:
                        imported = (
                            entry.child_by_field_name("name")
                            if entry.type == "aliased_import"
                            else entry
                        )
                        alias = entry.child_by_field_name("alias") or imported
                        symbol = text(imported) if module_node is not None else "*"
                        module = module_name if module_node is not None else text(imported)
                        imports.append(
                            CodeImport(
                                module=safe(module, 512),
                                symbol=safe(symbol, 256),
                                alias=safe(text(alias), 256),
                                relation="import",
                            )
                        )
                        edges.append(
                            CodeEdge(location=location(imported, imported, "identifier", "import"))
                        )
                else:
                    descendants = list(node.named_children)
                    while descendants:
                        child = descendants.pop()
                        descendants.extend(child.named_children)
                        if child.type in {"import_specifier", "export_specifier"}:
                            imported = child.child_by_field_name("name")
                            alias = child.child_by_field_name("alias") or imported
                            relation = "reexport" if child.type == "export_specifier" else "import"
                            if imported is not None:
                                imports.append(
                                    CodeImport(
                                        module=safe(module_name, 512),
                                        symbol=safe(text(imported), 256),
                                        alias=safe(text(alias), 256),
                                        relation=relation,
                                    )
                                )
                                edges.append(
                                    CodeEdge(
                                        location=location(
                                            imported, imported, "identifier", relation
                                        )
                                    )
                                )
                    clause = next(
                        (child for child in node.named_children if child.type == "import_clause"),
                        None,
                    )
                    if clause is not None:
                        for child in clause.named_children:
                            if child.type in {"identifier", "namespace_import"}:
                                alias = (
                                    child
                                    if child.type == "identifier"
                                    else child.named_children[-1]
                                )
                                imports.append(
                                    CodeImport(
                                        module=safe(module_name, 512),
                                        symbol="default" if child.type == "identifier" else "*",
                                        alias=safe(text(alias), 256),
                                        relation="import",
                                    )
                                )
        for node in nodes:
            if (
                node.type
                not in {
                    "identifier",
                    "property_identifier",
                    "type_identifier",
                    "shorthand_property_identifier",
                }
                or node.start_byte in declaration_names
            ):
                continue
            if any(start <= node.start_byte < end for start, end in import_ranges):
                continue
            relation, qualifier = "read", None
            parent = node.parent
            if parent is not None and parent.type in {"attribute", "member_expression"}:
                qualifier = text(parent.child_by_field_name("object"))[:256] or None
                parent = parent.parent
            if parent is not None and parent.type in {"call", "call_expression"}:
                function = parent.child_by_field_name("function")
                if (
                    function is not None
                    and function.start_byte <= node.start_byte < function.end_byte
                ):
                    relation = "call"
            edges.append(
                CodeEdge(
                    location=location(node, node, "identifier", relation),
                    qualifier=safe(qualifier, 256) if qualifier else None,
                )
            )
        omitted += symbols.omitted + edges.omitted + imports.omitted
        return CodeFileIndex(
            path=path,
            file_sha256=digest,
            language=language,
            parser_version=PARSER_VERSIONS[language],
            status="parse_budget" if omitted else "parsed",
            symbols=tuple(symbols),
            edges=tuple(edges[:MAX_EDGES]),
            imports=tuple(imports),
            omitted_count=omitted,
        )

    def import_bindings(self, raw, language, *, cancelled=None):
        """Map exact imported/local binding coordinates from the LSP source snapshot.

        Failure is explicit: an incomplete syntax map must not silently stop
        semantic alias closure. No source is executed.
        """
        source = raw.removeprefix(b"\xef\xbb\xbf")
        parser = self._parser(language)
        tree = parser.parse(source)
        if tree is None:
            parser.reset()
            raise ValueError("binding_budget")
        if tree.root_node.has_error:
            raise ValueError("binding_structure_unavailable")
        lines = source_lines(source, keepends=True)
        stack, count, bindings = [tree.root_node], 0, {}

        def point(node):
            row, byte_column = node.start_point
            return row + 1, len(lines[row][:byte_column].decode("utf-8")) + 1

        def add(imported, alias, relation):
            if imported is None:
                return
            if len(bindings) >= MAX_IMPORTS * 2:
                raise ValueError("binding_budget")
            alias = alias or imported
            origin, local = point(imported), point(alias)
            points = tuple(dict.fromkeys((origin, local)))
            bindings[origin] = (relation, False, points)
            if local != origin:
                bindings[local] = (relation, relation == "import", points)

        while stack:
            if cancelled is not None and cancelled.is_set():
                raise ValueError("cancelled")
            count += 1
            if count > MAX_NODES:
                raise ValueError("binding_budget")
            node = stack.pop()
            if node.type not in {"string", "string_literal", "comment", "template_string"}:
                stack.extend(reversed(node.named_children))
            if language == "python" and node.type in {"import_statement", "import_from_statement"}:
                module = node.child_by_field_name("module_name")
                for entry in node.named_children:
                    if entry == module or entry.type == "comment":
                        continue
                    imported = (
                        entry.child_by_field_name("name")
                        if entry.type == "aliased_import"
                        else entry
                    )
                    add(imported, entry.child_by_field_name("alias"), "import")
            elif language != "python":
                if node.type in {"import_specifier", "export_specifier"}:
                    add(
                        node.child_by_field_name("name"),
                        node.child_by_field_name("alias"),
                        "reexport" if node.type == "export_specifier" else "import",
                    )
                elif node.type == "import_clause":
                    for child in node.named_children:
                        if child.type == "identifier":
                            add(child, child, "import")
                        elif child.type == "namespace_import":
                            add(child.named_children[-1], child.named_children[-1], "import")
        return bindings

    @staticmethod
    def _lexical(path, raw, digest, language, status):
        symbols, edges = _BoundedItems(MAX_SYMBOLS), _BoundedItems(MAX_EDGES)
        omitted = 0
        for row, line in enumerate(source_lines(raw.decode("utf-8")), 1):
            if row > 5000:
                omitted += 1
                break
            match = re.match(
                r"\s*(?:(?:export|default|async)\s+)*(def|function|class|interface|type|enum|const|let|var)\s+([^\W\d]\w*)",
                line,
            )
            snippet = redact_workflow_text(line[:512])[0]
            if match:
                kind = {
                    "def": "function",
                    "const": "variable",
                    "let": "variable",
                    "var": "variable",
                }.get(match[1], match[1])
                symbols.append(
                    CodeLocation(
                        path=path,
                        file_sha256=digest,
                        language=language,
                        symbol=match[2][:256],
                        qualified_name=match[2][:256],
                        kind=kind,
                        relation="definition",
                        start_line=row,
                        end_line=row,
                        start_column=match.start(2) + 1,
                        end_column=match.end(2) + 1,
                        snippet=snippet,
                        snippet_start_line=row,
                        snippet_end_line=row,
                        snippet_sha256=sha256_digest(snippet.encode()),
                        snippet_truncated=len(line) > 512,
                        extent="signature",
                        engine="lexical",
                        precision="heuristic",
                        reason=status,
                    )
                )
            for token in re.finditer(r"[^\W\d]\w*", line):
                if len(edges) >= MAX_EDGES:
                    omitted += 1
                    break
                edges.append(
                    CodeEdge(
                        location=CodeLocation(
                            path=path,
                            file_sha256=digest,
                            language=language,
                            symbol=token[0][:256],
                            qualified_name=token[0][:256],
                            kind="identifier",
                            relation="read",
                            start_line=row,
                            end_line=row,
                            start_column=token.start() + 1,
                            end_column=token.end() + 1,
                            snippet=snippet,
                            snippet_start_line=row,
                            snippet_end_line=row,
                            snippet_sha256=sha256_digest(snippet.encode()),
                            snippet_truncated=len(line) > 512,
                            extent="line_prefix",
                            engine="lexical",
                            precision="heuristic",
                            reason=status,
                        )
                    )
                )
        omitted += symbols.omitted + edges.omitted
        return CodeFileIndex(
            path=path,
            file_sha256=digest,
            language=language,
            parser_version=PARSER_VERSIONS[language],
            status=status,
            symbols=tuple(symbols),
            edges=tuple(edges),
            omitted_count=omitted,
        )

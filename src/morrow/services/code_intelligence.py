"""Workspace-confined, lazy syntactic queries; candidates never imply semantic resolution."""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Callable
from contextlib import closing
from fnmatch import fnmatchcase
from heapq import merge
from itertools import islice
from pathlib import Path, PurePosixPath
from threading import RLock

from morrow.adapters.local.code_index import CodeIndexCache, TreeSitterCodeParser
from morrow.core.code_intelligence import (
    CODE_SUFFIXES,
    PARSER_VERSIONS,
    CodeDiagnostic,
    CodeQueryResult,
)
from morrow.core.domain import canonical_json_bytes, redact_workflow_text, sha256_digest
from morrow.core.local_tools import LocalFileKind
from morrow.core.project_context import instruction_path
from morrow.core.semantic_code import CodeIntelligencePort, SemanticUnavailable
from morrow.core.source_coordinates import has_lone_cr, source_lines
from morrow.services.files import LocalFileError

MAX_CODE_FILE_BYTES = 1024 * 1024
MAX_SCAN_FILES = 20_000
MAX_SCAN_ENTRIES = 40_000
MAX_SCAN_BYTES = 256 * 1024 * 1024
MAX_IGNORE_STEPS = 2_000_000
MAX_IGNORE_RULES = 4096
_PRUNED = {
    ".git",
    ".morrow",
    ".venv",
    "venv",
    "node_modules",
    "build",
    "dist",
    "vendor",
    "__pycache__",
    ".cache",
}


class _IgnoreStopped(Exception):
    def __init__(self, code, *, path=None):
        super().__init__(code)
        self.path = path


class _IgnoreWork:
    def __init__(self, cancelled=None):
        self.cancelled = cancelled
        self.remaining = MAX_IGNORE_STEPS

    def step(self, cost=1):
        if self.cancelled is not None and self.cancelled.is_set():
            raise _IgnoreStopped("cancelled")
        self.remaining -= cost
        if self.remaining < 0:
            raise _IgnoreStopped("ignore_match_budget")


def _ignore_pattern(raw, path):
    """Normalize Git line endings/spaces and preserve escaped glob literals."""
    raw = raw.removesuffix("\r")
    end = len(raw)
    while end and raw[end - 1] == " ":
        preceding = end - 2
        while preceding >= 0 and raw[preceding] == "\\":
            preceding -= 1
        if (end - 2 - preceding) % 2:
            break
        end -= 1
    raw = raw[:end]
    if not raw or raw.startswith("#"):
        return None
    negated = raw.startswith("!")
    raw = raw[1:] if negated else raw
    result, index, class_first = [], 0, None
    while index < len(raw):
        char = raw[index]
        if char == "\\":
            if class_first is not None or index + 1 == len(raw):
                raise _IgnoreStopped("ignore_pattern_unsupported", path=path)
            index += 1
            literal = raw[index]
            result.append({"[": "[[]", "]": "[]]", "*": "[*]", "?": "[?]"}.get(literal, literal))
        else:
            if char == "[" and class_first is None:
                class_first = index + 1
                if raw[class_first : class_first + 1] in {"!", "^"}:
                    class_first += 1
            elif char == "[" and raw[index + 1 : index + 2] in {":", ".", "="}:
                # Named classes are outside fnmatch's grammar.
                raise _IgnoreStopped("ignore_pattern_unsupported", path=path)
            elif char == "]" and class_first is not None and index > class_first:
                # The first class member may be a literal ']', including after
                # a negation prefix. A nested '[' is also a class member.
                class_first = None
            # Git accepts either class negation prefix; fnmatch accepts '!'.
            result.append("!" if char == "^" and class_first == index + 1 else char)
        index += 1
    if class_first is not None:
        # Git's unterminated character classes never match a path.
        return None
    return "".join(result), negated


class _QueryCandidates:
    """Merge one file at a time, retaining only the requested best locations."""

    def __init__(self, limit):
        self.limit = limit
        self.best = []
        self.total = 0

    def add_file(self, candidates):
        unique = {}
        for entry in sorted(candidates, key=lambda entry: entry[:-1]):
            item = entry[-1]
            unique.setdefault((item.path, item.start_line, item.start_column, item.relation), entry)
        self.total += len(unique)
        self.best = list(
            islice(merge(self.best, unique.values(), key=lambda entry: entry[:-1]), self.limit)
        )


class WorkspaceCodeIntelligenceService:
    def __init__(
        self,
        files,
        *,
        cache_path=None,
        workspace_id=None,
        parser=None,
        semantic_factory: Callable[[], CodeIntelligencePort] | None = None,
    ):
        self.files = files
        self.root = files.resolver.root
        identity = sha256_digest(
            canonical_json_bytes({"workspace": workspace_id, "root": str(self.root)})
        )
        self.cache = CodeIndexCache(Path(cache_path) if cache_path is not None else None, identity)
        self.parser = parser or TreeSitterCodeParser()
        self.lock = RLock()
        self.semantic_factory = semantic_factory
        self._semantic: CodeIntelligencePort | None = None

    def close(self):
        with self.lock:
            if self._semantic is not None:
                self._semantic.close()
                self._semantic = None

    def _semantic_snapshot(self, cancelled):
        if cancelled is not None and cancelled.is_set():
            raise SemanticUnavailable("cancelled")
        diagnostics = []
        paths = self._paths(".", cancelled, diagnostics)
        if diagnostics or len(paths) > 5000:
            raise SemanticUnavailable("snapshot_budget")
        sources, configs = {}, {}
        size = 0
        directories = {"."}
        for path in paths:
            if cancelled is not None and cancelled.is_set():
                raise SemanticUnavailable("cancelled")
            raw = self._raw(path)
            raw.decode("utf-8-sig")
            if has_lone_cr(raw):
                raise SemanticUnavailable("unsupported_line_endings", path=path)
            if b"\x00" in raw:
                raise SemanticUnavailable("source_unavailable")
            size += len(raw)
            if size > 32 * 1024 * 1024:
                raise SemanticUnavailable("snapshot_budget")
            sources[path] = raw
            directories.update(str(parent) for parent in PurePosixPath(path).parents)
        for directory in sorted(directories):
            for filename in ("tsconfig.json", "jsconfig.json", "pyrightconfig.json"):
                path = (PurePosixPath(directory) / filename).as_posix()
                try:
                    self.files.resolver.resolve_file(path)
                except LocalFileError as error:
                    if error.code == "not_found":
                        continue
                    raise SemanticUnavailable("configuration_unavailable") from error
                configs[path] = self._raw(path, 65536)
                if len(configs) > 64 or sum(map(len, configs.values())) > 1024 * 1024:
                    raise SemanticUnavailable("configuration_budget")
        return sources, configs

    def invalidate(self, path=None):
        with self.lock:
            self.cache.invalidate(instruction_path(path) if path is not None else None)

    def _raw(self, path, limit=MAX_CODE_FILE_BYTES):
        resolved = self.files.resolver.resolve_file(path)
        return self.files.read_resolved_bytes(resolved.target, max_bytes=limit)

    def _rules(self, directory, inherited, work):
        rules = list(inherited)
        for name in (".gitignore", ".ignore", ".rgignore"):
            relative = (directory / name).relative_to(self.root).as_posix()
            work.step()
            try:
                content = self._raw(relative, 64 * 1024).decode("utf-8-sig")
            except LocalFileError as error:
                if error.code == "not_found":
                    continue
                code = (
                    "ignore_file_budget"
                    if error.code == "file_too_large"
                    else "ignore_file_unavailable"
                )
                raise _IgnoreStopped(code, path=relative) from error
            except UnicodeError as error:
                raise _IgnoreStopped("ignore_file_invalid_utf8", path=relative) from error
            except OSError as error:
                raise _IgnoreStopped("ignore_file_unavailable", path=relative) from error
            base = directory.relative_to(self.root).as_posix()
            for raw in content.split("\n"):
                work.step(1 + len(raw) // 64)
                parsed = _ignore_pattern(raw, relative)
                if parsed is None:
                    continue
                rule, negated = parsed
                if len(rules) >= MAX_IGNORE_RULES:
                    raise _IgnoreStopped("ignore_rule_budget")
                rules.append(("" if base == "." else base, rule, negated))
        return rules

    @staticmethod
    def _ignored(path, rules, directory=False, work=None):
        work = work or _IgnoreWork()

        def matches_prefix(parts, patterns):
            # Sparse DP: unreachable states do no work. In particular, a
            # mismatching anchored prefix stops before examining descendants.
            pending, visited = [(0, 0)], set()
            while pending:
                pattern_index, part_index = pending.pop()
                identity = (pattern_index, part_index)
                if identity in visited:
                    continue
                visited.add(identity)
                work.step()
                if pattern_index == len(patterns):
                    if part_index == len(parts):
                        return True
                    continue
                pattern = patterns[pattern_index]
                if pattern == "**":
                    if pattern_index == len(patterns) - 1:
                        # A trailing '/**' matches contents, not the containing
                        # directory itself. Middle '**' may match zero dirs.
                        if part_index < len(parts):
                            return True
                        continue
                    pending.append((pattern_index + 1, part_index))
                    if part_index < len(parts):
                        pending.append((pattern_index, part_index + 1))
                elif part_index < len(parts):
                    part = parts[part_index]
                    work.step(1 + (len(part) + len(pattern)) // 64)
                    if fnmatchcase(part.encode("utf-8"), pattern.encode("utf-8")):
                        pending.append((pattern_index + 1, part_index + 1))
            return False

        components = path.split("/")
        for depth in range(1, len(components) + 1):
            prefix = "/".join(components[:depth])
            is_directory = depth < len(components) or directory
            ignored = False
            for base, pattern, negated in rules:
                work.step(1 + (len(prefix) + len(pattern)) // 64)
                if base and not prefix.startswith(base + "/"):
                    continue
                relative = prefix[len(base) + 1 :] if base else prefix
                anchored = pattern.startswith("/")
                if pattern.endswith("/") and not is_directory:
                    continue
                pattern = pattern.strip("/")
                parts = relative.split("/")
                if anchored or "/" in pattern:
                    hit = matches_prefix(parts, pattern.split("/"))
                else:
                    part = parts[-1]
                    work.step(1 + (len(part) + len(pattern)) // 64)
                    hit = fnmatchcase(part.encode("utf-8"), pattern.encode("utf-8"))
                if hit:
                    ignored = not negated
            # Git cannot re-include a child of a still-excluded directory.
            if ignored:
                return True
        return False

    def _paths(self, scope, cancelled, diagnostics):
        try:
            return self._scan_paths(scope, cancelled, diagnostics, _IgnoreWork(cancelled))
        except _IgnoreStopped as error:
            diagnostics.append(CodeDiagnostic(code=str(error), path=error.path))
            return ()

    def _scan_paths(self, scope, cancelled, diagnostics, work):
        resolved = self.files.resolver.resolve_existing(scope)
        if resolved.kind in {"file", "symlink_file"}:
            return (scope,)
        if resolved.kind != "directory":
            raise LocalFileError("unsupported_type", "代码查询目标不是普通文件或目录")
        found, scanned = set(), 0
        inherited = []
        if scope != ".":
            parent = self.root
            inherited = self._rules(parent, (), work)
            for part in PurePosixPath(scope).parts[:-1]:
                parent = parent / part
                inherited = self._rules(parent, inherited, work)
        stack = [(resolved.target, 0, inherited)]
        while stack:
            directory, depth, rules = stack.pop()
            if cancelled is not None and cancelled.is_set():
                diagnostics.append(CodeDiagnostic(code="cancelled"))
                break
            rules = self._rules(directory, rules, work)
            entries = []
            try:
                with closing(
                    self.files.filesystem.iter_directory_confined(
                        directory, workspace_root=self.root
                    )
                ) as iterator:
                    for item in iterator:
                        work.step()
                        scanned += 1
                        if scanned > MAX_SCAN_ENTRIES:
                            diagnostics.append(CodeDiagnostic(code="scan_entry_budget"))
                            break
                        entries.append(item)
            except (OSError, ValueError, RuntimeError):
                diagnostics.append(CodeDiagnostic(code="directory_unavailable"))
                continue
            for item in sorted(entries, key=lambda value: (value.name.casefold(), value.name)):
                work.step()
                relative = item.path.relative_to(self.root).as_posix()
                try:
                    instruction_path(relative)
                    relative.encode("utf-8")
                except ValueError:
                    diagnostics.append(CodeDiagnostic(code="unsupported_path"))
                    continue
                if (
                    item.name in _PRUNED
                    or self.files.resolver.is_excluded(item.path)
                    or self._ignored(relative, rules, item.kind is LocalFileKind.DIRECTORY, work)
                ):
                    continue
                if item.kind is LocalFileKind.DIRECTORY:
                    if depth >= 32:
                        diagnostics.append(CodeDiagnostic(code="scan_depth_budget", path=relative))
                    else:
                        stack.append((item.path, depth + 1, rules))
                elif item.kind is LocalFileKind.FILE and item.path.suffix in CODE_SUFFIXES:
                    found.add(relative)
                    if len(found) >= MAX_SCAN_FILES:
                        diagnostics.append(CodeDiagnostic(code="scan_file_budget"))
                        return tuple(sorted(found))
            if scanned > MAX_SCAN_ENTRIES:
                break
        return tuple(sorted(found))

    def _iter_indexes(self, scope, cancelled, diagnostics):
        paths = self._paths(scope, cancelled, diagnostics)
        consumed = 0
        with self.cache.session() as cache:
            for path in paths:
                if cancelled is not None and cancelled.is_set():
                    diagnostics.append(CodeDiagnostic(code="cancelled"))
                    break
                language = CODE_SUFFIXES.get(PurePosixPath(path).suffix)
                if language is None:
                    diagnostics.append(CodeDiagnostic(code="unsupported_language", path=path))
                    continue
                try:
                    raw = self._raw(path)
                    consumed += len(raw)
                    if consumed > MAX_SCAN_BYTES:
                        diagnostics.append(CodeDiagnostic(code="scan_byte_budget"))
                        break
                    raw.removeprefix(b"\xef\xbb\xbf").decode("utf-8")
                    if b"\x00" in raw:
                        raise ValueError("binary")
                except (LocalFileError, OSError, UnicodeError, ValueError):
                    diagnostics.append(CodeDiagnostic(code="source_unavailable", path=path))
                    continue
                digest = sha256_digest(raw)
                index = cache.get(path, digest, PARSER_VERSIONS[language])
                # Unavailable/error parses are retried, so restored dependencies
                # can recover without a manual cache operation.
                if index is None or index.status != "parsed" or not self.parser.available(language):
                    index = self.parser.parse(path, raw, language)
                    cache.put(index)
                if index.status != "parsed":
                    diagnostics.append(CodeDiagnostic(code=index.status, path=path))
                yield index

    @staticmethod
    def _module_matches(importer, module, target):
        if module.startswith("."):
            if importer.endswith(".py"):
                dots = len(module) - len(module.lstrip("."))
                parent = PurePosixPath(importer).parent
                for _ in range(max(0, dots - 1)):
                    parent = parent.parent
                prefix = str(parent / module[dots:].replace(".", "/"))
            else:
                parts = list(PurePosixPath(importer).parent.parts)
                for part in module.split("/"):
                    if part == "..":
                        if parts:
                            parts.pop()
                    elif part not in {"", "."}:
                        parts.append(part)
                prefix = "/".join(parts)
            return (
                target == prefix
                or target
                in {
                    prefix + suffix
                    for suffix in (
                        *CODE_SUFFIXES,
                        "/__init__.py",
                        "/index.ts",
                        "/index.tsx",
                        "/index.js",
                    )
                }
                or str(PurePosixPath(target).with_suffix("")) == prefix
            )
        dotted = (
            target.removesuffix(PurePosixPath(target).suffix)
            .replace("/", ".")
            .removesuffix(".__init__")
        )
        return (
            dotted == module
            or dotted.endswith("." + module)
            or (
                module.startswith("@/")
                and module[2:]
                in {
                    target.rsplit("/src/", 1)[-1],
                    target.rsplit("/src/", 1)[-1].removesuffix(PurePosixPath(target).suffix),
                }
            )
        )

    def _current(self, locations, diagnostics):
        kept, raws = [], {}
        consumed = 0
        for item in locations:
            if item.path not in raws:
                try:
                    raw = self._raw(item.path)
                    consumed += len(raw)
                    if consumed > 8 * 1024 * 1024:
                        raise ValueError("budget")
                    raws[item.path] = (
                        sha256_digest(raw),
                        source_lines(
                            raw.removeprefix(b"\xef\xbb\xbf").decode("utf-8"), keepends=True
                        ),
                    )
                except (LocalFileError, OSError, UnicodeError, ValueError):
                    raws[item.path] = None
            current = raws[item.path]
            valid = False
            if current is not None and current[0] == item.file_sha256:
                lines = current[1]
                if item.end_line <= len(lines) and item.snippet_end_line <= len(lines):
                    window = "".join(lines[item.snippet_start_line - 1 : item.snippet_end_line])
                    actual = redact_workflow_text(window)[0]
                    name_line = lines[item.start_line - 1]
                    valid = (
                        item.snippet in actual
                        and name_line[item.start_column - 1 :].startswith(item.symbol)
                        and sha256_digest(item.snippet.encode()) == item.snippet_sha256
                    )
            if valid:
                kept.append(item)
            else:
                diagnostics.append(CodeDiagnostic(code="stale_or_invalid_result", path=item.path))
        return tuple(kept)

    @staticmethod
    def _is_test(path):
        name = PurePosixPath(path).name
        return (
            (name.startswith("test_") and name.endswith(".py"))
            or name.endswith("_test.py")
            or bool(re.search(r"\.(test|spec)\.[cm]?[jt]sx?$", name))
        )

    def _mapped_tests(self, path, diagnostics):
        mapped = set()
        parent = PurePosixPath(path).parent
        for _ in range(32):
            for filename in ("pyproject.toml", "package.json"):
                config = (parent / filename).as_posix()
                try:
                    raw = self._raw(config, 65536).decode("utf-8")
                except (LocalFileError, OSError, UnicodeError):
                    continue
                try:
                    value = tomllib.loads(raw) if filename.endswith("toml") else json.loads(raw)
                    mapping = (
                        value.get("tool", {})
                        .get("morrow", {})
                        .get("code", {})
                        .get("related_tests", {})
                        if filename.endswith("toml")
                        else value.get("morrow", {}).get("relatedTests", {})
                    )
                    relative = (
                        PurePosixPath(path).relative_to(parent).as_posix()
                        if str(parent) != "."
                        else path
                    )
                    targets = mapping.get(relative, [])
                    if not isinstance(targets, list) or len(targets) > 100:
                        raise ValueError("mapping")
                    mapped.update(
                        instruction_path((parent / target).as_posix()) for target in targets
                    )
                except (ValueError, TypeError, AttributeError):
                    diagnostics.append(CodeDiagnostic(code="invalid_test_mapping", path=config))
            if str(parent) == ".":
                break
            parent = parent.parent
        return mapped

    def query(
        self,
        tool,
        *,
        query=None,
        path=None,
        kind=None,
        symbol=None,
        line=None,
        column=1,
        limit=20,
        include_map=False,
        map_budget_tokens=2000,
        cancelled=None,
    ):
        if (
            tool not in {"code_symbols", "code_references", "code_related_tests"}
            or isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= 100
        ):
            raise LocalFileError("invalid_arguments", "代码查询参数无效")
        scope = instruction_path(path or ".")
        if tool != "code_symbols" and (path is None or scope == "."):
            raise LocalFileError("invalid_arguments", "此查询需要源文件路径")
        if tool == "code_symbols" and (not isinstance(query, str) or not 1 <= len(query) <= 256):
            raise LocalFileError("invalid_arguments", "符号查询必须提供有界名称")
        if (
            isinstance(map_budget_tokens, bool)
            or not isinstance(map_budget_tokens, int)
            or not 1 <= map_budget_tokens <= 4000
        ):
            raise LocalFileError("invalid_arguments", "局部map预算无效")
        if symbol is not None and (not isinstance(symbol, str) or not 1 <= len(symbol) <= 256):
            raise LocalFileError("invalid_arguments", "符号名称无效")
        if tool == "code_references" and symbol is None and line is None:
            raise LocalFileError("invalid_arguments", "引用查询需要符号或位置")
        if line is not None and (isinstance(line, bool) or not isinstance(line, int) or line < 1):
            raise LocalFileError("invalid_arguments", "代码位置无效")
        if isinstance(column, bool) or not isinstance(column, int) or column < 1:
            raise LocalFileError("invalid_arguments", "代码位置无效")
        parameters = dict(
            tool=tool,
            query=query,
            path=scope,
            kind=kind,
            symbol=symbol,
            line=line,
            column=column,
            limit=limit,
            include_map=include_map,
            map_budget_tokens=map_budget_tokens,
        )
        with self.lock:
            diagnostics, selected_map = [], []
            parser_versions, scanned_engines = set(), set()
            scanned, tokens = 0, 0
            candidates = _QueryCandidates(limit)

            def observe(index):
                nonlocal scanned, tokens
                scanned += 1
                parser_versions.add(index.parser_version)
                scanned_engines.add(
                    "lexical"
                    if index.status in {"parser_unavailable", "parse_error"}
                    else "tree_sitter"
                )
                if (
                    include_map
                    and scope != "."
                    and (index.path == scope or index.path.startswith(scope + "/"))
                ):
                    for item in index.symbols:
                        cost = (
                            len(
                                canonical_json_bytes(
                                    [
                                        value.model_dump(mode="json")
                                        for value in (*selected_map, item)
                                    ]
                                )
                            )
                            + 3
                        ) // 4
                        if cost > map_budget_tokens or len(selected_map) >= 100:
                            break
                        tokens = cost
                        selected_map.append(item)

            if tool == "code_symbols":
                needle = query.casefold()
                with closing(self._iter_indexes(scope, cancelled, diagnostics)) as indexes:
                    for index in indexes:
                        observe(index)
                        candidates.add_file(
                            [
                                (
                                    0 if item.symbol == query else 1,
                                    item.path,
                                    item.start_line,
                                    item.start_column,
                                    item,
                                )
                                for item in index.symbols
                                if (
                                    query == "*"
                                    or needle in item.symbol.casefold()
                                    or needle in item.qualified_name.casefold()
                                )
                                and (kind is None or item.kind == kind)
                            ]
                        )
                target = None
            else:
                self.files.resolver.resolve_file(scope)
                with closing(self._iter_indexes(scope, cancelled, diagnostics)) as target_indexes:
                    target_index = next(target_indexes, None)
                if target_index is None:
                    return CodeQueryResult(
                        tool=tool,
                        query_digest=sha256_digest(canonical_json_bytes(parameters)),
                        status="unavailable",
                        index_complete=False,
                        diagnostics=tuple(diagnostics[:64]),
                        target_path=scope,
                    )
                positioned = [
                    item
                    for item in target_index.symbols
                    if line == item.start_line
                    and item.start_column <= column < item.start_column + len(item.symbol)
                    and (symbol is None or symbol in {item.symbol, item.qualified_name})
                ]
                if len(positioned) == 1:
                    symbol = positioned[0].qualified_name
                elif symbol is None and line is not None:
                    matches = [
                        edge.location
                        for edge in target_index.edges
                        if edge.location.start_line == line
                        and edge.location.start_column <= column < edge.location.end_column
                    ]
                    matches.extend(
                        item
                        for item in target_index.symbols
                        if item.start_line == line
                        and item.start_column <= column < item.start_column + len(item.symbol)
                    )
                    symbol = matches[0].symbol if matches else None
                if line is not None and (
                    symbol is None or (parameters["symbol"] is not None and len(positioned) != 1)
                ):
                    return CodeQueryResult(
                        tool=tool,
                        query_digest=sha256_digest(canonical_json_bytes(parameters)),
                        status="degraded",
                        index_complete=False,
                        target_path=scope,
                        diagnostics=(CodeDiagnostic(code="target_symbol_unavailable", path=scope),),
                        semantic_status="unavailable" if self.semantic_factory else "disabled",
                    )
                definitions = [
                    item
                    for item in target_index.symbols
                    if symbol is None or item.symbol == symbol or item.qualified_name == symbol
                ]
                target = definitions[0] if definitions else None
                if (tool == "code_references" and symbol is None) or (
                    symbol is not None and target is None
                ):
                    diagnostics.append(CodeDiagnostic(code="target_symbol_unavailable", path=scope))
                if len(definitions) > 1 and tool == "code_references":
                    diagnostics.append(CodeDiagnostic(code="ambiguous_target", path=scope))
                mapped = (
                    self._mapped_tests(scope, diagnostics)
                    if tool == "code_related_tests"
                    else set()
                )
                names = (
                    {item.symbol for item in definitions}
                    if symbol is None
                    else {symbol.rsplit(".", 1)[-1]}
                )
                with closing(self._iter_indexes(".", cancelled, diagnostics)) as indexes:
                    for index in indexes:
                        observe(index)
                        file_candidates = []
                        aliases = set(names)
                        relevant = False
                        for binding in index.imports:
                            if binding.symbol in names or binding.symbol in {"default", "*"}:
                                aliases.add(binding.alias)
                                relevant |= self._module_matches(index.path, binding.module, scope)
                        if tool == "code_references":
                            if target is None:
                                continue
                            for edge in index.edges:
                                item = edge.location
                                if item.symbol in aliases or (
                                    edge.qualifier in aliases and item.symbol in names
                                ):
                                    reason = (
                                        "import_candidate" if relevant else "same_name_candidate"
                                    )
                                    value = item.model_copy(
                                        update={"reason": reason, "precision": "heuristic"}
                                    )
                                    file_candidates.append(
                                        (
                                            0 if relevant else 1,
                                            item.path,
                                            item.start_line,
                                            item.start_column,
                                            value,
                                        )
                                    )
                        elif self._is_test(index.path):
                            referenced = any(
                                edge.location.symbol in aliases for edge in index.edges
                            )
                            stem = PurePosixPath(scope).stem
                            naming = stem in PurePosixPath(index.path).stem
                            rank = (
                                0
                                if index.path in mapped
                                else 1
                                if relevant and referenced
                                else 2
                                if naming
                                else 3
                                if referenced
                                else None
                            )
                            if rank is None:
                                continue
                            tests = [item for item in index.symbols if item.kind == "test"] or list(
                                index.symbols[:1]
                            )
                            for item in tests:
                                reason = (
                                    "explicit_mapping",
                                    "import_reference",
                                    "naming_convention",
                                    "lexical_candidate",
                                )[rank]
                                value = item.model_copy(
                                    update={
                                        "relation": "related_test",
                                        "precision": "heuristic",
                                        "reason": reason,
                                    }
                                )
                                distance = len(
                                    set(PurePosixPath(index.path).parent.parts)
                                    ^ set(PurePosixPath(scope).parent.parts)
                                )
                                file_candidates.append(
                                    (rank, distance, item.path, item.start_line, value)
                                )
                        candidates.add_file(file_candidates)
            values = tuple(entry[-1] for entry in candidates.best)
            items = self._current(values, diagnostics)
            if target is not None:
                valid_target = self._current((target,), diagnostics)
                if not valid_target:
                    items = ()
                    target = None
            if include_map and scope == ".":
                diagnostics.append(CodeDiagnostic(code="map_requires_explicit_scope"))
            local_map = self._current(selected_map, diagnostics)
            engines = {item.engine for item in (*items, *local_map)}
            if not engines:
                engines = scanned_engines
            engine = "mixed" if len(engines) > 1 else next(iter(engines), "tree_sitter")
            notes = tuple(dict.fromkeys(diagnostics))
            semantic_status, backend_version, snapshot = "disabled", None, None
            total = candidates.total
            unresolved = total if tool == "code_references" else 0
            precision = (
                "syntactic" if tool == "code_symbols" and engine == "tree_sitter" else "heuristic"
            )
            if tool == "code_references" and self.semantic_factory is not None:
                semantic_status = "unavailable"
                try:
                    if target is None or any(
                        note.code == "ambiguous_target" for note in diagnostics
                    ):
                        raise SemanticUnavailable("target_unavailable")
                    sources, configs = self._semantic_snapshot(cancelled)
                    if self._semantic is None:
                        self._semantic = self.semantic_factory()
                    semantic = self._semantic.references(
                        sources, configs, target, cancelled=cancelled
                    )
                    current_sources, current_configs = self._semantic_snapshot(cancelled)
                    if (current_sources, current_configs) != (sources, configs):
                        raise SemanticUnavailable("stale_snapshot")
                    selected = self._current(semantic.items[:limit], diagnostics)
                    if len(selected) != len(semantic.items[:limit]) or not self._current(
                        (target,), diagnostics
                    ):
                        raise SemanticUnavailable("stale_snapshot")
                    items, total, unresolved = selected, semantic.total, 0
                    engine, precision, semantic_status = "lsp", "resolved", "available"
                    backend_version, snapshot = semantic.backend_version, semantic.snapshot_digest
                except (SemanticUnavailable, LocalFileError, OSError, ValueError) as error:
                    code = (
                        error.code
                        if isinstance(error, SemanticUnavailable)
                        else "source_unavailable"
                    )
                    diagnostics.append(
                        CodeDiagnostic(
                            code="semantic_" + code,
                            path=error.path if isinstance(error, SemanticUnavailable) else None,
                        )
                    )
                    items = self._current(items, diagnostics)
                    if target is not None and not self._current((target,), diagnostics):
                        target = None
                        items = ()
                    if self._semantic is not None:
                        self._semantic.close()
                        self._semantic = None
                parameters.update(
                    semantic_status=semantic_status,
                    backend_version=backend_version,
                    semantic_snapshot_sha256=snapshot,
                )
                notes = tuple(dict.fromkeys(diagnostics))
            return CodeQueryResult(
                tool=tool,
                query_digest=sha256_digest(canonical_json_bytes(parameters)),
                engine=engine,
                precision=precision,
                status="degraded" if notes else "ok",
                index_complete=not notes,
                items=items,
                repo_map=local_map,
                map_estimated_tokens=tokens,
                total_candidates=total,
                unresolved_count=unresolved,
                scanned_files=scanned,
                truncated=total > len(items),
                diagnostics=notes[:64],
                omitted_diagnostic_count=max(0, len(notes) - 64),
                target=target,
                target_path=scope if tool != "code_symbols" else None,
                parser_versions=tuple(sorted(parser_versions)),
                semantic_status=semantic_status,
                backend_version=backend_version,
                semantic_snapshot_sha256=snapshot,
            )

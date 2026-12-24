"""Bounded code locations with explicit syntactic, heuristic or optional LSP precision."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, field_validator, model_validator

from morrow.core.models import ProtocolModel
from morrow.core.project_context import instruction_path

CODE_QUERY_VERSION = "syntax-v1"
CODE_TOOL_NAMES = frozenset({"code_symbols", "code_references", "code_related_tests"})
CODE_SUFFIXES = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "tsx",
}
PARSER_VERSIONS = {
    "python": "tree-sitter-0.25.2/python-0.25.0",
    "javascript": "tree-sitter-0.25.2/javascript-0.25.0",
    "typescript": "tree-sitter-0.25.2/typescript-0.23.2",
    "tsx": "tree-sitter-0.25.2/tsx-0.23.2",
}


class CodeLocation(ProtocolModel):
    path: str
    file_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    language: Literal["python", "javascript", "typescript", "tsx"]
    symbol: str = Field(min_length=1, max_length=256)
    qualified_name: str = Field(min_length=1, max_length=512)
    kind: Literal[
        "function", "class", "method", "variable", "interface", "type", "enum", "test", "identifier"
    ]
    relation: Literal["definition", "call", "read", "import", "reexport", "related_test"]
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    start_column: int = Field(ge=1)
    end_column: int = Field(ge=1)
    snippet: str = Field(max_length=512)
    snippet_start_line: int = Field(ge=1)
    snippet_end_line: int = Field(ge=1)
    snippet_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    snippet_truncated: bool = False
    extent: Literal["signature", "line_prefix"]
    engine: Literal["tree_sitter", "lexical", "lsp"]
    precision: Literal["syntactic", "heuristic", "resolved"]
    reason: str = Field(default="syntax", max_length=128)

    _path = field_validator("path")(instruction_path)

    @model_validator(mode="after")
    def ranges(self):
        if self.end_line < self.start_line or self.snippet_end_line < self.snippet_start_line:
            raise ValueError("code location range is reversed")
        return self


class CodeImport(ProtocolModel):
    module: str = Field(max_length=512)
    symbol: str = Field(max_length=256)
    alias: str = Field(max_length=256)
    relation: Literal["import", "reexport"]


class CodeEdge(ProtocolModel):
    location: CodeLocation
    qualifier: str | None = Field(default=None, max_length=256)


class CodeFileIndex(ProtocolModel):
    path: str
    file_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    language: Literal["python", "javascript", "typescript", "tsx"]
    parser_version: str = Field(max_length=128)
    query_version: Literal["syntax-v1"] = CODE_QUERY_VERSION
    status: Literal["parsed", "parser_unavailable", "parse_error", "parse_budget"]
    symbols: tuple[CodeLocation, ...] = Field(default=(), max_length=2048)
    edges: tuple[CodeEdge, ...] = Field(default=(), max_length=8192)
    imports: tuple[CodeImport, ...] = Field(default=(), max_length=2048)
    omitted_count: int = Field(default=0, ge=0)

    _path = field_validator("path")(instruction_path)

    @model_validator(mode="after")
    def identities(self):
        if any(
            item.path != self.path
            or item.file_sha256 != self.file_sha256
            or item.language != self.language
            or item.engine == "lsp"
            or item.precision == "resolved"
            for item in (*self.symbols, *(edge.location for edge in self.edges))
        ):
            raise ValueError("cached code locations disagree with their file identity")
        return self


class CodeDiagnostic(ProtocolModel):
    code: str = Field(min_length=1, max_length=128)
    path: str | None = None

    _path = field_validator("path")(
        lambda value: None if value is None else instruction_path(value)
    )


class CodeQueryResult(ProtocolModel):
    tool: Literal["code_symbols", "code_references", "code_related_tests"]
    query_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    query_version: Literal["syntax-v1"] = CODE_QUERY_VERSION
    engine: Literal["tree_sitter", "lexical", "mixed", "lsp"] = "tree_sitter"
    precision: Literal["syntactic", "heuristic", "resolved"] = "syntactic"
    complete: Literal[False] = False
    status: Literal["ok", "degraded", "unavailable"] = "ok"
    index_complete: bool = True
    items: tuple[CodeLocation, ...] = Field(default=(), max_length=100)
    repo_map: tuple[CodeLocation, ...] = Field(default=(), max_length=100)
    map_estimated_tokens: int = Field(default=0, ge=0, le=4000)
    map_estimator: Literal["utf8_bytes_div4_ceil"] = "utf8_bytes_div4_ceil"
    total_candidates: int = Field(default=0, ge=0)
    unresolved_count: int = Field(default=0, ge=0)
    scanned_files: int = Field(default=0, ge=0)
    truncated: bool = False
    budget_reason: str | None = Field(default=None, max_length=128)
    diagnostics: tuple[CodeDiagnostic, ...] = Field(default=(), max_length=64)
    omitted_diagnostic_count: int = Field(default=0, ge=0)
    fallback_tools: tuple[Literal["grep", "find", "read"], ...] = ("grep", "find", "read")
    target: CodeLocation | None = None
    target_path: str | None = None
    parser_versions: tuple[str, ...] = Field(default=(), max_length=4)
    semantic_status: Literal["disabled", "available", "unavailable"] = "disabled"
    backend_version: str | None = Field(default=None, max_length=128)
    semantic_snapshot_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    _path = field_validator("target_path")(
        lambda value: None if value is None else instruction_path(value)
    )

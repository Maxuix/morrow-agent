"""Three bounded read-only tools over the workspace code service."""

from __future__ import annotations

import asyncio
import json
from threading import Event
from typing import Literal

from pydantic import Field, field_validator, model_validator

from morrow.core.capabilities import OperationIntent, OperationKind, ToolHandlerOutcome
from morrow.core.code_intelligence import CODE_QUERY_VERSION, CodeQueryResult
from morrow.core.context_sources import ContextSource
from morrow.core.domain import canonical_json_bytes, sha256_digest
from morrow.core.execution import tool_declaration
from morrow.core.models import ProtocolModel
from morrow.core.project_context import InstructionTarget, instruction_path
from morrow.runtime.tools import ToolErrorCode, ToolExecutionError, make_tool
from morrow.services.files import LocalFileError

REFERENCES_DESCRIPTION = "Find references for a symbol in a defining file or one-based Unicode code-point position. An explicitly configured local LSP backend may return resolved references with backend and snapshot versions; otherwise returns labeled syntactic/heuristic candidates. Never exhaustive; read source to verify."


class SymbolsArguments(ProtocolModel):
    query: str = Field(min_length=1, max_length=256)
    path: str | None = None
    kind: (
        Literal[
            "function",
            "class",
            "method",
            "variable",
            "interface",
            "type",
            "enum",
            "test",
            "identifier",
        ]
        | None
    ) = None
    limit: int = Field(default=20, ge=1, le=100, strict=True)
    include_map: bool = False
    map_budget_tokens: int = Field(default=2000, ge=1, le=4000, strict=True)

    _path = field_validator("path")(
        lambda value: None if value is None else instruction_path(value)
    )


class ReferencesArguments(ProtocolModel):
    path: str
    symbol: str | None = Field(default=None, min_length=1, max_length=256)
    line: int | None = Field(default=None, ge=1, strict=True)
    column: int = Field(default=1, ge=1, strict=True)
    limit: int = Field(default=20, ge=1, le=100, strict=True)

    _path = field_validator("path")(instruction_path)

    @model_validator(mode="after")
    def has_target(self):
        if self.symbol is None and self.line is None:
            raise ValueError("references require a symbol or one-based position")
        return self


class RelatedTestsArguments(ProtocolModel):
    path: str
    symbol: str | None = Field(default=None, min_length=1, max_length=256)
    limit: int = Field(default=20, ge=1, le=100, strict=True)

    _path = field_validator("path")(instruction_path)


def _selected(result):
    target = result.get("target")
    return (*((target,) if target else ()), *result["items"], *result.get("repo_map", ()))


def code_result_paths(envelope):
    result = json.loads(envelope)["result"]
    return tuple(
        InstructionTarget(path=path)
        for path in sorted({item["path"] for item in _selected(result)})
    )


def code_result_sources(envelope):
    result = json.loads(envelope)["result"]
    sources = [
        ContextSource(
            kind="code_query",
            source_id=result["tool"] + ":" + result["query_digest"],
            state="included",
            reason="code_query_" + result["status"],
            hash_domain="metadata",
            content_sha256=result["query_digest"],
            version=CODE_QUERY_VERSION
            + "|"
            + ",".join(result["parser_versions"])
            + ("|" + result["backend_version"] if result.get("backend_version") else ""),
        )
    ]
    seen = set()
    selected = [("code_symbol", result["target"])] if result.get("target") else []
    selected.extend(
        (
            "code_symbol"
            if item["relation"] == "definition"
            else "related_test"
            if item["relation"] == "related_test"
            else "code_reference",
            item,
        )
        for item in result["items"]
    )
    selected.extend(("repo_map", item) for item in result.get("repo_map", ()))
    for kind, item in selected:
        digest = sha256_digest(canonical_json_bytes(item))
        if (kind, digest) in seen:
            continue
        seen.add((kind, digest))
        sources.append(
            ContextSource(
                kind=kind,
                source_id=digest,
                state="included",
                path=item["path"],
                version=item["file_sha256"],
                content_sha256=item["file_sha256"],
                hash_domain="raw_file",
                extent=item["extent"],
                start_line=item["snippet_start_line"],
                end_line=item["snippet_end_line"],
                byte_count=len(item["snippet"].encode()),
                reason="related_test_" + item["reason"]
                if kind == "related_test"
                else "semantic_reference"
                if item["precision"] == "resolved"
                else "structural_candidate",
            )
        )
    return tuple(sources)


def _fit(result, budget):
    payload = result.model_dump(mode="json")
    changed = False
    if len(canonical_json_bytes(payload)) > budget:
        payload.update(
            truncated=True, index_complete=False, status="degraded", budget_reason="output_budget"
        )
    while len(canonical_json_bytes(payload)) > budget:
        changed = True
        if payload["repo_map"]:
            payload["repo_map"].pop()
        elif payload["items"]:
            payload["items"].pop()
        elif payload["target"] is not None:
            payload["target"] = None
        elif payload["diagnostics"]:
            payload["diagnostics"].pop()
            payload["omitted_diagnostic_count"] += 1
        else:
            raise ToolExecutionError(ToolErrorCode.OUTPUT_BUDGET, "代码查询元数据无法放入当前预算")
        payload["map_estimated_tokens"] = (
            (len(canonical_json_bytes(payload["repo_map"])) + 3) // 4 if payload["repo_map"] else 0
        )
        payload["truncated"] = True
    if changed:
        payload["index_complete"] = False
    return CodeQueryResult.model_validate(payload)


def make_code_tools(service):
    def create(name, arguments_model, description):
        def paths(arguments):
            scope = arguments.path or "."
            resolved = service.files.resolver.resolve_existing(scope)
            if name != "code_symbols":
                service.files.resolver.resolve_file(scope)
            return (
                InstructionTarget(
                    path=scope, kind="directory" if resolved.kind == "directory" else "file"
                ),
            )

        def resolve(arguments, _context):
            try:
                targets = paths(arguments)
                return OperationIntent(
                    kind=OperationKind.WORKSPACE_READ,
                    relative_paths=tuple(item.path for item in targets),
                )
            except (LocalFileError, ValueError) as exc:
                raise ToolExecutionError(
                    ToolErrorCode.PREFLIGHT_FAILED, "代码查询路径不可用"
                ) from exc

        async def handler(arguments, context):
            cancelled = Event()
            try:
                result = await asyncio.to_thread(
                    service.query, name, **arguments.model_dump(), cancelled=cancelled
                )
                fitted = _fit(
                    result, min(context.result_limit, context.truncation_max_bytes) - 1024
                )
                return ToolHandlerOutcome(payload=fitted.model_dump(mode="json"))
            except asyncio.CancelledError:
                cancelled.set()
                raise
            except (LocalFileError, ValueError) as exc:
                raise ToolExecutionError(
                    ToolErrorCode.READ_FAILED, "代码查询不可用，请使用grep/find/read"
                ) from exc

        return make_tool(
            name=name,
            description=description,
            arguments_model=arguments_model,
            handler=handler,
            context_handler=handler,
            intent_resolver=resolve,
            recovery_declaration=tool_declaration(name),
            context_paths=lambda arguments, _context: paths(arguments),
            context_result_paths=code_result_paths,
            context_result_sources=code_result_sources,
        )

    return (
        create(
            "code_symbols",
            SymbolsArguments,
            "Locate Python/JS/TS/TSX definitions and bounded signatures. query='*' lists a scope. Optional local map requires an explicit path. Results are syntactic candidates; read actual source before editing.",
        ),
        create(
            "code_references",
            ReferencesArguments,
            REFERENCES_DESCRIPTION,
        ),
        create(
            "code_related_tests",
            RelatedTestsArguments,
            "Find test candidates for a source path/symbol. Reasons rank explicit mappings, imports/references, naming, then lexical matches. Static relevance does not establish test coverage or passing results.",
        ),
    )

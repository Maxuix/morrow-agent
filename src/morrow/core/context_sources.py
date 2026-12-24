"""Metadata-only identities for sources in an actual model request."""

from __future__ import annotations

import hashlib
import json
from typing import Literal

from pydantic import Field, field_validator, model_validator

from morrow.core.models import ProtocolModel
from morrow.core.project_context import instruction_path


def tool_result_digest(envelope: str) -> str:
    """Identify actual result content; additive runtime hints do not change it."""
    try:
        payload = json.loads(envelope)
        if isinstance(payload, dict) and payload.get("ok") is True and "result" in payload:
            raw = json.dumps(
                payload["result"],
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            ).encode()
        else:
            raw = envelope.encode()
    except (TypeError, ValueError):
        raw = envelope.encode()
    return hashlib.sha256(raw).hexdigest()


class ContextSource(ProtocolModel):
    kind: Literal[
        "file_read",
        "grep_snippet",
        "artifact",
        "tool_output",
        "knowledge",
        "skill",
        "preference",
        "profile",
        "prompt_profile",
        "role",
        "checkpoint",
        "compaction_summary",
        "compaction_evidence",
        "code_query",
        "code_symbol",
        "code_reference",
        "related_test",
        "repo_map",
        "instruction_candidate",
        "workflow_index",
    ]
    source_id: str = Field(min_length=1, max_length=512)
    state: Literal["discovered", "included", "omitted", "summarized", "stale", "unavailable"]
    reason: str = Field(min_length=1, max_length=512)
    path: str | None = None
    scope: str | None = None
    version: str | None = Field(default=None, max_length=256)
    content_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    hash_domain: Literal[
        "raw_file",
        "artifact_bytes",
        "nfc_utf8",
        "excerpt",
        "rendered_context",
        "metadata",
        "unknown",
    ] = "unknown"
    extent: Literal[
        "full_file", "line_range", "line_prefix", "signature", "metadata", "unknown"
    ] = "metadata"
    start_line: int | None = Field(default=None, ge=1)
    end_line: int | None = Field(default=None, ge=1)
    start_byte: int | None = Field(default=None, ge=0)
    end_byte: int | None = Field(default=None, ge=0)
    byte_domain: Literal["decoded_utf8", "artifact_bytes"] | None = None
    byte_count: int | None = Field(default=None, ge=0)
    evidence_refs: tuple[str, ...] = Field(default=(), max_length=32)
    count: int = Field(default=1, ge=1)

    @field_validator("path", "scope")
    @classmethod
    def valid_path(cls, value):
        return None if value is None else instruction_path(value)

    @field_validator("evidence_refs")
    @classmethod
    def bounded_refs(cls, values):
        if any(
            not value or len(value) > 256 or any(c in value for c in "\x00\r\n") for value in values
        ):
            raise ValueError("source evidence reference is invalid")
        return values

    @model_validator(mode="after")
    def consistent(self):
        if (self.start_line is None) != (self.end_line is None):
            raise ValueError("source line range is incomplete")
        if self.start_line is not None and self.end_line < self.start_line:
            raise ValueError("source line range is reversed")
        if (self.start_byte is None) != (self.end_byte is None):
            raise ValueError("source byte range is incomplete")
        if (self.start_byte is None) != (self.byte_domain is None):
            raise ValueError("source byte range has no coordinate domain")
        if (
            self.start_byte is not None
            and self.end_byte is not None
            and self.end_byte < self.start_byte
        ):
            raise ValueError("source byte range is reversed")
        if self.content_sha256 is None and self.hash_domain != "unknown":
            raise ValueError("source hash domain has no hash")
        return self

    def identity(self):
        return (
            self.kind,
            self.source_id,
            self.version,
            self.content_sha256,
            self.hash_domain,
            self.start_line,
            self.end_line,
            self.start_byte,
            self.end_byte,
            self.byte_domain,
            self.extent,
            self.state,
        )


class ToolContextRecord(ProtocolModel):
    """Process-local association; durable metadata stays on the ToolExecution result."""

    call_id: str
    result_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    evidence_ref: str = Field(min_length=1, max_length=256)
    sources: tuple[ContextSource, ...] = Field(default=(), max_length=128)
    omitted_count: int = Field(default=0, ge=0)

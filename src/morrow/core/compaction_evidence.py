"""Reference-only evidence derived by the application, never by a summary model."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, field_validator, model_serializer, model_validator

from morrow.core.compaction import CompactionEntry
from morrow.core.domain import canonical_json_bytes, refuse_secret_material, sha256_digest
from morrow.core.models import ProtocolModel
from morrow.core.project_context import instruction_path

EVIDENCE_MAX_BYTES = 16 * 1024


class UserGoalRef(ProtocolModel):
    record_id: str | None = Field(default=None, max_length=128)
    position: int = Field(ge=1)
    content_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class ConstraintRef(ProtocolModel):
    model_request_id: str = Field(min_length=1, max_length=128)
    agent_run_id: str = Field(min_length=1, max_length=128)
    revision_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    rule_refs: tuple[str, ...] = Field(default=(), max_length=32)


class FileVersionRef(ProtocolModel):
    path: str
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    _path = field_validator("path")(instruction_path)


class VerifiedFactRef(ProtocolModel):
    """A historical execution result with explicit, bounded version coverage."""

    execution_id: str = Field(min_length=1, max_length=128)
    ordinal: int = Field(default=0, ge=0, le=127)
    result_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    kind: Literal["command_result", "validation_result", "test_result"]
    status: str = Field(min_length=1, max_length=32)
    exit_code: int | None = Field(default=None, ge=0, le=255)
    validator_kind: str | None = Field(default=None, max_length=64)
    scope: str | None = Field(default=None, max_length=512)
    files: tuple[FileVersionRef, ...] = Field(default=(), max_length=32)
    artifact_ids: tuple[str, ...] = Field(default=(), max_length=16)
    coverage: Literal["observed_files_only", "unversioned"]

    @model_validator(mode="after")
    def versioned(self):
        if (self.coverage == "observed_files_only") != bool(self.files):
            raise ValueError("validation version coverage disagrees with recorded files")
        if self.kind == "test_result" and (not self.files or self.validator_kind is None):
            raise ValueError("test result requires recognized validation and file versions")
        return self


class FileActivityRef(ProtocolModel):
    execution_id: str = Field(min_length=1, max_length=128)
    operation: Literal["read", "grep", "modify"]
    path: str
    sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    hash_domain: Literal["raw_file", "excerpt", "unknown"]

    _path = field_validator("path")(instruction_path)


class PendingRef(ProtocolModel):
    reference_id: str = Field(min_length=1, max_length=128)
    kind: Literal["task", "execution", "validation"]
    status: str = Field(min_length=1, max_length=32)
    row_version: int | None = Field(default=None, ge=1)
    ordinal: int | None = Field(default=None, ge=0, le=127)


class HistoricalExecutionRef(ProtocolModel):
    execution_id: str = Field(min_length=1, max_length=128)
    tool_name: str = Field(min_length=1, max_length=128)
    status: Literal["failed", "unknown", "interrupted", "cancelled"]


class EvidenceHistoryRef(ProtocolModel):
    """Integrity anchor for the complete immutable journal evidence, paged on demand."""

    goals_count: int = Field(ge=0)
    constraints_count: int = Field(ge=0)
    facts_count: int = Field(ge=0)
    content_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    last_constraint: ConstraintRef | None = None
    executions_count: int = Field(default=0, ge=0)

    @model_serializer(mode="wrap")
    def preserve_original_anchor(self, handler):
        value = handler(self)
        if not self.executions_count:
            value.pop("executions_count")
        return value

    @model_validator(mode="after")
    def cursor_present(self):
        if bool(self.constraints_count) != (self.last_constraint is not None):
            raise ValueError("history constraint cursor is missing or unexpected")
        return self


class CompactionEvidence(ProtocolModel):
    schema_version: Literal[1, 2] = 1
    session_id: str = Field(min_length=1, max_length=128)
    through_sequence: int = Field(ge=1)
    goals: tuple[UserGoalRef, ...] = Field(default=(), max_length=64)
    constraints: tuple[ConstraintRef, ...] = Field(default=(), max_length=32)
    facts: tuple[VerifiedFactRef, ...] = Field(default=(), max_length=64)
    pending: tuple[PendingRef, ...] = Field(default=(), max_length=64)
    files: tuple[FileActivityRef, ...] = Field(default=(), max_length=64)
    unknown_execution_ids: tuple[str, ...] = Field(default=(), max_length=64)
    omitted_file_count: int = Field(default=0, ge=0)
    omitted_unknown_count: int = Field(default=0, ge=0)
    history: EvidenceHistoryRef | None = None

    @model_serializer(mode="wrap")
    def preserve_v1_wire(self, handler):
        result = handler(self)
        if self.history is None:
            result.pop("history", None)
        return result

    @model_validator(mode="after")
    def bounded(self):
        if (self.schema_version == 2) != (self.history is not None):
            raise ValueError("paged evidence requires its complete history anchor")
        if self.history is not None and any(
            len(getattr(self, name)) > getattr(self.history, name + "_count")
            for name in ("goals", "constraints", "facts")
        ):
            raise ValueError("inline evidence exceeds complete history")
        if any(goal.position > self.through_sequence for goal in self.goals):
            raise ValueError("user evidence is outside the compacted source")
        if len({goal.position for goal in self.goals}) != len(self.goals):
            raise ValueError("user evidence positions must be unique")
        if tuple(sorted(self.goals, key=lambda goal: goal.position)) != self.goals:
            raise ValueError("user evidence must retain original order")
        if len({(fact.execution_id, fact.ordinal) for fact in self.facts}) != len(self.facts):
            raise ValueError("execution evidence must be unique")
        raw = canonical_json_bytes(self.model_dump(mode="json"))
        if len(raw) > EVIDENCE_MAX_BYTES:
            raise ValueError("compaction evidence exceeds its budget")
        refuse_secret_material(raw, label="compaction evidence")
        return self

    @property
    def digest(self):
        return sha256_digest(canonical_json_bytes(self.model_dump(mode="json")))


class EvidenceCompactionEntry(CompactionEntry):
    """Durable compaction entry with inline or paged evidence."""

    evidence: CompactionEvidence
    evidence_digest: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def verify_evidence(self):
        if (
            self.evidence.digest != self.evidence_digest
            or self.evidence.session_id != self.session_id
            or self.evidence.through_sequence != self.source_end_sequence
        ):
            raise ValueError("compaction evidence digest/scope is invalid")
        return self

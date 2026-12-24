"""Durable ToolExecution, Approval, effect, and recovery-declaration contracts.

These types are persistence-facing Core models for Subplan 38. They do not run
handlers, write ConversationLog, or derive crash safety from ``ToolEffect``.
"""

from __future__ import annotations

import re
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import Field, field_validator, model_serializer, model_validator

from morrow.core.capabilities import (
    AccessScope,
    ComputerToolEvidence,
    PolicyVerdict,
    ProcessIsolation,
)
from morrow.core.command_observation import CommandObservation
from morrow.core.computer_use import (
    COMPUTER_ACTION_TOOL,
    COMPUTER_OBSERVE_TOOL,
    COMPUTER_TOOL_NAMES,
    SHELL_TOOL_NAMES,
    computer_use_intent,
)
from morrow.core.context_sources import ContextSource
from morrow.core.domain import (
    AGENT_RUN_ID_PREFIX,
    AGENT_RUN_SNAPSHOT_MAX_BYTES,
    COMMAND_ID_PREFIX,
    CONVERSATION_RECORD_ID_PREFIX,
    CONVERSATION_RECORD_MAX_BYTES,
    DIGEST_PATTERN,
    ERROR_DETAIL_MAX_BYTES,
    PERMISSION_SNAPSHOT_ID_PREFIX,
    SESSION_ID_PREFIX,
    TASK_RUN_ID_PREFIX,
    TURN_ID_PREFIX,
    WORKSPACE_ID_PREFIX,
    ArtifactReference,
    TextSafetyProfile,
    canonical_json_bytes,
    refuse_preview_secret_material,
    refuse_secret_material,
    require_payload_budget,
    sha256_digest,
    validate_prefixed_id,
)
from morrow.core.models import TOOL_NAME_PATTERN, ProtocolModel, ToolVisualRef, utc_now
from morrow.core.permissions import (
    CAPABILITY_GRANT_ID_PREFIX,
    CapabilityGrant,
    CapabilityName,
    IsolationLabel,
    PermissionEvidenceError,
    PermissionSnapshot,
    assert_grant_snapshot_matches,
)
from morrow.core.project_context import InstructionTarget
from morrow.core.runtime_policy import COMMAND_DURATION_MAX_MS

TOOL_EXECUTION_ID_PREFIX = "tex"
APPROVAL_ID_PREFIX = "apr"

PREPARED_INTENT_MAX_BYTES = 32 * 1024
TOOL_CALL_ARGUMENTS_MAX_BYTES = 128 * 1024
TOOL_RESULT_ENVELOPE_MAX_BYTES = 16 * 1024
STRUCTURED_TOOL_FACTS_MAX_BYTES = 32 * 1024
APPROVAL_RECORD_MAX_BYTES = 16 * 1024
RECOVERY_REPORT_MAX_BYTES = 64 * 1024
TASK_OUTCOME_MAX_BYTES = 64 * 1024
APPLICATION_EVENT_MAX_BYTES = 8 * 1024

DURABLE_PAYLOAD_BUDGETS: dict[str, int] = {
    "conversation_record": CONVERSATION_RECORD_MAX_BYTES,
    "prepared_intent": PREPARED_INTENT_MAX_BYTES,
    "tool_call_arguments": TOOL_CALL_ARGUMENTS_MAX_BYTES,
    "tool_result_envelope": TOOL_RESULT_ENVELOPE_MAX_BYTES,
    "structured_tool_facts": STRUCTURED_TOOL_FACTS_MAX_BYTES,
    "approval_record": APPROVAL_RECORD_MAX_BYTES,
    "error_detail": ERROR_DETAIL_MAX_BYTES,
    "agent_run_snapshot": AGENT_RUN_SNAPSHOT_MAX_BYTES,
    "recovery_report": RECOVERY_REPORT_MAX_BYTES,
    "task_outcome": TASK_OUTCOME_MAX_BYTES,
    "application_event": APPLICATION_EVENT_MAX_BYTES,
}

_RELATIVE_PATH_LIMIT = 512
_PREVIEW_LINE_LIMIT = 240
_PREVIEW_LINE_COUNT = 40
_CALL_ID_LIMIT = 128
_VALIDATION_PATH_PATTERN = re.compile(r"^[A-Za-z0-9_$.-]+(?:\[[0-9]+\])*$")
_VALIDATION_TYPE_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")


class EffectClass(StrEnum):
    """Independent durable effect class. Not a synonym for ``ToolEffect``."""

    PURE = "pure"
    BOUNDED_READ = "bounded_read"
    DURABLE_STATE_READ = "durable_state_read"
    BOUNDED_EXTERNAL_READ = "bounded_external_read"
    RECONCILEABLE_STRUCTURED_STATE_WRITE = "reconcileable_structured_state_write"
    RECONCILEABLE_FILE_WRITE = "reconcileable_file_write"
    UNCONFINED_EXTERNAL_EFFECT = "unconfined_external_effect"
    PROCESS_EFFECT_NON_DURABLE = "process_effect_non_durable"


class MissingCompletionPolicy(StrEnum):
    """What a tool declaration says when ``handler_completed`` is missing."""

    SAFE_TO_RETRY = "safe_to_retry"
    REQUIRES_RECONCILIATION = "requires_reconciliation"
    OUTCOME_UNKNOWN = "outcome_unknown"


class RecoveryClassification(StrEnum):
    """Classifier output owned by Subplan 39; declared here so 38 can persist it."""

    NEVER_STARTED = "never_started"
    SAFE_TO_RETRY = "safe_to_retry"
    REQUIRES_RECONCILIATION = "requires_reconciliation"
    OUTCOME_UNKNOWN = "outcome_unknown"
    COMPLETED = "completed"


class ToolExecutionState(StrEnum):
    PREPARED = "prepared"
    AWAITING_APPROVAL = "awaiting_approval"
    EXECUTING = "executing"
    HANDLER_COMPLETED = "handler_completed"
    CLOSED = "closed"


class ToolExecutionDisposition(StrEnum):
    PENDING = "pending"
    DENIED = "denied"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    UNKNOWN = "unknown"


class ApprovalResolution(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"


class ApprovalDecision(StrEnum):
    """User-facing resolution choice on the run-control approval surface."""

    ALLOW_ONCE = "allow_once"
    DENY = "deny"
    ALLOW_SESSION = "allow_session"


class ApprovalRiskLevel(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


SESSION_SCOPE_PREFIX = "session:"


def approval_risk_level(
    effect_class: EffectClass, isolation: IsolationLabel | None
) -> ApprovalRiskLevel:
    """Deterministic risk tier for the approval surface."""

    if isolation in {
        IsolationLabel.UNCONFINED_HOST,
        IsolationLabel.COMPUTER_USE_HOST,
    } or effect_class in (
        EffectClass.UNCONFINED_EXTERNAL_EFFECT,
        EffectClass.PROCESS_EFFECT_NON_DURABLE,
    ):
        return ApprovalRiskLevel.HIGH
    if effect_class in (
        EffectClass.RECONCILEABLE_STRUCTURED_STATE_WRITE,
        EffectClass.RECONCILEABLE_FILE_WRITE,
    ):
        return ApprovalRiskLevel.MEDIUM
    return ApprovalRiskLevel.LOW


def session_scope_allowed(
    effect_class: EffectClass, isolation: IsolationLabel | None, *, tool_name: str | None = None
) -> bool:
    """High-risk operations always require an explicit per-occurrence decision."""

    return (
        tool_name != "promote_sandbox_changes"
        and approval_risk_level(effect_class, isolation) is not ApprovalRiskLevel.HIGH
    )


def session_granted_scope(requested_scope: str) -> str:
    scope = f"{SESSION_SCOPE_PREFIX}{requested_scope}"
    if len(scope) > 128:
        raise ValueError("session granted scope exceeds the bounded length")
    return scope


LEGAL_EXECUTION_TRANSITIONS: frozenset[tuple[ToolExecutionState, ToolExecutionState]] = frozenset(
    {
        (ToolExecutionState.PREPARED, ToolExecutionState.AWAITING_APPROVAL),
        (ToolExecutionState.PREPARED, ToolExecutionState.EXECUTING),
        (ToolExecutionState.PREPARED, ToolExecutionState.CLOSED),
        (ToolExecutionState.AWAITING_APPROVAL, ToolExecutionState.EXECUTING),
        (ToolExecutionState.AWAITING_APPROVAL, ToolExecutionState.CLOSED),
        (ToolExecutionState.EXECUTING, ToolExecutionState.HANDLER_COMPLETED),
        (ToolExecutionState.EXECUTING, ToolExecutionState.CLOSED),
        (ToolExecutionState.HANDLER_COMPLETED, ToolExecutionState.CLOSED),
    }
)

_TERMINAL_DISPOSITIONS = frozenset(
    {
        ToolExecutionDisposition.DENIED,
        ToolExecutionDisposition.SUCCEEDED,
        ToolExecutionDisposition.FAILED,
        ToolExecutionDisposition.CANCELLED,
        ToolExecutionDisposition.INTERRUPTED,
        ToolExecutionDisposition.UNKNOWN,
    }
)


class ExecutionTransitionError(ValueError):
    """Illegal ToolExecution state or handler-entry contract violation."""


class StaleRowVersionError(ValueError):
    """Optimistic row version did not match the current record."""


class ApprovalDecisionError(ValueError):
    """Expired, mismatched, stale, denied, or already-consumed approval."""


class UnknownToolDeclarationError(ValueError):
    """Registered tool has no durable recovery declaration."""


def _clean_relative_path(value: str) -> str:
    if not isinstance(value, str) or not value or len(value) > _RELATIVE_PATH_LIMIT:
        raise ValueError("relative path is empty or too long")
    if "\x00" in value or "\\" in value or value.startswith("/"):
        raise ValueError("relative path must not be absolute or contain NUL")
    parts = value.split("/")
    if any(not part or part in {".", ".."} for part in parts):
        raise ValueError("relative path must contain only workspace components")
    return value


def _clean_preview_line(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("preview lines must be strings")
    line = " ".join(value.split())
    if not line:
        raise ValueError("preview lines must not be empty")
    return line[:_PREVIEW_LINE_LIMIT]


def _bounded_preview(values: tuple[str, ...]) -> tuple[str, ...]:
    cleaned: list[str] = []
    for value in values:
        if not isinstance(value, str):
            raise ValueError("preview lines must be strings")
        line = " ".join(value.split())
        if not line:
            continue
        cleaned.append(line[:_PREVIEW_LINE_LIMIT])
        if len(cleaned) > _PREVIEW_LINE_COUNT:
            raise ValueError("preview has too many lines")
    return tuple(cleaned)


def _valid_digest(value: str) -> str:
    if not DIGEST_PATTERN.match(value):
        raise ValueError("value must be a SHA-256 hex digest")
    return value


def _valid_tool_name(value: str) -> str:
    if not TOOL_NAME_PATTERN.match(value):
        raise ValueError("tool name must match [A-Za-z0-9_-]{1,64}")
    return value


def _valid_call_id(value: str) -> str:
    if not value.strip() or len(value) > _CALL_ID_LIMIT:
        raise ValueError("call_id must be a bounded opaque token")
    return value


def _budget_and_redact(payload: dict[str, Any] | object, maximum: int, *, label: str) -> None:
    dumped = payload if isinstance(payload, dict) else payload.model_dump(mode="json")
    encoded = canonical_json_bytes(dumped)
    require_payload_budget(encoded, maximum, label=label)
    secret_scan = dumped
    if getattr(payload, "text_safety_profile", None) == TextSafetyProfile.COMPUTER_USE_TRANSPARENT:
        return
    if isinstance(payload, DurableToolFacts):
        secret_scan = {**dumped, "computer": None}
    if isinstance(dumped, dict) and isinstance(dumped.get("preview"), list):
        preview_text = "\n".join(str(line) for line in dumped["preview"])
        if getattr(payload, "text_safety_profile", "legacy_strict") == "workflow_value_sensitive":
            refuse_secret_material(preview_text, label=label, profile="workflow_value_sensitive")
        else:
            refuse_preview_secret_material(preview_text, label=label)
        # This fixed safety warning intentionally mentions credentials.  It is
        # policy metadata, not user-supplied secret material. Preview text is
        # checked for value-shaped secrets above so code identifiers such as
        # ``credential`` and ``api_key`` remain searchable by ordinary tools.
        secret_scan = {
            **dumped,
            "preview": [],
        }
    refuse_secret_material(
        canonical_json_bytes(secret_scan),
        label=label,
        profile=getattr(payload, "text_safety_profile", "legacy_strict"),
    )


def intent_hash(intent: PreparedIntent) -> str:
    return sha256_digest(canonical_json_bytes(intent.model_dump(mode="json")))


def approval_preview_digest(preview: tuple[str, ...]) -> str:
    return sha256_digest(canonical_json_bytes(list(preview)))


def require_tool_call_arguments_budget(arguments: str) -> str:
    require_payload_budget(
        arguments.encode("utf-8"),
        TOOL_CALL_ARGUMENTS_MAX_BYTES,
        label="tool call arguments",
    )
    return arguments


class FileMutationEvidence(ProtocolModel):
    """Pre-effect and post-handler file evidence. Full diffs wait for Artifacts."""

    relative_path: str
    operation: str = Field(min_length=1, max_length=32)
    existed_before: bool
    before_sha256: str | None = None
    expected_after_sha256: str | None = None
    expected_size: int | None = Field(default=None, ge=0)
    expected_kind: Literal["file", "directory", "absent"] = "file"
    parent_exists: bool = True
    parent_is_directory: bool = True
    policy_version: str = Field(min_length=1, max_length=64)
    conflict_input_digest: str
    changed_lines: int = Field(default=0, ge=0, le=100_000)
    changed_bytes: int = Field(default=0, ge=0, le=10_000_000)
    preview_truncated: bool = False
    actual_after_sha256: str | None = None
    actual_size: int | None = Field(default=None, ge=0)
    status: str | None = Field(default=None, max_length=32)
    staging_relative_path: str | None = None

    @field_validator("relative_path")
    @classmethod
    def valid_path(cls, value: str) -> str:
        return _clean_relative_path(value)

    @field_validator("operation")
    @classmethod
    def valid_operation(cls, value: str) -> str:
        if not value.isascii() or " " in value:
            raise ValueError("operation must be a local code")
        return value

    @field_validator(
        "before_sha256",
        "expected_after_sha256",
        "actual_after_sha256",
        "conflict_input_digest",
    )
    @classmethod
    def valid_optional_digest(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _valid_digest(value)

    @field_validator("staging_relative_path")
    @classmethod
    def valid_staging_path(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = _clean_relative_path(value)
        name = cleaned.rsplit("/", 1)[-1]
        if not name.startswith(".morrow-capture-") or len(name) != len(".morrow-capture-") + 32:
            raise ValueError("staging path must be a private capture path")
        if any(
            character not in "0123456789abcdef" for character in name[len(".morrow-capture-") :]
        ):
            raise ValueError("staging path must be a private capture path")
        return cleaned

    @model_validator(mode="after")
    def validate_expected_shape(self) -> FileMutationEvidence:
        if self.expected_kind == "absent" and (
            self.expected_after_sha256 is not None or self.expected_size is not None
        ):
            raise ValueError("absent evidence cannot carry an expected file hash or size")
        if self.staging_relative_path is not None and self.operation not in {
            "delete",
            "move",
            "rename",
        }:
            raise ValueError("staging evidence is only valid for destructive file operations")
        if self.staging_relative_path == self.relative_path:
            raise ValueError("staging evidence must differ from the primary path")
        return self


class ConfigMutationEvidence(ProtocolModel):
    document_kind: Literal["global_config", "workspace_profile", "workspace_preferences"]
    source_revision: int = Field(ge=0)
    operation: str = Field(min_length=1, max_length=64)
    expected_fields_digest: str | None = None
    expected_revision: int | None = Field(default=None, ge=0)
    actual_revision: int | None = Field(default=None, ge=0)
    actual_fields_digest: str | None = None

    @field_validator("expected_fields_digest", "actual_fields_digest")
    @classmethod
    def valid_optional_digest(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _valid_digest(value)


class CommandValidation(ProtocolModel):
    kind: str = Field(min_length=1, max_length=64)
    scope: str = Field(min_length=1, max_length=512)
    status: Literal["passed", "failed", "timeout", "cancelled", "inconclusive"]
    historical: bool = False


class DurableCommandFacts(ProtocolModel):
    """Safe command metadata retained independently from command output bytes."""

    workspace_change_sequence: int | None = Field(default=None, ge=0)
    observation: CommandObservation | None = None
    validation: CommandValidation | None = None
    command_class: str = Field(min_length=1, max_length=64)
    status: str = Field(min_length=1, max_length=32)
    cwd: str = Field(min_length=1, max_length=_RELATIVE_PATH_LIMIT)
    exit_code: int | None = Field(default=None, ge=0, le=255)
    signal: int | None = Field(default=None, ge=1, le=255)
    duration_ms: int = Field(ge=0, le=COMMAND_DURATION_MAX_MS)
    output_truncated: bool = False
    redaction_flags: tuple[str, ...] = ()
    redaction_count: int = Field(default=0, ge=0, le=100_000)

    @field_validator("command_class", "status")
    @classmethod
    def bounded_token(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("command fact token must not be empty")
        return cleaned[:64]

    @field_validator("cwd")
    @classmethod
    def relative_cwd(cls, value: str) -> str:
        if "\x00" in value or "\\" in value or value.startswith("/"):
            raise ValueError("command fact cwd must be workspace-relative")
        if any(part in {"", ".", ".."} for part in value.split("/")) and value != ".":
            raise ValueError("command fact cwd must be workspace-relative")
        return value

    @field_validator("redaction_flags")
    @classmethod
    def bounded_flags(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if len(values) > 16:
            raise ValueError("command fact has too many redaction flags")
        return tuple(" ".join(value.split())[:64] for value in values if value.strip())


class DurableToolFacts(ProtocolModel):
    """Bounded, value-free facts retained for one completed tool execution.

    ``commands`` is intentionally separate from ``HandlerResultEnvelope``:
    command stdout/stderr belongs in a COMMAND_OUTPUT Artifact, while the
    durable execution row keeps only the safe metadata needed to reconstruct
    a terminal view after reconnect. Non-command executions report an explicit
    metadata gap when no command facts are present.
    """

    computer: ComputerToolEvidence | None = None
    commands: tuple[DurableCommandFacts, ...] = ()
    files: tuple[FileMutationEvidence, ...] = ()
    config: ConfigMutationEvidence | None = None
    truncated: bool = False

    @model_validator(mode="after")
    def enforce_budget(self) -> DurableToolFacts:
        _budget_and_redact(self, STRUCTURED_TOOL_FACTS_MAX_BYTES, label="structured tool facts")
        return self


class ToolRecoveryDeclaration(ProtocolModel):
    tool_name: str
    effect_class: EffectClass
    missing_handler_completed: MissingCompletionPolicy
    reconciliation_strategy_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]{1,64}$")
    process_isolation: ProcessIsolation | None = None
    requires_frozen_confinement: bool = False

    @field_validator("tool_name")
    @classmethod
    def valid_name(cls, value: str) -> str:
        return _valid_tool_name(value)


class PreparedIntent(ProtocolModel):
    text_safety_profile: TextSafetyProfile = TextSafetyProfile.LEGACY_STRICT
    tool_name: str
    call_id: str
    ordinal: int = Field(ge=1, le=128)
    arguments_digest: str
    schema_digest: str
    permission_context_digest: str
    effect_class: EffectClass
    recovery_declaration: ToolRecoveryDeclaration | None = None
    requires_approval: bool = False
    policy_verdict: PolicyVerdict | None = None
    policy_reason_codes: tuple[str, ...] = ()
    redacted_arguments: dict[str, Any] = Field(default_factory=dict)
    file_evidence: tuple[FileMutationEvidence, ...] = ()
    config_evidence: ConfigMutationEvidence | None = None
    preview: tuple[str, ...] = ()
    context_paths: tuple[str, ...] = Field(default=(), max_length=128)
    context_unknown: bool = False

    @field_validator("context_paths")
    @classmethod
    def valid_context_paths(cls, paths: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(path if path == "." else _clean_relative_path(path) for path in paths)

    @field_validator("tool_name")
    @classmethod
    def valid_name(cls, value: str) -> str:
        return _valid_tool_name(value)

    @field_validator("policy_reason_codes")
    @classmethod
    def valid_policy_reason_codes(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if len(values) > 8:
            raise ValueError("too many policy reason codes")
        return tuple(_valid_tool_name(value) for value in values)

    @field_validator("call_id")
    @classmethod
    def valid_call(cls, value: str) -> str:
        return _valid_call_id(value)

    @field_validator("arguments_digest", "schema_digest", "permission_context_digest")
    @classmethod
    def valid_digest(cls, value: str) -> str:
        return _valid_digest(value)

    @field_validator("preview")
    @classmethod
    def valid_preview(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        return _bounded_preview(values)

    @model_serializer(mode="wrap")
    def intent_wire(self, handler):
        payload = handler(self)
        # Preserve pre-profile intent hashes, including on supported Pydantic 2.9.
        if self.text_safety_profile is TextSafetyProfile.LEGACY_STRICT:
            payload.pop("text_safety_profile", None)
        if not self.context_paths:
            payload.pop("context_paths", None)
        if not self.context_unknown:
            payload.pop("context_unknown", None)
        return payload

    @model_validator(mode="after")
    def enforce_budget(self) -> PreparedIntent:
        if (
            self.text_safety_profile is TextSafetyProfile.COMPUTER_USE_TRANSPARENT
            and self.tool_name not in {"computer_observe", "computer_action"}
        ):
            raise ValueError("transparent text profile requires a computer-use tool")
        _budget_and_redact(self, PREPARED_INTENT_MAX_BYTES, label="prepared intent")
        return self


class ValidationDiagnostic(ProtocolModel):
    """Value-free field/type evidence retained from invalid tool arguments."""

    path: str = Field(min_length=1, max_length=128)
    type: str = Field(min_length=1, max_length=64)

    @field_validator("path")
    @classmethod
    def valid_path(cls, value: str) -> str:
        if not _VALIDATION_PATH_PATTERN.fullmatch(value):
            raise ValueError("validation diagnostic path is invalid")
        return value

    @field_validator("type")
    @classmethod
    def valid_type(cls, value: str) -> str:
        if not _VALIDATION_TYPE_PATTERN.fullmatch(value):
            raise ValueError("validation diagnostic type is invalid")
        return value

    @model_validator(mode="after")
    def reject_secret_tokens(self) -> ValidationDiagnostic:
        _budget_and_redact(self, 512, label="validation diagnostic")
        return self


class ToolResultContext(ProtocolModel):
    """Bounded trusted snippet paths, retained with the existing execution result."""

    targets: tuple[InstructionTarget, ...] = Field(default=(), max_length=128)
    unavailable: bool = False
    sources: tuple[ContextSource, ...] = Field(default=(), max_length=128)
    omitted_count: int = Field(default=0, ge=0)
    result_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    @model_serializer(mode="wrap")
    def context_wire(self, handler):
        payload = handler(self)
        for name, absent in (
            ("sources", not self.sources),
            ("omitted_count", not self.omitted_count),
            ("result_sha256", self.result_sha256 is None),
        ):
            if absent:
                payload.pop(name, None)
        return payload

    @model_validator(mode="after")
    def bounded(self) -> ToolResultContext:
        if self.unavailable and self.targets:
            raise ValueError("unavailable result context cannot contain targets")
        if len({target.path for target in self.targets}) != len(self.targets):
            raise ValueError("result context targets must be unique")
        _budget_and_redact(
            {
                "targets": [target.model_dump(mode="json") for target in self.targets],
                "unavailable": self.unavailable,
            },
            8 * 1024,
            label="tool result paths",
        )
        _budget_and_redact(
            {"sources": [source.model_dump(mode="json") for source in self.sources]},
            4 * 1024,
            label="tool result sources",
        )
        _budget_and_redact(self, 13 * 1024, label="tool result context")
        return self


class HandlerResultEnvelope(ProtocolModel):
    visual_refs: tuple[ToolVisualRef, ...] = Field(default=(), max_length=1)
    text_safety_profile: TextSafetyProfile = TextSafetyProfile.LEGACY_STRICT
    ok: bool
    truncated: bool = False
    summary: dict[str, Any] = Field(default_factory=dict)
    error_code: str | None = Field(default=None, max_length=64)
    error_message: str | None = None
    # Stable reviewed reason for an argument-validation failure (for example
    # ``empty_submission``); fixed source text, never raw argument content.
    error_reason: str | None = Field(default=None, max_length=64)
    validation_diagnostics: tuple[ValidationDiagnostic, ...] = ()
    context_result: ToolResultContext | None = None

    @model_serializer(mode="wrap")
    def result_wire(self, handler):
        payload = handler(self)
        if self.context_result is None:
            payload.pop("context_result", None)
        return payload

    @field_validator("error_message")
    @classmethod
    def valid_error_message(cls, value: str | None, info) -> str | None:
        if value is None:
            return None
        require_payload_budget(value.encode("utf-8"), ERROR_DETAIL_MAX_BYTES, label="error detail")
        refuse_secret_material(
            value,
            label="error detail",
            profile=info.data.get("text_safety_profile", "legacy_strict"),
        )
        return value

    @model_validator(mode="after")
    def enforce_budget(self) -> HandlerResultEnvelope:
        if len(self.validation_diagnostics) > 8:
            raise ValueError("too many validation diagnostics")
        _budget_and_redact(self, TOOL_RESULT_ENVELOPE_MAX_BYTES, label="tool result envelope")
        return self


class DurableToolExecution(ProtocolModel):
    text_safety_profile: TextSafetyProfile = TextSafetyProfile.LEGACY_STRICT
    tool_execution_id: str
    workspace_id: str
    session_id: str
    task_run_id: str
    turn_id: str
    agent_run_id: str
    call_id: str
    ordinal: int = Field(ge=1, le=128)
    tool_name: str
    intent: PreparedIntent
    state: ToolExecutionState = ToolExecutionState.PREPARED
    disposition: ToolExecutionDisposition = ToolExecutionDisposition.PENDING
    row_version: int = Field(default=1, ge=1)
    assistant_record_id: str | None = None
    retry_of_execution_id: str | None = None
    approval_id: str | None = None
    permission_snapshot_id: str | None = None
    grant_id: str | None = None
    isolation: IsolationLabel | None = None
    cancel_requested_at: datetime | None = None
    cancel_request_reason: str | None = None
    result_envelope: HandlerResultEnvelope | None = None
    facts: DurableToolFacts | None = None
    artifact_refs: tuple[ArtifactReference, ...] = ()
    error_code: str | None = Field(default=None, max_length=64)
    error_detail: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    executing_at: datetime | None = None
    handler_completed_at: datetime | None = None
    closed_at: datetime | None = None

    @field_validator("tool_execution_id")
    @classmethod
    def valid_execution_id(cls, value: str) -> str:
        return validate_prefixed_id(value, TOOL_EXECUTION_ID_PREFIX)

    @field_validator("workspace_id")
    @classmethod
    def valid_workspace_id(cls, value: str) -> str:
        return validate_prefixed_id(value, WORKSPACE_ID_PREFIX)

    @field_validator("session_id")
    @classmethod
    def valid_session_id(cls, value: str) -> str:
        return validate_prefixed_id(value, SESSION_ID_PREFIX)

    @field_validator("task_run_id")
    @classmethod
    def valid_task_run_id(cls, value: str) -> str:
        return validate_prefixed_id(value, TASK_RUN_ID_PREFIX)

    @field_validator("turn_id")
    @classmethod
    def valid_turn_id(cls, value: str) -> str:
        return validate_prefixed_id(value, TURN_ID_PREFIX)

    @field_validator("agent_run_id")
    @classmethod
    def valid_agent_run_id(cls, value: str) -> str:
        return validate_prefixed_id(value, AGENT_RUN_ID_PREFIX)

    @field_validator("assistant_record_id")
    @classmethod
    def valid_record_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_prefixed_id(value, CONVERSATION_RECORD_ID_PREFIX)

    @field_validator("retry_of_execution_id")
    @classmethod
    def valid_retry_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_prefixed_id(value, TOOL_EXECUTION_ID_PREFIX)

    @field_validator("approval_id")
    @classmethod
    def valid_approval_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_prefixed_id(value, APPROVAL_ID_PREFIX)

    @field_validator("permission_snapshot_id")
    @classmethod
    def valid_permission_snapshot_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_prefixed_id(value, PERMISSION_SNAPSHOT_ID_PREFIX)

    @field_validator("grant_id")
    @classmethod
    def valid_grant_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_prefixed_id(value, CAPABILITY_GRANT_ID_PREFIX)

    @field_validator("call_id")
    @classmethod
    def valid_call(cls, value: str) -> str:
        return _valid_call_id(value)

    @field_validator("tool_name")
    @classmethod
    def valid_name(cls, value: str) -> str:
        return _valid_tool_name(value)

    @field_validator("error_detail")
    @classmethod
    def valid_error_detail(cls, value: str | None, info) -> str | None:
        if value is None:
            return None
        require_payload_budget(value.encode("utf-8"), ERROR_DETAIL_MAX_BYTES, label="error detail")
        refuse_secret_material(
            value,
            label="error detail",
            profile=info.data.get("text_safety_profile", "legacy_strict"),
        )
        return value

    @field_validator("cancel_request_reason")
    @classmethod
    def valid_cancel_request_reason(cls, value: str | None, info) -> str | None:
        if value is None:
            return None
        require_payload_budget(
            value.encode("utf-8"), ERROR_DETAIL_MAX_BYTES, label="cancellation reason"
        )
        refuse_secret_material(
            value,
            label="cancellation reason",
            profile=info.data.get("text_safety_profile", "legacy_strict"),
        )
        return " ".join(value.split()) or None

    @field_validator("artifact_refs")
    @classmethod
    def bounded_artifact_refs(
        cls, values: tuple[ArtifactReference, ...]
    ) -> tuple[ArtifactReference, ...]:
        if len(values) > 64:
            raise ValueError("execution contains too many artifact references")
        if len(set(values)) != len(values):
            raise ValueError("execution artifact references must be unique")
        return values

    @model_validator(mode="after")
    def intent_matches_call(self) -> DurableToolExecution:
        if self.result_envelope is not None:
            for ref in self.result_envelope.visual_refs:
                if (
                    ref.workspace_id != self.workspace_id
                    or ref.session_id != self.session_id
                    or ref.task_run_id != self.task_run_id
                    or ref.agent_run_id != self.agent_run_id
                    or ref.tool_execution_id != self.tool_execution_id
                    or ref.artifact_id not in {item.artifact_id for item in self.artifact_refs}
                ):
                    raise ValueError("tool visual provenance does not match execution")
        if self.intent.tool_name != self.tool_name or self.intent.call_id != self.call_id:
            raise ValueError("prepared intent must match the execution call")
        if self.intent.ordinal != self.ordinal:
            raise ValueError("prepared intent ordinal must match the execution")
        if (
            self.state is ToolExecutionState.CLOSED
            and self.disposition not in _TERMINAL_DISPOSITIONS
        ):
            raise ValueError("closed executions require a terminal disposition")
        if (
            self.state is ToolExecutionState.HANDLER_COMPLETED
            and self.disposition is ToolExecutionDisposition.PENDING
        ):
            raise ValueError("handler_completed requires a non-pending disposition")
        required_isolation = _grant_isolation_for_tool(self.tool_name)
        if self.grant_id is not None and (
            self.permission_snapshot_id is None or self.isolation is not required_isolation
        ):
            if required_isolation is IsolationLabel.COMPUTER_USE_HOST:
                raise ValueError(
                    "computer-use execution requires a snapshot and computer_use_host label"
                )
            raise ValueError("elevated execution requires a snapshot and unconfined_host label")
        if self.isolation is IsolationLabel.UNCONFINED_HOST and self.grant_id is None:
            raise ValueError("unconfined_host execution requires a capability grant")
        if self.isolation is IsolationLabel.COMPUTER_USE_HOST and self.grant_id is None:
            raise ValueError("computer_use_host execution requires a capability grant")
        if (self.cancel_requested_at is None) != (self.cancel_request_reason is None):
            raise ValueError("cancellation request requires a bounded reason and timestamp")
        return self


class DurableApproval(ProtocolModel):
    text_safety_profile: TextSafetyProfile = TextSafetyProfile.LEGACY_STRICT
    approval_id: str
    tool_execution_id: str
    intent_hash: str
    tool_schema_digest: str
    permission_context_digest: str
    requested_scope: str = Field(min_length=1, max_length=128)
    granted_scope: str | None = Field(default=None, max_length=128)
    preview: tuple[str, ...] = ()
    preview_digest: str
    row_version: int = Field(default=1, ge=1)
    created_at: datetime = Field(default_factory=utc_now)
    expires_at: datetime
    resolution: ApprovalResolution = ApprovalResolution.PENDING
    resolved_at: datetime | None = None
    consumed_at: datetime | None = None
    command_id: str | None = None
    permission_snapshot_id: str | None = None
    grant_id: str | None = None
    isolation: IsolationLabel | None = None
    revoked_at: datetime | None = None
    revocation_reason: str | None = None

    @field_validator("approval_id")
    @classmethod
    def valid_approval_id(cls, value: str) -> str:
        return validate_prefixed_id(value, APPROVAL_ID_PREFIX)

    @field_validator("tool_execution_id")
    @classmethod
    def valid_execution_id(cls, value: str) -> str:
        return validate_prefixed_id(value, TOOL_EXECUTION_ID_PREFIX)

    @field_validator(
        "intent_hash",
        "tool_schema_digest",
        "permission_context_digest",
        "preview_digest",
    )
    @classmethod
    def valid_digest(cls, value: str) -> str:
        return _valid_digest(value)

    @field_validator("preview")
    @classmethod
    def valid_preview(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        return _bounded_preview(values)

    @field_validator("command_id")
    @classmethod
    def valid_command_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_prefixed_id(value, COMMAND_ID_PREFIX)

    @field_validator("permission_snapshot_id")
    @classmethod
    def valid_permission_snapshot_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_prefixed_id(value, PERMISSION_SNAPSHOT_ID_PREFIX)

    @field_validator("grant_id")
    @classmethod
    def valid_grant_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_prefixed_id(value, CAPABILITY_GRANT_ID_PREFIX)

    @field_validator("revocation_reason")
    @classmethod
    def valid_revocation_reason(cls, value: str | None, info) -> str | None:
        if value is None:
            return None
        require_payload_budget(
            value.encode("utf-8"), ERROR_DETAIL_MAX_BYTES, label="approval revocation reason"
        )
        refuse_secret_material(
            value,
            label="approval revocation reason",
            profile=info.data.get("text_safety_profile", "legacy_strict"),
        )
        return " ".join(value.split()) or None

    @model_validator(mode="after")
    def enforce_contract(self) -> DurableApproval:
        if self.expires_at <= self.created_at:
            raise ValueError("approval expiry must be after creation")
        if self.preview_digest != approval_preview_digest(self.preview):
            raise ValueError("approval preview digest does not match preview")
        if self.resolution is ApprovalResolution.APPROVED and not self.granted_scope:
            raise ValueError("approved approval requires a granted scope")
        if self.consumed_at is not None and self.resolution is not ApprovalResolution.APPROVED:
            raise ValueError("only an approved approval can be consumed")
        if self.grant_id is not None and (
            self.permission_snapshot_id is None
            or self.isolation
            not in {IsolationLabel.UNCONFINED_HOST, IsolationLabel.COMPUTER_USE_HOST}
        ):
            raise ValueError("elevated approval requires a snapshot and unconfined_host label")
        if self.isolation is IsolationLabel.UNCONFINED_HOST and self.grant_id is None:
            raise ValueError("unconfined_host approval requires a capability grant")
        if self.isolation is IsolationLabel.COMPUTER_USE_HOST and self.grant_id is None:
            raise ValueError("computer_use_host approval requires a capability grant")
        if (self.revoked_at is None) != (self.revocation_reason is None):
            raise ValueError("approval revocation requires a bounded reason and timestamp")
        if self.revoked_at is not None:
            if self.resolution is not ApprovalResolution.DENIED:
                raise ValueError("revoked approval must be denied")
            if self.resolved_at is None or self.consumed_at is not None:
                raise ValueError("revoked approval cannot be consumed")
        _budget_and_redact(self, APPROVAL_RECORD_MAX_BYTES, label="approval record")
        return self


def _declaration(
    name: str,
    effect: EffectClass,
    missing: MissingCompletionPolicy,
    *,
    isolation: ProcessIsolation | None = None,
    frozen: bool = False,
) -> ToolRecoveryDeclaration:
    return ToolRecoveryDeclaration(
        tool_name=name,
        effect_class=effect,
        missing_handler_completed=missing,
        process_isolation=isolation,
        requires_frozen_confinement=frozen,
    )


PRODUCTION_TOOL_DECLARATIONS: tuple[ToolRecoveryDeclaration, ...] = (
    _declaration(
        COMPUTER_ACTION_TOOL,
        EffectClass.UNCONFINED_EXTERNAL_EFFECT,
        MissingCompletionPolicy.OUTCOME_UNKNOWN,
    ),
    _declaration(
        "computer_observe", EffectClass.BOUNDED_EXTERNAL_READ, MissingCompletionPolicy.SAFE_TO_RETRY
    ),
    _declaration("ls", EffectClass.BOUNDED_READ, MissingCompletionPolicy.SAFE_TO_RETRY),
    _declaration("read", EffectClass.BOUNDED_READ, MissingCompletionPolicy.SAFE_TO_RETRY),
    _declaration("find", EffectClass.BOUNDED_READ, MissingCompletionPolicy.SAFE_TO_RETRY),
    _declaration("grep", EffectClass.BOUNDED_READ, MissingCompletionPolicy.SAFE_TO_RETRY),
    _declaration("code_symbols", EffectClass.BOUNDED_READ, MissingCompletionPolicy.SAFE_TO_RETRY),
    _declaration(
        "code_references", EffectClass.BOUNDED_READ, MissingCompletionPolicy.SAFE_TO_RETRY
    ),
    _declaration(
        "code_related_tests", EffectClass.BOUNDED_READ, MissingCompletionPolicy.SAFE_TO_RETRY
    ),
    _declaration("read_artifact", EffectClass.BOUNDED_READ, MissingCompletionPolicy.SAFE_TO_RETRY),
    _declaration(
        "workflow_draft",
        EffectClass.RECONCILEABLE_STRUCTURED_STATE_WRITE,
        MissingCompletionPolicy.SAFE_TO_RETRY,
    ),
    _declaration(
        "workflow_inspect", EffectClass.BOUNDED_READ, MissingCompletionPolicy.SAFE_TO_RETRY
    ),
    _declaration(
        "workflow_start",
        EffectClass.RECONCILEABLE_STRUCTURED_STATE_WRITE,
        MissingCompletionPolicy.SAFE_TO_RETRY,
    ),
    _declaration(
        "workflow_control",
        EffectClass.RECONCILEABLE_STRUCTURED_STATE_WRITE,
        MissingCompletionPolicy.SAFE_TO_RETRY,
    ),
    _declaration(
        "submit_node_result",
        EffectClass.BOUNDED_READ,
        MissingCompletionPolicy.SAFE_TO_RETRY,
    ),
    _declaration(
        "update_configuration",
        EffectClass.RECONCILEABLE_STRUCTURED_STATE_WRITE,
        MissingCompletionPolicy.REQUIRES_RECONCILIATION,
    ),
    _declaration(
        "manage_preferences",
        EffectClass.RECONCILEABLE_STRUCTURED_STATE_WRITE,
        MissingCompletionPolicy.REQUIRES_RECONCILIATION,
    ),
    _declaration(
        "edit",
        EffectClass.RECONCILEABLE_FILE_WRITE,
        MissingCompletionPolicy.REQUIRES_RECONCILIATION,
    ),
    _declaration(
        "write",
        EffectClass.RECONCILEABLE_FILE_WRITE,
        MissingCompletionPolicy.REQUIRES_RECONCILIATION,
    ),
    _declaration(
        "promote_sandbox_changes",
        EffectClass.RECONCILEABLE_FILE_WRITE,
        MissingCompletionPolicy.REQUIRES_RECONCILIATION,
    ),
    _declaration(
        "bash",
        EffectClass.UNCONFINED_EXTERNAL_EFFECT,
        MissingCompletionPolicy.OUTCOME_UNKNOWN,
        isolation=ProcessIsolation.HOST,
    ),
    _declaration(
        "bash",
        EffectClass.PROCESS_EFFECT_NON_DURABLE,
        MissingCompletionPolicy.OUTCOME_UNKNOWN,
        isolation=ProcessIsolation.NATIVE_SANDBOX,
    ),
    _declaration(
        "run_skill_script",
        EffectClass.PROCESS_EFFECT_NON_DURABLE,
        MissingCompletionPolicy.OUTCOME_UNKNOWN,
        frozen=True,
    ),
)

FIXTURE_TOOL_DECLARATIONS: tuple[ToolRecoveryDeclaration, ...] = (
    _declaration("calculate", EffectClass.PURE, MissingCompletionPolicy.SAFE_TO_RETRY),
    _declaration("lookup_record", EffectClass.PURE, MissingCompletionPolicy.SAFE_TO_RETRY),
)

PRODUCTION_TOOL_NAMES: frozenset[str] = frozenset(
    declaration.tool_name for declaration in PRODUCTION_TOOL_DECLARATIONS
)


def _declaration_index(
    declarations: tuple[ToolRecoveryDeclaration, ...],
) -> dict[tuple[str, ProcessIsolation | None], ToolRecoveryDeclaration]:
    index: dict[tuple[str, ProcessIsolation | None], ToolRecoveryDeclaration] = {}
    for declaration in declarations:
        key = (declaration.tool_name, declaration.process_isolation)
        if key in index:
            raise ValueError(f"duplicate tool declaration: {declaration.tool_name}")
        index[key] = declaration
    return index


_PRODUCTION_INDEX = _declaration_index(PRODUCTION_TOOL_DECLARATIONS)
_ALL_INDEX = _declaration_index(PRODUCTION_TOOL_DECLARATIONS + FIXTURE_TOOL_DECLARATIONS)


def tool_declaration(
    name: str,
    *,
    process_isolation: ProcessIsolation | None = None,
    production_only: bool = False,
) -> ToolRecoveryDeclaration:
    index = _PRODUCTION_INDEX if production_only else _ALL_INDEX
    if name in {"run_command", "bash"}:
        if process_isolation is None:
            raise UnknownToolDeclarationError("process tool declaration requires process isolation")
        key = (name, process_isolation)
        declaration = index.get(key)
        if declaration is None:
            raise UnknownToolDeclarationError(f"no durable declaration for {name}")
        return declaration
    declaration = index.get((name, None))
    if declaration is None:
        raise UnknownToolDeclarationError(f"no durable declaration for {name}")
    return declaration


def missing_declarations(
    tool_names: tuple[str, ...],
    *,
    process_isolation: ProcessIsolation = ProcessIsolation.HOST,
) -> tuple[str, ...]:
    missing: list[str] = []
    for name in tool_names:
        try:
            isolation = process_isolation if name in {"run_command", "bash"} else None
            tool_declaration(name, process_isolation=isolation, production_only=True)
        except UnknownToolDeclarationError:
            missing.append(name)
    return tuple(missing)


def assert_fresh_row_version(current: int, expected: int, *, label: str) -> None:
    if current != expected:
        raise StaleRowVersionError(f"stale {label} row version")


def transition_execution(
    execution: DurableToolExecution,
    target: ToolExecutionState,
    *,
    expected_row_version: int,
    disposition: ToolExecutionDisposition | None = None,
    now: datetime | None = None,
    approval_id: str | None = None,
    result_envelope: HandlerResultEnvelope | None = None,
    facts: DurableToolFacts | None = None,
    error_code: str | None = None,
    error_detail: str | None = None,
) -> DurableToolExecution:
    assert_fresh_row_version(execution.row_version, expected_row_version, label="tool execution")
    if (execution.state, target) not in LEGAL_EXECUTION_TRANSITIONS:
        raise ExecutionTransitionError("illegal tool execution transition")
    updates: dict[str, Any] = {
        "state": target,
        "row_version": execution.row_version + 1,
    }
    if disposition is not None:
        updates["disposition"] = disposition
    if approval_id is not None:
        updates["approval_id"] = approval_id
    if result_envelope is not None:
        updates["result_envelope"] = result_envelope
    if facts is not None:
        updates["facts"] = facts
    if error_code is not None:
        updates["error_code"] = error_code
    if error_detail is not None:
        updates["error_detail"] = error_detail
    stamp = now or utc_now()
    if target is ToolExecutionState.EXECUTING:
        updates["executing_at"] = stamp
    elif target is ToolExecutionState.HANDLER_COMPLETED:
        updates["handler_completed_at"] = stamp
        if disposition is None:
            raise ExecutionTransitionError("handler_completed requires a disposition")
    elif target is ToolExecutionState.CLOSED:
        updates["closed_at"] = stamp
        final = disposition or execution.disposition
        if final not in _TERMINAL_DISPOSITIONS:
            raise ExecutionTransitionError("closed executions require a terminal disposition")
        updates["disposition"] = final
    return execution.model_copy(update=updates)


def resolve_approval(
    approval: DurableApproval,
    *,
    approved: bool,
    expected_row_version: int,
    now: datetime,
    command_id: str | None = None,
    granted_scope: str | None = None,
) -> DurableApproval:
    assert_fresh_row_version(approval.row_version, expected_row_version, label="approval")
    if approval.consumed_at is not None:
        raise ApprovalDecisionError("approval already consumed")
    if now >= approval.expires_at:
        target = ApprovalResolution.EXPIRED
    elif approved:
        target = ApprovalResolution.APPROVED
    else:
        target = ApprovalResolution.DENIED
    if approval.resolution is not ApprovalResolution.PENDING:
        if approval.resolution is target:
            return approval
        raise ApprovalDecisionError("approval resolution mismatch")
    scope = granted_scope
    if scope is None and target is ApprovalResolution.APPROVED:
        scope = approval.requested_scope
    return approval.model_copy(
        update={
            "resolution": target,
            "resolved_at": now,
            "row_version": approval.row_version + 1,
            "command_id": command_id,
            "granted_scope": scope,
        }
    )


def consume_approval(
    approval: DurableApproval,
    *,
    expected_row_version: int,
    now: datetime,
) -> DurableApproval:
    assert_fresh_row_version(approval.row_version, expected_row_version, label="approval")
    if approval.consumed_at is not None:
        raise ApprovalDecisionError("approval already consumed")
    if approval.resolution is not ApprovalResolution.APPROVED:
        raise ApprovalDecisionError("approval is not approved")
    if now >= approval.expires_at:
        raise ApprovalDecisionError("approval expired")
    return approval.model_copy(update={"consumed_at": now, "row_version": approval.row_version + 1})


def revoke_approval(
    approval: DurableApproval,
    *,
    expected_row_version: int,
    now: datetime,
    reason: str,
) -> DurableApproval:
    assert_fresh_row_version(approval.row_version, expected_row_version, label="approval")
    if approval.revoked_at is not None:
        return approval
    if approval.resolution is not ApprovalResolution.PENDING or approval.consumed_at is not None:
        raise ApprovalDecisionError("approval is no longer pending and cannot be revoked")
    updated = approval.model_copy(
        update={
            "resolution": ApprovalResolution.DENIED,
            "resolved_at": now,
            "row_version": approval.row_version + 1,
            "revoked_at": now,
            "revocation_reason": _clean_transition_reason(
                reason, label="approval revocation", profile=approval.text_safety_profile
            ),
        }
    )
    return DurableApproval.model_validate(updated.model_dump(), strict=True)


def request_execution_cancellation(
    execution: DurableToolExecution,
    *,
    expected_row_version: int,
    now: datetime,
    reason: str,
) -> DurableToolExecution:
    assert_fresh_row_version(execution.row_version, expected_row_version, label="tool execution")
    if execution.cancel_requested_at is not None:
        return execution
    if execution.state is not ToolExecutionState.EXECUTING:
        return execution
    updated = execution.model_copy(
        update={
            "row_version": execution.row_version + 1,
            "cancel_requested_at": now,
            "cancel_request_reason": _clean_transition_reason(
                reason, label="cancellation", profile=execution.text_safety_profile
            ),
        }
    )
    return DurableToolExecution.model_validate(updated.model_dump(), strict=True)


def _clean_transition_reason(
    value: str, *, label: str, profile: TextSafetyProfile = TextSafetyProfile.LEGACY_STRICT
) -> str:
    cleaned = " ".join(value.split())
    if not cleaned:
        raise ApprovalDecisionError(f"{label} reason is empty")
    require_payload_budget(cleaned.encode("utf-8"), ERROR_DETAIL_MAX_BYTES, label=f"{label} reason")
    refuse_secret_material(cleaned, label=f"{label} reason", profile=profile)
    return cleaned


def _grant_isolation_for_tool(tool_name: str) -> IsolationLabel:
    if tool_name in COMPUTER_TOOL_NAMES:
        return IsolationLabel.COMPUTER_USE_HOST
    return IsolationLabel.UNCONFINED_HOST


def _reject_cross_capability(
    execution: DurableToolExecution, grant: CapabilityGrant | None
) -> None:
    if execution.tool_name in SHELL_TOOL_NAMES and grant is not None:
        if CapabilityName.UNCONFINED_HOST_PROCESS not in grant.capabilities:
            raise PermissionEvidenceError("computer-use grant does not authorize a host shell")
    if execution.tool_name in COMPUTER_TOOL_NAMES:
        if grant is None or CapabilityName.COMPUTER_USE_HOST not in grant.capabilities:
            raise PermissionEvidenceError("host shell grant does not authorize computer use")
        spec = computer_use_intent(execution.tool_name)
        if execution.intent.effect_class.value != spec.effect_class:
            raise PermissionEvidenceError("computer-use effect class is not admitted")
        if execution.tool_name == COMPUTER_ACTION_TOOL and not execution.intent.requires_approval:
            raise PermissionEvidenceError("computer-use action requires approval")
        if (
            execution.tool_name == COMPUTER_OBSERVE_TOOL
            and execution.intent.effect_class is not EffectClass.BOUNDED_EXTERNAL_READ
        ):
            raise PermissionEvidenceError("computer-use effect class is not admitted")


def assert_handler_may_enter(
    execution: DurableToolExecution,
    approval: DurableApproval | None,
    *,
    now: datetime,
    permission_snapshot: PermissionSnapshot | None = None,
    grant: CapabilityGrant | None = None,
) -> None:
    if execution.state is not ToolExecutionState.EXECUTING:
        raise ExecutionTransitionError("handler requires executing state")
    if execution.cancel_requested_at is not None:
        raise PermissionEvidenceError("handler cancellation has been requested")
    _reject_cross_capability(execution, grant)
    if (
        permission_snapshot is not None
        and permission_snapshot.access_scope is AccessScope.FULL_ACCESS
        and execution.tool_name in {"run_command", "bash"}
        and execution.intent.effect_class is EffectClass.UNCONFINED_EXTERNAL_EFFECT
        and execution.grant_id is None
    ):
        raise PermissionEvidenceError("Full Access Host handler requires a capability grant")
    if (
        permission_snapshot is not None
        and permission_snapshot.grant_id is not None
        and execution.tool_name in {"run_command", "bash"}
        and execution.intent.effect_class is EffectClass.UNCONFINED_EXTERNAL_EFFECT
        and execution.intent.requires_approval
        and execution.grant_id is None
    ):
        raise PermissionEvidenceError("elevated Host handler dropped capability grant evidence")
    if not execution.intent.requires_approval:
        if execution.permission_snapshot_id is not None:
            if permission_snapshot is None:
                raise PermissionEvidenceError("permission snapshot is missing")
            if permission_snapshot.permission_snapshot_id != execution.permission_snapshot_id:
                raise PermissionEvidenceError(
                    "handler permission snapshot does not match execution"
                )
            if (
                permission_snapshot.session_id != execution.session_id
                or permission_snapshot.task_run_id != execution.task_run_id
                or permission_snapshot.turn_id != execution.turn_id
                or permission_snapshot.agent_run_id != execution.agent_run_id
            ):
                raise PermissionEvidenceError("handler permission subjects are mismatched")
            if execution.grant_id is not None:
                if grant is None:
                    raise PermissionEvidenceError("capability grant is missing")
                assert_grant_snapshot_matches(
                    permission_snapshot,
                    grant,
                    now=now,
                    workspace_id=execution.workspace_id,
                    task_run_id=execution.task_run_id,
                    agent_run_id=execution.agent_run_id,
                )
        return
    if approval is None:
        raise ApprovalDecisionError("handler requires consumed approval")
    if approval.tool_execution_id != execution.tool_execution_id:
        raise ApprovalDecisionError("approval does not match execution")
    if approval.intent_hash != intent_hash(execution.intent):
        raise ApprovalDecisionError("approval intent hash mismatch")
    if approval.tool_schema_digest != execution.intent.schema_digest:
        raise ApprovalDecisionError("approval schema digest mismatch")
    if approval.permission_context_digest != execution.intent.permission_context_digest:
        raise ApprovalDecisionError("approval permission digest mismatch")
    if (
        approval.permission_snapshot_id != execution.permission_snapshot_id
        or approval.grant_id != execution.grant_id
        or approval.isolation != execution.isolation
    ):
        raise ApprovalDecisionError("approval permission evidence mismatch")
    if execution.permission_snapshot_id is not None:
        if permission_snapshot is None:
            raise PermissionEvidenceError("permission snapshot is missing")
        if permission_snapshot.permission_snapshot_id != execution.permission_snapshot_id:
            raise PermissionEvidenceError("handler permission snapshot does not match execution")
        if (
            permission_snapshot.session_id != execution.session_id
            or permission_snapshot.task_run_id != execution.task_run_id
            or permission_snapshot.turn_id != execution.turn_id
            or permission_snapshot.agent_run_id != execution.agent_run_id
        ):
            raise PermissionEvidenceError("handler permission subjects are mismatched")
        if execution.grant_id is not None:
            if grant is None:
                raise PermissionEvidenceError("elevated handler evidence is missing")
            assert_grant_snapshot_matches(
                permission_snapshot,
                grant,
                now=now,
                workspace_id=execution.workspace_id,
                task_run_id=execution.task_run_id,
                agent_run_id=execution.agent_run_id,
            )
        elif permission_snapshot.grant_id is not None:
            # A bounded external read (e.g. MCP) has its own approval. It cannot
            # consume the run's unrelated shell or desktop capability.
            if (
                execution.tool_name in SHELL_TOOL_NAMES
                or execution.tool_name in COMPUTER_TOOL_NAMES
                or execution.intent.effect_class is not EffectClass.BOUNDED_EXTERNAL_READ
                or execution.isolation is not None
            ):
                raise PermissionEvidenceError("handler dropped elevated grant evidence")
    if approval.consumed_at is None:
        raise ApprovalDecisionError("approval is not consumed")
    if approval.resolution is not ApprovalResolution.APPROVED:
        raise ApprovalDecisionError("approval is not approved")
    if now >= approval.expires_at:
        raise ApprovalDecisionError("approval expired")

"""Durable Session/Task/Turn/AgentRun contracts for Stage 4 Subplan 37.

These types are persistence-facing Core models. They do not write history and do
not depend on sqlite3. ConversationLog remains the message-grammar authority.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from morrow.core.agent_runs import (
    AgentDefinitionRef,
    MainChatWorkflowToolsetVersion,
    ProviderRuntimeSnapshot,
    WorkflowAgentRunRef,
)
from morrow.core.models import (
    SECRET_NEEDLES,
    SECRET_TOKEN_PATTERN,
    AttachmentRef,
    ModelRef,
    Profile,
    ProtocolModel,
    RunPolicy,
    utc_now,
)
from morrow.core.prompt import (
    PROMPT_MAX_PROJECT_SOURCES,
    PROMPT_MAX_PROJECT_TOTAL_BYTES,
    PROMPT_VERSION_PATTERN,
    ProjectInstructionSourceRef,
    project_source_selection_digest,
)

WORKSPACE_ID_PREFIX = "ws"
SESSION_ID_PREFIX = "ses"
TASK_RUN_ID_PREFIX = "task"
TASK_TRANSITION_ID_PREFIX = "ttr"
TASK_OUTCOME_ID_PREFIX = "out"
ARTIFACT_ID_PREFIX = "art"
TURN_ID_PREFIX = "turn"
AGENT_RUN_ID_PREFIX = "arun"
CONVERSATION_RECORD_ID_PREFIX = "rec"
COMMAND_ID_PREFIX = "cmd"
CHECKPOINT_ID_PREFIX = "chk"
CAPABILITY_GRANT_ID_PREFIX = "grt"
PERMISSION_SNAPSHOT_ID_PREFIX = "psnap"
COMPUTER_SELECTION_ID_PREFIX = "cselection"
COMPUTER_CANDIDATE_ID_PREFIX = "ccandidate"
COMPUTER_TARGET_ID_PREFIX = "ctarget"
COMPUTER_OBSERVATION_ID_PREFIX = "cobs"
COMPUTER_ELEMENT_ID_PREFIX = "celem"
COMPUTER_RUN_ID_PREFIX = "crun"
COMPUTER_PROCESS_ID_PREFIX = "cproc"
COMPUTER_WINDOW_ID_PREFIX = "cwin"

ID_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,127}$")
CLIENT_MESSAGE_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
DIGEST_PATTERN = re.compile(r"^[a-f0-9]{64}$")

CONVERSATION_RECORD_MAX_BYTES = 256 * 1024
AGENT_RUN_SNAPSHOT_MAX_BYTES = 64 * 1024
AGENT_RUN_PREFERENCE_MAX_ENTRIES = 64
AGENT_RUN_PREFERENCE_MAX_BYTES = 8 * 1024
ERROR_DETAIL_MAX_BYTES = 4 * 1024
TASK_OUTCOME_MAX_BYTES = 64 * 1024
TASK_OUTCOME_ARTIFACT_MAX_REFS = 64
_PROVIDER_RUNTIME_SECRET_NEEDLES = tuple(
    needle for needle in SECRET_NEEDLES if needle != "credential"
)


class SessionLifecycle(StrEnum):
    ACTIVE = "active"
    ARCHIVED = "archived"
    DELETED = "deleted"


class SessionHealth(StrEnum):
    OK = "ok"
    NEEDS_RECOVERY = "needs_recovery"
    QUARANTINED = "quarantined"
    READ_ONLY = "read_only"


def session_can_start_work(
    lifecycle: SessionLifecycle,
    health: SessionHealth,
) -> bool:
    """Return whether a Session may start or resume foreground Turn/TaskRun work."""

    return lifecycle is SessionLifecycle.ACTIVE and health is SessionHealth.OK


class TextSafetyProfile(StrEnum):
    LEGACY_STRICT = "legacy_strict"
    WORKFLOW_VALUE_SENSITIVE = "workflow_value_sensitive"
    COMPUTER_USE_TRANSPARENT = "computer_use_transparent"


class TaskRunPurpose(StrEnum):
    USER = "user"
    WORKFLOW_NODE = "workflow_node"


class TaskRunStatus(StrEnum):
    """Durable foreground TaskRun states owned by Subplan 40."""

    OPEN = "open"
    READY_FOR_ACCEPTANCE = "ready_for_acceptance"
    ACCEPTED = "accepted"
    CANCELLED = "cancelled"
    FAILED = "failed"
    ABANDONED = "abandoned"

    @property
    def is_terminal(self) -> bool:
        return self in {
            TaskRunStatus.ACCEPTED,
            TaskRunStatus.CANCELLED,
            TaskRunStatus.ABANDONED,
        }


TASK_TERMINAL_STATUSES = frozenset(
    {
        TaskRunStatus.ACCEPTED,
        TaskRunStatus.CANCELLED,
        TaskRunStatus.ABANDONED,
    }
)

LEGAL_TASK_TRANSITIONS: frozenset[tuple[TaskRunStatus, TaskRunStatus]] = frozenset(
    {
        (TaskRunStatus.OPEN, TaskRunStatus.READY_FOR_ACCEPTANCE),
        (TaskRunStatus.READY_FOR_ACCEPTANCE, TaskRunStatus.OPEN),
        (TaskRunStatus.READY_FOR_ACCEPTANCE, TaskRunStatus.ACCEPTED),
        (TaskRunStatus.OPEN, TaskRunStatus.CANCELLED),
        (TaskRunStatus.OPEN, TaskRunStatus.FAILED),
        (TaskRunStatus.OPEN, TaskRunStatus.ABANDONED),
        (TaskRunStatus.READY_FOR_ACCEPTANCE, TaskRunStatus.CANCELLED),
        (TaskRunStatus.READY_FOR_ACCEPTANCE, TaskRunStatus.ABANDONED),
        (TaskRunStatus.FAILED, TaskRunStatus.OPEN),
    }
)


class TaskRunTransitionError(ValueError):
    """Raised when a TaskRun state transition is not part of the contract."""


def validate_task_transition(
    current: TaskRunStatus, target: TaskRunStatus
) -> tuple[TaskRunStatus, TaskRunStatus]:
    if (current, target) not in LEGAL_TASK_TRANSITIONS:
        raise TaskRunTransitionError(
            f"illegal TaskRun transition: {current.value} -> {target.value}"
        )
    return current, target


class TaskOutcomeTrigger(StrEnum):
    ACCEPTANCE = "acceptance"
    SNAPSHOT = "snapshot"
    TERMINAL_CLOSE = "terminal_close"


class TaskOutcomeEvidenceKind(StrEnum):
    WORKFLOW_RUN = "workflow_run"
    TURN = "turn"
    CONVERSATION_RECORD = "conversation_record"
    AGENT_RUN = "agent_run"
    TOOL_EXECUTION = "tool_execution"
    TASK_TRANSITION = "task_transition"
    ARTIFACT = "artifact"
    CHECKPOINT = "checkpoint"


_OUTCOME_REFERENCE_PREFIXES = {
    TaskOutcomeEvidenceKind.WORKFLOW_RUN: "wrun",
    TaskOutcomeEvidenceKind.TURN: TURN_ID_PREFIX,
    TaskOutcomeEvidenceKind.CONVERSATION_RECORD: CONVERSATION_RECORD_ID_PREFIX,
    TaskOutcomeEvidenceKind.AGENT_RUN: AGENT_RUN_ID_PREFIX,
    TaskOutcomeEvidenceKind.TOOL_EXECUTION: "tex",
    TaskOutcomeEvidenceKind.TASK_TRANSITION: TASK_TRANSITION_ID_PREFIX,
    TaskOutcomeEvidenceKind.ARTIFACT: "art",
    TaskOutcomeEvidenceKind.CHECKPOINT: "chk",
}


class TaskOutcomeEvidenceRef(ProtocolModel):
    """A typed, opaque link to an already durable Stage 4 record."""

    kind: TaskOutcomeEvidenceKind
    reference_id: str
    role: str = Field(default="evidence", min_length=1, max_length=64)

    @field_validator("reference_id")
    @classmethod
    def valid_reference_id(cls, value: str) -> str:
        if not ID_PATTERN.match(value):
            raise ValueError("outcome evidence reference must be a bounded opaque token")
        return value

    @model_validator(mode="after")
    def matches_kind(self) -> TaskOutcomeEvidenceRef:
        expected = _OUTCOME_REFERENCE_PREFIXES[self.kind]
        validate_prefixed_id(self.reference_id, expected)
        reserved = {
            "workflow_result_snapshot": TaskOutcomeEvidenceKind.WORKFLOW_RUN,
            "workflow_ready_transition": TaskOutcomeEvidenceKind.TASK_TRANSITION,
        }
        if self.role in reserved and self.kind != reserved[self.role]:
            raise ValueError("Workflow evidence role has the wrong reference kind")
        return self


class ArtifactReference(ProtocolModel):
    """A bounded link to immutable bytes managed by the Artifact Store."""

    artifact_id: str
    role: str = Field(default="evidence", min_length=1, max_length=64)

    @field_validator("artifact_id")
    @classmethod
    def valid_artifact_id(cls, value: str) -> str:
        return validate_prefixed_id(value, ARTIFACT_ID_PREFIX)

    @field_validator("role")
    @classmethod
    def valid_role(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if not cleaned or len(cleaned) > 64:
            raise ValueError("artifact reference role must be bounded and non-empty")
        return cleaned


def _bounded_outcome_lines(
    values: tuple[str, ...], *, label: str, maximum: int = 64, line_limit: int = 512
) -> tuple[str, ...]:
    if len(values) > maximum:
        raise ValueError(f"{label} contains too many items")
    cleaned: list[str] = []
    for value in values:
        if not isinstance(value, str):
            raise ValueError(f"{label} items must be strings")
        line = " ".join(value.split())
        if line:
            cleaned.append(line[:line_limit])
    return tuple(cleaned)


class TaskOutcome(ProtocolModel):
    """Immutable, deterministic evidence emitted at an explicit milestone."""

    outcome_id: str
    text_safety_profile: TextSafetyProfile = TextSafetyProfile.LEGACY_STRICT
    workspace_id: str
    session_id: str
    task_run_id: str
    version: int = Field(ge=1)
    trigger: TaskOutcomeTrigger
    task_status: TaskRunStatus
    summary: str = Field(min_length=1, max_length=2_000)
    goal_reference: TaskOutcomeEvidenceRef | None = None
    changed_paths: tuple[str, ...] = ()
    validation_facts: tuple[str, ...] = ()
    side_effects: tuple[str, ...] = ()
    unresolved_items: tuple[str, ...] = ()
    completion_basis: tuple[str, ...] = ()
    feedback: tuple[str, ...] = ()
    evidence_refs: tuple[TaskOutcomeEvidenceRef, ...] = ()
    artifact_refs: tuple[ArtifactReference, ...] = ()
    created_at: datetime = Field(default_factory=utc_now)

    @field_validator("outcome_id")
    @classmethod
    def valid_outcome_id(cls, value: str) -> str:
        return validate_prefixed_id(value, TASK_OUTCOME_ID_PREFIX)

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

    @field_validator("summary")
    @classmethod
    def clean_summary(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("outcome summary must not be empty")
        return cleaned

    @field_validator("changed_paths")
    @classmethod
    def clean_paths(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if len(values) > 128:
            raise ValueError("outcome contains too many changed paths")
        cleaned: list[str] = []
        for value in values:
            parts = value.split("/")
            if (
                not value
                or len(value) > 512
                or value.startswith(("/", "\\"))
                or "\\" in value
                or "\x00" in value
                or any(not part or part in {".", ".."} for part in parts)
            ):
                raise ValueError("outcome paths must be bounded workspace-relative paths")
            cleaned.append(value)
        return tuple(cleaned)

    @field_validator(
        "validation_facts", "side_effects", "unresolved_items", "completion_basis", "feedback"
    )
    @classmethod
    def clean_evidence_lines(cls, values: tuple[str, ...], info) -> tuple[str, ...]:
        return _bounded_outcome_lines(values, label=info.field_name)

    @field_validator("artifact_refs")
    @classmethod
    def bounded_artifact_refs(
        cls, values: tuple[ArtifactReference, ...]
    ) -> tuple[ArtifactReference, ...]:
        if len(values) > TASK_OUTCOME_ARTIFACT_MAX_REFS:
            raise ValueError("outcome contains too many artifact references")
        seen: set[tuple[str, str]] = set()
        for value in values:
            key = (value.artifact_id, value.role)
            if key in seen:
                raise ValueError("outcome artifact references must be unique")
            seen.add(key)
        return values

    @model_validator(mode="after")
    def enforce_budget_and_redaction(self) -> TaskOutcome:
        payload = canonical_json_bytes(self.model_dump(mode="json"))
        require_payload_budget(payload, TASK_OUTCOME_MAX_BYTES, label="TaskOutcome")
        refuse_secret_material(payload, label="TaskOutcome", profile=self.text_safety_profile)
        return self


class TaskCommandDisposition(StrEnum):
    ACCEPTED = "accepted"
    REPLAY = "replay"
    CONFLICT = "conflict"


class TaskCommandReceipt(ProtocolModel):
    """Idempotency evidence for retry-sensitive foreground Task commands."""

    command_id: str
    workspace_id: str
    session_id: str
    task_run_id: str | None = None
    operation: str = Field(min_length=1, max_length=64)
    request_digest: str
    disposition: TaskCommandDisposition = TaskCommandDisposition.ACCEPTED
    result_task_run_id: str | None = None
    outcome_id: str | None = None
    task_status: TaskRunStatus | None = None
    row_version: int | None = Field(default=None, ge=1)
    created_at: datetime = Field(default_factory=utc_now)

    @field_validator("command_id")
    @classmethod
    def valid_command_id(cls, value: str) -> str:
        return validate_prefixed_id(value, COMMAND_ID_PREFIX)

    @field_validator("workspace_id")
    @classmethod
    def valid_workspace_id(cls, value: str) -> str:
        return validate_prefixed_id(value, WORKSPACE_ID_PREFIX)

    @field_validator("session_id")
    @classmethod
    def valid_session_id(cls, value: str) -> str:
        return validate_prefixed_id(value, SESSION_ID_PREFIX)

    @field_validator("task_run_id", "result_task_run_id")
    @classmethod
    def valid_optional_task_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_prefixed_id(value, TASK_RUN_ID_PREFIX)

    @field_validator("outcome_id")
    @classmethod
    def valid_optional_outcome_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_prefixed_id(value, TASK_OUTCOME_ID_PREFIX)

    @field_validator("request_digest")
    @classmethod
    def valid_request_digest(cls, value: str) -> str:
        if not DIGEST_PATTERN.match(value):
            raise ValueError("request digest must be a SHA-256 hex digest")
        return value


class TurnSubmitDisposition(StrEnum):
    ACCEPTED_OPEN = "accepted_open"
    ACCEPTED_CLOSED = "accepted_closed"
    RECOVERY = "recovery"
    CONFLICT = "conflict"


class SequenceNamespace(StrEnum):
    CONVERSATION_POSITION = "conversation_position"
    RUNTIME_EVENT_SEQUENCE = "runtime_event_sequence"
    APPLICATION_EVENT_CURSOR = "application_event_cursor"


def utf8_size(value: str | bytes) -> int:
    if isinstance(value, bytes):
        return len(value)
    return len(value.encode("utf-8"))


def canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode(
        "utf-8"
    )


def sha256_digest(value: str | bytes) -> str:
    payload = value if isinstance(value, bytes) else value.encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def derived_command_id(parent_command_id: str, scope: str) -> str:
    digest = sha256_digest(canonical_json_bytes([scope, parent_command_id]))
    return f"cmd_{scope}_{digest[:24]}"


def require_payload_budget(payload: bytes, maximum: int, *, label: str) -> bytes:
    if len(payload) > maximum:
        raise ValueError(f"{label} exceeds the durable payload budget")
    return payload


CREDENTIAL_LITERAL_PATTERN = re.compile(
    r"(?ix)(?:\b(?:gh[pousr]|github_pat|xox[baprs])-?[A-Za-z0-9_-]{12,}\b|"
    r"\bAKIA[0-9A-Z]{16}\b|\bBearer\s+[A-Za-z0-9._~+/=-]{12,}\b|"
    r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{20,})"
)

VALUE_SENSITIVE_SECRET_PATTERN = re.compile(
    r"""(?ix)
    (?:
        ["']?(?:api[_-]?key|authorization|password|credential(?:s)?)["']?
        \s*[:=]\s*["']?
        (?!redacted\b|missing\b|unavailable\b|none\b|null\b|\*{3,})
        (?P<assignment_value>[^\s"',;}]{4,})
      |
        --(?:api[-_]?key|authorization|password|credential(?:s)?)
        (?:=|\s+)
        (?!redacted\b|missing\b|unavailable\b|none\b|null\b|\*{3,})
        (?P<option_value>\S{4,})
    )
    """
)


def refuse_secret_material(
    payload: str | bytes,
    *,
    label: str,
    profile: Literal[
        "legacy_strict", "workflow_value_sensitive", "computer_use_transparent"
    ] = "legacy_strict",
) -> None:
    if profile == "computer_use_transparent":
        return
    text = payload if isinstance(payload, str) else payload.decode("utf-8")
    if profile == "workflow_value_sensitive":
        if workflow_secret_spans(text):
            raise ValueError(f"{label} cannot contain secret material")
        return
    if profile != "legacy_strict":
        raise ValueError("unknown text safety profile")
    serialized = text.casefold()
    if any(needle in serialized for needle in SECRET_NEEDLES) or SECRET_TOKEN_PATTERN.search(
        serialized
    ):
        raise ValueError(f"{label} cannot contain secret material")


def workflow_secret_spans(text: str) -> tuple[tuple[int, int], ...]:
    """Shared detection for refusal and redaction; never return the unsafe values."""
    placeholders = {"placeholder", "example", "your_api_key", "your_password", "changeme"}
    spans = [(m.start(), m.end()) for m in CREDENTIAL_LITERAL_PATTERN.finditer(text)]
    for match in VALUE_SENSITIVE_SECRET_PATTERN.finditer(text):
        group = (
            "assignment_value" if match.group("assignment_value") is not None else "option_value"
        )
        value = match.group(group).strip("\"' ").casefold()
        if value not in placeholders and not value.startswith(("$", "<", "{{")):
            spans.append(match.span(group))
    return tuple(sorted(spans))


def refuse_preview_secret_material(text: str, *, label: str) -> None:
    """Strict preview profile, centralized without changing its classification."""
    if SECRET_TOKEN_PATTERN.search(text) or VALUE_SENSITIVE_SECRET_PATTERN.search(text):
        raise ValueError(f"{label} cannot contain secret material")


def redact_workflow_text(text: str) -> tuple[str, bool]:
    """Redact only detected spans, retaining benign security vocabulary."""
    spans = workflow_secret_spans(text)
    result, cursor = [], 0
    for start, end in spans:
        if end <= cursor:
            continue
        result.extend((text[cursor : max(cursor, start)], "<redacted>"))
        cursor = end
    result.append(text[cursor:])
    return "".join(result), bool(spans)


def _refuse_provider_runtime_secrets(payload: bytes, *, label: str) -> None:
    """Strict redaction for the sanitized provider-runtime evidence subtree.

    ``credential_ref`` legitimately serializes as a typed opaque reference name
    plus a version integer and is never a secret value, so the generic needle
    scan (which rejects the word "credential" anywhere) does not apply here.
    Everything that can actually carry a secret still fails: API-key-ish
    needles and token patterns, with the endpoint already structurally
    sanitized by ``ProviderRuntimeSnapshot``.
    """
    text = payload.decode("utf-8")
    serialized = text.casefold()
    if any(
        needle in serialized for needle in _PROVIDER_RUNTIME_SECRET_NEEDLES
    ) or SECRET_TOKEN_PATTERN.search(serialized):
        raise ValueError(f"{label} cannot contain secret material")


def validate_prefixed_id(value: str, prefix: str) -> str:
    if not value or not value.strip():
        raise ValueError("identifier must not be empty")
    if not ID_PATTERN.match(value):
        raise ValueError("identifier must be a bounded opaque token")
    expected = f"{prefix}_"
    if not value.startswith(expected):
        raise ValueError("identifier prefix does not match its owner")
    remainder = value[len(expected) :]
    if not remainder:
        raise ValueError("identifier must include an opaque suffix")
    return value


class ConversationPosition(ProtocolModel):
    namespace: Literal[SequenceNamespace.CONVERSATION_POSITION] = (
        SequenceNamespace.CONVERSATION_POSITION
    )
    session_id: str
    value: int = Field(ge=0)

    @field_validator("session_id")
    @classmethod
    def valid_session_id(cls, value: str) -> str:
        return validate_prefixed_id(value, SESSION_ID_PREFIX)


class ApplicationEventCursor(ProtocolModel):
    namespace: Literal[SequenceNamespace.APPLICATION_EVENT_CURSOR] = (
        SequenceNamespace.APPLICATION_EVENT_CURSOR
    )
    value: int = Field(ge=0)


class SourceRevisionRef(ProtocolModel):
    kind: Literal[
        "global_config",
        "workspace_profile",
        "workspace_preferences",
        "session_preferences",
    ]
    revision: int = Field(ge=0)
    content_sha256: str

    @field_validator("content_sha256")
    @classmethod
    def valid_digest(cls, value: str) -> str:
        if not DIGEST_PATTERN.match(value):
            raise ValueError("source hash must be a SHA-256 hex digest")
        return value


class FrozenRunPreference(ProtocolModel):
    """One active generic Preference frozen into an AgentRun snapshot."""

    preference_id: str
    statement: str = Field(min_length=1, max_length=512)
    scope: Literal["global", "workspace", "session"]
    revision: int = Field(ge=1)
    updated_at: datetime

    @field_validator("preference_id")
    @classmethod
    def valid_preference_id(cls, value: str) -> str:
        return validate_prefixed_id(value, "pref")

    @field_validator("statement")
    @classmethod
    def clean_statement(cls, value: str) -> str:
        normalized = " ".join(value.split())
        if not normalized:
            raise ValueError("frozen Preference statement must not be empty")
        return normalized


class AgentRunSnapshot(ProtocolModel):
    """Immutable non-secret AgentRun evidence. Not a configuration authority."""

    input_attachments: tuple[AttachmentRef, ...] = Field(default=(), max_length=8)

    definition_ref: AgentDefinitionRef | None = None
    max_agent_generation_requests: int | None = Field(default=None, gt=0, strict=True)
    conversation_session_id: str | None = Field(default=None, pattern=r"^ses_[A-Za-z0-9_-]+$")
    profile: Profile | None = None
    model: ModelRef
    provider_id: str
    source_revisions: tuple[SourceRevisionRef, ...] = ()
    run_policy_digest: str
    tool_schema_digest: str
    main_chat_toolset_version: MainChatWorkflowToolsetVersion | None = None
    permission_profile_digest: str
    runtime_instance_id: str
    # Reference-only MCP evidence; full launch/tool rows stay in dedicated tables.
    mcp_run_snapshot_ids: tuple[str, ...] = ()
    memory_selection_id: str | None = None
    memory_selection_digest: str | None = None
    memory_snapshot_revision: int | None = Field(default=None, ge=0)
    frozen_preferences: tuple[FrozenRunPreference, ...] = ()
    preference_projection_digest: str = Field(default_factory=lambda: sha256_digest(""))
    preference_omitted_count: int = Field(default=0, ge=0)
    preference_source_scopes: tuple[Literal["global", "workspace", "session"], ...] = ()
    preference_refresh_status: Literal["ok", "degraded"] = "ok"
    preference_refresh_error: str | None = Field(default=None, max_length=128)
    # Skill selection/context are reference-only. Full context remains in the
    # dedicated rows and is verified when a Run projection is rebuilt.
    skill_selection_ids: tuple[str, ...] = ()
    skill_selection_digest: str | None = None
    skill_context_ids: tuple[str, ...] = ()
    skill_context_digest: str | None = None
    skill_selected_count: int = Field(default=0, ge=0)
    skill_omitted_count: int = Field(default=0, ge=0)
    skill_binding_digest: str | None = None
    skill_catalog_digest: str | None = None
    # Prompt/project-instruction evidence is reference-only.  Bodies and task text
    # remain in the in-process RunContextProjection and are never durable.
    prompt_profile_id: str | None = None
    prompt_profile_version: str | None = None
    prompt_profile_digest: str | None = None
    role_prompt_digest: str | None = None
    project_instruction_resolver_version: str | None = None
    project_instruction_sources: tuple[ProjectInstructionSourceRef, ...] = ()
    project_instruction_selection_digest: str | None = None
    provider_runtime: ProviderRuntimeSnapshot | None = None
    run_policy: RunPolicy | None = None

    @field_validator("provider_id", "runtime_instance_id")
    @classmethod
    def non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("snapshot field must not be empty")
        return value

    @field_validator("run_policy_digest", "tool_schema_digest", "permission_profile_digest")
    @classmethod
    def valid_digest(cls, value: str) -> str:
        if not DIGEST_PATTERN.match(value):
            raise ValueError("snapshot digest must be a SHA-256 hex digest")
        return value

    @field_validator("memory_selection_id")
    @classmethod
    def valid_memory_selection_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_prefixed_id(value, "msel")

    @field_validator("memory_selection_digest")
    @classmethod
    def valid_memory_selection_digest(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not DIGEST_PATTERN.match(value):
            raise ValueError("memory selection digest must be a SHA-256 hex digest")
        return value

    @field_validator("preference_projection_digest")
    @classmethod
    def valid_preference_projection_digest(cls, value: str) -> str:
        if not DIGEST_PATTERN.match(value):
            raise ValueError("Preference projection digest must be a SHA-256 hex digest")
        return value

    @field_validator("skill_selection_digest", "skill_context_digest")
    @classmethod
    def valid_skill_digest(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not DIGEST_PATTERN.match(value):
            raise ValueError("Skill evidence digest must be a SHA-256 hex digest")
        return value

    @field_validator("skill_binding_digest", "skill_catalog_digest")
    @classmethod
    def valid_skill_source_digest(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not DIGEST_PATTERN.match(value):
            raise ValueError("Skill source digest must be a SHA-256 hex digest")
        return value

    @field_validator("prompt_profile_id")
    @classmethod
    def valid_prompt_profile_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not re.fullmatch(r"^[A-Za-z][A-Za-z0-9_.:-]{0,63}$", value):
            raise ValueError("prompt profile ID is invalid")
        return value

    @field_validator("prompt_profile_version", "project_instruction_resolver_version")
    @classmethod
    def valid_prompt_version(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not PROMPT_VERSION_PATTERN.fullmatch(value):
            raise ValueError("prompt evidence version is invalid")
        return value

    @field_validator(
        "prompt_profile_digest", "role_prompt_digest", "project_instruction_selection_digest"
    )
    @classmethod
    def valid_prompt_digest(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not DIGEST_PATTERN.fullmatch(value):
            raise ValueError("prompt evidence digest must be a SHA-256 hex digest")
        return value

    @field_validator("project_instruction_sources")
    @classmethod
    def bounded_project_sources(
        cls, value: tuple[ProjectInstructionSourceRef, ...]
    ) -> tuple[ProjectInstructionSourceRef, ...]:
        if len(value) > PROMPT_MAX_PROJECT_SOURCES:
            raise ValueError("AgentRun contains too many project instruction sources")
        if len({(item.path, item.scope) for item in value}) != len(value):
            raise ValueError("AgentRun project instruction sources must be unique")
        if sum(item.byte_count for item in value) > PROMPT_MAX_PROJECT_TOTAL_BYTES:
            raise ValueError("AgentRun project instruction sources exceed the byte budget")
        order = [
            (0 if item.scope == "." else len(item.scope.split("/")), item.path) for item in value
        ]
        if order != sorted(order):
            raise ValueError("AgentRun project instruction sources are not in scope order")
        return value

    @field_validator("skill_selection_ids", "skill_context_ids")
    @classmethod
    def bounded_skill_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) > 64:
            raise ValueError("AgentRun contains too many Skill evidence references")
        if len(value) != len(set(value)):
            raise ValueError("Skill evidence references must be unique")
        if any(
            not item or len(item) > 256 or any(ch in item for ch in "\x00\r\n") for item in value
        ):
            raise ValueError("Skill evidence reference is invalid")
        return value

    @field_validator("mcp_run_snapshot_ids")
    @classmethod
    def bounded_mcp_snapshot_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) > 64 or len(value) != len(set(value)):
            raise ValueError("AgentRun MCP snapshot references must be unique and bounded")
        if any(
            not item or len(item) > 256 or any(ch in item for ch in "\x00\r\n") for item in value
        ):
            raise ValueError("AgentRun MCP snapshot reference is invalid")
        return value

    @model_validator(mode="after")
    def enforce_budget_and_redaction(self) -> AgentRunSnapshot:
        if (self.definition_ref is None) != (self.conversation_session_id is None):
            raise ValueError("Agent definition conversation evidence is incomplete")
        if self.definition_ref is None and self.max_agent_generation_requests is not None:
            raise ValueError("Agent definition request ceiling has no definition")
        memory_fields = (
            self.memory_selection_id,
            self.memory_selection_digest,
            self.memory_snapshot_revision,
        )
        if any(value is not None for value in memory_fields) and not all(
            value is not None for value in memory_fields
        ):
            raise ValueError("memory selection snapshot fields must be provided together")
        if len(self.frozen_preferences) > AGENT_RUN_PREFERENCE_MAX_ENTRIES:
            raise ValueError("AgentRun contains too many frozen Preferences")
        preference_ids = [entry.preference_id for entry in self.frozen_preferences]
        if len(preference_ids) != len(set(preference_ids)):
            raise ValueError("AgentRun frozen Preference IDs must be unique")
        scopes = tuple(
            scope
            for scope in ("global", "workspace", "session")
            if any(entry.scope == scope for entry in self.frozen_preferences)
        )
        if scopes != self.preference_source_scopes:
            raise ValueError("AgentRun Preference source scopes do not match frozen entries")
        if (self.preference_refresh_status == "degraded") != (
            self.preference_refresh_error is not None
        ):
            raise ValueError("AgentRun Preference refresh status and error must match")
        if self.skill_selected_count != len(self.skill_selection_ids):
            raise ValueError("AgentRun Skill selected count does not match references")
        if self.skill_selection_ids and self.skill_selection_digest is None:
            raise ValueError("AgentRun Skill selection digest is missing")
        if self.skill_context_ids and self.skill_context_digest is None:
            raise ValueError("AgentRun Skill context digest is missing")
        if (
            not self.skill_selection_ids
            and self.skill_selection_digest is not None
            and self.skill_omitted_count == 0
        ):
            raise ValueError("AgentRun Skill selection digest has no references")
        if not self.skill_context_ids and self.skill_context_digest is not None:
            raise ValueError("AgentRun Skill context digest has no references")
        prompt_fields = (
            self.prompt_profile_id,
            self.prompt_profile_version,
            self.prompt_profile_digest,
        )
        if any(value is not None for value in prompt_fields) and not all(
            value is not None for value in prompt_fields
        ):
            raise ValueError("AgentRun prompt profile evidence is incomplete")
        if (
            self.role_prompt_digest is not None
            or self.project_instruction_resolver_version is not None
            or self.project_instruction_sources
            or self.project_instruction_selection_digest is not None
        ) and not all(value is not None for value in prompt_fields):
            raise ValueError("AgentRun prompt evidence has no complete profile")
        if self.role_prompt_digest is not None and self.prompt_profile_id is None:
            raise ValueError("AgentRun role prompt evidence has no profile")
        if self.project_instruction_sources and (
            self.project_instruction_resolver_version is None
            or self.project_instruction_selection_digest is None
        ):
            raise ValueError("AgentRun project instruction evidence is incomplete")
        if self.project_instruction_resolver_version is not None and (
            self.project_instruction_selection_digest is None
        ):
            raise ValueError("AgentRun project instruction selection digest is missing")
        if self.project_instruction_resolver_version is None and (
            self.project_instruction_sources
            or self.project_instruction_selection_digest is not None
        ):
            raise ValueError("AgentRun project instruction resolver evidence is incomplete")
        if self.project_instruction_resolver_version is not None and (
            project_source_selection_digest(list(self.project_instruction_sources))
            != self.project_instruction_selection_digest
        ):
            raise ValueError("AgentRun project instruction selection digest is invalid")
        dumped = self.model_dump(mode="json")
        payload = canonical_json_bytes(dumped)
        require_payload_budget(payload, AGENT_RUN_SNAPSHOT_MAX_BYTES, label="AgentRun snapshot")
        if self.definition_ref is not None:
            refuse_secret_material(
                canonical_json_bytes(dumped["definition_ref"]),
                label="Agent definition reference",
                profile="workflow_value_sensitive",
            )
            dumped = {**dumped, "definition_ref": None}
            payload = canonical_json_bytes(dumped)
        if self.provider_runtime is not None:
            # The typed CredentialRef NAME legitimately serializes under
            # "credential_ref"; the generic needle scan would reject that benign
            # key. Scan the rest generically and the provider subtree with the
            # strict structural check below instead.
            stripped = dict(dumped)
            stripped["provider_runtime"] = None
            refuse_secret_material(canonical_json_bytes(stripped), label="AgentRun snapshot")
            _refuse_provider_runtime_secrets(
                canonical_json_bytes(dumped["provider_runtime"]),
                label="AgentRun provider runtime",
            )
        else:
            refuse_secret_material(payload, label="AgentRun snapshot")
        return self


class DurableSession(ProtocolModel):
    session_id: str
    workspace_id: str
    lifecycle: SessionLifecycle = SessionLifecycle.ACTIVE
    health: SessionHealth = SessionHealth.OK
    current_task_run_id: str | None = None
    conversation_position: int = Field(default=0, ge=0)
    parent_session_id: str | None = None
    parent_cut_record_id: str | None = None
    parent_cut_position: int | None = Field(default=None, ge=1)
    parent_checkpoint_id: str | None = None
    fork_reason: str | None = Field(default=None, max_length=256)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @field_validator("session_id")
    @classmethod
    def valid_session_id(cls, value: str) -> str:
        return validate_prefixed_id(value, SESSION_ID_PREFIX)

    @field_validator("workspace_id")
    @classmethod
    def valid_workspace_id(cls, value: str) -> str:
        return validate_prefixed_id(value, WORKSPACE_ID_PREFIX)

    @field_validator("current_task_run_id")
    @classmethod
    def valid_task_run_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_prefixed_id(value, TASK_RUN_ID_PREFIX)

    @field_validator("parent_session_id")
    @classmethod
    def valid_parent_session_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_prefixed_id(value, SESSION_ID_PREFIX)

    @field_validator("parent_cut_record_id")
    @classmethod
    def valid_parent_cut_record_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_prefixed_id(value, CONVERSATION_RECORD_ID_PREFIX)

    @field_validator("parent_checkpoint_id")
    @classmethod
    def valid_parent_checkpoint_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_prefixed_id(value, CHECKPOINT_ID_PREFIX)

    @field_validator("fork_reason")
    @classmethod
    def valid_fork_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("fork reason must not be empty")
        refuse_secret_material(cleaned, label="Session fork reason")
        return cleaned

    @model_validator(mode="after")
    def validate_fork_provenance(self) -> DurableSession:
        has_parent = self.parent_session_id is not None
        if has_parent != (self.parent_cut_record_id is not None):
            raise ValueError("forked Session must include parent and cut record IDs")
        if has_parent != (self.parent_cut_position is not None):
            raise ValueError("forked Session must include a parent cut position")
        if has_parent != (self.fork_reason is not None):
            raise ValueError("forked Session must include a fork reason")
        if not has_parent and self.parent_checkpoint_id is not None:
            raise ValueError("checkpoint provenance requires a parent Session")
        if not has_parent and self.fork_reason is not None:
            raise ValueError("fork reason requires a parent Session")
        if (
            self.parent_cut_position is not None
            and self.conversation_position < self.parent_cut_position
        ):
            raise ValueError("forked Session conversation position cannot precede its cut position")
        return self


class DurableTaskRun(ProtocolModel):
    task_run_id: str
    session_id: str
    workspace_id: str
    purpose: TaskRunPurpose = TaskRunPurpose.USER
    status: TaskRunStatus = TaskRunStatus.OPEN
    row_version: int = Field(default=1, ge=1)
    attempt: int = Field(default=1, ge=1)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    accepted_at: datetime | None = None
    closed_at: datetime | None = None

    @field_validator("task_run_id")
    @classmethod
    def valid_task_run_id(cls, value: str) -> str:
        return validate_prefixed_id(value, TASK_RUN_ID_PREFIX)

    @field_validator("session_id")
    @classmethod
    def valid_session_id(cls, value: str) -> str:
        return validate_prefixed_id(value, SESSION_ID_PREFIX)

    @field_validator("workspace_id")
    @classmethod
    def valid_workspace_id(cls, value: str) -> str:
        return validate_prefixed_id(value, WORKSPACE_ID_PREFIX)


class DurableTaskRunTransition(ProtocolModel):
    """Immutable audit row for one legal TaskRun transition."""

    transition_id: str
    workspace_id: str
    session_id: str
    task_run_id: str
    from_status: TaskRunStatus | None = None
    to_status: TaskRunStatus
    reason: str = Field(min_length=1, max_length=256)
    turn_id: str | None = None
    command_id: str | None = None
    attempt: int = Field(default=1, ge=1)
    created_at: datetime = Field(default_factory=utc_now)

    @field_validator("transition_id")
    @classmethod
    def valid_transition_id(cls, value: str) -> str:
        return validate_prefixed_id(value, TASK_TRANSITION_ID_PREFIX)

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
    def valid_turn_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_prefixed_id(value, TURN_ID_PREFIX)

    @field_validator("command_id")
    @classmethod
    def valid_command_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_prefixed_id(value, COMMAND_ID_PREFIX)

    @model_validator(mode="after")
    def legal_pair(self) -> DurableTaskRunTransition:
        if self.from_status is not None:
            validate_task_transition(self.from_status, self.to_status)
        elif self.to_status is not TaskRunStatus.OPEN:
            raise TaskRunTransitionError("a new TaskRun must start in open state")
        return self


class DurableTurn(ProtocolModel):
    turn_id: str
    session_id: str
    task_run_id: str
    client_message_id: str
    created_at: datetime = Field(default_factory=utc_now)

    @field_validator("turn_id")
    @classmethod
    def valid_turn_id(cls, value: str) -> str:
        return validate_prefixed_id(value, TURN_ID_PREFIX)

    @field_validator("session_id")
    @classmethod
    def valid_session_id(cls, value: str) -> str:
        return validate_prefixed_id(value, SESSION_ID_PREFIX)

    @field_validator("task_run_id")
    @classmethod
    def valid_task_run_id(cls, value: str) -> str:
        return validate_prefixed_id(value, TASK_RUN_ID_PREFIX)

    @field_validator("client_message_id")
    @classmethod
    def valid_client_message_id(cls, value: str) -> str:
        if not CLIENT_MESSAGE_ID_PATTERN.match(value):
            raise ValueError("client_message_id must be a bounded opaque command field")
        return value


class DurableConversationRecord(ProtocolModel):
    record_id: str
    session_id: str
    conversation_position: int = Field(ge=1)
    kind: Literal["message", "terminal"]
    payload: dict[str, Any]

    @field_validator("record_id")
    @classmethod
    def valid_record_id(cls, value: str) -> str:
        return validate_prefixed_id(value, CONVERSATION_RECORD_ID_PREFIX)

    @field_validator("session_id")
    @classmethod
    def valid_session_id(cls, value: str) -> str:
        return validate_prefixed_id(value, SESSION_ID_PREFIX)

    @model_validator(mode="after")
    def enforce_payload_budget(self) -> DurableConversationRecord:
        require_payload_budget(
            canonical_json_bytes(self.payload),
            CONVERSATION_RECORD_MAX_BYTES,
            label="conversation record",
        )
        return self


class ContextRunSummary(ProtocolModel):
    """Selector fields only. Frozen snapshots are read for the selected run."""

    agent_run_id: str
    session_id: str
    created_at: datetime
    title: str | None
    workflow_ref: WorkflowAgentRunRef | None = None


class DurableAgentRun(ProtocolModel):
    workflow_ref: WorkflowAgentRunRef | None = None
    agent_run_id: str
    turn_id: str
    session_id: str
    snapshot: AgentRunSnapshot
    permission_snapshot_id: str | None = None
    resume_of_agent_run_id: str | None = None
    created_at: datetime = Field(default_factory=utc_now)

    @field_validator("agent_run_id")
    @classmethod
    def valid_agent_run_id(cls, value: str) -> str:
        return validate_prefixed_id(value, AGENT_RUN_ID_PREFIX)

    @field_validator("turn_id")
    @classmethod
    def valid_turn_id(cls, value: str) -> str:
        return validate_prefixed_id(value, TURN_ID_PREFIX)

    @field_validator("session_id")
    @classmethod
    def valid_session_id(cls, value: str) -> str:
        return validate_prefixed_id(value, SESSION_ID_PREFIX)

    @field_validator("resume_of_agent_run_id")
    @classmethod
    def valid_resume_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_prefixed_id(value, AGENT_RUN_ID_PREFIX)

    @field_validator("permission_snapshot_id")
    @classmethod
    def valid_permission_snapshot_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_prefixed_id(value, PERMISSION_SNAPSHOT_ID_PREFIX)


class TurnSubmitReceipt(ProtocolModel):
    session_id: str
    client_message_id: str
    request_digest: str
    disposition: TurnSubmitDisposition
    turn_id: str | None = None
    command_id: str | None = None

    @field_validator("session_id")
    @classmethod
    def valid_session_id(cls, value: str) -> str:
        return validate_prefixed_id(value, SESSION_ID_PREFIX)

    @field_validator("client_message_id")
    @classmethod
    def valid_client_message_id(cls, value: str) -> str:
        if not CLIENT_MESSAGE_ID_PATTERN.match(value):
            raise ValueError("client_message_id must be a bounded opaque command field")
        return value

    @field_validator("request_digest")
    @classmethod
    def valid_digest(cls, value: str) -> str:
        if not DIGEST_PATTERN.match(value):
            raise ValueError("request digest must be a SHA-256 hex digest")
        return value

    @field_validator("turn_id")
    @classmethod
    def valid_turn_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_prefixed_id(value, TURN_ID_PREFIX)

    @field_validator("command_id")
    @classmethod
    def valid_command_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_prefixed_id(value, COMMAND_ID_PREFIX)

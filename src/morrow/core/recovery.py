"""Recovery reports, decisions, and the pure execution classifier.

Subplan 39 owns classification and user-guided reconciliation. The classifier is
pure over durable rows and current observations. It never infers safety from
``ToolEffect``, a missing PID, a missing temp root, elapsed time, or process
visibility.
"""

from __future__ import annotations

import errno
import os
import stat
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator

from morrow.core.domain import (
    AGENT_RUN_ID_PREFIX,
    COMMAND_ID_PREFIX,
    DIGEST_PATTERN,
    SESSION_ID_PREFIX,
    TURN_ID_PREFIX,
    WORKSPACE_ID_PREFIX,
    TextSafetyProfile,
    canonical_json_bytes,
    refuse_secret_material,
    require_payload_budget,
    sha256_digest,
    validate_prefixed_id,
)
from morrow.core.execution import (
    RECOVERY_REPORT_MAX_BYTES,
    TOOL_EXECUTION_ID_PREFIX,
    EffectClass,
    FileMutationEvidence,
    MissingCompletionPolicy,
    RecoveryClassification,
    ToolExecutionDisposition,
    ToolExecutionState,
    ToolRecoveryDeclaration,
)
from morrow.core.models import ProtocolModel, utc_now

RECOVERY_REPORT_ID_PREFIX = "rrp"
RECOVERY_ITEM_ID_PREFIX = "rit"


class RecoveryReportStatus(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"
    QUARANTINED = "quarantined"


class RecoveryDisplayState(StrEnum):
    """Stable UI states for the read-only recovery projection.

    ``checking`` and ``reconnecting`` are included in the wire contract so a
    client can render an honest transitional state without pretending that a
    recovery command has already run. Core normally returns a settled state;
    the GUI owns those two local transitions.
    """

    IDLE = "idle"
    CHECKING = "checking"
    RECONNECTING = "reconnecting"
    PAUSED = "paused"
    RESUMABLE = "resumable"
    NEEDS_REVIEW = "needs_review"
    UNKNOWN_SIDE_EFFECT = "unknown_side_effect"
    QUARANTINED = "quarantined"
    UNSUPPORTED = "unsupported"


class RecoveryOwner(StrEnum):
    """The execution owner that must receive a recovery command."""

    CHAT = "chat"
    PLANNING = "planning"
    WORKFLOW = "workflow"


class RecoveryAction(StrEnum):
    """Transport-neutral verbs advertised by ``RecoveryStatus``."""

    CHECK = "check"
    REVIEW = "review"
    RESUME = "resume"
    RESUME_WORKFLOW = "resume_workflow"
    RESUME_GENERATION = "resume_generation"
    CONTINUE = "continue"
    ACKNOWLEDGE = "acknowledge"
    ABORT = "abort"
    QUARANTINE = "quarantine"
    NEW_SESSION = "new_session"


class RecoveryResolution(StrEnum):
    """User-guided outcomes. Resume is report-level after blocking items close."""

    ACKNOWLEDGE = "acknowledge"
    RETRY = "retry"
    ABORT = "abort"
    QUARANTINE = "quarantine"
    RESUME = "resume"


class FileObservation(StrEnum):
    MATCHES_EXPECTED = "matches_expected"
    MATCHES_BEFORE = "matches_before"
    MISSING = "missing"
    THIRD_PARTY = "third_party"
    EVIDENCE_MISSING = "evidence_missing"
    STAGING_PRESENT = "staging_present"
    NOT_APPLICABLE = "not_applicable"


class RecoveryDecisionError(ValueError):
    """Illegal or conflicting recovery resolution."""

    def __init__(self, message: str, *, application_code=None) -> None:
        super().__init__(message)
        self.application_code = application_code


def _valid_digest(value: str) -> str:
    if not DIGEST_PATTERN.match(value):
        raise ValueError("value must be a SHA-256 hex digest")
    return value


class RecoveryEvidence(ProtocolModel):
    """Sanitized facts shown to the operator. Hashes are identity, not secrets."""

    execution_state: ToolExecutionState
    effect_class: EffectClass
    observation: FileObservation | None = None
    observations: tuple[FileObservation, ...] = ()
    relative_paths: tuple[str, ...] = ()
    summary: tuple[str, ...] = ()

    @field_validator("summary")
    @classmethod
    def bounded_summary(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if len(values) > 16:
            raise ValueError("recovery summary has too many lines")
        cleaned: list[str] = []
        for value in values:
            line = " ".join(value.split())
            if line:
                cleaned.append(line[:240])
        return tuple(cleaned)


class RecoveryItem(ProtocolModel):
    item_id: str
    report_id: str
    tool_execution_id: str
    tool_name: str
    classification: RecoveryClassification
    allowed_resolutions: tuple[RecoveryResolution, ...]
    evidence: RecoveryEvidence
    blocking: bool = True
    resolution: RecoveryResolution | None = None

    @field_validator("item_id")
    @classmethod
    def valid_item_id(cls, value: str) -> str:
        return validate_prefixed_id(value, RECOVERY_ITEM_ID_PREFIX)

    @field_validator("report_id")
    @classmethod
    def valid_report_id(cls, value: str) -> str:
        return validate_prefixed_id(value, RECOVERY_REPORT_ID_PREFIX)

    @field_validator("tool_execution_id")
    @classmethod
    def valid_execution_id(cls, value: str) -> str:
        return validate_prefixed_id(value, TOOL_EXECUTION_ID_PREFIX)


class RecoveryReport(ProtocolModel):
    text_safety_profile: TextSafetyProfile = TextSafetyProfile.LEGACY_STRICT
    report_id: str
    workspace_id: str
    session_id: str
    turn_id: str | None = None
    agent_run_id: str | None = None
    status: RecoveryReportStatus = RecoveryReportStatus.OPEN
    items: tuple[RecoveryItem, ...] = ()
    created_at: datetime = Field(default_factory=utc_now)
    resolved_at: datetime | None = None

    @field_validator("report_id")
    @classmethod
    def valid_report_id(cls, value: str) -> str:
        return validate_prefixed_id(value, RECOVERY_REPORT_ID_PREFIX)

    @field_validator("workspace_id")
    @classmethod
    def valid_workspace_id(cls, value: str) -> str:
        return validate_prefixed_id(value, WORKSPACE_ID_PREFIX)

    @field_validator("session_id")
    @classmethod
    def valid_session_id(cls, value: str) -> str:
        return validate_prefixed_id(value, SESSION_ID_PREFIX)

    @field_validator("turn_id")
    @classmethod
    def valid_turn_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_prefixed_id(value, TURN_ID_PREFIX)

    @field_validator("agent_run_id")
    @classmethod
    def valid_agent_run_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_prefixed_id(value, AGENT_RUN_ID_PREFIX)

    @model_validator(mode="after")
    def enforce_budget(self) -> RecoveryReport:
        payload = canonical_json_bytes(self.model_dump(mode="json"))
        require_payload_budget(payload, RECOVERY_REPORT_MAX_BYTES, label="RecoveryReport")
        refuse_secret_material(payload, label="RecoveryReport", profile=self.text_safety_profile)
        return self

    @property
    def blocking_open(self) -> tuple[RecoveryItem, ...]:
        return tuple(item for item in self.items if item.blocking and item.resolution is None)


class RecoveryCheck(ProtocolModel):
    """One readable, non-authoritative recovery check.

    The identifiers are deliberately named opaque: they are action handles,
    not display fields. The GUI must retain them only for the typed command it
    sends after the user chooses an action and must never render them as a
    report/ID form.
    """

    summary: str = Field(min_length=1, max_length=512)
    classification: str = Field(min_length=1, max_length=80)
    allowed_actions: tuple[str, ...] = Field(default=(), max_length=8)
    opaque_target: str | None = Field(default=None, max_length=128)
    opaque_item: str | None = Field(default=None, max_length=128)

    @field_validator("summary")
    @classmethod
    def clean_summary(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("recovery check summary must not be empty")
        return cleaned[:512]


class RecoveryStatus(ProtocolModel):
    """Read-only execution recovery capability projection.

    This is intentionally separate from ``RecoveryReport``. A status read may
    not create a report, restore a runtime, enqueue work, or start a driver.
    ``opaque_target`` and check handles are only echoed back to the matching
    command adapter; safe summaries are the only user-facing content.
    """

    protocol_version: int = Field(default=1, ge=1, strict=True)
    display_state: RecoveryDisplayState = RecoveryDisplayState.IDLE
    owner: RecoveryOwner | None = None
    safe_summary: str = Field(min_length=1, max_length=512)
    allowed_actions: tuple[str, ...] = Field(default=(), max_length=12)
    opaque_target: str | None = Field(default=None, max_length=128)
    opaque_target_kind: (
        Literal["agent_run", "report", "workflow_run", "planning_operation"] | None
    ) = None
    opaque_report_target: str | None = Field(default=None, max_length=128)
    decision_required: bool = False
    revision: int = Field(default=0, ge=0, strict=True)
    checks: tuple[RecoveryCheck, ...] = Field(default=(), max_length=16)

    @field_validator("safe_summary")
    @classmethod
    def clean_safe_summary(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("recovery status summary must not be empty")
        return cleaned[:512]

    @model_validator(mode="after")
    def enforce_status_budget(self) -> RecoveryStatus:
        payload = canonical_json_bytes(self.model_dump(mode="json"))
        require_payload_budget(payload, 32 * 1024, label="RecoveryStatus")
        refuse_secret_material(
            payload, label="RecoveryStatus", profile=TextSafetyProfile.LEGACY_STRICT
        )
        return self


class RecoveryReceipt(ProtocolModel):
    session_id: str
    command_id: str
    request_digest: str
    report_id: str
    item_id: str | None = None
    resolution: RecoveryResolution
    kind: Literal["accepted", "replay", "conflict"] = "accepted"

    @field_validator("session_id")
    @classmethod
    def valid_session_id(cls, value: str) -> str:
        return validate_prefixed_id(value, SESSION_ID_PREFIX)

    @field_validator("command_id")
    @classmethod
    def valid_command_id(cls, value: str) -> str:
        return validate_prefixed_id(value, COMMAND_ID_PREFIX)

    @field_validator("request_digest")
    @classmethod
    def valid_digest(cls, value: str) -> str:
        return _valid_digest(value)


def allowed_resolutions(
    classification: RecoveryClassification,
    declaration: ToolRecoveryDeclaration,
) -> tuple[RecoveryResolution, ...]:
    abortable = (RecoveryResolution.ABORT, RecoveryResolution.QUARANTINE)
    if classification is RecoveryClassification.COMPLETED:
        return (RecoveryResolution.ACKNOWLEDGE,)
    if classification is RecoveryClassification.SAFE_TO_RETRY:
        return abortable
    if classification is RecoveryClassification.NEVER_STARTED:
        if declaration.missing_handler_completed is MissingCompletionPolicy.OUTCOME_UNKNOWN:
            return (RecoveryResolution.ACKNOWLEDGE, *abortable)
        return abortable
    if classification is RecoveryClassification.REQUIRES_RECONCILIATION:
        return (RecoveryResolution.ACKNOWLEDGE, *abortable)
    return (RecoveryResolution.ACKNOWLEDGE, *abortable)


def classify_execution(
    *,
    state: ToolExecutionState,
    declaration: ToolRecoveryDeclaration,
    observations: tuple[FileObservation, ...] = (),
    disposition: ToolExecutionDisposition | None = None,
) -> RecoveryClassification:
    if disposition is ToolExecutionDisposition.UNKNOWN:
        if declaration.missing_handler_completed is MissingCompletionPolicy.REQUIRES_RECONCILIATION:
            return (
                classify_file_observations(observations)
                if observations
                else (RecoveryClassification.OUTCOME_UNKNOWN)
            )
        return RecoveryClassification.OUTCOME_UNKNOWN
    if state is ToolExecutionState.CLOSED:
        return RecoveryClassification.COMPLETED
    if state is ToolExecutionState.HANDLER_COMPLETED:
        return RecoveryClassification.COMPLETED
    if state in {ToolExecutionState.PREPARED, ToolExecutionState.AWAITING_APPROVAL}:
        return RecoveryClassification.NEVER_STARTED
    if state is not ToolExecutionState.EXECUTING:
        return RecoveryClassification.OUTCOME_UNKNOWN
    policy = declaration.missing_handler_completed
    if policy is MissingCompletionPolicy.OUTCOME_UNKNOWN:
        return RecoveryClassification.OUTCOME_UNKNOWN
    if policy is MissingCompletionPolicy.SAFE_TO_RETRY:
        return RecoveryClassification.SAFE_TO_RETRY
    if observations:
        return classify_file_observations(observations)
    return RecoveryClassification.REQUIRES_RECONCILIATION


def classify_file_observations(observations: tuple[FileObservation, ...]) -> RecoveryClassification:
    if not observations:
        return RecoveryClassification.REQUIRES_RECONCILIATION
    if any(item is FileObservation.NOT_APPLICABLE for item in observations):
        return RecoveryClassification.OUTCOME_UNKNOWN
    if all(item is FileObservation.MATCHES_EXPECTED for item in observations):
        return RecoveryClassification.COMPLETED
    if all(item is FileObservation.MATCHES_BEFORE for item in observations):
        return RecoveryClassification.SAFE_TO_RETRY
    if any(
        item
        in {
            FileObservation.THIRD_PARTY,
            FileObservation.MISSING,
            FileObservation.EVIDENCE_MISSING,
            FileObservation.STAGING_PRESENT,
        }
        for item in observations
    ):
        return RecoveryClassification.OUTCOME_UNKNOWN
    return RecoveryClassification.REQUIRES_RECONCILIATION


def _observe_staging_path(relative: object, *, root: Path) -> FileObservation | None:
    """Observe only whether a private capture entry remains; never read its body."""

    directory_flag = getattr(os, "O_DIRECTORY", 0)
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    if (
        not directory_flag
        or not no_follow
        or not isinstance(relative, str)
        or not relative
        or len(relative) > 512
        or "\x00" in relative
        or "\\" in relative
        or relative.startswith("/")
    ):
        return FileObservation.EVIDENCE_MISSING
    parts = tuple(relative.split("/"))
    if not parts or any(not part or part in {".", ".."} for part in parts):
        return FileObservation.EVIDENCE_MISSING
    root_fd: int | None = None
    parent_fd: int | None = None
    try:
        root_fd = os.open(root, os.O_RDONLY | directory_flag | no_follow)
        parent_fd = root_fd
        for part in parts[:-1]:
            try:
                next_fd = os.open(
                    part,
                    os.O_RDONLY | directory_flag | no_follow,
                    dir_fd=parent_fd,
                )
            except FileNotFoundError:
                return FileObservation.EVIDENCE_MISSING
            except OSError as exc:
                if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                    return FileObservation.THIRD_PARTY
                return FileObservation.EVIDENCE_MISSING
            if parent_fd != root_fd:
                os.close(parent_fd)
            parent_fd = next_fd
        try:
            os.stat(parts[-1], dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                return FileObservation.THIRD_PARTY
            return FileObservation.EVIDENCE_MISSING
        return FileObservation.STAGING_PRESENT
    except OSError:
        return FileObservation.EVIDENCE_MISSING
    finally:
        if parent_fd is not None and parent_fd != root_fd:
            try:
                os.close(parent_fd)
            except OSError:
                pass
        if root_fd is not None:
            try:
                os.close(root_fd)
            except OSError:
                pass


def observe_file(evidence: FileMutationEvidence, *, root: Path) -> FileObservation:
    if evidence.expected_after_sha256 is None and evidence.before_sha256 is None:
        return FileObservation.EVIDENCE_MISSING
    directory_flag = getattr(os, "O_DIRECTORY", 0)
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    non_blocking = getattr(os, "O_NONBLOCK", 0)
    relative = evidence.relative_path
    if (
        not directory_flag
        or not no_follow
        or not non_blocking
        or not isinstance(relative, str)
        or not relative
        or len(relative) > 512
        or "\x00" in relative
        or "\\" in relative
        or relative.startswith("/")
    ):
        return FileObservation.EVIDENCE_MISSING
    staging = getattr(evidence, "staging_relative_path", None)
    if staging is not None:
        staging_observation = _observe_staging_path(staging, root=root)
        if staging_observation is not None:
            return staging_observation
    parts = tuple(relative.split("/"))
    if not parts or any(not part or part in {".", ".."} for part in parts):
        return FileObservation.EVIDENCE_MISSING
    root_fd: int | None = None
    parent_fd: int | None = None
    leaf_fd: int | None = None
    try:
        root_fd = os.open(root, os.O_RDONLY | directory_flag | no_follow)
        parent_fd = root_fd
        for part in parts[:-1]:
            try:
                next_fd = os.open(
                    part,
                    os.O_RDONLY | directory_flag | no_follow,
                    dir_fd=parent_fd,
                )
            except FileNotFoundError:
                # A missing ancestor is not evidence that the leaf was deleted.
                return FileObservation.EVIDENCE_MISSING
            except OSError as exc:
                if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                    return FileObservation.THIRD_PARTY
                return FileObservation.EVIDENCE_MISSING
            if parent_fd != root_fd:
                os.close(parent_fd)
            parent_fd = next_fd
        try:
            leaf_fd = os.open(parts[-1], os.O_RDONLY | no_follow | non_blocking, dir_fd=parent_fd)
        except FileNotFoundError:
            if evidence.expected_kind == "absent":
                return FileObservation.MATCHES_EXPECTED
            if not evidence.existed_before:
                return FileObservation.MATCHES_BEFORE
            return FileObservation.MISSING
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                return FileObservation.THIRD_PARTY
            return FileObservation.EVIDENCE_MISSING
        metadata = os.fstat(leaf_fd)
        if not stat.S_ISREG(metadata.st_mode):
            return FileObservation.THIRD_PARTY
        raw_parts: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(leaf_fd, min(128 * 1024, 8 * 1024 * 1024 - total + 1))
            if not chunk:
                break
            raw_parts.append(chunk)
            total += len(chunk)
            if total > 8 * 1024 * 1024:
                return FileObservation.THIRD_PARTY
        raw = b"".join(raw_parts)
    except OSError:
        return FileObservation.EVIDENCE_MISSING
    finally:
        if leaf_fd is not None:
            try:
                os.close(leaf_fd)
            except OSError:
                pass
        if parent_fd is not None and parent_fd != root_fd:
            try:
                os.close(parent_fd)
            except OSError:
                pass
        if root_fd is not None:
            try:
                os.close(root_fd)
            except OSError:
                pass
    digest = sha256_digest(raw)
    if evidence.expected_after_sha256 is not None and digest == evidence.expected_after_sha256:
        if evidence.expected_size is not None and len(raw) != evidence.expected_size:
            return FileObservation.THIRD_PARTY
        return FileObservation.MATCHES_EXPECTED
    if evidence.before_sha256 is not None and digest == evidence.before_sha256:
        return FileObservation.MATCHES_BEFORE
    return FileObservation.THIRD_PARTY


def observe_config(
    *, source_revision: int, expected_revision: int | None, actual_revision: int | None
):
    if actual_revision is None:
        return FileObservation.EVIDENCE_MISSING
    if expected_revision is not None and actual_revision == expected_revision:
        return FileObservation.MATCHES_EXPECTED
    if actual_revision == source_revision:
        return FileObservation.MATCHES_BEFORE
    return FileObservation.THIRD_PARTY


def apply_item_resolution(item: RecoveryItem, resolution: RecoveryResolution) -> RecoveryItem:
    if item.resolution is not None:
        if item.resolution is resolution:
            return item
        raise RecoveryDecisionError("recovery resolution mismatch")
    if resolution is RecoveryResolution.RESUME:
        raise RecoveryDecisionError("resume is a report-level resolution")
    if resolution is RecoveryResolution.RETRY:
        raise RecoveryDecisionError("linked retry is not available in this recovery surface")
    if resolution not in item.allowed_resolutions:
        raise RecoveryDecisionError("recovery resolution is not allowed")
    return item.model_copy(update={"resolution": resolution})


def apply_report_resume(report: RecoveryReport, *, now: datetime | None = None) -> RecoveryReport:
    if report.status is not RecoveryReportStatus.OPEN:
        if report.status is RecoveryReportStatus.RESOLVED:
            return report
        raise RecoveryDecisionError("recovery report cannot resume")
    if report.blocking_open:
        raise RecoveryDecisionError("blocking recovery items are still open")
    stamp = now or utc_now()
    return report.model_copy(update={"status": RecoveryReportStatus.RESOLVED, "resolved_at": stamp})


def decision_digest(*, report_id: str, item_id: str | None, resolution: RecoveryResolution) -> str:
    return sha256_digest(
        canonical_json_bytes(
            {"report_id": report_id, "item_id": item_id, "resolution": resolution.value}
        )
    )

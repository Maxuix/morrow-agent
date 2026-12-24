"""Deterministic durable context checkpoints and immutable Session forks."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from morrow.application.workflows.session_ownership import SessionWorkflowOwnership
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.artifacts import ArtifactState
from morrow.core.context import (
    CONTEXT_CHECKPOINT_MAX_ARTIFACT_REFS,
    CONTEXT_CHECKPOINT_MAX_BYTES,
    CONTEXT_CHECKPOINT_MAX_RECORDS,
    CONTEXT_CHECKPOINT_MAX_SECTIONS,
    CONTEXT_SECTION_MAX_BYTES,
    CheckpointOmissionReason,
    ContextCheckpoint,
    ContextCheckpointOmission,
    ContextCheckpointSection,
    SessionLineage,
)
from morrow.core.domain import (
    CHECKPOINT_ID_PREFIX,
    DurableConversationRecord,
    DurableSession,
    SessionHealth,
    SessionLifecycle,
    canonical_json_bytes,
    redact_workflow_text,
)
from morrow.core.faults import FaultInjector, FaultPoint, NoOpFaultInjector
from morrow.core.journal import CheckpointJournalPort
from morrow.core.models import utc_now
from morrow.core.ports import IdSource
from morrow.core.store import StorageError
from morrow.runtime.conversation import ConversationSnapshot
from morrow.runtime.durable_log import conversation_record_from_durable


class ContextCheckpointError(ValueError):
    """Base error for checkpoint projection failures."""


class ContextCheckpointBudgetError(ContextCheckpointError):
    """The deterministic projection cannot fit its bounded durable envelope."""


class ContextBoundaryError(ContextCheckpointError):
    """A checkpoint or fork was requested at an illegal conversation boundary."""


def _now(clock: Callable[[], datetime] | Any | None) -> datetime:
    if clock is None:
        return utc_now()
    value = clock() if callable(clock) else clock.now()
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class ContextCheckpointService:
    """Build and durably publish a reproducible projection of closed Turns."""

    def __init__(
        self,
        journal: CheckpointJournalPort,
        *,
        workspace_id: str,
        id_source: IdSource,
        clock: Callable[[], datetime] | Any | None = None,
        faults: FaultInjector | None = None,
    ) -> None:
        self.journal = journal
        self.workspace_id = workspace_id
        self.id_source = id_source
        self.clock = clock
        self.faults = faults or NoOpFaultInjector()

    def create(
        self,
        session_id: str,
        *,
        task_run_id: str | None = None,
        source_agent_run_id: str | None = None,
        retain_recent_turns: int = 1,
        checkpoint_id: str | None = None,
        source_end_position: int | None = None,
    ) -> ContextCheckpoint:
        if retain_recent_turns < 0:
            raise ContextCheckpointError("retain_recent_turns must not be negative")
        session = self.journal.get_session(self.workspace_id, session_id)
        if session is None:
            raise ContextCheckpointError("checkpoint Session is missing")
        if session.lifecycle is SessionLifecycle.DELETED:
            raise ContextCheckpointError("deleted Session cannot be checkpointed")
        if task_run_id is None:
            task_run_id = session.current_task_run_id
        durable_records = self.journal.load_effective_records(self.workspace_id, session_id)
        if not durable_records:
            raise ContextBoundaryError("checkpoint requires at least one closed Turn")
        if source_end_position is not None and source_end_position < 2:
            raise ContextBoundaryError("checkpoint source end is invalid")
        if source_end_position is not None:
            source_records = tuple(
                record
                for record in durable_records
                if record.conversation_position < source_end_position
            )
            if (
                not source_records
                or source_records[-1].conversation_position != source_end_position - 1
                or source_records[-1].kind != "terminal"
            ):
                raise ContextBoundaryError("checkpoint source must end at a closed Turn")
        else:
            source_records = durable_records
        snapshot = ConversationSnapshot(
            records=tuple(conversation_record_from_durable(record) for record in source_records)
        )
        try:
            turns = snapshot.public_turns(require_closed=False)
        except Exception as exc:
            raise ContextBoundaryError("conversation cannot be checkpointed") from exc
        closed_turns = [turn for turn in turns if turn.is_closed]
        if not closed_turns:
            raise ContextBoundaryError("checkpoint requires at least one closed Turn")
        last_closed = closed_turns[-1]
        source_end_position = source_end_position or last_closed.terminal.sequence + 1  # type: ignore[union-attr]
        if not source_records or source_records[-1].kind != "terminal":
            raise ContextBoundaryError("checkpoint source must end at a closed Turn")

        keep_count = min(retain_recent_turns, len(closed_turns))
        retained_turns = closed_turns[-keep_count:] if keep_count else []
        retained_ids = tuple(
            record.record_id
            for turn in retained_turns
            for record in source_records
            if turn.user.sequence <= record.conversation_position < turn.terminal.sequence + 1  # type: ignore[union-attr]
        )
        if len(retained_ids) > CONTEXT_CHECKPOINT_MAX_RECORDS:
            raise ContextCheckpointBudgetError(
                "recent retained records exceed the checkpoint budget"
            )

        older_turns = closed_turns[:-keep_count] if keep_count else closed_turns
        omitted_ids = tuple(
            record.record_id
            for turn in older_turns
            for record in source_records
            if turn.user.sequence <= record.conversation_position < turn.terminal.sequence + 1  # type: ignore[union-attr]
        )
        omitted_sections: list[ContextCheckpointOmission] = []
        sections: list[ContextCheckpointSection] = []
        if older_turns:
            first = older_turns[0]
            last = older_turns[-1]
            omitted_sections.append(
                ContextCheckpointOmission(
                    reason=CheckpointOmissionReason.OLDER_TURN,
                    source_start_position=first.user.sequence,
                    source_end_position=last.terminal.sequence + 1,  # type: ignore[union-attr]
                    record_ids=omitted_ids[:CONTEXT_CHECKPOINT_MAX_RECORDS],
                )
            )
            sections.append(
                ContextCheckpointSection(
                    kind="omitted_turns",
                    content=(
                        f"closed_turns={len(older_turns)} "
                        f"tool_cycles={sum(len(turn.cycles) for turn in older_turns)} "
                        f"tool_results={sum(len(cycle.results) for turn in older_turns for cycle in turn.cycles)}"
                    ),
                    source_start_position=first.user.sequence,
                    source_end_position=last.terminal.sequence + 1,  # type: ignore[union-attr]
                )
            )
        for turn in retained_turns:
            sections.append(
                ContextCheckpointSection(
                    kind="retained_turn",
                    content=(
                        f"status=closed cycles={len(turn.cycles)} "
                        f"tool_results={sum(len(cycle.results) for cycle in turn.cycles)} "
                        f"finish={turn.terminal.finish_reason.value}"  # type: ignore[union-attr]
                    ),
                    source_start_position=turn.user.sequence,
                    source_end_position=turn.terminal.sequence + 1,  # type: ignore[union-attr]
                )
            )

        refs = self._artifact_refs(task_run_id)
        if len(refs) > CONTEXT_CHECKPOINT_MAX_ARTIFACT_REFS:
            raise ContextCheckpointBudgetError("checkpoint Artifact references exceed the budget")
        for reference in refs:
            metadata = self.journal.get_artifact(self.workspace_id, reference.artifact_id)
            if metadata is None or metadata.state is not ArtifactState.AVAILABLE:
                omitted_sections.append(
                    ContextCheckpointOmission(
                        reason=CheckpointOmissionReason.ARTIFACT_REFERENCE,
                        source_start_position=0,
                        source_end_position=source_end_position,
                    )
                )
                continue
            if metadata.excerpt:
                prefix = f"artifact_id={reference.artifact_id} role={reference.role} excerpt="
                excerpt_budget = CONTEXT_SECTION_MAX_BYTES - len(prefix.encode("utf-8"))
                excerpt = metadata.excerpt.encode("utf-8")[:excerpt_budget].decode(
                    "utf-8", errors="ignore"
                )
                sections.append(
                    ContextCheckpointSection(
                        kind="artifact_excerpt",
                        content=prefix + excerpt,
                        source_start_position=0,
                        source_end_position=source_end_position,
                        artifact_refs=(reference,),
                    )
                )
        if task_run_id is not None:
            task = self.journal.get_task_run(self.workspace_id, task_run_id)
            if task is None:
                raise ContextCheckpointError("checkpoint TaskRun is missing")
            sections.append(
                ContextCheckpointSection(
                    kind="task_state",
                    content=(
                        f"status={task.status.value} attempt={task.attempt} "
                        f"row_version={task.row_version} artifacts={len(refs)}"
                    ),
                    source_start_position=0,
                    source_end_position=source_end_position,
                )
            )

        if (
            len(sections) > CONTEXT_CHECKPOINT_MAX_SECTIONS
            or len(omitted_sections) > CONTEXT_CHECKPOINT_MAX_SECTIONS
        ):
            raise ContextCheckpointBudgetError("checkpoint section count exceeds the budget")

        created_at = _now(self.clock)
        try:
            checkpoint = ContextCheckpoint(
                checkpoint_id=checkpoint_id or self.id_source.new_id(CHECKPOINT_ID_PREFIX),
                workspace_id=self.workspace_id,
                session_id=session_id,
                task_run_id=task_run_id,
                source_agent_run_id=source_agent_run_id,
                source_start_position=0,
                source_end_record_id=source_records[-1].record_id,
                source_end_position=source_end_position,
                retained_record_ids=retained_ids,
                sections=tuple(sections),
                omitted_sections=tuple(omitted_sections),
                artifact_refs=refs,
                input_bytes=len(
                    canonical_json_bytes(
                        [record.model_dump(mode="json") for record in source_records]
                    )
                ),
                output_bytes=0,
                request_estimate_chars=0,
                created_at=created_at,
            )
        except ValueError as exc:
            raise ContextCheckpointBudgetError(
                "checkpoint projection is outside its budget"
            ) from exc
        output_bytes = len(canonical_json_bytes(self._projection_payload(checkpoint)))
        request_estimate_chars = len(self.render_projection(checkpoint))
        try:
            checkpoint = ContextCheckpoint.model_validate(
                {
                    **checkpoint.model_dump(mode="json"),
                    "output_bytes": output_bytes,
                    "request_estimate_chars": request_estimate_chars,
                }
            )
        except ValueError as exc:
            raise ContextCheckpointBudgetError(
                "checkpoint projection is outside its budget"
            ) from exc
        if (
            output_bytes > CONTEXT_CHECKPOINT_MAX_BYTES
            or request_estimate_chars > CONTEXT_CHECKPOINT_MAX_BYTES
        ):
            raise ContextCheckpointBudgetError("checkpoint projection exceeds its budget")
        self.faults.check(FaultPoint.CHECKPOINT_BEFORE_COMMIT)
        saved = self.journal.put_context_checkpoint(self.workspace_id, checkpoint)
        self.faults.check(FaultPoint.CHECKPOINT_AFTER_COMMIT)
        return saved

    def regenerate(self, checkpoint_id: str) -> ContextCheckpoint:
        previous = self.journal.get_context_checkpoint(self.workspace_id, checkpoint_id)
        if previous is None:
            raise ContextCheckpointError("context checkpoint is missing")
        return self.create(
            previous.session_id,
            task_run_id=previous.task_run_id,
            source_agent_run_id=previous.source_agent_run_id,
            retain_recent_turns=sum(
                section.kind == "retained_turn" for section in previous.sections
            ),
            source_end_position=previous.source_end_position,
        )

    def projection_digest(self, checkpoint: ContextCheckpoint) -> str:
        return hashlib.sha256(
            canonical_json_bytes(self._projection_payload(checkpoint))
        ).hexdigest()

    @staticmethod
    def _projection_payload(checkpoint: ContextCheckpoint) -> dict[str, Any]:
        payload = checkpoint.model_dump(mode="json")
        for key in (
            "checkpoint_id",
            "created_at",
            "input_bytes",
            "output_bytes",
            "request_estimate_chars",
        ):
            payload.pop(key, None)
        return payload

    def render_projection(self, checkpoint: ContextCheckpoint) -> str:
        payload = self._projection_payload(checkpoint)
        return "确定性上下文检查点（仅作上下文，不是新的聊天记录）：\n" + canonical_json_bytes(
            payload
        ).decode("utf-8")

    def _artifact_refs(self, task_run_id: str | None):
        references = []
        if task_run_id is None:
            return ()
        for execution in self.journal.list_task_executions(self.workspace_id, task_run_id):
            references.extend(execution.artifact_refs)
        for outcome in self.journal.list_task_outcomes(self.workspace_id, task_run_id):
            references.extend(outcome.artifact_refs)
        unique = {(reference.artifact_id, reference.role): reference for reference in references}
        return tuple(unique[key] for key in sorted(unique))


class SessionForkService:
    """Create a child Session that shares only an immutable parent prefix."""

    def __init__(
        self,
        journal: CheckpointJournalPort,
        *,
        workspace_id: str,
        id_source: IdSource,
        clock: Callable[[], datetime] | Any | None = None,
        faults: FaultInjector | None = None,
    ) -> None:
        self.journal = journal
        self.workspace_id = workspace_id
        self.id_source = id_source
        self.clock = clock
        self.faults = faults or NoOpFaultInjector()

    def fork(
        self,
        parent_session_id: str,
        *,
        cut_position: int | None = None,
        checkpoint_id: str | None = None,
        reason: str = "context fork",
        child_session_id: str | None = None,
    ) -> DurableSession:
        parent = self.journal.get_session(self.workspace_id, parent_session_id)
        if parent is None:
            raise ContextBoundaryError("fork parent Session is missing")
        if parent.lifecycle is SessionLifecycle.DELETED or parent.health is not SessionHealth.OK:
            raise ContextBoundaryError("fork parent Session is not healthy")
        boundary = SessionWorkflowOwnership(self.journal, self.workspace_id)
        if error := boundary.session_boundary_error(parent_session_id):
            raise ContextBoundaryError(error)
        checkpoint = None
        if checkpoint_id is not None:
            checkpoint = self.journal.get_context_checkpoint(self.workspace_id, checkpoint_id)
            if checkpoint is None or checkpoint.session_id != parent_session_id:
                raise ContextBoundaryError("fork checkpoint is invalid")
            checkpoint_cut = checkpoint.source_end_position - 1
            if cut_position is not None and cut_position != checkpoint_cut:
                raise ContextBoundaryError("fork cut does not match the checkpoint")
            cut_position = checkpoint_cut
        effective = self.journal.load_effective_records(self.workspace_id, parent_session_id)
        try:
            parent_turns = ConversationSnapshot(
                records=tuple(conversation_record_from_durable(record) for record in effective)
            ).public_turns(require_closed=False)
        except Exception as exc:
            raise ContextBoundaryError("fork parent conversation is invalid") from exc
        if parent_turns and not parent_turns[-1].is_closed:
            raise ContextBoundaryError("an open Turn must be recovered before forking")
        if cut_position is None:
            terminal_positions = [
                record.conversation_position for record in effective if record.kind == "terminal"
            ]
            if not terminal_positions:
                raise ContextBoundaryError("fork requires a closed Turn")
            cut_position = terminal_positions[-1]
        if cut_position < 1 or cut_position > len(effective):
            raise ContextBoundaryError("fork cut is outside the parent history")
        cut = effective[cut_position - 1]
        if cut.conversation_position != cut_position or cut.kind != "terminal":
            raise ContextBoundaryError("fork cut must end at a closed Turn")
        if (
            checkpoint is not None
            and checkpoint.source_end_record_id
            and cut.record_id != checkpoint.source_end_record_id
        ):
            raise ContextBoundaryError("fork checkpoint record ID does not match parent history")
        prefix = tuple(
            conversation_record_from_durable(record) for record in effective[:cut_position]
        )
        try:
            ConversationSnapshot(records=prefix).public_turns(require_closed=True)
        except Exception as exc:
            raise ContextBoundaryError("fork cut is not a legal closed Turn boundary") from exc
        child_id = child_session_id or self.id_source.new_id("ses")
        if child_id == parent_session_id:
            raise ContextBoundaryError("fork child Session must differ from its parent")
        created_at = _now(self.clock)
        lineage = SessionLineage(
            workspace_id=self.workspace_id,
            child_session_id=child_id,
            parent_session_id=parent_session_id,
            cut_record_id=cut.record_id,
            cut_position=cut_position,
            checkpoint_id=checkpoint_id,
            reason=reason,
            created_at=created_at,
        )
        child = DurableSession(
            session_id=child_id,
            workspace_id=self.workspace_id,
            conversation_position=cut_position,
            parent_session_id=parent_session_id,
            parent_cut_record_id=cut.record_id,
            parent_cut_position=cut_position,
            parent_checkpoint_id=checkpoint_id,
            fork_reason=lineage.reason,
            created_at=created_at,
            updated_at=created_at,
        )
        self.faults.check(FaultPoint.FORK_BEFORE_COMMIT)
        try:
            saved = self.journal.create_fork_session(child, lineage=lineage)
        except StorageError:
            raise
        self.faults.check(FaultPoint.FORK_AFTER_COMMIT)
        return saved


_FORK_SUMMARY_MAX_CHARS = 120


def _extract_plain_text(payload: Mapping[str, Any]) -> str:
    content = payload.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if not isinstance(part, Mapping):
                continue
            if part.get("type") != "text":
                continue
            text = part.get("text")
            if isinstance(text, str) and text:
                parts.append(text)
        return " ".join(parts)
    return ""


def _extract_turn_summary(
    records: tuple[DurableConversationRecord, ...] | list[DurableConversationRecord],
) -> tuple[str | None, str | None]:
    for record in reversed(records):
        if record.kind != "message":
            continue
        role = record.payload.get("role")
        if role not in ("assistant", "user"):
            continue
        raw_text = _extract_plain_text(record.payload)
        if not raw_text:
            continue
        redacted, _ = redact_workflow_text(raw_text)
        collapsed = " ".join(redacted.split())
        if not collapsed:
            continue
        if len(collapsed) > _FORK_SUMMARY_MAX_CHARS:
            collapsed = collapsed[: _FORK_SUMMARY_MAX_CHARS - 1] + "…"
        return collapsed, str(role)
    return None, None


def preview_fork_boundaries(journal: Any, workspace_id: str, session_id: str) -> dict[str, Any]:
    """Validate checkpoints and summarize fork boundaries in a single read snapshot."""
    if hasattr(journal, "read_snapshot"):
        return journal.read_snapshot(
            lambda txn: _preview_fork_boundaries_in_txn(txn, workspace_id, session_id)
        )
    return _preview_fork_boundaries_in_txn(journal, workspace_id, session_id)


def _preview_fork_boundaries_in_txn(txn: Any, workspace_id: str, session_id: str) -> dict[str, Any]:
    session = txn.get_session(workspace_id, session_id)
    if session is None or session.lifecycle is SessionLifecycle.DELETED:
        raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Session is missing")

    checkpoints = txn.list_context_checkpoints(workspace_id, session_id)
    effective: tuple[DurableConversationRecord, ...] = ()
    turns: tuple[Any, ...] = ()
    closed_turns_map: dict[str, tuple[int, str | None, str | None, str | None]] = {}
    history_valid = True
    history_error: str | None = None

    try:
        effective = txn.load_effective_records(workspace_id, session_id)
        snapshot = ConversationSnapshot(
            records=tuple(conversation_record_from_durable(record) for record in effective)
        )
        turns = snapshot.public_turns(require_closed=False)
    except Exception:
        history_valid = False
        history_error = "Parent conversation history is invalid"

    if history_valid:
        turn_ids = [
            turn.terminal.turn_id
            for turn in turns
            if turn.is_closed and turn.terminal is not None and turn.terminal.turn_id
        ]
        completion_fn = getattr(txn, "turn_completion_times", None)
        turn_times: dict[str, datetime] = (
            completion_fn(workspace_id, turn_ids) if callable(completion_fn) and turn_ids else {}
        )
        for turn_number, turn in enumerate(turns, start=1):
            if not turn.is_closed or turn.terminal is None:
                continue
            term_pos = turn.terminal.sequence
            if not (1 <= term_pos <= len(effective)):
                continue
            term_rec = effective[term_pos - 1]
            if term_rec.conversation_position != term_pos or term_rec.kind != "terminal":
                continue
            summary, summary_role = _extract_turn_summary(
                effective[turn.user.sequence - 1 : term_pos - 1]
            )
            completed_at = turn_times.get(turn.terminal.turn_id) if turn.terminal.turn_id else None
            boundary_at = completed_at.isoformat() if completed_at is not None else None
            closed_turns_map[term_rec.record_id] = (
                turn_number,
                summary,
                summary_role,
                boundary_at,
            )

    items: list[dict[str, Any]] = []
    for cp in checkpoints:
        valid = False
        invalid_reason: str | None = None
        turn_number: int | None = None
        summary: str | None = None
        summary_role: str | None = None
        boundary_at: str | None = None

        if not history_valid:
            invalid_reason = history_error
        else:
            cut_pos = cp.source_end_position - 1
            if not (1 <= cut_pos <= len(effective)):
                invalid_reason = "Checkpoint position is outside conversation history"
            else:
                rec = effective[cut_pos - 1]
                if rec.conversation_position != cut_pos:
                    invalid_reason = "Checkpoint position does not match conversation record"
                elif rec.kind != "terminal":
                    invalid_reason = "Checkpoint does not end at a terminal record"
                elif cp.source_end_record_id and rec.record_id != cp.source_end_record_id:
                    invalid_reason = "Checkpoint record ID does not match conversation record"
                elif rec.record_id not in closed_turns_map:
                    invalid_reason = "Checkpoint does not align with a closed turn"
                else:
                    valid = True
                    turn_number, summary, summary_role, boundary_at = closed_turns_map[
                        rec.record_id
                    ]

        items.append(
            {
                "checkpoint_id": cp.checkpoint_id,
                "source_end_position": cp.source_end_position,
                "source_end_record_id": cp.source_end_record_id,
                "turn_number": turn_number,
                "summary": summary,
                "summary_role": summary_role,
                "created_at": cp.created_at.isoformat(),
                "boundary_at": boundary_at,
                "valid": valid,
                "invalid_reason": invalid_reason,
            }
        )

    current_end: dict[str, Any] | None = None
    if history_valid and effective and (not turns or turns[-1].is_closed):
        last_rec = effective[-1]
        if last_rec.kind == "terminal" and last_rec.record_id in closed_turns_map:
            turn_number, summary, summary_role, boundary_at = closed_turns_map[last_rec.record_id]
            current_end = {
                "record_id": last_rec.record_id,
                "conversation_position": last_rec.conversation_position,
                "turn_number": turn_number,
                "summary": summary,
                "summary_role": summary_role,
                "boundary_at": boundary_at,
            }

    boundary_error = SessionWorkflowOwnership(txn, workspace_id).session_boundary_error(session_id)
    if session.health is not SessionHealth.OK:
        forkable = False
        blocked_reason: str | None = "Session requires recovery before forking"
    elif boundary_error:
        forkable = False
        blocked_reason = boundary_error
    elif not history_valid:
        forkable = False
        blocked_reason = history_error
    elif turns and not turns[-1].is_closed:
        forkable = False
        blocked_reason = "An open turn must finish before forking"
    elif not closed_turns_map:
        forkable = False
        blocked_reason = "no_closed_turn"
    else:
        forkable = True
        blocked_reason = None

    return {
        "forkable": forkable,
        "blocked_reason": blocked_reason,
        "current_end": current_end,
        "checkpoints": items,
    }


def project_session_lineage(
    txn: Any, workspace_id: str, session: DurableSession
) -> dict[str, Any] | None:
    """Project parent provenance for a forked Session without failing on missing parents."""
    if session.parent_session_id is None:
        return None
    parent = txn.get_session(workspace_id, session.parent_session_id)
    parent_exists = parent is not None and parent.lifecycle is not SessionLifecycle.DELETED
    parent_archived = bool(parent_exists and parent.lifecycle is SessionLifecycle.ARCHIVED)
    parent_title: str | None = None
    parent_available = False
    turn_number: int | None = None
    if parent_exists and parent is not None:
        metadata_ok = False
        metadata_store = getattr(txn, "session_metadata", None)
        if metadata_store is not None:
            try:
                meta = metadata_store.get(workspace_id, parent.session_id)
                title = meta.get("title") if isinstance(meta, Mapping) else None
                parent_title = title if isinstance(title, str) else None
                metadata_ok = True
            except Exception:
                parent_title = None
        else:
            metadata_ok = True
        try:
            parent_records = txn.load_effective_records(workspace_id, parent.session_id)
            parent_available = metadata_ok
            cut_pos = session.parent_cut_position
            if cut_pos is not None and 1 <= cut_pos <= len(parent_records):
                prefix = parent_records[:cut_pos]
                cut_rec = prefix[-1]
                if (
                    cut_rec.conversation_position == cut_pos
                    and cut_rec.kind == "terminal"
                    and (
                        not session.parent_cut_record_id
                        or cut_rec.record_id == session.parent_cut_record_id
                    )
                ):
                    turns = ConversationSnapshot(
                        records=tuple(conversation_record_from_durable(rec) for rec in prefix)
                    ).public_turns(require_closed=True)
                    turn_number = len(turns)
        except Exception:
            parent_available = False
            turn_number = None
    return {
        "parent_session_id": session.parent_session_id,
        "parent_title": parent_title,
        "parent_available": parent_available,
        "parent_archived": parent_archived,
        "cut_record_id": session.parent_cut_record_id,
        "cut_position": session.parent_cut_position,
        "checkpoint_id": session.parent_checkpoint_id,
        "turn_number": turn_number,
    }

"""Conversation log; the single chat-history grammar authority."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass

from pydantic import field_validator, model_validator

from morrow.core.models import (
    INTERRUPT_STOP_CODES,
    AgentStopCode,
    AssistantMessage,
    FinishReason,
    Message,
    OutputLimitCause,
    ProtocolModel,
    ToolMessage,
    ToolVisualRef,
    UserMessage,
)


class MessageRecord(ProtocolModel):
    sequence: int
    message: Message


class TurnTerminalRecord(ProtocolModel):
    sequence: int
    finish_reason: FinishReason
    interrupted_call_ids: tuple[str, ...] = ()
    stop_code: AgentStopCode | None = None
    turn_id: str | None = None
    output_limit_cause: OutputLimitCause | None = None

    @field_validator("interrupted_call_ids")
    @classmethod
    def unique_interrupted_call_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not call_id.strip() for call_id in value):
            raise ValueError("interrupted call IDs must be non-empty")
        if len(value) != len(set(value)):
            raise ValueError("interrupted call IDs must be unique")
        return value

    @model_validator(mode="after")
    def legal_stop_code(self) -> TurnTerminalRecord:
        allowed = {FinishReason.ERROR, FinishReason.INTERRUPTED}
        if self.finish_reason not in allowed and self.stop_code is not None:
            raise ValueError("only an error or interrupted terminal may contain a stop code")
        if self.finish_reason is FinishReason.INTERRUPTED and (
            self.stop_code not in INTERRUPT_STOP_CODES
        ):
            raise ValueError("an interrupted terminal records a resumable stop code")
        if (
            self.output_limit_cause is not None
            and self.stop_code is not AgentStopCode.MODEL_OUTPUT_LIMIT
        ):
            raise ValueError("output limit cause requires a model output limit stop code")
        return self


ConversationRecord = MessageRecord | TurnTerminalRecord


class ToolCycleView(ProtocolModel):
    """One accepted Assistant call batch and its ordered result records."""

    assistant: MessageRecord
    results: tuple[MessageRecord, ...]
    unresolved_call_ids: tuple[str, ...]

    @property
    def is_closed(self) -> bool:
        return not self.unresolved_call_ids

    @property
    def records(self) -> tuple[MessageRecord, ...]:
        return (self.assistant, *self.results)


class PublicTurnView(ProtocolModel):
    """A User-led public turn derived from an immutable record snapshot."""

    user: MessageRecord
    cycles: tuple[ToolCycleView, ...]
    final_assistant: MessageRecord | None = None
    terminal: TurnTerminalRecord | None = None

    @property
    def is_closed(self) -> bool:
        return self.terminal is not None

    @property
    def unresolved_call_ids(self) -> tuple[str, ...]:
        if not self.cycles:
            return ()
        return self.cycles[-1].unresolved_call_ids

    @property
    def records(self) -> tuple[ConversationRecord, ...]:
        records: list[ConversationRecord] = [self.user]
        for cycle in self.cycles:
            records.extend(cycle.records)
        if self.final_assistant is not None:
            records.append(self.final_assistant)
        if self.terminal is not None:
            records.append(self.terminal)
        return tuple(records)


class ConversationSnapshot(ProtocolModel):
    records: tuple[ConversationRecord, ...]

    def messages(self) -> tuple[Message, ...]:
        return tuple(record.message for record in self.records if isinstance(record, MessageRecord))

    def public_turns(self, *, require_closed: bool = False) -> tuple[PublicTurnView, ...]:
        return _derive_public_turns(self.records, require_closed=require_closed)


class ConversationLogError(RuntimeError):
    """Raised when history would break the public-turn grammar."""


def is_recovery_error_envelope(content: str) -> bool:
    try:
        payload = json.loads(content)
    except (TypeError, ValueError, json.JSONDecodeError):
        return False
    if not isinstance(payload, dict) or payload.get("ok") is not False:
        return False
    error = payload.get("error")
    return isinstance(error, dict) and isinstance(error.get("message"), str)


@dataclass(frozen=True)
class ConversationAppend:
    """A validated candidate that has not yet replaced the live projection."""

    added: tuple[ConversationRecord, ...]
    snapshot: ConversationSnapshot


def _derive_public_turns(
    records: tuple[ConversationRecord, ...], *, require_closed: bool
) -> tuple[PublicTurnView, ...]:
    """Validate and derive semantic turns without mutating the snapshot."""
    turns: list[PublicTurnView] = []
    user: MessageRecord | None = None
    cycles: list[ToolCycleView] = []
    final_assistant: MessageRecord | None = None
    terminal: TurnTerminalRecord | None = None
    pending_ids: list[str] = []
    seen_call_ids: set[str] = set()
    cycle_assistant: MessageRecord | None = None
    cycle_results: list[MessageRecord] = []
    previous_sequence = 0

    def close_cycle() -> None:
        nonlocal cycle_assistant, cycle_results
        if cycle_assistant is not None:
            cycles.append(
                ToolCycleView(
                    assistant=cycle_assistant,
                    results=tuple(cycle_results),
                    unresolved_call_ids=tuple(pending_ids),
                )
            )
            cycle_assistant = None
            cycle_results = []

    def close_turn() -> None:
        nonlocal user, cycles, final_assistant, terminal, seen_call_ids
        if user is None:
            raise ConversationLogError("terminal record has no opening User")
        turns.append(
            PublicTurnView(
                user=user,
                cycles=tuple(cycles),
                final_assistant=final_assistant,
                terminal=terminal,
            )
        )
        user = None
        cycles = []
        final_assistant = None
        terminal = None
        seen_call_ids = set()

    for record in records:
        if record.sequence <= previous_sequence:
            raise ConversationLogError("record sequences must be strictly increasing")
        previous_sequence = record.sequence

        if isinstance(record, TurnTerminalRecord):
            if user is None:
                raise ConversationLogError("orphan terminal record")
            if pending_ids:
                raise ConversationLogError("terminal record crosses an open ToolCycle")
            close_cycle()
            if record.finish_reason == FinishReason.STOP and final_assistant is None:
                raise ConversationLogError("completed turn requires a final no-tools Assistant")
            if record.finish_reason == FinishReason.STEERED and final_assistant is not None:
                raise ConversationLogError("steered turn cannot contain a final Assistant")
            if (
                record.finish_reason in {FinishReason.STOP, FinishReason.STEERED}
                and record.interrupted_call_ids
            ):
                raise ConversationLogError(
                    "completed or steered turn cannot contain interrupted call IDs"
                )
            if any(call_id not in seen_call_ids for call_id in record.interrupted_call_ids):
                raise ConversationLogError(
                    "terminal record contains an unknown interrupted call ID"
                )
            terminal = record
            close_turn()
            continue

        message = record.message
        if isinstance(message, UserMessage):
            if user is not None:
                raise ConversationLogError("User cannot cross an active public turn")
            user = record
            continue
        if user is None:
            raise ConversationLogError("conversation message has no opening User")
        if isinstance(message, ToolMessage):
            if not pending_ids or cycle_assistant is None:
                raise ConversationLogError("orphan or duplicate tool result")
            if message.tool_call_id != pending_ids[0]:
                raise ConversationLogError("tool results must arrive in original call order")
            pending_ids.pop(0)
            cycle_results.append(record)
            if not pending_ids:
                close_cycle()
            continue
        if not isinstance(message, AssistantMessage):
            raise ConversationLogError("System messages are not legal conversation records")
        if pending_ids:
            raise ConversationLogError("Assistant cannot cross an open ToolCycle")
        if final_assistant is not None:
            raise ConversationLogError("Assistant cannot follow the final Assistant")
        if message.tool_calls:
            ids = [call.id for call in message.tool_calls]
            if len(ids) != len(set(ids)):
                raise ConversationLogError("tool call IDs must be unique within one ToolCycle")
            seen_call_ids.update(ids)
            cycle_assistant = record
            cycle_results = []
            pending_ids = ids
        else:
            final_assistant = record

    if cycle_assistant is not None:
        close_cycle()
    if user is not None:
        if require_closed:
            raise ConversationLogError("strict conversation view contains an open public turn")
        turns.append(
            PublicTurnView(
                user=user,
                cycles=tuple(cycles),
                final_assistant=final_assistant,
                terminal=None,
            )
        )
    return tuple(turns)


class ConversationLog:
    """Controlled append-only history with one active public turn at a time."""

    def __init__(self) -> None:
        self._records: list[ConversationRecord] = []
        self._sequence = 0
        self._active = False
        self._pending_call_ids: list[str] = []
        self._turn_call_ids: set[str] = set()
        self._has_final_assistant = False
        self._pending_append: ConversationAppend | None = None

    @classmethod
    def from_snapshot(cls, snapshot: ConversationSnapshot) -> ConversationLog:
        log = cls()
        log.install_snapshot(snapshot)
        return log

    @property
    def has_active_turn(self) -> bool:
        return self._active

    @property
    def unresolved_call_ids(self) -> tuple[str, ...]:
        return tuple(self._pending_call_ids)

    def plan_begin_turn(self, user: UserMessage) -> ConversationAppend:
        if not isinstance(user, UserMessage):
            raise ConversationLogError("a turn must begin with a User")
        if self._active:
            raise ConversationLogError("a turn is already active")
        return self._plan(
            MessageRecord(sequence=self._sequence + 1, message=user),
        )

    def plan_append_assistant(self, message: AssistantMessage) -> ConversationAppend:
        if not isinstance(message, AssistantMessage):
            raise ConversationLogError("expected an Assistant message")
        if not self._active:
            raise ConversationLogError("no active turn")
        if self._pending_call_ids:
            raise ConversationLogError("cannot append Assistant while a ToolCycle is open")
        if self._has_final_assistant:
            raise ConversationLogError("cannot append after the final Assistant")
        ids = [call.id for call in message.tool_calls]
        if len(ids) != len(set(ids)):
            raise ConversationLogError("tool call IDs must be unique within one ToolCycle")
        return self._plan(
            MessageRecord(sequence=self._sequence + 1, message=message),
        )

    def plan_append_tool_result(
        self, tool_call_id: str, content: str, *, visual_refs: tuple[ToolVisualRef, ...] = ()
    ) -> ConversationAppend:
        if not self._active:
            raise ConversationLogError("no active turn")
        if not self._pending_call_ids:
            raise ConversationLogError("no unresolved tool call for this result")
        if tool_call_id != self._pending_call_ids[0]:
            raise ConversationLogError("tool results must arrive in original call order")
        return self._plan(
            MessageRecord(
                sequence=self._sequence + 1,
                message=ToolMessage(
                    tool_call_id=tool_call_id, content=content, visual_refs=visual_refs
                ),
            ),
        )

    def plan_recovery_close(
        self,
        envelopes: tuple[tuple[str, str], ...],
        reason: FinishReason | None = None,
        *,
        visual_refs_by_call: Mapping[str, tuple[ToolVisualRef, ...]] | None = None,
    ) -> ConversationAppend:
        """Close an interrupted ToolCycle with error envelopes.

        A non-success ``reason`` also writes the turn terminal (abort). Omitting
        ``reason`` leaves the turn open so recovery can resume the same Turn.
        """
        if reason is FinishReason.STOP:
            raise ConversationLogError("recovery cannot close with a successful turn")
        for _call_id, content in envelopes:
            if not is_recovery_error_envelope(content):
                raise ConversationLogError(
                    "recovery may only append interrupted or error envelopes"
                )
        scratch = ConversationLog.from_snapshot(self.snapshot())
        added: list[ConversationRecord] = []
        for call_id, content in envelopes:
            planned = scratch.plan_append_tool_result(
                call_id, content, visual_refs=(visual_refs_by_call or {}).get(call_id, ())
            )
            scratch.apply_committed(planned)
            added.extend(planned.added)
        if reason is not None:
            planned = scratch.plan_finish_turn(
                reason, interrupted_call_ids=tuple(call_id for call_id, _ in envelopes)
            )
            scratch.apply_committed(planned)
            added.extend(planned.added)
        snapshot = ConversationSnapshot(records=(*self._records, *added))
        snapshot.public_turns(require_closed=reason is not None)
        return ConversationAppend(added=tuple(added), snapshot=snapshot)

    def plan_finish_turn(
        self,
        reason: FinishReason,
        *,
        interrupted_call_ids: tuple[str, ...] = (),
        stop_code: AgentStopCode | None = None,
        turn_id: str | None = None,
        output_limit_cause: OutputLimitCause | None = None,
    ) -> ConversationAppend:
        if not self._active:
            raise ConversationLogError("no active turn")
        if self._pending_call_ids:
            raise ConversationLogError("cannot finish a turn with unresolved tool calls")
        if reason == FinishReason.STOP and not self._has_final_assistant:
            raise ConversationLogError("completed turn requires a final no-tools Assistant")
        if reason == FinishReason.STEERED and self._has_final_assistant:
            raise ConversationLogError("steered turn cannot contain a final Assistant")
        if reason in {FinishReason.STOP, FinishReason.STEERED} and interrupted_call_ids:
            raise ConversationLogError(
                "completed or steered turn cannot contain interrupted call IDs"
            )
        if len(interrupted_call_ids) != len(set(interrupted_call_ids)):
            raise ConversationLogError("interrupted call IDs must be unique")
        if any(call_id not in self._turn_call_ids for call_id in interrupted_call_ids):
            raise ConversationLogError("interrupted call IDs must belong to the active turn")
        return self._plan(
            TurnTerminalRecord(
                sequence=self._sequence + 1,
                finish_reason=reason,
                interrupted_call_ids=interrupted_call_ids,
                stop_code=stop_code,
                turn_id=turn_id,
                output_limit_cause=output_limit_cause,
            ),
        )

    def apply_committed(self, planned: ConversationAppend) -> None:
        if planned is self._pending_append:
            # Only the exact immutable append checked against this live state may skip replay.
            self._pending_append = None
            record = planned.added[0]
            self._records.append(record)
            self._sequence = record.sequence
            if isinstance(record, TurnTerminalRecord):
                self._active = False
                self._pending_call_ids = []
                self._turn_call_ids.clear()
                self._has_final_assistant = False
            elif isinstance(record.message, UserMessage):
                self._active = True
            elif isinstance(record.message, AssistantMessage):
                ids = [call.id for call in record.message.tool_calls]
                self._pending_call_ids = ids
                self._turn_call_ids.update(ids)
                self._has_final_assistant = not ids
            else:
                self._pending_call_ids.pop(0)
            return
        current = tuple(self._records)
        if planned.snapshot.records[: len(current)] != current:
            raise ConversationLogError("committed snapshot does not extend the live projection")
        if planned.snapshot.records[len(current) :] != planned.added:
            raise ConversationLogError("committed snapshot does not match the planned records")
        self.install_snapshot(planned.snapshot)

    def install_snapshot(self, snapshot: ConversationSnapshot) -> None:
        turns = snapshot.public_turns(require_closed=False)
        self._pending_append = None
        self._records = list(snapshot.records)
        self._sequence = snapshot.records[-1].sequence if snapshot.records else 0
        if turns and not turns[-1].is_closed:
            last = turns[-1]
            self._active = True
            self._has_final_assistant = last.final_assistant is not None
            self._pending_call_ids = list(last.unresolved_call_ids)
            self._turn_call_ids = set()
            for cycle in last.cycles:
                message = cycle.assistant.message
                if isinstance(message, AssistantMessage):
                    self._turn_call_ids.update(call.id for call in message.tool_calls)
        else:
            self._active = False
            self._pending_call_ids = []
            self._turn_call_ids = set()
            self._has_final_assistant = False

    def begin_turn(self, user: UserMessage) -> None:
        self.apply_committed(self.plan_begin_turn(user))

    def append_assistant(self, message: AssistantMessage) -> None:
        self.apply_committed(self.plan_append_assistant(message))

    def append_tool_result(
        self, tool_call_id: str, content: str, *, visual_refs: tuple[ToolVisualRef, ...] = ()
    ) -> None:
        self.apply_committed(
            self.plan_append_tool_result(tool_call_id, content, visual_refs=visual_refs)
        )

    def finish_turn(
        self,
        reason: FinishReason,
        *,
        interrupted_call_ids: tuple[str, ...] = (),
        stop_code: AgentStopCode | None = None,
    ) -> None:
        self.apply_committed(
            self.plan_finish_turn(
                reason,
                interrupted_call_ids=interrupted_call_ids,
                stop_code=stop_code,
            )
        )

    def snapshot(self) -> ConversationSnapshot:
        # Records are immutable and validated on append or installation.
        return ConversationSnapshot.model_construct(records=tuple(self._records))

    def messages_view(self) -> tuple[Message, ...]:
        return self.snapshot().messages()

    def reset(self) -> None:
        self.install_snapshot(ConversationSnapshot(records=()))

    def _plan(self, record: ConversationRecord) -> ConversationAppend:
        snapshot = ConversationSnapshot.model_construct(records=(*self._records, record))
        planned = ConversationAppend(added=(record,), snapshot=snapshot)
        self._pending_append = planned
        return planned

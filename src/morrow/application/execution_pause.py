"""Durable pause acceptance and continuation acceptance (P02, spec 3.1–3.2).

This service owns the pause control cycle for workflow execution:

1. A pause intent is *durably accepted* (``requested``) before anything
   quiesces; the acceptance is idempotent per ``command_id`` and rejects a
   reused id with a different payload (replay before any version check).
2. The lifecycle ``requested -> quiescing -> suspended -> resumed`` advances
   under row-version OCC; cancel is recorded as a separate fact and never
   rewrites the lifecycle to ``resumed``.
3. A continuation (resume/correction turn) is accepted atomically: the next
   segment, the resumed pause point and the command receipt commit together —
   a rollback leaves no half relationship, and a replay returns the same
   segment.

Nothing here starts or stops a driver; the scheduler wires these facts into
execution (P03/P04). This module only ever writes lane-A-owned storage.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from morrow.application.api_context import request_digest, require_command_match
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.contracts import PauseIntentFact, PauseReason
from morrow.core.execution_pause import (
    LocalTurnPauseControl,
    PauseIntentRequest,
    PauseSafetyPoint,
    TurnPauseSignal,
    WorkflowPausePoint,
)
from morrow.core.models import AgentStopCode, utc_now
from morrow.core.workflows.runs import NodeRun, WorkflowStatus
from morrow.core.workflows.segments import WorkflowNodeSegment

PAUSE_OPERATION = "workflow_execution_pause"
CONTINUATION_OPERATION = "workflow_execution_continuation"

_PAUSE_TRANSITIONS: dict[str, str] = {
    "requested": "quiescing",
    "quiescing": "suspended",
}


class ExecutionPauseService:
    """Accepts pause intents and continuation turns on the durable journal."""

    def __init__(
        self,
        journal,
        *,
        workspace_id: str,
        id_source=None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.journal = journal
        self.workspace_id = workspace_id
        self.id_source = id_source
        self.clock = clock

    # Pause intent -------------------------------------------------------------

    def accept_pause(
        self,
        request: PauseIntentRequest,
        *,
        node_run_id: str | None = None,
        segment_id: str | None = None,
        expected_run_row_version: int | None = None,
    ) -> WorkflowPausePoint:
        """Durably accept one pause intent; replay returns the stored point.

        A legal replay (same command, same payload) wins over version checks:
        an already-accepted command replays even when the run has since
        changed. A reused id with a different payload is a conflict.
        """

        def work(txn):
            existing = txn.workflows.execution_pause.find_pause_point_by_command(
                self.workspace_id, request
            )
            digest = request_digest(
                PAUSE_OPERATION,
                {
                    "owner": request.owner,
                    "owner_id": request.owner_id,
                    "reason": request.reason,
                },
            )
            receipt = txn.get_application_command_receipt(self.workspace_id, request.command_id)
            if existing is not None or receipt is not None:
                if existing is None or receipt is None:
                    raise ApplicationError(
                        ApplicationErrorCode.NEEDS_RECOVERY,
                        "pause acceptance evidence is incomplete",
                    )
                require_command_match(
                    receipt,
                    digest,
                    operation=PAUSE_OPERATION,
                    message="pause command ID was reused with a different request",
                )
                return existing
            if request.owner == "workflow_run":
                run = txn.workflows.get_run(self.workspace_id, request.owner_id)
                if run is None:
                    raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "WorkflowRun is missing")
                if expected_run_row_version is not None and (
                    run.row_version != expected_run_row_version
                ):
                    raise ApplicationError(
                        ApplicationErrorCode.STALE,
                        "Workflow run version changed; refresh and retry",
                    )
                if run.status.terminal:
                    raise ApplicationError(
                        ApplicationErrorCode.INVALID, "a terminal Workflow cannot be paused"
                    )
            generation = txn.workflows.execution_pause.next_control_generation(
                self.workspace_id, owner=request.owner, owner_id=request.owner_id
            )
            now = self.clock()
            point = WorkflowPausePoint(
                pause_point_id=self._new_id("pause"),
                workspace_id=self.workspace_id,
                fact=PauseIntentFact(
                    control_generation=generation,
                    command_id=request.command_id,
                    owner=request.owner,
                    owner_id=request.owner_id,
                    reason=request.reason,
                    lifecycle="requested",
                    requested_at=now,
                ),
                node_run_id=node_run_id,
                segment_id=segment_id,
                created_at=now,
                updated_at=now,
            )
            point = txn.workflows.execution_pause.insert_pause_point(point)
            txn.put_application_command_receipt_in_txn(
                self.workspace_id,
                self._receipt(request.command_id, PAUSE_OPERATION, digest, point),
            )
            return point

        return self.journal.transact(work)

    def advance_lifecycle(
        self,
        *,
        workflow_run_id: str,
        control_generation: int,
        target: str,
        safety: PauseSafetyPoint | None = None,
        expected_row_version: int | None = None,
    ) -> WorkflowPausePoint:
        """Move one pause cycle one step forward under OCC.

        ``requested -> quiescing -> suspended``; ``suspended`` requires the
        bounded safety point. An already-advanced cycle replays unchanged.
        """

        def work(txn):
            point = txn.workflows.execution_pause.latest_pause_point(
                self.workspace_id,
                owner="workflow_run",
                owner_id=workflow_run_id,
            )
            if point is None or point.fact.control_generation != control_generation:
                raise ApplicationError(
                    ApplicationErrorCode.NOT_FOUND,
                    "pause control generation does not exist",
                )
            if point.fact.lifecycle == "resumed":
                return point
            if point.fact.lifecycle == target:
                return point
            if expected_row_version is not None and point.row_version != expected_row_version:
                raise ApplicationError(
                    ApplicationErrorCode.STALE,
                    "pause point version changed; refresh and retry",
                )
            expected_target = _PAUSE_TRANSITIONS.get(point.fact.lifecycle)
            if expected_target is None or expected_target != target:
                raise ApplicationError(
                    ApplicationErrorCode.CONFLICT,
                    f"pause lifecycle cannot move from {point.fact.lifecycle} to {target}",
                )
            if target == "suspended" and safety is None:
                raise ApplicationError(
                    ApplicationErrorCode.INVALID,
                    "suspending a pause cycle requires the safe point facts",
                )
            now = self.clock()
            fact = point.fact.model_copy(
                update={
                    "lifecycle": target,
                    "suspended_at": now if target == "suspended" else point.fact.suspended_at,
                }
            )
            updated = point.model_copy(
                update={
                    "fact": fact,
                    "safety": safety if safety is not None else point.safety,
                    "row_version": point.row_version + 1,
                    "updated_at": now,
                }
            )
            return txn.workflows.execution_pause.save_pause_point(
                updated, expected_row_version=point.row_version
            )

        return self.journal.transact(work)

    def record_cancel(
        self,
        *,
        workflow_run_id: str,
        control_generation: int,
        cancel_command_id: str,
        reason: str | None = None,
    ) -> WorkflowPausePoint:
        """Record the separate cancel fact; the lifecycle is never rewritten."""

        def work(txn):
            point = txn.workflows.execution_pause.latest_pause_point(
                self.workspace_id,
                owner="workflow_run",
                owner_id=workflow_run_id,
            )
            if point is None or point.fact.control_generation != control_generation:
                raise ApplicationError(
                    ApplicationErrorCode.NOT_FOUND,
                    "pause control generation does not exist",
                )
            if point.cancel_command_id is not None:
                if point.cancel_command_id != cancel_command_id:
                    raise ApplicationError(
                        ApplicationErrorCode.CONFLICT,
                        "pause cycle already carries a different cancel fact",
                    )
                return point
            now = self.clock()
            updated = point.model_copy(
                update={
                    "cancel_command_id": cancel_command_id,
                    "cancel_reason": reason,
                    "cancelled_at": now,
                    "row_version": point.row_version + 1,
                    "updated_at": now,
                }
            )
            return txn.workflows.execution_pause.save_pause_point(
                updated, expected_row_version=point.row_version
            )

        return self.journal.transact(work)

    # Segments -----------------------------------------------------------------

    def record_initial_segment(
        self,
        *,
        workflow_run_id: str,
        node_run_id: str,
        leaf_session_id: str,
        leaf_task_run_id: str,
        agent_run_id: str,
        turn_id: str | None = None,
    ) -> WorkflowNodeSegment:
        """Bind a node's first execution segment idempotently (admission time)."""

        def work(txn):
            existing = txn.workflows.first_segment(self.workspace_id, node_run_id)
            if existing is not None:
                same = (
                    existing.workflow_run_id == workflow_run_id
                    and existing.agent_run_id == agent_run_id
                    and existing.leaf_session_id == leaf_session_id
                    and existing.leaf_task_run_id == leaf_task_run_id
                )
                if not same:
                    raise ApplicationError(
                        ApplicationErrorCode.CONFLICT,
                        "node already owns a different first execution segment",
                    )
                return existing
            now = self.clock()
            segment = WorkflowNodeSegment(
                segment_id=self._new_id("seg"),
                workspace_id=self.workspace_id,
                workflow_run_id=workflow_run_id,
                node_run_id=node_run_id,
                ordinal=1,
                leaf_session_id=leaf_session_id,
                leaf_task_run_id=leaf_task_run_id,
                agent_run_id=agent_run_id,
                turn_id=turn_id,
                status="active",
                created_at=now,
                updated_at=now,
            )
            return txn.workflows.append_segment(segment)

        return self.journal.transact(work)

    def insert_workflow_pause_point(
        self,
        txn,
        *,
        workflow_run_id,
        command_id,
        reason,
        suspended=False,
        id_prefix="pause",
        node_run_id=None,
        segment_id=None,
        safety=None,
        now=None,
    ):
        """Record the run's pause cycle within its owning state transition."""
        repo = txn.workflows.execution_pause
        generation = repo.next_control_generation(
            self.workspace_id, owner="workflow_run", owner_id=workflow_run_id
        )
        now = now or self.clock()
        return repo.insert_pause_point(
            WorkflowPausePoint(
                pause_point_id=f"{id_prefix}_{workflow_run_id}_{generation}",
                workspace_id=self.workspace_id,
                fact=PauseIntentFact(
                    control_generation=generation,
                    command_id=command_id,
                    owner="workflow_run",
                    owner_id=workflow_run_id,
                    reason=reason,
                    lifecycle="suspended" if suspended else "requested",
                    requested_at=now,
                    suspended_at=now if suspended else None,
                ),
                node_run_id=node_run_id,
                segment_id=segment_id,
                safety=safety,
                created_at=now,
                updated_at=now,
            )
        )

    def settle_workflow_pause(self, txn, point, segment, *, resumed):
        now = self.clock()
        fact = point.fact.model_copy(
            update={
                "lifecycle": "resumed" if resumed else "suspended",
                "suspended_at": point.fact.suspended_at or now,
                "resumed_at": now if resumed else None,
            }
        )
        txn.workflows.execution_pause.save_pause_point(
            point.model_copy(
                update={
                    "fact": fact,
                    "node_run_id": point.node_run_id or (segment.node_run_id if segment else None),
                    "segment_id": point.segment_id or (segment.segment_id if segment else None),
                    "row_version": point.row_version + 1,
                    "updated_at": now,
                }
            ),
            expected_row_version=point.row_version,
        )

    def bind_targeted_continuation(
        self, txn, point, *, command_id, text, node_run_id, segment_id, source_record_id
    ):
        """Bind the accepted input to its single suspended segment using pause OCC."""
        repo = txn.workflows.execution_pause
        repo.save_pause_point(
            point.model_copy(
                update={
                    "continuation_command_id": command_id,
                    "continuation_input": text,
                    "continuation_target_node_run_id": node_run_id,
                    "continuation_previous_segment_id": segment_id,
                    "continuation_user_record_id": source_record_id,
                    "row_version": point.row_version + 1,
                    "updated_at": self.clock(),
                }
            ),
            expected_row_version=point.row_version,
        )

    def record_chat_interruption(self, txn, *, session_id, state, terminal, now):
        repo = txn.workflows.execution_pause
        point = repo.latest_pause_point(self.workspace_id, owner="chat_turn", owner_id=session_id)
        if point is None or point.fact.lifecycle == "resumed" or point.cancelled_at is not None:
            generation = repo.next_control_generation(
                self.workspace_id, owner="chat_turn", owner_id=session_id
            )
            reason = (
                "user_interrupt"
                if terminal.stop_code is AgentStopCode.USER_PAUSE
                else "process_interrupt"
                if terminal.stop_code is AgentStopCode.PROCESS_INTERRUPTED
                else "provider_failure"
            )
            point = repo.insert_pause_point(
                WorkflowPausePoint(
                    pause_point_id=f"pause_{state.turn_id}",
                    workspace_id=self.workspace_id,
                    fact=PauseIntentFact(
                        control_generation=generation,
                        command_id=f"interrupt_{state.turn_id}",
                        owner="chat_turn",
                        owner_id=session_id,
                        reason=reason,
                        requested_at=now,
                    ),
                    created_at=now,
                    updated_at=now,
                )
            )
        requests = (
            txn.list_model_requests(self.workspace_id, state.agent_run_id)
            if state.agent_run_id
            else ()
        )
        safety = PauseSafetyPoint(
            interrupted_request_id=requests[-1].model_request_id if requests else None,
            task_run_id=state.task_run_id,
            committed_position=terminal.sequence,
            interrupted_turn_id=state.turn_id,
            interrupted_agent_run_id=state.agent_run_id,
            stop_code=terminal.stop_code,
            closed_tool_call_ids=terminal.interrupted_call_ids[:64],
        )
        repo.save_pause_point(
            point.model_copy(
                update={
                    "fact": point.fact.model_copy(
                        update={"lifecycle": "suspended", "suspended_at": now}
                    ),
                    "safety": safety,
                    "updated_at": now,
                    "row_version": point.row_version + 1,
                }
            ),
            expected_row_version=point.row_version,
        )
        txn.interactions.pause(session_id)

    def suspend_workflow_node(self, workflow_run_id: str, node: NodeRun, terminal) -> bool:
        """Close the node's active segment and suspend the pause cycle atomically.

        The interrupted Turn already committed its terminal; this records the
        bounded safe point so the run's drain can settle to ``paused`` and a
        later continuation can be accepted on the same leaf.
        """

        from morrow.core.execution_pause import PauseSafetyPoint

        def work(txn):
            point = txn.workflows.execution_pause.latest_pause_point(
                self.workspace_id,
                owner="workflow_run",
                owner_id=workflow_run_id,
            )
            if point is None:
                # A user pause accepted without a command id (run pause button)
                # leaves no pause-point row; create the cycle now so the safe
                # point and the continuation refs have a durable owner.
                from morrow.core.contracts import PauseIntentFact
                from morrow.core.execution_pause import WorkflowPausePoint

                generation = txn.workflows.execution_pause.next_control_generation(
                    self.workspace_id, owner="workflow_run", owner_id=workflow_run_id
                )
                now = self.clock()
                point = txn.workflows.execution_pause.insert_pause_point(
                    WorkflowPausePoint(
                        pause_point_id=f"pause_{workflow_run_id}_{generation}",
                        workspace_id=self.workspace_id,
                        fact=PauseIntentFact(
                            control_generation=generation,
                            command_id=f"auto_suspend_{workflow_run_id}_{generation}",
                            owner="workflow_run",
                            owner_id=workflow_run_id,
                            reason="user_interrupt",
                            lifecycle="requested",
                            requested_at=now,
                        ),
                        node_run_id=None,
                        created_at=now,
                        updated_at=now,
                    )
                )
            if point.fact.lifecycle not in ("requested", "quiescing", "suspended"):
                return False
            segment = txn.workflows.current_segment(node.node_run_id) if node.node_run_id else None
            if segment is not None and segment.status == "active":
                txn.workflows.close_segment(
                    self.workspace_id,
                    segment.segment_id,
                    status="interrupted",
                    pause_reason=point.fact.reason,
                    expected_row_version=segment.row_version,
                )
            if point.fact.lifecycle == "suspended":
                # A sibling node already carried this run-level cycle to
                # suspended. The point is a singleton, but the segment is
                # per-node: ours was closed above, so report success without
                # re-advancing the lifecycle or rewriting the recorded refs.
                return True
            if point.fact.lifecycle == "requested":
                fact = point.fact.model_copy(update={"lifecycle": "quiescing"})
                point = txn.workflows.execution_pause.save_pause_point(
                    point.model_copy(
                        update={
                            "fact": fact,
                            "row_version": point.row_version + 1,
                            "updated_at": self.clock(),
                        }
                    ),
                    expected_row_version=point.row_version,
                )
            now = self.clock()
            requests = (
                txn.list_model_requests(
                    self.workspace_id,
                    segment.agent_run_id if segment is not None else node.agent_run_id,
                )
                if (segment is not None and segment.agent_run_id) or node.agent_run_id
                else ()
            )
            safety = PauseSafetyPoint(
                stop_code=terminal.stop_code if terminal is not None else None,
                task_run_id=node.leaf_task_run_id,
                committed_position=terminal.sequence if terminal is not None else None,
                interrupted_turn_id=(
                    terminal.turn_id
                    if terminal is not None and terminal.turn_id is not None
                    else segment.turn_id
                    if segment is not None
                    else None
                ),
                interrupted_agent_run_id=(
                    segment.agent_run_id if segment is not None else node.agent_run_id
                ),
                interrupted_request_id=requests[-1].model_request_id if requests else None,
                closed_tool_call_ids=(
                    terminal.interrupted_call_ids[:64] if terminal is not None else ()
                ),
                note="segment suspended after the typed interrupted terminal",
            )
            fact = point.fact.model_copy(update={"lifecycle": "suspended", "suspended_at": now})
            txn.workflows.execution_pause.save_pause_point(
                point.model_copy(
                    update={
                        "fact": fact,
                        "safety": safety,
                        "segment_id": segment.segment_id if segment is not None else None,
                        "node_run_id": node.node_run_id,
                        "row_version": point.row_version + 1,
                        "updated_at": now,
                    }
                ),
                expected_row_version=point.row_version,
            )
            return True

        return self.journal.transact(work)

    def create_workflow_continuation_turn(self, txn, node_run_id: str, turn) -> None:
        """Insert a Turn only for the accepted continuation of a running node."""
        node = txn.workflows.get_node(self.workspace_id, node_run_id)
        run = (
            txn.workflows.get_run(self.workspace_id, node.workflow_run_id)
            if node is not None
            else None
        )
        if (
            node is None
            or node.status is not WorkflowStatus.RUNNING
            or run is None
            or run.status.terminal
        ):
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "a continuation Turn requires a running node on an active run",
            )
        point = txn.workflows.execution_pause.latest_pause_point(
            self.workspace_id, owner="workflow_run", owner_id=node.workflow_run_id
        )
        if (
            point is None
            or point.cancel_command_id is not None
            or point.fact.lifecycle not in ("suspended", "resumed")
            or point.continuation_command_id != turn.client_message_id
        ):
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "the Turn does not carry the accepted continuation command",
            )
        txn.create_workflow_continuation_turn(self.workspace_id, node_run_id, turn)

    def accept_continuation(
        self,
        *,
        command_id: str,
        workflow_run_id: str,
        node_run_id: str,
        leaf_session_id: str,
        leaf_task_run_id: str,
        agent_run_id: str,
        turn_id: str | None = None,
        pause_reason: PauseReason = "user_interrupt",
        expected_run_row_version: int | None = None,
        expected_control_generation: int | None = None,
        continuation_input: str | None = None,
    ) -> tuple[WorkflowNodeSegment, WorkflowPausePoint | None, object, bool]:
        """Accept a continuation turn atomically: segment + pause fact + receipt."""

        def work(txn):
            return accept_continuation_in_txn(
                txn,
                workspace_id=self.workspace_id,
                command_id=command_id,
                workflow_run_id=workflow_run_id,
                node_run_id=node_run_id,
                leaf_session_id=leaf_session_id,
                leaf_task_run_id=leaf_task_run_id,
                agent_run_id=agent_run_id,
                turn_id=turn_id,
                pause_reason=pause_reason,
                expected_run_row_version=expected_run_row_version,
                expected_control_generation=expected_control_generation,
                continuation_input=continuation_input,
                clock=self.clock,
                new_segment_id=lambda: self._new_id("seg"),
            )

        return self.journal.transact(work)

    def store_continuation_input(
        self,
        workflow_run_id: str,
        *,
        command_id: str,
        text: str | None = None,
    ) -> WorkflowPausePoint | None:
        """Durably bind the accepted continuation command to the pause cycle.

        Called when the resume/continuation command is accepted (text commands
        keep the raw text; button resumes pass ``None`` and the driver uses the
        deterministic continue wording). The next continuation turn consumes
        it exactly once by marking the cycle ``resumed``.
        """

        def work(txn):
            return store_continuation_input_in_txn(
                txn,
                workspace_id=self.workspace_id,
                workflow_run_id=workflow_run_id,
                command_id=command_id,
                text=text,
                clock=self.clock,
            )

        return self.journal.transact(work)

    # Chat turn owner (P03/P04 cross-lane ask from lane D) ----------------------

    def accept_chat_pause(self, session_id: str, *, command_id: str) -> WorkflowPausePoint:
        """Durably accept one chat-turn pause (owner=``chat_turn``).

        Same replay/conflict contract as the workflow pause: a legal replay
        returns the stored cycle, a reused id with a different payload is a
        conflict. The caller wakes the running chat drive through
        ``ChatTurnPauseControl.interrupt`` after this commits.
        """
        return self.accept_pause(
            PauseIntentRequest(
                command_id=command_id,
                owner="chat_turn",
                owner_id=session_id,
                reason="user_interrupt",
            )
        )

    def chat_pause_point(self, session_id: str) -> WorkflowPausePoint | None:
        return self.journal.workflows.execution_pause.latest_pause_point(
            self.workspace_id, owner="chat_turn", owner_id=session_id
        )

    def settle_chat_pause(self, session_id: str) -> WorkflowPausePoint | None:
        """Advance the open chat pause cycle to ``suspended`` (bounded note).

        Called by the chat drive wrapper once the interrupted turn has
        settled; a cycle already past ``suspended`` replays unchanged.
        """
        point = self.chat_pause_point(session_id)
        if point is None or point.fact.lifecycle not in ("requested", "quiescing"):
            return point
        now = self.clock()
        fact = point.fact.model_copy(update={"lifecycle": "suspended", "suspended_at": now})
        return self.journal.workflows.execution_pause.save_pause_point(
            point.model_copy(
                update={
                    "fact": fact,
                    "safety": PauseSafetyPoint(
                        note="chat turn suspended after the typed interrupted terminal"
                    ),
                    "row_version": point.row_version + 1,
                    "updated_at": now,
                }
            ),
            expected_row_version=point.row_version,
        )

    def resume_chat_pause(self, session_id: str, *, command_id: str | None = None):
        """Mark the chat pause cycle ``resumed``; idempotent per command."""
        point = self.chat_pause_point(session_id)
        if point is None or point.fact.lifecycle == "resumed":
            return point
        if point.cancel_command_id is not None:
            raise ApplicationError(
                ApplicationErrorCode.INVALID, "a cancelled pause cycle cannot be resumed"
            )
        now = self.clock()
        fact = point.fact.model_copy(update={"lifecycle": "resumed", "resumed_at": now})
        return self.journal.workflows.execution_pause.save_pause_point(
            point.model_copy(
                update={
                    "fact": fact,
                    "continuation_command_id": command_id or point.continuation_command_id,
                    "row_version": point.row_version + 1,
                    "updated_at": now,
                }
            ),
            expected_row_version=point.row_version,
        )

    def _receipt(self, command_id, operation, digest, target):
        from morrow.core.application import ApplicationCommandReceipt

        now = self.clock()
        return ApplicationCommandReceipt(
            command_id=command_id,
            workspace_id=self.workspace_id,
            operation=operation,
            request_digest=digest,
            result_kind="workflow_node_segment"
            if operation == CONTINUATION_OPERATION
            else "workflow_pause_point",
            result_id=(
                target.segment_id if operation == CONTINUATION_OPERATION else target.pause_point_id
            ),
            created_at=now,
        )

    def _new_id(self, prefix: str) -> str:
        if self.id_source is not None:
            return self.id_source.new_id(prefix)
        from morrow.runtime.ids import RandomIdSource

        return RandomIdSource().new_id(prefix)


def _continuation_receipt_id(command_id: str, node_run_id: str) -> str:
    digest = request_digest(
        CONTINUATION_OPERATION, {"command_id": command_id, "node_run_id": node_run_id}
    )
    return f"cmd_seg_{digest}"


def accept_continuation_in_txn(
    txn,
    *,
    workspace_id: str,
    command_id: str,
    workflow_run_id: str,
    node_run_id: str,
    leaf_session_id: str,
    leaf_task_run_id: str,
    agent_run_id: str,
    turn_id: str | None = None,
    pause_reason: PauseReason = "user_interrupt",
    expected_run_row_version: int | None = None,
    expected_control_generation: int | None = None,
    continuation_input: str | None = None,
    clock: Callable[[], datetime] = utc_now,
    new_segment_id: Callable[[], str] | None = None,
) -> tuple[WorkflowNodeSegment, WorkflowPausePoint | None, object, bool]:
    """Bind the next execution segment inside the caller's transaction.

    Runs inside the continuation Turn's admission transaction when invoked
    through the workflow leaf hooks, so the segment, the resumed pause cycle
    and the command receipt commit atomically with the new Turn/AgentRun.
    """
    digest = request_digest(
        CONTINUATION_OPERATION,
        {
            "workflow_run_id": workflow_run_id,
            "node_run_id": node_run_id,
            "leaf_session_id": leaf_session_id,
            "leaf_task_run_id": leaf_task_run_id,
            "agent_run_id": agent_run_id,
            "continuation_input": continuation_input or "",
        },
    )
    receipt_id = _continuation_receipt_id(command_id, node_run_id)
    point = txn.workflows.execution_pause.latest_pause_point(
        workspace_id, owner="workflow_run", owner_id=workflow_run_id
    )
    targeted = point is not None and point.continuation_target_node_run_id is not None
    receipt = txn.get_application_command_receipt(workspace_id, receipt_id)
    if receipt is not None:
        require_command_match(
            receipt,
            digest,
            operation=CONTINUATION_OPERATION,
            message="continuation command ID was reused with a different request",
        )
        segment = txn.workflows.get_segment(workspace_id, receipt.result_id or "")
        if segment is None:
            raise ApplicationError(
                ApplicationErrorCode.NEEDS_RECOVERY, "continuation result is missing"
            )
        return segment, point, receipt, True
    run = txn.workflows.get_run(workspace_id, workflow_run_id)
    if run is None:
        raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "WorkflowRun is missing")
    if run.status.terminal:
        raise ApplicationError(
            ApplicationErrorCode.INVALID, "a terminal Workflow cannot accept a continuation"
        )
    if expected_run_row_version is not None and run.row_version != expected_run_row_version:
        raise ApplicationError(
            ApplicationErrorCode.STALE, "Workflow run version changed; refresh and retry"
        )
    node = txn.workflows.get_node(workspace_id, node_run_id)
    if node is None or node.workflow_run_id != workflow_run_id:
        raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "NodeRun is missing")
    revision = txn.workflows.get_revision(workspace_id, run.workflow_revision_id)
    node_def = (
        next((item for item in revision.nodes if item.node_id == node.node_id), None)
        if revision is not None
        else None
    )
    if revision is None or node_def is None:
        raise ApplicationError(
            ApplicationErrorCode.NEEDS_RECOVERY,
            "Workflow revision node is missing for continuation",
        )
    if expected_control_generation is not None and (
        point is None or point.fact.control_generation != expected_control_generation
    ):
        raise ApplicationError(
            ApplicationErrorCode.STALE,
            "Workflow pause control generation changed; refresh and retry",
        )
    if point is not None and point.cancel_command_id is not None:
        raise ApplicationError(
            ApplicationErrorCode.INVALID, "a cancelled pause cycle cannot be resumed"
        )
    direct_scope = node_def.conversation_scope == "invoking_session"
    _require_continuation_leaf(txn, run, node, leaf_session_id, leaf_task_run_id, direct_scope)
    now = clock()
    previous = txn.workflows.current_segment(node_run_id)
    existing_segments = (
        () if previous is not None else txn.workflows.segments_for_node(workspace_id, node_run_id)
    )
    if previous is None and existing_segments:
        last = existing_segments[-1]
        if last.status == "completed":
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "a completed node does not accept continuations",
            )
        previous = last
    if (
        point is not None
        and point.continuation_command_id is not None
        and point.continuation_command_id != command_id
    ):
        raise ApplicationError(
            ApplicationErrorCode.STALE,
            "Workflow continuation command is stale for the current pause cycle",
        )
    if direct_scope:
        _require_direct_predecessor(
            previous, point, node, leaf_session_id, leaf_task_run_id, command_id
        )
    if previous is not None and previous.status == "active":
        txn.workflows.close_segment(
            workspace_id,
            previous.segment_id,
            status="interrupted",
            pause_reason=pause_reason,
            expected_row_version=previous.row_version,
        )
    if targeted:
        is_target = node_run_id == point.continuation_target_node_run_id
        if (
            command_id != point.continuation_command_id
            or (
                is_target
                and (
                    previous is None
                    or previous.segment_id != point.continuation_previous_segment_id
                    or continuation_input != point.continuation_input
                )
            )
            or (not is_target and continuation_input is not None)
        ):
            raise ApplicationError(
                ApplicationErrorCode.STALE, "Targeted continuation segment or input changed"
            )
    if new_segment_id is None:
        from morrow.runtime.ids import RandomIdSource

        source = RandomIdSource()

        def new_segment_id() -> str:
            return source.new_id("seg")

    if previous is None and node.agent_run_id is not None:
        raise ApplicationError(
            ApplicationErrorCode.NEEDS_RECOVERY, "Workflow execution segment is missing"
        )
    segment = WorkflowNodeSegment(
        segment_id=new_segment_id(),
        workspace_id=workspace_id,
        workflow_run_id=workflow_run_id,
        node_run_id=node_run_id,
        ordinal=previous.ordinal + 1 if previous is not None else 1,
        leaf_session_id=leaf_session_id,
        leaf_task_run_id=leaf_task_run_id,
        agent_run_id=agent_run_id,
        turn_id=turn_id,
        status="active",
        previous_segment_id=previous.segment_id if previous is not None else None,
        accepted_command_id=command_id,
        created_at=now,
        updated_at=now,
    )
    segment = txn.workflows.append_segment(segment)
    point = txn.workflows.execution_pause.latest_pause_point(
        workspace_id, owner="workflow_run", owner_id=workflow_run_id
    )
    if point is not None and point.fact.lifecycle != "resumed":
        fact = point.fact.model_copy(update={"lifecycle": "resumed", "resumed_at": now})
        point = txn.workflows.execution_pause.save_pause_point(
            point.model_copy(
                update={
                    "fact": fact,
                    "continuation_segment_id": segment.segment_id,
                    "continuation_command_id": command_id,
                    "continuation_input": (
                        point.continuation_input if targeted else continuation_input
                    ),
                    "row_version": point.row_version + 1,
                    "updated_at": now,
                }
            ),
            expected_row_version=point.row_version,
        )
    receipt_model = _continuation_receipt(workspace_id, receipt_id, digest, segment, now)
    txn.put_application_command_receipt_in_txn(workspace_id, receipt_model)
    return segment, point, receipt_model, False


def _require_continuation_leaf(txn, run, node, leaf_session_id, leaf_task_run_id, direct_scope):
    workspace_id = run.workspace_id
    if direct_scope:
        from morrow.core.domain import TaskRunStatus

        owner = txn.workflows.active_for_root(workspace_id, run.root_task_run_id)
        if owner is None or owner.workflow_run_id != run.workflow_run_id:
            raise ApplicationError(
                ApplicationErrorCode.CONFLICT,
                "Workflow root ownership moved before Direct continuation admission",
            )
        root = txn.get_task_run(workspace_id, run.root_task_run_id)
        session = txn.get_session(workspace_id, leaf_session_id)
        if (
            root is None
            or session is None
            or leaf_task_run_id != run.root_task_run_id
            or root.session_id != leaf_session_id
            or session.current_task_run_id != root.task_run_id
            or root.status is not TaskRunStatus.OPEN
            or run.invoking_root_row_version is None
            or root.row_version != run.invoking_root_row_version
        ):
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "Direct Workflow continuation root or session binding is invalid",
            )
        if node.agent_run_id is None or (node.conversation_session_id, node.leaf_task_run_id) != (
            leaf_session_id,
            leaf_task_run_id,
        ):
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "continuation leaf references must match the Direct node's admission binding",
            )
    else:
        ownership = txn.workflows.get_leaf_ownership(workspace_id, node.node_run_id)
        if ownership != (leaf_session_id, leaf_task_run_id):
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "continuation leaf references must match the node's leaf ownership",
            )


def _require_direct_predecessor(
    previous, point, node, leaf_session_id, leaf_task_run_id, command_id
):
    if previous is None:
        raise ApplicationError(
            ApplicationErrorCode.INVALID,
            "Direct Workflow continuation requires a prior execution segment",
        )
    if (previous.leaf_session_id, previous.leaf_task_run_id) != (
        leaf_session_id,
        leaf_task_run_id,
    ):
        raise ApplicationError(
            ApplicationErrorCode.INVALID,
            "Direct Workflow continuation segment binding does not match previous segment",
        )
    if point is not None:
        if point.node_run_id is not None and point.node_run_id != node.node_run_id:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "Direct Workflow pause point does not match the node",
            )
        if point.segment_id is not None and point.segment_id != previous.segment_id:
            raise ApplicationError(
                ApplicationErrorCode.STALE,
                "Direct Workflow pause point segment is stale",
            )
        if point.fact.lifecycle == "resumed" and point.continuation_command_id != command_id:
            raise ApplicationError(
                ApplicationErrorCode.STALE,
                "Workflow pause cycle was already resumed by another command",
            )


def _continuation_receipt(workspace_id, receipt_id, digest, segment, now):
    from morrow.core.application import ApplicationCommandReceipt

    return ApplicationCommandReceipt(
        command_id=receipt_id,
        workspace_id=workspace_id,
        operation=CONTINUATION_OPERATION,
        request_digest=digest,
        result_kind="workflow_node_segment",
        result_id=segment.segment_id,
        created_at=now,
    )


def store_continuation_input_in_txn(
    txn,
    *,
    workspace_id: str,
    workflow_run_id: str,
    command_id: str,
    text: str | None,
    clock: Callable[[], datetime] = utc_now,
    defer_until_drained: bool = False,
) -> WorkflowPausePoint | None:
    """Bind the accepted continuation command text onto the suspended cycle."""
    point = txn.workflows.execution_pause.latest_pause_point(
        workspace_id, owner="workflow_run", owner_id=workflow_run_id
    )
    if point is None:
        if defer_until_drained:
            raise ApplicationError(
                ApplicationErrorCode.INVALID, "Workflow pause must finish settling before resuming"
            )
        return None
    if point.cancel_command_id is not None:
        raise ApplicationError(ApplicationErrorCode.INVALID, "Workflow cancellation is pending")
    if point.fact.lifecycle != "suspended" and (
        not defer_until_drained or point.fact.lifecycle not in {"requested", "quiescing"}
    ):
        return point
    if point.continuation_command_id is not None:
        if point.continuation_command_id != command_id:
            raise ApplicationError(
                ApplicationErrorCode.CONFLICT,
                "pause cycle already carries a different continuation command",
            )
        return point
    now = clock()
    return txn.workflows.execution_pause.save_pause_point(
        point.model_copy(
            update={
                "continuation_command_id": command_id,
                "continuation_input": text,
                "row_version": point.row_version + 1,
                "updated_at": now,
            }
        ),
        expected_row_version=point.row_version,
    )


def pending_continuation(
    journal, workspace_id: str, workflow_run_id: str, *, node_run_id: str | None = None
):
    """Return the pending continuation facts for one run, or None.

    Pending means: the latest pause cycle carries an accepted continuation
    command and the selected node still ends in its interrupted segment. A
    parallel frontier may consume one command once per sibling; the first
    sibling advances the shared lifecycle to ``resumed`` while later siblings
    retain their own segment-local continuation.
    """
    point = journal.workflows.execution_pause.latest_pause_point(
        workspace_id, owner="workflow_run", owner_id=workflow_run_id
    )
    if point is None or point.fact.lifecycle not in ("suspended", "resumed"):
        return None
    if point.continuation_command_id is None or point.cancel_command_id is not None:
        return None
    if node_run_id is None:
        if point.fact.lifecycle != "suspended" or point.continuation_segment_id is not None:
            return None
    else:
        segments = journal.workflows.segments_for_node(workspace_id, node_run_id)
        if not segments or segments[-1].status != "interrupted":
            return None
    if (
        node_run_id is not None
        and point.continuation_target_node_run_id == node_run_id
        and segments[-1].segment_id != point.continuation_previous_segment_id
    ):
        return None
    return point


class NodePauseControl:
    """Durable ``TurnPauseControl`` for workflow leaf drives (P04).

    ``pending_signal`` reads the run's accepted pause cycle from the journal
    (authority); the embedded ``LocalTurnPauseControl`` only carries the
    in-process wake events. The pause acceptance path calls ``wake_run`` so a
    driver waiting on the first model token wakes immediately.
    """

    def __init__(self, journal, workspace_id: str) -> None:
        self.journal = journal
        self.workspace_id = workspace_id
        self._waker = LocalTurnPauseControl()

    def pending_signal(self, session_id: str) -> TurnPauseSignal | None:
        runs = self.journal.workflows.active_runs_for_leaf_session(self.workspace_id, session_id)
        if not runs:
            return None
        run = runs[0]
        if not run.pause_requested:
            return None
        point = self.journal.workflows.execution_pause.latest_pause_point(
            self.workspace_id, owner="workflow_run", owner_id=run.workflow_run_id
        )
        if point is not None:
            if point.fact.lifecycle not in ("requested", "quiescing"):
                # The pause point is a run-level singleton: a sibling node may
                # already have carried the cycle to suspended while this
                # node's turn is still settling. While the run keeps draining,
                # the same user interrupt still owns this leaf's turn, so the
                # signal stays delivered; a resumed or settled run never
                # re-interrupts (BUG-GUI-002 multi-node barrier).
                if not (
                    point.fact.lifecycle == "suspended"
                    and point.fact.reason != "node_boundary"
                    and run.status.value == "draining"
                ):
                    return None
            elif point.fact.reason == "node_boundary":
                # An internal node_boundary pause drains without interrupting
                # the running turn (spec 3.2). Provider/process interruptions
                # must wake every sibling so each one can park its segment.
                return None
            return TurnPauseSignal(
                control_generation=point.fact.control_generation,
                command_id=point.fact.command_id,
                reason=point.fact.reason,
            )
        # User pause accepted through a path that carries no command id (the
        # run pause button): the run fact is the durable authority. A draining
        # run with live leaves interrupts them; internal boundaries always
        # create a pause-point row, so absence means a user pause.
        if run.status.value != "draining":
            return None
        return TurnPauseSignal(
            control_generation=run.row_version,
            command_id=None,
            reason="user_interrupt",
        )

    def clear(self, session_id: str) -> None:
        """Consume the delivered signal after the turn ended interrupted."""
        self._waker.clear(session_id)

    async def wait_signal(self, session_id: str) -> None:
        """Wait until the durable authority carries a pause for this session.

        A wake hint alone is never trusted: after each hint the authority is
        re-read and the hint is consumed, so a stale event can never spin.
        """
        while True:
            if self.pending_signal(session_id) is not None:
                return
            await self._waker.wait_signal(session_id)
            self._waker.clear(session_id)

    def wake_run(self, workflow_run_id: str) -> int:
        """Wake every live leaf session of one run after a durable pause."""
        point = self.journal.workflows.execution_pause.latest_pause_point(
            self.workspace_id, owner="workflow_run", owner_id=workflow_run_id
        )
        if point is None:
            return 0
        signal = TurnPauseSignal(
            control_generation=point.fact.control_generation,
            command_id=point.fact.command_id,
            reason=point.fact.reason,
        )
        woken = 0
        for node in self.journal.workflows.list_nodes(self.workspace_id, workflow_run_id):
            if node.status.value != "running" or node.conversation_session_id is None:
                continue
            self._waker.interrupt(node.conversation_session_id, signal)
            woken += 1
        return woken


class ChatTurnPauseControl:
    """Durable ``TurnPauseControl`` for a plain-chat AgentLoop (P03 seam).

    Keyed by session id; the pause authority is the ``chat_turn`` pause cycle
    in the shared pause journal. The coordinator wires this into the chat
    AgentLoop construction and calls ``interrupt`` after the pause endpoint
    accepts a ``GuiPauseRequest``.
    """

    def __init__(self, journal, workspace_id: str) -> None:
        self.journal = journal
        self.workspace_id = workspace_id
        self._waker = LocalTurnPauseControl()

    def pending_signal(self, session_id: str) -> TurnPauseSignal | None:
        point = self.journal.workflows.execution_pause.latest_pause_point(
            self.workspace_id, owner="chat_turn", owner_id=session_id
        )
        if point is None or point.fact.lifecycle not in ("requested", "quiescing"):
            return None
        if point.fact.reason != "user_interrupt":
            return None
        return TurnPauseSignal(
            control_generation=point.fact.control_generation,
            command_id=point.fact.command_id,
            reason=point.fact.reason,
        )

    async def wait_signal(self, session_id: str) -> None:
        while True:
            if self.pending_signal(session_id) is not None:
                return
            await self._waker.wait_signal(session_id)
            self._waker.clear(session_id)

    def clear(self, session_id: str) -> None:
        self._waker.clear(session_id)

    def interrupt(self, session_id: str, signal: TurnPauseSignal) -> None:
        """Wake a running chat drive after the pause acceptance committed."""
        self._waker.interrupt(session_id, signal)

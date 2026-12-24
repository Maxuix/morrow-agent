"""The sole writer of WorkflowRun/NodeRun state.

Every transition loads the current row, derives the next value and saves it
under OCC through the existing journal guards. Service-level idempotency makes
duplicate commands and recovery replays safe no-ops; the journal remains the
authority for legality, immutability and completion preconditions.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from uuid import uuid4

from morrow.application.execution_pause import ExecutionPauseService, NodePauseControl
from morrow.core.application import (
    WORKFLOW_NODE_STATUS_EVENT,
    WORKFLOW_RUN_STATUS_EVENT,
    ApplicationError,
    ApplicationErrorCode,
)
from morrow.core.execution_pause import PauseIntentRequest
from morrow.core.models import AgentStopCode, utc_now
from morrow.core.workflows.replan import ReplanSignalDisposition
from morrow.core.workflows.runs import (
    NodeRun,
    WorkflowRun,
    WorkflowStatus,
    workflow_run_action_reason,
    workflow_run_actions,
)

RECOVERABLE_STOP_CODES = frozenset(
    {
        AgentStopCode.PROVIDER_AUTH,
        AgentStopCode.PROVIDER_NETWORK,
        AgentStopCode.PROVIDER_RATE_LIMIT,
        AgentStopCode.PROVIDER_TIMEOUT,
    }
)

EventSink = Callable[[str, str, str, dict], None]


def run_can_be_repaired(run: WorkflowRun) -> bool:
    return run.status in {WorkflowStatus.FAILED, WorkflowStatus.CANCELLED} or (
        run.result_status == "needs_revision"
    )


def available_run_actions(journal, run: WorkflowRun) -> tuple[str, ...]:
    actions = workflow_run_actions(run)
    if run.status is WorkflowStatus.DRAINING and "resume" in actions:
        point = journal.workflows.execution_pause.latest_pause_point(
            run.workspace_id, owner="workflow_run", owner_id=run.workflow_run_id
        )
        if point is None or point.continuation_command_id or point.cancel_command_id:
            return tuple(action for action in actions if action != "resume")
    return actions


class WorkflowTransitionService:
    def __init__(
        self,
        journal,
        *,
        workspace_id: str,
        clock: Callable[[], datetime] = utc_now,
        event_sink: EventSink | None = None,
    ) -> None:
        self.journal = journal
        self.workspace_id = workspace_id
        self.clock = clock
        # Optional projection seam with bounded id/status facts. If a caller is
        # already in a larger transaction, the event row joins that transaction
        # and its subscriber hint is deferred until the outer commit.
        self.access_guard = None
        self.event_sink = event_sink
        # Shared wake bus for all durable pause acceptance paths in this runtime.
        self.pause_service = ExecutionPauseService(journal, workspace_id=workspace_id, clock=clock)
        self.pause_control = NodePauseControl(journal, workspace_id)
        self.activity_observer = None

    def bind_activity_observer(self, observer) -> None:
        self.activity_observer = observer

    def _emit_run(self, run: WorkflowRun) -> None:
        if self.event_sink is None:
            return
        self.event_sink(
            WORKFLOW_RUN_STATUS_EVENT,
            "workflow_run",
            run.workflow_run_id,
            {
                "status": run.status.value,
                "pause_requested": run.pause_requested,
                "result_status": run.result_status,
                "pending_terminal_intent": run.pending_terminal_intent,
                "row_version": run.row_version,
            },
        )

    def _emit_node(self, node: NodeRun) -> None:
        if self.event_sink is None:
            return
        self.event_sink(
            WORKFLOW_NODE_STATUS_EVENT,
            "workflow_node",
            node.node_run_id,
            {
                "workflow_run_id": node.workflow_run_id,
                "node_id": node.node_id,
                "status": node.status.value,
                "row_version": node.row_version,
            },
        )

    # NodeRun transitions ------------------------------------------------------

    def get_node(self, node_run_id: str) -> NodeRun | None:
        return self.journal.workflows.get_node(self.workspace_id, node_run_id)

    def admit_node(
        self,
        node_run_id: str,
        *,
        conversation_session_id: str,
        leaf_task_run_id: str,
        agent_run_id: str,
        effective_node_generation_request_cap: int | None,
        parallel_read_digest: str | None = None,
    ) -> NodeRun:
        """Bind the pre-created queued NodeRun's leaf references and start it."""

        current = self._require_node(node_run_id)
        if current.status is not WorkflowStatus.QUEUED:
            if (
                current.conversation_session_id == conversation_session_id
                and current.leaf_task_run_id == leaf_task_run_id
                and current.agent_run_id == agent_run_id
                and current.effective_node_generation_request_cap
                == effective_node_generation_request_cap
                and current.parallel_read_digest == parallel_read_digest
            ):
                return current
            raise ValueError("admitted NodeRun evidence conflicts with the queued row")
        updated = current.model_copy(
            update={
                "status": WorkflowStatus.RUNNING,
                "started_at": self.clock(),
                "conversation_session_id": conversation_session_id,
                "leaf_task_run_id": leaf_task_run_id,
                "agent_run_id": agent_run_id,
                "effective_node_generation_request_cap": effective_node_generation_request_cap,
                "parallel_read_digest": parallel_read_digest,
                "row_version": current.row_version + 1,
            }
        )
        updated = self.journal.workflows.save_node(
            updated, expected_row_version=current.row_version
        )
        self._emit_node(updated)
        return updated

    def fail_node(self, node_run_id: str) -> NodeRun:
        return self._node_to(node_run_id, WorkflowStatus.FAILED, terminal=True)

    def cancel_node(self, node_run_id: str) -> NodeRun:
        return self._node_to(node_run_id, WorkflowStatus.CANCELLED, terminal=True)

    def block_node(self, node_run_id: str) -> NodeRun:
        return self._node_to(node_run_id, WorkflowStatus.BLOCKED)

    def resume_blocked_node(self, node_run_id: str) -> NodeRun:
        return self._node_to(node_run_id, WorkflowStatus.RUNNING)

    def complete_node(self, node_run_id: str, *, preserve_terminal: bool = False) -> NodeRun:
        """Complete the node and settle its active segment in one transaction.

        No other code path closes a segment as ``completed``: without this
        settle, the ending execution segment of every completed node lingers
        as ``active`` forever, so run views cannot show a terminal segment and
        a completed node still looks continuable to the pause/continuation
        admission path.
        """

        def work(txn) -> tuple[NodeRun, bool]:
            current = txn.workflows.get_node(self.workspace_id, node_run_id)
            if current is None:
                raise ValueError("Workflow NodeRun is missing")
            if current.status is WorkflowStatus.COMPLETED or (
                preserve_terminal and current.status.terminal
            ):
                return current, False
            updated = txn.workflows.save_node(
                current.model_copy(
                    update={
                        "status": WorkflowStatus.COMPLETED,
                        "row_version": current.row_version + 1,
                        "completed_at": self.clock(),
                    }
                ),
                expected_row_version=current.row_version,
            )
            segment = txn.workflows.current_segment(node_run_id)
            if segment is not None and segment.status == "active":
                txn.workflows.close_segment(
                    self.workspace_id,
                    segment.segment_id,
                    status="completed",
                    expected_row_version=segment.row_version,
                )
            self._expire_node_steers_in_txn(txn, updated)
            return updated, True

        updated, changed = self.journal.transact(work)
        if changed:
            # Mirrors _node_to: an idempotent re-complete must not emit a
            # second completion event.
            self._emit_node(updated)
        return updated

    def _node_to(
        self, node_run_id: str, target: WorkflowStatus, *, terminal: bool = False
    ) -> NodeRun:
        def work(txn) -> tuple[NodeRun, bool]:
            current = txn.workflows.get_node(self.workspace_id, node_run_id)
            if current is None:
                raise ValueError("Workflow NodeRun is missing")
            if current.status is target:
                return current, False
            update = {"status": target, "row_version": current.row_version + 1}
            if terminal:
                update["completed_at"] = self.clock()
            updated = txn.workflows.save_node(
                current.model_copy(update=update), expected_row_version=current.row_version
            )
            if terminal:
                segment = txn.workflows.current_segment(node_run_id)
                if segment is not None:
                    reason = None
                    status = target.value
                    if target is WorkflowStatus.FAILED and segment.agent_run_id:
                        metrics = txn.get_agent_run_terminal_metrics(
                            self.workspace_id, segment.agent_run_id
                        )
                        if (
                            metrics is not None
                            and metrics.finish_reason == "error"
                            and metrics.stop_code in RECOVERABLE_STOP_CODES
                        ):
                            status, reason = "interrupted", "provider_failure"
                    txn.workflows.close_segment(
                        self.workspace_id,
                        segment.segment_id,
                        status=status,
                        pause_reason=reason,
                        expected_row_version=segment.row_version,
                    )
                self._expire_node_steers_in_txn(txn, updated)
            return updated, True

        updated, changed = self.journal.transact(work)
        if changed:
            self._emit_node(updated)
        return updated

    def _expire_node_steers_in_txn(self, txn, node: NodeRun) -> None:
        session_id = node.conversation_session_id
        if not session_id:
            return
        run = txn.workflows.get_run(self.workspace_id, node.workflow_run_id)
        graph_revision_id = run.workflow_revision_id if run is not None else None
        expired = txn.expire_node_steers(
            self.workspace_id,
            session_id,
            workflow_run_id=node.workflow_run_id,
            node_run_id=node.node_run_id,
            graph_revision_id=graph_revision_id,
        )
        if not expired:
            return
        root_session_id = None
        if run is not None:
            root_session_id = run.origin_session_id
            if root_session_id is None:
                root_task = txn.get_task_run(self.workspace_id, run.root_task_run_id)
                root_session_id = root_task.session_id if root_task is not None else None
        segments = txn.workflows.segments_for_node(self.workspace_id, node.node_run_id)
        latest_agent_run_id = (
            segments[-1].agent_run_id
            if segments and segments[-1].agent_run_id is not None
            else node.agent_run_id
        )
        identity = {
            "workflow_run_id": node.workflow_run_id,
            "node_run_id": node.node_run_id,
            "node_id": node.node_id,
            "session_id": session_id,
            "root_session_id": root_session_id or session_id,
            "agent_run_id": latest_agent_run_id,
        }
        txn.after_commit(lambda: self._notify_steer_expired(identity, session_id, expired))

    def _notify_steer_expired(self, identity: dict, session_id: str, count: int) -> None:
        observer = self.activity_observer
        if observer is None or not hasattr(observer, "steer_expired"):
            return
        try:
            observer.steer_expired(identity, session_id, count)
        except Exception:
            return

    def _require_node(self, node_run_id: str) -> NodeRun:
        current = self.journal.workflows.get_node(self.workspace_id, node_run_id)
        if current is None:
            raise ValueError("Workflow NodeRun is missing")
        return current

    # WorkflowRun transitions --------------------------------------------------

    def get_run(self, workflow_run_id: str) -> WorkflowRun | None:
        return self.journal.workflows.get_run(self.workspace_id, workflow_run_id)

    def mark_run_running(self, workflow_run_id: str) -> WorkflowRun:
        current = self._require_run(workflow_run_id)
        if current.status is WorkflowStatus.RUNNING:
            return current
        updated = current.model_copy(
            update={
                "status": WorkflowStatus.RUNNING,
                "row_version": current.row_version + 1,
            }
        )
        updated = self.journal.workflows.save_run(updated, expected_row_version=current.row_version)
        self._emit_run(updated)
        return updated

    def complete_run(self, workflow_run_id: str, *, result_status: str) -> WorkflowRun:
        current = self._require_run(workflow_run_id)
        if current.status is WorkflowStatus.COMPLETED:
            if current.result_status != result_status:
                raise ValueError("completed Workflow result cannot change")
            return current
        updated = current.model_copy(
            update={
                "status": WorkflowStatus.COMPLETED,
                "result_status": result_status,
                "completed_at": self.clock(),
                "row_version": current.row_version + 1,
            }
        )
        updated = self.journal.workflows.save_run(updated, expected_row_version=current.row_version)
        self._emit_run(updated)
        return updated

    def fail_run(self, workflow_run_id: str) -> WorkflowRun:
        return self._run_terminal(workflow_run_id, WorkflowStatus.FAILED)

    def cancel_run(self, workflow_run_id: str) -> WorkflowRun:
        return self._run_terminal(workflow_run_id, WorkflowStatus.CANCELLED)

    def block_run(self, workflow_run_id: str) -> WorkflowRun:
        current = self._require_run(workflow_run_id)
        if current.status is WorkflowStatus.BLOCKED:
            return current
        updated = current.model_copy(
            update={"status": WorkflowStatus.BLOCKED, "row_version": current.row_version + 1}
        )
        updated = self.journal.workflows.save_run(updated, expected_row_version=current.row_version)
        self._emit_run(updated)
        return updated

    def resume_blocked_run(self, workflow_run_id: str) -> WorkflowRun:
        current = self._require_run(workflow_run_id)
        if current.status is WorkflowStatus.RUNNING:
            return current
        updated = current.model_copy(
            update={"status": WorkflowStatus.RUNNING, "row_version": current.row_version + 1}
        )
        updated = self.journal.workflows.save_run(updated, expected_row_version=current.row_version)
        self._emit_run(updated)
        return updated

    # Pause/Drain control -----------------------------------------------------

    def request_pause(
        self,
        workflow_run_id: str,
        *,
        command_id: str | None = None,
        reason: str = "user_interrupt",
    ) -> WorkflowRun:
        """Record the durable pause fact; a running run starts draining.

        A user pause also durably accepts one ``PauseIntentFact`` cycle in the
        same transaction, keyed by the command ID.
        Internal boundaries pass ``reason="node_boundary"`` and never wake
        drivers. The blocked form records only the fact and leaves unknown
        evidence untouched; a pending user-cancel intent owns its blocked run
        instead.
        """

        command_id = command_id or f"cmd_{uuid4().hex}"
        request = PauseIntentRequest(
            command_id=command_id,
            owner="workflow_run",
            owner_id=workflow_run_id,
            reason=reason,
        )

        def work(txn) -> WorkflowRun:
            current = txn.workflows.get_run(self.workspace_id, workflow_run_id)
            if current is None:
                raise ValueError("WorkflowRun is missing")
            repo = txn.workflows.execution_pause
            if repo.find_pause_point_by_command(self.workspace_id, request) is not None:
                return current
            if current.pending_terminal_intent:
                raise ApplicationError(
                    ApplicationErrorCode.INVALID,
                    "a Workflow with a pending user cancellation cannot be paused",
                )
            if current.pause_requested:
                return current
            if unavailable := workflow_run_action_reason(current, "pause"):
                raise ApplicationError(ApplicationErrorCode.INVALID, unavailable)
            update: dict = {"pause_requested": True, "row_version": current.row_version + 1}
            if current.status is WorkflowStatus.RUNNING:
                nodes = txn.workflows.list_nodes(self.workspace_id, workflow_run_id)
                active = any(
                    node.status in (WorkflowStatus.RUNNING, WorkflowStatus.BLOCKED)
                    for node in nodes
                )
                update["status"] = WorkflowStatus.DRAINING if active else WorkflowStatus.PAUSED
            elif current.status is WorkflowStatus.QUEUED:
                update["status"] = WorkflowStatus.PAUSED
            elif current.status is not WorkflowStatus.BLOCKED:
                raise ApplicationError(
                    ApplicationErrorCode.INVALID,
                    f"a {current.status.value} Workflow cannot be paused",
                )
            updated = txn.workflows.save_run(
                current.model_copy(update=update), expected_row_version=current.row_version
            )
            self.pause_service.insert_workflow_pause_point(
                txn,
                workflow_run_id=workflow_run_id,
                command_id=command_id,
                reason=reason,
                suspended=updated.status is WorkflowStatus.PAUSED,
            )
            return updated

        before = self._require_run(workflow_run_id)
        updated = self.journal.transact(work)
        if updated.row_version != before.row_version:
            self._emit_run(updated)
            if reason in {"user_interrupt", "provider_failure", "process_interrupt"}:
                self.journal.after_commit(lambda: self._wake_drivers(workflow_run_id))
        return updated

    def _wake_drivers(self, workflow_run_id: str) -> None:
        """Best-effort in-process wake after the durable pause fact commits."""
        control = self.pause_control
        if control is None:
            return
        try:
            control.wake_run(workflow_run_id)
        except Exception:
            # A missed hint only delays the wake; the durable pause fact and
            # the driver's next control check stay authoritative.
            return

    def _check_blocked_steering(self, txn, run, discard):
        # Parallel siblings share a pause point. Inspect each parked segment's
        # own terminal so an unrelated user pause never discards instructions.
        blocked = []
        for node in txn.workflows.list_nodes(self.workspace_id, run.workflow_run_id):
            session_id = node.conversation_session_id
            if not session_id or node.status is not WorkflowStatus.RUNNING:
                continue
            pending = txn.pending_node_steers(
                self.workspace_id,
                session_id,
                workflow_run_id=run.workflow_run_id,
                node_run_id=node.node_run_id,
                graph_revision_id=run.workflow_revision_id,
            )
            if not pending:
                continue
            segment = self._parked_segment(txn, node)
            if (
                segment
                and segment.turn_id
                and txn.turn_stopped_for_budget(self.workspace_id, session_id, segment.turn_id)
            ):
                blocked.append((node, len(pending)))
        if not blocked:
            if discard:
                raise ApplicationError(ApplicationErrorCode.STALE, "超限纠偏已变化，请刷新")
            return
        count = sum(n for _, n in blocked)
        if not discard:
            raise ApplicationError(
                ApplicationErrorCode.CONFLICT,
                f"上下文预算不足，仍有 {count} 条待处理纠偏。请确认是否撤回超限节点的纠偏后继续。",
                details={"blocked_steering_count": count},
            )
        for node, _ in blocked:
            self._expire_node_steers_in_txn(txn, node)

    def request_resume(
        self,
        workflow_run_id: str,
        *,
        command_id: str,
        text: str | None = None,
        discard_blocked_steering: bool = False,
    ) -> WorkflowRun:
        from morrow.application.execution_pause import store_continuation_input_in_txn

        def work(txn):
            current = self._require_run(workflow_run_id)
            if discard_blocked_steering and current.status is not WorkflowStatus.PAUSED:
                raise ApplicationError(ApplicationErrorCode.STALE, "工作流未处于暂停状态")
            if not current.pause_requested and not current.pending_terminal_intent:
                if not current.status.terminal:
                    if text:
                        raise ApplicationError(
                            ApplicationErrorCode.INVALID,
                            "No paused Workflow segment can receive continuation text",
                        )
                    return current
            if current.status is not WorkflowStatus.BLOCKED or current.pending_terminal_intent:
                if unavailable := workflow_run_action_reason(current, "resume"):
                    raise ApplicationError(ApplicationErrorCode.INVALID, unavailable)
            if self.access_guard is not None:
                revision = txn.workflows.get_revision(
                    self.workspace_id, current.workflow_revision_id
                )
                if revision is None:
                    raise ApplicationError(
                        ApplicationErrorCode.NEEDS_RECOVERY, "Workflow revision missing"
                    )
                pending = {
                    n.node_id
                    for n in txn.workflows.list_nodes(self.workspace_id, workflow_run_id)
                    if n.status
                    in {WorkflowStatus.QUEUED, WorkflowStatus.RUNNING, WorkflowStatus.BLOCKED}
                }
                self.access_guard(current, tuple(n for n in revision.nodes if n.node_id in pending))
            draining = current.status is WorkflowStatus.DRAINING
            repo = txn.workflows.execution_pause
            previous = repo.latest_pause_point(
                self.workspace_id, owner="workflow_run", owner_id=workflow_run_id
            )
            if draining and previous and previous.continuation_command_id == command_id:
                return current
            parked = not draining and any(
                self._parked_segment(txn, node) is not None
                for node in txn.workflows.list_nodes(self.workspace_id, workflow_run_id)
            )
            if (
                text
                and not draining
                and (not parked or previous is None or previous.fact.lifecycle != "suspended")
            ):
                raise ApplicationError(
                    ApplicationErrorCode.INVALID,
                    "No paused Workflow segment can receive continuation text",
                )
            if parked or discard_blocked_steering:
                self._check_blocked_steering(txn, current, discard_blocked_steering)
            point = store_continuation_input_in_txn(
                txn,
                workspace_id=self.workspace_id,
                workflow_run_id=workflow_run_id,
                command_id=command_id,
                text=text,
                clock=self.clock,
                defer_until_drained=draining,
            )
            if not draining:
                self.dismiss_replan_on_resume(txn, workflow_run_id, command_id)
                if point and point.fact.lifecycle == "suspended" and not parked:
                    self.pause_service.settle_workflow_pause(txn, point, None, resumed=True)
                return self.resume_run(workflow_run_id)
            # The old driver owns the run until its segments settle. The
            # pause-point write is the durable acknowledgement of this request.
            self._emit_run(current)
            return current

        return self.journal.transact(work)

    def dismiss_replan_on_resume(self, txn, workflow_run_id: str, command_id: str) -> None:
        pending = txn.workflows.list_replan_signals(
            self.workspace_id, workflow_run_id, pending_only=True
        )
        if pending:
            txn.workflows.dispose_replan_signals(
                self.workspace_id,
                workflow_run_id,
                tuple(signal.signal_id for signal in pending),
                disposition=ReplanSignalDisposition(
                    status="dismissed",
                    reason="resumed_without_replan",
                    decided_by="user",
                    command_id=command_id,
                    decided_at=self.clock(),
                ),
            )

    def resume_run(self, workflow_run_id: str) -> WorkflowRun:
        """Atomically clear the pause fact; a paused/draining run runs again.

        A blocked run stays blocked — recovery still owns its resolution — but
        loses the pause fact, so a later resolve-success returns to running.
        """

        current = self._require_run(workflow_run_id)
        if current.pending_terminal_intent:
            raise ApplicationError(
                ApplicationErrorCode.INVALID, "Workflow cancellation is already pending"
            )
        if not current.pause_requested:
            return current
        if current.status.terminal:
            raise ApplicationError(
                ApplicationErrorCode.INVALID, "a terminal Workflow cannot resume"
            )
        update: dict = {"pause_requested": False, "row_version": current.row_version + 1}
        if current.status in (WorkflowStatus.PAUSED, WorkflowStatus.DRAINING):
            update["status"] = WorkflowStatus.RUNNING
        elif current.status is not WorkflowStatus.BLOCKED:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                f"a {current.status.value} Workflow cannot resume",
            )
        updated = self.journal.workflows.save_run(
            current.model_copy(update=update), expected_row_version=current.row_version
        )
        self._emit_run(updated)
        return updated

    def _parked_segment(self, txn, node):
        if node.status is not WorkflowStatus.RUNNING:
            return None
        segments = txn.workflows.segments_for_node(self.workspace_id, node.node_run_id)
        if segments and segments[-1].status == "interrupted":
            return segments[-1]
        return None

    def complete_drain(self, workflow_run_id: str) -> WorkflowRun:
        """A draining run with no Active nodes becomes paused.

        With execution segments (P02/P04), a user-paused RUNNING node whose
        current segment is already ``interrupted`` has parked at its safe
        point: it no longer blocks the drain. A RUNNING node with an active
        segment still does.
        """

        def work(txn):
            current = self._require_run(workflow_run_id)
            if current.status is not WorkflowStatus.DRAINING or current.pending_terminal_intent:
                return current
            interrupted = []
            for node in txn.workflows.list_nodes(self.workspace_id, workflow_run_id):
                if node.status is WorkflowStatus.BLOCKED:
                    return current
                if node.status is not WorkflowStatus.RUNNING:
                    continue
                segments = txn.workflows.segments_for_node(self.workspace_id, node.node_run_id)
                latest = segments[-1] if segments else None
                if latest is None or latest.status == "active":
                    return current
                if latest.status == "interrupted":
                    interrupted.append(latest)
            repo = txn.workflows.execution_pause
            point = repo.latest_pause_point(
                self.workspace_id, owner="workflow_run", owner_id=workflow_run_id
            )
            open_point = point and point.fact.lifecycle in {"requested", "quiescing", "suspended"}
            resume = bool(
                open_point and point.continuation_command_id and not point.cancel_command_id
            )
            if resume:
                self.dismiss_replan_on_resume(txn, workflow_run_id, point.continuation_command_id)
            if open_point:
                self.pause_service.settle_workflow_pause(
                    txn,
                    point,
                    interrupted[0] if interrupted else None,
                    resumed=resume and not interrupted,
                )
            update = {
                "status": WorkflowStatus.RUNNING if resume else WorkflowStatus.PAUSED,
                "pause_requested": not resume,
                "row_version": current.row_version + 1,
            }
            updated = txn.workflows.save_run(
                current.model_copy(update=update), expected_row_version=current.row_version
            )
            self._emit_run(updated)
            return updated

        return self.journal.transact(work)

    def resume_blocked_run_to_draining(self, workflow_run_id: str) -> WorkflowRun:
        """Recovery resolve-success on a paused blocked run drains instead of running."""

        current = self._require_run(workflow_run_id)
        if current.status is WorkflowStatus.DRAINING:
            return current
        updated = current.model_copy(
            update={"status": WorkflowStatus.DRAINING, "row_version": current.row_version + 1}
        )
        updated = self.journal.workflows.save_run(updated, expected_row_version=current.row_version)
        self._emit_run(updated)
        return updated

    def set_pending_user_cancel(
        self, workflow_run_id: str, *, command_id: str | None = None
    ) -> WorkflowRun:
        """Record a terminal intent and the cancel fact of any open pause cycle."""

        def work(txn):
            current = self._require_run(workflow_run_id)
            if current.pending_terminal_intent == "user_cancel" and not current.status.terminal:
                return current
            if unavailable := workflow_run_action_reason(current, "cancel"):
                raise ApplicationError(ApplicationErrorCode.INVALID, unavailable)
            point = txn.workflows.execution_pause.latest_pause_point(
                self.workspace_id, owner="workflow_run", owner_id=workflow_run_id
            )
            if point and current.pause_requested and point.fact.lifecycle != "resumed":
                self.pause_service.record_cancel(
                    workflow_run_id=workflow_run_id,
                    control_generation=point.fact.control_generation,
                    cancel_command_id=command_id or f"cmd_{uuid4().hex}",
                )
            updated = current.model_copy(
                update={
                    "pending_terminal_intent": "user_cancel",
                    "row_version": current.row_version + 1,
                }
            )
            updated = txn.workflows.save_run(updated, expected_row_version=current.row_version)
            self._emit_run(updated)
            return updated

        return self.journal.transact(work)

    def _run_terminal(self, workflow_run_id: str, target: WorkflowStatus) -> WorkflowRun:
        current = self._require_run(workflow_run_id)
        if current.status is target:
            return current
        updated = current.model_copy(
            update={
                "status": target,
                "completed_at": self.clock(),
                "row_version": current.row_version + 1,
            }
        )
        updated = self.journal.workflows.save_run(updated, expected_row_version=current.row_version)
        self._emit_run(updated)
        return updated

    def _require_run(self, workflow_run_id: str) -> WorkflowRun:
        current = self.journal.workflows.get_run(self.workspace_id, workflow_run_id)
        if current is None:
            raise ValueError("WorkflowRun is missing")
        return current

"""Project durable leaf outcomes and settle node and run transactions."""

from __future__ import annotations

from morrow.application.execution_pause import ExecutionPauseService
from morrow.application.recovery import RecoveryService
from morrow.application.turns import SessionPersistence
from morrow.application.workflows.finalizer import (
    blocking_workflow_review,
)
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.domain import (
    SessionHealth,
    TaskRunStatus,
    canonical_json_bytes,
    sha256_digest,
)
from morrow.core.models import AgentStopCode, FinishReason
from morrow.core.store import StorageError, StorageErrorCode
from morrow.core.workflows.contracts import (
    ArtifactBinding,
    ContractRef,
    node_output_artifact_id,
)
from morrow.core.workflows.replan import (
    AffectedTaskFact,
    ReplanEvidenceRef,
    ReplanRequest,
    ReplanSignal,
)
from morrow.core.workflows.runs import NodeRun, WorkflowRun, WorkflowStatus
from morrow.runtime.conversation import ConversationLogError
from morrow.runtime.durable_log import restore_conversation_log

_REASON_PREFIXES = {
    "budget_exhausted",
    "deadline_exceeded",
    "output_contract_unsatisfied",
    "policy_revoked",
    "read_contract_drift",
}


def pause_reason_for_stop_code(stop_code: AgentStopCode | None) -> str:
    if stop_code is AgentStopCode.USER_PAUSE:
        return "user_interrupt"
    if stop_code is AgentStopCode.PROCESS_INTERRUPTED:
        return "process_interrupt"
    return "provider_failure"


def classify_terminal_reason(message: str | None) -> str | None:
    if not message:
        return None
    head = message.split(":", 1)[0].strip()
    return head if head in _REASON_PREFIXES else None


def has_committed_final_assistant(journal, workspace_id: str, session_id: str) -> bool:
    log = restore_conversation_log(journal, workspace_id, session_id)
    turns = log.snapshot().public_turns()
    return bool(turns and turns[-1].final_assistant is not None and not turns[-1].is_closed)


class NodeSettlement:
    def __init__(self, storage, lifecycle):
        self.journal = storage.journal
        self.workspace_id = storage.workspace_id
        self.artifacts = storage.artifacts
        self.transitions = lifecycle.transitions
        self.finalizer = lifecycle.finalizer
        self.replan = lifecycle.replan
        self.clock = lifecycle.clock
        self.recovery = RecoveryService(
            self.journal, workspace_id=self.workspace_id, id_source=lifecycle.id_source
        )
        self.pause_service = ExecutionPauseService(
            self.journal, workspace_id=self.workspace_id, clock=self.clock
        )

    def publish_completed_leaf(self, run, definition, node):
        current = self._ready_leaf_node(self.journal, node.node_run_id)
        if current is None:
            return
        if current.parallel_read_digest is None:
            self.transitions.complete_node(current.node_run_id, preserve_terminal=True)
            return

        def work(txn):
            current = self._ready_leaf_node(txn, node.node_run_id)
            if current is None:
                return
            for contract in definition.output_contracts:
                metadata = self.artifacts.get(
                    node_output_artifact_id(current.node_run_id, contract.slot)
                )
                if metadata is None:
                    if contract.required_for_node_completion:
                        raise ApplicationError(
                            ApplicationErrorCode.NEEDS_RECOVERY,
                            "Workflow candidate output is missing",
                        )
                    continue
                txn.workflows.bind_artifact(
                    self.workspace_id,
                    run.workflow_run_id,
                    ArtifactBinding(
                        name=contract.slot,
                        artifact_id=metadata.artifact_id,
                        contract=ContractRef(kind=contract.kind, version=contract.version),
                    ),
                    node_run_id=current.node_run_id,
                    direction="output",
                )
            self.transitions.complete_node(current.node_run_id)

        self.journal.transact(work)

    def _ready_leaf_node(self, journal, node_run_id: str) -> NodeRun | None:
        node = journal.workflows.get_node(self.workspace_id, node_run_id)
        if node is None or node.status.terminal or node.leaf_task_run_id is None:
            return None
        leaf = journal.get_task_run(self.workspace_id, node.leaf_task_run_id)
        return (
            node if leaf is not None and leaf.status is TaskRunStatus.READY_FOR_ACCEPTANCE else None
        )

    def require_settled(self, run: WorkflowRun, node: NodeRun) -> None:
        """A returned drive must leave its node terminal or the run blocked.

        Without this guard an exhausted resume loop would let the serial order
        advance while the node is still RUNNING, admitting a sibling whose
        predecessors completed on a fork. The guard yields to drain semantics:
        on a draining/paused run the pause fact owns the next step.
        """

        current_run = self.require_run(run.workflow_run_id)
        if current_run.status is not WorkflowStatus.RUNNING:
            return
        current_node = self.transitions.get_node(node.node_run_id) or node
        if current_node.status.terminal or current_node.status is WorkflowStatus.BLOCKED:
            return
        self.finalizer.finalize_failure(run.workflow_run_id, reason="node_failed")

    def finalize_when_all_completed(self, workflow_run_id: str) -> WorkflowRun:
        run = self.require_run(workflow_run_id)
        if run.status in (WorkflowStatus.RUNNING, WorkflowStatus.DRAINING):
            nodes = self.journal.workflows.list_nodes(self.workspace_id, workflow_run_id)
            if nodes and all(node.status is WorkflowStatus.COMPLETED for node in nodes):
                if run.pending_terminal_intent == "user_cancel":
                    return self.finalizer.finalize_cancel(workflow_run_id, reason="user_cancelled")
                if self.journal.workflows.list_replan_signals(
                    self.workspace_id, workflow_run_id, pending_only=True
                ):
                    return run
                # Crash-safe: a run whose last node completed but whose success
                # finalization was interrupted is finished here from durable facts.
                if not self._pause_for_blocking_review(workflow_run_id):
                    self.finalizer.finalize_success(workflow_run_id)
                run = self.require_run(workflow_run_id)
        return run

    def settle(
        self,
        workflow_run_id: str,
        node: NodeRun,
        error_message: str | None,
        cancelled: bool,
    ) -> str:
        """Map durable leaf facts to the fixed terminal mapping; 'resume' continues."""

        reason = classify_terminal_reason(error_message)
        run = self.require_run(workflow_run_id)
        if run.status.terminal:
            return "terminal"
        node = self.transitions.get_node(node.node_run_id) or node
        leaf = (
            self.journal.get_task_run(self.workspace_id, node.leaf_task_run_id)
            if node.leaf_task_run_id is not None
            else None
        )
        report = self.leaf_report(node) if node.conversation_session_id else None
        blocking = report is not None and any(item.blocking for item in report.items)
        user_cancel = (
            cancelled
            or run.pending_terminal_intent == "user_cancel"
            or (leaf is not None and leaf.status is TaskRunStatus.CANCELLED)
        )
        completed = leaf is not None and leaf.status is TaskRunStatus.READY_FOR_ACCEPTANCE
        if completed:
            # A committed leaf stays completed even when a cancellation arrives
            # afterwards; the cancel still stops every not-yet-started node.
            revision = self.journal.workflows.get_revision(
                self.workspace_id, run.workflow_revision_id
            )
            definition = next(n for n in revision.nodes if n.node_id == node.node_id)
            self.publish_completed_leaf(run, definition, node)
            user_cancel |= (
                self.require_run(workflow_run_id).pending_terminal_intent == "user_cancel"
            )
        if blocking:
            self.finalizer.mark_blocked(workflow_run_id, user_cancel=user_cancel)
            return "blocked"
        if user_cancel or reason == "policy_revoked":
            self.finalizer.finalize_cancel(
                workflow_run_id,
                reason="user_cancelled" if user_cancel else "policy_revoked",
            )
            return "terminal"
        if completed:
            if self.journal.workflows.list_replan_signals(
                self.workspace_id, workflow_run_id, pending_only=True
            ):
                return "continue"
            nodes = self.journal.workflows.list_nodes(self.workspace_id, workflow_run_id)
            if all(item.status is WorkflowStatus.COMPLETED for item in nodes):
                # Success finalization waits for every declared node, not only
                # the exported-output producers.
                if self._pause_for_blocking_review(workflow_run_id):
                    return "continue"
                self.finalizer.finalize_success(workflow_run_id)
                return "terminal"
            return "continue"
        if (
            error_message is not None
            and error_message.startswith("paused:")
            and node.status is WorkflowStatus.QUEUED
        ):
            # Pause won the admission race and the rolled-back Turn left the node queued.
            return "paused"
        if reason in ("budget_exhausted", "deadline_exceeded"):
            self.finalizer.finalize_failure(workflow_run_id, reason=reason)
            return "terminal"
        if leaf is not None and leaf.status is TaskRunStatus.FAILED:
            self.finalizer.finalize_failure(workflow_run_id, reason=reason or "node_failed")
            return "terminal"
        if (
            leaf is not None
            and leaf.status is TaskRunStatus.OPEN
            and node.status is WorkflowStatus.RUNNING
            and self.journal.has_open_turn_submission(
                self.workspace_id, node.conversation_session_id
            )
        ):
            return "resume"
        if (
            leaf is not None
            and leaf.status is TaskRunStatus.OPEN
            and node.status is WorkflowStatus.RUNNING
        ):
            # A model/provider interruption closes the Turn but deliberately
            # leaves its Workflow TaskRun open. Convert that terminal into the
            # same durable pause cycle used by the user pause path. This keeps
            # the graph alive and makes the next resume append a successor
            # segment instead of rerunning the node from its first admission.
            interrupted = self.latest_interruption(node.conversation_session_id)
            if interrupted is not None:
                reason = pause_reason_for_stop_code(interrupted.stop_code)
                try:
                    self.transitions.request_pause(
                        workflow_run_id,
                        # Key the pause cycle by the interrupted terminal, not a
                        # node-admission constant: a second interruption of the
                        # same admission must open a fresh cycle, and re-running
                        # the settlement for the same terminal must stay
                        # idempotent under the identical id.
                        command_id=f"auto_interrupt_{node.node_run_id}_{interrupted.sequence}",
                        reason=reason,
                    )
                except ApplicationError:
                    return "terminal"
                if self.pause_service.suspend_workflow_node(workflow_run_id, node, interrupted):
                    return "paused"
        if leaf is not None and leaf.status is TaskRunStatus.OPEN and run.pause_requested:
            # A typed interrupted terminal closed this leaf's Turn while the
            # user pause stands: suspend the node's segment with its safe
            # point and settle the drain without a failure mapping (P04.2).
            if self.pause_service.suspend_workflow_node(
                workflow_run_id, node, self.latest_interruption(node.conversation_session_id)
            ):
                return "paused"
        self.finalizer.finalize_failure(workflow_run_id, reason=reason or "node_failed")
        return "terminal"

    def latest_interruption(self, session_id: str | None):
        """Read only the terminal fact for a leaf; never infer from an error string."""
        if not session_id:
            return None
        snapshot = restore_conversation_log(self.journal, self.workspace_id, session_id).snapshot()
        if not snapshot.records:
            return None
        terminal = snapshot.records[-1]
        if getattr(terminal, "finish_reason", None) is not FinishReason.INTERRUPTED:
            return None
        return terminal

    def _pause_for_blocking_review(self, workflow_run_id: str) -> bool:
        """Chat task-plans pause for a fix+new Review instead of completing needs_revision."""

        run = self.require_run(workflow_run_id)
        if (
            run.pending_terminal_intent == "user_cancel"
            or run.status.terminal
            or self.replan is None
        ):
            return False
        if self.replan.planning_binding(run) is None:
            return False
        revision = self.journal.workflows.get_revision(self.workspace_id, run.workflow_revision_id)
        nodes = self.journal.workflows.list_nodes(self.workspace_id, workflow_run_id)
        bindings = self.journal.workflows.list_bindings(self.workspace_id, workflow_run_id)
        try:
            review = blocking_workflow_review(
                revision,
                nodes,
                bindings,
                artifacts=self.finalizer.artifacts,
                resolver=self.finalizer.outputs,
                workflow_run_id=workflow_run_id,
            )
        except ApplicationError:
            return False
        if review is None:
            return False
        producer = next(
            (
                node
                for node in nodes
                if node.node_id == review.node_id and node.status is WorkflowStatus.COMPLETED
            ),
            None,
        )
        if producer is None:
            return False
        existing = self.journal.workflows.list_replan_signals(self.workspace_id, workflow_run_id)
        producer_signals = [
            signal for signal in existing if signal.node_run_id == producer.node_run_id
        ]
        if producer_signals and all(signal.disposition is not None for signal in producer_signals):
            # Blocking review repair was explicitly rejected or dismissed: do not
            # re-pause in a loop; allow finalization with result_status=needs_revision.
            return False
        signal_id = "rsig_" + producer.node_run_id.removeprefix("nrun_")
        if not producer_signals:
            self.journal.workflows.put_replan_signal(
                ReplanSignal(
                    signal_id=signal_id,
                    workspace_id=self.workspace_id,
                    workflow_run_id=workflow_run_id,
                    node_run_id=producer.node_run_id,
                    request=ReplanRequest(
                        schema_version=2,
                        reason="scope_correction",
                        evidence_refs=(
                            ReplanEvidenceRef(kind="submitted_slot", slot=review.output_slot),
                        ),
                        affected_facts=(
                            AffectedTaskFact(
                                summary=(
                                    "Review reported blocking findings; add a General repair "
                                    "and a new Review. Keep the existing review output."
                                ),
                                impact="invalidate",
                            ),
                        ),
                    ),
                    created_at=self.clock(),
                )
            )
        if not run.pause_requested:
            trigger = sha256_digest(
                canonical_json_bytes(
                    {
                        "kind": "blocking_review",
                        "run_id": workflow_run_id,
                        "node_run_id": producer.node_run_id,
                        "signal_id": signal_id,
                    }
                )
            )[:24]
            paused = self.transitions.request_pause(
                workflow_run_id,
                command_id=f"auto_pause_rev_{trigger}",
                reason="node_boundary",
            )
            return paused.pause_requested or paused.status in (
                WorkflowStatus.DRAINING,
                WorkflowStatus.PAUSED,
            )
        return True

    def finalize_shortcut_metrics(
        self,
        persistence: SessionPersistence,
        agent_run_id: str,
        *,
        finish_reason: FinishReason,
        stop_code: AgentStopCode | None = None,
    ) -> None:
        if self.journal.get_agent_run_terminal_metrics(self.workspace_id, agent_run_id) is not None:
            return
        requests = self.journal.list_model_requests(self.workspace_id, agent_run_id)
        if any(item.state.value == "admitted" for item in requests):
            return
        executions = self.journal.list_executions(self.workspace_id, agent_run_id=agent_run_id)
        if any(item.state.value != "closed" for item in executions):
            return
        persistence.finalize_agent_run(
            agent_run_id=agent_run_id,
            finish_reason=finish_reason,
            stop_code=stop_code,
            model_attempts=sum(1 for item in requests if item.purpose.value == "agent"),
            retry_count=0,
            execution_finished=finish_reason is FinishReason.STOP,
            finalized_at=self.clock(),
        )

    def leaf_report(self, node: NodeRun):
        if node.conversation_session_id is None:
            return None
        try:
            log = restore_conversation_log(
                self.journal, self.workspace_id, node.conversation_session_id
            )
        except StorageError as exc:
            if exc.code is not StorageErrorCode.NEEDS_REPAIR:
                raise
            self.quarantine_leaf_log(node.conversation_session_id)
        except (ConversationLogError, ValueError):
            self.quarantine_leaf_log(node.conversation_session_id)
        return self.recovery.discover(node.conversation_session_id, log)

    def quarantine_leaf_log(self, session_id):
        row = self.journal.get_session(self.workspace_id, session_id)
        if row is not None and row.health is not SessionHealth.QUARANTINED:
            self.journal.save_session(
                self.workspace_id, row.model_copy(update={"health": SessionHealth.QUARANTINED})
            )
        raise ApplicationError(
            ApplicationErrorCode.NEEDS_RECOVERY, "Workflow leaf conversation evidence is damaged"
        ) from None

    def require_run(self, workflow_run_id: str) -> WorkflowRun:
        run = self.transitions.get_run(workflow_run_id)
        if run is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "WorkflowRun is missing")
        return run

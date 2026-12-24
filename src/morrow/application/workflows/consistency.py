"""Dry-run consistency check and safe settlement for finished Workflow runs.

The scan is read-only and bounded: it lists durable residue that a finished run
should never keep — an open leaf TaskRun, an unclosed leaf turn, a missing
terminal metric, a non-terminal node on a terminal run, an open root task, or a
blocking recovery item.

Settlement is opt-in, idempotent and auditable. It only closes a leaf TaskRun
through the journal's owned-leaf transition (terminal Workflows may drain owned
leaf Tasks) when the leaf has no open turn and no unresolved blocking recovery
item; it never runs a business tool, never rewrites a cancelled run back to
running, and never fabricates a tool result.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from morrow.core.application import ApplicationCommandReceipt
from morrow.core.domain import (
    TASK_TRANSITION_ID_PREFIX,
    DurableTaskRunTransition,
    TaskRunPurpose,
    TaskRunStatus,
    canonical_json_bytes,
    sha256_digest,
)
from morrow.core.workflows.runs import WorkflowStatus

CONSISTENCY_OPERATION = "workflow_consistency_settle"
MAX_RUNS = 200

NODE_OPEN_STATUSES = frozenset(
    {WorkflowStatus.QUEUED, WorkflowStatus.RUNNING, WorkflowStatus.BLOCKED}
)


@dataclass(frozen=True)
class ConsistencyFinding:
    kind: str
    workflow_run_id: str
    session_id: str | None = None
    node_run_id: str | None = None
    task_run_id: str | None = None
    agent_run_id: str | None = None
    detail: str = ""

    def wire(self) -> dict:
        return {
            "kind": self.kind,
            "workflow_run_id": self.workflow_run_id,
            "session_id": self.session_id,
            "node_run_id": self.node_run_id,
            "task_run_id": self.task_run_id,
            "agent_run_id": self.agent_run_id,
            "detail": self.detail,
        }


@dataclass
class ConsistencyReport:
    findings: list[ConsistencyFinding] = field(default_factory=list)
    runs_scanned: int = 0
    settled: list[dict] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)
    replayed: bool = False

    def wire(self) -> dict:
        return {
            "runs_scanned": self.runs_scanned,
            "findings": [item.wire() for item in self.findings],
            "settled": list(self.settled),
            "skipped": list(self.skipped),
            "replayed": self.replayed,
        }


class WorkflowConsistencyService:
    def __init__(self, journal, workspace_id, *, id_source=None, clock=None):
        self.journal = journal
        self.workspace_id = workspace_id
        self.id_source = id_source
        self.clock = clock or journal.now

    # Scan --------------------------------------------------------------------

    def scan(self, *, session_id: str | None = None) -> ConsistencyReport:
        return self._scan_with(self.journal, session_id=session_id)

    def _scan_with(self, journal, *, session_id: str | None = None) -> ConsistencyReport:
        report = ConsistencyReport()
        for run in self._runs(journal, session_id):
            report.runs_scanned += 1
            if not run.status.terminal:
                continue
            report.findings.extend(self._run_findings(journal, run))
        return report

    def _runs(self, journal, session_id):
        return journal.workflows.list_runs(
            self.workspace_id, session_id=session_id, limit=MAX_RUNS, newest_first=True
        )

    def _has_blocking_recovery(self, journal, session_id: str | None) -> bool:
        if session_id is None:
            return False
        open_report = journal.get_open_report(self.workspace_id, session_id)
        return open_report is not None and any(
            item.blocking and item.resolution is None for item in open_report.items
        )

    def _run_findings(self, journal, run) -> list[ConsistencyFinding]:
        findings: list[ConsistencyFinding] = []
        root = journal.get_task_run(self.workspace_id, run.root_task_run_id)
        session_id = run.origin_session_id or (root.session_id if root is not None else None)
        if (
            root is not None
            and not root.status.is_terminal
            and (run.status, root.status)
            not in {
                (WorkflowStatus.COMPLETED, TaskRunStatus.READY_FOR_ACCEPTANCE),
                (WorkflowStatus.FAILED, TaskRunStatus.FAILED),
            }
            and journal.workflows.successor_after(run) is None
        ):
            findings.append(
                ConsistencyFinding(
                    "root_task_open",
                    run.workflow_run_id,
                    session_id,
                    task_run_id=root.task_run_id,
                    detail=f"root TaskRun is {root.status.value}",
                )
            )
        checked_recovery_sessions: set[str] = set()
        for node in journal.workflows.list_nodes(self.workspace_id, run.workflow_run_id):
            if node.status in NODE_OPEN_STATUSES:
                findings.append(
                    ConsistencyFinding(
                        "node_not_terminal",
                        run.workflow_run_id,
                        session_id,
                        node_run_id=node.node_run_id,
                        detail=f"NodeRun is {node.status.value}",
                    )
                )
            owner = journal.workflows.get_leaf_ownership(self.workspace_id, node.node_run_id)
            leaf_session_id = owner[0] if owner else None
            leaf = journal.get_task_run(self.workspace_id, owner[1]) if owner else None
            if (
                leaf is not None
                and not leaf.status.is_terminal
                and not (
                    node.status is WorkflowStatus.COMPLETED
                    and leaf.status is TaskRunStatus.READY_FOR_ACCEPTANCE
                )
            ):
                findings.append(
                    ConsistencyFinding(
                        "open_leaf_task",
                        run.workflow_run_id,
                        session_id,
                        node_run_id=node.node_run_id,
                        task_run_id=leaf.task_run_id,
                        detail=f"leaf TaskRun is {leaf.status.value}",
                    )
                )
            if leaf_session_id and journal.has_open_turn_submission(
                self.workspace_id, leaf_session_id
            ):
                findings.append(
                    ConsistencyFinding(
                        "open_leaf_turn",
                        run.workflow_run_id,
                        session_id,
                        node_run_id=node.node_run_id,
                        agent_run_id=node.agent_run_id,
                        detail="leaf session still holds an open turn submission",
                    )
                )
            agent_run_ids = {
                segment.agent_run_id
                for segment in journal.workflows.segments_for_node(
                    self.workspace_id, node.node_run_id
                )
                if segment.agent_run_id is not None
            }
            if node.agent_run_id:
                agent_run_ids.add(node.agent_run_id)
            for agent_run_id in sorted(agent_run_ids):
                if journal.get_agent_run_terminal_metrics(self.workspace_id, agent_run_id):
                    continue
                findings.append(
                    ConsistencyFinding(
                        "missing_terminal_metrics",
                        run.workflow_run_id,
                        session_id,
                        node_run_id=node.node_run_id,
                        agent_run_id=agent_run_id,
                        detail="AgentRun has no terminal metrics",
                    )
                )
            if leaf_session_id and leaf_session_id not in checked_recovery_sessions:
                checked_recovery_sessions.add(leaf_session_id)
                if self._has_blocking_recovery(journal, leaf_session_id):
                    findings.append(
                        ConsistencyFinding(
                            "blocking_recovery",
                            run.workflow_run_id,
                            leaf_session_id,
                            node_run_id=node.node_run_id,
                            detail="unresolved blocking recovery item; resolve it explicitly",
                        )
                    )
        for candidate in (run.origin_session_id, root.session_id if root is not None else None):
            if candidate is None or candidate in checked_recovery_sessions:
                continue
            checked_recovery_sessions.add(candidate)
            if self._has_blocking_recovery(journal, candidate):
                findings.append(
                    ConsistencyFinding(
                        "blocking_recovery",
                        run.workflow_run_id,
                        candidate,
                        detail="unresolved blocking recovery item; resolve it explicitly",
                    )
                )
        return findings

    # Settle ------------------------------------------------------------------

    def settle(self, *, session_id: str | None = None, command_id: str) -> ConsistencyReport:
        """Close only what is provably safe; everything else stays reported."""

        # The request identity is the target scope, not the current finding
        # list: a retry after a successful settle must replay, not conflict
        # because the residue is already gone.
        digest = sha256_digest(
            canonical_json_bytes({"operation": CONSISTENCY_OPERATION, "session_id": session_id})
        )

        def work(txn) -> ConsistencyReport:
            existing = txn.get_application_command_receipt(self.workspace_id, command_id)
            if existing is not None:
                if existing.operation != CONSISTENCY_OPERATION or existing.request_digest != digest:
                    raise ValueError("consistency command ID was reused with a different request")
                report = self._scan_with(txn, session_id=session_id)
                report.replayed = True
                return report

            report = self._scan_with(txn, session_id=session_id)
            for item in report.findings:
                if item.kind != "open_leaf_task" or item.task_run_id is None:
                    continue
                skip_reason = self._eligibility_skip_reason(txn, item)
                if skip_reason is not None:
                    report.skipped.append({**item.wire(), "reason": skip_reason})
                    continue
                applied = self._close_leaf(txn, item)
                if applied is not None:
                    report.settled.append(applied)
                else:
                    report.skipped.append({**item.wire(), "reason": "already_terminal"})
            txn.put_application_command_receipt(
                self.workspace_id,
                ApplicationCommandReceipt(
                    command_id=command_id,
                    workspace_id=self.workspace_id,
                    session_id=session_id,
                    operation=CONSISTENCY_OPERATION,
                    request_digest=digest,
                    result_kind="workflow_run",
                    result_id=report.settled[0]["workflow_run_id"] if report.settled else None,
                ),
            )
            return report

        return self.journal.transact(work)

    def _eligibility_skip_reason(self, txn, item: ConsistencyFinding) -> str | None:
        run = txn.workflows.get_run(self.workspace_id, item.workflow_run_id)
        if run is None or not run.status.terminal:
            return "run_not_terminal"
        root = txn.get_task_run(self.workspace_id, run.root_task_run_id)
        leaf = txn.get_task_run(self.workspace_id, item.task_run_id or "")
        nodes = txn.workflows.list_nodes(self.workspace_id, run.workflow_run_id)
        node = (
            next(
                (candidate for candidate in nodes if candidate.node_run_id == item.node_run_id),
                None,
            )
            if item.node_run_id
            else None
        )
        if (
            leaf is None
            or leaf.purpose is not TaskRunPurpose.WORKFLOW_NODE
            or node is None
            or txn.workflows.get_leaf_ownership(self.workspace_id, node.node_run_id)
            != (leaf.session_id, leaf.task_run_id)
        ):
            return "leaf_not_owned"
        if leaf.status is not TaskRunStatus.OPEN:
            return "leaf_not_open"
        recovery_sessions: list[str] = []
        for candidate in (
            run.origin_session_id,
            root.session_id if root is not None else None,
            *(
                owner[0]
                for entry in nodes
                if (owner := txn.workflows.get_leaf_ownership(self.workspace_id, entry.node_run_id))
            ),
            leaf.session_id if leaf is not None else None,
        ):
            if candidate and candidate not in recovery_sessions:
                recovery_sessions.append(candidate)
        if any(self._has_blocking_recovery(txn, sid) for sid in recovery_sessions):
            return "blocking_recovery"
        leaf_sessions: list[str] = []
        for candidate in (
            node.conversation_session_id if node is not None else None,
            leaf.session_id if leaf is not None else None,
        ):
            if candidate and candidate not in leaf_sessions:
                leaf_sessions.append(candidate)
        if any(txn.has_open_turn_submission(self.workspace_id, sid) for sid in leaf_sessions):
            return "open_turn_needs_recovery"
        return None

    def _close_leaf(self, txn, item: ConsistencyFinding) -> dict | None:
        leaf = txn.get_task_run(self.workspace_id, item.task_run_id or "")
        if leaf is None or leaf.status is not TaskRunStatus.OPEN:
            return None
        transition = DurableTaskRunTransition(
            transition_id=(
                self.id_source.new_id(TASK_TRANSITION_ID_PREFIX)
                if self.id_source is not None
                else f"ttr_consistency_{leaf.task_run_id}"
            ),
            workspace_id=self.workspace_id,
            session_id=leaf.session_id,
            task_run_id=leaf.task_run_id,
            from_status=leaf.status,
            to_status=TaskRunStatus.CANCELLED,
            reason="consistency_settle",
            attempt=leaf.attempt,
            created_at=self.clock(),
        )
        txn.transition_workflow_task(
            self.workspace_id,
            item.workflow_run_id,
            leaf.task_run_id,
            target=TaskRunStatus.CANCELLED,
            transition=transition,
            expected_row_version=leaf.row_version,
        )
        return {
            "workflow_run_id": item.workflow_run_id,
            "node_run_id": item.node_run_id,
            "task_run_id": leaf.task_run_id,
            "from_status": leaf.status.value,
            "to_status": TaskRunStatus.CANCELLED.value,
            "reason": "consistency_settle",
        }

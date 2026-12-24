"""Persistence for runs, nodes, segments, outputs and replan facts."""

import json
from collections import defaultdict
from datetime import UTC, datetime
from typing import get_args

from morrow.adapters.state.workflow_ownership import (
    ACTIVE_WORKFLOW_RUN_PLACEHOLDERS,
    ACTIVE_WORKFLOW_RUN_STATUSES,
)
from morrow.adapters.state.workflow_records import load_workflow_record
from morrow.core.contracts import PauseReason
from morrow.core.domain import TaskRunPurpose, TaskRunStatus
from morrow.core.store import StorageError, StorageErrorCode
from morrow.core.workflows.contracts import ArtifactBinding, ContractRef
from morrow.core.workflows.definitions import (
    WorkflowRevision,
    workflow_admission_deadline,
)
from morrow.core.workflows.replan import ReplanProposal, ReplanSignal
from morrow.core.workflows.runs import (
    NodeRun,
    WorkflowArtifactImport,
    WorkflowExecutionNode,
    WorkflowRun,
    WorkflowStatus,
    validate_run_transition,
)
from morrow.core.workflows.segments import WorkflowNodeSegment
from morrow.core.workflows.topology import stable_topological_order


class SqliteWorkflowRunJournal:
    def __init__(
        self,
        backend,
        *,
        get_task,
        get_artifact,
        get_revision,
        get_agent_run,
        get_permission_snapshot,
    ):
        self.backend = backend
        self.get_revision = get_revision
        self.get_task = get_task
        self.get_artifact = get_artifact
        self.get_agent_run = get_agent_run
        self.get_permission_snapshot = get_permission_snapshot

    def list_replan_signals(self, workspace_id, run_id, *, pending_only=False):
        rows = self.backend.read_all(
            "SELECT body_json FROM workflow_replan_signals "
            "WHERE workspace_id=? AND workflow_run_id=? "
            + ("AND consumed_by IS NULL " if pending_only else "")
            + "ORDER BY signal_id",
            (workspace_id, run_id),
        )
        signals = tuple(ReplanSignal.model_validate_json(row[0]) for row in rows)
        if pending_only:
            return tuple(signal for signal in signals if signal.disposition is None)
        return signals

    def put_replan_signal(self, value: ReplanSignal):
        def work():
            node = self.get_node(value.workspace_id, value.node_run_id)
            leaf = self.get_task(value.workspace_id, node.leaf_task_run_id) if node else None
            if (
                node is None
                or node.workflow_run_id != value.workflow_run_id
                or node.started_at is None
                or leaf is None
                or leaf.status
                not in {
                    TaskRunStatus.READY_FOR_ACCEPTANCE,
                    TaskRunStatus.FAILED,
                    TaskRunStatus.CANCELLED,
                }
            ):
                raise ValueError("ReplanSignal requires its own durable leaf closure")
            existing = load_workflow_record(
                self.backend,
                ReplanSignal,
                "SELECT body_json FROM workflow_replan_signals WHERE node_run_id=?",
                (value.node_run_id,),
            )
            if existing:
                if (
                    existing.model_copy(
                        update={"created_at": value.created_at, "disposition": value.disposition}
                    )
                    != value
                ):
                    raise ValueError("ReplanSignal closure evidence is immutable")
                return existing
            self.backend.executor().execute(
                "INSERT INTO workflow_replan_signals VALUES(?,?,?,?,NULL,?)",
                (
                    value.signal_id,
                    value.workspace_id,
                    value.workflow_run_id,
                    value.node_run_id,
                    value.model_dump_json(),
                ),
            )
            return value

        return self.backend.transact(work)

    def dispose_replan_signals(self, workspace_id, run_id, signal_ids, *, disposition):
        """Record a durable, auditable disposition on unconsumed signals without touching consumed_by."""
        from morrow.core.workflows.replan import ReplanSignalDisposition

        disposition = ReplanSignalDisposition.model_validate(disposition.model_dump())

        def work():
            updated = []
            for signal_id in signal_ids:
                row = self.backend.read_one(
                    "SELECT consumed_by, body_json FROM workflow_replan_signals "
                    "WHERE workspace_id=? AND workflow_run_id=? AND signal_id=?",
                    (workspace_id, run_id, signal_id),
                )
                if row is None:
                    continue
                consumed_by, body = row
                if consumed_by is not None:
                    continue
                signal = ReplanSignal.model_validate_json(body)
                if signal.disposition is not None:
                    if (
                        signal.disposition.status == disposition.status
                        and signal.disposition.reason == disposition.reason
                        and signal.disposition.decided_by == disposition.decided_by
                        and signal.disposition.command_id == disposition.command_id
                    ):
                        updated.append(signal)
                        continue
                    raise ValueError("ReplanSignal disposition conflict")
                next_signal = signal.model_copy(update={"disposition": disposition})
                self.backend.executor().execute(
                    "UPDATE workflow_replan_signals SET body_json=? "
                    "WHERE workspace_id=? AND workflow_run_id=? AND signal_id=? "
                    "AND consumed_by IS NULL",
                    (next_signal.model_dump_json(), workspace_id, run_id, signal_id),
                )
                updated.append(next_signal)
            return tuple(updated)

        return self.backend.transact(work)

    def get_replan_proposal(self, workspace_id, proposal_id):
        return load_workflow_record(
            self.backend,
            ReplanProposal,
            "SELECT body_json FROM workflow_replan_proposals WHERE workspace_id=? AND proposal_id=?",
            (workspace_id, proposal_id),
        )

    def list_replan_proposals(self, workspace_id, run_id):
        rows = self.backend.read_all(
            "SELECT body_json FROM workflow_replan_proposals "
            "WHERE workspace_id=? AND workflow_run_id=? ORDER BY proposal_id",
            (workspace_id, run_id),
        )
        return tuple(ReplanProposal.model_validate_json(row[0]) for row in rows)

    def create_replan_proposal(self, value: ReplanProposal):
        value = ReplanProposal.model_validate_json(value.model_dump_json())

        def work():
            if value.row_version != 1 or self.get_replan_proposal(
                value.workspace_id, value.proposal_id
            ):
                raise ValueError("Replan proposal already exists")
            run = self.get_run(value.workspace_id, value.patch.parent_run_id)
            if run is None or value.patch.workspace_id != value.workspace_id:
                raise ValueError("Replan proposal workspace mismatch")
            for signal_id in value.signal_ids:
                existing_row = self.backend.read_one(
                    "SELECT body_json FROM workflow_replan_signals "
                    "WHERE workspace_id=? AND workflow_run_id=? AND signal_id=? AND consumed_by IS NULL",
                    (value.workspace_id, run.workflow_run_id, signal_id),
                )
                if existing_row is None:
                    raise ValueError("Replan signal consumption conflict")
                if ReplanSignal.model_validate_json(existing_row[0]).disposition is not None:
                    raise ValueError("Replan signal consumption conflict")
                cursor = self.backend.executor().execute(
                    "UPDATE workflow_replan_signals SET consumed_by=? "
                    "WHERE workspace_id=? AND workflow_run_id=? AND signal_id=? AND consumed_by IS NULL RETURNING signal_id",
                    (value.proposal_id, value.workspace_id, run.workflow_run_id, signal_id),
                )
                if len(cursor) != 1:
                    raise ValueError("Replan signal consumption conflict")
            self.backend.executor().execute(
                "INSERT INTO workflow_replan_proposals VALUES(?,?,?,?,?)",
                (
                    value.proposal_id,
                    value.workspace_id,
                    run.workflow_run_id,
                    value.row_version,
                    value.model_dump_json(),
                ),
            )
            return value

        return self.backend.transact(work)

    def decide_replan_proposal(self, value: ReplanProposal, *, expected_row_version):
        value = ReplanProposal.model_validate_json(value.model_dump_json())

        def work():
            old = self.get_replan_proposal(value.workspace_id, value.proposal_id)
            if old is None or old.status != "pending" or old.row_version != expected_row_version:
                raise ValueError("Replan proposal decision conflict")
            mutable = {
                "status",
                "disposition_reason",
                "auto_applied",
                "child_run_id",
                "decided_by",
                "decided_at",
                "row_version",
            }
            if (
                value.row_version != old.row_version + 1
                or value.status == "pending"
                or any(
                    getattr(old, name) != getattr(value, name)
                    for name in ReplanProposal.model_fields.keys() - mutable
                )
            ):
                raise ValueError("Replan proposal facts are immutable")
            self.backend.executor().execute(
                "UPDATE workflow_replan_proposals SET row_version=?, body_json=? WHERE proposal_id=?",
                (value.row_version, value.model_dump_json(), value.proposal_id),
            )
            return value

        return self.backend.transact(work)

    def get_run(self, workspace_id, run_id):
        value = load_workflow_record(
            self.backend,
            WorkflowRun,
            "SELECT body_json FROM workflow_runs WHERE workspace_id=? AND workflow_run_id=?",
            (workspace_id, run_id),
        )
        if value and (value.workspace_id, value.workflow_run_id) != (workspace_id, run_id):
            raise StorageError(StorageErrorCode.NEEDS_REPAIR, "Workflow run identity mismatch")
        return value

    def get_run_with_revision(self, workspace_id, run_id):
        row = self.backend.read_one(
            "SELECT r.body_json,v.body_json FROM workflow_runs r "
            "LEFT JOIN workflow_revisions v ON v.workspace_id=r.workspace_id "
            "AND v.workflow_revision_id=r.workflow_revision_id "
            "WHERE r.workspace_id=? AND r.workflow_run_id=?",
            (workspace_id, run_id),
        )
        if row is None:
            return None
        try:
            run = WorkflowRun.model_validate_json(row[0])
            revision = WorkflowRevision.model_validate_json(row[1])
            if (run.workspace_id, run.workflow_run_id) != (workspace_id, run_id) or (
                revision.workspace_id,
                revision.workflow_revision_id,
            ) != (workspace_id, run.workflow_revision_id):
                raise ValueError("Workflow run or revision identity mismatch")
        except ValueError:
            raise StorageError(
                StorageErrorCode.NEEDS_REPAIR, "Workflow run or revision record is corrupt"
            ) from None
        return run, revision

    def successor_after(self, run):
        return load_workflow_record(
            self.backend,
            WorkflowRun,
            "SELECT body_json FROM workflow_runs WHERE workspace_id=? AND parent_run_id=? "
            "AND root_task_run_id=? AND origin_session_id IS ? "
            "ORDER BY rowid DESC LIMIT 1",
            (run.workspace_id, run.workflow_run_id, run.root_task_run_id, run.origin_session_id),
        )

    def list_runs(
        self, workspace_id, *, after=None, limit=None, session_id=None, newest_first=False
    ):
        where = "r.workspace_id=?"
        params = [workspace_id]
        join = ""
        if session_id is not None:
            join = " JOIN task_runs t ON t.task_run_id=r.root_task_run_id"
            where += " AND (r.origin_session_id=? OR t.session_id=?)"
            params.extend((session_id, session_id))
        if after is not None:
            where += " AND r.workflow_run_id>?"
            params.append(after)
        suffix = ""
        if limit is not None:
            suffix = " LIMIT ?"
            params.append(limit)
        order = "r.rowid DESC" if newest_first else "r.workflow_run_id"
        rows = self.backend.read_all(
            "SELECT r.workflow_run_id,r.body_json FROM workflow_runs r"
            f"{join} WHERE {where} ORDER BY {order}{suffix}",
            tuple(params),
        )
        return self._run_rows(workspace_id, rows)

    def snapshot_runs(self, workspace_id, *, recent_limit=20):
        rows = self.backend.read_all(
            "SELECT workflow_run_id,body_json FROM workflow_runs WHERE workspace_id=? "
            "AND status IN " + ACTIVE_WORKFLOW_RUN_PLACEHOLDERS + " ORDER BY workflow_run_id",
            (workspace_id, *ACTIVE_WORKFLOW_RUN_STATUSES),
        )
        recent = self.backend.read_all(
            "SELECT workflow_run_id,body_json FROM workflow_runs WHERE workspace_id=? "
            "AND status NOT IN "
            + ACTIVE_WORKFLOW_RUN_PLACEHOLDERS
            + " ORDER BY rowid DESC LIMIT ?",
            (workspace_id, *ACTIVE_WORKFLOW_RUN_STATUSES, recent_limit),
        )
        return self._run_rows(workspace_id, sorted((*rows, *recent), key=lambda row: row[0]))

    def latest_origin_repair_run(self, workspace_id, session_id, *, after_run_id=None):
        rows = self.backend.read_all(
            "SELECT r.workflow_run_id,r.body_json FROM workflow_runs r "
            "WHERE r.workspace_id=? AND r.origin_session_id=? "
            "AND r.rowid>coalesce((SELECT rowid FROM workflow_runs "
            "WHERE workspace_id=r.workspace_id AND workflow_run_id=?),0) "
            "AND (r.status IN ('failed','cancelled') OR "
            "(r.status='completed' AND json_extract(r.body_json,'$.result_status')='needs_revision')) "
            "ORDER BY r.rowid DESC LIMIT 1",
            (workspace_id, session_id, after_run_id),
        )
        return next(iter(self._run_rows(workspace_id, rows)), None)

    def runs_for_ids(self, workspace_id, run_ids):
        if not run_ids:
            return ()
        rows = self.backend.read_all(
            "SELECT workflow_run_id, body_json FROM workflow_runs WHERE workspace_id=? "
            "AND workflow_run_id IN (SELECT value FROM json_each(?))",
            (workspace_id, json.dumps(sorted(run_ids))),
        )
        return self._run_rows(workspace_id, rows)

    @staticmethod
    def _run_rows(workspace_id, rows):
        runs = []
        for run_id, body in rows:
            run = WorkflowRun.model_validate_json(body)
            if (run.workspace_id, run.workflow_run_id) != (workspace_id, run_id):
                raise StorageError(StorageErrorCode.NEEDS_REPAIR, "Workflow run identity mismatch")
            runs.append(run)
        return tuple(runs)

    def get_leaf_ownership(self, workspace_id, node_run_id):
        row = self.backend.read_one(
            "SELECT n.node_run_id,n.body_json,n.leaf_session_id,n.leaf_task_run_id,v.body_json "
            "FROM workflow_node_runs n JOIN workflow_runs r "
            "ON r.workspace_id=n.workspace_id AND r.workflow_run_id=n.workflow_run_id "
            "JOIN workflow_revisions v ON v.workspace_id=r.workspace_id "
            "AND v.workflow_revision_id=r.workflow_revision_id "
            "WHERE n.workspace_id=? AND n.node_run_id=?",
            (workspace_id, node_run_id),
        )
        if row is None or not row[2] or not row[3]:
            return None
        node = self._node_row(workspace_id, row[:2])
        try:
            revision = WorkflowRevision.model_validate_json(row[4])
        except ValueError as exc:
            raise StorageError(
                StorageErrorCode.NEEDS_REPAIR, "Workflow revision payload is corrupt"
            ) from exc
        definition = next((item for item in revision.nodes if item.node_id == node.node_id), None)
        if definition is None:
            raise StorageError(StorageErrorCode.NEEDS_REPAIR, "Workflow leaf definition is missing")
        # Direct nodes share the root and never own its conversation.
        return (row[2], row[3]) if definition.conversation_scope == "isolated" else None

    def active_for_root(self, workspace_id, task_run_id):
        row = self.backend.read_one(
            "SELECT workflow_run_id FROM workflow_runs WHERE workspace_id=? AND root_task_run_id=? "
            "AND status IN " + ACTIVE_WORKFLOW_RUN_PLACEHOLDERS,
            (workspace_id, task_run_id, *ACTIVE_WORKFLOW_RUN_STATUSES),
        )
        return self.get_run(workspace_id, row[0]) if row else None

    def active_for_roots(self, workspace_id, task_run_ids):
        if not task_run_ids:
            return {}
        rows = self.backend.read_all(
            "SELECT workflow_run_id,body_json,root_task_run_id FROM workflow_runs WHERE workspace_id=? "
            "AND root_task_run_id IN (SELECT value FROM json_each(?)) "
            "AND status IN " + ACTIVE_WORKFLOW_RUN_PLACEHOLDERS,
            (workspace_id, json.dumps(sorted(task_run_ids)), *ACTIVE_WORKFLOW_RUN_STATUSES),
        )
        try:
            runs = self._run_rows(workspace_id, (row[:2] for row in rows))
        except ValueError:
            raise StorageError(
                StorageErrorCode.NEEDS_REPAIR, "Workflow record is corrupt"
            ) from None
        return {
            row[2]: (run.workflow_run_id, run.status) for row, run in zip(rows, runs, strict=True)
        }

    def has_active_repair(self, workspace_id, parent_run_id):
        return (
            self.backend.read_one(
                "SELECT 1 FROM workflow_task_plan_provenance p JOIN workflow_runs started "
                "ON started.workspace_id=p.workspace_id "
                "AND started.workflow_revision_id=p.workflow_revision_id "
                "JOIN workflow_runs r ON r.workspace_id=started.workspace_id "
                "AND r.root_task_run_id=started.root_task_run_id "
                "WHERE p.workspace_id=? AND p.origin='repair' "
                "AND json_extract(p.body_json,'$.repair_of_run_id')=? AND r.status IN "
                + ACTIVE_WORKFLOW_RUN_PLACEHOLDERS
                + " LIMIT 1",
                (workspace_id, parent_run_id, *ACTIVE_WORKFLOW_RUN_STATUSES),
            )
            is not None
        )

    def has_active_root_run(self, workspace_id, session_id):
        return (
            self.backend.read_one(
                "SELECT 1 FROM workflow_runs r JOIN task_runs t ON t.workspace_id=r.workspace_id "
                "AND t.task_run_id=r.root_task_run_id WHERE r.workspace_id=? AND t.session_id=? "
                "AND r.status IN " + ACTIVE_WORKFLOW_RUN_PLACEHOLDERS + " LIMIT 1",
                (workspace_id, session_id, *ACTIVE_WORKFLOW_RUN_STATUSES),
            )
            is not None
        )

    def active_runs_for_root_session(self, workspace_id, session_id):
        """Non-terminal runs whose root TaskRun belongs to this Session."""
        rows = self.backend.read_all(
            "SELECT r.workflow_run_id FROM workflow_runs r "
            "JOIN task_runs t ON t.workspace_id=r.workspace_id AND t.task_run_id=r.root_task_run_id "
            "WHERE r.workspace_id=? AND t.session_id=? AND r.status IN "
            + ACTIVE_WORKFLOW_RUN_PLACEHOLDERS
            + " ORDER BY r.workflow_run_id",
            (workspace_id, session_id, *ACTIVE_WORKFLOW_RUN_STATUSES),
        )
        return tuple(self.get_run(workspace_id, row[0]) for row in rows)

    def active_runs_for_leaf_session(self, workspace_id, session_id):
        """Non-terminal runs with an admitted node bound to this conversation."""
        rows = self.backend.read_all(
            "SELECT DISTINCT r.workflow_run_id,r.body_json FROM workflow_runs r "
            "JOIN workflow_node_runs n ON n.workspace_id=r.workspace_id "
            "AND n.workflow_run_id=r.workflow_run_id "
            "WHERE r.workspace_id=? AND r.status IN "
            + ACTIVE_WORKFLOW_RUN_PLACEHOLDERS
            + " AND n.leaf_session_id=? AND n.agent_run_id IS NOT NULL "
            "AND json_extract(n.body_json,'$.conversation_session_id')=? "
            "ORDER BY r.workflow_run_id",
            (workspace_id, *ACTIVE_WORKFLOW_RUN_STATUSES, session_id, session_id),
        )
        return self._run_rows(workspace_id, rows)

    def runs_for_root_session(self, workspace_id, session_id):
        """All runs whose root TaskRun belongs to this Session, terminal included."""
        rows = self.backend.read_all(
            "SELECT r.workflow_run_id FROM workflow_runs r "
            "JOIN task_runs t ON t.workspace_id=r.workspace_id AND t.task_run_id=r.root_task_run_id "
            "WHERE r.workspace_id=? AND t.session_id=? ORDER BY r.workflow_run_id",
            (workspace_id, session_id),
        )
        return tuple(self.get_run(workspace_id, row[0]) for row in rows)

    def root_sessions_for_tasks(self, workspace_id, task_ids):
        if not task_ids:
            return {}
        rows = self.backend.read_all(
            "SELECT task_run_id, session_id FROM task_runs WHERE workspace_id=? AND purpose=? "
            "AND task_run_id IN (SELECT value FROM json_each(?))",
            (workspace_id, TaskRunPurpose.USER, json.dumps(sorted(task_ids))),
        )
        return {row[0]: row[1] for row in rows}

    def runs_for_origin_session(self, workspace_id, session_id, *, limit=None):
        """Visible runs of the initiating Session, including legacy roots."""
        rows = self.backend.read_all(
            "SELECT r.body_json FROM workflow_runs r "
            "JOIN task_runs t ON t.workspace_id=r.workspace_id AND t.task_run_id=r.root_task_run_id "
            "WHERE r.workspace_id=? AND (r.origin_session_id=? OR "
            "(r.origin_session_id IS NULL AND t.session_id=?)) "
            "ORDER BY t.created_at_unix DESC, r.workflow_run_id DESC LIMIT ?",
            (workspace_id, session_id, session_id, -1 if limit is None else limit),
        )
        return tuple(WorkflowRun.model_validate_json(row[0]) for row in rows)

    def origins_with_pending_approval(self, workspace_id, session_ids):
        if not session_ids:
            return set()
        rows = self.backend.read_all(
            "SELECT DISTINCT r.origin_session_id FROM workflow_runs r "
            "JOIN workflow_node_segments n "
            "ON n.workspace_id=r.workspace_id AND n.workflow_run_id=r.workflow_run_id "
            "JOIN tool_executions t ON t.workspace_id=n.workspace_id "
            "AND t.agent_run_id=n.agent_run_id JOIN approvals a "
            "ON a.tool_execution_id=t.tool_execution_id "
            "WHERE r.workspace_id=? AND r.origin_session_id IN (SELECT value FROM json_each(?)) "
            "AND t.state='awaiting_approval' AND a.resolution='pending'",
            (workspace_id, json.dumps(sorted(session_ids))),
        )
        return {row[0] for row in rows}

    def unfinished_runs(self, workspace_id):
        # Foreground-origin runs may need explicitly requested recovery.
        # Discover their durable boundaries without reopening an ordinary
        # open turn, including cancel intents written before a restart.
        rows = self.backend.read_all(
            "SELECT r.body_json FROM workflow_runs r WHERE r.workspace_id=? "
            "AND r.status IN "
            + ACTIVE_WORKFLOW_RUN_PLACEHOLDERS
            + " AND (r.origin_session_id IS NOT NULL OR r.status IN ('queued','draining') "
            "OR CASE WHEN json_valid(r.body_json) "
            "THEN json_extract(r.body_json, '$.pending_terminal_intent') END='user_cancel' "
            "OR (r.status='running' AND EXISTS (SELECT 1 FROM workflow_node_runs n "
            "WHERE n.workspace_id=r.workspace_id AND n.workflow_run_id=r.workflow_run_id) "
            "AND NOT EXISTS (SELECT 1 FROM workflow_node_runs n "
            "WHERE n.workspace_id=r.workspace_id AND n.workflow_run_id=r.workflow_run_id "
            "AND n.status<>'completed'))) ORDER BY r.rowid",
            (workspace_id, *ACTIVE_WORKFLOW_RUN_STATUSES),
        )
        return tuple(WorkflowRun.model_validate_json(row[0]) for row in rows)

    def active_origin_statuses(self, workspace_id, session_ids):
        if not session_ids:
            return {}
        rows = self.backend.read_all(
            "SELECT origin_session_id, workflow_run_id, status FROM workflow_runs WHERE workspace_id=? "
            "AND origin_session_id IN (SELECT value FROM json_each(?)) "
            "AND status IN " + ACTIVE_WORKFLOW_RUN_PLACEHOLDERS,
            (workspace_id, json.dumps(sorted(session_ids)), *ACTIVE_WORKFLOW_RUN_STATUSES),
        )
        runs = defaultdict(list)
        for session_id, run_id, status in rows:
            runs[session_id].append((run_id, status))
        return runs

    def has_active_origin_run(self, workspace_id, session_id):
        return (
            self.backend.read_one(
                "SELECT 1 FROM workflow_runs WHERE workspace_id=? AND origin_session_id=? "
                "AND status IN " + ACTIVE_WORKFLOW_RUN_PLACEHOLDERS + " LIMIT 1",
                (workspace_id, session_id, *ACTIVE_WORKFLOW_RUN_STATUSES),
            )
            is not None
        )

    def execution_origin(self, workspace_id, session_id):
        row = self.backend.read_one(
            "SELECT r.origin_session_id FROM workflow_runs r "
            "JOIN task_runs t ON t.workspace_id=r.workspace_id AND t.task_run_id=r.root_task_run_id "
            "WHERE r.workspace_id=? AND t.session_id=? AND r.origin_session_id<>t.session_id "
            "LIMIT 1",
            (workspace_id, session_id),
        )
        return row[0] if row is not None else None

    def nodes_for_conversation_session(self, workspace_id, session_id):
        """Every NodeRun admitted onto this Session as its conversation, any status."""
        rows = self.backend.read_all(
            "SELECT node_run_id,body_json FROM workflow_node_runs "
            "WHERE workspace_id=? AND leaf_session_id=? ORDER BY node_run_id",
            (workspace_id, session_id),
        )
        admitted: list[NodeRun] = []
        for row in rows:
            node = self._node_row(workspace_id, row)
            if (
                node.status in {WorkflowStatus.QUEUED, WorkflowStatus.CANCELLED}
                and node.agent_run_id is None
                and node.conversation_session_id is None
                and node.leaf_task_run_id is None
            ):
                continue
            if node.conversation_session_id != session_id:
                raise StorageError(StorageErrorCode.NEEDS_REPAIR, "Workflow node session mismatch")
            admitted.append(node)
        return tuple(admitted)

    def create_run(self, value: WorkflowRun, nodes: tuple[NodeRun, ...]):
        def work():
            revision = self.get_revision(value.workspace_id, value.workflow_revision_id)
            root = self.get_task(value.workspace_id, value.root_task_run_id)
            if (
                revision is None
                or root is None
                or root.purpose != TaskRunPurpose.USER
                or root.status != TaskRunStatus.OPEN
            ):
                raise ValueError("Workflow root or revision is invalid")
            if (
                value.status != WorkflowStatus.QUEUED
                or value.row_version != 1
                or value.budget_snapshot != revision.budget
            ):
                raise ValueError("Workflow admission must preserve the revision budget")
            if value.origin_session_id is not None and (
                self.backend.read_one(
                    "SELECT 1 FROM sessions WHERE workspace_id=? AND session_id=?",
                    (value.workspace_id, value.origin_session_id),
                )
                is None
                or value.origin_session_id == root.session_id
            ):
                raise ValueError("Workflow origin must be a distinct Session in the workspace")
            direct = revision.nodes[0].conversation_scope == "invoking_session"
            if direct != (value.invoking_client_message_id is not None):
                raise ValueError("Workflow Direct binding does not match its revision scope")
            if direct and value.invoking_root_row_version != root.row_version:
                raise ValueError("Workflow Direct binding does not match the root revision")
            timeout = value.budget_snapshot.admission_timeout_seconds
            expected_deadline = (
                workflow_admission_deadline(value.started_at, timeout)
                if value.started_at is not None
                else None
            )
            if value.started_at is None or value.admission_deadline_at != expected_deadline:
                raise ValueError("Workflow admission deadline does not match its frozen duration")
            if {n.node_id for n in nodes} != {n.node_id for n in revision.nodes} or len(
                nodes
            ) != len(revision.nodes):
                raise ValueError("Workflow must pre-create exactly one NodeRun per node")
            if (
                value.pause_requested
                or value.run_relation != "initial"
                or value.parent_run_id is not None
                or value.effective_lineage_budget_root_run_id != value.workflow_run_id
            ):
                raise ValueError("Workflow admission starts an initial lineage root")
            self.backend.executor().execute(
                "INSERT INTO workflow_runs "
                "(workflow_run_id,workspace_id,workflow_revision_id,root_task_run_id,status,"
                "pause_requested,run_relation,lineage_budget_root_run_id,parent_run_id,body_json,"
                "origin_session_id,origin_command_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    value.workflow_run_id,
                    value.workspace_id,
                    value.workflow_revision_id,
                    value.root_task_run_id,
                    value.status.value,
                    1 if value.pause_requested else 0,
                    value.run_relation,
                    value.effective_lineage_budget_root_run_id,
                    value.parent_run_id,
                    value.model_dump_json(),
                    value.origin_session_id,
                    value.origin_command_id,
                ),
            )
            for node in nodes:
                if (node.workspace_id, node.workflow_run_id, node.status, node.row_version) != (
                    value.workspace_id,
                    value.workflow_run_id,
                    WorkflowStatus.QUEUED,
                    1,
                ):
                    raise ValueError("invalid initial NodeRun")
                self.backend.executor().execute(
                    "INSERT INTO workflow_node_runs "
                    "(node_run_id,workspace_id,workflow_run_id,node_id,attempt,status,body_json,"
                    "agent_run_id,leaf_session_id,leaf_task_run_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        node.node_run_id,
                        node.workspace_id,
                        node.workflow_run_id,
                        node.node_id,
                        node.attempt,
                        node.status.value,
                        node.model_dump_json(),
                        node.agent_run_id,
                        node.conversation_session_id,
                        node.leaf_task_run_id,
                    ),
                )
            order = stable_topological_order(
                (node.node_id for node in revision.nodes), revision.edges
            )
            for ordinal, node_id in enumerate(order):
                self.backend.executor().execute(
                    "INSERT INTO workflow_run_execution_nodes VALUES(?,?,?,?)",
                    (value.workflow_run_id, node_id, ordinal, "initial"),
                )
            self.bind_artifact(value.workspace_id, value.workflow_run_id, value.input_artifacts[0])
            return value

        return self.backend.transact(work)

    def _validate_child_run_invariants(self, parent, value, revision, root, imports):
        if (
            revision is None
            or root is None
            or root.purpose != TaskRunPurpose.USER
            or root.status != TaskRunStatus.OPEN
            or value.workspace_id != parent.workspace_id
            or value.root_task_run_id != parent.root_task_run_id
            or value.parent_run_id != parent.workflow_run_id
            or value.budget_snapshot != revision.budget
            or (value.origin_session_id, value.origin_command_id)
            != (parent.origin_session_id, parent.origin_command_id)
            or value.status is not WorkflowStatus.RUNNING
            or value.pause_requested
            or value.row_version != 1
            or value.started_at is None
        ):
            raise ValueError("Workflow child run facts are invalid")
        if value.run_relation == "continuation":
            budget_root = parent.effective_lineage_budget_root_run_id
            deadline = parent.admission_deadline_at
        else:
            budget_root = value.workflow_run_id
            timeout = value.budget_snapshot.admission_timeout_seconds
            deadline = workflow_admission_deadline(value.started_at, timeout)
        if (value.effective_lineage_budget_root_run_id, value.admission_deadline_at) != (
            budget_root,
            deadline,
        ):
            raise ValueError("Workflow child must preserve its lineage budget and deadline facts")
        if imports:
            self._validate_child_imports(parent, value, revision, imports)

    def _validate_child_imports(self, parent, value, revision, imports):
        workspace_id = parent.workspace_id
        ancestor_ids = set()
        ancestor = parent
        while ancestor is not None:
            if (
                ancestor.workflow_run_id in ancestor_ids
                or ancestor.workflow_run_id == value.workflow_run_id
            ):
                raise ValueError("Workflow run ancestry is cyclic")
            ancestor_ids.add(ancestor.workflow_run_id)
            ancestor = (
                self.get_run(workspace_id, ancestor.parent_run_id)
                if ancestor.parent_run_id
                else None
            )

        contracts = {
            (node.node_id, slot.slot): ContractRef(kind=slot.kind, version=slot.version)
            for node in revision.nodes
            for slot in node.output_contracts
        }
        for item in imports:
            producer = self.get_node(workspace_id, item.source_node_run_id)
            artifact = self.get_artifact(workspace_id, item.artifact_id)
            produced = load_workflow_record(
                self.backend,
                ArtifactBinding,
                "SELECT b.body_json FROM workflow_artifact_bindings b "
                "JOIN workflow_runs r ON r.workflow_run_id=b.workflow_run_id "
                "WHERE r.workspace_id=? AND b.workflow_run_id=? AND b.node_run_id=? "
                "AND b.direction='output' AND b.name=?",
                (
                    workspace_id,
                    item.source_workflow_run_id,
                    item.source_node_run_id,
                    item.output_slot,
                ),
            )
            expected = self.get_effective_output(
                workspace_id, parent.workflow_run_id, item.source_node_id, item.output_slot
            )
            if (
                item.workflow_run_id != value.workflow_run_id
                or item.source_workflow_run_id not in ancestor_ids
                or producer is None
                or (producer.workflow_run_id, producer.node_id)
                != (item.source_workflow_run_id, item.source_node_id)
                or artifact is None
                or (artifact.producer_node_run_id, artifact.output_slot, artifact.contract)
                != (item.source_node_run_id, item.output_slot, item.contract)
                or contracts.get((item.source_node_id, item.output_slot)) != item.contract
                or produced is None
                or (produced.name, produced.artifact_id, produced.contract)
                != (item.output_slot, item.artifact_id, item.contract)
                or expected != produced
            ):
                raise ValueError("Workflow Artifact import is not exact lineage evidence")

    @staticmethod
    def _insert_child_imports(sql, imports):
        for item in imports:
            sql.execute(
                "INSERT INTO workflow_run_artifact_imports VALUES(?,?,?,?,?,?,?,?)",
                (
                    item.workflow_run_id,
                    item.source_workflow_run_id,
                    item.source_node_run_id,
                    item.source_node_id,
                    item.output_slot,
                    item.artifact_id,
                    item.contract.model_dump_json(),
                    int(item.inherited_at.timestamp()),
                ),
            )

    def create_continuation_run(
        self,
        parent: WorkflowRun,
        value: WorkflowRun,
        nodes: tuple[NodeRun, ...],
        execution_nodes: tuple[WorkflowExecutionNode, ...],
        imports: tuple[WorkflowArtifactImport, ...],
        *,
        expected_parent_row_version: int,
    ):
        """Atomically supersede a paused parent and transfer root ownership."""

        def work():
            current = self.get_run(parent.workspace_id, parent.workflow_run_id)
            revision = self.get_revision(value.workspace_id, value.workflow_revision_id)
            root = self.get_task(value.workspace_id, value.root_task_run_id)
            if (
                current is None
                or current != parent
                or current.row_version != expected_parent_row_version
                or current.status is not WorkflowStatus.PAUSED
                or not current.pause_requested
            ):
                raise ValueError("continuation parent revision conflict or parent is not paused")
            parent_nodes = self.list_nodes(parent.workspace_id, parent.workflow_run_id)
            if any(
                item.status in (WorkflowStatus.RUNNING, WorkflowStatus.BLOCKED)
                for item in parent_nodes
            ):
                raise ValueError("continuation requires a drained parent with no Active nodes")
            if value.run_relation != "continuation":
                raise ValueError("continuation child requires a continuation relation")
            self._validate_child_run_invariants(parent, value, revision, root, imports)
            execution_ids = {item.node_id for item in execution_nodes}
            if (
                len(execution_ids) != len(execution_nodes)
                or execution_ids != {item.node_id for item in nodes}
                or any(item.workflow_run_id != value.workflow_run_id for item in execution_nodes)
            ):
                raise ValueError("continuation execution set does not match its NodeRuns")
            if execution_ids - {item.node_id for item in revision.nodes}:
                raise ValueError("continuation execution set references an unknown node")
            for node in nodes:
                if (node.workspace_id, node.workflow_run_id, node.status, node.row_version) != (
                    value.workspace_id,
                    value.workflow_run_id,
                    WorkflowStatus.QUEUED,
                    1,
                ):
                    raise ValueError("invalid continuation NodeRun")
            for item in parent_nodes:
                if item.status is WorkflowStatus.QUEUED:
                    self.save_node(
                        item.model_copy(
                            update={
                                "status": WorkflowStatus.CANCELLED,
                                "completed_at": self.backend.now(),
                                "row_version": item.row_version + 1,
                            }
                        ),
                        expected_row_version=item.row_version,
                    )
            superseded = current.model_copy(
                update={
                    "status": WorkflowStatus.SUPERSEDED,
                    "superseded_reason": "continued_by_patch",
                    "completed_at": self.backend.now(),
                    "row_version": current.row_version + 1,
                }
            )
            self.save_run(superseded, expected_row_version=current.row_version)
            sql = self.backend.executor()
            sql.execute(
                "INSERT INTO workflow_runs "
                "(workflow_run_id,workspace_id,workflow_revision_id,root_task_run_id,status,"
                "pause_requested,run_relation,lineage_budget_root_run_id,parent_run_id,body_json,"
                "origin_session_id,origin_command_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    value.workflow_run_id,
                    value.workspace_id,
                    value.workflow_revision_id,
                    value.root_task_run_id,
                    value.status.value,
                    0,
                    value.run_relation,
                    value.effective_lineage_budget_root_run_id,
                    value.parent_run_id,
                    value.model_dump_json(),
                    value.origin_session_id,
                    value.origin_command_id,
                ),
            )
            for node in nodes:
                sql.execute(
                    "INSERT INTO workflow_node_runs "
                    "(node_run_id,workspace_id,workflow_run_id,node_id,attempt,status,body_json,"
                    "agent_run_id,leaf_session_id,leaf_task_run_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        node.node_run_id,
                        node.workspace_id,
                        node.workflow_run_id,
                        node.node_id,
                        node.attempt,
                        node.status.value,
                        node.model_dump_json(),
                        node.agent_run_id,
                        node.conversation_session_id,
                        node.leaf_task_run_id,
                    ),
                )
            for item in sorted(execution_nodes, key=lambda row: row.topology_ordinal):
                sql.execute(
                    "INSERT INTO workflow_run_execution_nodes VALUES(?,?,?,?)",
                    (
                        item.workflow_run_id,
                        item.node_id,
                        item.topology_ordinal,
                        item.inclusion_reason,
                    ),
                )
            self._insert_child_imports(sql, imports)
            self.bind_artifact(value.workspace_id, value.workflow_run_id, value.input_artifacts[0])
            return value

        return self.backend.transact(work)

    def list_execution_nodes(self, workspace_id, workflow_run_id):
        run = self.get_run(workspace_id, workflow_run_id)
        if run is None:
            return ()
        rows = self.backend.read_all(
            "SELECT node_id, topology_ordinal, inclusion_reason "
            "FROM workflow_run_execution_nodes WHERE workflow_run_id=? "
            "ORDER BY topology_ordinal, node_id",
            (workflow_run_id,),
        )
        return tuple(
            WorkflowExecutionNode(
                workflow_run_id=workflow_run_id,
                node_id=str(row[0]),
                topology_ordinal=int(row[1]),
                inclusion_reason=str(row[2]),
            )
            for row in rows
        )

    def create_rerun(
        self,
        parent: WorkflowRun,
        value: WorkflowRun,
        nodes: tuple[NodeRun, ...],
        execution_nodes: tuple[WorkflowExecutionNode, ...],
        imports: tuple[WorkflowArtifactImport, ...],
    ):
        """Create a post-terminal rerun as a new lineage budget root."""

        def work():
            current = self.get_run(parent.workspace_id, parent.workflow_run_id)
            revision = self.get_revision(value.workspace_id, value.workflow_revision_id)
            root = self.get_task(value.workspace_id, value.root_task_run_id)
            if current != parent or current is None or not current.status.terminal:
                raise ValueError("rerun requires an exact terminal parent")
            if (
                value.run_relation != "rerun"
                or self.active_for_root(value.workspace_id, value.root_task_run_id) is not None
            ):
                raise ValueError("rerun child facts are invalid; resume the failed root first")
            self._validate_child_run_invariants(parent, value, revision, root, imports)
            execution_ids = {item.node_id for item in execution_nodes}
            if (
                len(execution_ids) != len(execution_nodes)
                or execution_ids != {item.node_id for item in nodes}
                or any(item.workflow_run_id != value.workflow_run_id for item in execution_nodes)
                or execution_ids - {item.node_id for item in revision.nodes}
            ):
                raise ValueError("rerun execution set does not match its NodeRuns")
            sql = self.backend.executor()
            sql.execute(
                "INSERT INTO workflow_runs "
                "(workflow_run_id,workspace_id,workflow_revision_id,root_task_run_id,status,"
                "pause_requested,run_relation,lineage_budget_root_run_id,parent_run_id,body_json,"
                "origin_session_id,origin_command_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    value.workflow_run_id,
                    value.workspace_id,
                    value.workflow_revision_id,
                    value.root_task_run_id,
                    value.status.value,
                    0,
                    value.run_relation,
                    value.workflow_run_id,
                    value.parent_run_id,
                    value.model_dump_json(),
                    value.origin_session_id,
                    value.origin_command_id,
                ),
            )
            for node in nodes:
                if (node.workspace_id, node.workflow_run_id, node.status, node.row_version) != (
                    value.workspace_id,
                    value.workflow_run_id,
                    WorkflowStatus.QUEUED,
                    1,
                ):
                    raise ValueError("invalid rerun NodeRun")
                sql.execute(
                    "INSERT INTO workflow_node_runs "
                    "(node_run_id,workspace_id,workflow_run_id,node_id,attempt,status,body_json,"
                    "agent_run_id,leaf_session_id,leaf_task_run_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        node.node_run_id,
                        node.workspace_id,
                        node.workflow_run_id,
                        node.node_id,
                        node.attempt,
                        node.status.value,
                        node.model_dump_json(),
                        node.agent_run_id,
                        node.conversation_session_id,
                        node.leaf_task_run_id,
                    ),
                )
            for item in execution_nodes:
                sql.execute(
                    "INSERT INTO workflow_run_execution_nodes VALUES(?,?,?,?)",
                    (
                        item.workflow_run_id,
                        item.node_id,
                        item.topology_ordinal,
                        item.inclusion_reason,
                    ),
                )
            self._insert_child_imports(sql, imports)
            self.bind_artifact(value.workspace_id, value.workflow_run_id, value.input_artifacts[0])
            return value

        return self.backend.transact(work)

    def list_artifact_imports(self, workspace_id, workflow_run_id):
        rows = self.backend.read_all(
            "SELECT source_workflow_run_id, source_node_run_id, source_node_id, output_slot, "
            "artifact_id, contract_json, inherited_at_unix "
            "FROM workflow_run_artifact_imports i JOIN workflow_runs r USING(workflow_run_id) "
            "WHERE i.workflow_run_id=? AND r.workspace_id=? "
            "ORDER BY source_node_id, output_slot",
            (workflow_run_id, workspace_id),
        )
        return tuple(
            WorkflowArtifactImport(
                workflow_run_id=workflow_run_id,
                source_workflow_run_id=str(row[0]),
                source_node_run_id=str(row[1]),
                source_node_id=str(row[2]),
                output_slot=str(row[3]),
                artifact_id=str(row[4]),
                contract=ContractRef.model_validate_json(row[5]),
                inherited_at=datetime.fromtimestamp(int(row[6]), UTC),
            )
            for row in rows
        )

    def get_effective_output(self, workspace_id, workflow_run_id, node_id, output_slot):
        row = self.backend.read_one(
            "SELECT b.body_json FROM workflow_artifact_bindings b "
            "JOIN workflow_node_runs n ON n.node_run_id=b.node_run_id "
            "WHERE b.workflow_run_id=? AND n.workspace_id=? AND n.node_id=? "
            "AND b.direction='output' AND b.name=?",
            (workflow_run_id, workspace_id, node_id, output_slot),
        )
        if row is not None:
            return ArtifactBinding.model_validate_json(row[0])
        row = self.backend.read_one(
            "SELECT i.artifact_id, i.contract_json FROM workflow_run_artifact_imports i "
            "JOIN workflow_runs r ON r.workflow_run_id=i.workflow_run_id "
            "WHERE r.workspace_id=? AND i.workflow_run_id=? AND i.source_node_id=? "
            "AND i.output_slot=?",
            (workspace_id, workflow_run_id, node_id, output_slot),
        )
        if row is None:
            return None
        return ArtifactBinding(
            name=output_slot,
            artifact_id=str(row[0]),
            contract=ContractRef.model_validate_json(row[1]),
        )

    def output_bindings(self, workspace_id, workflow_run_id):
        return {
            (node_id, name): ArtifactBinding.model_validate_json(body)
            for node_id, name, body in self.backend.read_all(
                "SELECT n.node_id,b.name,b.body_json FROM workflow_artifact_bindings b "
                "JOIN workflow_node_runs n ON n.node_run_id=b.node_run_id "
                "WHERE n.workspace_id=? AND b.workflow_run_id=? AND b.direction='output'",
                (workspace_id, workflow_run_id),
            )
        }

    @staticmethod
    def _node_row(workspace_id, row):
        node_run_id, body = row
        try:
            node = NodeRun.model_validate_json(body)
        except ValueError:
            raise StorageError(
                StorageErrorCode.NEEDS_REPAIR, "Workflow record is corrupt"
            ) from None
        if (node.workspace_id, node.node_run_id) != (workspace_id, node_run_id):
            raise StorageError(StorageErrorCode.NEEDS_REPAIR, "Workflow node identity mismatch")
        return node

    def get_node(self, workspace_id, node_run_id):
        row = self.backend.read_one(
            "SELECT node_run_id,body_json FROM workflow_node_runs "
            "WHERE workspace_id=? AND node_run_id=?",
            (workspace_id, node_run_id),
        )
        return self._node_row(workspace_id, row) if row is not None else None

    def list_nodes(self, workspace_id, workflow_run_id):
        rows = self.backend.read_all(
            "SELECT node_run_id,body_json FROM workflow_node_runs "
            "WHERE workspace_id=? AND workflow_run_id=? ORDER BY node_id, attempt",
            (workspace_id, workflow_run_id),
        )
        return tuple(self._node_row(workspace_id, row) for row in rows)

    # Node execution segments (P02) -------------------------------------------

    def append_segment(self, value):
        """Append one execution segment under the repository's identity rules.

        Rejects unknown nodes, workspace mismatch, leaf-ownership drift, a
        predecessor that is not the node's current tail, and a second active
        segment. Identity columns are immutable once written (trigger guard).
        """
        if not isinstance(value, WorkflowNodeSegment):
            raise ValueError("append_segment requires a WorkflowNodeSegment")

        def work():
            node = self.get_node(value.workspace_id, value.node_run_id)
            if node is None or node.workflow_run_id != value.workflow_run_id:
                raise ValueError("segment node does not belong to the workflow run")
            ownership = self.get_leaf_ownership(value.workspace_id, value.node_run_id)
            refs = (value.leaf_session_id, value.leaf_task_run_id)
            if ownership is not None and refs != ownership:
                raise ValueError("segment leaf references must match the node's leaf ownership")
            if ownership is None and value.leaf_session_id is not None:
                # An invoking_session node owns the root conversation and has
                # no leaf-ownership row: accept the segment only when the refs
                # match the node's own admission binding. A truly unadmitted
                # node binds nothing and stays rejected.
                admitted_refs = (node.conversation_session_id, node.leaf_task_run_id)
                if refs != admitted_refs:
                    raise ValueError("an unadmitted node cannot own a segment conversation")
            if value.previous_segment_id is not None:
                previous = self.get_segment(value.workspace_id, value.previous_segment_id)
                if (
                    previous is None
                    or previous.node_run_id != value.node_run_id
                    or previous.ordinal != value.ordinal - 1
                ):
                    raise ValueError("segment predecessor must be the node's previous tail")
                if previous.status == "active":
                    raise ValueError("a node cannot open a second active segment")
            elif value.ordinal != 1 or self.segments_for_node(
                value.workspace_id, value.node_run_id
            ):
                raise ValueError("only the first segment of a node lacks a predecessor")
            self.backend.executor().execute(
                "INSERT INTO workflow_node_segments (segment_id, workspace_id, "
                "workflow_run_id, node_run_id, ordinal, leaf_session_id, leaf_task_run_id, "
                "agent_run_id, turn_id, status, pause_reason, previous_segment_id, "
                "accepted_command_id, row_version, created_at_unix, updated_at_unix, "
                "body_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    value.segment_id,
                    value.workspace_id,
                    value.workflow_run_id,
                    value.node_run_id,
                    value.ordinal,
                    value.leaf_session_id,
                    value.leaf_task_run_id,
                    value.agent_run_id,
                    value.turn_id,
                    value.status,
                    value.pause_reason,
                    value.previous_segment_id,
                    value.accepted_command_id,
                    value.row_version,
                    int(value.created_at.timestamp()),
                    int(value.updated_at.timestamp()),
                    value.model_dump_json(),
                ),
            )
            return value

        return self.backend.transact(work)

    def close_segment(
        self,
        workspace_id,
        segment_id,
        *,
        status,
        pause_reason=None,
        agent_run_id=None,
        turn_id=None,
        expected_row_version,
    ):
        """Settle an active segment under OCC."""

        if status not in {"interrupted", "completed", "failed", "cancelled"}:
            raise ValueError("close_segment requires a settled status")
        if pause_reason is not None and pause_reason not in get_args(PauseReason):
            raise ValueError("unknown Workflow node pause reason")

        def work():
            current = self.get_segment(workspace_id, segment_id)
            if current is None:
                raise ValueError("WorkflowNodeSegment is missing")
            if current.status != "active":
                if current.status == status:
                    return current
                raise ValueError("WorkflowNodeSegment revision conflict")
            update = {
                "status": status,
                "row_version": current.row_version + 1,
                "updated_at": self.backend.now(),
            }
            if pause_reason is not None:
                update["pause_reason"] = pause_reason
            if agent_run_id is not None:
                update["agent_run_id"] = agent_run_id
            if turn_id is not None:
                update["turn_id"] = turn_id
            value = WorkflowNodeSegment.model_validate({**current.model_dump(), **update})
            self.backend.executor().execute(
                "UPDATE workflow_node_segments SET status=?, pause_reason=?, agent_run_id=?, "
                "turn_id=?, row_version=?, updated_at_unix=?, body_json=? "
                "WHERE segment_id=? AND row_version=? AND status='active'",
                (
                    value.status,
                    value.pause_reason,
                    value.agent_run_id,
                    value.turn_id,
                    value.row_version,
                    int(value.updated_at.timestamp()),
                    value.model_dump_json(),
                    segment_id,
                    expected_row_version,
                ),
            )
            changed = self.backend.executor().execute("SELECT changes()")
            if not changed or int(changed[0][0]) != 1:
                raise ValueError("WorkflowNodeSegment revision conflict")
            return value

        return self.backend.transact(work)

    _SEGMENT_COLUMNS = (
        "segment_id, workspace_id, workflow_run_id, node_run_id, ordinal, "
        "leaf_session_id, leaf_task_run_id, agent_run_id, turn_id, status, "
        "pause_reason, previous_segment_id, accepted_command_id, row_version, "
        "created_at_unix, updated_at_unix, body_json"
    )

    def _segment(self, row):
        """Column-authoritative mapping; body_json only carries audit metadata."""
        if row is None:
            return None
        try:
            audit = WorkflowNodeSegment.model_validate_json(row[16])
            if (int(audit.created_at.timestamp()), int(audit.updated_at.timestamp())) != (
                int(row[14]),
                int(row[15]),
            ):
                raise ValueError("Segment timestamps are inconsistent")
            return WorkflowNodeSegment(
                segment_id=str(row[0]),
                workspace_id=str(row[1]),
                workflow_run_id=str(row[2]),
                node_run_id=str(row[3]),
                ordinal=int(row[4]),
                leaf_session_id=row[5] if row[5] is None else str(row[5]),
                leaf_task_run_id=row[6] if row[6] is None else str(row[6]),
                agent_run_id=row[7] if row[7] is None else str(row[7]),
                turn_id=row[8] if row[8] is None else str(row[8]),
                status=str(row[9]),
                pause_reason=row[10] if row[10] is None else str(row[10]),
                previous_segment_id=row[11] if row[11] is None else str(row[11]),
                accepted_command_id=row[12] if row[12] is None else str(row[12]),
                row_version=int(row[13]),
                created_at=audit.created_at,
                updated_at=audit.updated_at,
            )
        except (ValueError, TypeError, IndexError):
            raise StorageError(
                StorageErrorCode.NEEDS_REPAIR, "Workflow node segment record is corrupt"
            ) from None

    def get_segment(self, workspace_id, segment_id):
        row = self.backend.read_one(
            f"SELECT {self._SEGMENT_COLUMNS} FROM workflow_node_segments "
            "WHERE segment_id=? AND workspace_id=?",
            (segment_id, workspace_id),
        )
        return self._segment(row)

    def segments_for_node(self, workspace_id, node_run_id):
        rows = self.backend.read_all(
            f"SELECT {self._SEGMENT_COLUMNS} FROM workflow_node_segments "
            "WHERE workspace_id=? AND node_run_id=? ORDER BY ordinal",
            (workspace_id, node_run_id),
        )
        return tuple(segment for row in rows if (segment := self._segment(row)) is not None)

    def segments_for_run(self, workspace_id, run_id):
        rows = self.backend.read_all(
            f"SELECT {self._SEGMENT_COLUMNS} FROM workflow_node_segments "
            "WHERE workspace_id=? AND workflow_run_id=? ORDER BY node_run_id, ordinal",
            (workspace_id, run_id),
        )
        grouped = {}
        for row in rows:
            segment = self._segment(row)
            if segment is None:
                continue
            grouped.setdefault(segment.node_run_id, []).append(segment)
        return {node_run_id: tuple(items) for node_run_id, items in grouped.items()}

    def latest_segments_for_run(self, workspace_id, run_id):
        return {
            row[3]: self._segment(row)
            for row in self.backend.read_all(
                f"SELECT {self._SEGMENT_COLUMNS} FROM workflow_node_segments "
                "WHERE workspace_id=? AND workflow_run_id=? AND (node_run_id, ordinal) IN ("
                "SELECT node_run_id, max(ordinal) FROM workflow_node_segments "
                "WHERE workspace_id=? AND workflow_run_id=? GROUP BY node_run_id)",
                (workspace_id, run_id, workspace_id, run_id),
            )
        }

    def node_revision_sum(self, workspace_id, run_id):
        return self.backend.read_one(
            "SELECT coalesce(sum(json_extract(body_json,'$.row_version')),0) "
            "FROM workflow_node_runs WHERE workspace_id=? AND workflow_run_id=?",
            (workspace_id, run_id),
        )[0]

    def current_segment(self, node_run_id):
        """Port view: the node's one active segment, workspace-agnostic."""
        row = self.backend.read_one(
            f"SELECT {self._SEGMENT_COLUMNS} FROM workflow_node_segments "
            "WHERE node_run_id=? AND status='active'",
            (node_run_id,),
        )
        return self._segment(row)

    def first_segment(self, workspace_id, node_run_id):
        row = self.backend.read_one(
            f"SELECT {self._SEGMENT_COLUMNS} FROM workflow_node_segments "
            "WHERE workspace_id=? AND node_run_id=? ORDER BY ordinal LIMIT 1",
            (workspace_id, node_run_id),
        )
        return self._segment(row)

    def segment_directory(self):
        """Frozen ``SegmentDirectoryPort`` view over this repository."""
        return SqliteSegmentDirectory(self)

    def save_run(self, value: WorkflowRun, *, expected_row_version):
        return self._save(value, expected_row_version, node=False)

    def save_node(self, value: NodeRun, *, expected_row_version):
        return self._save(value, expected_row_version, node=True)

    def _save(self, value, expected, *, node):
        value = type(value).model_validate(value.model_dump())

        def work():
            current = (
                self.get_node(value.workspace_id, value.node_run_id)
                if node
                else self.get_run(value.workspace_id, value.workflow_run_id)
            )
            if current == value:
                return current
            if (
                current is None
                or current.row_version != expected
                or value.row_version != expected + 1
            ):
                raise ValueError("Workflow run revision conflict")
            if (
                node
                and current.status is WorkflowStatus.QUEUED
                and value.status is WorkflowStatus.RUNNING
                and self.list_replan_signals(
                    value.workspace_id, value.workflow_run_id, pending_only=True
                )
            ):
                raise ValueError("unconsumed ReplanSignal closes node admission")
            mutable = {"status", "row_version", "completed_at"}
            if node and current.status == WorkflowStatus.QUEUED:
                mutable |= {
                    "started_at",
                    "conversation_session_id",
                    "leaf_task_run_id",
                    "agent_run_id",
                    "effective_node_generation_request_cap",
                    "parallel_read_digest",
                }
            if not node:
                mutable |= {
                    "result_status",
                    "pending_terminal_intent",
                    "pause_requested",
                    "superseded_reason",
                }
            for field in type(value).model_fields.keys() - mutable:
                if getattr(value, field) != getattr(current, field):
                    raise ValueError("frozen Workflow evidence cannot change")
            if current.status != value.status:
                validate_run_transition(current.status, value.status)
            elif (
                current.status.terminal
                or node
                or (
                    current.pending_terminal_intent == value.pending_terminal_intent
                    and current.pause_requested == value.pause_requested
                )
            ):
                raise ValueError("Workflow state did not advance")
            if (
                not node
                and current.pending_terminal_intent == "user_cancel"
                and value.pending_terminal_intent is None
            ):
                raise ValueError("pending cancellation intent cannot be cleared")
            if node and value.agent_run_id is not None:
                definition = self._validate_node_admission(current, value)
            if value.status == WorkflowStatus.COMPLETED:
                if node:
                    available = {
                        binding.name
                        for nid, direction, binding in self.list_bindings(
                            value.workspace_id, value.workflow_run_id
                        )
                        if nid == value.node_run_id and direction == "output"
                    }
                    if (
                        not {
                            s.slot
                            for s in definition.output_contracts
                            if s.required_for_node_completion
                        }
                        <= available
                    ):
                        raise ValueError("completed Node lacks required outputs")
                elif any(
                    n.status != WorkflowStatus.COMPLETED
                    for n in self.list_nodes(value.workspace_id, value.workflow_run_id)
                ):
                    raise ValueError("completed Workflow requires every node to complete")
            table, key = (
                ("workflow_node_runs", "node_run_id")
                if node
                else ("workflow_runs", "workflow_run_id")
            )
            if node:
                self.backend.executor().execute(
                    "UPDATE workflow_node_runs SET status=?, body_json=?, agent_run_id=?, "
                    "leaf_session_id=coalesce(?,leaf_session_id), "
                    "leaf_task_run_id=coalesce(?,leaf_task_run_id) WHERE node_run_id=?",
                    (
                        value.status.value,
                        value.model_dump_json(),
                        value.agent_run_id,
                        value.conversation_session_id,
                        value.leaf_task_run_id,
                        value.node_run_id,
                    ),
                )
            else:
                self.backend.executor().execute(
                    "UPDATE workflow_runs SET status=?, pause_requested=?, body_json=? "
                    "WHERE workflow_run_id=?",
                    (
                        value.status.value,
                        1 if value.pause_requested else 0,
                        value.model_dump_json(),
                        value.workflow_run_id,
                    ),
                )
            return value

        return self.backend.transact(work)

    def _validate_node_admission(self, current: NodeRun, value: NodeRun):
        leaf = self.get_task(value.workspace_id, value.leaf_task_run_id)
        agent = self.get_agent_run(value.workspace_id, value.agent_run_id)
        run = self.get_run(value.workspace_id, value.workflow_run_id)
        revision = self.get_revision(value.workspace_id, run.workflow_revision_id)
        definition = next(n for n in revision.nodes if n.node_id == value.node_id)
        if current.status is WorkflowStatus.QUEUED:
            active = tuple(
                n
                for n in self.list_nodes(value.workspace_id, value.workflow_run_id)
                if n.status in {WorkflowStatus.RUNNING, WorkflowStatus.BLOCKED}
            )
            if len(active) >= run.budget_snapshot.max_concurrency:
                raise ValueError("Workflow concurrency slots are exhausted")
            if active and (
                value.parallel_read_digest is None
                or any(n.parallel_read_digest is None for n in active)
            ):
                raise ValueError("Workflow Writers and unproven nodes require serial admission")
            if value.parallel_read_digest is not None:
                from morrow.core.capabilities import AccessScope

                permission = (
                    self.get_permission_snapshot(value.workspace_id, agent.permission_snapshot_id)
                    if agent and agent.permission_snapshot_id
                    else None
                )
                if (
                    definition.access_mode != "read"
                    or definition.conversation_scope != "isolated"
                    or permission is None
                    or not permission.workspace_read_only
                    or permission.access_scope is not AccessScope.WORKSPACE
                    or permission.grant_id is not None
                    or permission.agent_run_id != value.agent_run_id
                    or permission.tool_schema_digest != agent.snapshot.tool_schema_digest
                ):
                    raise ValueError("parallel read admission requires frozen permission evidence")
        direct = definition.conversation_scope == "invoking_session"
        owner = self.get_leaf_ownership(value.workspace_id, value.node_run_id)
        if direct:
            if (
                owner is not None
                or leaf is None
                or leaf.purpose != TaskRunPurpose.USER
                or leaf.task_run_id != run.root_task_run_id
                or leaf.session_id != value.conversation_session_id
            ):
                raise ValueError("Workflow invoking-session scope mismatch")
        elif owner != (value.conversation_session_id, value.leaf_task_run_id):
            raise ValueError("Workflow node does not own this leaf")
        elif (
            leaf is None
            or leaf.purpose != TaskRunPurpose.WORKFLOW_NODE
            or leaf.session_id != value.conversation_session_id
        ):
            raise ValueError("Workflow leaf scope mismatch")
        if (
            agent is None
            or agent.session_id != leaf.session_id
            or agent.snapshot.definition_ref != definition.agent_definition_ref
            or agent.snapshot.model != definition.resolved_model_ref
        ):
            raise ValueError("Workflow AgentRun attribution mismatch")
        effective_cap = value.effective_node_generation_request_cap
        declared_cap = definition.declared_node_max_agent_generation_requests
        if effective_cap is not None and declared_cap is not None and effective_cap > declared_cap:
            raise ValueError("Workflow node request cap escalates the revision")
        return definition

    def bind_artifact(
        self, workspace_id, run_id, binding: ArtifactBinding, *, node_run_id="", direction="input"
    ):
        def work():
            run = self.get_run(workspace_id, run_id)
            artifact = self.get_artifact(workspace_id, binding.artifact_id)
            if (
                run is None
                or artifact is None
                or artifact.state.value != "available"
                or artifact.contract != binding.contract
            ):
                raise ValueError("Workflow Artifact reference is invalid")
            args = (run_id, node_run_id, direction, binding.name)
            old = self.backend.read_one(
                "SELECT body_json FROM workflow_artifact_bindings WHERE workflow_run_id=? AND node_run_id=? AND direction=? AND name=?",
                args,
            )
            if old:
                if ArtifactBinding.model_validate_json(old[0]) != binding:
                    raise ValueError("Workflow Artifact binding is immutable")
                return binding
            if run.status.terminal:
                raise ValueError("terminal Workflow bindings are immutable")
            if node_run_id:
                node = self.get_node(workspace_id, node_run_id)
                if node is None or node.workflow_run_id != run_id:
                    raise ValueError("Workflow binding node scope mismatch")
                revision = self.get_revision(workspace_id, run.workflow_revision_id)
                declared = next(n for n in revision.nodes if n.node_id == node.node_id)
                if direction == "output":
                    slot = next(
                        (s for s in declared.output_contracts if s.slot == binding.name), None
                    )
                    if slot is None or (slot.kind, slot.version) != (
                        binding.contract.kind,
                        binding.contract.version,
                    ):
                        raise ValueError("Workflow output slot contract mismatch")
                    owner = self.get_leaf_ownership(workspace_id, node_run_id)
                    direct = declared.conversation_scope == "invoking_session"
                    root = self.get_task(workspace_id, run.root_task_run_id)
                    expected_owner = (
                        (root.session_id, root.task_run_id)
                        if direct and root is not None
                        else owner
                    )
                    if expected_owner != (artifact.session_id, artifact.task_run_id):
                        raise ValueError("Workflow output Artifact scope mismatch")
                elif direction == "input":
                    declared_input = next(
                        (b for b in declared.input_bindings if b.input_name == binding.name), None
                    )
                    if declared_input is None or (
                        declared_input.accepts.kind,
                        declared_input.accepts.version,
                    ) != (binding.contract.kind, binding.contract.version):
                        raise ValueError("Workflow input contract mismatch")
                    if declared_input.source == "workflow_input":
                        expected_artifact_id = run.input_artifacts[0].artifact_id
                    else:
                        ref = declared_input.node_output
                        linked = self.get_effective_output(
                            workspace_id, run_id, ref.node_id, ref.output_slot
                        )
                        expected_artifact_id = linked.artifact_id if linked else None
                    if binding.artifact_id != expected_artifact_id:
                        raise ValueError("Workflow input producer mismatch")
                else:
                    raise ValueError("Workflow binding direction is invalid")
                if direction == "output" and (
                    artifact.producer_node_run_id,
                    artifact.output_slot,
                ) != (node_run_id, binding.name):
                    raise ValueError("Workflow Artifact producer mismatch")
            elif direction != "input" or binding != run.input_artifacts[0]:
                raise ValueError("Workflow root only binds its frozen task input")
            else:
                root = self.get_task(workspace_id, run.root_task_run_id)
                if (artifact.session_id, artifact.task_run_id) != (
                    root.session_id,
                    root.task_run_id,
                ):
                    raise ValueError("Workflow input Artifact scope mismatch")
            self.backend.executor().execute(
                "INSERT INTO workflow_artifact_bindings VALUES(?,?,?,?,?,?)",
                (*args, binding.artifact_id, binding.model_dump_json()),
            )
            return binding

        return self.backend.transact(work)

    def list_bindings(self, workspace_id, run_id):
        if self.get_run(workspace_id, run_id) is None:
            return ()
        rows = self.backend.read_all(
            "SELECT node_run_id, direction, body_json FROM workflow_artifact_bindings WHERE workflow_run_id=? ORDER BY node_run_id, direction, name",
            (run_id,),
        )
        return tuple((row[0], row[1], ArtifactBinding.model_validate_json(row[2])) for row in rows)


class SqliteSegmentDirectory:
    """Frozen ``SegmentDirectoryPort`` implementation over the workflow journal.

    Lane C/D and tests may consume this port directly; node identity is
    globally unique so the frozen port methods take no workspace argument.
    """

    def __init__(self, journal: SqliteWorkflowRunJournal) -> None:
        self._journal = journal

    def current_segment(self, node_run_id: str):
        return self._journal.current_segment(node_run_id)

    def segments(self, workflow_run_id: str, node_run_id: str):
        rows = self._journal.backend.read_all(
            f"SELECT {self._journal._SEGMENT_COLUMNS} FROM workflow_node_segments "
            "WHERE workflow_run_id=? AND node_run_id=? ORDER BY ordinal",
            (workflow_run_id, node_run_id),
        )
        return tuple(
            segment for row in rows if (segment := self._journal._segment(row)) is not None
        )

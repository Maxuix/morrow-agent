"""SQLite persistence for TaskRun lifecycle, outcomes, and command receipts."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime

from morrow.adapters.state.transaction import SqliteJournalBackend
from morrow.adapters.state.workflow_ownership import require_user_task
from morrow.core.artifacts import ArtifactKind
from morrow.core.domain import (
    ArtifactReference,
    DurableSession,
    DurableTaskRun,
    DurableTaskRunTransition,
    TaskCommandReceipt,
    TaskOutcome,
    TaskOutcomeEvidenceKind,
    TaskRunPurpose,
    TaskRunStatus,
    canonical_json_bytes,
    session_can_start_work,
    validate_task_transition,
)
from morrow.core.observability import ObservationPoint, ObservationSpan
from morrow.core.store import StorageError, StorageErrorCode

_TASK_INSERT_COLUMNS = (
    "task_run_id, session_id, workspace_id, status, row_version, attempt, "
    "created_at_unix, updated_at_unix, accepted_at_unix, closed_at_unix, purpose, timing_json"
)
_TASK_SELECT = (
    "t.task_run_id, t.session_id, t.workspace_id, t.status, t.row_version, t.attempt, "
    "t.created_at_unix, t.updated_at_unix, t.accepted_at_unix, t.closed_at_unix, t.purpose"
)
_TRANSITION_COLUMNS = (
    "transition_id, workspace_id, session_id, task_run_id, from_status, to_status, "
    "reason, turn_id, command_id, attempt, created_at_unix"
)
_OUTCOME_COLUMNS = (
    "outcome_id, workspace_id, session_id, task_run_id, version, trigger, task_status, "
    "payload_json, payload_bytes, created_at_unix, artifact_refs_json"
)


def _unix(value: datetime) -> int:
    return int(value.timestamp())


def _from_unix(value: object) -> datetime:
    return datetime.fromtimestamp(int(value), UTC)


def _optional_unix(value: datetime | None) -> int | None:
    return _unix(value) if value is not None else None


class SqliteTaskJournal:
    """Bounded Task repository sharing one outer transaction backend."""

    def __init__(
        self,
        backend: SqliteJournalBackend,
        *,
        get_session: Callable[[str, str], DurableSession | None],
        turn_belongs_to_task: Callable[[str, str, str], bool],
        validate_artifact_refs: Callable[..., None],
        replace_artifact_refs: Callable[..., None],
    ) -> None:
        self.backend = backend
        self.get_session = get_session
        self.turn_belongs_to_task = turn_belongs_to_task
        self.validate_artifact_refs = validate_artifact_refs
        self.replace_artifact_refs = replace_artifact_refs

    def get(self, workspace_id: str, task_run_id: str) -> DurableTaskRun | None:
        row = self.backend.read_one(
            f"SELECT {_TASK_SELECT} FROM task_runs t "
            "WHERE t.task_run_id = ? AND t.workspace_id = ?",
            (task_run_id, workspace_id),
        )
        return _task_from_row(row) if row is not None else None

    def for_ids(self, workspace_id: str, task_run_ids: set[str]) -> dict[str, DurableTaskRun]:
        if not task_run_ids:
            return {}
        rows = self.backend.read_all(
            f"SELECT {_TASK_SELECT} FROM task_runs t WHERE t.workspace_id=? "
            "AND t.task_run_id IN (SELECT value FROM json_each(?))",
            (workspace_id, json.dumps(sorted(task_run_ids))),
        )
        return {row[0]: _task_from_row(row) for row in rows}

    def list(self, workspace_id: str, session_id: str) -> tuple[DurableTaskRun, ...]:
        rows = self.backend.read_all(
            f"SELECT {_TASK_SELECT} FROM task_runs t "
            "WHERE t.workspace_id = ? AND t.session_id = ? "
            "ORDER BY t.created_at_unix ASC, t.task_run_id ASC",
            (workspace_id, session_id),
        )
        return tuple(_task_from_row(row) for row in rows)

    def acceptance_candidates(self, workspace_id: str, session_id: str, *, returned=False):
        """Read owned ready tasks or isolated Workflow roots returned for correction."""
        status = TaskRunStatus.OPEN if returned else TaskRunStatus.READY_FOR_ACCEPTANCE
        rows = self.backend.read_all(
            f"""
            SELECT {_TASK_SELECT}, json_extract(o.payload_json, '$.summary'),
                   (SELECT r.workflow_run_id
                    FROM json_each(o.payload_json, '$.evidence_refs') AS evidence
                    JOIN workflow_runs r ON r.workspace_id=t.workspace_id
                       AND r.root_task_run_id=t.task_run_id
                       AND r.workflow_run_id=json_extract(evidence.value, '$.reference_id')
                    WHERE json_extract(evidence.value, '$.kind')='workflow_run'
                    ORDER BY evidence.key DESC LIMIT 1)
            FROM task_runs t
            LEFT JOIN task_outcomes o ON o.outcome_id=(
                SELECT latest.outcome_id FROM task_outcomes latest
                WHERE latest.workspace_id=t.workspace_id AND latest.task_run_id=t.task_run_id
                ORDER BY latest.version DESC LIMIT 1
            )
            WHERE t.workspace_id=? AND t.purpose=? AND t.status=? AND (
                t.session_id=? OR t.task_run_id IN (
                    SELECT root_task_run_id FROM workflow_runs WHERE workspace_id=? AND origin_session_id=?
                )
            )
            AND (NOT ? OR (t.session_id<>? AND EXISTS (
                SELECT 1 FROM task_run_transitions tr WHERE tr.rowid=(
                    SELECT MAX(latest_transition.rowid) FROM task_run_transitions latest_transition
                    WHERE latest_transition.workspace_id=t.workspace_id
                      AND latest_transition.task_run_id=t.task_run_id
                ) AND tr.from_status=? AND tr.to_status=?
            )))
            ORDER BY t.updated_at_unix DESC, t.task_run_id DESC
            """,
            (
                workspace_id,
                TaskRunPurpose.USER,
                status,
                session_id,
                workspace_id,
                session_id,
                returned,
                session_id,
                TaskRunStatus.READY_FOR_ACCEPTANCE,
                TaskRunStatus.OPEN,
            ),
        )
        return tuple(
            (_task_from_row(row), row[11], row[12]) for row in rows if not returned or row[12]
        )

    def default_evidence_task(
        self, workspace_id: str, session_id: str, current_task_id: str | None
    ):
        """Rank owned tasks with visible evidence by its latest durable timestamp."""
        row = self.backend.read_one(
            f"""
            WITH owned_runs AS (
                SELECT workflow_run_id, root_task_run_id FROM workflow_runs
                WHERE workspace_id=?1 AND origin_session_id=?2
                UNION
                SELECT r.workflow_run_id, r.root_task_run_id FROM workflow_runs r
                JOIN task_runs root ON root.workspace_id=r.workspace_id
                    AND root.task_run_id=r.root_task_run_id
                WHERE r.workspace_id=?1 AND root.session_id=?2 AND root.purpose=?4
            ), evidence_scope(root_id, task_id, session_id, node_id) AS (
                SELECT t.task_run_id, t.task_run_id, t.session_id, NULL FROM task_runs t
                WHERE t.workspace_id=?1 AND t.session_id=?2 AND t.purpose=?4
                UNION
                SELECT root.task_run_id, root.task_run_id, root.session_id, NULL
                FROM owned_runs r JOIN task_runs root ON root.workspace_id=?1
                    AND root.task_run_id=r.root_task_run_id AND root.purpose=?4
                UNION ALL
                SELECT r.root_task_run_id, leaf.task_run_id, leaf.session_id, n.node_run_id
                FROM owned_runs r JOIN workflow_node_runs n
                    ON n.workspace_id=?1 AND n.workflow_run_id=r.workflow_run_id
                JOIN task_runs leaf ON leaf.workspace_id=n.workspace_id
                    AND leaf.task_run_id=n.leaf_task_run_id AND leaf.session_id=n.leaf_session_id
                    AND leaf.purpose=?5
            ), evidence_times(root_id, stamp) AS (
                SELECT s.root_id, a.updated_at_unix
                FROM evidence_scope s JOIN artifacts a ON a.workspace_id=?1
                    AND a.session_id=s.session_id AND a.task_run_id=s.task_id
                    AND a.kind<>?6 AND (
                        (s.node_id IS NULL AND json_extract(a.contract_json, '$.kind') IS NOT 'TaskContract')
                        OR a.producer_node_run_id=s.node_id
                    )
                UNION ALL
                SELECT s.root_id,
                    COALESCE(e.closed_at_unix, e.handler_completed_at_unix,
                             e.executing_at_unix, e.created_at_unix)
                FROM evidence_scope s JOIN tool_executions e ON e.workspace_id=?1
                    AND e.session_id=s.session_id AND e.task_run_id=s.task_id
                    AND ((e.tool_name IN ('bash','run_command') AND e.executing_at_unix IS NOT NULL)
                         OR json_array_length(e.facts_json, '$.files')>0)
            ), ranked AS (
                SELECT e.root_id, MAX(e.stamp) AS evidence_at FROM evidence_times e GROUP BY e.root_id
            )
            SELECT {_TASK_SELECT}
            FROM task_runs t JOIN ranked on ranked.root_id=t.task_run_id
            WHERE t.workspace_id=?1 AND t.purpose=?4
            ORDER BY MAX(t.updated_at_unix, ranked.evidence_at) DESC,
                     COALESCE(t.task_run_id=?3, 0) DESC,
                     (SELECT MAX(tr.rowid) FROM task_run_transitions tr
                      WHERE tr.workspace_id=t.workspace_id AND tr.task_run_id=t.task_run_id
                        AND tr.created_at_unix=MAX(t.updated_at_unix, ranked.evidence_at)) DESC,
                     t.task_run_id DESC LIMIT 1
            """,
            (
                workspace_id,
                session_id,
                current_task_id,
                TaskRunPurpose.USER,
                TaskRunPurpose.WORKFLOW_NODE,
                ArtifactKind.WORKSPACE_SNAPSHOT,
            ),
        )
        return _task_from_row(row) if row is not None else None

    def latest_isolated_root_task(self, workspace_id: str, origin_session_id: str):
        row = self.backend.read_one(
            f"""SELECT {_TASK_SELECT} FROM workflow_runs r
                JOIN task_runs t ON t.workspace_id=r.workspace_id AND t.task_run_id=r.root_task_run_id
                WHERE r.workspace_id=? AND r.origin_session_id=? AND t.session_id<>? AND t.purpose=?
                ORDER BY t.created_at_unix DESC, r.workflow_run_id DESC LIMIT 1""",
            (workspace_id, origin_session_id, origin_session_id, TaskRunPurpose.USER),
        )
        return _task_from_row(row) if row is not None else None

    def create(
        self, workspace_id: str, task: DurableTaskRun, *, make_current: bool = False
    ) -> DurableTaskRun:
        def work():
            require_user_task(self.backend, task)
            return self._create(workspace_id, task, make_current=make_current)

        return self.backend.transact(work)

    def _create(
        self, workspace_id: str, task: DurableTaskRun, *, make_current: bool = False
    ) -> DurableTaskRun:
        if task.workspace_id != workspace_id:
            raise StorageError(
                StorageErrorCode.UNAVAILABLE, "operational task is outside the workspace"
            )
        if task.status is not TaskRunStatus.OPEN:
            raise StorageError(StorageErrorCode.UNAVAILABLE, "new operational task must start open")

        def work() -> DurableTaskRun:
            session = self.get_session(workspace_id, task.session_id)
            if session is None:
                raise StorageError(StorageErrorCode.NOT_FOUND, "operational session is missing")
            if not session_can_start_work(session.lifecycle, session.health):
                raise StorageError(
                    StorageErrorCode.UNAVAILABLE,
                    "only an active healthy session can start a task",
                )
            if session.current_task_run_id is not None:
                current = self.get(workspace_id, session.current_task_run_id)
                if current is not None:
                    require_user_task(self.backend, current)
            if make_current and session.current_task_run_id not in {None, task.task_run_id}:
                current = self.get(workspace_id, session.current_task_run_id)
                if current is not None:
                    require_user_task(self.backend, current)
                if current is not None and current.status in {
                    TaskRunStatus.OPEN,
                    TaskRunStatus.READY_FOR_ACCEPTANCE,
                }:
                    raise StorageError(
                        StorageErrorCode.UNAVAILABLE,
                        "an active operational task must be closed before replacement",
                    )
            self.insert(task)
            updated_at = self._session_mutation_time(session, requested=task.updated_at)
            if make_current or session.current_task_run_id is None:
                self.backend.executor().execute(
                    """
                    UPDATE sessions
                    SET current_task_run_id = ?, updated_at_unix = ?
                    WHERE session_id = ? AND workspace_id = ?
                    """,
                    (task.task_run_id, _unix(updated_at), task.session_id, workspace_id),
                )
            else:
                self.backend.executor().execute(
                    """
                    UPDATE sessions
                    SET updated_at_unix = ?
                    WHERE session_id = ? AND workspace_id = ?
                    """,
                    (_unix(updated_at), task.session_id, workspace_id),
                )
            loaded = self.get(workspace_id, task.task_run_id)
            if loaded is None:
                raise StorageError(
                    StorageErrorCode.UNAVAILABLE, "operational task could not be read"
                )
            return loaded

        return self.backend.transact(work)

    def transition(
        self,
        workspace_id: str,
        task_run_id: str,
        *,
        target: TaskRunStatus,
        transition: DurableTaskRunTransition,
        expected_row_version: int,
    ) -> DurableTaskRun:
        def work():
            task = self.get(workspace_id, task_run_id)
            if task is not None:
                require_user_task(self.backend, task)
            return self._transition(
                workspace_id,
                task_run_id,
                target=target,
                transition=transition,
                expected_row_version=expected_row_version,
            )

        return self.backend.transact(work)

    def _transition(
        self, workspace_id, task_run_id, *, target, transition, expected_row_version
    ) -> DurableTaskRun:
        if transition.workspace_id != workspace_id or transition.task_run_id != task_run_id:
            raise StorageError(
                StorageErrorCode.UNAVAILABLE, "operational task transition is outside the workspace"
            )

        def work() -> DurableTaskRun:
            current = self.get(workspace_id, task_run_id)
            if current is None:
                raise StorageError(StorageErrorCode.NOT_FOUND, "operational task is missing")
            if current.row_version != expected_row_version:
                raise StorageError(
                    StorageErrorCode.UNAVAILABLE, "operational task row version is stale"
                )
            if transition.to_status is not target:
                raise StorageError(
                    StorageErrorCode.UNAVAILABLE, "operational task transition target is invalid"
                )
            if transition.from_status is not current.status:
                raise StorageError(
                    StorageErrorCode.UNAVAILABLE, "operational task transition source is stale"
                )
            try:
                validate_task_transition(current.status, target)
            except ValueError as exc:
                raise StorageError(
                    StorageErrorCode.UNAVAILABLE, "operational task transition is not allowed"
                ) from exc
            if transition.session_id != current.session_id:
                raise StorageError(
                    StorageErrorCode.UNAVAILABLE, "operational task transition session is invalid"
                )
            if transition.turn_id is not None and not self.turn_belongs_to_task(
                workspace_id, transition.turn_id, task_run_id
            ):
                raise StorageError(
                    StorageErrorCode.UNAVAILABLE, "operational task transition turn is invalid"
                )
            next_attempt = current.attempt + (
                1 if current.status is TaskRunStatus.FAILED and target is TaskRunStatus.OPEN else 0
            )
            session = self.get_session(workspace_id, current.session_id)
            if session is None:
                raise StorageError(StorageErrorCode.NOT_FOUND, "operational session is missing")
            if target is TaskRunStatus.OPEN and not session_can_start_work(
                session.lifecycle, session.health
            ):
                raise StorageError(
                    StorageErrorCode.UNAVAILABLE,
                    "only an active healthy session can resume a task",
                )
            if target is TaskRunStatus.OPEN and session.current_task_run_id not in {
                None,
                task_run_id,
            }:
                raise StorageError(
                    StorageErrorCode.UNAVAILABLE, "another operational task is already current"
                )
            if transition.attempt != next_attempt:
                raise StorageError(
                    StorageErrorCode.UNAVAILABLE, "operational task transition attempt is invalid"
                )
            now = transition.created_at
            accepted_at = now if target is TaskRunStatus.ACCEPTED else current.accepted_at
            closed_at = now if target.is_terminal else None
            timing = self._transition_timing(current, target, now)
            executor = self.backend.executor()
            executor.execute(
                """
                UPDATE task_runs
                SET status = ?, row_version = ?, attempt = ?, updated_at_unix = ?,
                    accepted_at_unix = ?, closed_at_unix = ?, timing_json = ?
                WHERE task_run_id = ? AND row_version = ?
                """,
                (
                    target.value,
                    current.row_version + 1,
                    next_attempt,
                    _unix(now),
                    _optional_unix(accepted_at),
                    _optional_unix(closed_at),
                    timing,
                    task_run_id,
                    expected_row_version,
                ),
            )
            executor.execute(
                f"INSERT INTO task_run_transitions({_TRANSITION_COLUMNS}) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    transition.transition_id,
                    transition.workspace_id,
                    transition.session_id,
                    transition.task_run_id,
                    current.status.value,
                    target.value,
                    transition.reason,
                    transition.turn_id,
                    transition.command_id,
                    next_attempt,
                    _unix(now),
                ),
            )
            if target.is_terminal:
                executor.execute(
                    """
                    UPDATE sessions
                    SET current_task_run_id = NULL
                    WHERE session_id = ? AND workspace_id = ? AND current_task_run_id = ?
                    """,
                    (current.session_id, workspace_id, task_run_id),
                )
            elif target is TaskRunStatus.OPEN:
                executor.execute(
                    """
                    UPDATE sessions
                    SET current_task_run_id = ?
                    WHERE session_id = ? AND workspace_id = ?
                    """,
                    (task_run_id, current.session_id, workspace_id),
                )
            updated_at = self._session_mutation_time(session, requested=now)
            executor.execute(
                """
                UPDATE sessions
                SET updated_at_unix = ?
                WHERE session_id = ? AND workspace_id = ?
                """,
                (_unix(updated_at), current.session_id, workspace_id),
            )
            loaded = self.get(workspace_id, task_run_id)
            if loaded is None:
                raise StorageError(
                    StorageErrorCode.UNAVAILABLE, "operational task could not be read"
                )
            return loaded

        return self.backend.transact(work)

    def list_transitions(
        self, workspace_id: str, task_run_id: str
    ) -> tuple[DurableTaskRunTransition, ...]:
        rows = self.backend.read_all(
            f"SELECT {_TRANSITION_COLUMNS} FROM task_run_transitions "
            "WHERE workspace_id = ? AND task_run_id = ? "
            "ORDER BY created_at_unix ASC, transition_id ASC",
            (workspace_id, task_run_id),
        )
        return tuple(_transition_from_row(row) for row in rows)

    def put_outcome(self, workspace_id: str, outcome: TaskOutcome) -> TaskOutcome:
        if outcome.workspace_id != workspace_id:
            raise StorageError(
                StorageErrorCode.UNAVAILABLE, "operational outcome is outside the workspace"
            )

        def work() -> TaskOutcome:
            task = self.get(workspace_id, outcome.task_run_id)
            if task is None or task.session_id != outcome.session_id:
                raise StorageError(StorageErrorCode.NOT_FOUND, "operational task is missing")
            if task.purpose == TaskRunPurpose.WORKFLOW_NODE:
                raise StorageError(
                    StorageErrorCode.UNAVAILABLE, "Workflow leaf cannot own TaskOutcome"
                )
            if task.status is not outcome.task_status:
                raise StorageError(
                    StorageErrorCode.UNAVAILABLE, "operational outcome status is stale"
                )
            previous = self.backend.read_one(
                "SELECT MAX(version) FROM task_outcomes WHERE task_run_id = ?",
                (outcome.task_run_id,),
            )
            next_version = (int(previous[0]) if previous and previous[0] is not None else 0) + 1
            if outcome.version != next_version:
                raise StorageError(
                    StorageErrorCode.UNAVAILABLE, "operational outcome version is stale"
                )
            workflow_artifacts = self._validate_workflow_evidence(outcome)
            self.validate_artifact_refs(
                workspace_id,
                tuple(
                    ref
                    for ref in outcome.artifact_refs
                    if ref.artifact_id not in workflow_artifacts
                ),
                session_id=outcome.session_id,
                task_run_id=outcome.task_run_id,
            )
            payload = canonical_json_bytes(outcome.model_dump(mode="json"))
            self.backend.executor().execute(
                f"INSERT INTO task_outcomes({_OUTCOME_COLUMNS}) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    outcome.outcome_id,
                    outcome.workspace_id,
                    outcome.session_id,
                    outcome.task_run_id,
                    outcome.version,
                    outcome.trigger.value,
                    outcome.task_status.value,
                    payload.decode("utf-8"),
                    len(payload),
                    _unix(outcome.created_at),
                    _optional_json(outcome.artifact_refs),
                ),
            )
            self.replace_artifact_refs(
                workspace_id,
                owner_kind="task_outcome",
                owner_id=outcome.outcome_id,
                references=(
                    *outcome.artifact_refs,
                    *(
                        (
                            ArtifactReference(
                                artifact_id=outcome.goal_reference.reference_id,
                                role="workflow_goal",
                            ),
                        )
                        if workflow_artifacts
                        and outcome.goal_reference is not None
                        and outcome.goal_reference.kind == TaskOutcomeEvidenceKind.ARTIFACT
                        else ()
                    ),
                ),
                created_at=outcome.created_at,
                previous_references=(),
            )
            loaded = self.get_outcome(workspace_id, outcome.outcome_id)
            if loaded is None:
                raise StorageError(
                    StorageErrorCode.UNAVAILABLE, "operational outcome could not be read"
                )
            return loaded

        return self.backend.transact(work)

    def _validate_workflow_evidence(self, outcome):
        workflow_refs = [
            ref for ref in outcome.evidence_refs if ref.kind == TaskOutcomeEvidenceKind.WORKFLOW_RUN
        ]
        artifact_ids = set()
        for ref in workflow_refs:
            row = self.backend.read_one(
                "SELECT workspace_id, root_task_run_id FROM workflow_runs WHERE workflow_run_id=?",
                (ref.reference_id,),
            )
            if row != (outcome.workspace_id, outcome.task_run_id):
                raise StorageError(
                    StorageErrorCode.UNAVAILABLE, "Outcome Workflow reference scope mismatch"
                )
        # Bindings of any Run rooted at this Task are this Task's own Workflow
        # evidence: acceptance carry-forward may reference them without the
        # snapshot markers (an accepted Outcome is not a result snapshot).
        rooted = self.backend.read_all(
            "SELECT workflow_run_id FROM workflow_runs WHERE workspace_id=? AND root_task_run_id=?",
            (outcome.workspace_id, outcome.task_run_id),
        )
        for run_row in (*((ref.reference_id,) for ref in workflow_refs), *rooted):
            artifact_ids.update(
                row[0]
                for row in self.backend.read_all(
                    "SELECT artifact_id FROM workflow_artifact_bindings WHERE workflow_run_id=?",
                    (run_row[0],),
                )
            )
        markers = [ref for ref in workflow_refs if ref.role == "workflow_result_snapshot"]
        ready = [ref for ref in outcome.evidence_refs if ref.role == "workflow_ready_transition"]
        if markers or ready:
            if len(markers) != 1 or len(ready) != 1:
                raise StorageError(
                    StorageErrorCode.UNAVAILABLE,
                    "Workflow snapshot requires its exact ready transition",
                )
            transition = self.backend.read_one(
                "SELECT workspace_id, task_run_id, to_status FROM task_run_transitions WHERE transition_id=?",
                (ready[0].reference_id,),
            )
            if transition != (outcome.workspace_id, outcome.task_run_id, "ready_for_acceptance"):
                raise StorageError(
                    StorageErrorCode.UNAVAILABLE, "Workflow ready transition mismatch"
                )
        if (
            outcome.goal_reference is not None
            and outcome.goal_reference.kind == TaskOutcomeEvidenceKind.ARTIFACT
            and workflow_refs
        ):
            if outcome.goal_reference.reference_id not in artifact_ids:
                raise StorageError(
                    StorageErrorCode.UNAVAILABLE, "Workflow input goal reference mismatch"
                )
        for reference in outcome.artifact_refs:
            if reference.artifact_id in artifact_ids:
                row = self.backend.read_one(
                    "SELECT workspace_id, state FROM artifacts WHERE artifact_id=?",
                    (reference.artifact_id,),
                )
                if row != (outcome.workspace_id, "available"):
                    raise StorageError(
                        StorageErrorCode.UNAVAILABLE, "Workflow Outcome Artifact is unavailable"
                    )
        return artifact_ids

    def get_outcome(self, workspace_id: str, outcome_id: str) -> TaskOutcome | None:
        row = self.backend.read_one(
            f"SELECT {_OUTCOME_COLUMNS} FROM task_outcomes "
            "WHERE outcome_id = ? AND workspace_id = ?",
            (outcome_id, workspace_id),
        )
        return _outcome_from_row(row) if row is not None else None

    def list_outcomes(self, workspace_id: str, task_run_id: str) -> tuple[TaskOutcome, ...]:
        rows = self.backend.read_all(
            f"SELECT {_OUTCOME_COLUMNS} FROM task_outcomes "
            "WHERE workspace_id = ? AND task_run_id = ? ORDER BY version ASC",
            (workspace_id, task_run_id),
        )
        return tuple(_outcome_from_row(row) for row in rows)

    def latest_outcome(self, workspace_id: str, task_run_id: str) -> TaskOutcome | None:
        row = self.backend.read_one(
            f"SELECT {_OUTCOME_COLUMNS} FROM task_outcomes "
            "WHERE workspace_id=? AND task_run_id=? ORDER BY version DESC LIMIT 1",
            (workspace_id, task_run_id),
        )
        return _outcome_from_row(row) if row is not None else None

    def get_command_receipt(self, workspace_id: str, command_id: str) -> TaskCommandReceipt | None:
        row = self.backend.read_one(
            "SELECT payload_json FROM command_receipts "
            "WHERE receipt_kind='task_command' AND workspace_id=? AND receipt_key=?",
            (workspace_id, command_id),
        )
        if row is None:
            return None
        receipt = _receipt_from_row(row)
        return receipt

    def put_command_receipt(
        self, workspace_id: str, receipt: TaskCommandReceipt
    ) -> TaskCommandReceipt:
        if receipt.workspace_id != workspace_id:
            raise StorageError(
                StorageErrorCode.UNAVAILABLE, "operational task command is outside the workspace"
            )

        def work() -> TaskCommandReceipt:
            if self.get_session(workspace_id, receipt.session_id) is None:
                raise StorageError(StorageErrorCode.NOT_FOUND, "operational session is missing")
            if receipt.task_run_id is not None:
                task = self.get(workspace_id, receipt.task_run_id)
                if task is None or task.session_id != receipt.session_id:
                    raise StorageError(
                        StorageErrorCode.UNAVAILABLE, "operational task command target is invalid"
                    )
                if receipt.task_status is not None and receipt.task_status is not task.status:
                    raise StorageError(
                        StorageErrorCode.UNAVAILABLE,
                        "operational task command status is inconsistent",
                    )
                if receipt.row_version is not None and receipt.row_version != task.row_version:
                    raise StorageError(
                        StorageErrorCode.UNAVAILABLE,
                        "operational task command version is inconsistent",
                    )
            if receipt.result_task_run_id is not None:
                result_task = self.get(workspace_id, receipt.result_task_run_id)
                if result_task is None or result_task.session_id != receipt.session_id:
                    raise StorageError(
                        StorageErrorCode.UNAVAILABLE, "operational task command result is invalid"
                    )
            if receipt.outcome_id is not None:
                outcome = self.get_outcome(workspace_id, receipt.outcome_id)
                if outcome is None or outcome.session_id != receipt.session_id:
                    raise StorageError(
                        StorageErrorCode.UNAVAILABLE, "operational task command outcome is invalid"
                    )
            self.backend.executor().execute(
                "INSERT INTO command_receipts(receipt_kind,workspace_id,session_id,receipt_key,"
                "command_id,request_digest,payload_json,revision,created_at_unix) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "task_command",
                    receipt.workspace_id,
                    receipt.session_id,
                    receipt.command_id,
                    receipt.command_id,
                    receipt.request_digest,
                    receipt.model_dump_json(),
                    receipt.row_version,
                    _unix(receipt.created_at),
                ),
            )
            loaded = self.get_command_receipt(workspace_id, receipt.command_id)
            if loaded is None:
                raise StorageError(
                    StorageErrorCode.UNAVAILABLE,
                    "operational task command receipt could not be read",
                )
            return loaded

        return self.backend.transact(work)

    def _transition_timing(
        self, task: DurableTaskRun, target: TaskRunStatus, now: datetime
    ) -> str | None:
        row = self.backend.read_one(
            "SELECT timing_json FROM task_runs WHERE workspace_id=? AND task_run_id=?",
            (task.workspace_id, task.task_run_id),
        )
        raw = row[0]
        if raw is None:
            return None  # Historical tasks never acquire a fabricated start point.
        span = ObservationSpan.model_validate_json(raw)
        if target is TaskRunStatus.ACCEPTED and span.end is not None:
            return raw  # The prior ready-for-acceptance transition delivered the result.
        end = None if target is TaskRunStatus.OPEN else ObservationPoint.capture(wall=lambda: now)
        return ObservationSpan(start=span.start, end=end).model_dump_json()

    def insert(self, task: DurableTaskRun) -> None:
        self.backend.executor().execute(
            f"INSERT INTO task_runs({_TASK_INSERT_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                task.task_run_id,
                task.session_id,
                task.workspace_id,
                task.status.value,
                task.row_version,
                task.attempt,
                _unix(task.created_at),
                _unix(task.updated_at),
                _optional_unix(task.accepted_at),
                _optional_unix(task.closed_at),
                task.purpose.value,
                ObservationSpan(
                    start=ObservationPoint.capture(wall=lambda: task.created_at)
                ).model_dump_json(),
            ),
        )

    def _session_mutation_time(
        self, session: DurableSession, *, requested: datetime | None
    ) -> datetime:
        return self.backend.session_mutation_time(
            session,
            requested=requested,
            load_current=lambda: self.get_session(session.workspace_id, session.session_id),
        )


def _optional_json(value: object | None) -> str | None:
    if value is None:
        return None
    if hasattr(value, "model_dump"):
        dumped = value.model_dump(mode="json")
    elif isinstance(value, (tuple, list)):
        dumped = [
            item.model_dump(mode="json") if hasattr(item, "model_dump") else item for item in value
        ]
    else:
        dumped = value
    return canonical_json_bytes(dumped).decode("utf-8")


def _task_from_row(row: tuple[object, ...]) -> DurableTaskRun:
    return DurableTaskRun(
        task_run_id=str(row[0]),
        session_id=str(row[1]),
        workspace_id=str(row[2]),
        status=TaskRunStatus(str(row[3])),
        row_version=int(row[4]),
        attempt=int(row[5]),
        created_at=_from_unix(row[6]),
        updated_at=_from_unix(row[7]),
        accepted_at=_from_unix(row[8]) if row[8] is not None else None,
        closed_at=_from_unix(row[9]) if row[9] is not None else None,
        purpose=str(row[10]),
    )


def _transition_from_row(row: tuple[object, ...]) -> DurableTaskRunTransition:
    return DurableTaskRunTransition(
        transition_id=str(row[0]),
        workspace_id=str(row[1]),
        session_id=str(row[2]),
        task_run_id=str(row[3]),
        from_status=TaskRunStatus(str(row[4])) if row[4] is not None else None,
        to_status=TaskRunStatus(str(row[5])),
        reason=str(row[6]),
        turn_id=str(row[7]) if row[7] is not None else None,
        command_id=str(row[8]) if row[8] is not None else None,
        attempt=int(row[9]),
        created_at=_from_unix(row[10]),
    )


def _outcome_from_row(row: tuple[object, ...]) -> TaskOutcome:
    try:
        payload = json.loads(str(row[7]))
        if not isinstance(payload, dict):
            raise ValueError("operational outcome is not a mapping")
        outcome = TaskOutcome.model_validate(payload)
        artifact_refs = _artifact_refs_from_raw(row[10])
        if (
            outcome.outcome_id != str(row[0])
            or outcome.workspace_id != str(row[1])
            or outcome.session_id != str(row[2])
            or outcome.task_run_id != str(row[3])
            or outcome.version != int(row[4])
            or outcome.trigger.value != str(row[5])
            or outcome.task_status.value != str(row[6])
            or len(canonical_json_bytes(payload)) != int(row[8])
            or _unix(outcome.created_at) != int(row[9])
            or tuple(outcome.artifact_refs) != artifact_refs
        ):
            raise ValueError("operational outcome metadata does not match its payload")
        return outcome
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise StorageError(
            StorageErrorCode.NEEDS_REPAIR, "operational outcome payload is invalid"
        ) from exc


def _artifact_refs_from_raw(raw: object) -> tuple[ArtifactReference, ...]:
    try:
        payload = json.loads(str(raw))
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise StorageError(
            StorageErrorCode.NEEDS_REPAIR, "operational artifact references are invalid"
        ) from exc
    if not isinstance(payload, list):
        raise StorageError(
            StorageErrorCode.NEEDS_REPAIR, "operational artifact references are invalid"
        )
    try:
        return tuple(ArtifactReference.model_validate(item) for item in payload)
    except (TypeError, ValueError) as exc:
        raise StorageError(
            StorageErrorCode.NEEDS_REPAIR, "operational artifact references are invalid"
        ) from exc


def _receipt_from_row(row: tuple[object, ...]) -> TaskCommandReceipt:
    try:
        return TaskCommandReceipt.model_validate_json(str(row[0]))
    except (TypeError, ValueError) as exc:
        raise StorageError(
            StorageErrorCode.NEEDS_REPAIR, "operational task command receipt is invalid"
        ) from exc

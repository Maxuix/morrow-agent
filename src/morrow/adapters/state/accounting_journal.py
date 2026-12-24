"""Project durable request rows without reading conversation, prompts or aggregates as charges."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from morrow.core.accounting import PlanningRequestLedger, RequestAccount, TaskRequestLedger
from morrow.core.domain import TaskRunPurpose, TaskRunStatus
from morrow.core.models import ModelCost, ModelRef, ModelUsage
from morrow.core.observability import ObservationSpan
from morrow.core.store import StorageError, StorageErrorCode
from morrow.core.workflows.planning import PlanningBinding, PlanningOperation, TaskPlanProvenance
from morrow.core.workflows.runs import WorkflowStatus

if TYPE_CHECKING:
    from morrow.adapters.state.transaction import SqliteJournalBackend

_PLANNING_STATES = {
    "running": "admitted",
    "succeeded": "completed",
    "failed": "failed",
    "cancelled": "cancelled",
    "interrupted": "interrupted",
}


class SqliteAccountingJournal:
    def __init__(self, backend: SqliteJournalBackend, *, tasks, runs, observations, workflows):
        self.backend = backend
        self.tasks = tasks
        self.runs = runs
        self.observations = observations
        self.workflows = workflows

    def planning(self, workspace_id: str, operation_id: str) -> PlanningRequestLedger | None:
        """Export planning that has or has yet to acquire a Workflow root."""

        def read():
            row = self.backend.read_one(
                "SELECT body_json FROM workflow_planning_operations "
                "WHERE workspace_id=? AND planning_operation_id=?",
                (workspace_id, operation_id),
            )
            if row is None:
                return None
            return self._planning(PlanningOperation.model_validate_json(row[0]))

        return self.backend.read_snapshot(read)

    def root_task(self, workspace_id: str, task_run_id: str) -> TaskRequestLedger | None:
        return self.backend.read_snapshot(lambda: self._root_task(workspace_id, task_run_id))

    def _planning(self, operation: PlanningOperation) -> PlanningRequestLedger:
        workspace_id = operation.workspace_id
        operation_id = operation.planning_operation_id
        repo = self.workflows.planning
        binding = repo.binding(workspace_id, operation.session_id, operation.planning_binding_id)
        if binding is None:
            raise StorageError(StorageErrorCode.NEEDS_REPAIR, "planning request binding is missing")

        requests = {}
        for _, _, sequence, state, start, end, _, _, raw in repo.outcomes(
            workspace_id, operation_id, layer="model_request"
        ):
            request = self._planning_request(
                operation_id,
                sequence,
                state,
                start,
                end,
                json.loads(raw or "{}"),
                binding.context_ref.model,
            )
            previous = requests.setdefault(request.request_id, request)
            if previous != request:
                raise StorageError(
                    StorageErrorCode.NEEDS_REPAIR, "conflicting planning request facts"
                )

        for (raw,) in self.backend.read_all(
            "SELECT body_json FROM workflow_planning_requests WHERE planning_operation_id=?",
            (operation_id,),
        ):
            value = json.loads(raw)
            sequence = value.get("request_sequence")
            request_id = f"{operation_id}.{sequence}"
            if request_id in requests:
                continue
            start = value.get("timing_start")
            if start is not None:
                value["timing"] = {"start": start}
            request = self._planning_request(
                operation_id,
                sequence,
                value["status"],
                value.get("started_at"),
                value.get("ended_at"),
                value,
                binding.context_ref.model,
            )
            requests[request.request_id] = request

        rows = tuple(sorted(requests.values(), key=lambda request: request.ordinal))
        complete = (
            operation.status not in {"queued", "running"}
            and all(row.state != "admitted" for row in rows)
            and [row.ordinal for row in rows] == list(range(1, len(rows) + 1))
            and (
                bool(rows)
                or operation.operation == "validate"
                or operation.status in {"cancelled", "expired"}
            )
        )
        return PlanningRequestLedger(
            operation_id=operation_id, inventory_complete=complete, requests=rows
        )

    @staticmethod
    def _planning_request(operation_id, sequence, state, start, end, value, model):
        try:
            return RequestAccount(
                source="planning",
                request_id=f"{operation_id}.{sequence}",
                planning_operation_id=operation_id,
                purpose="planning",
                ordinal=sequence,
                state=_PLANNING_STATES[state],
                model=ModelRef.model_validate(value.get("model") or model),
                admitted_at=start,
                settled_at=end,
                usage=ModelUsage.model_validate(value.get("usage") or {}),
                cost=ModelCost.model_validate(value.get("cost") or {}),
                timing=value.get("timing"),
            )
        except (KeyError, TypeError, ValueError):
            raise StorageError(
                StorageErrorCode.NEEDS_REPAIR, "planning request facts are invalid"
            ) from None

    def _root_task(self, workspace_id: str, task_run_id: str) -> TaskRequestLedger | None:
        root = self.tasks.get(workspace_id, task_run_id)
        if root is None or root.purpose is not TaskRunPurpose.USER:
            return None
        runs = self.backend.read_all(
            "SELECT workflow_run_id,status FROM workflow_runs "
            "WHERE workspace_id=? AND root_task_run_id=? ORDER BY workflow_run_id",
            (workspace_id, task_run_id),
        )
        complete = root.status is not TaskRunStatus.OPEN and all(
            WorkflowStatus(status).terminal for _, status in runs
        )
        requests = []
        spans = []
        all_agent_timed = True
        for agent_id, workflow_id in self._agent_runs(workspace_id, task_run_id):
            agent = self.runs.get_agent_run(workspace_id, agent_id)
            observation = self.observations.get_agent_run_observation(workspace_id, agent_id)
            if agent is None or observation is None:
                complete = False
                all_agent_timed = False
                continue
            metrics = observation.terminal_metrics
            complete &= (
                metrics is not None
                and metrics.model_attempts == len(observation.requests)
                and all(row.state != "admitted" for row in observation.requests)
                and [row.attempt_ordinal for row in observation.requests]
                == list(range(1, len(observation.requests) + 1))
            )
            if metrics is not None and metrics.timing is not None:
                spans.append(metrics.timing)
            else:
                all_agent_timed = False
            requests.extend(
                RequestAccount(
                    source="agent_run",
                    request_id=row.model_request_id,
                    purpose=row.purpose.value,
                    state=row.state.value,
                    ordinal=row.attempt_ordinal,
                    model=agent.snapshot.model,
                    agent_run_id=agent_id,
                    workflow_run_id=workflow_id,
                    admitted_at=row.admitted_at,
                    settled_at=row.settled_at,
                    usage=row.usage,
                    cost=row.cost,
                    timing=row.timing,
                )
                for row in observation.requests
            )
        initial_operations = []
        all_planning_timed = True
        for operation, initial in self._planning_operations(workspace_id, task_run_id):
            ledger = self._planning(operation)
            complete &= ledger.inventory_complete
            if initial:
                initial_operations.append(operation)
            for row in ledger.requests:
                if row.timing is None or row.timing.seconds is None:
                    all_planning_timed = False
                if row.timing is not None:
                    spans.append(row.timing)
                requests.append(row)

        row = self.backend.read_one(
            "SELECT timing_json FROM task_runs WHERE workspace_id=? AND task_run_id=?",
            (workspace_id, task_run_id),
        )
        timing = ObservationSpan.model_validate_json(row[0]) if row[0] is not None else None
        admission = root.created_at
        if timing is not None:
            admission = timing.start.at_utc
        if initial_operations:
            # Admission precedes WorkflowRun creation on a planned task.
            first = initial_operations[0]
            if first.observation_start is not None and timing is not None:
                planned = first.observation_start
                if planned.clock_domain_id != timing.start.clock_domain_id:
                    timing = ObservationSpan(start=planned, end=timing.end)
                    admission = planned.at_utc
                elif planned.offset_seconds < timing.start.offset_seconds:
                    timing = ObservationSpan(start=planned, end=timing.end)
                    admission = planned.at_utc
            elif first.created_at <= admission:
                admission = first.created_at
                timing = None

        delivered = timing.end.at_utc if timing and timing.end else None
        if delivered is None and root.status is not TaskRunStatus.OPEN:
            transitions = self.tasks.list_transitions(workspace_id, task_run_id)
            if root.status is TaskRunStatus.ACCEPTED:
                delivered = next(
                    (
                        row.created_at
                        for row in reversed(transitions)
                        if row.to_status is TaskRunStatus.READY_FOR_ACCEPTANCE
                    ),
                    root.closed_at,
                )
            else:
                delivered = root.closed_at or (transitions[-1].created_at if transitions else None)
        return TaskRequestLedger(
            root_task_run_id=task_run_id,
            inventory_complete=complete,
            requests=tuple(sorted(requests, key=lambda row: (row.source, row.request_id))),
            admitted_at=admission,
            delivered_at=delivered,
            task_timing=timing,
            execution_spans=tuple(spans),
            execution_timing_complete=complete and all_agent_timed and all_planning_timed,
        )

    def _agent_runs(self, workspace_id, task_run_id):
        # Direct nodes share the root TaskRun. Attribute each AgentRun to its
        # own segment and count it once when it is also found through the root.
        return self.backend.read_all(
            "WITH candidates(agent_id,workflow_id) AS ("
            " SELECT a.agent_run_id,NULL FROM turns t JOIN agent_runs a USING(turn_id)"
            " JOIN sessions s ON s.session_id=t.session_id"
            " WHERE s.workspace_id=? AND t.task_run_id=?"
            " UNION ALL"
            " SELECT s.agent_run_id,w.workflow_run_id FROM workflow_runs w"
            " JOIN workflow_node_segments s USING(workspace_id,workflow_run_id)"
            " WHERE w.workspace_id=? AND w.root_task_run_id=? AND s.agent_run_id IS NOT NULL"
            ") SELECT agent_id,MAX(workflow_id) FROM candidates GROUP BY agent_id ORDER BY agent_id",
            (workspace_id, task_run_id) * 2,
        )

    def _planning_operations(self, workspace_id, task_run_id):
        # Match only explicit workflow parents or initial starts that consumed a
        # binding. Later starts of the same draft do not acquire earlier charges.
        bindings = self.backend.read_all(
            "SELECT DISTINCT b.body_json FROM workflow_planning_bindings b "
            "JOIN workflow_runs w ON w.workspace_id=b.workspace_id AND ("
            "w.workflow_run_id=json_extract(b.body_json,'$.parent_run_id') OR EXISTS ("
            " SELECT 1 FROM workflow_task_plan_provenance p"
            " WHERE p.workspace_id=w.workspace_id AND p.workflow_revision_id=w.workflow_revision_id"
            " AND p.planning_binding_id=b.planning_binding_id"
            ")) WHERE w.workspace_id=? AND w.root_task_run_id=? ORDER BY b.planning_binding_id",
            (workspace_id, task_run_id),
        )
        operations = []
        for (raw,) in bindings:
            try:
                binding = PlanningBinding.model_validate_json(raw)
                owners = self.backend.read_all(
                    "SELECT p.body_json FROM workflow_task_plan_provenance p "
                    "WHERE p.workspace_id=? AND p.planning_binding_id=? ORDER BY p.rowid",
                    (workspace_id, binding.planning_binding_id),
                )
                provenances = tuple(
                    TaskPlanProvenance.model_validate_json(owner_raw) for (owner_raw,) in owners
                )
                raw_operations = self.backend.read_all(
                    "SELECT rowid,body_json FROM workflow_planning_operations "
                    "WHERE workspace_id=? AND planning_binding_id=? ORDER BY rowid",
                    (workspace_id, binding.planning_binding_id),
                )
                parsed_operations = tuple(
                    (rowid, PlanningOperation.model_validate_json(op_raw))
                    for rowid, op_raw in raw_operations
                )
            except ValueError:
                raise StorageError(
                    StorageErrorCode.NEEDS_REPAIR, "planning provenance facts are invalid"
                ) from None
            parent = (
                self.workflows.get_run(workspace_id, binding.parent_run_id)
                if binding.parent_run_id
                else None
            )
            for rowid, operation in parsed_operations:
                if parent is not None:
                    if parent.root_task_run_id == task_run_id:
                        operations.append((rowid, operation, False))
                    continue
                owner = next(
                    (p for p in provenances if self._consumes_operation(p, operation)),
                    None,
                )
                if owner is not None and owner.root_task_run_id == task_run_id:
                    operations.append((rowid, operation, True))
        return tuple((op, initial) for _, op, initial in sorted(operations))

    @staticmethod
    def _consumes_operation(provenance: TaskPlanProvenance, operation: PlanningOperation) -> bool:
        return operation.planning_operation_id in provenance.planning_operation_ids

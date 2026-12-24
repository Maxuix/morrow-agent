"""Planning OCC and ownership on the existing operational transaction backend."""

import json

from morrow.adapters.state.workflow_records import load_workflow_record
from morrow.core.domain import canonical_json_bytes
from morrow.core.execution import StaleRowVersionError
from morrow.core.workflows.planning import (
    DraftVersion,
    PlanDecision,
    PlanningBinding,
    PlanningOperation,
    TaskPlanProvenance,
)

_EVENT_OPERATION_ID = (
    "CASE WHEN json_valid(body_json) THEN json_extract(body_json, '$.operation_id') END"
)


class SqlitePlanningJournal:
    def __init__(self, workflows):
        self.workflows = workflows
        self.backend = workflows.backend

    def binding(self, workspace_id, session_id, identity=None):
        if identity is None:
            active = self.active_bindings(workspace_id, session_id, limit=2)
            return active[0] if len(active) == 1 else None
        return load_workflow_record(
            self.backend,
            PlanningBinding,
            "SELECT body_json FROM workflow_planning_bindings WHERE workspace_id=? AND session_id=? "
            "AND planning_binding_id=?",
            (workspace_id, session_id, identity),
        )

    def active_bindings(self, workspace_id, session_id, *, limit=24):
        items = self.backend.read_all(
            "SELECT body_json FROM workflow_planning_bindings "
            "WHERE workspace_id=? AND session_id=? AND status='active' "
            "ORDER BY rowid DESC LIMIT ?",
            (workspace_id, session_id, limit),
        )
        return tuple(PlanningBinding.model_validate_json(row[0]) for row in items)

    def binding_for_parent(self, workspace_id, session_id, parent_run_id):
        return load_workflow_record(
            self.backend,
            PlanningBinding,
            "SELECT body_json FROM workflow_planning_bindings "
            "WHERE workspace_id=? AND session_id=? AND status='active' "
            "AND parent_run_id=?",
            (workspace_id, session_id, parent_run_id or ""),
        )

    def binding_for_draft(self, workspace_id, session_id, draft_id):
        return load_workflow_record(
            self.backend,
            PlanningBinding,
            "SELECT body_json FROM workflow_planning_bindings "
            "WHERE workspace_id=? AND session_id=? AND current_draft_id=?",
            (workspace_id, session_id, draft_id),
        )

    def save_binding(self, value, *, expected=0):
        def work():
            session = self.backend.read_one(
                "SELECT workspace_id FROM sessions WHERE session_id=?", (value.session_id,)
            )
            if session is None or session[0] != value.workspace_id:
                raise ValueError("planning Session ownership mismatch")
            old = self.binding(value.workspace_id, value.session_id, value.planning_binding_id)
            if (old.row_version if old else 0) != expected or value.row_version != expected + 1:
                raise StaleRowVersionError("stale planning binding")
            if old and (
                old.status != "active"
                or any(
                    getattr(old, k) != getattr(value, k)
                    for k in (
                        "workspace_id",
                        "session_id",
                        "origin_interaction_id",
                        "mode",
                        "parent_run_id",
                        "parent_revision_id",
                        "created_at",
                        "context_ref",
                    )
                )
            ):
                raise ValueError("planning binding identity or terminal state is immutable")
            if value.parent_run_id:
                parent = self.workflows.get_run(value.workspace_id, value.parent_run_id)
                if parent is None or parent.workflow_revision_id != value.parent_revision_id:
                    raise ValueError("planning parent mismatch")
            if value.current_draft_id:
                other = self.backend.read_one(
                    "SELECT 1 FROM workflow_planning_bindings WHERE workspace_id=? "
                    "AND current_draft_id=? AND planning_binding_id<>?",
                    (value.workspace_id, value.current_draft_id, value.planning_binding_id),
                )
                if other:
                    raise ValueError("draft belongs to another plan")
            args = (
                value.workspace_id,
                value.session_id,
                value.current_draft_id,
                value.status,
                value.row_version,
                json.dumps(list(value.artifact_ids), ensure_ascii=False, separators=(",", ":")),
                value.model_dump_json(),
                value.planning_binding_id,
            )
            if old:
                self.backend.executor().execute(
                    "UPDATE workflow_planning_bindings SET workspace_id=?,session_id=?,"
                    "current_draft_id=?,status=?,row_version=?,artifact_ids_json=?,body_json=? "
                    "WHERE planning_binding_id=?",
                    args,
                )
            else:
                if value.status == "active":
                    current = self.binding_for_parent(
                        value.workspace_id, value.session_id, value.parent_run_id
                    )
                    if current is not None:
                        raise ValueError("active plan already exists for this parent scope")
                self.backend.executor().execute(
                    "INSERT INTO workflow_planning_bindings(workspace_id,session_id,current_draft_id,"
                    "status,row_version,artifact_ids_json,body_json,planning_binding_id,parent_run_id) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (*args, value.parent_run_id or ""),
                )
            return value

        return self.backend.transact(work)

    def operation(self, workspace_id, session_id, identity):
        return load_workflow_record(
            self.backend,
            PlanningOperation,
            "SELECT body_json FROM workflow_planning_operations WHERE workspace_id=? "
            "AND session_id=? AND planning_operation_id=?",
            (workspace_id, session_id, identity),
        )

    def command(self, workspace_id, command_id):
        return load_workflow_record(
            self.backend,
            PlanningOperation,
            "SELECT body_json FROM workflow_planning_operations WHERE workspace_id=? AND command_id=?",
            (workspace_id, command_id),
        )

    def save_operation(self, value, *, expected=0):
        def work():
            old = self.operation(value.workspace_id, value.session_id, value.planning_operation_id)
            if (old.row_version if old else 0) != expected or value.row_version != expected + 1:
                raise StaleRowVersionError("stale planning operation")
            if old:
                immutable = (
                    "workspace_id",
                    "session_id",
                    "planning_binding_id",
                    "operation",
                    "command_id",
                    "request_digest",
                    "accepted_request_json",
                    "base_draft_id",
                    "base_draft_version",
                    "created_at",
                    "observation_start",
                )
                if old.status not in {"queued", "running"} or any(
                    getattr(old, k) != getattr(value, k) for k in immutable
                ):
                    raise ValueError("planning operation is immutable")
            binding = self.binding(value.workspace_id, value.session_id, value.planning_binding_id)
            if binding is None:
                raise ValueError("planning operation ownership mismatch")
            if old is None and value.base_draft_id != binding.current_draft_id:
                raise ValueError("planning baseline belongs to another binding")
            if value.status == "succeeded" and value.result_draft_id != binding.current_draft_id:
                raise ValueError("planning result belongs to another binding")
            if value.base_draft_id and not self.version(
                value.workspace_id, value.base_draft_id, value.base_draft_version
            ):
                raise ValueError("planning baseline is missing")
            args = (
                value.workspace_id,
                value.session_id,
                value.planning_binding_id,
                value.command_id,
                value.status,
                value.row_version,
                value.result_draft_id,
                value.result_draft_version,
                value.model_dump_json(),
                value.planning_operation_id,
            )
            if old:
                self.backend.executor().execute(
                    "UPDATE workflow_planning_operations SET workspace_id=?,session_id=?,planning_binding_id=?,"
                    "command_id=?,status=?,row_version=?,result_draft_id=?,result_draft_version=?,body_json=? "
                    "WHERE planning_operation_id=?",
                    args,
                )
            else:
                self.backend.executor().execute(
                    "INSERT INTO workflow_planning_operations(workspace_id,session_id,planning_binding_id,"
                    "command_id,status,row_version,result_draft_id,result_draft_version,body_json,planning_operation_id) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    args,
                )
            self.event(
                value.workspace_id,
                value.session_id,
                {
                    "operation_id": value.planning_operation_id,
                    "status": value.status,
                    "row_version": value.row_version,
                    "error_code": value.error_code,
                },
            )
            return value

        return self.backend.transact(work)

    def save_outcome(
        self,
        workspace_id,
        planning_operation_id,
        *,
        layer,
        attempt,
        request_sequence,
        outcome,
        started_at,
        ended_at,
        reason=None,
        revision=1,
        body_json=None,
    ):
        self.backend.executor().execute(
            "INSERT INTO workflow_planning_request_outcomes(workspace_id,planning_operation_id,"
            "layer,attempt,request_sequence,outcome,started_at,ended_at,reason,revision,body_json) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                workspace_id,
                planning_operation_id,
                layer,
                attempt,
                request_sequence,
                outcome,
                started_at,
                ended_at,
                reason,
                revision,
                body_json,
            ),
        )

    def outcomes(self, workspace_id, planning_operation_id, *, layer=None):
        if layer is None:
            return self.backend.read_all(
                "SELECT layer,attempt,request_sequence,outcome,started_at,ended_at,reason,"
                "revision,body_json FROM workflow_planning_request_outcomes "
                "WHERE workspace_id=? AND planning_operation_id=? ORDER BY rowid",
                (workspace_id, planning_operation_id),
            )
        return self.backend.read_all(
            "SELECT layer,attempt,request_sequence,outcome,started_at,ended_at,reason,"
            "revision,body_json FROM workflow_planning_request_outcomes "
            "WHERE workspace_id=? AND planning_operation_id=? AND layer=? ORDER BY rowid",
            (workspace_id, planning_operation_id, layer),
        )

    def latest_outcome_revision(self, workspace_id, planning_operation_id, layer):
        row = self.backend.read_one(
            "SELECT coalesce(max(revision), 0) FROM workflow_planning_request_outcomes "
            "WHERE workspace_id=? AND planning_operation_id=? AND layer=?",
            (workspace_id, planning_operation_id, layer),
        )
        return int(row[0]) if row else 0

    def next_outcome_revision(self, workspace_id, planning_operation_id, layer):
        return self.latest_outcome_revision(workspace_id, planning_operation_id, layer) + 1

    def operation_ids(self, workspace_id, binding_id):
        return tuple(
            row[0]
            for row in self.backend.read_all(
                "SELECT planning_operation_id FROM workflow_planning_operations "
                "WHERE workspace_id=? AND planning_binding_id=? ORDER BY rowid",
                (workspace_id, binding_id),
            )
        )

    def latest_model_request(self, operation_id):
        row = self.backend.read_one(
            "SELECT attempt,body_json FROM workflow_planning_requests "
            "WHERE planning_operation_id=? ORDER BY attempt DESC LIMIT 1",
            (operation_id,),
        )
        return (int(row[0]), json.loads(row[1])) if row is not None else None

    def model_request(self, operation_id, attempt):
        row = self.backend.read_one(
            "SELECT body_json FROM workflow_planning_requests "
            "WHERE planning_operation_id=? AND attempt=?",
            (operation_id, attempt),
        )
        return json.loads(row[0]) if row is not None else None

    def begin_model_request(self, operation_id, attempt, payload):
        self.backend.executor().execute(
            "INSERT INTO workflow_planning_requests VALUES(?,?,?) "
            "ON CONFLICT(planning_operation_id,attempt) DO UPDATE SET body_json=excluded.body_json",
            (operation_id, attempt, canonical_json_bytes(payload).decode()),
        )

    def update_model_request(self, operation_id, attempt, payload):
        self.backend.executor().execute(
            "UPDATE workflow_planning_requests SET body_json=? "
            "WHERE planning_operation_id=? AND attempt=?",
            (canonical_json_bytes(payload).decode(), operation_id, attempt),
        )

    def operation_session_id(self, operation_id):
        row = self.backend.read_one(
            "SELECT session_id FROM workflow_planning_operations WHERE planning_operation_id=?",
            (operation_id,),
        )
        return row[0] if row is not None else None

    def next_request_sequence(self, workspace_id, planning_operation_id):
        row = self.backend.read_one(
            "SELECT max(request_sequence) FROM workflow_planning_request_outcomes "
            "WHERE workspace_id=? AND planning_operation_id=? AND layer='model_request'",
            (workspace_id, planning_operation_id),
        )
        return (row[0] or 0) + 1

    def version(self, workspace_id, draft_id, version):
        return load_workflow_record(
            self.backend,
            DraftVersion,
            "SELECT body_json FROM workflow_draft_versions WHERE workspace_id=? AND draft_id=? AND version=?",
            (workspace_id, draft_id, version),
        )

    def append_version(self, value):
        current = self.workflows.get_draft(value.workspace_id, value.draft_id)
        if (
            current is None
            or current.row_version != value.version
            or current.source != value.source
        ):
            raise ValueError("draft history must match current source")
        self.backend.executor().execute(
            "INSERT INTO workflow_draft_versions VALUES(?,?,?,?,?)",
            (
                value.workspace_id,
                value.draft_id,
                value.version,
                value.command_id,
                value.model_dump_json(),
            ),
        )
        return value

    def history(self, workspace_id, draft_id, *, after=0, limit=50):
        if type(limit) is not int or not 1 <= limit <= 100 or after < 0:
            raise ValueError("invalid history page")
        return tuple(
            DraftVersion.model_validate_json(row[0])
            for row in self.backend.read_all(
                "SELECT body_json FROM workflow_draft_versions WHERE workspace_id=? AND draft_id=? "
                "AND version>? ORDER BY version LIMIT ?",
                (workspace_id, draft_id, after, limit),
            )
        )

    def active_operations(self, workspace_id, session_id=None, *, binding_id=None):
        """Read all open operations in scope."""
        scope = "workspace_id=?"
        params = (workspace_id,)
        if session_id is not None:
            scope += " AND session_id=?"
            params += (session_id,)
        if binding_id is not None:
            scope += " AND planning_binding_id=?"
            params += (binding_id,)
        return tuple(
            PlanningOperation.model_validate_json(body)
            for (body,) in self.backend.read_all(
                f"SELECT body_json FROM workflow_planning_operations WHERE {scope} "
                "AND status IN ('queued','running') ORDER BY rowid DESC",
                params,
            )
        )

    def terminal_operations_with_open_requests(self, workspace_id):
        return tuple(
            PlanningOperation.model_validate_json(body)
            for (body,) in self.backend.read_all(
                "SELECT o.body_json FROM workflow_planning_operations o "
                "WHERE o.workspace_id=? AND o.status NOT IN ('queued','running') AND EXISTS ("
                "SELECT 1 FROM workflow_planning_requests r "
                "WHERE r.planning_operation_id=o.planning_operation_id "
                "AND json_extract(r.body_json,'$.status')='running')",
                (workspace_id,),
            )
        )

    def recovery_failure_id(self, workspace_id, session_id):
        row = self.backend.read_one(
            "SELECT planning_operation_id FROM workflow_planning_operations WHERE workspace_id=? "
            "AND session_id=? AND status='failed' "
            "AND json_extract(body_json, '$.error_code')='needs_recovery' "
            "AND rowid > COALESCE((SELECT MAX(rowid) FROM workflow_planning_operations "
            "WHERE workspace_id=? AND session_id=? AND status='succeeded' "
            "AND json_extract(body_json, '$.operation') IN ('generate','revise','repair')),0) "
            "ORDER BY rowid DESC LIMIT 1",
            (workspace_id, session_id, workspace_id, session_id),
        )
        return row[0] if row else None

    def latest_operation_for_binding(self, workspace_id, session_id, binding_id):
        return load_workflow_record(
            self.backend,
            PlanningOperation,
            "SELECT body_json FROM workflow_planning_operations WHERE workspace_id=? "
            "AND session_id=? AND planning_binding_id=? ORDER BY rowid DESC LIMIT 1",
            (workspace_id, session_id, binding_id),
        )

    def operation_page(self, workspace_id, session_id, *, before=None, limit=50):
        """Return the latest page in insertion order with a cursor for older rows."""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("invalid operation page")
        if before is not None and (type(before) is not int or before < 1):
            raise ValueError("invalid operation cursor")
        scope = "workspace_id=? AND session_id=?"
        params = (workspace_id, session_id)
        if before is not None:
            scope += " AND rowid<?"
            params += (before,)
        rows = self.backend.read_all(
            f"SELECT rowid, body_json FROM workflow_planning_operations WHERE {scope} "
            "ORDER BY rowid DESC LIMIT ?",
            (*params, limit + 1),
        )
        operations = tuple(
            PlanningOperation.model_validate_json(body) for _, body in reversed(rows[:limit])
        )
        return operations, rows[limit - 1][0] if len(rows) > limit else None

    def operations(self, workspace_id, session_id, *, limit=50):
        return self.operation_page(workspace_id, session_id, limit=limit)[0]

    def event(self, workspace_id, session_id, payload):
        ((sequence,),) = self.backend.executor().execute(
            "INSERT INTO workflow_planning_events(workspace_id,session_id,body_json) VALUES(?,?,?) "
            "RETURNING sequence",
            (workspace_id, session_id, json.dumps(payload)),
        )
        # Optional display-only hook (master plan P3.6): the durable fact above
        # stays the only owner; a listener failure never affects planning.
        listener = getattr(self, "activity_listener", None)
        if listener is not None:
            self.backend.after_commit(lambda: listener(workspace_id, session_id, payload, sequence))

    def has_terminal_event_before(self, workspace_id, session_id, operation_id, sequence):
        scope = (workspace_id, session_id, operation_id)
        # A live operation cannot have terminal evidence. Avoid scanning the
        # session's event history on ordinary request admission.
        if self.backend.read_one(
            "SELECT 1 FROM workflow_planning_operations WHERE workspace_id=? AND session_id=? "
            "AND planning_operation_id=? AND status IN ('queued', 'running')",
            scope,
        ):
            return False
        return (
            self.backend.read_one(
                "SELECT 1 FROM workflow_planning_events WHERE workspace_id=? AND session_id=? "
                f"AND {_EVENT_OPERATION_ID}=? AND sequence<? "
                "AND CASE WHEN json_valid(body_json) THEN json_extract(body_json, '$.stage') "
                "END='operation_terminal' LIMIT 1",
                (*scope, sequence),
            )
            is not None
        )

    def replay_events(self, workspace_id, session_id, *, limit):
        """Select recent activity, including the prior facts for the selected operations."""
        if limit < 1:
            return ()
        scope = (workspace_id, session_id)
        recent = self.backend.read_all(
            "SELECT sequence, body_json FROM workflow_planning_events "
            "WHERE workspace_id=? AND session_id=? ORDER BY sequence DESC LIMIT ?",
            (*scope, limit + 1),
        )
        events = tuple(json.loads(body) for _, body in reversed(recent[:limit]))
        if len(recent) <= limit:
            return events
        operation_ids = sorted(
            {identity for event in events if isinstance(identity := event.get("operation_id"), str)}
        )
        prior = self.backend.read_all(
            "SELECT body_json FROM workflow_planning_events "
            "WHERE workspace_id=? AND session_id=? "
            f"AND {_EVENT_OPERATION_ID} IN (SELECT value FROM json_each(?)) "
            "AND sequence<? ORDER BY sequence",
            (*scope, json.dumps(operation_ids), recent[limit - 1][0]),
        )
        return (*(json.loads(body) for (body,) in prior), *events)

    def events(self, workspace_id, session_id, *, after=0, limit=100):
        if not 1 <= limit <= 100 or after < 0:
            raise ValueError("invalid event page")
        return tuple(
            {"sequence": row[0], **json.loads(row[1])}
            for row in self.backend.read_all(
                "SELECT sequence,body_json FROM workflow_planning_events WHERE workspace_id=? AND session_id=? "
                "AND sequence>? ORDER BY sequence LIMIT ?",
                (workspace_id, session_id, after, limit),
            )
        )

    def get_binding(self, workspace_id, binding_id):
        return load_workflow_record(
            self.backend,
            PlanningBinding,
            "SELECT body_json FROM workflow_planning_bindings "
            "WHERE workspace_id=? AND planning_binding_id=?",
            (workspace_id, binding_id),
        )

    def decision(self, workspace_id, identity):
        return load_workflow_record(
            self.backend,
            PlanDecision,
            "SELECT body_json FROM workflow_plan_decisions "
            "WHERE workspace_id=? AND plan_decision_id=?",
            (workspace_id, identity),
        )

    def decision_command(self, workspace_id, command_id):
        return load_workflow_record(
            self.backend,
            PlanDecision,
            "SELECT body_json FROM workflow_plan_decisions WHERE workspace_id=? AND command_id=?",
            (workspace_id, command_id),
        )

    def accepted_change(self, workspace_id, result_run_id):
        return load_workflow_record(
            self.backend,
            PlanDecision,
            "SELECT body_json FROM workflow_plan_decisions "
            "WHERE workspace_id=? AND result_id=? AND decision='accept_change'",
            (workspace_id, result_run_id),
        )

    def save_decision(self, value: PlanDecision):
        def work():
            session = self.backend.read_one(
                "SELECT workspace_id FROM sessions WHERE session_id=?", (value.session_id,)
            )
            if session is None or session[0] != value.workspace_id:
                raise ValueError("plan decision Session ownership mismatch")
            existing = self.decision(value.workspace_id, value.plan_decision_id)
            if existing is not None:
                if existing != value:
                    raise ValueError("plan decision identifier conflict")
                return existing
            by_command = self.decision_command(value.workspace_id, value.command_id)
            if by_command is not None:
                if by_command != value:
                    raise ValueError("plan decision command conflict")
                return by_command
            self.backend.executor().execute(
                "INSERT INTO workflow_plan_decisions VALUES(?,?,?,?,?,?,?)",
                (
                    value.plan_decision_id,
                    value.workspace_id,
                    value.session_id,
                    value.command_id,
                    value.decision,
                    value.result_id,
                    value.model_dump_json(),
                ),
            )
            return value

        return self.backend.transact(work)

    def provenance(self, workspace_id, revision_id):
        return load_workflow_record(
            self.backend,
            TaskPlanProvenance,
            "SELECT body_json FROM workflow_task_plan_provenance "
            "WHERE workspace_id=? AND workflow_revision_id=?",
            (workspace_id, revision_id),
        )

    def binding_has_started(self, workspace_id, binding_id):
        # Older non-isolated runs left their bindings active after Start.
        return (
            self.backend.read_one(
                "SELECT 1 FROM workflow_task_plan_provenance "
                "WHERE workspace_id=? AND planning_binding_id=? AND origin IN ('initial','repair') "
                "LIMIT 1",
                (workspace_id, binding_id),
            )
            is not None
        )

    def decisions(self, workspace_id, session_id):
        rows = self.backend.read_all(
            "SELECT body_json FROM workflow_plan_decisions "
            "WHERE workspace_id=? AND session_id=? ORDER BY plan_decision_id",
            (workspace_id, session_id),
        )
        values = tuple(PlanDecision.model_validate_json(row[0]) for row in rows)
        return tuple(sorted(values, key=lambda item: item.created_at, reverse=True))

    def current_run_id(self, workspace_id, session_id):
        row = self.backend.read_one(
            "SELECT d.result_id FROM workflow_plan_decisions d JOIN workflow_runs r "
            "ON r.workflow_run_id=d.result_id AND r.workspace_id=d.workspace_id "
            "WHERE d.workspace_id=? AND d.session_id=? AND d.decision IN ('start','accept_change') "
            "ORDER BY d.rowid DESC LIMIT 1",
            (workspace_id, session_id),
        )
        return row[0] if row else None

    def event_head(self, workspace_id, session_id):
        return self.backend.read_one(
            "SELECT coalesce(max(sequence),0) FROM workflow_planning_events "
            "WHERE workspace_id=? AND session_id=?",
            (workspace_id, session_id),
        )[0]

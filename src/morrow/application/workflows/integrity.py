"""Read-only Workflow integrity shared by the current backup and doctor owners."""

import json
import math
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime

from morrow.core.agent_definitions import AgentDefinitionVersion
from morrow.core.contracts import MODEL_REQUEST_OUTCOMES, PlanningRequestOutcome
from morrow.core.domain import TaskOutcome, TaskOutcomeEvidenceKind, validate_prefixed_id
from morrow.core.execution_pause import WorkflowPausePoint
from morrow.core.models import ModelCost, ModelRef, ModelUsage
from morrow.core.observability import ObservationPoint, ObservationSpan
from morrow.core.workflow_operations import WorkflowOperation
from morrow.core.workflows.contracts import ArtifactBinding, ContractRef
from morrow.core.workflows.definitions import (
    WorkflowDefinitionHead,
    WorkflowRevision,
    WorkflowRevisionRevocation,
    workflow_admission_deadline,
)
from morrow.core.workflows.drafts import WorkflowDraft, WorkflowDraftStatus
from morrow.core.workflows.planning import (
    TASK_PLAN_DEFINITION_PREFIX,
    DraftVersion,
    PlanDecision,
    PlanningBinding,
    PlanningOperation,
    TaskPlanProvenance,
)
from morrow.core.workflows.replan import ReplanProposal, ReplanSignal
from morrow.core.workflows.runs import (
    NodeRun,
    WorkflowArtifactImport,
    WorkflowExecutionNode,
    WorkflowRun,
)
from morrow.core.workflows.segments import WorkflowNodeSegment
from morrow.core.workflows.topology import stable_topological_order


def inspect_workflow_controls(executor):
    """Audit indexed facts and all receipt states, including unresolved operations."""
    invalid = Counter()

    def check(table, columns, model, identity, condition=""):
        count = 0
        for row in executor.execute(f"SELECT {columns} FROM {table} {condition}"):
            try:
                value = model.model_validate_json(row[-1])
                if tuple(row[:-1]) != identity(value):
                    count += 1
            except (ValueError, TypeError):
                count += 1
        if count:
            invalid[table] = count

    check(
        "workflow_planning_bindings",
        "planning_binding_id,workspace_id,session_id,status,row_version,parent_run_id,"
        "current_draft_id,body_json",
        PlanningBinding,
        lambda v: (
            v.planning_binding_id,
            v.workspace_id,
            v.session_id,
            v.status,
            v.row_version,
            v.parent_run_id or "",
            v.current_draft_id,
        ),
    )
    check(
        "workflow_planning_operations",
        "planning_operation_id,workspace_id,session_id,planning_binding_id,command_id,status,"
        "row_version,result_draft_id,result_draft_version,body_json",
        PlanningOperation,
        lambda v: (
            v.planning_operation_id,
            v.workspace_id,
            v.session_id,
            v.planning_binding_id,
            v.command_id,
            v.status,
            v.row_version,
            v.result_draft_id,
            v.result_draft_version,
        ),
    )
    check(
        "workflow_draft_versions",
        "workspace_id,draft_id,version,command_id,body_json",
        DraftVersion,
        lambda v: (v.workspace_id, v.draft_id, v.version, v.command_id),
    )
    check(
        "workflow_plan_decisions",
        "plan_decision_id,workspace_id,session_id,command_id,decision,result_id,body_json",
        PlanDecision,
        lambda v: (
            v.plan_decision_id,
            v.workspace_id,
            v.session_id,
            v.command_id,
            v.decision,
            v.result_id,
        ),
    )
    check(
        "workflow_pause_points",
        "pause_point_id,workspace_id,owner,owner_id,control_generation,command_id,reason,"
        "lifecycle,node_run_id,segment_id,continuation_segment_id,continuation_command_id,"
        "cancel_command_id,row_version,requested_at_unix,suspended_at_unix,resumed_at_unix,"
        "continuation_input,cancel_reason,cancelled_at_unix,created_at_unix,updated_at_unix,body_json",
        WorkflowPausePoint,
        lambda v: (
            v.pause_point_id,
            v.workspace_id,
            v.fact.owner,
            v.fact.owner_id,
            v.fact.control_generation,
            v.fact.command_id,
            v.fact.reason,
            v.fact.lifecycle,
            v.node_run_id,
            v.segment_id,
            v.continuation_segment_id,
            v.continuation_command_id,
            v.cancel_command_id,
            v.row_version,
            _unix(v.fact.requested_at),
            _unix(v.fact.suspended_at),
            _unix(v.fact.resumed_at),
            v.continuation_input,
            v.cancel_reason,
            _unix(v.cancelled_at),
            _unix(v.created_at),
            _unix(v.updated_at),
        ),
    )
    check(
        "workflow_node_segments",
        "segment_id,workspace_id,workflow_run_id,node_run_id,ordinal,status,pause_reason,"
        "previous_segment_id,accepted_command_id,row_version,leaf_session_id,leaf_task_run_id,"
        "agent_run_id,turn_id,created_at_unix,updated_at_unix,body_json",
        WorkflowNodeSegment,
        lambda v: (
            v.segment_id,
            v.workspace_id,
            v.workflow_run_id,
            v.node_run_id,
            v.ordinal,
            v.status,
            v.pause_reason,
            v.previous_segment_id,
            v.accepted_command_id,
            v.row_version,
            v.leaf_session_id,
            v.leaf_task_run_id,
            v.agent_run_id,
            v.turn_id,
            _unix(v.created_at),
            _unix(v.updated_at),
        ),
    )
    check(
        "command_receipts",
        "workspace_id,session_id,receipt_key,command_id,client_message_id,revision,payload_json",
        WorkflowOperation,
        lambda v: (
            v.workspace_id,
            v.session_id,
            f"{v.session_id}:{v.command_id}",
            v.command_id,
            v.client_message_id,
            v.revision,
        ),
        "WHERE receipt_kind='workflow_operation'",
    )
    (steers,) = _first(
        executor,
        "SELECT count(*) FROM workflow_node_steers s "
        "LEFT JOIN workflow_runs r ON r.workflow_run_id=s.workflow_run_id "
        "AND r.workspace_id=s.workspace_id "
        "LEFT JOIN workflow_node_runs n ON n.node_run_id=s.node_run_id "
        "AND n.workflow_run_id=s.workflow_run_id AND n.workspace_id=s.workspace_id "
        "WHERE r.workflow_run_id IS NULL OR n.node_run_id IS NULL "
        "OR s.graph_revision_id!=r.workflow_revision_id "
        "OR (s.node_id IS NOT NULL AND s.node_id!=n.node_id) "
        "OR s.status NOT IN ('pending','consumed','expired') "
        "OR (s.status='consumed') != (s.consumed_at_unix IS NOT NULL)",
        (),
    )
    if steers:
        invalid["workflow_node_steers"] = steers
    _inspect_planning_history(executor, invalid)
    for table, sql in _CONTROL_REFERENCE_CHECKS.items():
        (count,) = _first(executor, sql, ())
        if count:
            invalid[table] += count
    return invalid


_CONTROL_REFERENCE_CHECKS = {
    "workflow_plan_decisions": (
        "SELECT count(*) FROM workflow_plan_decisions d WHERE NOT EXISTS ("
        "SELECT 1 FROM sessions s WHERE s.session_id=d.session_id AND s.workspace_id=d.workspace_id) "
        "OR CASE WHEN json_valid(d.body_json) THEN ("
        "(json_extract(d.body_json,'$.draft_id') IS NOT NULL AND NOT EXISTS ("
        "SELECT 1 FROM workflow_draft_versions v WHERE v.workspace_id=d.workspace_id "
        "AND v.draft_id=json_extract(d.body_json,'$.draft_id') "
        "AND v.version=json_extract(d.body_json,'$.draft_version'))) "
        "OR (json_extract(d.body_json,'$.parent_run_id') IS NOT NULL AND NOT EXISTS ("
        "SELECT 1 FROM workflow_runs r WHERE r.workspace_id=d.workspace_id "
        "AND r.workflow_run_id=json_extract(d.body_json,'$.parent_run_id'))) "
        "OR (d.result_id IS NOT NULL AND d.decision IN ('start','accept_change') AND NOT EXISTS ("
        "SELECT 1 FROM workflow_runs r WHERE r.workspace_id=d.workspace_id AND r.workflow_run_id=d.result_id))) "
        "ELSE 0 END"
    ),
    "workflow_node_segments": (
        "SELECT count(*) FROM workflow_node_segments s "
        "LEFT JOIN workflow_node_runs n ON n.node_run_id=s.node_run_id "
        "LEFT JOIN workflow_node_segments p ON p.segment_id=s.previous_segment_id "
        "WHERE n.node_run_id IS NULL OR (n.workspace_id,n.workflow_run_id)!=(s.workspace_id,s.workflow_run_id) "
        "OR (s.previous_segment_id IS NOT NULL AND (p.segment_id IS NULL OR "
        "(p.workspace_id,p.workflow_run_id,p.node_run_id,p.ordinal)"
        "!=(s.workspace_id,s.workflow_run_id,s.node_run_id,s.ordinal-1))) "
        "OR (s.leaf_task_run_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM task_runs t WHERE "
        "t.workspace_id=s.workspace_id AND t.session_id=s.leaf_session_id AND t.task_run_id=s.leaf_task_run_id)) "
        "OR (s.turn_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM turns t WHERE "
        "t.turn_id=s.turn_id AND t.session_id=s.leaf_session_id AND t.task_run_id=s.leaf_task_run_id)) "
        "OR (s.agent_run_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM agent_runs a WHERE "
        "a.session_id=s.leaf_session_id AND a.agent_run_id=s.agent_run_id AND a.turn_id=s.turn_id))"
    ),
    "workflow_pause_points": (
        "SELECT count(*) FROM workflow_pause_points p WHERE "
        "(p.owner='workflow_run' AND NOT EXISTS (SELECT 1 FROM workflow_runs r "
        "WHERE r.workspace_id=p.workspace_id AND r.workflow_run_id=p.owner_id)) "
        "OR (p.owner='chat_turn' AND NOT EXISTS (SELECT 1 FROM sessions s "
        "WHERE s.workspace_id=p.workspace_id AND s.session_id=p.owner_id)) "
        "OR (p.node_run_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM workflow_node_runs n "
        "WHERE n.workspace_id=p.workspace_id AND n.workflow_run_id=p.owner_id AND n.node_run_id=p.node_run_id)) "
        "OR (p.segment_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM workflow_node_segments s "
        "WHERE s.workspace_id=p.workspace_id AND s.workflow_run_id=p.owner_id "
        "AND s.node_run_id=p.node_run_id AND s.segment_id=p.segment_id)) "
        "OR (p.continuation_segment_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM workflow_node_segments s "
        "WHERE s.workspace_id=p.workspace_id AND s.workflow_run_id=p.owner_id AND s.segment_id=p.continuation_segment_id))"
    ),
}


def _unix(value: datetime | None):
    return int(value.timestamp()) if value is not None else None


def _json_object(raw):
    if not isinstance(raw, str):
        raise ValueError("Workflow JSON must be stored as text")
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise ValueError("Workflow record payload must be an object")
    return result


def _iso_datetime(value):
    if not isinstance(value, str):
        raise ValueError("Workflow timestamp must be stored as text")
    return datetime.fromisoformat(value)


def _unix_datetime(value) -> datetime:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ValueError("invalid unix timestamp")
    try:
        if not math.isfinite(value):
            raise ValueError("invalid unix timestamp")
        return datetime.fromtimestamp(value, UTC)
    except (OverflowError, OSError, ValueError) as exc:
        raise ValueError("invalid unix timestamp") from exc


def _inspect_planning_history(executor, errors):
    operation_owners = {
        operation: (ws, session)
        for operation, ws, session in executor.execute(
            "SELECT planning_operation_id,workspace_id,session_id FROM workflow_planning_operations"
        )
    }
    bindings = {
        binding: (ws, session)
        for binding, ws, session in executor.execute(
            "SELECT planning_binding_id,workspace_id,session_id FROM workflow_planning_bindings"
        )
    }
    sessions = dict(executor.execute("SELECT session_id,workspace_id FROM sessions"))

    for ws, session, raw in executor.execute(
        "SELECT workspace_id,session_id,body_json FROM workflow_planning_events"
    ):
        with _integrity_section(errors, "workflow_planning_events"):
            payload = _json_object(raw)
            if (
                not payload
                or sessions.get(session) != ws
                or (
                    "operation_id" in payload
                    and (
                        not isinstance(payload["operation_id"], str)
                        or operation_owners.get(payload["operation_id"]) != (ws, session)
                    )
                )
                or (
                    "binding_id" in payload
                    and (
                        not isinstance(payload["binding_id"], str)
                        or bindings.get(payload["binding_id"]) != (ws, session)
                    )
                )
            ):
                raise ValueError("planning event ownership mismatch")

    requests = {}
    for operation, attempt, raw in executor.execute(
        "SELECT planning_operation_id,attempt,body_json FROM workflow_planning_requests"
    ):
        with _integrity_section(errors, "workflow_planning_requests"):
            value = _json_object(raw)
            if (
                operation not in operation_owners
                or type(attempt) is not int
                or not 0 <= attempt <= 2
            ):
                raise ValueError("planning request ownership mismatch")
            _validate_planning_request_payload(value)
            sequence = value.get("request_sequence")
            if (operation, sequence) in requests:
                raise ValueError("duplicate planning request sequence")
            requests[operation, sequence] = (attempt + 1, value)

    for (
        ws,
        operation,
        layer,
        attempt,
        sequence,
        status,
        start,
        end,
        reason,
        revision,
        raw,
    ) in executor.execute(
        "SELECT workspace_id,planning_operation_id,layer,attempt,request_sequence,outcome,"
        "started_at,ended_at,reason,revision,body_json FROM workflow_planning_request_outcomes"
    ):
        with _integrity_section(errors, "workflow_planning_request_outcomes"):
            outcome = PlanningRequestOutcome(
                operation_id=operation,
                attempt=attempt,
                request_sequence=sequence,
                layer=layer,
                outcome=status,
                started_at=start,
                ended_at=end,
                reason=reason,
                revision=revision,
            )
            if operation_owners[operation][0] != ws:
                raise ValueError("planning outcome ownership mismatch")
            if raw is not None:
                value = _json_object(raw)
                if layer == "model_request":
                    _validate_planning_accounting_payload(value)
                elif layer == "candidate_validation" and value.get("saved") is not None:
                    saved = value["saved"]
                    if not isinstance(saved, dict):
                        raise ValueError("planning outcome candidate is invalid")
            request = requests.get((operation, sequence))
            if layer == "model_request" and request is not None:
                request_attempt, value = request
                if (
                    request_attempt != attempt
                    or value["status"] != outcome.outcome
                    or _iso_datetime(value["started_at"]) != outcome.started_at
                ):
                    raise ValueError("planning request and outcome disagree")


def _validate_planning_accounting_payload(value):
    for key, model in (
        ("model", ModelRef),
        ("usage", ModelUsage),
        ("cost", ModelCost),
        ("timing", ObservationSpan),
        ("timing_start", ObservationPoint),
    ):
        if value.get(key) is not None:
            model.model_validate(value[key])


def _validate_planning_request_payload(value):
    _validate_planning_accounting_payload(value)
    status = value["status"]
    if not isinstance(status, str) or status not in ("running", *MODEL_REQUEST_OUTCOMES):
        raise ValueError("unknown planning request status")
    sequence = value.get("request_sequence")
    if type(sequence) is not int or sequence < 1:
        raise ValueError("invalid planning request sequence")
    for key in ("started_at", "ended_at"):
        if value.get(key) is not None:
            _iso_datetime(value[key])


def _first(executor, sql, parameters):
    rows = tuple(executor.execute(sql, parameters))
    return rows[0] if rows else None


@dataclass(frozen=True)
class WorkflowIntegrityDiagnostic:
    """Stable, sanitized failure reason reported to doctor."""

    code: str
    summary: str
    count: int = 1


_WORKFLOW_INTEGRITY_REASONS: dict[str, str] = {
    "workflow_revision_invalid": "Workflow revision record or lineage is invalid",
    "workflow_revision_nodes_invalid": "Workflow revision node index does not match revision body",
    "workflow_agent_reference_invalid": (
        "Workflow revision references an invalid Agent definition version"
    ),
    "workflow_task_plan_provenance_invalid": (
        "Workflow task-plan provenance record is missing or inconsistent"
    ),
    "workflow_planning_binding_invalid": "Workflow planning binding payload is invalid",
    "workflow_planning_operation_invalid": (
        "Workflow planning operation ownership or payload is invalid"
    ),
    "workflow_draft_invalid": "Workflow draft record or frozen revision link is invalid",
    "workflow_definition_head_invalid": "Workflow definition head record is inconsistent",
    "workflow_revision_revocation_invalid": "Workflow revision revocation record is inconsistent",
    "workflow_run_invalid": "Workflow run record, ownership, or lineage is inconsistent",
    "workflow_run_origin_invalid": (
        "Workflow run origin session or operation record is inconsistent"
    ),
    "workflow_node_invalid": "Workflow node record or admission reference is inconsistent",
    "workflow_leaf_ownership_invalid": "Workflow node leaf task ownership is inconsistent",
    "workflow_parallel_read_evidence_invalid": (
        "Workflow parallel read-only permission evidence is inconsistent"
    ),
    "workflow_concurrency_invalid": (
        "Workflow active node concurrency exceeds run admission rules"
    ),
    "workflow_execution_set_invalid": "Workflow run execution node set or order is inconsistent",
    "workflow_artifact_binding_invalid": (
        "Workflow artifact binding or producer reference is inconsistent"
    ),
    "workflow_artifact_import_invalid": "Workflow inherited artifact import is inconsistent",
    "workflow_required_output_missing": "Completed Workflow run is missing a required output",
    "workflow_node_agent_run_invalid": (
        "Workflow node AgentRun evidence or budget cap is inconsistent"
    ),
    "workflow_node_output_missing": "Completed Workflow node is missing a required output binding",
    "workflow_publication_invalid": (
        "Workflow publication record or diagnostics payload is invalid"
    ),
    "workflow_outcome_reference_invalid": "TaskOutcome Workflow run reference is inconsistent",
    "workflow_replan_proposal_invalid": "Workflow replan proposal record is inconsistent",
    "workflow_replan_signal_invalid": "Workflow replan signal record is inconsistent",
    "workflow_integrity_malformed_record": "Workflow durable record could not be validated",
}


class _WorkflowIntegrityError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@contextmanager
def _integrity_section(errors, default_code: str):
    try:
        yield
    except _WorkflowIntegrityError as exc:
        errors[exc.code] += 1
    except (ValueError, KeyError):
        # Validation failures and unresolved references are row-level corruption.
        errors[default_code] += 1


def _verify_task_plan_provenance(executor, revisions, errors):
    if not tuple(
        executor.execute(
            "SELECT name FROM sqlite_master WHERE name='workflow_task_plan_provenance'"
        )
    ):
        return
    with _integrity_section(errors, "workflow_task_plan_provenance_invalid"):
        provenances = {}
        for workspace_id, revision_id, origin, binding_id, decision_id, body in executor.execute(
            "SELECT workspace_id,workflow_revision_id,origin,planning_binding_id,plan_decision_id,body_json "
            "FROM workflow_task_plan_provenance"
        ):
            with _integrity_section(errors, "workflow_task_plan_provenance_invalid"):
                value = TaskPlanProvenance.model_validate_json(body)
                revision = revisions[revision_id]
                if (
                    (workspace_id, revision_id, origin, binding_id, decision_id)
                    != (
                        value.workspace_id,
                        value.workflow_revision_id,
                        value.origin,
                        value.planning_binding_id,
                        value.plan_decision_id,
                    )
                    or revision.workspace_id != workspace_id
                    or revision.revision >= 0
                    or revision.parent_workflow_revision_id is not None
                    or not revision.workflow_definition_id.startswith(TASK_PLAN_DEFINITION_PREFIX)
                    or _first(
                        executor,
                        "SELECT 1 FROM workflow_definition_heads "
                        "WHERE workspace_id=? AND workflow_definition_id=?",
                        (revision.workspace_id, revision.workflow_definition_id),
                    )
                ):
                    raise _WorkflowIntegrityError("workflow_task_plan_provenance_invalid")
                binding_row = _first(
                    executor,
                    "SELECT body_json FROM workflow_planning_bindings "
                    "WHERE workspace_id=? AND planning_binding_id=?",
                    (workspace_id, value.planning_binding_id),
                )
                decision_row = _first(
                    executor,
                    "SELECT body_json FROM workflow_plan_decisions "
                    "WHERE workspace_id=? AND plan_decision_id=?",
                    (workspace_id, value.plan_decision_id),
                )
                version_row = _first(
                    executor,
                    "SELECT 1 FROM workflow_draft_versions "
                    "WHERE workspace_id=? AND draft_id=? AND version=?",
                    (workspace_id, value.draft_id, value.draft_version),
                )
                root = _first(
                    executor,
                    "SELECT workspace_id, session_id, purpose FROM task_runs WHERE task_run_id=?",
                    (value.root_task_run_id,),
                )
                if (
                    binding_row is None
                    or decision_row is None
                    or version_row is None
                    or root is None
                ):
                    raise _WorkflowIntegrityError("workflow_task_plan_provenance_invalid")
                binding = PlanningBinding.model_validate_json(binding_row[0])
                decision = PlanDecision.model_validate_json(decision_row[0])
                expected_mode = "repair" if value.origin == "repair" else "initial"
                if (
                    binding.mode != expected_mode
                    or decision.decision != "start"
                    or decision.command_id != value.command_id
                    or decision.session_id != binding.session_id
                    or decision.draft_id != value.draft_id
                    or decision.draft_version != value.draft_version
                    or {item.node_id for item in value.frozen_selections}
                    != {node.node_id for node in revision.nodes}
                    or root is None
                    or root[0] != workspace_id
                    or root[2] != "user"
                    or (
                        root[1] != binding.session_id
                        and not _first(
                            executor,
                            "SELECT 1 FROM workflow_runs WHERE workspace_id=? AND workflow_revision_id=? "
                            "AND root_task_run_id=? AND origin_session_id=? AND origin_command_id=?",
                            (
                                workspace_id,
                                revision_id,
                                value.root_task_run_id,
                                binding.session_id,
                                value.command_id,
                            ),
                        )
                    )
                ):
                    raise _WorkflowIntegrityError("workflow_task_plan_provenance_invalid")
                provenances[revision_id] = value
        for value in revisions.values():
            with _integrity_section(errors, "workflow_task_plan_provenance_invalid"):
                if value.parent_workflow_revision_id is None and value.revision < 0:
                    if value.workflow_revision_id not in provenances:
                        raise _WorkflowIntegrityError("workflow_task_plan_provenance_invalid")


def _verify_planning_replan_state(executor, errors):
    if not tuple(
        executor.execute("SELECT name FROM sqlite_master WHERE name='workflow_planning_operations'")
    ):
        return
    with _integrity_section(errors, "workflow_planning_operation_invalid"):
        bindings = {}
        if tuple(
            executor.execute(
                "SELECT name FROM sqlite_master WHERE name='workflow_planning_bindings'"
            )
        ):
            for (body,) in executor.execute("SELECT body_json FROM workflow_planning_bindings"):
                with _integrity_section(errors, "workflow_planning_binding_invalid"):
                    binding = PlanningBinding.model_validate_json(body)
                    bindings[binding.planning_binding_id] = binding
        for (body,) in executor.execute("SELECT body_json FROM workflow_planning_operations"):
            with _integrity_section(errors, "workflow_planning_operation_invalid"):
                operation = PlanningOperation.model_validate_json(body)
                binding = bindings.get(operation.planning_binding_id)
                if (
                    binding is None
                    or binding.workspace_id != operation.workspace_id
                    or binding.session_id != operation.session_id
                ):
                    raise _WorkflowIntegrityError("workflow_planning_operation_invalid")


@dataclass
class _WorkflowAuditFacts:
    revisions: dict[str, WorkflowRevision] = field(default_factory=dict)
    runs: dict[str, WorkflowRun] = field(default_factory=dict)
    nodes: dict[str, NodeRun] = field(default_factory=dict)
    effective_outputs: dict[tuple[str, str, str], ArtifactBinding] = field(default_factory=dict)


def _audit_revisions(executor, errors, facts: _WorkflowAuditFacts):
    revisions = facts.revisions
    with _integrity_section(errors, "workflow_revision_invalid"):
        for rid, ws, did, number, digest, body in executor.execute(
            "SELECT * FROM workflow_revisions"
        ):
            with _integrity_section(errors, "workflow_revision_invalid"):
                value = WorkflowRevision.model_validate_json(body)
                if (rid, ws, did, number, digest) != (
                    value.workflow_revision_id,
                    value.workspace_id,
                    value.workflow_definition_id,
                    value.revision,
                    value.content_hash,
                ):
                    raise _WorkflowIntegrityError("workflow_revision_invalid")
                stable_topological_order((node.node_id for node in value.nodes), value.edges)
                revisions[rid] = value
        for value in revisions.values():
            with _integrity_section(errors, "workflow_revision_invalid"):
                if value.parent_workflow_revision_id:
                    parent = revisions[value.parent_workflow_revision_id]
                    if (parent.workspace_id, parent.workflow_definition_id) != (
                        value.workspace_id,
                        value.workflow_definition_id,
                    ):
                        raise _WorkflowIntegrityError("workflow_revision_invalid")
                    if value.revision > 0 and (
                        parent.revision <= 0 or parent.revision != value.revision - 1
                    ):
                        raise _WorkflowIntegrityError("workflow_revision_invalid")
                with _integrity_section(errors, "workflow_revision_nodes_invalid"):
                    expected = {(n.node_id, n.agent_definition_ref.version_id) for n in value.nodes}
                    actual = set(
                        executor.execute(
                            "SELECT node_id, agent_definition_version_id FROM workflow_revision_nodes WHERE workflow_revision_id=?",
                            (value.workflow_revision_id,),
                        )
                    )
                    if actual != expected:
                        raise _WorkflowIntegrityError("workflow_revision_nodes_invalid")

                with _integrity_section(errors, "workflow_agent_reference_invalid"):
                    for node in value.nodes:
                        with _integrity_section(errors, "workflow_agent_reference_invalid"):
                            row = _first(
                                executor,
                                "SELECT body_json FROM agent_definition_versions WHERE version_id=?",
                                (node.agent_definition_ref.version_id,),
                            )
                            if row is None:
                                raise _WorkflowIntegrityError("workflow_agent_reference_invalid")
                            agent = AgentDefinitionVersion.model_validate_json(row[0])
                            if (
                                agent.workspace_id,
                                agent.source.definition_id,
                                agent.content_hash,
                            ) != (
                                value.workspace_id,
                                node.agent_definition_ref.definition_id,
                                node.agent_definition_ref.content_hash,
                            ):
                                raise _WorkflowIntegrityError("workflow_agent_reference_invalid")


def _audit_planning_provenance(executor, errors, facts: _WorkflowAuditFacts):
    revisions = facts.revisions
    _verify_task_plan_provenance(executor, revisions, errors)


def _audit_planning_replan_state(executor, errors, facts: _WorkflowAuditFacts):
    _verify_planning_replan_state(executor, errors)


def _audit_drafts(executor, errors, facts: _WorkflowAuditFacts):
    revisions = facts.revisions
    with _integrity_section(errors, "workflow_draft_invalid"):
        for (
            draft_id,
            workspace_id,
            definition_id,
            status,
            row_version,
            body,
            created_at,
            updated_at,
        ) in executor.execute("SELECT * FROM workflow_drafts"):
            with _integrity_section(errors, "workflow_draft_invalid"):
                draft = WorkflowDraft.model_validate_json(body)
                if (
                    draft.draft_id,
                    draft.workspace_id,
                    draft.source.workflow_definition_id,
                    draft.status.value,
                    draft.row_version,
                    _unix(draft.created_at),
                    _unix(draft.updated_at),
                ) != (
                    draft_id,
                    workspace_id,
                    definition_id,
                    status,
                    row_version,
                    created_at,
                    updated_at,
                ):
                    raise _WorkflowIntegrityError("workflow_draft_invalid")
                if draft.status is WorkflowDraftStatus.FROZEN:
                    revision = revisions.get(draft.frozen_workflow_revision_id)
                    if (
                        revision is None
                        or revision.workflow_definition_id != draft.source.workflow_definition_id
                        or revision.source_hash != draft.source_hash
                    ):
                        raise _WorkflowIntegrityError("workflow_draft_invalid")


def _audit_definition_heads(executor, errors, facts: _WorkflowAuditFacts):
    revisions = facts.revisions
    with _integrity_section(errors, "workflow_definition_head_invalid"):
        for ws, did, rid, body in executor.execute("SELECT * FROM workflow_definition_heads"):
            with _integrity_section(errors, "workflow_definition_head_invalid"):
                value = WorkflowDefinitionHead.model_validate_json(body)
                revision = revisions[rid]
                if (ws, did, rid) != (
                    value.workspace_id,
                    value.workflow_definition_id,
                    value.workflow_revision_id,
                ) or (ws, did) != (revision.workspace_id, revision.workflow_definition_id):
                    raise _WorkflowIntegrityError("workflow_definition_head_invalid")
                if revision.revision <= 0:
                    raise _WorkflowIntegrityError("workflow_definition_head_invalid")
                if (value.source_revision, value.source_hash) != (
                    revision.source_revision,
                    revision.source_hash,
                ):
                    raise _WorkflowIntegrityError("workflow_definition_head_invalid")


def _audit_revision_revocations(executor, errors, facts: _WorkflowAuditFacts):
    revisions = facts.revisions
    with _integrity_section(errors, "workflow_revision_revocation_invalid"):
        for rid, body in executor.execute("SELECT * FROM workflow_revision_revocations"):
            with _integrity_section(errors, "workflow_revision_revocation_invalid"):
                value = WorkflowRevisionRevocation.model_validate_json(body)
                if (rid, revisions[rid].workspace_id) != (
                    value.workflow_revision_id,
                    value.workspace_id,
                ):
                    raise _WorkflowIntegrityError("workflow_revision_revocation_invalid")


def _audit_runs(executor, errors, facts: _WorkflowAuditFacts):
    revisions = facts.revisions
    runs = facts.runs
    with _integrity_section(errors, "workflow_run_invalid"):
        run_columns = {row[1] for row in executor.execute("PRAGMA table_info(workflow_runs)")}
        has_origin = {"origin_session_id", "origin_command_id"} <= run_columns
        origin_columns = "origin_session_id,origin_command_id" if has_origin else "NULL,NULL"
        for (
            run_id,
            ws,
            rid,
            root_id,
            status,
            pause_requested,
            run_relation,
            budget_root,
            parent_run_id,
            body,
            origin_session_id,
            origin_command_id,
        ) in executor.execute(
            "SELECT workflow_run_id,workspace_id,workflow_revision_id,root_task_run_id,status,"
            "pause_requested,run_relation,lineage_budget_root_run_id,parent_run_id,body_json,"
            + origin_columns
            + " FROM workflow_runs"
        ):
            with _integrity_section(errors, "workflow_run_invalid"):
                run = WorkflowRun.model_validate_json(body)
                root = _first(
                    executor,
                    "SELECT workspace_id, purpose FROM task_runs WHERE task_run_id=?",
                    (root_id,),
                )
                if (
                    (run_id, ws, rid, root_id, status)
                    != (
                        run.workflow_run_id,
                        run.workspace_id,
                        run.workflow_revision_id,
                        run.root_task_run_id,
                        run.status.value,
                    )
                    or (
                        pause_requested,
                        run_relation,
                        budget_root,
                        parent_run_id,
                    )
                    != (
                        1 if run.pause_requested else 0,
                        run.run_relation,
                        run.effective_lineage_budget_root_run_id,
                        run.parent_run_id,
                    )
                    or root != (ws, "user")
                    or (origin_session_id, origin_command_id)
                    != (run.origin_session_id, run.origin_command_id)
                    or revisions[rid].workspace_id != ws
                    or run.budget_snapshot != revisions[rid].budget
                ):
                    raise _WorkflowIntegrityError("workflow_run_invalid")
                if origin_session_id is not None:
                    with _integrity_section(errors, "workflow_run_origin_invalid"):
                        owner = _first(
                            executor,
                            "SELECT s.workspace_id,t.session_id FROM sessions s CROSS JOIN task_runs t "
                            "WHERE s.session_id=? AND t.task_run_id=?",
                            (origin_session_id, root_id),
                        )
                        receipt = _first(
                            executor,
                            "SELECT payload_json FROM command_receipts WHERE receipt_kind='workflow_operation' "
                            "AND workspace_id=? AND session_id=? AND command_id=?",
                            (ws, origin_session_id, origin_command_id),
                        )
                        if (
                            owner is None
                            or owner[0] != ws
                            or owner[1] == origin_session_id
                            or not receipt
                        ):
                            raise _WorkflowIntegrityError("workflow_run_origin_invalid")
                        operation = WorkflowOperation.model_validate_json(receipt[0])
                        if (
                            operation.action not in {"start", "start_draft"}
                            or operation.state != "applied"
                            or operation.session_id != origin_session_id
                            or operation.command_id != origin_command_id
                            or (run.run_relation == "initial" and operation.result_run_id != run_id)
                        ):
                            raise _WorkflowIntegrityError("workflow_run_origin_invalid")
                runs[run_id] = run
        for run in runs.values():
            with _integrity_section(errors, "workflow_run_invalid"):
                if run.parent_run_id is not None:
                    parent = runs[run.parent_run_id]
                    if (parent.origin_session_id, parent.origin_command_id) != (
                        run.origin_session_id,
                        run.origin_command_id,
                    ):
                        raise _WorkflowIntegrityError("workflow_run_origin_invalid")
                if run.started_at is None:
                    raise _WorkflowIntegrityError("workflow_run_invalid")
                if run.run_relation == "continuation":
                    parent = runs[run.parent_run_id]
                    if (
                        run.lineage_budget_root_run_id
                        != parent.effective_lineage_budget_root_run_id
                        or run.admission_deadline_at != parent.admission_deadline_at
                    ):
                        raise _WorkflowIntegrityError("workflow_run_invalid")
                else:
                    timeout = run.budget_snapshot.admission_timeout_seconds
                    expected_deadline = workflow_admission_deadline(run.started_at, timeout)
                    if run.admission_deadline_at != expected_deadline:
                        raise _WorkflowIntegrityError("workflow_run_invalid")


def _audit_nodes(executor, errors, facts: _WorkflowAuditFacts):
    revisions = facts.revisions
    runs = facts.runs
    nodes = facts.nodes
    with _integrity_section(errors, "workflow_node_invalid"):
        for (
            node_id,
            ws,
            run_id,
            nid,
            attempt,
            status,
            body,
            stored_agent_id,
            stored_leaf_session_id,
            stored_leaf_task_id,
        ) in executor.execute(
            "SELECT node_run_id, workspace_id, workflow_run_id, node_id, attempt, status, "
            "body_json, agent_run_id, leaf_session_id, leaf_task_run_id FROM workflow_node_runs"
        ):
            with _integrity_section(errors, "workflow_node_invalid"):
                node = NodeRun.model_validate_json(body)
                if (node_id, ws, run_id, nid, attempt, status) != (
                    node.node_run_id,
                    node.workspace_id,
                    node.workflow_run_id,
                    node.node_id,
                    node.attempt,
                    node.status.value,
                ) or runs[run_id].workspace_id != ws:
                    raise _WorkflowIntegrityError("workflow_node_invalid")
                body_refs = (node.agent_run_id, node.conversation_session_id, node.leaf_task_run_id)
                stored_refs = (stored_agent_id, stored_leaf_session_id, stored_leaf_task_id)
                preadmission_leaf = (
                    node.status.value in {"queued", "cancelled"}
                    and node.started_at is None
                    and body_refs == (None, None, None)
                    and stored_agent_id is None
                    and stored_leaf_session_id is not None
                    and stored_leaf_task_id is not None
                )
                if stored_refs != body_refs and not preadmission_leaf:
                    raise _WorkflowIntegrityError("workflow_node_invalid")
                leaf_session_id = (
                    node.conversation_session_id
                    if node.conversation_session_id is not None
                    else stored_leaf_session_id
                )
                leaf_task_run_id = (
                    node.leaf_task_run_id
                    if node.leaf_task_run_id is not None
                    else stored_leaf_task_id
                )
                workflow_run = runs[run_id]
                declared = next(
                    (
                        candidate
                        for candidate in revisions[workflow_run.workflow_revision_id].nodes
                        if candidate.node_id == node.node_id
                    ),
                    None,
                )
                if declared is None:
                    raise _WorkflowIntegrityError("workflow_node_invalid")
                if leaf_task_run_id is not None or leaf_session_id is not None:
                    with _integrity_section(errors, "workflow_leaf_ownership_invalid"):
                        if leaf_task_run_id is None or leaf_session_id is None:
                            raise _WorkflowIntegrityError("workflow_leaf_ownership_invalid")
                        leaf = _first(
                            executor,
                            "SELECT workspace_id, session_id, purpose FROM task_runs WHERE task_run_id=?",
                            (leaf_task_run_id,),
                        )
                        if declared.conversation_scope == "invoking_session":
                            valid_leaf = (
                                leaf_task_run_id == workflow_run.root_task_run_id
                                and leaf == (ws, leaf_session_id, "user")
                            )
                        else:
                            valid_leaf = leaf == (ws, leaf_session_id, "workflow_node")
                        if not valid_leaf:
                            raise _WorkflowIntegrityError("workflow_leaf_ownership_invalid")
                if node.parallel_read_digest is not None:
                    with _integrity_section(errors, "workflow_parallel_read_evidence_invalid"):
                        if leaf_task_run_id is None or node.agent_run_id is None:
                            raise _WorkflowIntegrityError("workflow_parallel_read_evidence_invalid")
                        permission = _first(
                            executor,
                            "SELECT p.workspace_read_only, p.access_scope, p.grant_id, "
                            "p.tool_schema_digest, r.snapshot_json FROM agent_runs r "
                            "JOIN permission_snapshots p ON p.permission_snapshot_id=r.permission_snapshot_id "
                            "WHERE r.agent_run_id=? AND p.agent_run_id=r.agent_run_id",
                            (node.agent_run_id,),
                        )
                        if (
                            declared.access_mode != "read"
                            or declared.conversation_scope != "isolated"
                            or permission is None
                            or permission[:3] != (1, "workspace", None)
                            or permission[3] != _json_object(permission[4])["tool_schema_digest"]
                        ):
                            raise _WorkflowIntegrityError("workflow_parallel_read_evidence_invalid")
                nodes[node_id] = node


def _audit_concurrency(executor, errors, facts: _WorkflowAuditFacts):
    runs = facts.runs
    nodes = facts.nodes
    with _integrity_section(errors, "workflow_concurrency_invalid"):
        for run in runs.values():
            with _integrity_section(errors, "workflow_concurrency_invalid"):
                active = tuple(
                    node
                    for node in nodes.values()
                    if node.workflow_run_id == run.workflow_run_id
                    and node.status.value in {"running", "blocked"}
                )
                if len(active) > run.budget_snapshot.max_concurrency or (
                    len(active) > 1 and any(node.parallel_read_digest is None for node in active)
                ):
                    raise _WorkflowIntegrityError("workflow_concurrency_invalid")


def _audit_execution_sets(executor, errors, facts: _WorkflowAuditFacts):
    revisions = facts.revisions
    runs = facts.runs
    nodes = facts.nodes
    execution_sets = {}
    with _integrity_section(errors, "workflow_execution_set_invalid"):
        for run_id, node_id, ordinal, reason in executor.execute(
            "SELECT * FROM workflow_run_execution_nodes"
        ):
            with _integrity_section(errors, "workflow_execution_set_invalid"):
                item = WorkflowExecutionNode(
                    workflow_run_id=run_id,
                    node_id=node_id,
                    topology_ordinal=ordinal,
                    inclusion_reason=reason,
                )
                if node_id not in {
                    node.node_id for node in revisions[runs[run_id].workflow_revision_id].nodes
                }:
                    raise _WorkflowIntegrityError("workflow_execution_set_invalid")
                execution_sets.setdefault(run_id, []).append(item)
        revision_orders = {}
        for run in runs.values():
            with _integrity_section(errors, "workflow_execution_set_invalid"):
                execution = execution_sets.get(run.workflow_run_id, ())
                execution_ids = {item.node_id for item in execution}
                actual_ids = {
                    n.node_id for n in nodes.values() if n.workflow_run_id == run.workflow_run_id
                }
                if actual_ids != execution_ids:
                    raise _WorkflowIntegrityError("workflow_execution_set_invalid")
                if run.run_relation == "initial" and execution_ids != {
                    n.node_id for n in revisions[run.workflow_revision_id].nodes
                }:
                    raise _WorkflowIntegrityError("workflow_execution_set_invalid")
                revision = revisions[run.workflow_revision_id]
                order = revision_orders.get(revision.workflow_revision_id)
                if order is None:
                    order = stable_topological_order(
                        (node.node_id for node in revision.nodes), revision.edges
                    )
                    revision_orders[revision.workflow_revision_id] = order
                expected = enumerate(node_id for node_id in order if node_id in execution_ids)
                if sorted((item.topology_ordinal, item.node_id) for item in execution) != list(
                    expected
                ):
                    raise _WorkflowIntegrityError("workflow_execution_set_invalid")
                with _integrity_section(errors, "workflow_artifact_binding_invalid"):
                    root_binding = _first(
                        executor,
                        "SELECT body_json FROM workflow_artifact_bindings WHERE workflow_run_id=? AND node_run_id='' AND direction='input' AND name='task'",
                        (run.workflow_run_id,),
                    )
                    if (
                        root_binding is None
                        or ArtifactBinding.model_validate_json(root_binding[0])
                        != run.input_artifacts[0]
                    ):
                        raise _WorkflowIntegrityError("workflow_artifact_binding_invalid")


def _audit_artifact_bindings(executor, errors, facts: _WorkflowAuditFacts):
    runs = facts.runs
    nodes = facts.nodes
    effective_outputs = facts.effective_outputs
    with _integrity_section(errors, "workflow_artifact_binding_invalid"):
        for run_id, node_id, direction, name, artifact_id, body in executor.execute(
            "SELECT * FROM workflow_artifact_bindings"
        ):
            with _integrity_section(errors, "workflow_artifact_binding_invalid"):
                binding = ArtifactBinding.model_validate_json(body)
                artifact = _first(
                    executor,
                    "SELECT workspace_id, contract_json, producer_node_run_id, output_slot FROM artifacts WHERE artifact_id=?",
                    (artifact_id,),
                )
                if (
                    direction not in {"input", "output"}
                    or (direction == "output" and not node_id)
                    or artifact is None
                    or (name, artifact_id) != (binding.name, binding.artifact_id)
                    or artifact[0] != runs[run_id].workspace_id
                    or ContractRef.model_validate_json(artifact[1]) != binding.contract
                ):
                    raise _WorkflowIntegrityError("workflow_artifact_binding_invalid")
                if node_id and nodes[node_id].workflow_run_id != run_id:
                    raise _WorkflowIntegrityError("workflow_artifact_binding_invalid")
                if direction == "output" and (node_id, name) != artifact[2:]:
                    raise _WorkflowIntegrityError("workflow_artifact_binding_invalid")
                if direction == "output":
                    effective_outputs[(run_id, nodes[node_id].node_id, name)] = binding


def _audit_artifact_imports(executor, errors, facts: _WorkflowAuditFacts):
    runs = facts.runs
    nodes = facts.nodes
    effective_outputs = facts.effective_outputs
    with _integrity_section(errors, "workflow_artifact_import_invalid"):
        for (
            run_id,
            source_run_id,
            source_node_run_id,
            source_node_id,
            output_slot,
            artifact_id,
            contract_json,
            inherited_at,
        ) in executor.execute("SELECT * FROM workflow_run_artifact_imports"):
            with _integrity_section(errors, "workflow_artifact_import_invalid"):
                item = WorkflowArtifactImport(
                    workflow_run_id=run_id,
                    source_workflow_run_id=source_run_id,
                    source_node_run_id=source_node_run_id,
                    source_node_id=source_node_id,
                    output_slot=output_slot,
                    artifact_id=artifact_id,
                    contract=ContractRef.model_validate_json(contract_json),
                    inherited_at=_unix_datetime(inherited_at),
                )
                source_node = nodes[source_node_run_id]
                artifact = _first(
                    executor,
                    "SELECT workspace_id, contract_json FROM artifacts WHERE artifact_id=?",
                    (artifact_id,),
                )
                if (
                    artifact is None
                    or item.source_workflow_run_id != source_node.workflow_run_id
                    or item.source_node_id != source_node.node_id
                    or artifact[0] != runs[run_id].workspace_id
                    or ContractRef.model_validate_json(artifact[1]) != item.contract
                ):
                    raise _WorkflowIntegrityError("workflow_artifact_import_invalid")
                key = (run_id, source_node_id, output_slot)
                if key in effective_outputs:
                    raise _WorkflowIntegrityError("workflow_artifact_import_invalid")
                effective_outputs[key] = ArtifactBinding(
                    name=output_slot, artifact_id=artifact_id, contract=item.contract
                )


def _audit_required_outputs(executor, errors, facts: _WorkflowAuditFacts):
    revisions = facts.revisions
    runs = facts.runs
    effective_outputs = facts.effective_outputs
    with _integrity_section(errors, "workflow_required_output_missing"):
        for run in runs.values():
            with _integrity_section(errors, "workflow_required_output_missing"):
                if run.status.value == "completed":
                    revision = revisions[run.workflow_revision_id]
                    if any(
                        (run.workflow_run_id, ref.node_id, ref.output_slot) not in effective_outputs
                        for ref in revision.required_outputs
                    ):
                        raise _WorkflowIntegrityError("workflow_required_output_missing")


def _audit_node_agent_runs(executor, errors, facts: _WorkflowAuditFacts):
    revisions = facts.revisions
    runs = facts.runs
    nodes = facts.nodes
    with _integrity_section(errors, "workflow_node_agent_run_invalid"):
        for node in nodes.values():
            with _integrity_section(errors, "workflow_node_agent_run_invalid"):
                if node.agent_run_id is None:
                    continue
                agent_id = node.agent_run_id
                revision = revisions[runs[node.workflow_run_id].workflow_revision_id]
                declared = next(n for n in revision.nodes if n.node_id == node.node_id)
                agent = _first(
                    executor,
                    "SELECT session_id, snapshot_json FROM agent_runs WHERE agent_run_id=?",
                    (agent_id,),
                )
                if agent is None:
                    raise _WorkflowIntegrityError("workflow_node_agent_run_invalid")
                snapshot = _json_object(agent[1])
                if (
                    agent[0] != node.conversation_session_id
                    or snapshot.get("definition_ref")
                    != declared.agent_definition_ref.model_dump(mode="json")
                    or snapshot.get("model") != declared.resolved_model_ref.model_dump(mode="json")
                ):
                    raise _WorkflowIntegrityError("workflow_node_agent_run_invalid")
                effective_cap = node.effective_node_generation_request_cap
                declared_cap = declared.declared_node_max_agent_generation_requests
                if (
                    effective_cap is not None
                    and declared_cap is not None
                    and effective_cap > declared_cap
                ):
                    raise _WorkflowIntegrityError("workflow_node_agent_run_invalid")


def _audit_node_outputs(executor, errors, facts: _WorkflowAuditFacts):
    revisions = facts.revisions
    runs = facts.runs
    nodes = facts.nodes
    with _integrity_section(errors, "workflow_node_output_missing"):
        for node in nodes.values():
            with _integrity_section(errors, "workflow_node_output_missing"):
                if node.status.value == "completed":
                    declared = next(
                        n
                        for n in revisions[runs[node.workflow_run_id].workflow_revision_id].nodes
                        if n.node_id == node.node_id
                    )
                    slots = {
                        row[0]
                        for row in executor.execute(
                            "SELECT name FROM workflow_artifact_bindings WHERE node_run_id=? AND direction='output'",
                            (node.node_run_id,),
                        )
                    }
                    if (
                        not {
                            s.slot
                            for s in declared.output_contracts
                            if s.required_for_node_completion
                        }
                        <= slots
                    ):
                        raise _WorkflowIntegrityError("workflow_node_output_missing")


def _audit_publications(executor, errors, facts: _WorkflowAuditFacts):
    revisions = facts.revisions
    with _integrity_section(errors, "workflow_publication_invalid"):
        from pydantic import TypeAdapter

        from morrow.application.workflows.compiler import CompileDiagnostic

        diagnostics_adapter = TypeAdapter(tuple[CompileDiagnostic, ...])
        from morrow.core.domain import DIGEST_PATTERN

        for ws, rid, command, request_hash, diagnostics in executor.execute(
            "SELECT workspace_id,workflow_revision_id,command_id,request_hash,diagnostics_json "
            "FROM workflow_publications"
        ):
            with _integrity_section(errors, "workflow_publication_invalid"):
                validate_prefixed_id(command, "cmd")
                if (
                    revisions[rid].workspace_id != ws
                    or revisions[rid].revision < 1
                    or not isinstance(request_hash, str)
                    or not DIGEST_PATTERN.fullmatch(request_hash)
                ):
                    raise _WorkflowIntegrityError("workflow_publication_invalid")
                if diagnostics is not None:
                    diagnostics_adapter.validate_json(diagnostics)


def _audit_outcome_references(executor, errors, facts: _WorkflowAuditFacts):
    runs = facts.runs
    with _integrity_section(errors, "workflow_outcome_reference_invalid"):
        for (body,) in executor.execute("SELECT payload_json FROM task_outcomes"):
            with _integrity_section(errors, "workflow_outcome_reference_invalid"):
                outcome = TaskOutcome.model_validate_json(body)
                for ref in outcome.evidence_refs:
                    if ref.kind == TaskOutcomeEvidenceKind.WORKFLOW_RUN:
                        run = runs[ref.reference_id]
                        if (run.workspace_id, run.root_task_run_id) != (
                            outcome.workspace_id,
                            outcome.task_run_id,
                        ):
                            raise _WorkflowIntegrityError("workflow_outcome_reference_invalid")


def _audit_replan_history(executor, errors, facts: _WorkflowAuditFacts):
    revisions = facts.revisions
    runs = facts.runs
    nodes = facts.nodes
    if tuple(
        executor.execute("SELECT name FROM sqlite_master WHERE name='workflow_replan_signals'")
    ):
        proposals = {}
        with _integrity_section(errors, "workflow_replan_proposal_invalid"):
            for pid, ws, rid, version, body in executor.execute(
                "SELECT * FROM workflow_replan_proposals"
            ):
                with _integrity_section(errors, "workflow_replan_proposal_invalid"):
                    proposal = ReplanProposal.model_validate_json(body)
                    if (
                        proposal.proposal_id,
                        proposal.workspace_id,
                        proposal.patch.parent_run_id,
                        proposal.row_version,
                    ) != (pid, ws, rid, version):
                        raise _WorkflowIntegrityError("workflow_replan_proposal_invalid")
                    if (
                        runs[rid].workspace_id != ws
                        or revisions[proposal.patch.base_workflow_revision_id].workspace_id != ws
                    ):
                        raise _WorkflowIntegrityError("workflow_replan_proposal_invalid")
                    if proposal.child_run_id:
                        child = runs[proposal.child_run_id]
                        if (
                            child.parent_run_id != rid
                            or child.workspace_id != ws
                            or child.run_relation != "continuation"
                        ):
                            raise _WorkflowIntegrityError("workflow_replan_proposal_invalid")
                    proposals[pid] = proposal
        consumed_signals = {}
        with _integrity_section(errors, "workflow_replan_signal_invalid"):
            for sid, ws, rid, nid, consumed, body in executor.execute(
                "SELECT * FROM workflow_replan_signals"
            ):
                with _integrity_section(errors, "workflow_replan_signal_invalid"):
                    signal = ReplanSignal.model_validate_json(body)
                    if (
                        signal.signal_id,
                        signal.workspace_id,
                        signal.workflow_run_id,
                        signal.node_run_id,
                    ) != (sid, ws, rid, nid):
                        raise _WorkflowIntegrityError("workflow_replan_signal_invalid")
                    if (
                        nodes[nid].workspace_id != ws
                        or nodes[nid].workflow_run_id != rid
                        or nodes[nid].started_at is None
                    ):
                        raise _WorkflowIntegrityError("workflow_replan_signal_invalid")
                    if consumed:
                        if signal.disposition is not None:
                            raise _WorkflowIntegrityError("workflow_replan_signal_invalid")
                        proposal = proposals[consumed]
                        if (
                            proposal.workspace_id != ws
                            or proposal.patch.parent_run_id != rid
                            or sid not in proposal.signal_ids
                        ):
                            raise _WorkflowIntegrityError("workflow_replan_signal_invalid")
                        consumed_signals[sid] = consumed
                    elif signal.disposition is not None:
                        if signal.disposition.decided_at < signal.created_at:
                            raise _WorkflowIntegrityError("workflow_replan_signal_invalid")
        with _integrity_section(errors, "workflow_replan_proposal_invalid"):
            for proposal in proposals.values():
                with _integrity_section(errors, "workflow_replan_proposal_invalid"):
                    if any(
                        consumed_signals.get(sid) != proposal.proposal_id
                        for sid in proposal.signal_ids
                    ):
                        raise _WorkflowIntegrityError("workflow_replan_proposal_invalid")


# Referenced rows are indexed before the checks that consume them.
_WORKFLOW_ROW_AUDITS = (
    _audit_revisions,
    _audit_planning_provenance,
    _audit_planning_replan_state,
    _audit_drafts,
    _audit_definition_heads,
    _audit_revision_revocations,
    _audit_runs,
    _audit_nodes,
    _audit_concurrency,
    _audit_execution_sets,
    _audit_artifact_bindings,
    _audit_artifact_imports,
    _audit_required_outputs,
    _audit_node_agent_runs,
    _audit_node_outputs,
    _audit_publications,
    _audit_outcome_references,
    _audit_replan_history,
)


def diagnose_workflow_rows(executor) -> tuple[bool, tuple[WorkflowIntegrityDiagnostic, ...]]:
    """Audit Workflow tables read-only and return sanitized failure diagnostics."""
    if not tuple(
        executor.execute("SELECT name FROM sqlite_master WHERE name='workflow_revisions'")
    ):
        return True, ()
    errors = Counter()
    facts = _WorkflowAuditFacts()
    for audit in _WORKFLOW_ROW_AUDITS:
        audit(executor, errors, facts)
    diagnostics = tuple(
        WorkflowIntegrityDiagnostic(code, _WORKFLOW_INTEGRITY_REASONS[code], count)
        for code, count in errors.items()
    )
    return not diagnostics, diagnostics


def verify_workflow_rows(executor):
    ok, _diagnostics = diagnose_workflow_rows(executor)
    return (True, ()) if ok else (False, ("workflow_integrity",))

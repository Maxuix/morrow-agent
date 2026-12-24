"""Command and query handlers running on the Core Host's serialized loop."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import TypeAdapter

from morrow.application.api_context import request_digest, require_command_match
from morrow.application.workflows.patching import PatchApplication, PatchValidation
from morrow.application.workflows.replan import replan_views
from morrow.application.workflows.session_ownership import SessionWorkflowOwnership
from morrow.core.application import (
    WORKFLOW_NODE_STATUS_EVENT,
    WORKFLOW_RUN_STATUS_EVENT,
    ApplicationCommandDisposition,
    ApplicationCommandReceipt,
    ApplicationError,
    ApplicationErrorCode,
)
from morrow.core.execution import (
    ApprovalDecision,
    ApprovalResolution,
    session_granted_scope,
    session_scope_allowed,
)
from morrow.core.workflows.contracts import TaskContract
from morrow.core.workflows.planning import PlanningOperation
from morrow.core.workflows.runs import WorkflowStatus

from . import projections
from .protocol import (
    AgentDefinitionPublishRequest,
    AgentDefinitionWriteRequest,
    ApprovalResolveRequest,
    PatchCommandRequest,
    SessionCreateRequest,
    TaskCreateRequest,
    TaskTransitionRequest,
    WorkflowAbandonRequest,
    WorkflowControlRequest,
    WorkflowDraftCreateRequest,
    WorkflowDraftRowRequest,
    WorkflowDraftUpdateRequest,
    WorkflowRerunRequest,
    WorkflowResumeRequest,
    WorkflowStartRequest,
)


@dataclass(frozen=True)
class CommandOutcome:
    result: dict[str, Any]
    receipt: ApplicationCommandReceipt | None

    def wire(self) -> dict[str, Any]:
        return {"result": self.result, "receipt": projections.receipt_wire(self.receipt)}


def _patch_diff_wire(validation) -> dict[str, Any] | None:
    diff = validation.diff
    if diff is None:
        return None
    return {
        "added_node_ids": list(diff.added_node_ids),
        "removed_node_ids": list(diff.removed_node_ids),
        "changed_node_ids": list(diff.changed_node_ids),
        "added_edges": list(diff.added_edges),
        "removed_edges": list(diff.removed_edges),
        "required_outputs_changed": diff.required_outputs_changed,
        "budget_changed": diff.budget_changed,
    }


def _patch_risk_wire(validation) -> dict[str, Any] | None:
    risk = validation.risk
    if risk is None:
        return None
    return {"level": risk.level, "reasons": list(risk.reasons)}


class ServerCommands:
    def __init__(self, context) -> None:
        self.context = context
        self.journal = context.journal
        self.workspace_id = context.workspace_id

    def replan_list(self, run_id):
        return {"proposals": list(replan_views(self.journal, self.workspace_id, run_id))}

    def replan_decide(self, proposal_id, request):
        coordinator = self.context.runtime.replan
        result, receipt = coordinator.decide_command(
            proposal_id,
            approved=request.approved,
            expected_row_version=request.expected_row_version,
            command_id=request.command_id or self.context.api.id_source.new_id("cmd"),
        )
        return CommandOutcome(coordinator.view(result), receipt)

    def replan_process(self, run_id, request):
        expected = request.expected_row_version
        coordinator = self.context.runtime.replan

        def prepare():
            run = self._require_run(run_id)
            if expected is not None and run.row_version != expected:
                raise ApplicationError(
                    ApplicationErrorCode.STALE, "Workflow run version changed; refresh and retry"
                )
            plans = coordinator.process_signals(run_id)
            if not plans:
                return (), run_id
            (plan,) = plans
            operation = plan if isinstance(plan, PlanningOperation) else plan.operation
            return plans, operation.command_id

        def replay(receipt):
            if receipt.result_id == run_id:
                return ()
            planning = self.context.chat.planning
            operation = planning.repo.command(self.workspace_id, receipt.result_id)
            if operation is None:
                raise ApplicationError(
                    ApplicationErrorCode.NEEDS_RECOVERY, "Replan receipt result is missing"
                )
            prepared = planning.recover_undispatched_replan(operation)
            if prepared is not None:
                return (prepared,)
            if operation.status in {"failed", "expired", "cancelled"}:
                # Reconcile a terminal operation even if the original dispatch
                # stopped after committing the result and before disposing its signals.
                return (operation,)
            return ()

        prepared, receipt = self.journal.transact(
            lambda _: self._idempotent(
                "workflow_replan_process",
                request.command_id,
                {"workflow_run_id": run_id, "expected_row_version": expected},
                prepare,
                replay,
                result_kind="workflow_replan_process",
            )
        )
        if self._require_run(run_id).status is WorkflowStatus.DRAINING:
            self.context.workflow_drivers.reconcile(run_id)
        return prepared, receipt

    # Internal helpers ---------------------------------------------------------

    def graph_plan(self, request, prepared):
        self.graph_plan_check(request)
        planned = self.context.products.plan_draft_generator.save_prepared(prepared)
        if planned.workflow_draft is None:
            # A supplement request changes no state and has no dangling Draft receipt.
            return CommandOutcome(planned.model_dump(mode="json"), None)
        result, receipt = self._idempotent(
            "graph_plan",
            request.command_id,
            request.planning.model_dump(mode="json"),
            lambda: (
                planned,
                request.planning.draft_id,
            ),
            lambda _: self.context.products.plan_draft_generator.save_prepared(prepared),
            result_kind="workflow_draft",
        )
        return CommandOutcome(result.model_dump(mode="json"), receipt)

    def graph_plan_check(self, request):
        if request.command_id is None:
            return
        existing = self.journal.get_application_command_receipt(
            self.workspace_id, request.command_id
        )
        digest = request_digest("graph_plan", request.planning.model_dump(mode="json"))
        if existing is not None and (
            existing.operation != "graph_plan" or existing.request_digest != digest
        ):
            raise ApplicationError(
                ApplicationErrorCode.CONFLICT, "command ID was reused with a different request"
            )

    def planning_catalog(self):
        return self.context.products.plan_draft_generator.catalogs.wire()

    def orchestration_policies(self):
        return self.context.products.orchestration_policies.view()

    def orchestration_policy_put(self, request):
        value, receipt = self._idempotent(
            "orchestration_policy_put",
            request.command_id,
            {
                "policy": request.policy.model_dump(mode="json"),
                "expected_revision": request.expected_revision,
            },
            lambda: (
                self.context.products.orchestration_policies.put(
                    request.policy, expected_revision=request.expected_revision
                ),
                request.policy.policy_id,
            ),
            lambda _: self.context.products.orchestration_policies.view(),
            result_kind="orchestration_policy",
        )
        return CommandOutcome(value, receipt)

    def _idempotent(
        self,
        operation: str,
        command_id: str | None,
        payload: dict,
        execute: Callable[[], tuple[Any, str]],
        rebuild: Callable[[ApplicationCommandReceipt], Any],
        *,
        result_kind: str = "workflow_run",
        sqlite_only: bool = False,
    ) -> tuple[Any, ApplicationCommandReceipt]:
        """Commit SQLite-only mutations with their receipts, retaining external I/O replay."""
        command_id = command_id or self.context.api.id_source.new_id("cmd")
        digest = request_digest(operation, payload)

        def work(txn):
            existing = txn.get_application_command_receipt(self.workspace_id, command_id)
            if existing is not None:
                require_command_match(existing, digest, operation=operation)
                return rebuild(existing), existing.model_copy(
                    update={"disposition": ApplicationCommandDisposition.REPLAY}
                )
            value, result_id = execute()
            receipt = ApplicationCommandReceipt(
                command_id=command_id,
                workspace_id=self.workspace_id,
                operation=operation,
                request_digest=digest,
                result_kind=result_kind,
                result_id=result_id,
            )
            return value, txn.put_application_command_receipt(self.workspace_id, receipt)

        return self.journal.transact(work) if sqlite_only else work(self.journal)

    def _require_run(self, workflow_run_id: str):
        run = self.context.runtime.transitions.get_run(workflow_run_id)
        if run is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "workflow run is missing")
        return run

    def _require_draft(self, draft_id: str):
        view = self.context.products.workflow_drafts.get(draft_id)
        if view is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Workflow Draft is missing")
        return view

    def _run_wire(self, run):
        return projections.run_wire(run, journal=self.journal)

    def _run_wire_by_id(self, workflow_run_id: str) -> dict[str, Any]:
        return self._run_wire(self._require_run(workflow_run_id))

    # Session / Task commands --------------------------------------------------

    def session_create(self, request: SessionCreateRequest) -> CommandOutcome:
        result = self.context.api.create_session(
            session_id=request.session_id, command_id=request.command_id
        )
        return CommandOutcome({"session": projections.session_wire(result.value)}, result.receipt)

    def task_create(self, request: TaskCreateRequest) -> CommandOutcome:
        result = self.context.api.task_new(request.session_id, command_id=request.command_id)
        return CommandOutcome({"task": projections.task_wire(result.value)}, result.receipt)

    def task_accept(self, task_run_id: str, request: TaskTransitionRequest) -> CommandOutcome:
        if request.archive_guard is not None:
            raise ApplicationError(
                ApplicationErrorCode.INVALID, "archive_guard is only supported for task cancel"
            )
        result = self.context.api.task_accept(
            task_run_id,
            command_id=request.command_id,
            expected_row_version=request.expected_row_version,
        )
        return self._task_result_changed(result)

    def task_cancel(self, task_run_id: str, request: TaskTransitionRequest) -> CommandOutcome:
        result = self.context.api.task_cancel(
            task_run_id,
            command_id=request.command_id,
            expected_row_version=request.expected_row_version,
            archive_guard=request.archive_guard,
            archive_session_driving=(
                request.archive_guard is not None
                and request.archive_guard.session_id in self.context.chat.drivers
            ),
        )
        return self._task_result_changed(result)

    def task_resume(self, task_run_id: str, request: TaskTransitionRequest) -> CommandOutcome:
        if request.archive_guard is not None:
            raise ApplicationError(
                ApplicationErrorCode.INVALID, "archive_guard is only supported for task cancel"
            )
        result = self.context.api.task_resume(
            task_run_id,
            command_id=request.command_id,
            expected_row_version=request.expected_row_version,
        )
        return self._task_result_changed(result)

    def _task_result_changed(self, result) -> CommandOutcome:
        task = result.value
        is_replay = (
            result.receipt is not None
            and result.receipt.disposition is ApplicationCommandDisposition.REPLAY
        )
        if not is_replay:
            try:
                ownership = SessionWorkflowOwnership(self.journal, self.workspace_id)
                for session_id in {task.session_id, ownership.origin_for_task(task)}:
                    self.context.chat.streams.changed(session_id)
            except Exception:
                # The committed task and receipt remain authoritative if a live hint fails.
                pass
        payload: dict[str, Any] = {"task": projections.task_wire(task)}
        if not is_replay and result.meta and result.meta.get("archive_precondition") is not None:
            payload["archive_precondition"] = result.meta["archive_precondition"]
        return CommandOutcome(payload, result.receipt)

    # Workflow run control ------------------------------------------------------

    def workflow_start(self, request: WorkflowStartRequest) -> CommandOutcome:
        from morrow.application.workflows.start import StartWorkflowCommand

        command_id = request.command_id or self.context.api.id_source.new_id("cmd")
        command = StartWorkflowCommand(
            workflow_definition_id=request.workflow_definition_id,
            workflow_revision_id=request.workflow_revision_id,
            session_id=request.session_id,
            root_task_run_id=request.root_task_run_id,
            expected_root_row_version=request.expected_root_row_version,
            contract=TaskContract(objective=request.objective),
            command_id=command_id,
            client_message_id=request.client_message_id,
        )
        started = self.context.management.start_foreground(command)
        if not started.replayed:
            self.context.workflow_drivers.emit_created(started.run, relation="start")
        driving = self.context.workflow_drivers.reconcile(started.run.workflow_run_id)
        return CommandOutcome(
            {
                "run": self._run_wire(started.run),
                "driving": driving,
                "replayed": started.replayed,
            },
            started.receipt,
        )

    def workflow_panel_control(self, session_id, control):
        action = control.action
        run_id = control.workflow_run_id
        value, receipt = self._workflow_control(
            action, run_id, control, require_available=True, session_id=session_id
        )
        if action == "cancel":
            driving = self.context.workflow_controls.wake(action, value)
            return CommandOutcome({"run": self._run_wire(value), "driving": driving}, receipt)
        driving = self.context.workflow_controls.wake(action, value)
        result = {"run": self._run_wire(value)}
        if action == "resume":
            result["driving"] = driving
        return CommandOutcome(result, receipt)

    def _workflow_control(self, action, run_id, request, **options):
        return self.context.workflow_controls.command(
            action,
            run_id,
            command_id=request.command_id,
            expected_row_version=request.expected_row_version,
            discard_blocked_steering=getattr(request, "discard_blocked_steering", False),
            **options,
        )

    def workflow_pause(self, workflow_run_id: str, request: WorkflowControlRequest):
        value, receipt = self._workflow_control("pause", workflow_run_id, request)
        self.context.workflow_controls.wake("pause", value)
        return CommandOutcome({"run": self._run_wire(value)}, receipt)

    def workflow_resume(self, workflow_run_id: str, request: WorkflowResumeRequest):
        value, receipt = self._workflow_control("resume", workflow_run_id, request)
        driving = self.context.workflow_controls.wake("resume", value, drive=request.drive)
        return CommandOutcome({"run": self._run_wire(value), "driving": driving}, receipt)

    def workflow_cancel(self, workflow_run_id: str, request: WorkflowControlRequest):
        """Acknowledge the durable user-cancel intent and schedule settlement."""
        value, receipt = self._workflow_control("cancel", workflow_run_id, request)
        driving = self.context.workflow_controls.wake("cancel", value)
        return CommandOutcome({"run": self._run_wire(value), "driving": driving}, receipt)

    def workflow_rerun(self, workflow_run_id: str, request: WorkflowRerunRequest):
        self._require_run(workflow_run_id)
        command_id = request.command_id or self.context.api.id_source.new_id("cmd")
        replayed = (
            request.command_id is not None
            and self.journal.get_application_command_receipt(self.workspace_id, command_id)
            is not None
        )
        application = self.context.management.rerun(
            workflow_run_id, full=request.full, command_id=command_id, correction=request.correction
        )
        receipt = self.journal.get_application_command_receipt(self.workspace_id, command_id)
        if replayed and receipt is not None:
            receipt = receipt.model_copy(
                update={"disposition": ApplicationCommandDisposition.REPLAY}
            )
        if not replayed:
            self.context.workflow_drivers.emit_created(application.child, relation="rerun")
        driving = self.context.workflow_drivers.reconcile(application.child.workflow_run_id)
        return CommandOutcome(
            {
                "parent": self._run_wire(application.parent),
                "child": self._run_wire(application.child),
                "full": application.full,
                "inherited_node_ids": list(application.inherited_node_ids),
                "execution_node_ids": list(application.execution_node_ids),
                "driving": driving,
            },
            receipt,
        )

    def workflow_abandon(self, workflow_run_id: str, request: WorkflowAbandonRequest):
        self._require_run(workflow_run_id)
        value, receipt = self.journal.transact(
            lambda _: self._idempotent(
                "workflow_abandon",
                request.command_id,
                {
                    "workflow_run_id": workflow_run_id,
                    "expected_row_version": request.expected_row_version,
                },
                lambda: (
                    self.context.management.abandon(
                        workflow_run_id, expected_row_version=request.expected_row_version
                    ),
                    workflow_run_id,
                ),
                lambda _existing: self._require_run(workflow_run_id),
            )
        )
        return CommandOutcome({"run": self._run_wire(value)}, receipt)

    # Future graph patches -------------------------------------------------------

    # Pre-freeze Workflow Drafts -------------------------------------------------

    def list_workflow_drafts(self, *, limit: int, after: str | None = None) -> dict[str, Any]:
        views = self.context.products.workflow_drafts.list(limit=limit, after=after)
        return {"workflow_drafts": [projections.workflow_draft_wire(view) for view in views]}

    def get_workflow_draft(self, draft_id: str) -> dict[str, Any]:
        if self.journal.workflows.drafts.is_plan(self.workspace_id, draft_id):
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Template draft is missing")
        return {"workflow_draft": projections.workflow_draft_wire(self._require_draft(draft_id))}

    def workflow_draft_create(self, request: WorkflowDraftCreateRequest) -> CommandOutcome:
        draft_id = request.draft_id
        if draft_id is None and request.command_id is not None:
            existing = self.journal.get_application_command_receipt(
                self.workspace_id, request.command_id
            )
            if existing is not None and existing.operation == "workflow_draft_create":
                draft_id = existing.result_id
        draft_id = draft_id or self.context.api.id_source.new_id("wdraft")
        value, receipt = self._idempotent(
            "workflow_draft_create",
            request.command_id,
            {
                "draft_id": draft_id,
                "source_hash": request.source.content_hash,
                "expected_source_revision": request.expected_source_revision,
            },
            lambda: (
                self.context.products.workflow_drafts.create(
                    request.source,
                    expected_source_revision=request.expected_source_revision,
                    draft_id=draft_id,
                ),
                draft_id,
            ),
            lambda existing: self._require_draft(existing.result_id),
            result_kind="workflow_draft",
        )
        return CommandOutcome({"workflow_draft": projections.workflow_draft_wire(value)}, receipt)

    def workflow_draft_update(
        self, draft_id: str, request: WorkflowDraftUpdateRequest
    ) -> CommandOutcome:
        value, receipt = self._idempotent(
            "workflow_draft_update",
            request.command_id,
            {
                "draft_id": draft_id,
                "source_hash": request.source.content_hash,
                "expected_row_version": request.expected_row_version,
            },
            lambda: (
                self.context.products.workflow_drafts.update(
                    draft_id,
                    request.source,
                    expected_row_version=request.expected_row_version,
                ),
                draft_id,
            ),
            lambda _existing: self._require_draft(draft_id),
            result_kind="workflow_draft",
            sqlite_only=True,
        )
        return CommandOutcome({"workflow_draft": projections.workflow_draft_wire(value)}, receipt)

    def workflow_draft_revalidate(
        self, draft_id: str, request: WorkflowDraftRowRequest
    ) -> CommandOutcome:
        value, receipt = self._idempotent(
            "workflow_draft_revalidate",
            request.command_id,
            {"draft_id": draft_id, "expected_row_version": request.expected_row_version},
            lambda: (
                self.context.products.workflow_drafts.revalidate(
                    draft_id, expected_row_version=request.expected_row_version
                ),
                draft_id,
            ),
            lambda _existing: self._require_draft(draft_id),
            result_kind="workflow_draft",
            sqlite_only=True,
        )
        return CommandOutcome({"workflow_draft": projections.workflow_draft_wire(value)}, receipt)

    def workflow_draft_reject(
        self, draft_id: str, request: WorkflowDraftRowRequest
    ) -> CommandOutcome:
        value, receipt = self._idempotent(
            "workflow_draft_reject",
            request.command_id,
            {"draft_id": draft_id, "expected_row_version": request.expected_row_version},
            lambda: (
                self.context.products.workflow_drafts.reject(
                    draft_id, expected_row_version=request.expected_row_version
                ),
                draft_id,
            ),
            lambda _existing: self._require_draft(draft_id),
            result_kind="workflow_draft",
            sqlite_only=True,
        )
        return CommandOutcome({"workflow_draft": projections.workflow_draft_wire(value)}, receipt)

    def workflow_draft_freeze(
        self, draft_id: str, request: WorkflowDraftRowRequest
    ) -> CommandOutcome:
        command_id = request.command_id or self.context.api.id_source.new_id("cmd")
        value = self.context.products.workflow_drafts.freeze(
            draft_id, expected_row_version=request.expected_row_version, command_id=command_id
        )
        return CommandOutcome(
            {
                "workflow_draft": projections.workflow_draft_wire(
                    self.context.products.workflow_drafts.get(draft_id)
                ),
                "workflow_revision": value.revision.model_dump(mode="json"),
            },
            value.receipt,
        )

    # Editable Agent definitions -----------------------------------------------

    def agent_definition_create(self, request: AgentDefinitionWriteRequest) -> CommandOutcome:
        definition_id = request.source.definition_id
        value, receipt = self._idempotent(
            "agent_definition_create",
            request.command_id,
            {
                "definition_id": definition_id,
                "source_hash": request.source.content_hash,
                "expected_source_revision": request.expected_source_revision,
            },
            lambda: (
                self.context.management.create_agent_source(
                    request.source,
                    expected_source_revision=request.expected_source_revision,
                ),
                definition_id,
            ),
            lambda _existing: self.context.runtime.queries.get_agent_definition(definition_id),
            result_kind="agent_definition",
        )
        view = self.context.runtime.queries.get_agent_definition(definition_id)
        return CommandOutcome(
            {
                "agent_definition": projections.agent_definition_wire(view),
                "source_revision": value.source_revision,
            },
            receipt,
        )

    def agent_definition_update(
        self, definition_id: str, request: AgentDefinitionWriteRequest
    ) -> CommandOutcome:
        if request.source.definition_id != definition_id:
            raise ValueError("Agent definition path and body identities differ")
        value, receipt = self._idempotent(
            "agent_definition_update",
            request.command_id,
            {
                "definition_id": definition_id,
                "source_hash": request.source.content_hash,
                "expected_source_revision": request.expected_source_revision,
            },
            lambda: (
                self.context.management.update_agent_source(
                    request.source,
                    expected_source_revision=request.expected_source_revision,
                ),
                definition_id,
            ),
            lambda _existing: self.context.runtime.queries.get_agent_definition(definition_id),
            result_kind="agent_definition",
        )
        view = self.context.runtime.queries.get_agent_definition(definition_id)
        return CommandOutcome(
            {
                "agent_definition": projections.agent_definition_wire(view),
                "source_revision": value.source_revision,
            },
            receipt,
        )

    def agent_definition_publish(
        self, definition_id: str, request: AgentDefinitionPublishRequest
    ) -> CommandOutcome:
        command_id = request.command_id or self.context.api.id_source.new_id("cmd")
        value, receipt = self._idempotent(
            "agent_definition_publish",
            command_id,
            {
                "definition_id": definition_id,
                "expected_head_revision": request.expected_head_revision,
                "enabled": request.enabled,
            },
            lambda: (
                self.context.management.publish_agent(
                    definition_id,
                    expected_head_revision=request.expected_head_revision,
                    command_id=command_id,
                    enabled=request.enabled,
                ),
                definition_id,
            ),
            lambda _: self.context.management.restore_agent_publication(command_id),
            result_kind="agent_definition",
        )
        view = self.context.runtime.queries.get_agent_definition(definition_id)
        return CommandOutcome(
            {
                "agent_definition": projections.agent_definition_wire(view),
                "version": value.model_dump(mode="json"),
            },
            receipt,
        )

    def patch_validate(self, request: PatchCommandRequest) -> dict[str, Any]:
        validation = self.context.management.validate_patch(request.patch)
        return {
            "valid": validation.compilation.candidate is not None,
            "diagnostics": [
                {
                    "severity": item.severity.value,
                    "code": item.code,
                    "message": item.message,
                    "node_id": item.node_id,
                    "edge_id": item.edge_id,
                }
                for item in validation.compilation.diagnostics
            ],
            "past_node_ids": list(validation.past_node_ids),
            "execution_node_ids": list(validation.execution_node_ids),
            "diff": _patch_diff_wire(validation),
            "risk": _patch_risk_wire(validation),
            **(
                {"details": TypeAdapter(PatchValidation).dump_python(validation, mode="json")}
                if request.include_details
                else {}
            ),
        }

    def patch_save(self, request: PatchCommandRequest) -> CommandOutcome:
        patch = request.patch
        management = self.context.management
        value, receipt = self.context.runtime.patches.save_command(
            patch,
            active_model=management.active_model,
            command_id=request.command_id or self.context.api.id_source.new_id("cmd"),
        )
        return CommandOutcome(
            {
                "workflow_patch_id": value.patch.workflow_patch_id,
                "workflow_revision_id": value.revision.workflow_revision_id,
                "validation": {
                    "past_node_ids": list(value.validation.past_node_ids),
                    "execution_node_ids": list(value.validation.execution_node_ids),
                },
                **(
                    {"details": TypeAdapter(PatchApplication).dump_python(value, mode="json")}
                    if request.include_details
                    else {}
                ),
            },
            receipt,
        )

    def patch_apply(self, request: PatchCommandRequest) -> CommandOutcome:
        patch = request.patch
        command_id = request.command_id or self.context.api.id_source.new_id("cmd")
        replayed = (
            request.command_id is not None
            and self.journal.get_application_command_receipt(self.workspace_id, command_id)
            is not None
        )
        value = self.context.management.apply_patch(patch, command_id=command_id)
        receipt = self.journal.get_application_command_receipt(self.workspace_id, command_id)
        if receipt is None:
            raise ApplicationError(
                ApplicationErrorCode.NEEDS_RECOVERY, "patch command receipt is missing"
            )
        if replayed:
            receipt = receipt.model_copy(
                update={"disposition": ApplicationCommandDisposition.REPLAY}
            )
        child = value.child
        if not replayed:
            for node in self.journal.workflows.list_nodes(
                self.workspace_id, value.parent.workflow_run_id
            ):
                if node.status is WorkflowStatus.CANCELLED:
                    self.context.emitter.emit(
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
            self.context.emitter.emit(
                WORKFLOW_RUN_STATUS_EVENT,
                "workflow_run",
                value.parent.workflow_run_id,
                {"status": "superseded", "superseded_reason": "continued_by_patch"},
            )
            if child is not None:
                self.context.workflow_drivers.emit_created(child, relation="continuation")
        driving = False
        if child is not None and not child.status.terminal:
            driving = bool(self.context.workflow_drivers.reconcile(child.workflow_run_id))
        return CommandOutcome(
            {
                "workflow_patch_id": patch.workflow_patch_id,
                "workflow_revision_id": value.revision.workflow_revision_id,
                "parent_run": self._run_wire_by_id(value.parent.workflow_run_id),
                "child_run": self._run_wire(child) if child is not None else None,
                "driving": driving,
                **(
                    {"details": TypeAdapter(PatchApplication).dump_python(value, mode="json")}
                    if request.include_details
                    else {}
                ),
            },
            receipt,
        )

    # Approvals -------------------------------------------------------------------

    def approval_resolve(self, approval_id: str, request: ApprovalResolveRequest) -> CommandOutcome:
        approval = self.journal.get_approval(self.workspace_id, approval_id)
        if approval is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "approval is missing")
        execution = self.journal.get_execution(self.workspace_id, approval.tool_execution_id)
        if execution is None:
            raise ApplicationError(
                ApplicationErrorCode.NEEDS_RECOVERY, "approval execution is missing"
            )
        decision = request.decision
        approved = decision is not ApprovalDecision.DENY
        granted_scope = None
        if decision is ApprovalDecision.ALLOW_SESSION:
            if not session_scope_allowed(
                execution.intent.effect_class, execution.isolation, tool_name=execution.tool_name
            ):
                raise ApplicationError(
                    ApplicationErrorCode.INVALID,
                    "session-scoped approval is not offered for high-risk operations",
                )
            granted_scope = session_granted_scope(approval.requested_scope)
        command_id = request.command_id or self.context.api.id_source.new_id("cmd")
        payload = {
            "approval_id": approval_id,
            "tool_execution_id": execution.tool_execution_id,
            "approved": approved,
            "granted_scope": granted_scope,
        }
        digest = request_digest("approval_resolve", payload)
        existing = self.journal.get_application_command_receipt(self.workspace_id, command_id)
        if existing is not None:
            if existing.operation != "approval_resolve" or existing.request_digest != digest:
                raise ApplicationError(
                    ApplicationErrorCode.CONFLICT,
                    "command ID was reused with a different request",
                )
            current = self.journal.get_approval(self.workspace_id, approval_id)
            if current is None:
                raise ApplicationError(
                    ApplicationErrorCode.NEEDS_RECOVERY, "approval result is missing"
                )
            return CommandOutcome(
                {
                    "approval": self._approval_wire(current, execution),
                    "delivery": "replay",
                },
                existing.model_copy(update={"disposition": ApplicationCommandDisposition.REPLAY}),
            )
        if approval.resolution is not ApprovalResolution.PENDING:
            raise ApplicationError(ApplicationErrorCode.CONFLICT, "approval is already resolved")
        live = self.context.approval_waiters.waiting(approval_id)
        if live and not self.context.approval_waiters.claim(approval_id):
            raise ApplicationError(
                ApplicationErrorCode.CONFLICT, "approval resolution is already in flight"
            )
        try:
            # Commit the decision before waking the waiter. A live ToolCycle
            # consumes approval only after re-admitting the handler.
            resolved = self.context.api.resolve_approval(
                execution,
                approval,
                approved=approved,
                command_id=command_id,
                granted_scope=granted_scope,
            )
        except BaseException:
            if live:
                self.context.approval_waiters.release(approval_id)
            raise
        saved_execution, saved_approval, did_execute = resolved.value
        if live and not self.context.approval_waiters.deliver_claimed(
            approval_id, approved=approved
        ):
            raise ApplicationError(
                ApplicationErrorCode.NEEDS_RECOVERY,
                "live approval waiter disappeared after the durable decision",
            )
        return CommandOutcome(
            {
                "approval": self._approval_wire(saved_approval, saved_execution),
                "delivery": "live" if live else "durable",
                "executed": did_execute,
            },
            resolved.receipt,
        )

    # Queries -----------------------------------------------------------------

    def meta(self) -> dict[str, Any]:
        return {
            "protocol_version": 1,
            "workspace_id": self.workspace_id,
            "workspace_scoped_workflows": getattr(self.context, "workspaces", None) is not None,
            "latest_cursor": self.journal.latest_application_event_cursor(self.workspace_id),
        }

    def events_page(self, *, after: int, limit: int) -> dict[str, Any]:
        page = self.context.api.list_events(after_cursor=after, limit=limit)
        return {
            "events": [projections.event_wire(item) for item in page.items],
            "latest_cursor": self.journal.latest_application_event_cursor(self.workspace_id),
            "has_more": page.next_cursor is not None,
        }

    def snapshot(self) -> dict[str, Any]:
        """One consistent read: max cursor, run summaries and pending approvals."""

        def work(txn) -> dict[str, Any]:
            cursor = txn.latest_application_event_cursor(self.workspace_id)
            runs = txn.workflows.snapshot_runs(self.workspace_id)
            return {
                "cursor": cursor,
                "workflow_runs": projections.runs_wire(
                    runs, journal=txn, workspace_id=self.workspace_id
                ),
                "pending_approvals": self._pending_approvals(),
            }

        return self.journal.read_snapshot(work)

    def list_sessions(
        self, *, cursor: str | None, limit: int, include_execution: bool = True
    ) -> dict[str, Any]:
        page = self.context.api.list_sessions(
            cursor=cursor, limit=limit, include_execution=include_execution
        )
        return {
            "sessions": [projections.session_wire(item) for item in page.items],
            "next_cursor": page.next_cursor,
        }

    def get_session(self, session_id: str) -> dict[str, Any]:
        session = self.context.api.get_session(session_id)
        if session is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "session is missing")
        return {"session": projections.session_wire(session)}

    def list_tasks(self, session_id: str, *, cursor: str | None, limit: int) -> dict[str, Any]:
        page = self.context.api.list_tasks(session_id, cursor=cursor, limit=limit)
        return {
            "tasks": [projections.task_wire(item) for item in page.items],
            "next_cursor": page.next_cursor,
        }

    def get_task(self, task_run_id: str) -> dict[str, Any]:
        task = self.context.api.get_task(task_run_id)
        if task is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "task is missing")
        return {"task": projections.task_wire(task)}

    def list_runs(
        self, *, limit: int, after: str | None, session_id: str | None = None
    ) -> dict[str, Any]:
        if session_id is not None:
            self.context.chat.require_session(session_id)
        runs, cursor = self.context.runtime.queries.list_run_page(
            limit=limit, after=after, session_id=session_id
        )
        return {
            "workflow_runs": projections.runs_wire(
                runs, journal=self.journal, workspace_id=self.workspace_id
            ),
            "next_cursor": cursor,
        }

    def get_run_view(self, workflow_run_id: str) -> dict[str, Any]:
        view = self.context.runtime.queries.get_run_view(workflow_run_id)
        if view is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "workflow run is missing")
        return {"view": projections.run_view_wire(view, journal=self.journal)}

    def get_node_view(self, workflow_run_id: str, node_run_id: str) -> dict[str, Any]:
        view = self.context.runtime.queries.get_node_view(node_run_id)
        if view is None or view.node.workflow_run_id != workflow_run_id:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "workflow node is missing")
        return {"view": projections.node_view_wire(view)}

    def get_agent_run(self, agent_run_id: str) -> dict[str, Any]:
        observation = self.context.api.get_agent_run_observation(agent_run_id)
        if observation is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "agent run is missing")
        return {"observation": projections.agent_run_observation_wire(observation)}

    def list_artifacts(
        self, *, session_id: str | None, task_run_id: str | None, cursor: str | None, limit: int
    ) -> dict[str, Any]:
        page = self.context.api.list_artifacts(
            session_id=session_id, task_run_id=task_run_id, cursor=cursor, limit=limit
        )
        return {
            "artifacts": [projections.artifact_wire(item) for item in page.items],
            "next_cursor": page.next_cursor,
        }

    def get_artifact(self, artifact_id: str) -> dict[str, Any]:
        metadata = self.context.api.get_artifact(artifact_id)
        if metadata is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "artifact is missing")
        return {"artifact": projections.artifact_wire(metadata)}

    def list_approvals(self, *, pending_only: bool) -> dict[str, Any]:
        if pending_only:
            return {"approvals": self._pending_approvals()}
        approvals = []
        for session in self.journal.list_sessions(self.workspace_id):
            for execution in self.journal.list_session_executions(
                self.workspace_id, session.session_id
            ):
                approval = self.journal.get_approval_for_execution(
                    self.workspace_id, execution.tool_execution_id
                )
                if approval is not None:
                    approvals.append((approval, execution))
        return {"approvals": self._approvals_wire(approvals)}

    def _pending_approvals(self) -> list[dict[str, Any]]:
        return self._approvals_wire(self.journal.pending_approval_entries(self.workspace_id))

    def _approval_wire(self, approval, execution) -> dict[str, Any]:
        (wire,) = self._approvals_wire([(approval, execution)])
        return wire

    def _approvals_wire(self, entries):
        if not entries:
            return []
        agents = {
            agent_id: self.journal.get_agent_run(self.workspace_id, agent_id)
            for agent_id in {execution.agent_run_id for _, execution in entries}
        }
        owner_ids = {
            agent.workflow_ref.workflow_run_id
            for agent in agents.values()
            if agent is not None and agent.workflow_ref is not None
        }
        owners = self.journal.workflows.runs_for_ids(self.workspace_id, owner_ids)
        origins = SessionWorkflowOwnership(self.journal, self.workspace_id).origins_for_runs(owners)
        result = []
        for approval, execution in entries:
            agent = agents[execution.agent_run_id]
            ref = agent.workflow_ref if agent is not None else None
            result.append(
                projections.approval_wire(
                    approval,
                    execution,
                    agent,
                    origin_session_id=origins.get(ref.workflow_run_id) if ref else None,
                )
            )
        return result

    # Catalog queries ------------------------------------------------------------

    def catalog_agent_definitions(self, *, limit: int, after: str | None) -> dict[str, Any]:
        views = self.context.runtime.queries.list_agent_definitions(limit=limit, after=after)
        return {"agent_definitions": [projections.agent_definition_wire(v) for v in views]}

    def catalog_agent_definition(self, definition_id: str) -> dict[str, Any]:
        view = self.context.runtime.queries.get_agent_definition(definition_id)
        if view is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "agent definition is missing")
        return {"agent_definition": projections.agent_definition_wire(view)}

    def catalog_agent_version(self, version_id: str) -> dict[str, Any]:
        view = self.context.runtime.queries.get_agent_version(version_id)
        if view is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "agent version is missing")
        return {"agent_version": projections.agent_definition_version_wire(view)}

    def catalog_workflow_definitions(self, *, limit: int, after: str | None) -> dict[str, Any]:
        views = self.context.runtime.queries.list_workflow_definitions(limit=limit, after=after)
        return {"workflow_definitions": [projections.workflow_definition_wire(v) for v in views]}

    def catalog_workflow_definition(self, definition_id: str) -> dict[str, Any]:
        view = self.context.runtime.queries.get_workflow_definition(definition_id)
        if view is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "workflow definition is missing")
        return {"workflow_definition": projections.workflow_definition_wire(view)}

    def catalog_workflow_revisions(
        self, *, definition_id: str | None, limit: int, after: str | None
    ) -> dict[str, Any]:
        views = self.context.runtime.queries.list_workflow_revisions(
            workflow_definition_id=definition_id, limit=limit, after=after
        )
        return {"workflow_revisions": [projections.workflow_revision_wire(v) for v in views]}

    def run_preview(self, revision_id: str) -> dict[str, Any]:
        revision = self.journal.workflows.get_revision(self.workspace_id, revision_id)
        if revision is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "workflow revision is missing")
        return {"pre_run_summary": projections.pre_run_summary_wire(revision)}

    def catalog_providers(self) -> dict[str, Any]:
        service = self.context.application.provider_service
        config = service.list()
        providers = []
        active_model = config.active_model
        for provider_id, provider in sorted(config.providers.items()):
            providers.append(
                projections.provider_wire(
                    provider_id,
                    provider,
                    credential_status=service.credential_status(provider_id, provider),
                    active_model=active_model,
                )
            )
        return {
            "providers": providers,
            "active_model": (
                {
                    "provider_id": active_model.provider_id,
                    "model_id": active_model.model_id,
                }
                if active_model is not None
                else None
            ),
        }

    def catalog_skills(self, *, limit: int = 100) -> dict[str, Any]:
        if self.context.skill_queries is None:
            return {"skills": []}
        views = self.context.skill_queries.list(scope_id=self.workspace_id, limit=limit)
        return {"skills": [projections.skill_wire(view) for view in views]}

    def catalog_tools(self) -> dict[str, Any]:
        return {"tools": [dict(item) for item in self.context.tool_catalog]}

    def catalog_artifact_contracts(self) -> dict[str, Any]:
        from morrow.core.artifacts import ArtifactKind
        from morrow.core.workflows import contracts as workflow_contracts

        contract_models = {
            kind: getattr(workflow_contracts, kind)
            for kind in (
                "TaskContract",
                "TextResult",
                "EvidenceBundle",
                "ImplementationPatch",
                "TestReport",
                "ReviewReport",
                "PlanArtifact",
                "SynthesisReport",
                "ChangeCapture",
            )
        }
        return {
            "contracts": [
                {
                    "kind": kind,
                    "version": 1,
                    "schema": model.model_json_schema(),
                }
                for kind, model in sorted(contract_models.items())
            ],
            "artifact_kinds": [kind.value for kind in ArtifactKind],
        }

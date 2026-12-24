"""Pause a live task-plan and open a change-mode planning binding.

Subsequent user edits never rewrite the running initial draft. Pause is the
durable `pause_requested` fact: admission closes immediately, Active nodes
drain, and the run is not marked paused until that set is empty.
"""

from dataclasses import dataclass

from morrow.application.api_context import request_digest
from morrow.application.workflows.compiler import WorkflowCompilationError
from morrow.application.workflows.transitions import run_can_be_repaired
from morrow.core.application import (
    ApplicationCommandDisposition,
    ApplicationCommandReceipt,
    ApplicationError,
    ApplicationErrorCode,
)
from morrow.core.domain import derived_command_id
from morrow.core.workflows.patches import FutureGraphPatch
from morrow.core.workflows.planning import (
    ApplyWorkflowChangeRequest,
    PlanDecision,
    PlanningBinding,
    PlanningContextRef,
    PrepareWorkflowChangeRequest,
    PrepareWorkflowRepairRequest,
    visible_version_digest,
)
from morrow.core.workflows.runs import WorkflowRun

CHANGE_OPERATION = "prepare_workflow_change"
APPLY_OPERATION = "apply_workflow_change"
REPAIR_OPERATION = "prepare_workflow_repair"
LIVE_STATUSES = frozenset({"queued", "running", "blocked", "draining", "paused"})


@dataclass(frozen=True)
class PrepareChangeResult:
    run: WorkflowRun
    binding: PlanningBinding
    replayed: bool
    receipt: ApplicationCommandReceipt


@dataclass(frozen=True)
class ApplyChangeResult:
    run: WorkflowRun
    child: WorkflowRun | None
    binding: PlanningBinding | None
    decision: str
    replayed: bool
    receipt: ApplicationCommandReceipt


class PlanChangeService:
    def __init__(self, context):
        self.context = context
        self.journal = context.journal
        self.workspace_id = context.workspace_id

    @property
    def planning(self):
        return self.context.chat.planning

    @property
    def admission(self):
        return self.context.chat.admission

    def prepare(
        self, request: PrepareWorkflowChangeRequest, *, exact_run=None, source_binding=None
    ) -> PrepareChangeResult:
        return self.journal.transact(
            lambda _: self._prepare(request, exact_run=exact_run, source_binding=source_binding)
        )

    def _prepare(self, request, *, exact_run, source_binding) -> PrepareChangeResult:
        old = self.journal.get_application_command_receipt(self.workspace_id, request.command_id)
        if old is not None:
            if old.operation != CHANGE_OPERATION or old.session_id != request.session_id:
                raise ApplicationError(
                    ApplicationErrorCode.CONFLICT, "command ID was reused with a different request"
                )
            binding = self.planning.repo.binding(
                self.workspace_id, request.session_id, old.result_id
            )
            if binding is None:
                raise ApplicationError(
                    ApplicationErrorCode.NEEDS_RECOVERY, "change binding result is missing"
                )
            run = self.admission.run_for_receipt(
                request.session_id, binding.parent_run_id, request.workflow_run_id
            )
        else:
            run_id = request.workflow_run_id
            run = self.journal.workflows.get_run(self.workspace_id, run_id)
            if run is None:
                raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Workflow run is missing")
            if exact_run is None:
                self.admission.require_current_target(request.session_id, run)
            elif exact_run.workflow_run_id != run_id:
                raise ApplicationError(ApplicationErrorCode.STALE, "Workflow change target changed")
            else:
                self.admission.require_owned_target(request.session_id, run)
                self._check_live(run)
        digest = request_digest(
            CHANGE_OPERATION,
            {
                "session_id": request.session_id,
                "workflow_run_id": run.workflow_run_id,
                "expected_run_row_version": request.expected_row_version,
                "workflow_revision_id": run.workflow_revision_id,
                "action_source": request.action_source,
            },
        )
        if old is not None:
            return PrepareChangeResult(
                run, binding, True, self._replay(request.command_id, CHANGE_OPERATION, digest)
            )
        self._check_row_version(run, request.expected_row_version)
        paused = self._request_pause(run.workflow_run_id, command_id=request.command_id)
        binding, previous_draft_id = self._ensure_mode_binding(
            request,
            paused,
            mode="change",
            source_binding=source_binding,
        )
        binding = self._attach_candidate(binding, paused, request, previous_draft_id)
        receipt = self._put_receipt(
            request.command_id,
            CHANGE_OPERATION,
            digest,
            request.session_id,
            "planning_binding",
            binding.planning_binding_id,
        )
        self._event(
            request.session_id,
            {
                "change": True,
                "binding_id": binding.planning_binding_id,
                "parent_run_id": paused.workflow_run_id,
                "status": paused.status.value,
                "pause_requested": paused.pause_requested,
            },
        )
        return PrepareChangeResult(paused, binding, False, receipt)

    def apply(
        self, request: ApplyWorkflowChangeRequest, *, exact_target=None, drive=True
    ) -> ApplyChangeResult:
        return self.journal.transact(
            lambda _: self._apply(request, exact_target=exact_target, drive=drive)
        )

    def _apply(self, request, *, exact_target, drive):
        digest = request_digest(
            APPLY_OPERATION,
            {
                "session_id": request.session_id,
                "decision": request.decision,
                "candidate_digest": request.candidate_digest,
                "expected_parent_row_version": request.expected_parent_row_version,
            },
        )
        replayed = self._replay(request.command_id, APPLY_OPERATION, digest)
        if replayed is not None:
            return self._replay_apply(request, replayed)
        if exact_target is None:
            run = self._require_live_run(request.session_id)
            binding = self.planning.repo.binding_for_parent(
                self.workspace_id, request.session_id, run.workflow_run_id
            )
        else:
            target, selected = exact_target
            run = self.journal.workflows.get_run(self.workspace_id, target.workflow_run_id)
            binding = self.planning.repo.get_binding(
                self.workspace_id, selected.planning_binding_id
            )
            if (
                run is None
                or binding is None
                or binding.status != "active"
                or binding.session_id != request.session_id
                or binding.parent_run_id != run.workflow_run_id
            ):
                raise ApplicationError(
                    ApplicationErrorCode.NOT_FOUND, "Change target is outside this Session"
                )
        if binding is None or binding.mode != "change" or not binding.current_draft_id:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "change candidate is missing")
        snapshot = self.admission.candidate_projection(binding, run)
        if snapshot is None or snapshot["digest"] != request.candidate_digest:
            raise ApplicationError(
                ApplicationErrorCode.STALE, "change candidate changed; refresh and retry"
            )
        if run.row_version != request.expected_parent_row_version:
            raise ApplicationError(
                ApplicationErrorCode.STALE, "Workflow run version changed; refresh and retry"
            )
        if request.decision == "reject_change":
            from morrow.core.workflows.replan import ReplanSignalDisposition

            def reject(txn):
                pending_signals = txn.workflows.list_replan_signals(
                    self.workspace_id, run.workflow_run_id, pending_only=True
                )
                if pending_signals:
                    txn.workflows.dispose_replan_signals(
                        self.workspace_id,
                        run.workflow_run_id,
                        tuple(signal.signal_id for signal in pending_signals),
                        disposition=ReplanSignalDisposition(
                            status="rejected",
                            reason="user_rejected_change",
                            decided_by="user",
                            command_id=request.command_id,
                            decided_at=self.journal.now(),
                        ),
                    )
                closed = self._close_binding(binding)
                receipt = self._decide(request, run, closed, result_id=None, digest=digest)
                return ApplyChangeResult(run, None, closed, request.decision, False, receipt)

            return self.journal.transact(reject)
        patch = self._patch_for(binding, run, request.command_id, snapshot["node_models"])
        runtime = self._runtime()
        if request.decision == "save_candidate":
            # Invalid drafts are already durable. Do not compile them with fallback settings.
            if self.admission.preview(
                request.session_id,
                draft_id=binding.current_draft_id,
                draft_version=self.planning.drafts.get(binding.current_draft_id).draft.row_version,
            ).allowed:
                runtime.patches.save(patch, active_model=binding.context_ref.model)
            receipt = self._decide(request, run, binding, result_id=None, digest=digest)
            return ApplyChangeResult(run, None, binding, request.decision, False, receipt)
        if not snapshot["stable"]:
            message = (
                "An admitted step still has a suspended segment; finish that step before applying"
                if snapshot["handoff_wait"] == "suspended_node"
                else "Accepting a change requires a fully drained pause; wait for draining to finish"
            )
            raise ApplicationError(ApplicationErrorCode.INVALID, message)

        def handoff(_txn):
            self.admission.check_change_access(binding, run, patch.source)
            draft = self.planning.drafts.get(binding.current_draft_id).draft
            preview = self.admission.preview(
                request.session_id, draft_id=draft.draft_id, draft_version=draft.row_version
            )
            current = self.admission.candidate_projection(binding, run)
            if (
                not preview.allowed
                or self.admission._generation_in_flight(request.session_id)
                or current is None
                or current["digest"] != request.candidate_digest
                or {s.node_id: s.resolved_model for s in preview.frozen_selections}
                != patch.node_models
            ):
                raise ApplicationError(
                    ApplicationErrorCode.STALE,
                    "Change candidate cannot execute. Refresh and correct the draft settings",
                )
            try:
                applied = runtime.patches.apply(
                    patch,
                    active_model=binding.context_ref.model,
                    command_id=derived_command_id(request.command_id, "apply"),
                )
            except WorkflowCompilationError as exc:
                raise ApplicationError(
                    ApplicationErrorCode.STALE,
                    str(exc)[:512] or "Workflow candidate no longer compiles",
                ) from None
            child = applied.child
            if child is None:
                raise ApplicationError(
                    ApplicationErrorCode.NEEDS_RECOVERY, "change handoff did not create a child run"
                )
            closed = self._close_binding(binding)
            receipt = self._decide(
                request,
                run,
                closed,
                result_id=child.workflow_run_id,
                digest=digest,
                frozen_selections=preview.frozen_selections,
            )
            if drive:
                self.admission._ensure_driver(child.workflow_run_id)
            return ApplyChangeResult(run, child, closed, request.decision, False, receipt)

        return self.journal.transact(handoff)

    def _replay_apply(self, request, replayed):
        if request.decision == "accept_change":
            child = self.journal.workflows.get_run(self.workspace_id, replayed.result_id or "")
            parent = (
                self.journal.workflows.get_run(self.workspace_id, child.parent_run_id)
                if child is not None and child.parent_run_id
                else None
            )
            return ApplyChangeResult(parent or child, child, None, request.decision, True, replayed)
        binding = self.planning.repo.binding(
            self.workspace_id, request.session_id, replayed.result_id
        )
        run = (
            self.journal.workflows.get_run(self.workspace_id, binding.parent_run_id)
            if binding is not None
            else None
        )
        if run is None:
            raise ApplicationError(
                ApplicationErrorCode.NEEDS_RECOVERY, "change decision target is missing"
            )
        return ApplyChangeResult(run, None, binding, request.decision, True, replayed)

    def prepare_repair(self, request: PrepareWorkflowRepairRequest) -> PrepareChangeResult:
        return self.journal.transact(lambda _: self._prepare_repair(request))

    def _prepare_repair(self, request):
        existing = self.journal.get_application_command_receipt(
            self.workspace_id, request.command_id
        )
        if existing is not None:
            if existing.operation != REPAIR_OPERATION or existing.session_id != request.session_id:
                raise ApplicationError(ApplicationErrorCode.CONFLICT, "command ID was reused")
            binding = self.planning.repo.get_binding(self.workspace_id, existing.result_id or "")
            if binding is None:
                raise ApplicationError(
                    ApplicationErrorCode.NEEDS_RECOVERY, "repair binding result is missing"
                )
            run = self.admission.run_for_receipt(
                request.session_id, binding.parent_run_id, request.workflow_run_id
            )
        else:
            run = self._require_repair_run(request)
            self._refuse_unresolved_recovery(request.session_id)
        digest = request_digest(
            REPAIR_OPERATION,
            {
                "session_id": request.session_id,
                "workflow_run_id": run.workflow_run_id,
                "workflow_revision_id": run.workflow_revision_id,
                "action_source": request.action_source,
                "expected_row_version": request.expected_row_version,
            },
        )
        replayed = self._replay(request.command_id, REPAIR_OPERATION, digest)
        if replayed is not None:
            return PrepareChangeResult(run, binding, True, replayed)
        binding, previous_draft_id = self._ensure_mode_binding(request, run, mode="repair")
        binding = self._attach_candidate(binding, run, request, previous_draft_id)
        receipt = self._put_receipt(
            request.command_id,
            REPAIR_OPERATION,
            digest,
            request.session_id,
            "planning_binding",
            binding.planning_binding_id,
        )
        self._event(
            request.session_id,
            {
                "repair": True,
                "binding_id": binding.planning_binding_id,
                "parent_run_id": run.workflow_run_id,
                "status": run.status.value,
                "result_status": run.result_status,
            },
        )
        return PrepareChangeResult(run, binding, False, receipt)

    def _require_repair_run(self, request) -> WorkflowRun:
        self.planning.require_active_session(request.session_id)
        run = self.journal.workflows.get_run(self.workspace_id, request.workflow_run_id)
        if run is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Workflow run is missing")
        self.admission.require_owned_target(request.session_id, run)
        self._check_row_version(run, request.expected_row_version)
        if not run.status.terminal:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "repair requires a finished run; pause a live run to change remaining work",
            )
        if not run_can_be_repaired(run):
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "a successful run does not open a repair plan; continue in ordinary chat",
            )
        return run

    def _refuse_unresolved_recovery(self, session_id) -> None:
        report = self.journal.get_open_report(self.workspace_id, session_id)
        if report is None:
            return
        if any(item.blocking and item.resolution is None for item in report.items):
            raise ApplicationError(
                ApplicationErrorCode.NEEDS_RECOVERY,
                "Resolve unknown tool side effects before creating a repair plan",
            )

    def _require_live_run(self, session_id) -> WorkflowRun:
        self.planning.require_active_session(session_id)
        run = self.admission._current_run(session_id)
        if run is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Workflow run is missing")
        self._check_live(run)
        return run

    def _check_live(self, run: WorkflowRun) -> None:
        if run.status.terminal:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "a terminal Workflow cannot be paused; generate a repair plan instead",
            )
        if run.status.value not in LIVE_STATUSES:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                f"a {run.status.value} Workflow cannot be paused",
            )

    def _check_row_version(self, run: WorkflowRun, expected: int) -> None:
        if run.row_version != expected:
            raise ApplicationError(
                ApplicationErrorCode.STALE, "Workflow run version changed; refresh and retry"
            )

    def _request_pause(self, workflow_run_id: str, *, command_id: str | None = None) -> WorkflowRun:
        runtime = getattr(self.context, "runtime", None)
        if runtime is None:
            raise ApplicationError(ApplicationErrorCode.UNAVAILABLE, "Workflow runtime is missing")
        return runtime.transitions.request_pause(workflow_run_id, command_id=command_id)

    def _ensure_mode_binding(self, request, run: WorkflowRun, *, mode: str, source_binding=None):
        provenance = self.journal.workflows.get_task_plan_provenance(
            self.workspace_id, run.workflow_revision_id
        )
        if provenance is not None:
            source_binding = self.planning.repo.get_binding(
                self.workspace_id, provenance.planning_binding_id
            )

        def current_binding():
            bound = self.planning.repo.binding_for_parent(
                self.workspace_id, request.session_id, run.workflow_run_id
            )
            if bound is not None:
                return bound
            if run.origin_session_id is None and source_binding is not None:
                return self.planning.repo.binding(
                    self.workspace_id, request.session_id, source_binding.planning_binding_id
                )
            return None

        current = current_binding()
        if (
            current is not None
            and current.mode == mode
            and current.parent_run_id == run.workflow_run_id
            and current.parent_revision_id == run.workflow_revision_id
            and current.status == "active"
        ):
            return current, current.current_draft_id
        now = self.journal.now()
        source = current or source_binding
        previous_draft_id = source.current_draft_id if source is not None else None
        context_ref = self._context_ref(request.session_id, run)
        created = PlanningBinding(
            planning_binding_id=self.context.application.id_source.new_id("wplan"),
            workspace_id=self.workspace_id,
            session_id=request.session_id,
            origin_interaction_id=request.origin_interaction_id,
            mode=mode,
            parent_run_id=run.workflow_run_id,
            parent_revision_id=run.workflow_revision_id,
            context_ref=context_ref,
            row_version=1,
            created_at=now,
            updated_at=now,
        )

        def work(_):
            active = current_binding()
            if (
                active is not None
                and active.mode == mode
                and active.parent_run_id == run.workflow_run_id
                and active.status == "active"
            ):
                return active, active.current_draft_id
            if active is not None and active.status == "active":
                self.planning.repo.save_binding(
                    active.model_copy(
                        update={
                            "status": "superseded",
                            "row_version": active.row_version + 1,
                            "updated_at": now,
                        }
                    ),
                    expected=active.row_version,
                )
            return self.planning.repo.save_binding(created, expected=0), previous_draft_id

        return self.journal.transact(work)

    def _attach_candidate(self, binding, run, request, previous_draft_id):
        if binding.current_draft_id:
            return binding
        revision = self.journal.workflows.get_revision(self.workspace_id, run.workflow_revision_id)
        if revision is None:
            raise ApplicationError(
                ApplicationErrorCode.NEEDS_RECOVERY, "parent Workflow revision is missing"
            )
        from morrow.application.workflows.replan import revision_source
        from morrow.core.workflows.planning import NodePlanningMetadata

        previous = {}
        source = revision_source(revision)
        if previous_draft_id:
            draft = self.planning.drafts.get(previous_draft_id)
            if draft is not None:
                version = self.planning.repo.version(
                    self.workspace_id, draft.draft.draft_id, draft.draft.row_version
                )
                if version is not None:
                    previous = version.node_metadata
                source = draft.draft.source
        metadata = {}
        for node in source.nodes:
            metadata[node.node_id] = previous.get(node.node_id) or NodePlanningMetadata(
                title=(node.task_contract.objective[:128] or node.node_id),
                responsibility="general",
                agent_selection="preset:general",
            )
        extra = ()
        try:
            selections = self.planning.resolve_selections(
                source, binding.context_ref, metadata, request.session_id
            )
        except (ValueError, ApplicationError):
            selections = {}
            extra = ("execution_selection_incompatible",)
        draft, _version = self.planning.save_candidate_version(
            source,
            metadata,
            selections,
            request.command_id,
            "manual_edit",
            extra_errors=extra,
        )
        return self.planning.repo.save_binding(
            binding.model_copy(
                update={
                    "current_draft_id": draft.draft_id,
                    "row_version": binding.row_version + 1,
                    "updated_at": self.journal.now(),
                }
            ),
            expected=binding.row_version,
        )

    def _patch_for(self, binding, run, command_id, node_models):
        draft = self.planning.drafts.get(binding.current_draft_id)
        return FutureGraphPatch(
            workflow_patch_id=self.context.application.id_source.new_id("wpatch"),
            workspace_id=self.workspace_id,
            parent_run_id=run.workflow_run_id,
            base_workflow_revision_id=run.workflow_revision_id,
            expected_parent_row_version=run.row_version,
            source=draft.draft.source,
            node_models=node_models,
            requested_by=command_id,
        )

    def _close_binding(self, binding):
        if binding.status != "active":
            return binding
        return self.planning.repo.save_binding(
            binding.model_copy(
                update={
                    "status": "closed",
                    "row_version": binding.row_version + 1,
                    "updated_at": self.journal.now(),
                }
            ),
            expected=binding.row_version,
        )

    def _decide(self, request, run, binding, *, result_id, digest, frozen_selections=()):
        draft = (
            self.planning.drafts.get(binding.current_draft_id)
            if binding is not None and binding.current_draft_id
            else None
        )
        self.planning.repo.save_decision(
            PlanDecision(
                plan_decision_id=self.context.application.id_source.new_id("wdec"),
                workspace_id=self.workspace_id,
                session_id=request.session_id,
                command_id=request.command_id,
                decision=request.decision,
                action_source=request.action_source,
                interaction_id=request.interaction_id,
                draft_id=draft.draft.draft_id if draft else None,
                draft_version=draft.draft.row_version if draft else None,
                parent_run_id=run.workflow_run_id,
                visible_version_binding=visible_version_digest(
                    draft.draft.draft_id if draft else binding.planning_binding_id,
                    draft.draft.row_version if draft else 1,
                ),
                execution_digest=request.candidate_digest,
                frozen_selections=frozen_selections,
                result_id=result_id,
                created_at=self.journal.now(),
            )
        )
        receipt = self._put_receipt(
            request.command_id,
            APPLY_OPERATION,
            digest,
            request.session_id,
            "workflow_run" if result_id else "planning_binding",
            result_id or binding.planning_binding_id,
        )
        self._event(
            request.session_id,
            {
                "decision": request.decision,
                "parent_run_id": run.workflow_run_id,
                "result_id": result_id,
            },
        )
        return receipt

    def _runtime(self):
        runtime = getattr(self.context, "runtime", None)
        if runtime is None:
            raise ApplicationError(ApplicationErrorCode.UNAVAILABLE, "Workflow runtime is missing")
        return runtime

    def _context_ref(self, session_id, run: WorkflowRun) -> PlanningContextRef:
        authority = self.admission.resolve_run_authority(run)
        settings, settings_digest = self.context.chat.settings.resolve_for_planning(session_id)
        session = self.planning.require_active_session(session_id)
        return PlanningContextRef(
            conversation_position=session.conversation_position,
            constraints=authority.constraints,
            model=settings.model,
            generation=settings.generation,
            settings_digest=settings_digest,
            task_contract=authority.task,
            task_access_mode=authority.access_mode,
        )

    def _replay(self, command_id, operation, digest) -> ApplicationCommandReceipt | None:
        existing = self.journal.get_application_command_receipt(self.workspace_id, command_id)
        if existing is None:
            return None
        if existing.operation != operation or existing.request_digest != digest:
            raise ApplicationError(
                ApplicationErrorCode.CONFLICT,
                "command ID was reused with a different request",
            )
        return existing.model_copy(update={"disposition": ApplicationCommandDisposition.REPLAY})

    def _event(self, session_id, payload):
        self.journal.transact(
            lambda _: self.planning.repo.event(self.workspace_id, session_id, payload)
        )

    def _put_receipt(self, command_id, operation, digest, session_id, result_kind, result_id):
        return self.journal.put_application_command_receipt(
            self.workspace_id,
            ApplicationCommandReceipt(
                command_id=command_id,
                workspace_id=self.workspace_id,
                session_id=session_id,
                operation=operation,
                request_digest=digest,
                result_kind=result_kind,
                result_id=result_id,
            ),
        )

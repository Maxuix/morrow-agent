"""Task-plan start: compile without publishing, then admit onto the unique Scheduler."""

from dataclasses import dataclass, replace

from morrow.application.tasks import TaskService
from morrow.application.workflows import planning_features
from morrow.application.workflows.artifacts import ensure_workflow_payload
from morrow.application.workflows.compiler import WorkflowCompilationError
from morrow.application.workflows.patching import workflow_past_node_ids
from morrow.application.workflows.planning_features import current_task_access, require_node_access
from morrow.application.workflows.queries import node_execution_wire, project_node_execution
from morrow.application.workflows.run_authority import RunAuthority, WorkflowRunAuthority
from morrow.application.workflows.session_ownership import (
    SessionWorkflowOwnership,
    run_origin_session,
)
from morrow.application.workflows.start import (
    WorkflowStartResult,
    require_workflow_agent_admission,
)
from morrow.application.workflows.transitions import available_run_actions, run_can_be_repaired
from morrow.core.application import (
    ApplicationCommandReceipt,
    ApplicationError,
    ApplicationErrorCode,
)
from morrow.core.domain import (
    DurableSession,
    DurableTaskRun,
    TaskRunPurpose,
    TaskRunStatus,
    canonical_json_bytes,
    derived_command_id,
    session_can_start_work,
    sha256_digest,
)
from morrow.core.execution import StaleRowVersionError
from morrow.core.models import ModelRef
from morrow.core.workflows.contracts import (
    ArtifactBinding,
    ContractRef,
    TaskContract,
    workflow_input_artifact_id,
)
from morrow.core.workflows.definitions import (
    WorkflowRevision,
    compiled_content_hash,
    workflow_admission_deadline,
)
from morrow.core.workflows.drafts import WorkflowDraftStatus
from morrow.core.workflows.planning import (
    FrozenNodeSelection,
    PlanDecision,
    StartWorkflowPlanRequest,
    TaskPlanProvenance,
    change_candidate_digest,
    task_plan_execution_digest,
    visible_version_digest,
)
from morrow.core.workflows.runs import NodeRun, WorkflowRun

START_PLAN_OPERATION = "start_workflow_plan"

# The single server-side control contract (D01). Every consumer — the typed
# control service and the GUI composer — reads this projection instead of
# re-deriving its own state machine, so a historical terminal run can never
# shadow an executable repair draft.
CONTROL_INTENTS_BY_STATE = {
    "running": ("progress_question", "pause_run", "revise", "cancel_run", "steer"),
    # Repeating pause on an already paused/draining run is an idempotent
    # acknowledgement of the durable fact, never an error.
    "draining": (
        "progress_question",
        "pause_run",
        "resume_run",
        "revise",
        "cancel_run",
        "steer",
    ),
    "paused": ("progress_question", "pause_run", "resume_run", "revise", "cancel_run"),
    "repair_ready": ("start", "revise", "clarify"),
    "repair_draft": ("revise", "clarify"),
    "terminal": ("repair", "none"),
    "generating": ("progress_question",),
    # A terminal generation left no draft: nothing is in flight, so no
    # generation-scoped intent applies; regeneration rides a fresh task send.
    "generate_failed": ("ordinary_send",),
    "draft": ("start", "revise", "clarify"),
    "none": ("ordinary_send",),
}

CONTROL_STATE_HINTS = {
    "running": "运行中：可暂停、修改后续计划、取消或纠偏。",
    "draining": "正在暂停：后续节点不再准入，进行中的步骤收尾中；可继续恢复。",
    "paused": "已暂停：可继续原运行，或修改尚未开始的后续计划。",
    "repair_ready": "修复计划已就绪：明确开始后创建新的运行；历史取消运行仅供查看。",
    "repair_draft": "修复草稿尚未通过校验：请先修改或重新生成。",
    "terminal": "原运行已结束，无法原地恢复；可生成修复计划作为新的运行。",
    "generating": "计划生成中：可查看进度或取消生成。",
    "generate_failed": "上次计划生成未完成：重新发送任务描述即可重新生成。",
    "draft": "计划已就绪但尚未开始：明确开始后创建运行。",
    "none": "没有待恢复的运行；普通对话请直接发送消息。",
}


@dataclass(frozen=True)
class AdmissionPreview:
    allowed: bool
    digest: str | None
    draft_id: str | None
    draft_version: int | None
    frozen_selections: tuple[FrozenNodeSelection, ...]
    blockers: tuple[str, ...]
    source_hash: str | None
    settings_digest: str | None
    context_digest: str | None
    candidate: object | None = None
    contract: TaskContract | None = None
    binding: object | None = None
    version: object | None = None


class TaskPlanAdmissionService:
    def __init__(self, context):
        self.context = context
        self.journal = context.journal
        self.workspace_id = context.workspace_id
        self.run_authority = WorkflowRunAuthority(
            context.application, self.journal, context.api.artifacts, self.workspace_id
        )
        self.ownership = SessionWorkflowOwnership(context.journal, context.workspace_id)

    @property
    def planning(self):
        return self.context.chat.planning

    def preview(
        self, session_id, *, draft_id=None, draft_version=None, raise_access_conflict=False
    ) -> AdmissionPreview:
        self.planning.require_active_session(session_id)
        binding = (
            self.planning.repo.binding_for_draft(self.workspace_id, session_id, draft_id)
            if draft_id is not None
            else self.planning.repo.binding(self.workspace_id, session_id)
        )
        empty = AdmissionPreview(False, None, None, None, (), ("plan_missing",), None, None, None)
        if binding is None or not binding.current_draft_id:
            return empty
        if self.planning.repo.binding_has_started(self.workspace_id, binding.planning_binding_id):
            return replace(empty, blockers=("plan_already_started",))
        if binding.status != "active":
            return empty
        draft = self.planning.drafts.get(binding.current_draft_id).draft
        version = self.planning.repo.version(self.workspace_id, draft.draft_id, draft.row_version)
        if version is None:
            return empty
        if draft_id is not None and (
            draft.draft_id != draft_id or draft.row_version != draft_version
        ):
            raise ApplicationError(ApplicationErrorCode.STALE, "Plan version changed")
        if draft.status is not WorkflowDraftStatus.VALID:
            return AdmissionPreview(
                False,
                None,
                draft.draft_id,
                draft.row_version,
                (),
                ("invalid_draft",),
                draft.source_hash,
                None,
                None,
                binding=binding,
                version=version,
            )
        try:
            parent = None
            if binding.mode == "initial":
                authority = self._initial_draft_authority(binding, version)
            else:
                parent = self.journal.workflows.get_run(self.workspace_id, binding.parent_run_id)
                if parent is None:
                    raise ApplicationError(ApplicationErrorCode.STALE, "Parent Workflow is missing")
                authority = self.resolve_run_authority(
                    parent, frozen_constraints=binding.context_ref.constraints
                )
            constraints = authority.constraints
            task_access = authority.access_mode
            task_contract = TaskContract.model_validate(
                {
                    **authority.task.model_dump(),
                    "constraints": tuple(
                        dict.fromkeys((*authority.task.constraints, *constraints))
                    ),
                }
            )
            past = (
                workflow_past_node_ids(self.journal, parent)
                if parent is not None and binding.mode == "change"
                else ()
            )
            require_node_access(
                (node for node in version.source.nodes if node.node_id not in past), task_access
            )
            require_workflow_agent_admission(
                self.journal,
                self.workspace_id,
                (n for n in version.source.nodes if n.node_id not in past),
            )
            settings, settings_digest = self.context.chat.settings.resolve_for_planning(session_id)
            live = binding.context_ref.model_copy(
                update={
                    "model": settings.model,
                    "generation": settings.generation,
                    "settings_digest": settings_digest,
                    "constraints": constraints,
                    "task_access_mode": task_access,
                }
            )
            if binding.mode == "change":
                frozen = self._change_selections(version, parent, past, binding)
            else:
                selections = self.planning.resolve_selections(
                    version.source, live, version.node_metadata, session_id
                )
                frozen = self._frozen(version.source, selections)
            publication = self.planning.drafts.management.workflow_publication
            result = publication.validate(
                version.source,
                active_model=live.model,
                node_models={item.node_id: item.resolved_model for item in frozen},
            )
            if result.candidate is None:
                raise WorkflowCompilationError(result.diagnostics)
            candidate = result.candidate
        except ApplicationError as exc:
            if raise_access_conflict and isinstance(exc, planning_features.ReadOnlyNodeConflict):
                raise
            blockers = (exc.code.value,)
        except WorkflowCompilationError as exc:
            blockers = tuple(dict.fromkeys(item.code for item in exc.diagnostics))
        except StaleRowVersionError:
            blockers = ("stale_plan",)
        except ValueError:
            blockers = ("execution_selection_incompatible",)
        else:
            blockers = ()
        if blockers:
            return AdmissionPreview(
                False,
                None,
                draft.draft_id,
                draft.row_version,
                (),
                blockers,
                draft.source_hash,
                None,
                None,
                binding=binding,
                version=version,
            )
        context_digest = sha256_digest(canonical_json_bytes(live.model_dump(mode="json")))
        digest = task_plan_execution_digest(
            source_hash=version.source_hash,
            frozen_selections=frozen,
            settings_digest=settings_digest,
            context_digest=context_digest,
        )
        return AdmissionPreview(
            True,
            digest,
            draft.draft_id,
            draft.row_version,
            frozen,
            (),
            version.source_hash,
            settings_digest,
            context_digest,
            candidate=candidate,
            contract=task_contract,
            binding=binding,
            version=version,
        )

    def start(self, request: StartWorkflowPlanRequest, *, isolated=False, consume=None):
        digest = sha256_digest(canonical_json_bytes(request.model_dump(mode="json")))
        replay = self._replay(self.journal, request.command_id, digest)
        if replay is not None:
            self._ensure_driver(replay.run.workflow_run_id)
            return replay
        if self._generation_in_flight(request.session_id):
            raise ApplicationError(ApplicationErrorCode.BUSY, "Plan generation is in progress")
        prepared = self.preview(
            request.session_id, draft_id=request.draft_id, draft_version=request.draft_version
        )
        if not prepared.allowed:
            code = {
                "execution_selection_incompatible": ApplicationErrorCode.STALE,
                "plan_already_started": ApplicationErrorCode.CONFLICT,
            }.get(prepared.blockers[0] if prepared.blockers else None, ApplicationErrorCode.INVALID)
            raise ApplicationError(code, prepared.blockers[0] if prepared.blockers else "invalid")
        if request.execution_digest != prepared.digest:
            raise ApplicationError(ApplicationErrorCode.STALE, "execution digest changed")
        if request.action_source not in {"button", "chat_command"} or not request.interaction_id:
            raise ApplicationError(ApplicationErrorCode.INVALID, "Start requires a user action")
        artifact_id = workflow_input_artifact_id(request.command_id)
        execution_id = request.session_id
        if isolated:
            key = sha256_digest(canonical_json_bytes([self.workspace_id, request.command_id]))
            execution_id = f"ses_workflow_{key}"
        revision_id = self.context.application.id_source.new_id("wrev")
        decision_id = self.context.application.id_source.new_id("wdec")
        run_id = self.context.application.id_source.new_id("wrun")

        def work(txn):
            replayed = self._replay(txn, request.command_id, digest)
            if replayed is not None:
                return replayed
            if self._generation_in_flight(request.session_id):
                raise ApplicationError(ApplicationErrorCode.BUSY, "Plan generation is in progress")
            current = self.preview(
                request.session_id, draft_id=request.draft_id, draft_version=request.draft_version
            )
            if "plan_already_started" in current.blockers:
                raise ApplicationError(ApplicationErrorCode.CONFLICT, "plan_already_started")
            if (
                not current.allowed
                or current.digest != request.execution_digest
                or current.draft_id != request.draft_id
                or current.draft_version != request.draft_version
            ):
                raise ApplicationError(ApplicationErrorCode.STALE, "execution digest changed")
            if current.binding.mode == "change":
                raise ApplicationError(
                    ApplicationErrorCode.INVALID, "Apply change instead of starting it"
                )
            repairing = current.binding.mode == "repair"
            if repairing and txn.workflows.has_active_repair(
                self.workspace_id, current.binding.parent_run_id
            ):
                raise ApplicationError(ApplicationErrorCode.CONFLICT, "Repair is already active")
            if isolated:
                if any(node.conversation_scope != "isolated" for node in current.candidate.nodes):
                    raise ApplicationError(
                        ApplicationErrorCode.INVALID, "Draft needs isolated node execution"
                    )
                stamp = txn.now()
                root = DurableTaskRun(
                    workspace_id=self.workspace_id,
                    session_id=execution_id,
                    task_run_id=f"task_workflow_{key}",
                    created_at=stamp,
                    updated_at=stamp,
                )
                txn.create_session(
                    DurableSession(
                        workspace_id=self.workspace_id,
                        session_id=execution_id,
                        created_at=stamp,
                        updated_at=stamp,
                    ),
                    task=root,
                )
            else:
                root = self._select_root(request, new=repairing)
            session = txn.get_session(self.workspace_id, execution_id)
            bound = txn.get_task_run(self.workspace_id, root.task_run_id)
            if (
                session is None
                or not session_can_start_work(session.lifecycle, session.health)
                or bound is None
                or bound.session_id != execution_id
                or bound.purpose is not TaskRunPurpose.USER
                or bound.status is not TaskRunStatus.OPEN
                or bound.row_version != root.row_version
                or self._root_used(txn, bound.task_run_id)
                or txn.workflows.active_for_root(self.workspace_id, bound.task_run_id)
                or txn.has_open_turn_submission(self.workspace_id, execution_id)
                or txn.has_nonterminal_agent_run(self.workspace_id, execution_id)
            ):
                raise ApplicationError(
                    ApplicationErrorCode.CONFLICT, "Session or root task cannot start this plan"
                )
            require_workflow_agent_admission(txn, self.workspace_id, current.candidate.nodes)
            ensure_workflow_payload(
                self.context.api.artifacts,
                current.contract,
                session_id=execution_id,
                task_run_id=bound.task_run_id,
                artifact_id=artifact_id,
            )
            started_at = txn.now()
            revision = WorkflowRevision(
                **current.candidate.model_dump(),
                workflow_revision_id=revision_id,
                workspace_id=self.workspace_id,
                revision=-1,
                content_hash=compiled_content_hash(current.candidate),
                source_revision=0,
                source_hash=current.source_hash,
                created_by=request.command_id,
                created_at=started_at,
            )
            decision = PlanDecision(
                plan_decision_id=decision_id,
                workspace_id=self.workspace_id,
                session_id=request.session_id,
                command_id=request.command_id,
                decision="start",
                action_source=request.action_source,
                interaction_id=request.interaction_id,
                draft_id=request.draft_id,
                draft_version=request.draft_version,
                visible_version_binding=visible_version_digest(
                    request.draft_id, request.draft_version
                ),
                execution_digest=request.execution_digest,
                result_id=run_id,
                created_at=started_at,
            )
            provenance = TaskPlanProvenance(
                workspace_id=self.workspace_id,
                workflow_revision_id=revision_id,
                origin="repair" if repairing else "initial",
                planning_binding_id=current.binding.planning_binding_id,
                draft_id=request.draft_id,
                draft_version=request.draft_version,
                plan_decision_id=decision_id,
                planning_operation_ids=txn.workflows.planning.operation_ids(
                    self.workspace_id, current.binding.planning_binding_id
                ),
                root_task_run_id=bound.task_run_id,
                context_digest=current.context_digest,
                settings_digest=current.settings_digest,
                frozen_selections=current.frozen_selections,
                repair_of_run_id=current.binding.parent_run_id if repairing else None,
                repair_of_revision_id=current.binding.parent_revision_id if repairing else None,
                created_at=started_at,
                command_id=request.command_id,
            )
            txn.workflows.planning.save_decision(decision)
            txn.workflows.store_detached_revision(
                revision,
                provenance=provenance,
                execution_session_id=execution_id if isolated else None,
            )
            if repairing or isolated:
                # Shared-root plans remain visible for legacy review and change.
                # Their durable Start provenance marks the binding as consumed.
                txn.workflows.planning.save_binding(
                    current.binding.model_copy(
                        update={
                            "status": "closed",
                            "row_version": current.binding.row_version + 1,
                            "updated_at": started_at,
                        }
                    ),
                    expected=current.binding.row_version,
                )
            run = WorkflowRun(
                workflow_run_id=run_id,
                workspace_id=self.workspace_id,
                workflow_revision_id=revision_id,
                launch_position=None if isolated else session.conversation_position + 1,
                root_task_run_id=bound.task_run_id,
                budget_snapshot=revision.budget,
                started_at=started_at,
                admission_deadline_at=(
                    workflow_admission_deadline(
                        started_at, revision.budget.admission_timeout_seconds
                    )
                ),
                input_artifacts=(
                    ArtifactBinding(
                        name="task",
                        artifact_id=artifact_id,
                        contract=ContractRef(kind="TaskContract"),
                    ),
                ),
                lineage_budget_root_run_id=run_id,
                origin_session_id=request.session_id if isolated else None,
                origin_command_id=request.command_id if isolated else None,
            )
            nodes = tuple(
                NodeRun(
                    node_run_id=self.context.application.id_source.new_id("nrun"),
                    workspace_id=self.workspace_id,
                    workflow_run_id=run.workflow_run_id,
                    node_id=node.node_id,
                )
                for node in revision.nodes
            )
            txn.workflows.create_run(run, nodes)
            receipt = txn.put_application_command_receipt_in_txn(
                self.workspace_id,
                ApplicationCommandReceipt(
                    command_id=request.command_id,
                    workspace_id=self.workspace_id,
                    session_id=request.session_id,
                    operation=START_PLAN_OPERATION,
                    request_digest=digest,
                    result_kind="workflow_run",
                    result_id=run.workflow_run_id,
                    created_at=started_at,
                ),
            )
            txn.workflows.planning.event(
                self.workspace_id,
                request.session_id,
                {
                    "decision": "start",
                    "run_id": run.workflow_run_id,
                    "draft_version": request.draft_version,
                    "status": run.status.value,
                },
            )
            if consume is not None:
                return consume(txn, run)
            return WorkflowStartResult(run, receipt, False)

        started = self.context.api.artifacts.transact_workflow_publication((artifact_id,), work)
        if not isolated:
            self._ensure_driver(started.run.workflow_run_id)
        return started

    def _generation_in_flight(self, session_id) -> bool:
        return bool(self.planning.repo.active_operations(self.workspace_id, session_id))

    def queue_control(self, session_id):
        interactions = getattr(self.context.chat, "interactions", None)
        records = getattr(interactions, "records", None)
        return (records or self.journal.interactions).control(session_id)

    def summary(self, session_id, *, queue=None):
        """Current control facts and a cheap invalidation key for the review view."""
        session = self.context.chat.require_session(session_id)
        repo = self.planning.repo
        ws = self.workspace_id
        bindings = repo.active_bindings(ws, session_id)
        active = repo.active_operations(ws, session_id)
        operations, _ = repo.operation_page(ws, session_id, limit=1)
        latest = operations[0] if operations else None
        binding = bindings[0] if len(bindings) == 1 else None
        run = self._planning_view_run(session_id, binding)
        workflows = self.journal.workflows
        root = self.journal.get_task_run(ws, run.root_task_run_id) if run else None
        pause = (
            workflows.execution_pause.latest_pause_point(
                ws, owner="workflow_run", owner_id=run.workflow_run_id
            )
            if run
            else None
        )
        queue = self.queue_control(session_id) if queue is None else queue
        try:
            _, settings = self.context.chat.settings.resolve_for_planning(session_id)
        except ApplicationError:
            settings = None
        target = binding.context_ref.task_contract if binding is not None else None
        revision = sha256_digest(
            canonical_json_bytes(
                {
                    "session": (session.lifecycle, session.health),
                    "settings": settings,
                    "catalog": self.context.application.global_store.load().revision,
                    "constraints": planning_features.workspace_task_constraints(
                        self.context.application, ws
                    ),
                    "bindings": [(b.planning_binding_id, b.row_version) for b in bindings],
                    "operations": repo.event_head(ws, session_id),
                    "queue": (bool(queue["paused"]), int(queue["revision"])),
                    "run": (
                        run.workflow_run_id,
                        run.row_version,
                        workflows.node_revision_sum(ws, run.workflow_run_id),
                    )
                    if run
                    else None,
                    "pause": pause.row_version if pause else None,
                    "root": root.row_version if root else None,
                }
            )
        )
        return {
            "revision": revision,
            "objective": target.objective if target else None,
            "binding_id": binding.planning_binding_id if binding else None,
            "draft_id": binding.current_draft_id if binding else None,
            "generation_id": active[0].planning_operation_id if active else None,
            "latest_operation": {
                "planning_operation_id": latest.planning_operation_id,
                "status": latest.status,
                "result_draft_id": latest.result_draft_id,
                "result_draft_version": latest.result_draft_version,
            }
            if latest
            else None,
            "run_id": run.workflow_run_id if run else None,
            "run_status": run.status.value if run else None,
            "run_actions": available_run_actions(self.journal, run) if run else (),
        }

    def view(self, session_id, *, include_history=True, include_usage=True):
        ownership = self.ownership.resolve(session_id)
        if ownership["role"] == "node":
            return self._node_execution_view(session_id, ownership)
        base = self.planning.view(
            session_id, include_history=include_history, include_usage=include_usage
        )
        preview = self.preview(session_id)
        if base["draft_options"]:
            preview = replace(preview, blockers=("select_plan",))
        actions = list(base["allowed_actions"])
        binding = base.get("binding")
        run = self._planning_view_run(session_id, binding)
        binding_started = binding is not None and self.planning.repo.binding_has_started(
            self.workspace_id, binding.planning_binding_id
        )
        planning_new_run = (
            binding is not None
            and binding.mode == "initial"
            and binding.status == "active"
            and not binding_started
        )
        generation = base["generation"]
        if generation is not None:
            preview = replace(
                preview, allowed=False, blockers=(*preview.blockers, "generation_in_flight")
            )
        if (
            preview.allowed
            and not binding_started
            and getattr(binding, "mode", None) in {"initial", "repair"}
            and (run is None or run.status.terminal)
        ):
            actions.append("start")
        if run is not None and not planning_new_run and run_can_be_repaired(run):
            actions.append("repair")
        if run is not None and not run.status.terminal:
            actions.extend(available_run_actions(self.journal, run))
            if not run.pending_terminal_intent:
                actions.append("change")
            if (
                base.get("binding") is not None
                and getattr(base["binding"], "mode", None) == "change"
            ):
                actions.extend(("save_candidate", "reject_change"))
                if preview.allowed and not run.pending_terminal_intent:
                    actions.append("accept_change")
        projection = None
        if run is not None:
            projection = self.run_projection(run)
        candidate = self.candidate_projection(base.get("binding"), run)
        allowed_actions = tuple(dict.fromkeys(actions))
        return {
            **base,
            "execution": {
                "binding_started": binding_started,
                "allowed": preview.allowed,
                "digest": preview.digest,
                "draft_id": preview.draft_id,
                "draft_version": preview.draft_version,
                "blockers": list(preview.blockers),
                "frozen_selections": [
                    item.model_dump(mode="json") for item in preview.frozen_selections
                ],
            },
            "run": projection,
            "candidate": candidate,
            "allowed_actions": allowed_actions,
            "control": self.control_projection(
                session_id,
                run=run,
                binding=binding,
                preview=preview,
                generation=generation,
                planning_new_run=planning_new_run,
                allowed_actions=allowed_actions,
            ),
            "ownership": ownership,
            "plan": None,
        }

    def control_projection(
        self, session_id, *, run, binding, preview, generation, planning_new_run, allowed_actions
    ) -> dict:
        """One state/allowed-intent projection for every control surface (D01)."""

        status = run.status.value if run is not None else None
        mode = getattr(binding, "mode", None)
        repair_ready = bool(preview.allowed and mode == "repair" and preview.draft_id)
        if run is not None and not run.status.terminal:
            if status == "paused":
                state = "paused"
            elif run.pause_requested or status == "draining":
                state = "draining"
            else:
                state = "running"
        elif run is not None and not planning_new_run:
            if repair_ready:
                state = "repair_ready"
            elif (
                mode == "repair"
                and binding is not None
                and binding.status == "active"
                and binding.current_draft_id
            ):
                state = "repair_draft"
            else:
                state = "terminal"
        elif binding is None or binding.status != "active":
            state = "none"
        elif generation is not None:
            state = "generating"
        elif binding.current_draft_id is None:
            # "generating" must mean a generation is actually open (queued or
            # running): a terminal operation without a draft never produced
            # one, and projecting it as in-flight blocks retry forever (D10).
            latest = self.planning.repo.latest_operation_for_binding(
                self.workspace_id, session_id, binding.planning_binding_id
            )
            state = (
                "generate_failed"
                if latest is not None and latest.status in {"failed", "cancelled", "expired"}
                else "generating"
            )
        else:
            state = "draft"
        intents = tuple(
            intent
            for intent in CONTROL_INTENTS_BY_STATE[state]
            if intent not in {"start", "repair"} or intent in allowed_actions
        )
        if run is not None and not run.status.terminal:
            actions = available_run_actions(self.journal, run)
            intents = tuple(
                intent
                for intent in intents
                if intent not in {"pause_run", "resume_run", "cancel_run"}
                or intent.removesuffix("_run") in actions
            )
        return {
            "state": state,
            "allowed_intents": intents,
            "hint": "原运行已结束。"
            if state == "terminal" and "repair" not in intents
            else CONTROL_STATE_HINTS[state],
            "resume_available": "resume_run" in intents,
            "cancel_available": "cancel_run" in intents,
            "start_available": "start" in intents,
            "repair_available": "repair" in intents,
            "target": {
                "workflow_run_id": run.workflow_run_id if run is not None else None,
                "run_status": status,
                "run_row_version": run.row_version if run is not None else None,
                "pause_requested": run.pause_requested if run is not None else False,
                "planning_operation_id": generation["planning_operation_id"]
                if generation
                else None,
                "binding_id": binding.planning_binding_id if binding is not None else None,
                "binding_mode": mode,
                "draft_id": preview.draft_id,
                "draft_version": preview.draft_version,
                "execution_digest": preview.digest,
            },
            "allowed_actions": tuple(allowed_actions),
        }

    def _node_execution_view(self, session_id, ownership):
        """Read-only execution view for an isolated node conversation.

        The panel shows the owning run's DAG and the frozen plan version the
        run was admitted with — never the root session's current draft, which
        may have been regenerated after this node executed. Control actions
        stay bound to the root run identity (run-level endpoints), so this
        view exposes none.
        """
        run = (
            self.journal.workflows.get_run(self.workspace_id, ownership["workflow_run_id"])
            if ownership["workflow_run_id"] is not None
            else None
        )
        plan = dict(ownership["plan"]) if ownership["plan"] else None
        if plan is not None:
            plan["source"] = None
            plan["node_metadata"] = {}
            if plan.get("draft_id") is not None and plan.get("draft_version") is not None:
                version = self.planning.repo.version(
                    self.workspace_id, plan["draft_id"], plan["draft_version"]
                )
                if version is None:
                    ownership["issues"].append("frozen_draft_missing")
                else:
                    plan["source"] = version.source
                    plan["node_metadata"] = version.node_metadata
        return {
            "binding": None,
            "draft": None,
            "version": None,
            "operations": (),
            "execution": {
                "allowed": False,
                "digest": None,
                "draft_id": None,
                "draft_version": None,
                "blockers": ["execution_node_session"],
                "frozen_selections": [],
            },
            "run": self.run_projection(run) if run is not None else None,
            "candidate": None,
            "allowed_actions": (),
            "control": {
                "state": "none",
                "allowed_intents": (),
                "hint": "工作流执行详情：控制操作请在主对话中完成。",
                "resume_available": False,
                "cancel_available": False,
                "start_available": False,
                "repair_available": False,
                "target": {
                    "workflow_run_id": ownership["workflow_run_id"],
                    "run_status": run.status.value if run is not None else None,
                    "run_row_version": run.row_version if run is not None else None,
                    "pause_requested": run.pause_requested if run is not None else False,
                    "planning_operation_id": None,
                    "binding_id": None,
                    "binding_mode": None,
                    "draft_id": None,
                    "draft_version": None,
                    "execution_digest": None,
                },
                "allowed_actions": (),
            },
            "ownership": ownership,
            "plan": plan,
        }

    def run_projection(self, run):
        nodes = self.journal.workflows.list_nodes(self.workspace_id, run.workflow_run_id)
        pause_point = self.journal.workflows.execution_pause.latest_pause_point(
            self.workspace_id, owner="workflow_run", owner_id=run.workflow_run_id
        )
        execution = {
            item.node_id
            for item in self.journal.workflows.list_execution_nodes(
                self.workspace_id, run.workflow_run_id
            )
        }
        inherited = tuple(
            node.node_id for node in nodes if execution and node.node_id not in execution
        )
        origin = self.journal.workflows.get_task_plan_provenance(
            self.workspace_id, run.workflow_revision_id
        )
        latest = (
            self.journal.workflow_task_outcome(
                self.workspace_id, run.root_task_run_id, run.workflow_run_id
            )
            if run.status.terminal
            else None
        )
        segments_by_node = self.journal.workflows.segments_for_run(
            self.workspace_id, run.workflow_run_id
        )
        node_agent_run_ids = {}
        for node in nodes:
            seg_runs = tuple(
                dict.fromkeys(
                    seg.agent_run_id
                    for seg in segments_by_node.get(node.node_run_id, ())
                    if seg.agent_run_id is not None
                )
            )
            node_agent_run_ids[node.node_run_id] = (
                seg_runs
                if seg_runs
                else ((node.agent_run_id,) if node.agent_run_id is not None else ())
            )
        approval_runs = self.journal.awaiting_approval_runs(
            self.workspace_id,
            {
                agent_run_id
                for node in nodes
                if node.status.value == "running"
                for agent_run_id in node_agent_run_ids[node.node_run_id]
            },
        )
        return {
            "workflow_run_id": run.workflow_run_id,
            "status": run.status.value,
            "result_status": run.result_status,
            "pause_requested": run.pause_requested,
            "row_version": run.row_version,
            "workflow_revision_id": run.workflow_revision_id,
            "lineage_root_run_id": run.effective_lineage_budget_root_run_id,
            "origin": origin.origin if origin else None,
            "inherited_node_ids": inherited,
            "active_node_ids": tuple(
                n.node_id for n in nodes if n.status.value in {"running", "blocked"}
            ),
            "nodes": tuple(
                {
                    "node_id": n.node_id,
                    "status": n.status.value,
                    "inherited": n.node_id in inherited,
                    "approval_pending": n.status.value == "running"
                    and any(
                        agent_run_id in approval_runs
                        for agent_run_id in node_agent_run_ids[n.node_run_id]
                    ),
                    "execution": node_execution_wire(
                        project_node_execution(
                            run=run,
                            node=n,
                            segments=(segments_by_node[n.node_run_id][-1],)
                            if segments_by_node.get(n.node_run_id)
                            else (),
                            pause_point=pause_point,
                        )
                    ),
                }
                for n in nodes
            ),
            "agent_generation_request_count": self.journal.count_workflow_agent_requests(
                self.workspace_id, run.workflow_run_id
            ),
            "lineage_agent_generation_request_count": self.journal.count_lineage_agent_requests(
                self.workspace_id, run.effective_lineage_budget_root_run_id
            ),
            "outcome": {
                "summary": latest.summary,
                "task_status": latest.task_status.value,
                "completion_basis": latest.completion_basis,
            }
            if latest
            else None,
        }

    def merged_constraints(self, frozen):
        return self.run_authority.merged_constraints(frozen)

    def _initial_draft_authority(self, binding, version):
        ref = binding.context_ref
        constraints = self.merged_constraints(ref.constraints)
        task = ref.task_contract or TaskContract(
            objective=version.source.name, constraints=ref.constraints
        )
        access = current_task_access(
            self.context, task, constraints=constraints, frozen_access=ref.task_access_mode
        )
        if version.write_access_confirmed:
            planning_features.require_confirmable_write_access(
                self.context, task, constraints=constraints
            )
            access = "write"
        return RunAuthority(task, constraints, access)

    def draft_access_mode(self, binding, draft):
        if binding.mode == "initial":
            version = self.planning.repo.version(
                self.workspace_id, draft.draft_id, draft.row_version
            )
            if version is not None:
                try:
                    return self._initial_draft_authority(binding, version).access_mode
                except ApplicationError:
                    return "read"
        else:
            run = self.journal.workflows.get_run(self.workspace_id, binding.parent_run_id)
            if run is not None:
                try:
                    return self.change_task_access(run, binding.context_ref.constraints)
                except ApplicationError:
                    return "read"
            return "read"
        return binding.context_ref.task_access_mode

    def check_change_access(self, binding, run, source):
        past = workflow_past_node_ids(self.journal, run)
        future = tuple(
            node
            for node in source.nodes
            if node.node_id not in past and node.access_mode == "write"
        )
        if future:
            access = self.change_task_access(run, binding.context_ref.constraints)
            require_node_access(future, access, code=ApplicationErrorCode.STALE)

    def change_task_access(self, run, frozen_constraints=()):
        return self.resolve_run_authority(run, frozen_constraints=frozen_constraints).access_mode

    def resolve_run_authority(self, run, *, frozen_constraints=()) -> RunAuthority:
        return self.run_authority.resolve(run, frozen_constraints=frozen_constraints)

    def candidate_projection(self, binding, run):
        if (
            binding is None
            or run is None
            or getattr(binding, "mode", None) not in {"change", "repair"}
            or not binding.parent_run_id
        ):
            return None
        draft = (
            self.planning.drafts.get(binding.current_draft_id) if binding.current_draft_id else None
        )
        past = (
            tuple(sorted(workflow_past_node_ids(self.journal, run)))
            if getattr(binding, "mode", None) == "change"
            else ()
        )
        source_hash = draft.draft.source_hash if draft else None
        revision = self.journal.workflows.get_revision(self.workspace_id, run.workflow_revision_id)
        version = (
            self.planning.repo.version(
                self.workspace_id, draft.draft.draft_id, draft.draft.row_version
            )
            if draft is not None
            else None
        )
        node_models = (
            {
                node_id: ModelRef.model_validate(selection["model"])
                for node_id, selection in version.execution_selections.items()
                if node_id not in past and selection.get("model") is not None
            }
            if version is not None
            else {}
        )
        if revision is not None:
            node_models.update(
                (node.node_id, node.resolved_model_ref)
                for node in revision.nodes
                if node.node_id in past
                and draft is not None
                and any(item.node_id == node.node_id for item in draft.draft.source.nodes)
            )
        digest = (
            change_candidate_digest(
                source_hash=source_hash,
                past_node_ids=past,
                parent_revision_id=run.workflow_revision_id,
                parent_row_version=run.row_version,
                node_models=node_models,
                draft_version=draft.draft.row_version,
                execution_selections=version.execution_selections if version else {},
            )
            if source_hash
            else None
        )
        parent_ids = {node.node_id for node in revision.nodes} if revision is not None else set()
        draft_ids = (
            {node.node_id for node in draft.draft.source.nodes} if draft is not None else set()
        )
        changed = []
        added_edges = removed_edges = ()
        if draft is not None and revision is not None:
            from morrow.application.workflows.replan import revision_source

            current = draft.draft.source
            baseline = revision_source(revision)
            prior = {node.node_id: node for node in baseline.nodes}
            baseline_models = {node.node_id: node.resolved_model_ref for node in revision.nodes}
            changed = [
                node.node_id
                for node in current.nodes
                if node.node_id in prior
                and node.node_id not in past
                and (
                    node != prior[node.node_id]
                    or (
                        node.node_id in node_models
                        and node_models[node.node_id] != baseline_models[node.node_id]
                    )
                )
            ]
            if version is not None:
                from morrow.application.workflows.frozen_selections import revision_selections

                previous = {
                    item.node_id: item for item in revision_selections(self.journal, revision)
                }
                for key, row in version.execution_selections.items():
                    if key in past or key not in prior or key in changed:
                        continue
                    old = previous.get(key)
                    if row.get("generation") != (old.resolved_generation if old else None) or (
                        old and row.get("generation_source") != old.generation_source
                    ):
                        changed.append(key)
            before = {(edge.from_node_id, edge.to_node_id) for edge in baseline.edges}
            after = {(edge.from_node_id, edge.to_node_id) for edge in current.edges}
            added_edges, removed_edges = (
                tuple(sorted(after - before)),
                tuple(sorted(before - after)),
            )
        events = self.planning.repo.events(self.workspace_id, binding.session_id)
        replan = next(
            (
                item
                for item in reversed(events)
                if item.get("replan") and item.get("parent_run_id") == binding.parent_run_id
            ),
            None,
        )
        reason = None
        if replan is not None:
            if replan.get("review_blocking"):
                reason = "审查发现阻断问题，建议增加修复步骤和新的审查"
            elif replan.get("conflicting_signals"):
                reason = "多个调整信号存在矛盾，请核对待生效的差异"
            else:
                reason = "节点发现新证据，建议调整尚未开始的工作"
        handoff_wait = None
        if run.status.value != "paused" or not run.pause_requested:
            handoff_wait = "draining"
        elif any(
            node.status.value in {"running", "blocked"}
            for node in self.journal.workflows.list_nodes(self.workspace_id, run.workflow_run_id)
        ):
            handoff_wait = "suspended_node"
        return {
            "parent_run_id": binding.parent_run_id,
            "base_revision_id": binding.parent_revision_id,
            "expected_parent_row_version": run.row_version,
            "past_node_ids": past,
            "added_node_ids": tuple(sorted(draft_ids - parent_ids)),
            "removed_node_ids": tuple(sorted(parent_ids - draft_ids)),
            "changed_node_ids": tuple(changed),
            "added_edges": added_edges,
            "removed_edges": removed_edges,
            "origin": "replan" if replan is not None else "user",
            "reason": reason,
            "review_blocking": bool(replan and replan.get("review_blocking")),
            "source_hash": source_hash,
            "settings_digest": binding.context_ref.settings_digest,
            "stable": handoff_wait is None,
            "handoff_wait": handoff_wait,
            "digest": digest,
            "node_models": node_models,
        }

    def _change_selections(self, version, parent, past, binding):
        """Validate the exact reviewed version. Preference edits do not rewrite it."""
        revision = self.journal.workflows.get_revision(
            self.workspace_id, parent.workflow_revision_id
        )
        if revision is None:
            raise ValueError("parent revision missing")
        original = {n.node_id: n for n in revision.nodes}
        from morrow.application.workflows.frozen_selections import revision_selections

        history = {item.node_id: item for item in revision_selections(self.journal, revision)}
        rows = version.execution_selections
        if any(not rows.get(node.node_id, {}).get("model") for node in version.source.nodes):
            raise ValueError("incomplete change selections")
        result = []
        for item in self._frozen(version.source, rows):
            if item.node_id in past:
                prior = original[item.node_id]
                result.append(
                    history.get(item.node_id)
                    or item.model_copy(
                        update={
                            "resolved_model": prior.resolved_model_ref,
                            "resolved_generation": None,
                            "generation_source": "adapter_default",
                        }
                    )
                )
                continue
            model = item.resolved_model
            if not self.planning.drafts.model_available(model):
                raise ValueError("model unavailable")
            caps = self.planning.workspace.capabilities(model)
            if item.resolved_generation and item.resolved_generation not in caps.reasoning_efforts:
                raise ValueError("unsupported effort")
            self.context.chat.attachments.validate(
                binding.session_id,
                binding.context_ref.attachments,
                image_supported="image" in caps.input_types,
            )
            result.append(item)
        return tuple(result)

    def _frozen(self, source, selections):
        items = []
        for node in source.nodes:
            row = selections[node.node_id]
            items.append(
                FrozenNodeSelection(
                    node_id=node.node_id,
                    version_id=node.agent_definition_ref.version_id,
                    content_hash=node.agent_definition_ref.content_hash,
                    resolved_model=ModelRef.model_validate(row["model"]),
                    resolved_generation=row["generation"],
                    model_source=row["model_source"],
                    generation_source=row["generation_source"],
                )
            )
        return tuple(items)

    def _replay(self, reader, command_id, digest):
        receipt = reader.get_application_command_receipt(self.workspace_id, command_id)
        if receipt is None:
            return None
        if receipt.operation != START_PLAN_OPERATION or receipt.request_digest != digest:
            raise ApplicationError(
                ApplicationErrorCode.CONFLICT,
                "start command ID was reused with a different request",
            )
        run = reader.workflows.get_run(self.workspace_id, receipt.result_id or "")
        if run is None:
            raise ApplicationError(
                ApplicationErrorCode.NEEDS_RECOVERY, "task-plan start result is missing"
            )
        return WorkflowStartResult(run, receipt, True)

    def _select_root(self, request, *, new=False):
        session = self.journal.get_session(self.workspace_id, request.session_id)
        if session is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Session is missing")
        if request.root_task_run_id and not new:
            root = self.journal.get_task_run(self.workspace_id, request.root_task_run_id)
            if (
                root is None
                or root.session_id != request.session_id
                or root.purpose is not TaskRunPurpose.USER
                or root.status is not TaskRunStatus.OPEN
                or self._root_used(self.journal, root.task_run_id)
            ):
                raise ApplicationError(
                    ApplicationErrorCode.CONFLICT, "root TaskRun is not an empty user task"
                )
            if (
                request.expected_root_row_version is not None
                and root.row_version != request.expected_root_row_version
            ):
                raise ApplicationError(
                    ApplicationErrorCode.STALE, "root TaskRun row version is stale"
                )
            return root
        current = (
            self.journal.get_task_run(self.workspace_id, session.current_task_run_id)
            if session.current_task_run_id
            else None
        )
        if current is not None and self.journal.workflows.active_for_root(
            self.workspace_id, current.task_run_id
        ):
            raise ApplicationError(ApplicationErrorCode.CONFLICT, "Root task is owned by Workflow")
        if (
            not new
            and current is not None
            and current.purpose is TaskRunPurpose.USER
            and current.status is TaskRunStatus.OPEN
            and not self._root_used(self.journal, current.task_run_id)
        ):
            return current
        command_id = derived_command_id(request.command_id, "root")
        return (
            TaskService(
                journal=self.journal,
                workspace_id=self.workspace_id,
                id_source=self.context.application.id_source,
            )
            .new_task(request.session_id, command_id=command_id)
            .task
        )

    def _root_used(self, reader, task_run_id):
        return (
            reader._backend.read_one(
                "SELECT 1 FROM workflow_runs WHERE workspace_id=? AND root_task_run_id=?",
                (self.workspace_id, task_run_id),
            )
            is not None
        )

    def require_owned_target(self, session_id, run: WorkflowRun) -> None:
        self.context.chat.require_session(session_id)
        root = self.journal.get_task_run(self.workspace_id, run.root_task_run_id)
        if root is None or run_origin_session(run, root.session_id) != session_id:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Workflow run is missing")

    def run_for_receipt(self, session_id, run_id, requested_run_id) -> WorkflowRun:
        run = self.journal.workflows.get_run(self.workspace_id, run_id or "")
        if run is None:
            raise ApplicationError(
                ApplicationErrorCode.NEEDS_RECOVERY, "Workflow receipt target is missing"
            )
        self.require_owned_target(session_id, run)
        if requested_run_id != run_id:
            raise ApplicationError(
                ApplicationErrorCode.CONFLICT, "command ID was reused with a different target"
            )
        return run

    def require_current_target(self, session_id, run: WorkflowRun) -> None:
        self.require_owned_target(session_id, run)
        self.planning.require_active_session(session_id)
        current = self._current_run(session_id)
        if current is None or current.workflow_run_id != run.workflow_run_id:
            raise ApplicationError(
                ApplicationErrorCode.STALE, "Workflow run target changed; refresh and retry"
            )
        if run.status.terminal:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "a terminal Workflow cannot be controlled; generate a repair plan instead",
            )

    def _current_run(self, session_id):
        identity = self.planning.repo.current_run_id(self.workspace_id, session_id)
        if identity is not None:
            return self.journal.workflows.get_run(self.workspace_id, identity)
        # Direct runs resolve from the active Session root.
        active = self.journal.workflows.active_runs_for_root_session(self.workspace_id, session_id)
        if len(active) == 1:
            return active[0]
        if not active:
            # Published chat launches carry durable origin ownership and have no draft decision.
            runs = self.journal.workflows.list_runs(
                self.workspace_id, session_id=session_id, newest_first=True, limit=1
            )
            if runs and runs[0].origin_session_id == session_id and run_can_be_repaired(runs[0]):
                return runs[0]
        return None

    def repair_fallback(self, session_id, run):
        if run is None or (run.status.terminal and not run_can_be_repaired(run)):
            return (
                self.journal.workflows.latest_origin_repair_run(
                    self.workspace_id, session_id, after_run_id=run.workflow_run_id if run else None
                )
                or run
            )
        return run

    def _planning_view_run(self, session_id, binding):
        run = self._current_run(session_id)
        if binding is None or (
            binding.mode == "initial"
            and self.planning.repo.binding_has_started(
                self.workspace_id, binding.planning_binding_id
            )
        ):
            return self.repair_fallback(session_id, run)
        if binding.mode == "repair" and (run is None or run.status.terminal):
            return self.journal.workflows.get_run(self.workspace_id, binding.parent_run_id) or run
        return run

    def _ensure_driver(self, workflow_run_id):
        runtime = getattr(self.context, "runtime", None)
        supervisor = getattr(self.context, "supervisor", None)
        if runtime is None or supervisor is None:
            raise ApplicationError(ApplicationErrorCode.UNAVAILABLE, "Workflow runtime is missing")
        self.journal.after_commit(lambda: self.context.workflow_drivers.reconcile(workflow_run_id))

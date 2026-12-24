"""Versioned candidates submitted by the main chat Agent."""

from morrow.application.workflows import planning_features
from morrow.application.workflows.patching import workflow_past_node_ids
from morrow.application.workflows.plan_spec import enforce_review, normalize, pin_past
from morrow.application.workflows.replan import revision_source
from morrow.application.workflows.session_ownership import SessionWorkflowOwnership
from morrow.core.application import (
    ApplicationCommandReceipt,
    ApplicationError,
    ApplicationErrorCode,
)
from morrow.core.domain import canonical_json_bytes, sha256_digest
from morrow.core.workflows.drafts import WorkflowDraft, WorkflowDraftStatus
from morrow.core.workflows.planning import PlanningBinding, PlanningContextRef
from morrow.core.workflows.runs import WorkflowStatus


class StructuredPlans:
    def __init__(self, operations):
        self.operations = operations
        self.context = operations.context
        self.journal = operations.journal
        self.workspace_id = operations.workspace_id
        self.planning = self.context.chat.planning
        self.repo = self.planning.repo

    def find(self, session_id, draft_id):
        binding = self.repo.binding_for_draft(self.workspace_id, session_id, draft_id)
        draft = self.journal.workflows.get_draft(self.workspace_id, draft_id)
        if binding is None or draft is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Workflow candidate is missing")
        return binding, draft

    def require_parent(self, session_id, parent_id, expected, mode):
        owner = SessionWorkflowOwnership(self.journal, self.workspace_id).for_run(parent_id)
        run = owner["run"]
        if owner["origin_session_id"] != session_id:
            raise ApplicationError(
                ApplicationErrorCode.NOT_FOUND, "Workflow candidate parent is missing"
            )
        if run.row_version != expected:
            raise ApplicationError(ApplicationErrorCode.STALE, "Workflow candidate parent changed")
        if mode == "change" and run.status is not WorkflowStatus.PAUSED:
            raise ApplicationError(
                ApplicationErrorCode.CONFLICT,
                "Pause the selected run explicitly before proposing changes to future nodes",
            )
        if mode == "repair" and not (
            run.status in {WorkflowStatus.FAILED, WorkflowStatus.CANCELLED}
            or (run.status is WorkflowStatus.COMPLETED and run.result_status == "needs_revision")
        ):
            raise ApplicationError(ApplicationErrorCode.INVALID, "Workflow run is not repairable")
        return run

    def _active_drafts(self, session_id):
        for binding in self.repo.active_bindings(self.workspace_id, session_id, limit=8):
            if binding.current_draft_id is None:
                continue
            draft = self.journal.workflows.get_draft(self.workspace_id, binding.current_draft_id)
            if draft is not None:
                yield binding, draft

    def index(self, session_id):
        return [
            {
                "id": draft.draft_id,
                "kind": "draft",
                "status": draft.status.value,
                "version": draft.row_version,
            }
            for _, draft in self._active_drafts(session_id)
        ]

    def summaries(self, session_id):
        return [
            {
                "draft_id": draft.draft_id,
                "version": draft.row_version,
                "mode": binding.mode,
                "parent_run_id": binding.parent_run_id,
                "status": draft.status.value,
                "binding_status": binding.status,
                "summary": {"name": draft.source.name, "node_count": len(draft.source.nodes)},
            }
            for binding, draft in self._active_drafts(session_id)
        ]

    def view(self, session_id, draft_id):
        binding, draft = self.find(session_id, draft_id)
        return self.details(binding, draft)

    def details(self, binding, draft, *, raise_access_conflict=False):
        session_id = binding.session_id
        cap = self.context.chat.admission.draft_access_mode(binding, draft)
        details = {
            "draft_id": draft.draft_id,
            "version": draft.row_version,
            "mode": binding.mode,
            "parent_run_id": binding.parent_run_id,
            "status": draft.status.value,
            "binding_status": binding.status,
            "access_mode": cap,
            "writing_nodes": [
                node.node_id for node in draft.source.nodes if node.access_mode == "write"
            ],
            "diagnostics": [item.model_dump(mode="json") for item in draft.diagnostics[:8]],
        }
        if binding.status != "active":
            return details
        if binding.mode == "change":
            run = self.journal.workflows.get_run(self.workspace_id, binding.parent_run_id)
            if run is not None:
                details["parent_row_version"] = run.row_version
                preview = self.context.chat.admission.preview(
                    session_id,
                    draft_id=draft.draft_id,
                    draft_version=draft.row_version,
                    raise_access_conflict=raise_access_conflict,
                )
                details["blockers"] = preview.blockers
                details["candidate"] = self.context.chat.admission.candidate_projection(
                    binding, run
                )
        else:
            if binding.parent_run_id:
                run = self.journal.workflows.get_run(self.workspace_id, binding.parent_run_id)
                if run is not None:
                    details["parent_row_version"] = run.row_version
            preview = self.context.chat.admission.preview(
                session_id,
                draft_id=draft.draft_id,
                draft_version=draft.row_version,
                raise_access_conflict=raise_access_conflict,
            )
            details["admission_digest"] = preview.digest if preview.allowed else None
            details["blockers"] = preview.blockers
        return details

    def _context(self, session_id, contract):
        session = self.planning.require_active_session(session_id)
        model, digest = self.context.chat.settings.resolve_for_planning(session_id)
        constraints = planning_features.workspace_task_constraints(
            self.context.application, self.workspace_id
        )
        return PlanningContextRef(
            conversation_position=session.conversation_position,
            constraints=constraints,
            model=model.model,
            generation=model.generation,
            settings_digest=digest,
            task_contract=contract,
            task_access_mode=self.operations._access(contract),
        )

    def _prepare(self, session_id, source_ids, client_id, command_id, args):
        parent = None
        if args.action == "create":
            if args.mode != "initial":
                parent = self.require_parent(
                    session_id, args.parent_run_id, args.parent_row_version, args.mode
                )
            contract = self.operations._contract(session_id, source_ids)
            existing = self.repo.binding_for_parent(
                self.workspace_id, session_id, args.parent_run_id
            )
            if existing is not None:
                raise ApplicationError(
                    ApplicationErrorCode.CONFLICT,
                    "This scope already has a candidate; select its current version",
                )
            now = self.journal.now()
            scope = self._context(session_id, contract)
            if parent is not None and args.mode == "change":
                authority = self.context.chat.admission.resolve_run_authority(parent)
                scope = scope.model_copy(
                    update={
                        "task_contract": authority.task,
                        "task_access_mode": authority.access_mode,
                        "constraints": authority.constraints,
                    }
                )
            binding = PlanningBinding(
                planning_binding_id=self.context.application.id_source.new_id("wplan"),
                workspace_id=self.workspace_id,
                session_id=session_id,
                origin_interaction_id=client_id,
                mode=args.mode,
                parent_run_id=parent.workflow_run_id if parent else None,
                parent_revision_id=parent.workflow_revision_id if parent else None,
                context_ref=scope,
                row_version=1,
                created_at=now,
                updated_at=now,
            )
            draft = None
            self.repo.save_binding(binding)
        else:
            binding, draft = self.find(session_id, args.draft_id)
            if binding.status != "active" or draft.row_version != args.expected_version:
                raise ApplicationError(ApplicationErrorCode.STALE, "Workflow draft version changed")
            if args.parent_run_id is not None and args.parent_run_id != binding.parent_run_id:
                raise ApplicationError(ApplicationErrorCode.STALE, "Workflow draft parent changed")
            if binding.parent_run_id and args.action == "revise":
                parent = self.require_parent(
                    session_id, binding.parent_run_id, args.parent_row_version, binding.mode
                )
            contract = binding.context_ref.task_contract
            if contract is None and args.action == "revise":
                raise ApplicationError(
                    ApplicationErrorCode.INVALID, "Select a candidate with frozen original input"
                )
        if args.action == "discard":
            if draft.status in {WorkflowDraftStatus.FROZEN, WorkflowDraftStatus.REJECTED}:
                raise ApplicationError(
                    ApplicationErrorCode.STALE, "Workflow draft is already closed"
                )
            rejected = WorkflowDraft.model_validate(
                {
                    **draft.model_dump(),
                    "status": WorkflowDraftStatus.REJECTED,
                    "row_version": draft.row_version + 1,
                    "updated_at": self.journal.now(),
                }
            )
            self.journal.workflows.save_draft(rejected, expected_row_version=draft.row_version)
            self._update_binding(binding, rejected.draft_id, status="closed")
            return rejected
        if args.action == "save":
            # The exact candidate version is already durable; this command records
            # that the selected version was retained without creating a new revision.
            return draft
        if self.repo.active_operations(
            self.workspace_id, session_id, binding_id=binding.planning_binding_id
        ):
            raise ApplicationError(ApplicationErrorCode.BUSY, "Workflow plan generation is active")
        from morrow.application.agent_definitions.presets import AgentPresetMaterializationService

        AgentPresetMaterializationService(
            self.journal,
            workspace_id=self.workspace_id,
            catalog=self.planning.drafts.management.agent_publication.catalog,
            id_source=self.context.application.id_source,
        ).prepare(command_id=command_id)
        scope = binding.context_ref
        source, metadata = normalize(
            args.spec,
            contract,
            binding.planning_binding_id,
            self.planning.catalog.nodes(),
            constraints=planning_features.workspace_task_constraints(
                self.context.application, self.workspace_id
            ),
            saved_access_mode=scope.task_access_mode,
        )
        if parent is not None and binding.mode == "change":
            revision = self.journal.workflows.get_revision(
                self.workspace_id, parent.workflow_revision_id
            )
            past = workflow_past_node_ids(self.journal, parent)
            source = enforce_review(pin_past(revision_source(revision), source, past), metadata)
            self.planning.validate_future_changes(binding, source)
        selections = self.planning.resolve_selections(source, scope, metadata, session_id)
        saved, _ = self.planning.save_candidate_version(
            source, metadata, selections, command_id, "manual_edit", base=draft
        )
        self._update_binding(binding, saved.draft_id)
        return saved

    def _update_binding(self, binding, draft_id, *, status="active"):
        self.repo.save_binding(
            binding.model_copy(
                update={
                    "current_draft_id": draft_id,
                    "status": status,
                    "row_version": binding.row_version + 1,
                    "updated_at": self.journal.now(),
                }
            ),
            expected=binding.row_version,
        )

    def propose(self, session_id, entry, args):
        digest = sha256_digest(
            canonical_json_bytes([entry["interaction_id"], args.model_dump(mode="json")])
        )
        command_id = f"cmd_wdraft_{digest[:40]}"

        def work(txn):
            previous = txn.get_application_command_receipt(self.workspace_id, command_id)
            if previous is not None:
                return previous
            draft = self._prepare(
                session_id, args.source_record_ids, entry["interaction_id"], command_id, args
            )
            receipt = txn.put_application_command_receipt_in_txn(
                self.workspace_id,
                ApplicationCommandReceipt(
                    command_id=command_id,
                    operation="workflow_structured_draft",
                    workspace_id=self.workspace_id,
                    session_id=session_id,
                    request_digest=digest,
                    result_kind="workflow_draft",
                    result_id=draft.draft_id,
                    row_version=draft.row_version,
                    created_at=txn.now(),
                ),
            )
            txn.after_commit(lambda: self.context.chat.streams.changed(session_id))
            return receipt

        receipt = self.journal.transact(work)
        details = self.view(session_id, receipt.result_id)
        if args.action == "save":
            details["saved_version"] = receipt.row_version or args.expected_version
        return details

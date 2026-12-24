"""Project stored planning versions, lifecycle facts and request accounting."""

from morrow.application.workflows.planning_workspace import (
    PlanningWorkspace,
)
from morrow.core.accounting import reported_request_costs


class PlanViewProjector:
    def __init__(self, workspace: PlanningWorkspace):
        self.workspace = workspace
        self.journal = workspace.journal
        self.workspace_id = workspace.workspace_id
        self.repo = workspace.repo

    def request_usage(self, operation_id):
        """Project the deduplicated planning ledger onto the wire."""
        ledger = self.journal.accounting.planning(self.workspace_id, operation_id)
        requests = ledger.requests if ledger else ()
        inventory_complete = ledger.inventory_complete if ledger else False
        tokens_available = (
            inventory_complete and bool(requests) and all(row.usage_complete for row in requests)
        )
        reported = reported_request_costs(requests, inventory_complete=inventory_complete)
        return {
            "attempts": len(requests),
            "total_tokens": sum(row.usage.total_tokens for row in requests)
            if tokens_available
            else None,
            "availability": "available" if tokens_available else "unavailable",
            "reported_cost": reported.model_dump(mode="json"),
        }

    def view(self, session_id, *, include_history=True, include_usage=True):
        self.workspace.require_active_session(session_id)
        active = self.repo.active_bindings(self.workspace_id, session_id)
        binding = active[0] if len(active) == 1 else None
        draft = (
            self.workspace.drafts.get(binding.current_draft_id)
            if binding and binding.current_draft_id
            else None
        )
        version = (
            self.repo.version(self.workspace_id, draft.draft.draft_id, draft.draft.row_version)
            if draft
            else None
        )
        active_operations = self.repo.active_operations(self.workspace_id, session_id)
        generation = None
        if active_operations:
            current = active_operations[0]
            generation = {
                "planning_operation_id": current.planning_operation_id,
                "status": current.status,
            }
        operations, cursor = self.repo.operation_page(
            self.workspace_id, session_id, limit=50 if include_history else 1
        )
        history = [
            operation.model_dump(mode="json", exclude={"candidate_source", "observation_start"})
            for operation in operations
        ]
        if history and include_usage:
            history[-1]["usage"] = self.request_usage(operations[-1].planning_operation_id)
        return {
            "binding": binding,
            "draft_options": tuple(
                {
                    "binding_id": item.planning_binding_id,
                    "draft_id": item.current_draft_id,
                    "mode": item.mode,
                    "parent_run_id": item.parent_run_id,
                }
                for item in active
                if len(active) > 1
            ),
            "draft": draft,
            "version": version.model_dump(mode="json", exclude={"source"}) if version else None,
            "operations": tuple(history),
            "operations_before": cursor,
            "generation": generation,
            "generation_recovery_id": (
                self.repo.recovery_failure_id(self.workspace_id, session_id)
                if not active_operations
                else None
            ),
            "allowed_actions": ("generate", "edit", "cancel_generation"),
        }

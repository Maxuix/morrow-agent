"""Compose the task-planning command and query entry points."""

from morrow.application.workflows.plan_editing import PlanEditingService
from morrow.application.workflows.plan_generation import PlanGenerationService
from morrow.application.workflows.plan_view import PlanViewProjector
from morrow.application.workflows.planning_workspace import (
    PlanningOperationLifecycle,
    PlanningWorkspace,
)


class TaskPlanningService:
    def __init__(self, context):
        self.workspace = PlanningWorkspace(context)
        self.workspace_id = self.workspace.workspace_id
        self.journal = self.workspace.journal
        self.repo = self.workspace.repo
        operations = PlanningOperationLifecycle(self.workspace)
        self.editing = PlanEditingService(self.workspace, operations)
        self.generation = PlanGenerationService(self.workspace, operations, self.editing)
        self.projector = PlanViewProjector(self.workspace)

        self.begin = self.generation.begin
        self.begin_replan = self.generation.begin_replan
        self.get_operation = self.generation.get_operation
        self.cancel = self.generation.cancel
        self.discard_unadmitted = self.generation.discard_unadmitted
        self.recover_undispatched_replan = self.generation.recover_undispatched_replan
        self.dispatch = self.generation.dispatch
        self.schedule = self.generation.schedule
        self.recover = self.generation.recover
        self.complete = self.generation.complete
        self.fail = self.generation.fail
        self.generate = self.generation.generate
        self.request_started = self.generation.request_started
        self.request_settled = self.generation.request_settled

        self.validate_future_changes = self.editing.validate_future_changes
        self.resolve_selections = self.editing.resolve_selections
        self.save_candidate_version = self.editing.save_candidate_version
        self.edit = self.editing.edit
        self.edit_node = self.editing.edit_node
        self.restore = self.editing.restore

        self.request_usage = self.projector.request_usage
        self.view = self.projector.view

        self.require_active_session = self.workspace.require_active_session
        self.jobs = self.generation.jobs

    @property
    def drafts(self):
        return self.workspace.drafts

    @property
    def catalog(self):
        return self.workspace.catalog

    async def shutdown(self):
        await self.generation.shutdown()

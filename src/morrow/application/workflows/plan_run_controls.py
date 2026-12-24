"""Adapt task-plan commands to the shared run controls."""

from morrow.core.application import (
    ApplicationCommandDisposition,
)
from morrow.core.workflows.planning import WorkflowPlanRunRequest


class PlanRunControls:
    def __init__(self, context):
        self.context = context

    def execute(self, action, request: WorkflowPlanRunRequest, *, text=None):
        context = self.context
        workspace = context.workspace_id

        def work(txn):
            run_id = request.workflow_run_id
            controls = context.workflow_controls
            run, receipt = controls.command(
                action,
                run_id,
                command_id=request.command_id,
                expected_row_version=request.expected_row_version,
                session_id=request.session_id,
                require_current=True,
                text=text,
            )
            if action == "cancel":
                txn.after_commit(lambda: context.workflow_drivers.schedule_cancel(run_id))
            else:
                controls.wake(action, run)
                if receipt.disposition is not ApplicationCommandDisposition.REPLAY:
                    context.chat.planning.repo.event(
                        workspace,
                        request.session_id,
                        {
                            action: True,
                            "run_id": run.workflow_run_id,
                            "status": run.status.value,
                            "pause_requested": run.pause_requested,
                        },
                    )
            return run, receipt

        return context.journal.transact(work)

"""Provider-independent Workflow recovery commands."""

from __future__ import annotations

from morrow.application.api_context import request_digest
from morrow.core.application import (
    ApplicationCommandReceipt,
    ApplicationError,
    ApplicationErrorCode,
)
from morrow.core.workflows.runs import WorkflowRun, WorkflowStatus


class WorkflowAbandonService:
    """Recovery-only abandon over durable Workflow state.

    The command deliberately has no Provider or Session runtime dependency.  A
    foreground scheduler may pass its exact live NodeRun handle; a standalone
    recovery process has no such local handle and passes ``None``.
    """

    def __init__(self, *, transitions, finalizer) -> None:
        self.transitions = transitions
        self.finalizer = finalizer

    def abandon(
        self,
        workflow_run_id: str,
        *,
        expected_row_version: int,
        live_node_run_id: str | None = None,
        command_id: str | None = None,
    ) -> WorkflowRun:
        if command_id is None:
            return self._abandon(workflow_run_id, expected_row_version, live_node_run_id)

        workspace_id = self.transitions.workspace_id
        operation = "workflow_abandon"
        digest = request_digest(
            operation,
            {
                "workflow_run_id": workflow_run_id,
                "expected_row_version": expected_row_version,
            },
        )

        def apply(txn):
            receipt = txn.get_application_command_receipt(workspace_id, command_id)
            if receipt is not None:
                if (receipt.operation, receipt.request_digest) != (operation, digest):
                    raise ApplicationError(
                        ApplicationErrorCode.CONFLICT,
                        "command ID was reused with a different request",
                    )
                run = txn.workflows.get_run(workspace_id, workflow_run_id)
                if run is None:
                    raise ApplicationError(
                        ApplicationErrorCode.NOT_FOUND, "Workflow run is missing"
                    )
                return run
            run = self._abandon(workflow_run_id, expected_row_version, live_node_run_id)
            txn.put_application_command_receipt_in_txn(
                workspace_id,
                ApplicationCommandReceipt(
                    command_id=command_id,
                    workspace_id=workspace_id,
                    operation=operation,
                    request_digest=digest,
                    result_kind="workflow_run",
                    result_id=run.workflow_run_id,
                    created_at=txn.now(),
                ),
            )
            return run

        return self.transitions.journal.transact(apply)

    def _abandon(self, workflow_run_id, expected_row_version, live_node_run_id):
        run = self.transitions.get_run(workflow_run_id)
        if run is None:
            raise ValueError("WorkflowRun is missing")
        if run.status.terminal:
            return run
        if run.status is not WorkflowStatus.BLOCKED:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "only a blocked Workflow can be abandoned; active runs use their owning "
                "foreground cancellation",
            )
        if run.row_version != expected_row_version:
            raise ApplicationError(ApplicationErrorCode.STALE, "Workflow run row version is stale")
        if live_node_run_id is not None:
            live = self.transitions.get_node(live_node_run_id)
            if live is not None and live.workflow_run_id == workflow_run_id:
                raise ApplicationError(
                    ApplicationErrorCode.CONFLICT,
                    "this process still owns a live handle for the Workflow run",
                )
        return self.finalizer.finalize_abandon(workflow_run_id)

"""Transactional, run-scoped Workflow controls shared by API and Chat."""

from morrow.application.api_context import request_digest
from morrow.application.workflows.transitions import available_run_actions
from morrow.core.application import (
    ApplicationCommandDisposition,
    ApplicationCommandReceipt,
    ApplicationError,
    ApplicationErrorCode,
)
from morrow.core.workflows.runs import WorkflowStatus


class WorkflowRunControls:
    def __init__(self, context):
        self.context = context
        self.journal = context.journal
        self.workspace_id = context.workspace_id

    def apply(self, action, run, command_id, *, text=None, discard_blocked_steering=False):
        """Apply a target already validated in the caller's write transaction."""
        run_id = run.workflow_run_id
        transitions = self.context.runtime.transitions
        if action == "pause":
            return transitions.request_pause(run_id, command_id=command_id)
        if action == "resume":
            return transitions.request_resume(
                run_id,
                command_id=command_id,
                text=text,
                discard_blocked_steering=discard_blocked_steering,
            )
        if action == "cancel":
            return transitions.set_pending_user_cancel(run_id, command_id=command_id)
        raise ValueError("unsupported Workflow run control")

    def command(
        self,
        action,
        run_id,
        *,
        command_id=None,
        expected_row_version=None,
        session_id=None,
        require_current=False,
        require_available=False,
        discard_blocked_steering=False,
        text=None,
    ):
        command_id = command_id or self.context.api.id_source.new_id("cmd")
        operation = f"workflow_{action}"
        payload = {"workflow_run_id": run_id}
        if expected_row_version is not None:
            payload["expected_row_version"] = expected_row_version
        if discard_blocked_steering:
            if action != "resume" or expected_row_version is None:
                raise ApplicationError(
                    ApplicationErrorCode.INVALID, "撤回超限纠偏需要指定暂停运行的版本"
                )
            payload["discard_blocked_steering"] = True
        if text is not None:
            payload["continuation_input"] = text
        digest = request_digest(operation, payload)

        def work(txn):
            run = None
            if session_id is not None and not require_current:
                run = txn.workflows.get_run(self.workspace_id, run_id)
                if run is None:
                    raise ApplicationError(
                        ApplicationErrorCode.NOT_FOUND, "workflow run is missing"
                    )
                self.context.chat.admission.require_owned_target(session_id, run)
            receipt = txn.get_application_command_receipt(self.workspace_id, command_id)
            if receipt is not None and (
                receipt.operation != operation or receipt.request_digest != digest
            ):
                raise ApplicationError(
                    ApplicationErrorCode.CONFLICT, "command ID was reused with a different request"
                )
            target_id = receipt.result_id if receipt else run_id
            if run is None or run.workflow_run_id != target_id:
                run = txn.workflows.get_run(self.workspace_id, target_id)
            if run is None:
                raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "workflow run is missing")
            if receipt is not None:
                if session_id is not None:
                    self.context.chat.admission.require_owned_target(session_id, run)
                return run, receipt.model_copy(
                    update={"disposition": ApplicationCommandDisposition.REPLAY}
                )
            if session_id is not None and require_current:
                self.context.chat.admission.require_current_target(session_id, run)
            if expected_row_version is not None and run.row_version != expected_row_version:
                raise ApplicationError(
                    ApplicationErrorCode.STALE, "Workflow run version changed; refresh and retry"
                )
            if require_available and action not in available_run_actions(txn, run):
                raise ApplicationError(
                    ApplicationErrorCode.STALE, "Workflow action is no longer available"
                )
            updated = self.apply(
                action,
                run,
                command_id,
                text=text,
                discard_blocked_steering=discard_blocked_steering,
            )
            receipt = txn.put_application_command_receipt_in_txn(
                self.workspace_id,
                ApplicationCommandReceipt(
                    command_id=command_id,
                    workspace_id=self.workspace_id,
                    operation=operation,
                    request_digest=digest,
                    result_kind="workflow_run",
                    result_id=run_id,
                ),
            )
            return updated, receipt

        return self.journal.transact(work)

    def wake(self, action, run, *, drive=True):
        run_id = run.workflow_run_id
        drivers = self.context.workflow_drivers
        if action == "cancel" and not run.status.terminal:
            if self.journal.transaction_is_active():
                self.journal.after_commit(lambda: drivers.schedule_cancel(run_id))
                return False
            return drivers.schedule_cancel(run_id)
        if (action == "pause" and run.status is WorkflowStatus.DRAINING) or (
            action == "resume" and drive and not run.status.terminal
        ):
            if self.journal.transaction_is_active():
                self.journal.after_commit(lambda: drivers.reconcile(run_id))
            else:
                return drivers.reconcile(run_id)
        return False

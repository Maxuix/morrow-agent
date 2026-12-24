"""Shared workspace access and durable planning operation lifecycle."""

from morrow.application.workflows.planning_catalog import PlanningCatalogService
from morrow.core.application import (
    ApplicationError,
    ApplicationErrorCode,
)
from morrow.core.domain import (
    canonical_json_bytes,
    session_can_start_work,
    sha256_digest,
)
from morrow.core.workflows.planning import (
    PlanningOperation,
)


def digest(value):
    return sha256_digest(canonical_json_bytes(value))


class PlanningWorkspace:
    def __init__(self, context):
        self.context = context
        self.journal = context.journal
        self.workspace_id = context.workspace_id
        self.repo = self.journal.workflows.planning
        self._drafts = None
        self._catalog = None

    @property
    def drafts(self):
        # Execution products stay behind the management proxy: resolving them without a
        # configured Provider must fail only when planning is actually used, not at startup.
        if self._drafts is None:
            self._drafts = self.context.products.workflow_drafts
        return self._drafts

    @property
    def catalog(self):
        if self._catalog is None:
            self._catalog = PlanningCatalogService(self.drafts)
        return self._catalog

    def require_active_session(self, session_id):
        session = self.context.chat.require_session(session_id)
        if not session_can_start_work(session.lifecycle, session.health):
            raise ApplicationError(
                ApplicationErrorCode.NEEDS_RECOVERY, "Session must be active and healthy"
            )
        return session

    def guard_live_run(self, session_id, *, allow_change=False):
        """Refuse in-place edits of the initial draft while a run is live (D10)."""

        admission = getattr(self.context.chat, "admission", None)
        if admission is None:
            return
        run = admission._current_run(session_id)
        if run is None or run.status.terminal:
            return
        binding = self.repo.binding(self.workspace_id, session_id)
        if allow_change and binding is not None and binding.mode in {"change", "repair"}:
            return
        raise ApplicationError(
            ApplicationErrorCode.CONFLICT,
            "A running plan cannot be edited in place; pause and prepare a change",
        )

    def capabilities(self, model):
        from morrow.core.agent_runs import exact_model_capabilities

        app = self.context.application
        config = app.provider_service.provider(model.provider_id)
        return exact_model_capabilities(
            config.adapter,
            app.registry.capabilities(config.adapter),
            model,
            config.models[model.model_id].capabilities,
        )


class PlanningOperationLifecycle:
    def __init__(self, workspace: PlanningWorkspace):
        self.context = workspace.context
        self.journal = workspace.journal
        self.workspace_id = workspace.workspace_id
        self.repo = workspace.repo

    def notify_change(self, session_id):
        streams = getattr(self.context.chat, "streams", None)
        if streams is not None:
            self.journal.after_commit(lambda: streams.changed(session_id))

    def operation_outcome_in_txn(
        self, old, *, outcome, reason=None, ended=False, attempt_display=1, request_sequence=1
    ):
        revision = self.repo.next_outcome_revision(
            self.workspace_id, old.planning_operation_id, "planning_operation"
        )
        now = self.journal.now().isoformat()
        self.repo.save_outcome(
            self.workspace_id,
            old.planning_operation_id,
            layer="planning_operation",
            attempt=max(attempt_display, 1),
            request_sequence=max(request_sequence, 1),
            outcome=outcome,
            started_at=old.created_at.isoformat(),
            ended_at=now if ended else None,
            reason=reason,
            revision=revision,
        )
        self.repo.event(
            self.workspace_id,
            old.session_id,
            {
                "operation_id": old.planning_operation_id,
                "stage": "request_outcome",
                "layer": "planning_operation",
                "attempt": max(attempt_display, 1),
                "request_sequence": max(request_sequence, 1),
                "outcome": outcome,
                "started_at": old.created_at.isoformat(),
                "ended_at": now if ended else None,
                "reason": reason,
                "revision": revision,
            },
        )

    def finish(self, old, **changes):
        value = PlanningOperation.model_validate(
            {
                **old.model_dump(mode="json"),
                **changes,
                "row_version": old.row_version + 1,
                "updated_at": self.journal.now(),
            }
        )

        def work(_):
            saved = self.repo.save_operation(value, expected=old.row_version)
            # The terminal planning fact closes every still-open activity of this
            # operation (D10): the projection owner must never leave a ghost.
            self.operation_outcome_in_txn(
                old, outcome=value.status, reason=value.error_code, ended=True
            )
            self.repo.event(
                self.workspace_id,
                value.session_id,
                {
                    "operation_id": value.planning_operation_id,
                    "stage": "operation_terminal",
                    "status": value.status,
                    "ended_at": value.updated_at.isoformat(),
                },
            )
            self.notify_change(value.session_id)
            return saved

        return self.journal.transact(work)

    def require_planning_idle(self, session_id):
        if self.repo.active_operations(self.workspace_id, session_id):
            raise ApplicationError(ApplicationErrorCode.BUSY, "Session is already planning")

"""Workspace Workflow driver lifecycle on the Core owner loop."""

import asyncio

from morrow.adapters.credentials.environment import environment_credential
from morrow.application.workflows.node_settlement import has_committed_final_assistant
from morrow.application.workflows.session_ownership import SessionWorkflowOwnership
from morrow.core.application import (
    WORKFLOW_RUN_CREATED_EVENT,
    ApplicationError,
    ApplicationErrorCode,
)
from morrow.core.credentials import VALID_CREDENTIAL_BACKENDS, CredentialAccessError
from morrow.core.domain import TaskRunStatus
from morrow.core.store import StorageError
from morrow.core.workflows.runs import WorkflowStatus
from morrow.runtime.conversation import ConversationLogError


def _current_credential_source(app) -> str | None:
    try:
        return app.credentials.source
    except CredentialAccessError:
        return None


def _read_pending_refs(store, pending_refs: tuple[str, ...]) -> dict[str, bool]:
    """Pure credential I/O safe to run off the Core event loop."""

    results: dict[str, bool] = {}
    for ref in pending_refs:
        try:
            results[ref] = bool(store.get(ref))
        except (CredentialAccessError, RuntimeError, ValueError):
            results[ref] = False
    return results


class WorkflowDrivers:
    def __init__(self, context):
        self.context = context
        self.journal = context.journal
        self.workspace_id = context.workspace_id
        self.waiting_for_provider: set[str] = set()
        self._unavailable_revision: dict[str, int] = {}

    def resume_after_drain(self, run_id):
        if not self.context.supervisor.is_driving(run_id):
            return self.reconcile(run_id)

        async def wake():
            await self.context.supervisor.wait_driver(run_id)
            self.reconcile(run_id)

        self.context.supervisor.schedule("wake", run_id, wake)
        return False

    def schedule_cancel(self, run_id):
        return self.context.supervisor.schedule(
            "cancel", run_id, lambda: self._finish_cancel(run_id)
        )

    def recover(self, run_id):
        return self.context.supervisor.ensure_driver(
            run_id,
            lambda: self.context.runtime.scheduler.recover(run_id, cancelled_is_user=False),
        )

    def _collect_provider_plan(self, run, nodes):
        """Gather immutable node readiness facts without touching a blocking Keyring."""
        app = self.context.application
        config = app.global_store.load().value
        repo = self.journal.workflows
        revision = repo.get_revision(self.workspace_id, run.workflow_revision_id)
        if revision is None:
            return False, frozenset(), (), {}, ()
        current_source = _current_credential_source(app)
        models = {node.node_id: node.resolved_model_ref for node in revision.nodes}
        recovery_nodes = set()
        durable_nodes = set()
        node_checks: dict[str, tuple[str | None, bool, bool]] = {}
        pending_refs: dict[str, None] = {}
        all_ready = True
        for node in nodes:
            if node.status.terminal or (
                run.status is WorkflowStatus.DRAINING and node.status is WorkflowStatus.QUEUED
            ):
                continue
            leaf = (
                self.journal.get_task_run(self.workspace_id, node.leaf_task_run_id)
                if node.leaf_task_run_id is not None
                else None
            )
            if leaf is not None and leaf.status is TaskRunStatus.READY_FOR_ACCEPTANCE:
                durable_nodes.add(node.node_run_id)
                continue
            try:
                if node.conversation_session_id and self.journal.has_open_turn_submission(
                    self.workspace_id, node.conversation_session_id
                ):
                    try:
                        final_committed = has_committed_final_assistant(
                            self.journal, self.workspace_id, node.conversation_session_id
                        )
                    except (ConversationLogError, StorageError, ValueError):
                        # Let Session recovery validate and quarantine the evidence.
                        final_committed = True
                    control = self.context.runtime.transitions.pause_control
                    pause_pending = (
                        control is not None
                        and control.pending_signal(node.conversation_session_id) is not None
                    )
                    if final_committed or pause_pending:
                        durable_nodes.add(node.node_run_id)
                        continue
                    segment = repo.current_segment(node.node_run_id)
                    agent_id = segment.agent_run_id if segment is not None else node.agent_run_id
                    agent = (
                        self.journal.get_agent_run(self.workspace_id, agent_id)
                        if agent_id is not None
                        else None
                    )
                    frozen = agent.snapshot.provider_runtime if agent is not None else None
                    if frozen is None:
                        durable_nodes.add(node.node_run_id)
                        continue
                    app.registry.capabilities(frozen.adapter_id)
                    if frozen.credential_source == "environment":
                        if environment_credential(frozen.provider_id):
                            recovery_nodes.add(node.node_run_id)
                        else:
                            all_ready = False
                    elif (
                        frozen.credential_source not in VALID_CREDENTIAL_BACKENDS
                        or frozen.credential_ref is None
                        or current_source != frozen.credential_source
                    ):
                        # Source mismatch fails closed with zero backend reads.
                        all_ready = False
                    else:
                        ref = frozen.credential_ref.ref
                        pending_refs[ref] = None
                        node_checks[node.node_run_id] = (ref, True, True)
                else:
                    model = models[node.node_id]
                    provider = (
                        config.providers.get(model.provider_id) if config is not None else None
                    )
                    if provider is None or model.model_id not in provider.models:
                        all_ready = False
                        continue
                    app.registry.capabilities(provider.adapter)
                    if environment_credential(model.provider_id):
                        continue
                    if provider.credential_ref is None or current_source is None:
                        all_ready = False
                        continue
                    ref = provider.credential_ref.ref
                    pending_refs[ref] = None
                    node_checks[node.node_run_id] = (ref, False, True)
            except (CredentialAccessError, KeyError, ValueError, RuntimeError):
                all_ready = False
        return (
            all_ready,
            frozenset(recovery_nodes),
            frozenset(durable_nodes),
            node_checks,
            tuple(pending_refs),
        )

    @staticmethod
    def _apply_provider_plan(
        base_ready: bool,
        base_recovery: frozenset[str],
        durable_nodes: frozenset[str],
        node_checks: dict[str, tuple[str | None, bool, bool]],
        ref_results: dict[str, bool],
    ):
        ready = base_ready
        recovery_nodes = set(base_recovery)
        for node_id, (ref, is_recovery, _needed) in node_checks.items():
            available = bool(ref and ref_results.get(ref, False))
            if is_recovery:
                if available:
                    recovery_nodes.add(node_id)
                else:
                    ready = False
            else:
                ready &= available
        return ready, frozenset(recovery_nodes), durable_nodes

    def _ready_providers(self, run, nodes):
        base_ready, base_recovery, durable_nodes, node_checks, pending_refs = (
            self._collect_provider_plan(run, nodes)
        )
        if durable_nodes or not pending_refs:
            ref_results = {}
        else:
            ref_results = _read_pending_refs(self.context.application.credentials, pending_refs)
        return self._apply_provider_plan(
            base_ready, base_recovery, durable_nodes, node_checks, ref_results
        )

    def reconcile(self, run_id=None):
        """Resume safe committed starts from a running server's owner loop."""
        c = self.context
        if c.workspaces is not None and (
            c.workspaces.maintaining or c.workspaces.contexts.get(self.workspace_id) is not c
        ):
            return
        if run_id is not None:
            run = self.journal.workflows.get_run(self.workspace_id, run_id)
            return self._ensure_driver(run) if run is not None else False
        runs = self.journal.workflows.unfinished_runs(self.workspace_id)
        active_ids = {run.workflow_run_id for run in runs}
        self.waiting_for_provider.intersection_update(active_ids)
        self._unavailable_revision = {
            k: v for k, v in self._unavailable_revision.items() if k in active_ids
        }
        for run in runs:
            self._ensure_driver(run)
        return False

    def _ensure_driver(self, run):
        c = self.context
        run_id = run.workflow_run_id
        if run.status.terminal or c.supervisor.is_driving(run_id):
            return False
        if run.pending_terminal_intent == "user_cancel":
            return self.schedule_cancel(run_id)
        if run.status not in {
            WorkflowStatus.QUEUED,
            WorkflowStatus.RUNNING,
            WorkflowStatus.DRAINING,
        }:
            return False
        owner = SessionWorkflowOwnership(self.journal, self.workspace_id).for_run(run_id)
        origin = owner["origin_session_id"]
        nodes = self.journal.workflows.list_nodes(self.workspace_id, run_id)
        pristine = run.status is WorkflowStatus.QUEUED and all(
            node.status is WorkflowStatus.QUEUED and node.conversation_session_id is None
            for node in nodes
        )

        draining = run.status is WorkflowStatus.DRAINING
        finishing = bool(nodes) and all(node.status is WorkflowStatus.COMPLETED for node in nodes)
        pending_replan = finishing and self.journal.workflows.list_replan_signals(
            self.workspace_id, run_id, pending_only=True
        )
        can_settle_boundary = draining or finishing
        skip_provider_check = finishing and (not pending_replan or run.origin_session_id is None)
        if skip_provider_check:
            base_ready, base_recovery, durable_nodes, node_checks, pending_refs = (
                False,
                frozenset(),
                frozenset(),
                {},
                (),
            )
        else:
            base_ready, base_recovery, durable_nodes, node_checks, pending_refs = (
                self._collect_provider_plan(run, nodes)
            )
        if draining or skip_provider_check:
            base_ready = False
        if durable_nodes:
            # Finish durable work first, before testing any live Provider.
            pending_refs = ()
        current_source = _current_credential_source(c.application)
        config_revision = c.application.global_store.load().revision
        if current_source == "keyring" and pending_refs and not durable_nodes:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                expected_run_version = run.row_version
                expected_run_status = run.status
                expected_nodes = tuple((n.node_run_id, n.status, n.row_version) for n in nodes)
                store = c.application.credentials

                async def check_and_apply():
                    ref_results = await asyncio.to_thread(_read_pending_refs, store, pending_refs)
                    if c.workspaces is not None and (
                        c.workspaces.maintaining
                        or c.workspaces.contexts.get(self.workspace_id) is not c
                    ):
                        return
                    run_now = self.journal.workflows.get_run(self.workspace_id, run_id)
                    if (
                        run_now is None
                        or run_now.status.terminal
                        or c.supervisor.is_driving(run_id)
                    ):
                        return
                    if run_now.pending_terminal_intent == "user_cancel":
                        self.schedule_cancel(run_id)
                        return
                    nodes_now = self.journal.workflows.list_nodes(self.workspace_id, run_id)
                    current_nodes = tuple(
                        (n.node_run_id, n.status, n.row_version) for n in nodes_now
                    )
                    if (
                        run_now.row_version != expected_run_version
                        or run_now.status != expected_run_status
                        or current_nodes != expected_nodes
                        or c.application.global_store.load().revision != config_revision
                    ):
                        # Schedule after the current cred_check releases its per-run slot.
                        asyncio.get_running_loop().call_soon(self.reconcile, run_id)
                        return
                    ready, recovery_nodes, durable_now = self._apply_provider_plan(
                        base_ready, base_recovery, durable_nodes, node_checks, ref_results
                    )
                    self._finish_ensure_driver(
                        run_now,
                        origin=origin,
                        pristine=pristine,
                        draining=draining,
                        finishing=finishing,
                        pending_replan=pending_replan,
                        can_settle_boundary=can_settle_boundary,
                        config_revision=config_revision,
                        ready=ready,
                        recovery_nodes=recovery_nodes,
                        durable_nodes=durable_now,
                    )

                return c.supervisor.schedule("cred_check", run_id, check_and_apply)

        ref_results = (
            _read_pending_refs(c.application.credentials, pending_refs)
            if pending_refs and not durable_nodes
            else {}
        )
        ready, recovery_nodes, durable_nodes = self._apply_provider_plan(
            base_ready, base_recovery, durable_nodes, node_checks, ref_results
        )
        return self._finish_ensure_driver(
            run,
            origin=origin,
            pristine=pristine,
            draining=draining,
            finishing=finishing,
            pending_replan=pending_replan,
            can_settle_boundary=can_settle_boundary,
            config_revision=config_revision,
            ready=ready,
            recovery_nodes=recovery_nodes,
            durable_nodes=durable_nodes,
        )

    def _finish_ensure_driver(
        self,
        run,
        *,
        origin: str,
        pristine: bool,
        draining: bool,
        finishing: bool,
        pending_replan,
        can_settle_boundary: bool,
        config_revision: int,
        ready: bool,
        recovery_nodes: frozenset[str],
        durable_nodes: frozenset[str],
    ):
        c = self.context
        run_id = run.workflow_run_id

        def wait_for_provider():
            if run_id not in self.waiting_for_provider:
                self.waiting_for_provider.add(run_id)
                c.chat.streams.changed(origin)
            return False

        if draining or (finishing and (not pending_replan or run.origin_session_id is None)):
            ready = False
        if durable_nodes:
            # Finish durable work first, before testing any live Provider.
            recovery_nodes = durable_nodes
            ready = False
        if not ready and not recovery_nodes and not can_settle_boundary:
            return wait_for_provider()
        try:
            select = getattr(c.runtime, "select_scheduler", None)
            scheduler, complete = (
                select(ready) if select is not None else (c.runtime.scheduler, True)
            )
        except ApplicationError as exc:
            if exc.code is not ApplicationErrorCode.UNAVAILABLE:
                raise
            return wait_for_provider()
        can_admit = ready and complete
        if not can_admit and not recovery_nodes and not can_settle_boundary:
            return wait_for_provider()
        if (
            can_admit
            and not durable_nodes
            and not can_settle_boundary
            and self._unavailable_revision.get(run_id) == config_revision
        ):
            return wait_for_provider()
        self.waiting_for_provider.discard(run_id)
        if self._unavailable_revision.get(run_id) != config_revision:
            self._unavailable_revision.pop(run_id, None)
        recovery_settled = False

        async def drive():
            nonlocal recovery_settled
            resolver = getattr(c.chat, "project_instruction_resolver", None)
            if resolver is not None:
                resolver.capture_root()
            if can_admit:
                execute = scheduler.run if pristine else scheduler.recover
                finished = await execute(run_id, cancelled_is_user=False)
            else:
                finished = await scheduler.recover(
                    run_id, cancelled_is_user=False, recovery_node_ids=recovery_nodes
                )
            if finished.status in {WorkflowStatus.RUNNING, WorkflowStatus.DRAINING}:
                recovery_settled = True
                return
            if run.origin_session_id is None and finished.status is not WorkflowStatus.QUEUED:
                c.chat.workflows.settle_recovered(origin, run_id)

        def after_driver():
            if not recovery_settled:
                return
            repo = self.journal.workflows
            finished = repo.get_run(self.workspace_id, run_id)
            if finished is None or finished.status not in {
                WorkflowStatus.RUNNING,
                WorkflowStatus.DRAINING,
            }:
                return
            if (
                can_admit
                and not draining
                and not durable_nodes
                and finished.status is WorkflowStatus.RUNNING
            ):
                self._unavailable_revision[run_id] = config_revision
            remaining = repo.list_nodes(self.workspace_id, run_id)
            config_changed = c.application.global_store.load().revision != config_revision
            wait_for_provider()
            if _current_credential_source(c.application) == "keyring":
                # A successful key lookup does not imply a constructible Provider.
                # Recheck only after progress or a change to the admission inputs.
                if (
                    config_changed
                    or (draining and finished.status is WorkflowStatus.RUNNING)
                    or (
                        not can_admit
                        and any(
                            node.node_run_id in recovery_nodes and node.status.terminal
                            for node in remaining
                        )
                    )
                ):
                    self.reconcile(run_id)
                return
            ready_now, recoverable_now, durable_now = self._ready_providers(finished, remaining)
            # Read the catalog after the driver releases its gate. A settings
            # change during release may have already attempted to reconcile.
            if (ready_now or recoverable_now or durable_now) and (
                config_changed
                or (draining and finished.status is WorkflowStatus.RUNNING)
                or (durable_nodes and durable_now != durable_nodes)
                or (not can_admit and not durable_nodes and recoverable_now != recovery_nodes)
            ):
                self.reconcile(run_id)

        driving = c.supervisor.ensure_driver(run_id, drive, on_finished=after_driver)
        if driving:
            c.chat.streams.changed(origin)
        return driving

    async def _finish_cancel(self, workflow_run_id: str) -> None:
        supervisor = self.context.supervisor
        await supervisor.cancel_driver(workflow_run_id)
        if supervisor.ensure_driver(workflow_run_id, lambda: self._drive_cancel(workflow_run_id)):
            await supervisor.wait_driver(workflow_run_id)

    async def _drive_cancel(self, workflow_run_id: str) -> None:
        run = self.context.runtime.transitions.get_run(workflow_run_id)
        if run is None or run.status.terminal:
            return
        nodes = self.journal.workflows.list_nodes(self.workspace_id, workflow_run_id)
        active = any(
            node.status in (WorkflowStatus.RUNNING, WorkflowStatus.BLOCKED) for node in nodes
        )
        if active:
            # The fixed cancellation mapping: unknown evidence blocks first and
            # the recorded user-cancel intent owns the terminal transition.
            runtime = self.context.runtime
            scheduler = getattr(runtime, "cancellation_scheduler", None) or runtime.scheduler
            await scheduler.recover(workflow_run_id)
        else:
            self.context.runtime.finalizer.finalize_cancel(workflow_run_id, reason="user_cancelled")

    def emit_created(self, run, *, relation: str) -> None:
        self.context.emitter.emit(
            WORKFLOW_RUN_CREATED_EVENT,
            "workflow_run",
            run.workflow_run_id,
            {
                "workflow_revision_id": run.workflow_revision_id,
                "run_relation": run.run_relation,
                "parent_run_id": run.parent_run_id,
                "relation": relation,
            },
        )

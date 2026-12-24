"""Bounded workspace service lifetime on the existing Core owner loop."""

import asyncio
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from weakref import WeakValueDictionary

from morrow.application.execution_gate import Admission, ExecutionCoordinator
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.capabilities import AccessScope, ProcessIsolation
from morrow.services.directories import DirectoryService
from morrow.services.workspace import WorkspaceError, WorkspaceWriterLock

from .context import close_provider

MAX_WORKSPACE_RUNTIMES = 4


@dataclass(frozen=True)
class WorkspaceBinding:
    workspace_id: str
    root: Path
    generation: object


class WorkspacePreparation:
    """Resolve after parsing, then require the same binding on every Core callback."""

    def __init__(self, host, workspace_id):
        self.host = host
        self.workspace_id = workspace_id
        self.binding: WorkspaceBinding | None = None

    def context(self):
        default = self.host.default_context
        wid = self.workspace_id if self.workspace_id is not None else default.workspace_id
        registry = default.workspaces
        if registry is not None:
            if self.binding is not None:
                return registry.require_binding(self.binding)
            context = registry.get(wid)
            self.binding = registry.binding(wid)
            return context
        if wid != default.workspace_id:
            raise ApplicationError(ApplicationErrorCode.CROSS_WORKSPACE, "Unknown workspace scope")
        return default


def request_workspace(host, request):
    """Share one lazy binding across all Core callbacks of this HTTP/WS request."""
    scope = getattr(request.state, "workspace_preparation", None)
    if scope is None:
        scope = WorkspacePreparation(host, request.path_params.get("workspace_id"))
        request.state.workspace_preparation = scope
    return scope.context()


class _ColdGeneration:
    """Shared only while requests are reading an unloaded workspace."""


@dataclass(frozen=True)
class WorkspaceFileBinding:
    """Check cold reads without loading a runtime or taking its writer lock."""

    workspace_id: str
    path: str
    git_root: str | None
    generation: object

    @classmethod
    def capture(cls, registry, wid):
        identity = registry.require_identity(wid)
        generation = registry._generations.get(wid)
        if generation is None:
            generation = registry._cold_generations.setdefault(wid, _ColdGeneration())
        return cls(wid, identity.path, identity.git_root, generation)

    def check(self, registry):
        if self != self.capture(registry, self.workspace_id):
            raise ApplicationError(ApplicationErrorCode.STALE, "Workspace changed; retry")


class WorkspaceRuntimeRegistry:
    def __init__(self, application, default, identity, permission_profile, lock):
        self.application = application
        self.default = default
        self.permission_profile = permission_profile
        self.contexts = OrderedDict({identity.workspace_id: default})
        self.locks = {identity.workspace_id: lock}
        self.roots = {identity.workspace_id: Path(identity.path).resolve()}
        self._generations = {identity.workspace_id: object()}
        self._cold_generations = WeakValueDictionary[str, _ColdGeneration]()
        self._binding_epochs = {identity.workspace_id: 1}
        self._observed_bindings = {identity.workspace_id: (identity.path, identity.git_root, False)}
        self.directories = DirectoryService((Path.home(), Path(identity.path).resolve().parent))
        self._close_store = default.close
        self.coordinator = ExecutionCoordinator()
        from morrow.application.attachment_parsing import AttachmentParsePool

        self.attachment_pool = AttachmentParsePool()
        self.maintaining = False
        self.maintenance_task = None
        self.maintenance_jobs = OrderedDict()
        self._provider_closures = set()
        default.workspaces = self
        default.close = self.close
        self.bind(default, identity)
        default.journal.workflows.planning.activity_listener = self._planning_activity

    def _planning_activity(self, workspace_id, session_id, payload, sequence):
        # Committed events for inactive workspaces stay available for replay.
        # Resolve the bridge from the currently published workspace context.
        context = self.contexts.get(workspace_id)
        if context is not None and context.planning_activity_bridge is not None:
            context.planning_activity_bridge.planning_event(
                workspace_id, session_id, payload, sequence
            )

    def bind(self, context, identity):
        context.chat.close_provider = self._close_provider
        context.chat.attachments.pool = self.attachment_pool

        def confined():
            profile = context.chat.permission_profile
            # Each Run reacquires the gate. Any pending unconfined request makes
            # this workspace conservative; changing defaults cannot widen a held Run.
            bound = [
                entry["binding"].get("settings", {}).get("permission")
                for sid in context.chat.drivers
                for entry in context.chat.interactions.records.pending(context.workspace_id, sid)
            ]
            if any(p not in (None, "auto-sandboxed") for p in bound):
                return False
            if bound and all(p == "auto-sandboxed" for p in bound):
                from morrow.core.capabilities import PermissionPreset, PermissionProfile

                profile = PermissionProfile.from_preset(PermissionPreset.AUTO_SANDBOXED)
            return (
                profile.access_scope is AccessScope.WORKSPACE
                and profile.process_isolation is ProcessIsolation.NATIVE_SANDBOX
                and not context.journal.list_mcp_servers("global")
                and not context.journal.list_mcp_servers("workspace", scope_id=context.workspace_id)
            )

        # Workflow definitions may select capabilities beyond the foreground
        # Chat profile, so their top-level gate remains globally conservative.
        context.supervisor.execution_lock = self.coordinator.gate(identity.path)
        context.chat.execution_lock = self.coordinator.gate(identity.path, confined=confined)
        from morrow.application.project_instructions import ProjectInstructionResolver

        resolver = ProjectInstructionResolver(Path(identity.path))
        # Capture the baseline while registering the workspace. In an already
        # busy registry, defer the read until this workspace is admitted.
        resolver.live_allowed = context.chat.execution_lock.permits_now
        if resolver.live_allowed():
            resolver.resolve()
        context.chat.project_instruction_resolver = resolver
        # Recovery uses a consumed Run's frozen permissions, absent from the
        # pending-input classifier above. Keep its admission conservative.
        context.chat.recovery_lock = context.supervisor.execution_lock
        context.chat.streams.host_subscriber_count = lambda: sum(
            c.chat.streams.subscribers for c in self.contexts.values()
        )
        context.chat.interactions.check_admission = self.check_admission
        context.api.maintenance_check = self.require_maintenance_idle
        if not getattr(context.products, "_execution_proxy", False):
            context.products.backup.maintenance_check = self.require_maintenance_idle

    def binding(self, workspace_id):
        return WorkspaceBinding(
            workspace_id, self.roots[workspace_id], self._generations[workspace_id]
        )

    def require_binding(self, binding):
        wid = binding.workspace_id
        if self._generations.get(wid) is binding.generation and self.roots[wid] == binding.root:
            try:
                identity = self.require_identity(wid)
            except ApplicationError:
                pass
            else:
                if Path(identity.path) == binding.root:
                    return self.contexts[wid]
        raise ApplicationError(
            ApplicationErrorCode.STALE, "Workspace binding changed; refresh and retry"
        )

    def binding_epoch_for_entry(self, entry) -> int:
        state = (entry.path, entry.git_root, bool(entry.removed))
        observed = self._observed_bindings.get(entry.workspace_id)
        if observed is None:
            self._observed_bindings[entry.workspace_id] = state
            return self._binding_epochs.setdefault(entry.workspace_id, 1)
        if observed != state:
            self._observed_bindings[entry.workspace_id] = state
            self._binding_epochs[entry.workspace_id] = (
                self._binding_epochs.get(entry.workspace_id, 1) + 1
            )
        return self._binding_epochs[entry.workspace_id]

    def binding_epoch(self, workspace_id: str) -> int:
        try:
            entries = self.application.workspace_service._entries()
        except WorkspaceError:
            return self._binding_epochs.get(workspace_id, 1)
        entry = entries.workspaces.get(workspace_id)
        if entry is None:
            return self._binding_epochs.get(workspace_id, 1)
        return self.binding_epoch_for_entry(entry)

    def replace_default(self, identity, persist_binding):
        from .composition import _build_management_context

        old = self.default
        root = Path(identity.path).resolve()
        replacement = _build_management_context(
            self.application,
            identity,
            self.permission_profile,
            handle=old.store_handle,
            journal=old.journal,
            # Same live journal, same idle workspace. Recovery is a cold-load operation.
            recover=False,
        )
        replacement.workspaces = self
        replacement.close = self.close
        try:
            self.bind(replacement, identity)
            persist_binding()
        except BaseException:
            self._retire(replacement)
            raise
        # Publish the actual context owned by the lazy services in composition.
        wid = identity.workspace_id
        self.default = self.contexts[wid] = replacement
        self.roots[wid] = root
        self._generations[wid] = object()
        self.binding_epoch(wid)
        self._retire(old)

    def remove_context(self, workspace_id):
        self._release(workspace_id)

    def _retire(self, context):
        context.supervisor.stop_admission()
        context.approval_waiters.cancel_all()
        if context.computer_use is not None:
            context.computer_use.stop_admission()
            self._track_close(context.computer_use.shutdown())
        context.chat.clear_runtimes()
        context.chat.streams.states.clear()
        provider, context.execution_provider = context.execution_provider, None
        if provider is not None:
            self._close_provider(provider)

    def _close_provider(self, provider):
        self._track_close(close_provider(provider))

    def _track_close(self, coroutine):
        closure = asyncio.create_task(coroutine)
        self._provider_closures.add(closure)
        closure.add_done_callback(self._provider_closures.discard)

    def check_admission(self):
        if self.maintaining:
            raise ApplicationError(
                ApplicationErrorCode.BUSY,
                "Data root maintenance is in progress",
                details={"reasons": [{"code": "maintenance"}]},
            )

    def require_maintenance_idle(self):
        self.check_admission()
        if (
            self.coordinator.active
            or self.coordinator.waiting
            or any(
                self.busy(wid, pending=True, subscriptions=False)
                for wid in self.application.workspace_service._entries().workspaces
            )
        ):
            raise ApplicationError(
                ApplicationErrorCode.BUSY,
                "Data root has active work or references; stop/withdraw work across all workspaces",
            )

    @contextmanager
    def maintenance(self):
        self.require_maintenance_idle()
        additional = []
        self.maintaining = True
        try:
            # Retain idle registered workspaces against independent CLI writers.
            for wid in self.application.workspace_service._entries().workspaces:
                if wid not in self.locks:
                    lock = WorkspaceWriterLock(self.application.data_root, wid, timeout=0)
                    try:
                        lock.__enter__()
                    except WorkspaceError:
                        raise ApplicationError(
                            ApplicationErrorCode.BUSY, "另一个 Core 或 CLI 正占用数据根内的工作区"
                        ) from None
                    additional.append(lock)
            yield
        finally:
            for lock in reversed(additional):
                lock.__exit__(None, None, None)
            self.maintaining = False

    @classmethod
    def build(cls, application, identity, permission_profile):
        from .composition import build_server_context

        expectation = application.workspace_service.capture_identity_expectation(identity)
        lock = WorkspaceWriterLock(application.data_root, identity.workspace_id)
        lock.__enter__()
        try:
            try:
                verified = application.workspace_service.verify_locked_identity(expectation)
            except WorkspaceError as exc:
                raise ApplicationError(
                    ApplicationErrorCode.STALE, str(exc), details=exc.details
                ) from None
            context = build_server_context(
                application, verified, permission_profile=permission_profile
            )
            cls(application, context, verified, permission_profile, lock)
            return context
        except BaseException:
            lock.__exit__(None, None, None)
            raise

    def require_identity(self, workspace_id):
        service = self.application.workspace_service
        identity = service.get(workspace_id)
        if identity is None:
            raise ApplicationError(ApplicationErrorCode.CROSS_WORKSPACE, "Unknown workspace scope")
        if not Path(identity.path).is_dir() or str(Path(identity.path).resolve()) != identity.path:
            raise ApplicationError(
                ApplicationErrorCode.UNAVAILABLE, "Workspace folder is missing; relink it"
            )
        return identity

    def get(self, workspace_id):
        identity = self.require_identity(workspace_id)
        if workspace_id in self.contexts:
            if Path(identity.path).resolve() != self.roots[workspace_id]:
                raise ApplicationError(
                    ApplicationErrorCode.CONFLICT, "Workspace root changed; reconnect Core"
                )
            self.contexts.move_to_end(workspace_id)
            return self.contexts[workspace_id]
        self.check_admission()
        while len(self.contexts) >= MAX_WORKSPACE_RUNTIMES:
            idle = next(
                (
                    wid
                    for wid in self.contexts
                    if wid != self.default.workspace_id and not self.busy(wid)
                ),
                None,
            )
            if idle is None:
                raise ApplicationError(
                    ApplicationErrorCode.BUSY, "Workspace cache is busy; close idle subscriptions"
                )
            self.unload(idle)
        expectation = self.application.workspace_service.capture_identity_expectation(identity)
        lock = WorkspaceWriterLock(self.application.data_root, workspace_id)
        try:
            lock.__enter__()
        except WorkspaceError:
            raise ApplicationError(
                ApplicationErrorCode.BUSY,
                "Workspace has another writer; attach to its Core or close it",
                details={"reasons": [{"code": "another_writer"}]},
            ) from None
        try:
            try:
                verified = self.application.workspace_service.verify_locked_identity(expectation)
            except WorkspaceError as exc:
                raise ApplicationError(
                    ApplicationErrorCode.STALE, str(exc), details=exc.details
                ) from None
            from .composition import _build_management_context

            context = _build_management_context(
                self.application,
                verified,
                self.permission_profile,
                handle=self.default.store_handle,
                journal=self.default.journal,
            )
            context.workspaces = self
            self.bind(context, verified)
            if workspace_id == self.default.workspace_id:
                context.close = self.close
                self.default = context
            self.contexts[workspace_id] = context
            self.locks[workspace_id] = lock
            self.roots[workspace_id] = Path(verified.path).resolve()
            self._generations[workspace_id] = object()
            self.binding_epoch(workspace_id)
            asyncio.get_running_loop().call_soon(context.workflow_drivers.reconcile)
            return context
        except BaseException:
            lock.__exit__(None, None, None)
            raise

    def busy_reasons(
        self,
        workspace_id: str,
        *,
        pending: bool = True,
        subscriptions: bool = True,
        include_maintenance: bool = False,
    ) -> list[dict[str, object]]:
        reasons: list[dict[str, object]] = []
        if include_maintenance and self.maintaining:
            reasons.append({"code": "maintenance"})
        context = self.contexts.get(workspace_id)
        if context is not None:
            if context.computer_use is not None and context.computer_use.shutdown_pending:
                reasons.append({"code": "desktop_session"})
            if context.chat.drivers:
                reasons.append({"code": "active_chat_run", "count": len(context.chat.drivers)})
            if context.supervisor.busy:
                reasons.append({"code": "active_workflow_run"})
            if context.chat.planning.jobs:
                reasons.append({"code": "planning_job", "count": len(context.chat.planning.jobs)})
            if context.has_running_processes():
                reasons.append({"code": "running_process"})
            if subscriptions and context.chat.streams.subscribers:
                reasons.append(
                    {"code": "chat_subscription", "count": context.chat.streams.subscribers}
                )
            if subscriptions and context.hub._subscribers:
                reasons.append(
                    {"code": "event_subscription", "count": len(context.hub._subscribers)}
                )
            active_att = len(context.chat.attachments.jobs)
            db_att = self.default.journal.attachments.active_upload_count(workspace_id)
            if active_att or db_att:
                reasons.append(
                    {
                        "code": "attachment_job",
                        "active": True,
                        "count": max(active_att, db_att),
                    }
                )
        else:
            db_att = self.default.journal.attachments.active_upload_count(workspace_id)
            if db_att:
                reasons.append({"code": "attachment_job", "active": False, "count": db_att})
        if pending:
            queued_count = self.default.journal.interactions.pending_workspace_count(workspace_id)
            if queued_count > 0:
                reasons.append({"code": "queued_inputs", "count": queued_count})
        return reasons

    def busy(self, workspace_id, *, pending=False, subscriptions=True):
        return bool(
            self.busy_reasons(
                workspace_id,
                pending=pending,
                subscriptions=subscriptions,
                include_maintenance=False,
            )
        )

    def source_write_busy(self, workspace_id):
        """One conservative admission check for restore and human source replacement."""
        root = self.roots.get(workspace_id)
        if root is None:
            return True
        admission = Admission(root, confined=True)
        if any(
            admission.conflicts(other)
            for other in self.coordinator.active + self.coordinator.waiting
        ):
            return True
        if self.busy(workspace_id, pending=True, subscriptions=False):
            return True
        return any(context.has_running_processes() for context in self.contexts.values())

    def require_idle(self, workspace_id):
        self.check_admission()
        reasons = self.busy_reasons(workspace_id, pending=True, subscriptions=True)
        if reasons:
            raise ApplicationError(
                ApplicationErrorCode.BUSY,
                "Workspace is in use; stop or withdraw queued work and close subscriptions",
                details={"reasons": reasons},
            )

    def unload(self, workspace_id):
        if workspace_id == self.default.workspace_id:
            raise ApplicationError(ApplicationErrorCode.BUSY, "Startup workspace remains loaded")
        if self.busy(workspace_id):
            raise ApplicationError(ApplicationErrorCode.BUSY, "Workspace runtime is in use")
        self._release(workspace_id)

    def _release(self, workspace_id):
        context = self.contexts.pop(workspace_id, None)
        if context is not None:
            self._retire(context)
            if context is not self.default:
                context.close()
            self.locks.pop(workspace_id).__exit__(None, None, None)
            self.roots.pop(workspace_id)
            self._generations.pop(workspace_id)
        # Invalidate even a cold read spanning a remove/reopen or a round trip
        # through a different root. Other workspace bindings remain valid.
        self._cold_generations.pop(workspace_id, None)

    async def shutdown(self):
        if self.maintenance_task is not None:
            # Do not release maintenance while an uncancellable filesystem worker
            # is still copying or verifying the bundle.
            await asyncio.shield(self.maintenance_task)
        for context in tuple(self.contexts.values()):
            desktop = context.computer_use
            if desktop is not None:
                desktop.stop_admission()
            await context.chat.shutdown()
            await context.supervisor.shutdown()
            context.approval_waiters.cancel_all()
            if desktop is not None:
                await desktop.shutdown()
        await self.close_execution_providers()

    async def close_execution_providers(self):
        await asyncio.gather(
            *self._provider_closures,
            *(context.close_execution_provider() for context in self.contexts.values()),
        )

    def close(self):
        self.default.journal.workflows.planning.activity_listener = None
        for wid, context in tuple(self.contexts.items()):
            if context is not self.default:
                context.close()
            self.locks.pop(wid).__exit__(None, None, None)
        self.contexts.clear()
        self.roots.clear()
        self._generations.clear()
        self._cold_generations.clear()
        self._close_store()

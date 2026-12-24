"""Server composition: build the Core service bundle on the Core thread.

The builder returned here must run inside the Core Host's runtime thread so
the thread-bound SQLite session, the journal and every composed service share
one owner. GUI and CLI invoke the same application services — this module only
wires them, adding the event sink, the approval port and the run supervisor.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from os import environ

from morrow.application.management import ManagementService
from morrow.bootstrap import (
    build_computer_use_lifecycle,
    build_session_application,
    build_skill_services,
)
from morrow.core.application import WORKFLOW_RUN_STATUS_EVENT
from morrow.core.capabilities import PermissionProfile
from morrow.core.models import ModelRef

from .approvals import ServerApprovalPort
from .context import ServerContext, close_unpublished_provider
from .events import EventHub, WorkflowEventEmitter
from .host import ApprovalWaiters, RunSupervisor
from .workflow_protocol import workflow_protocol
from .workflow_stream import WorkflowStreamBridge


def build_server_context(
    application,
    identity,
    *,
    permission_profile: PermissionProfile | None = None,
) -> ServerContext:
    """Compose the lazy server stack; call only on the Core Host thread."""

    return _build_management_context(application, identity, permission_profile)


def make_context_builder(
    application,
    identity,
    *,
    permission_profile: PermissionProfile | None = None,
) -> Callable[[], ServerContext]:
    def build() -> ServerContext:
        from .workspaces import WorkspaceRuntimeRegistry

        return WorkspaceRuntimeRegistry.build(application, identity, permission_profile)

    return build


class _ExecutionProxy:
    """Resolve execution services only when an execution operation requests them."""

    _execution_proxy = True

    def __init__(self, load, attribute=None, *, local=None, **ready):
        self._load = load
        self._attribute = attribute
        self._local = local or {}
        self.__dict__.update(ready)

    def __getattr__(self, name):
        if name in self._local:
            return self._local[name]()
        products = self._load()
        value = getattr(products, self._attribute) if self._attribute else products
        return getattr(value, name)


def _build_management_context(
    application, identity, permission_profile, *, handle=None, journal=None, recover=True
):
    from morrow.bootstrap import _open_operational_store
    from morrow.core.application import ApplicationError, ApplicationErrorCode

    owns_handle = handle is None
    shared_journal = journal is not None
    handle = handle or _open_operational_store(application)
    try:
        hub = EventHub()
        waiters = ApprovalWaiters()
        approval_port = ServerApprovalPort(waiters)
        desktop = build_computer_use_lifecycle(application)
        config = application.global_store.load().value
        control = build_session_application(
            application,
            identity,
            model=config.active_model if config is not None else None,
            permission_profile=permission_profile,
            approval_port=approval_port,
            store_session=handle,
            journal=journal,
            persist_session=False,
            computer_use_lifecycle=desktop,
            workflow_only=True,
        )
        journal = control.api.journal
        emitter = WorkflowEventEmitter(
            journal,
            workspace_id=identity.workspace_id,
            id_source=application.id_source,
            clock=journal.now,
            hub=hub,
        )
        approval_port.emitter = emitter
        workflow = control.workflow_runtime
        workflow.transitions.event_sink = emitter.emit
        if control.mutation.recorder is not None:
            control.mutation.recorder.event_sink = emitter.emit
        skills = build_skill_services(
            application, workspace_id=identity.workspace_id, journal=journal
        )
        cache = []

        def load():
            if not cache:
                effective, _ = context.chat.settings.resolve(None)
                if effective.model is None:
                    raise ApplicationError(
                        ApplicationErrorCode.UNAVAILABLE,
                        "Configure an available Provider model before execution",
                    )
                model = effective.model
                try:
                    provider, credential = application.provider_service.build_model(model)
                except (KeyError, ValueError, RuntimeError):
                    raise ApplicationError(
                        ApplicationErrorCode.UNAVAILABLE,
                        "Configure an available Provider model before execution",
                    ) from None
                try:
                    products = build_session_application(
                        application,
                        identity,
                        provider=provider,
                        model=model,
                        credential=credential,
                        permission_profile=permission_profile,
                        approval_port=approval_port,
                        store_session=handle,
                        journal=journal,
                        persist_session=False,
                        computer_use_lifecycle=desktop,
                        workflow_finalizer=workflow.finalizer,
                    )
                except BaseException:
                    close_unpublished_provider(provider)
                    raise
                context.execution_provider = provider
                if products.mutation.recorder is not None:
                    products.mutation.recorder.event_sink = emitter.emit
                products.workflow_runtime.scheduler.bind_observer(workflow_bridge)
                cache.append(products)
                context.execution_processes += (products.process,)
                if context.workspaces is not None:
                    products.api.maintenance_check = context.workspaces.require_maintenance_idle
                    products.backup.maintenance_check = context.workspaces.require_maintenance_idle
                _bind_replan(context, products.workflow_runtime.replan)
                context.tool_catalog = _tool_catalog(products)
            return cache[0]

        def select_scheduler(admit_new_nodes):
            if not admit_new_nodes:
                return workflow.scheduler, False
            control_catalog()
            return workflow.scheduler, True

        def control_catalog():
            # Read current planning authority without constructing a Provider.
            config = application.global_store.load().value
            models = tuple(
                ModelRef(provider_id=provider_id, model_id=model_id)
                for provider_id, provider in (config.providers.items() if config else ())
                for model_id in provider.models
            )
            management = control.workflow_management
            catalog = management.agent_publication.catalog
            if models != catalog.models:
                catalog = replace(catalog, models=models)
                management.agent_publication.catalog = catalog
                management.workflow_publication.catalog = catalog
                workflow.patches.catalog = catalog
            if config is not None:
                try:
                    effective, _ = context.chat.settings.resolve(None)
                    model = effective.model
                except ApplicationError as exc:
                    if exc.code is not ApplicationErrorCode.NEEDS_RECOVERY:
                        raise
                    model = None
            else:
                model = None
            management.active_model = workflow.replan.active_model = model
            return control

        def management():
            return (cache[0] if cache else control_catalog()).workflow_management

        context = ServerContext(
            workspace_id=identity.workspace_id,
            application=application,
            computer_use=desktop,
            journal=journal,
            api=control.api,
            management=_ExecutionProxy(
                load,
                "workflow_management",
                agent_publication=control.workflow_management.agent_publication,
                workflow_publication=control.workflow_management.workflow_publication,
                create_agent_source=lambda *args, **kwargs: management().create_agent_source(
                    *args, **kwargs
                ),
                update_agent_source=lambda *args, **kwargs: management().update_agent_source(
                    *args, **kwargs
                ),
                create_workflow_source=lambda *args, **kwargs: management().create_workflow_source(
                    *args, **kwargs
                ),
                update_workflow_source=lambda *args, **kwargs: management().update_workflow_source(
                    *args, **kwargs
                ),
                clone_workflow_source=lambda *args, **kwargs: management().clone_workflow_source(
                    *args, **kwargs
                ),
                validate_agent=lambda *args, **kwargs: management().validate_agent(*args, **kwargs),
                save_and_publish_agent=lambda *args, **kwargs: management().save_and_publish_agent(
                    *args, **kwargs
                ),
                restore_quick_save_agent=lambda *args, **kwargs: (
                    management().restore_quick_save_agent(*args, **kwargs)
                ),
                publish_agent=lambda *args, **kwargs: management().publish_agent(*args, **kwargs),
                validate_workflow=lambda *args, **kwargs: management().validate_workflow(
                    *args, **kwargs
                ),
                publish_workflow=lambda *args, **kwargs: management().publish_workflow(
                    *args, **kwargs
                ),
                set_agent_enabled=lambda *args, **kwargs: management().set_agent_enabled(
                    *args, **kwargs
                ),
                set_workflow_enabled=lambda *args, **kwargs: management().set_workflow_enabled(
                    *args, **kwargs
                ),
                start_foreground=control.workflow_management.start_foreground,
                pause=control.workflow_management.pause,
                restore_agent_publication=control.workflow_management.restore_agent_publication,
                restore_workflow_publication=control.workflow_management.restore_workflow_publication,
                revoke_agent_version=control.workflow_management.revoke_agent_version,
                revoke_workflow_revision=control.workflow_management.revoke_workflow_revision,
                abandon=lambda *args, **kwargs: management().abandon(*args, **kwargs),
                validate_patch=lambda patch: management().validate_patch(patch),
            ),
            runtime=_ExecutionProxy(
                load,
                "workflow_runtime",
                queries=workflow.queries,
                transitions=workflow.transitions,
                finalizer=workflow.finalizer,
                start=workflow.start,
                scheduler=workflow.scheduler,
                cancellation_scheduler=workflow.scheduler,
                local={"replan": lambda: control_catalog().workflow_runtime.replan},
                select_scheduler=select_scheduler,
            ),
            products=_ExecutionProxy(
                load,
                local={
                    "workflow_drafts": lambda: control_catalog().workflow_drafts,
                    "plan_draft_generator": lambda: (
                        (cache[0] if cache else control_catalog()).plan_draft_generator
                    ),
                },
                orchestration_policies=control.orchestration_policies,
            ),
            tool_catalog=_tool_catalog(control),
            execution_processes=(control.process,),
            emitter=emitter,
            hub=hub,
            supervisor=RunSupervisor(),
            approval_waiters=waiters,
            skill_queries=skills.queries,
            context_management=ManagementService(
                control.api,
                control.preference_service,
                control.commands.config_service,
                skills,
                workspace_root=identity.path,
            ),
            close=handle.close if owns_handle else lambda: None,
            store_handle=handle,
        )
        _attach_chat(context, identity, permission_profile, handle, approval_port, recover=recover)
        workflow_bridge = WorkflowStreamBridge(context.chat, journal, identity.workspace_id)
        workflow.scheduler.bind_observer(workflow_bridge)
        context.planning_activity_bridge = workflow_bridge
        if not shared_journal:
            journal.workflows.planning.activity_listener = workflow_bridge.planning_event
        return context
    except BaseException:
        if owns_handle:
            handle.close()
        raise


def _tool_catalog(products):
    return tuple(
        {"name": definition.function.name, "description": definition.function.description}
        for definition in products.tool_definitions
    )


def _bind_replan(context, coordinator):
    if coordinator is None:
        return

    def notify_applied(proposal):
        child = context.journal.workflows.get_run(context.workspace_id, proposal.child_run_id)
        context.emitter.emit(
            WORKFLOW_RUN_STATUS_EVENT,
            "workflow_run",
            proposal.patch.parent_run_id,
            {"status": "superseded", "superseded_reason": "continued_by_patch"},
        )
        context.workflow_drivers.emit_created(child, relation="continuation")
        if not child.status.terminal:
            context.workflow_drivers.reconcile(child.workflow_run_id)

    coordinator.bind_planning(context.chat.planning, context.chat.changes, notify_applied)


def _attach_chat(context, identity, permission_profile, handle, approval_port, *, recover=True):
    from morrow.application.chat_runtime import SessionRuntimeManager
    from morrow.core.application import ApplicationError, ApplicationErrorCode
    from morrow.server.replies import SessionReasoningObserver

    def factory(session_id, model=None, *, prepared=None):
        try:
            if prepared is not None:
                config, model, credential = prepared
                provider = context.application.registry.create(config, credential)
            elif model is None:
                provider, model, credential = context.application.provider_service.build_active()
            else:
                provider, credential = context.application.provider_service.build_model(model)
        except ValueError:
            raise ApplicationError(
                ApplicationErrorCode.UNAVAILABLE, "Session model settings unavailable"
            ) from None
        try:
            products = compose_session(session_id, provider, model, credential)
        except BaseException:
            close_unpublished_provider(provider)
            raise
        context.chat.providers[session_id] = provider
        return products

    def compose_session(session_id, provider, model, credential=None):
        products = build_session_application(
            context.application,
            identity,
            permission_profile=permission_profile,
            approval_port=approval_port,
            resume_session_id=session_id,
            provider=provider,
            model=model,
            credential=credential,
            store_session=handle,
            journal=context.journal,
            activity_observer=SessionReasoningObserver(
                context.chat.streams, identity.workspace_id, session_id
            ),
            pause_control=context.chat.turn_pause_control,
            computer_use_lifecycle=context.computer_use,
            project_instruction_resolver=getattr(
                context.chat, "project_instruction_resolver", None
            ),
        )
        products.orchestrator.preparation.main_chat_workflows = context.chat.workflow_operations
        toolset = workflow_protocol(context.chat.workflow_tools_mode()).toolset
        if toolset is not None:
            products.orchestrator.preparation.main_chat_toolset_version = toolset
        if products.mutation.recorder is not None:
            products.mutation.recorder.event_sink = context.emitter.emit
        if context.workspaces is not None:
            products.api.maintenance_check = context.workspaces.require_maintenance_idle
            products.backup.maintenance_check = context.workspaces.require_maintenance_idle
        return products

    context.chat = SessionRuntimeManager(
        workspace_id=identity.workspace_id,
        api=context.api,
        factory=factory,
        prepare_model=(
            context.application.provider_service.model_input
            if context.application.credential_backend == "keyring"
            else None
        ),
        execution_lock=context.supervisor.execution_lock,
        history_bytes=lambda sid: context.journal.chat_timeline.history_bytes(
            identity.workspace_id, sid
        ),
    )

    context.chat.workflow_tools_mode = lambda: environ.get("MORROW_MAIN_CHAT_WORKFLOW_TOOLS", "3")

    # Durable pause authority shared by the chat endpoints, the drive wrapper
    # and every chat AgentLoop (P03/P04 coordinator wiring, lane A seams).
    from morrow.application.execution_pause import ChatTurnPauseControl, ExecutionPauseService

    context.chat.pause_service = ExecutionPauseService(
        context.journal,
        workspace_id=identity.workspace_id,
        id_source=context.application.id_source,
        clock=context.journal.now,
    )
    context.chat.turn_pause_control = ChatTurnPauseControl(context.journal, identity.workspace_id)

    from morrow.application.interactions import InteractionService

    context.chat.permission_profile = permission_profile or PermissionProfile()
    from morrow.application.chat_settings import ChatSettingsService
    from morrow.application.computer_settings import ComputerUseSettingsService
    from morrow.core.capabilities import PermissionPreset

    context.chat.computer_settings = ComputerUseSettingsService(
        context.application,
        preflight=lambda settings: build_computer_use_lifecycle(
            context.application, settings
        ).preflight(),
    )
    from morrow.adapters.state.operational import SystemStoreClock
    from morrow.application.computer_selection import ComputerUseSelectionService

    context.chat.computer_selection = ComputerUseSelectionService(
        context.application,
        context.computer_use,
        context.chat.computer_settings,
        SystemStoreClock(),
    )
    context.chat.settings = ChatSettingsService(
        context.application,
        context.journal,
        identity.workspace_id,
        default_permission=next(
            (
                p.value
                for p in PermissionPreset
                if PermissionProfile.from_preset(p) == context.chat.permission_profile
            ),
            "manual",
        ),
    )

    from morrow.application.attachments import AttachmentService

    context.chat.attachments = AttachmentService(
        context.journal,
        context.api.artifacts,
        identity.workspace_id,
        context.chat.require_session,
        context.application.id_source,
        recover_pending=recover,
    )

    from morrow.application.workflows.plan_admission import TaskPlanAdmissionService
    from morrow.application.workflows.task_planning import TaskPlanningService

    context.chat.planning = TaskPlanningService(context)
    context.chat.admission = TaskPlanAdmissionService(context)

    from morrow.application.workflows.plan_change import PlanChangeService
    from morrow.application.workflows.plan_run_controls import PlanRunControls

    context.chat.changes = PlanChangeService(context)
    context.chat.plan_run_controls = PlanRunControls(context)
    _bind_replan(context, getattr(context.runtime, "replan", None))
    if recover:
        context.chat.planning.recover()

    context.chat.interactions = InteractionService(
        context.chat,
        context.application,
        context.journal,
        identity.workspace_id,
    )

    from morrow.application.chat_timeline import TimelineService
    from morrow.application.result_presentation import TaskResultProjector
    from morrow.application.task_artifacts import TaskArtifactsService

    def result_projector():
        """Chat-result projection over the existing TaskArtifacts authority.

        Built per index instance so the Workflow query projection (wired as a
        later composition step) is read once it exists, never captured as
        ``None``.
        """

        return TaskResultProjector(
            context.journal,
            TaskArtifactsService(
                context.journal,
                artifacts=context.api.artifacts,
                workflow_queries=getattr(context.runtime, "queries", None),
                workspace_id=identity.workspace_id,
            ),
            artifacts=context.api.artifacts,
            workspace_id=identity.workspace_id,
        )

    context.chat.timeline = TimelineService(
        context.chat,
        context.journal,
        identity.workspace_id,
        result_projector_factory=result_projector,
    )

    from morrow.server.replies import ReplyStreams

    context.chat.streams = ReplyStreams(context.chat, context.journal, identity.workspace_id)
    context.chat.interactions.on_admit = context.chat.streams.state
    context.chat.interactions.on_event = context.chat.streams.event
    context.chat.interactions.on_change = context.chat.streams.changed
    # Post-commit timeline fan-out (P07, lane C wiring): committed entries wake
    # the session stream so clients replay the window by item_id; a crash
    # before this runs leaves the durable outbox row for replay_outbox().
    context.chat.timeline.index.broadcast = lambda entry: context.chat.streams.changed(
        entry.root_session_id
    )

    from morrow.application.chat_workflows import ChatWorkflowService
    from morrow.application.workflows.chat_operations import ChatWorkflowOperations
    from morrow.application.workflows.drivers import WorkflowDrivers
    from morrow.application.workflows.run_controls import WorkflowRunControls

    context.workflow_drivers = WorkflowDrivers(context)
    context.workflow_controls = WorkflowRunControls(context)
    context.chat.workflow_operations = ChatWorkflowOperations(context)
    context.chat.workflows = ChatWorkflowService(context)
    context.chat.workflows.on_started = lambda run: context.workflow_drivers.emit_created(
        run, relation="chat"
    )
    context.chat.workflows.on_change = context.chat.streams.changed

    from morrow.application.execution import ExecutionProjection

    context.chat.execution = ExecutionProjection(
        manager=context.chat,
        journal=context.journal,
        workspace_id=identity.workspace_id,
        supervisor=context.supervisor,
        planning=context.chat.planning,
        chat_pause_enabled=True,
        workflow_drivers=context.workflow_drivers,
    )
    from morrow.application.recovery_status import RecoveryStatusProjection

    context.chat.recovery_status = RecoveryStatusProjection(
        manager=context.chat,
        journal=context.journal,
        workspace_id=identity.workspace_id,
    )
    _attach_execution_sync(context)


def _attach_execution_sync(context):
    """Mirror workflow lifecycle facts into the owning sessions' reply streams.

    The transitions event sink is the one seam every run/node state change
    crosses. Subscribing here keeps the Chat execution projection live across
    node switches, pause/drain settlement and terminal closes — including for
    runs the Scheduler drives outside the ordinary chat driver registry.
    """

    journal = context.journal
    workspace_id = context.workspace_id

    def sessions_for_run(workflow_run_id):
        run = journal.workflows.get_run(workspace_id, workflow_run_id)
        if run is None:
            return ()
        root = journal.get_task_run(workspace_id, run.root_task_run_id)
        sessions = {root.session_id} if root is not None else set()
        if run.origin_session_id is not None:
            sessions.add(run.origin_session_id)
        for node in journal.workflows.list_nodes(workspace_id, workflow_run_id):
            if node.conversation_session_id:
                sessions.add(node.conversation_session_id)
        return sessions

    def on_workflow_event(_event_type, aggregate_kind, aggregate_id, payload):
        run_id = (
            aggregate_id if aggregate_kind == "workflow_run" else payload.get("workflow_run_id")
        )
        if not isinstance(run_id, str):
            return
        for session_id in sessions_for_run(run_id):
            journal.after_commit(
                lambda session_id=session_id: context.chat.streams.changed(session_id)
            )

    context.emitter.subscribers.append(on_workflow_event)

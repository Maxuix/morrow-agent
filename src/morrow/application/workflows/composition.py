"""Opt-in Workflow runtime composition; ordinary Direct remains the default path.

This builder is the explicit application/test entry for the isolated Workflow
slice. Nothing here is wired into the default chat composition.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from morrow.application.workflows.finalizer import WorkflowOutcomeFinalizer
from morrow.application.workflows.patching import PatchApplicationService
from morrow.application.workflows.queries import WorkflowQueryService
from morrow.application.workflows.replan import ReplanCoordinator
from morrow.application.workflows.scheduler import (
    LeafRuntimeDependencies,
    SchedulerLifecycle,
    SchedulerStorage,
    WorkflowScheduler,
)
from morrow.application.workflows.start import WorkflowStartService
from morrow.application.workflows.transitions import WorkflowTransitionService
from morrow.core.models import utc_now


@dataclass(frozen=True)
class WorkflowRuntime:
    start: WorkflowStartService
    scheduler: WorkflowScheduler
    transitions: WorkflowTransitionService
    finalizer: WorkflowOutcomeFinalizer
    queries: WorkflowQueryService
    patches: PatchApplicationService
    replan: ReplanCoordinator


def build_workflow_runtime(
    journal,
    store_session,
    *,
    workspace_id: str,
    artifacts,
    agent_publication,
    preparation,
    id_source,
    runtime_instance_id: str,
    clock: Callable[[], datetime] = utc_now,
    skill_selection=None,
    preference_loader=None,
    agent_preference_loader=None,
    initialize_context=None,
    computer_request_factory=None,
    retry_sleep=None,
    faults=None,
    mutation=None,
    change_capture=None,
    event_observer=None,
    finalizer: WorkflowOutcomeFinalizer | None = None,
    patch_access_guard=None,
    start_access_guard=None,
) -> WorkflowRuntime:
    if finalizer is None:
        transitions = WorkflowTransitionService(journal, workspace_id=workspace_id, clock=clock)
        finalizer = WorkflowOutcomeFinalizer(
            journal,
            workspace_id=workspace_id,
            transitions=transitions,
            id_source=id_source,
            clock=clock,
            artifacts=artifacts,
        )
    else:
        transitions = finalizer.transitions
    transitions.access_guard = patch_access_guard
    start = WorkflowStartService(
        journal,
        access_guard=start_access_guard,
        workspace_id=workspace_id,
        artifacts=artifacts,
        id_source=id_source,
        clock=clock,
    )
    patches = PatchApplicationService(
        journal,
        workspace_id=workspace_id,
        catalog=agent_publication.catalog,
        id_source=id_source,
        finalizer=finalizer,
        clock=clock,
        access_guard=patch_access_guard,
    )
    replan = ReplanCoordinator(patches, transitions)
    scheduler = WorkflowScheduler(
        SchedulerStorage(journal, workspace_id, store_session, artifacts),
        SchedulerLifecycle(transitions, finalizer, replan, id_source, clock),
        LeafRuntimeDependencies(
            agent_publication=agent_publication,
            preparation=preparation,
            runtime_instance_id=runtime_instance_id,
            skill_selection=skill_selection,
            preference_loader=preference_loader,
            agent_preference_loader=agent_preference_loader,
            initialize_context=initialize_context,
            computer_request_factory=computer_request_factory,
            retry_sleep=retry_sleep,
            faults=faults,
            mutation=mutation,
            change_capture=change_capture,
        ),
        event_observer=event_observer,
    )
    return WorkflowRuntime(
        start=start,
        scheduler=scheduler,
        transitions=transitions,
        finalizer=finalizer,
        queries=WorkflowQueryService(journal, workspace_id=workspace_id),
        patches=patches,
        replan=replan,
    )

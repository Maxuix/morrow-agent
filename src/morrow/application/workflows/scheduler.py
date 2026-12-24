"""The single WorkflowScheduler every graph shape reuses.

Stable serial admission is the default; explicitly bounded read-only frontiers
may overlap after their frozen runtime and permission proofs pass. Each node binds its
pre-created queued NodeRun through AgentFactory and the existing AgentLoop; the
scheduler owns no chat history, no Tool execution and no second state machine —
terminal truth is always re-derived from durable leaf facts.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING

from morrow.application.agent_definitions.errors import AgentDefinitionAdmissionError
from morrow.application.agent_definitions.factory import AgentFactory
from morrow.application.agent_runs.preparation import (
    AgentRunPreparationError,
    ProviderUnavailableError,
    prepare_owned,
    validate_frozen_runtime_evidence,
)
from morrow.application.execution_pause import pending_continuation
from morrow.application.node_steer import NodeSteerService
from morrow.application.turns import SessionPersistence
from morrow.application.workflows.finalizer import (
    WorkflowOutcomeFinalizer,
)
from morrow.application.workflows.frontier import FrontierRunner
from morrow.application.workflows.leaf import (
    SegmentContinuation,
    WorkflowLeafContext,
    WorkflowLeafHooks,
)
from morrow.application.workflows.leaf_input import LeafInputRenderer
from morrow.application.workflows.node_settlement import (
    NodeSettlement,
    classify_terminal_reason,
    has_committed_final_assistant,
)
from morrow.application.workflows.outputs import EffectiveOutputResolver
from morrow.application.workflows.parallel import (
    ReadFrontier,
    guard_read_executor,
    prove_read_runtime,
    read_contract_error,
)
from morrow.application.workflows.recovery import WorkflowAbandonService
from morrow.application.workflows.submit import make_submit_node_result_tool
from morrow.application.workflows.tasks import WorkflowTaskLifecycle
from morrow.application.workflows.transitions import WorkflowTransitionService
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.capabilities import OperationIntent, OperationKind, PolicyVerdict, ProcessIsolation
from morrow.core.domain import (
    DurableSession,
    DurableTaskRun,
    SessionHealth,
    TaskRunPurpose,
    TaskRunStatus,
)
from morrow.core.faults import InjectedFault
from morrow.core.models import AgentStopCode, FinishReason, utc_now
from morrow.core.permissions import workspace_root_digest
from morrow.core.workflows.definitions import AgentNode, WorkflowRevision
from morrow.core.workflows.runs import NodeRun, WorkflowRun, WorkflowStatus
from morrow.runtime.agent import AgentLoop
from morrow.runtime.conversation import ConversationLogError
from morrow.runtime.durable_log import restore_conversation_log
from morrow.runtime.session import Session
from morrow.runtime.tools import (
    ToolErrorCode,
    ToolExecutionError,
    ToolRegistry,
)

if TYPE_CHECKING:
    from morrow.adapters.state.journal import SqliteOperationalJournal
    from morrow.adapters.state.operational import OperationalStoreSession
    from morrow.application.agent_definitions.publication import AgentDefinitionPublicationService
    from morrow.application.agent_runs.preparation import AgentRunPreparationService
    from morrow.application.artifacts import ArtifactService
    from morrow.application.computer_runs import PreparedComputerUseRun
    from morrow.application.skills.selection import SkillSelectionService
    from morrow.application.turn_lifecycle import PreferenceRunSources
    from morrow.application.workflows.capture import ChangeArtifactCapture
    from morrow.application.workflows.replan import ReplanCoordinator
    from morrow.core.agent_presets import LoadedPresetPreference
    from morrow.core.faults import FaultInjector
    from morrow.core.ports import IdSource
    from morrow.services.files import WorkspaceMutationService

_MAX_RESUME_ATTEMPTS = 4


class _ClockAdapter:
    """SessionPersistence consumes a Clock; Workflow services take callables."""

    def __init__(self, value: Callable[[], datetime]) -> None:
        self._value = value

    def now(self) -> datetime:
        return self._value()


@dataclass(frozen=True)
class NodeDriveResult:
    error: str | None = None
    open_boundary: bool = False


@dataclass(frozen=True)
class SchedulerStorage:
    journal: SqliteOperationalJournal
    workspace_id: str
    store_session: OperationalStoreSession
    artifacts: ArtifactService


@dataclass(frozen=True)
class SchedulerLifecycle:
    transitions: WorkflowTransitionService
    finalizer: WorkflowOutcomeFinalizer
    replan: ReplanCoordinator
    id_source: IdSource
    clock: Callable[[], datetime] = utc_now


@dataclass(frozen=True)
class LeafRuntimeDependencies:
    agent_publication: AgentDefinitionPublicationService
    preparation: AgentRunPreparationService
    runtime_instance_id: str
    skill_selection: SkillSelectionService | None = None
    preference_loader: Callable[[], PreferenceRunSources] | None = None
    agent_preference_loader: Callable[[str], LoadedPresetPreference | None] | None = None
    initialize_context: Callable[[Session], None] | None = None
    computer_request_factory: (
        Callable[[Session, WorkflowLeafContext], PreparedComputerUseRun | None] | None
    ) = None
    retry_sleep: Callable[[float], Awaitable[None]] | None = None
    faults: FaultInjector | None = None
    mutation: WorkspaceMutationService | None = None
    change_capture: ChangeArtifactCapture | None = None


class WorkflowScheduler:
    def __init__(
        self,
        storage: SchedulerStorage,
        lifecycle: SchedulerLifecycle,
        runtime: LeafRuntimeDependencies,
        *,
        event_observer=None,
    ) -> None:
        self.journal = storage.journal
        self.workspace_id = storage.workspace_id
        self.id_source = lifecycle.id_source
        self.store_session = storage.store_session
        self.runtime_instance_id = runtime.runtime_instance_id
        self.artifacts = storage.artifacts
        self.transitions = lifecycle.transitions
        self.agent_publication = runtime.agent_publication
        self.preparation = runtime.preparation
        self.clock = lifecycle.clock
        self.skill_selection = runtime.skill_selection
        self.preference_loader = runtime.preference_loader
        self.agent_preference_loader = runtime.agent_preference_loader
        self.initialize_context = runtime.initialize_context
        self.computer_request_factory = runtime.computer_request_factory
        self.retry_sleep = runtime.retry_sleep
        self.faults = runtime.faults
        self.mutation = runtime.mutation
        self.change_capture = runtime.change_capture
        self.event_observer = event_observer
        self.activity_observer = None
        self.leaf_runtime_control = NodeSteerService(
            self.journal, workspace_id=self.workspace_id, id_source=self.id_source, clock=self.clock
        )
        self.pause_control = self.transitions.pause_control
        self.replan = lifecycle.replan
        self.inputs = LeafInputRenderer(
            self.artifacts, EffectiveOutputResolver(self.journal, workspace_id=self.workspace_id)
        )
        self.lifecycle = WorkflowTaskLifecycle(self.journal, workspace_id=self.workspace_id)
        self.settlement = NodeSettlement(storage, lifecycle)
        self.frontier = FrontierRunner(self.settlement, self.inputs)
        self._live_node_run_id: str | None = None
        self._live_node_run_ids: set[str] = set()

    @property
    def finalizer(self):
        return self.settlement.finalizer

    @property
    def recovery(self):
        return self.settlement.recovery

    def bind_observer(self, observer) -> None:
        """Attach the workspace's progress and reasoning projection once composed."""
        self.event_observer = self.activity_observer = observer
        self.transitions.bind_activity_observer(observer)

    async def _drive_frontier(
        self, run, revision, entries, *, cancelled_is_user, recover_open_only=False
    ):
        return await self.frontier.run(
            run,
            revision,
            entries,
            drive_node=self._drive_node,
            require_unrevoked=self._require_unrevoked,
            cancelled_is_user=cancelled_is_user,
            recover_open_only=recover_open_only,
        )

    # Driving ------------------------------------------------------------------

    async def run(
        self,
        workflow_run_id: str,
        *,
        cancelled_is_user: bool = True,
        recovery_node_ids: frozenset[str] | None = None,
    ) -> WorkflowRun:
        """Drive every not-yet-completed node in stable order; never reruns completed work."""

        while True:
            settled, resume = await self._run_till_boundary(
                workflow_run_id,
                cancelled_is_user=cancelled_is_user,
                recovery_node_ids=recovery_node_ids,
            )
            if not resume:
                return settled

    async def _run_till_boundary(
        self,
        workflow_run_id: str,
        *,
        cancelled_is_user: bool,
        recovery_node_ids: frozenset[str] | None,
    ):
        admit_new_nodes = recovery_node_ids is None
        run = self.settlement.require_run(workflow_run_id)
        if run.status.terminal:
            return run, False
        if run.status is WorkflowStatus.BLOCKED:
            raise ApplicationError(
                ApplicationErrorCode.NEEDS_RECOVERY,
                "Workflow is blocked; resolve its recovery items first",
            )
        if run.status is WorkflowStatus.PAUSED:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "Workflow is paused; resume it before driving again",
            )
        revision = self.journal.workflows.get_revision(self.workspace_id, run.workflow_revision_id)
        if revision is None:
            raise ApplicationError(
                ApplicationErrorCode.NEEDS_RECOVERY, "Workflow Revision is missing"
            )
        node_defs = {node.node_id: node for node in revision.nodes}
        execution = self.journal.workflows.list_execution_nodes(self.workspace_id, workflow_run_id)
        execution_order = tuple(item.node_id for item in execution)
        node_runs = {
            node.node_id: node
            for node in self.journal.workflows.list_nodes(self.workspace_id, workflow_run_id)
        }
        if set(execution_order) != node_runs.keys() or any(
            item.topology_ordinal != ordinal or item.node_id not in node_defs
            for ordinal, item in enumerate(execution)
        ):
            raise ApplicationError(
                ApplicationErrorCode.NEEDS_RECOVERY, "Workflow execution order is inconsistent"
            )
        # A crash may interrupt the admission barrier after a later sibling was
        # admitted but before an earlier one. Drain/recover the admitted cohort
        # before considering queued nodes, retaining every completed leaf.
        active_reads = tuple(
            (node_defs[node.node_id], node)
            for node in (node_runs[node_id] for node_id in execution_order)
            if node.status is WorkflowStatus.RUNNING
            and node.parallel_read_digest is not None
            and (admit_new_nodes or node.node_run_id in recovery_node_ids)
        )
        if active_reads:
            frontier_outcome = await self._drive_frontier(
                run,
                revision,
                active_reads,
                cancelled_is_user=cancelled_is_user,
                recover_open_only=not admit_new_nodes,
            )
            if frontier_outcome in {"terminal", "blocked"}:
                return self.settlement.require_run(workflow_run_id), False
            if frontier_outcome == "provider_unavailable" and admit_new_nodes:
                previous = self.settlement.finalize_when_all_completed(workflow_run_id)
                settled = self.transitions.complete_drain(workflow_run_id)
                return settled, (
                    previous.status is WorkflowStatus.DRAINING
                    and settled.status is WorkflowStatus.RUNNING
                )
        recovered_read_ids = {node.node_id for _, node in active_reads}
        for node_id in execution_order:
            if not admit_new_nodes and node_id in recovered_read_ids:
                continue
            if admit_new_nodes and self.replan is not None:
                prepared = self.replan.process_signals(workflow_run_id)
                await self.replan.dispatch(prepared)
            run = self.settlement.require_run(workflow_run_id)
            # BLOCKED admits nothing until recovery resolves it, PAUSED waits for
            # the user's resume, and DRAINING settles Active nodes without ever
            # admitting a queued one.
            if run.status.terminal or run.status in (
                WorkflowStatus.BLOCKED,
                WorkflowStatus.PAUSED,
            ):
                break
            node_def = node_defs[node_id]
            node = self._node_for(run, node_def)
            if node.status is WorkflowStatus.COMPLETED:
                continue
            frontier = (
                self.frontier.ready_entries(
                    run, revision, execution_order, node_id, self._nodes_by_id(run)
                )
                if admit_new_nodes
                else ()
            )
            if len(frontier) > 1:
                frontier_outcome = await self._drive_frontier(
                    run, revision, frontier, cancelled_is_user=cancelled_is_user
                )
                if frontier_outcome in {"terminal", "blocked"}:
                    return self.settlement.require_run(workflow_run_id), False
                if frontier_outcome == "provider_unavailable":
                    break
                continue
            if node.status in (WorkflowStatus.FAILED, WorkflowStatus.CANCELLED):
                self.settlement.finalizer.finalize_failure(workflow_run_id, reason="node_failed")
                break
            if not admit_new_nodes and node.node_run_id not in recovery_node_ids:
                continue
            gate = self._pre_admission_gate(run, revision, node_def, node)
            if gate is not None:
                break
            if not await self._drive_serial_node(
                run,
                revision,
                node_def,
                node,
                admit_new_nodes=admit_new_nodes,
                cancelled_is_user=cancelled_is_user,
            ):
                break
        if admit_new_nodes and self.replan is not None:
            prepared = self.replan.process_signals(workflow_run_id)
            await self.replan.dispatch(prepared)
        previous = self.settlement.finalize_when_all_completed(workflow_run_id)
        settled = self.transitions.complete_drain(workflow_run_id)
        return settled, (
            previous.status is WorkflowStatus.DRAINING and settled.status is WorkflowStatus.RUNNING
        )

    async def _drive_serial_node(
        self,
        run,
        revision,
        node_def,
        node,
        *,
        admit_new_nodes,
        cancelled_is_user,
    ):
        workflow_run_id = run.workflow_run_id
        if node.status is WorkflowStatus.QUEUED:
            if run.status is WorkflowStatus.DRAINING:
                return True
            # Early deterministic refusal avoids preparing a Provider that
            # cannot be called. The durable model-request admission seam
            # repeats this lineage-wide check atomically and remains the
            # authority when concurrent callers race this projection.
            workflow_cap = run.budget_snapshot.max_agent_generation_requests
            remaining = (
                workflow_cap
                - self.journal.count_lineage_agent_requests(
                    self.workspace_id, run.effective_lineage_budget_root_run_id
                )
                if workflow_cap is not None
                else None
            )
            if remaining is not None and remaining <= 0:
                self.settlement.finalizer.finalize_failure(
                    workflow_run_id, reason="budget_exhausted"
                )
                return False
            if run.admission_deadline_at is not None and self.clock() > run.admission_deadline_at:
                self.settlement.finalizer.finalize_failure(
                    workflow_run_id, reason="deadline_exceeded"
                )
                return False
            nodes_by_id = self._nodes_by_id(run)
            finite_caps = tuple(
                value
                for value in (
                    node_def.declared_node_max_agent_generation_requests,
                    remaining,
                )
                if value is not None
            )
            cap = min(finite_caps) if finite_caps else None
        else:
            cap = node.effective_node_generation_request_cap
        try:
            if node.status is WorkflowStatus.QUEUED:
                self.inputs.require_ready(run, revision, node_def, nodes_by_id)
            if cancelled_is_user and admit_new_nodes:
                result = await self._drive_node(run, revision, node_def, node, cap)
            else:
                result = await self._drive_node(
                    run,
                    revision,
                    node_def,
                    node,
                    cap,
                    cancelled_is_user=cancelled_is_user,
                    recover_open_only=not admit_new_nodes,
                )
            if result is None or not result.open_boundary:
                self.settlement.require_settled(run, node)
        except ProviderUnavailableError:
            if admit_new_nodes:
                return False
            return True
        except ApplicationError as exc:
            if exc.code is ApplicationErrorCode.NEEDS_RECOVERY:
                # Corrupt durable evidence is a recovery signal, never a
                # fabricated failure mapping.
                raise
            reason = classify_terminal_reason(exc.message)
            if reason == "policy_revoked":
                self.settlement.finalizer.finalize_cancel(workflow_run_id, reason="policy_revoked")
            else:
                self.settlement.finalizer.finalize_failure(
                    workflow_run_id, reason=reason or "preparation_failed"
                )
            return False
        except InjectedFault:
            # A simulated crash leaves durable state exactly as committed;
            # recovery, not a fabricated failure mapping, owns the next step.
            raise
        except Exception:
            if not admit_new_nodes:
                raise
            self.settlement.finalizer.finalize_failure(workflow_run_id, reason="node_failed")
            return False
        return True

    async def recover(
        self,
        workflow_run_id: str,
        *,
        cancelled_is_user: bool = True,
        recovery_node_ids: frozenset[str] | None = None,
    ) -> WorkflowRun:
        """Finish cancel/recovery mappings from durable facts after reconciliation.

        Blocking unknown Tool outcomes keep the run blocked; a resolved
        user-cancel intent closes through the fixed cancellation mapping; an
        ordinary crash path resumes without rerunning completed work.
        """

        run = self.settlement.require_run(workflow_run_id)
        if run.status.terminal:
            return run
        if run.status is WorkflowStatus.PAUSED and not run.pending_terminal_intent:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "Workflow is paused; resume it before driving again",
            )
        nodes = self.journal.workflows.list_nodes(self.workspace_id, workflow_run_id)
        active = tuple(
            node
            for node in nodes
            if node.status in (WorkflowStatus.RUNNING, WorkflowStatus.BLOCKED)
        )
        if not active:
            return await self.run(
                workflow_run_id,
                cancelled_is_user=cancelled_is_user,
                recovery_node_ids=recovery_node_ids,
            )
        revision = self.journal.workflows.get_revision(self.workspace_id, run.workflow_revision_id)
        definitions = {n.node_id: n for n in revision.nodes}
        # A later sibling can own the blocking fact or a committed completion.
        # Inspect the entire active set before resuming or closing the root.
        blocking = any(
            (report := self.settlement.leaf_report(node)) is not None
            and any(item.blocking for item in report.items)
            for node in active
        )
        if blocking or run.pending_terminal_intent == "user_cancel":
            for node in active:
                self.settlement.publish_completed_leaf(run, definitions[node.node_id], node)
        if blocking:
            return self.settlement.finalizer.mark_blocked(
                workflow_run_id, user_cancel=run.pending_terminal_intent == "user_cancel"
            )
        if run.pending_terminal_intent == "user_cancel":
            return self.settlement.finalizer.finalize_cancel(
                workflow_run_id, reason="user_cancelled"
            )
        for node in active:
            if self.transitions.get_node(node.node_run_id).status is WorkflowStatus.BLOCKED:
                self.transitions.resume_blocked_node(node.node_run_id)
        if run.status is WorkflowStatus.BLOCKED:
            if run.pause_requested:
                # Resolve-success under a standing pause returns to draining and
                # never admits queued nodes; the drain settles after Active work.
                self.transitions.resume_blocked_run_to_draining(run.workflow_run_id)
            else:
                self.transitions.resume_blocked_run(run.workflow_run_id)
        return await self.run(
            workflow_run_id,
            cancelled_is_user=cancelled_is_user,
            recovery_node_ids=recovery_node_ids,
        )

    def abandon(self, workflow_run_id: str, *, expected_row_version: int) -> WorkflowRun:
        """Recovery-only abandon of an OCC-current blocked run.

        Running/queued work is rejected towards its owning foreground
        cancellation, and an exact live handle still held by this process is
        rejected outright; liveness is never inferred from missing terminal
        facts or PID absence.
        """

        return WorkflowAbandonService(
            transitions=self.transitions,
            finalizer=self.finalizer,
        ).abandon(
            workflow_run_id,
            expected_row_version=expected_row_version,
            live_node_run_id=next(iter(self._live_node_run_ids), self._live_node_run_id),
        )

    async def _drive_node(
        self,
        run: WorkflowRun,
        revision: WorkflowRevision,
        node_def: AgentNode,
        node: NodeRun,
        cap: int | None,
        *,
        cancelled_is_user: bool = True,
        frontier: ReadFrontier | None = None,
        recover_open_only: bool = False,
    ) -> NodeDriveResult:
        leaf_session_id, leaf_task_run_id = self._ensure_leaf(run, node_def, node)
        hooks = WorkflowLeafHooks(
            self.journal,
            workspace_id=self.workspace_id,
            context=WorkflowLeafContext(
                workflow_run_id=run.workflow_run_id,
                workflow_revision_id=revision.workflow_revision_id,
                node_run_id=node.node_run_id,
                node=node_def,
                leaf_session_id=leaf_session_id,
                leaf_task_run_id=leaf_task_run_id,
                effective_node_generation_request_cap=cap,
                submission_protocol_version=revision.submission_protocol_version,
            ),
            artifacts=self.artifacts,
            transitions=self.transitions,
            id_source=self.id_source,
            clock=self.clock,
            parallel_read_digest=node.parallel_read_digest,
        )
        session = Session(leaf_session_id)
        persistence = SessionPersistence(
            workspace_id=self.workspace_id,
            journal=self.journal,
            store_session=self.store_session,
            id_source=self.id_source,
            model=node_def.resolved_model_ref,
            run_policy=None,
            runtime_instance_id=self.runtime_instance_id,
            artifacts=self.artifacts,
            clock=_ClockAdapter(self.clock),
            skill_selection=self.skill_selection,
            preference_loader=self.preference_loader,
            workflow_leaf=hooks,
            faults=self.faults,
            mutation=self.mutation,
            change_capture=self.change_capture,
        )
        root = self.journal.get_task_run(self.workspace_id, run.root_task_run_id)
        factory = AgentFactory(
            self.preparation,
            self.agent_publication,
            version_id=node_def.agent_definition_ref.version_id,
            session=session,
            task_run_id=leaf_task_run_id,
            invoking_session_id=root.session_id,
            conversation_scope=node_def.conversation_scope,
            resolved_tool_requirements=node_def.resolved_tool_requirements,
            node_access_mode=node_def.access_mode,
            parallel_read_candidate=frontier is not None or node.parallel_read_digest is not None,
            preset_preference=(
                self.agent_preference_loader(node_def.agent_definition_ref.definition_id)
                if self.agent_preference_loader is not None
                else None
            ),
        )
        error_message: str | None = None
        cancelled = False
        attempts = 0
        self._live_node_run_id = node.node_run_id
        self._live_node_run_ids.add(node.node_run_id)
        prepared_to_close = None
        try:
            if self.initialize_context is not None:
                self.initialize_context(session)
            while True:
                attempts += 1
                node = self.transitions.get_node(node.node_run_id)
                leaf = self.journal.get_task_run(self.workspace_id, leaf_task_run_id)
                if node.status is WorkflowStatus.QUEUED and not recover_open_only:
                    persistence.attach(session)
                    if node_def.conversation_scope == "invoking_session":
                        persistence.restore_into(session)
                    generation, sources = self._frozen_generation(revision, node_def)
                    prepared = await prepare_owned(
                        factory.prepare_new,
                        preparation=self.preparation,
                        agent_run_id=self.id_source.new_id("arun"),
                        model=node_def.resolved_model_ref,
                        max_agent_generation_requests=cap,
                        require_enabled=False,
                        generation=generation,
                        settings_sources=sources,
                        computer_request=(
                            self.computer_request_factory(session, hooks.context)
                            if self.computer_request_factory is not None
                            else None
                        ),
                    )
                    prepared_to_close = prepared
                    prepared = self._compose_leaf_runtime(prepared, hooks)
                    prepared_to_close = prepared
                    if frontier is not None:
                        prepared = await frontier.prepare(
                            node_def.node_id,
                            prepared,
                            session,
                            hooks,
                            source_proven=factory.parallel_read_proven,
                        )
                    text = self.inputs.render(run, node_def)
                    drive_options = self._drive_options(run, frontier, cancelled_is_user)
                    if frontier is not None:
                        drive_options.update(frontier=frontier, node_id=node_def.node_id)
                    prepared_to_close = None
                    drive_error = await self._drive(
                        session,
                        text,
                        client_message_id=self._client_message_id(run, node_def, node),
                        prepared=prepared,
                        observer_identity=self._observer_identity(
                            run, node, node_def, leaf_session_id
                        ),
                        steer_scope=(
                            run.workflow_run_id,
                            node.node_run_id,
                            run.workflow_revision_id,
                        ),
                        **drive_options,
                    )
                elif (
                    leaf is not None
                    and leaf.status is TaskRunStatus.OPEN
                    and self.journal.has_open_turn_submission(self.workspace_id, leaf_session_id)
                    and self.settlement.leaf_report(node) is None
                ):
                    # Ordinary crash path: resume the open Turn from frozen evidence.
                    # Recovery resume re-checks one-way revocation of the frozen
                    # Revision and AgentDefinitionVersion before any replay.
                    self._require_unrevoked(revision, node_def)
                    # Bind the Definition's prompt assembler (via the factory)
                    # before restoring, so projection rebuilds never quarantine
                    # the leaf for lack of its prompt owner.
                    persistence.attach(session)
                    segment = self.journal.workflows.current_segment(node.node_run_id)
                    agent_run_id = (
                        segment.agent_run_id if segment is not None else node.agent_run_id
                    )
                    agent_run = self.journal.get_agent_run(self.workspace_id, agent_run_id)
                    if agent_run is None:
                        raise ApplicationError(
                            ApplicationErrorCode.NEEDS_RECOVERY,
                            "Open Workflow turn is missing its AgentRun",
                        )
                    final_committed = has_committed_final_assistant(
                        self.journal, self.workspace_id, leaf_session_id
                    )
                    pause = self.pause_control.pending_signal(leaf_session_id)
                    if final_committed or pause is not None:
                        self._restore_open_leaf(factory, persistence, session, agent_run)
                        drive_error = self._settle_committed_turn(
                            session, persistence, agent_run, final_committed
                        )
                    else:
                        prepared = await prepare_owned(
                            factory.rehydrate,
                            agent_run.snapshot,
                            preparation=self.preparation,
                            agent_run_id=agent_run_id,
                            mechanism_transform=lambda executor: self._compose_leaf_executor(
                                executor, hooks
                            ),
                        )
                        prepared_to_close = prepared
                        persistence.restore_into(session)
                        if node.parallel_read_digest is not None:
                            proof = prove_read_runtime(
                                prepared, session, source_proven=factory.parallel_read_proven
                            )
                            permission = self.journal.get_permission_snapshot_for_run(
                                self.workspace_id, agent_run_id
                            )
                            if (
                                proof != node.parallel_read_digest
                                or permission is None
                                or permission.workspace_root_digest
                                != workspace_root_digest(session.workspace_capability.root)
                            ):
                                raise read_contract_error()
                            if session.workspace_capability is not None:
                                session.workspace_capability = (
                                    session.workspace_capability.model_copy(
                                        update={"read_only": True}
                                    )
                                )
                            prepared = replace(
                                prepared,
                                tool_executor=guard_read_executor(prepared.tool_executor, hooks),
                            )
                        drive_options = self._drive_options(run, frontier, cancelled_is_user)
                        prepared_to_close = None
                        drive_error = await self._drive(
                            session,
                            "",
                            client_message_id=self._client_message_id(run, node_def, node),
                            prepared=prepared,
                            resume=True,
                            observer_identity=self._observer_identity(
                                run, node, node_def, leaf_session_id
                            ),
                            steer_scope=(
                                run.workflow_run_id,
                                node.node_run_id,
                                run.workflow_revision_id,
                            ),
                            **drive_options,
                        )
                elif (
                    not recover_open_only
                    and leaf is not None
                    and leaf.status is TaskRunStatus.OPEN
                    and not self.journal.has_open_turn_submission(
                        self.workspace_id, leaf_session_id
                    )
                    and run.pause_requested is False
                    and (
                        continuation_point := self._pending_continuation(
                            run.workflow_run_id, node.node_run_id
                        )
                    )
                    is not None
                ):
                    # User continuation on the original leaf (P04.1, D02): the
                    # same Session/TaskRun accepts a new Turn/AgentRun and the
                    # successor execution segment; frozen selections, deadline,
                    # budget and revocation re-checks all run at admission.
                    # This is deliberately separate from the crash-resume
                    # branch above, which replays an open Turn.
                    self._require_unrevoked(revision, node_def)
                    # The continuation context is the leaf's durable history:
                    # original goal, committed tool results, interrupted turn
                    # (spec 2.2/3.2.1). Positions continue, never restart.
                    # Narrow projection restore only: the crash-recovery
                    # coordinator owns open-turn re-entry, which a deliberate
                    # pause must not trigger. The log is restored before
                    # attach so the durable writer binds the restored log.
                    session.log = restore_conversation_log(
                        self.journal, self.workspace_id, leaf_session_id
                    )
                    persistence.attach(session)
                    generation, sources = self._frozen_generation(revision, node_def)
                    prepared = await prepare_owned(
                        factory.prepare_new,
                        preparation=self.preparation,
                        agent_run_id=self.id_source.new_id("arun"),
                        model=node_def.resolved_model_ref,
                        max_agent_generation_requests=cap,
                        require_enabled=False,
                        generation=generation,
                        settings_sources=sources,
                        computer_request=(
                            self.computer_request_factory(session, hooks.context)
                            if self.computer_request_factory is not None
                            else None
                        ),
                        # A continuation turn deliberately carries the leaf's
                        # durable history (original goal, committed results);
                        # the fresh-log rule only guards first admissions.
                        allow_history=True,
                    )
                    prepared_to_close = prepared
                    prepared = self._compose_leaf_runtime(prepared, hooks)
                    prepared_to_close = prepared
                    continuation_input = (
                        continuation_point.continuation_input
                        if continuation_point.continuation_target_node_run_id
                        in (None, node.node_run_id)
                        else None
                    )
                    hooks.admission.continuation = SegmentContinuation(
                        command_id=continuation_point.continuation_command_id,
                        input=continuation_input,
                        control_generation=continuation_point.fact.control_generation,
                    )
                    if node.parallel_read_digest is not None:
                        proof = prove_read_runtime(
                            prepared, session, source_proven=factory.parallel_read_proven
                        )
                        segments = self.journal.workflows.segments_for_node(
                            self.workspace_id, node.node_run_id
                        )
                        prior_agent_run_id = (
                            segments[-1].agent_run_id
                            if segments and segments[-1].agent_run_id is not None
                            else node.agent_run_id
                        )
                        permission = self.journal.get_permission_snapshot_for_run(
                            self.workspace_id, prior_agent_run_id
                        )
                        if (
                            proof != node.parallel_read_digest
                            or permission is None
                            or permission.workspace_root_digest
                            != workspace_root_digest(session.workspace_capability.root)
                        ):
                            raise read_contract_error()
                        if session.workspace_capability is not None:
                            session.workspace_capability = session.workspace_capability.model_copy(
                                update={"read_only": True}
                            )
                        prepared = replace(
                            prepared,
                            tool_executor=guard_read_executor(prepared.tool_executor, hooks),
                        )
                    drive_options = self._drive_options(run, frontier, cancelled_is_user)
                    prepared_to_close = None
                    drive_error = await self._drive(
                        session,
                        continuation_input or "继续",
                        client_message_id=continuation_point.continuation_command_id,
                        prepared=prepared,
                        observer_identity=self._observer_identity(
                            run, node, node_def, leaf_session_id
                        ),
                        steer_scope=(
                            run.workflow_run_id,
                            node.node_run_id,
                            run.workflow_revision_id,
                        ),
                        **drive_options,
                    )
                    hooks.admission.continuation = None
                else:
                    drive_error = None
                if drive_error is not None:
                    error_message = drive_error
                if frontier is not None and frontier.parallel:
                    return NodeDriveResult(error_message)
                settled = self.settlement.settle(
                    run.workflow_run_id, node, error_message, cancelled
                )
                if settled != "resume" or recover_open_only or attempts >= _MAX_RESUME_ATTEMPTS:
                    return NodeDriveResult(error_message, recover_open_only and settled == "resume")
        except asyncio.CancelledError:
            if not (cancelled_is_user or self._user_cancel_requested(run.workflow_run_id)) or (
                frontier is not None and frontier.crashed
            ):
                raise
            cancelled = True
            if frontier is None:
                self.settlement.settle(run.workflow_run_id, node, error_message, cancelled)
            return NodeDriveResult(error_message)
        finally:
            self._live_node_run_ids.discard(node.node_run_id)
            self._live_node_run_id = None
            if prepared_to_close is not None:
                await prepared_to_close.aclose()

    def _drive_options(self, run, frontier, cancelled_is_user):
        if frontier is not None:
            return {
                "cancelled_is_user": lambda: (
                    frontier.closes_on_cancel(cancelled_is_user)
                    or self._user_cancel_requested(run.workflow_run_id)
                )
            }
        if not cancelled_is_user:
            return {"cancelled_is_user": self._user_cancel_reader(run)}
        return {}

    def _settle_committed_turn(self, session, persistence, agent_run, final_committed):
        if final_committed:
            try:
                session.finish_turn(FinishReason.STOP)
            except ApplicationError as exc:
                if exc.code is ApplicationErrorCode.NEEDS_RECOVERY:
                    raise
                persistence.synchronize_projection(session)
                if session.log.active_turn_id is not None:
                    session.finish_turn(
                        FinishReason.ERROR,
                        stop_code=AgentStopCode.INTERNAL,
                    )
                self.settlement.finalize_shortcut_metrics(
                    persistence,
                    agent_run.agent_run_id,
                    finish_reason=FinishReason.ERROR,
                    stop_code=AgentStopCode.INTERNAL,
                )
                return exc.message
            else:
                self.settlement.finalize_shortcut_metrics(
                    persistence,
                    agent_run.agent_run_id,
                    finish_reason=FinishReason.STOP,
                )
                return None
        elif session.log.unresolved_call_ids:
            raise ApplicationError(
                ApplicationErrorCode.NEEDS_RECOVERY,
                "Workflow pause requires settled tool call evidence",
            )
        else:
            session.finish_turn(FinishReason.INTERRUPTED, stop_code=AgentStopCode.USER_PAUSE)
            self.settlement.finalize_shortcut_metrics(
                persistence,
                agent_run.agent_run_id,
                finish_reason=FinishReason.INTERRUPTED,
                stop_code=AgentStopCode.USER_PAUSE,
            )
            self.pause_control.clear(session.session_id)
            return None

    def _pending_continuation(self, workflow_run_id: str, node_run_id: str | None = None):
        return pending_continuation(
            self.journal,
            self.workspace_id,
            workflow_run_id,
            node_run_id=node_run_id,
        )

    def _user_cancel_requested(self, workflow_run_id: str) -> bool:
        """The durable user-cancel intent, authoritative over driver identity (D12).

        A driver is created once with ``cancelled_is_user=False`` to keep the
        process-loss recovery boundary; a later explicit user cancel must still
        close the leaf through its normal cancellation path.
        """

        run = self.journal.workflows.get_run(self.workspace_id, workflow_run_id)
        return run is not None and run.pending_terminal_intent == "user_cancel"

    def _user_cancel_reader(self, run):
        """Deferred reader for AgentLoop: evaluated at cancellation time."""

        return lambda: self._user_cancel_requested(run.workflow_run_id)

    def _observer_identity(self, run, node, node_def, leaf_session_id) -> dict | None:
        if self.event_observer is None:
            return None
        return {
            "workflow_run_id": run.workflow_run_id,
            "node_run_id": node.node_run_id,
            "node_id": node_def.node_id,
            "session_id": leaf_session_id,
            "agent_run_id": node.agent_run_id,
        }

    def _observe(self, identity: dict | None, event) -> None:
        """Forward one leaf event to the progress seam; never aborts execution."""

        if self.event_observer is None or identity is None:
            return
        try:
            self.event_observer.node_event(
                event,
                workflow_run_id=identity["workflow_run_id"],
                node_run_id=identity["node_run_id"],
                node_id=identity["node_id"],
                session_id=identity["session_id"],
                agent_run_id=identity["agent_run_id"],
            )
        except Exception:
            # Projection failures are bounded and best-effort by contract.
            return

    async def _drive(
        self,
        session: Session,
        text: str,
        *,
        client_message_id: str,
        prepared,
        resume: bool = False,
        cancelled_is_user: bool | Callable[[], bool] = True,
        frontier: ReadFrontier | None = None,
        node_id: str | None = None,
        observer_identity: dict | None = None,
        steer_scope: tuple[str, str, str] | None = None,
    ) -> str | None:
        runtime_control = (
            self.leaf_runtime_control.scoped(
                workflow_run_id=steer_scope[0],
                node_run_id=steer_scope[1],
                graph_revision_id=steer_scope[2],
            )
            if steer_scope is not None
            else self.leaf_runtime_control
        )
        loop = AgentLoop(
            prepared.provider,
            prepared.model,
            prepared.context_builder,
            id_source=self.id_source,
            clock=_ClockAdapter(self.clock),
            tool_executor=prepared.tool_executor,
            runtime_control=runtime_control,
            pause_control=self.pause_control,
            steering_mode="inject",
            retry_sleep=self.retry_sleep,
            activity_observer=(
                _BoundReasoningObserver(
                    self.activity_observer, dict(observer_identity), session.session_id
                )
                if self.activity_observer is not None and observer_identity is not None
                else None
            ),
        )
        error_message = None
        # The drive-level identity snapshot predates AgentRun creation, so the
        # run id only becomes known here; keep the seam's identity exact (P2.3,
        # P5.1 replaces the snapshot with per-event identity).
        if observer_identity is not None:
            observer_identity["agent_run_id"] = prepared.agent_run_id
        stream = loop.run_task(
            session,
            text,
            client_message_id=client_message_id,
            resume_current_turn=resume,
            prepared=prepared,
            cancelled_is_user=cancelled_is_user,
        )
        try:
            async for event in stream:
                self._observe(observer_identity, event)
                if event.type == "turn.started" and frontier is not None:
                    await frontier.wait_started(node_id)
                if event.type == "error":
                    error_message = event.payload.get("message") or error_message
        except asyncio.CancelledError:
            if frontier is not None:
                # Cancellation at the admission barrier is outside AgentLoop's
                # own awaits. Deliver it to the suspended stream so driver loss
                # still follows its crash path instead of GeneratorExit cleanup.
                try:
                    event = await stream.athrow(asyncio.CancelledError())
                    self._observe(observer_identity, event)
                    async for event in stream:
                        self._observe(observer_identity, event)
                except (StopAsyncIteration, asyncio.CancelledError):
                    pass
            raise
        finally:
            await stream.aclose()
        return error_message

    # Terminal settlement --------------------------------------------------------

    # Admission helpers ----------------------------------------------------------

    def _pre_admission_gate(
        self,
        run: WorkflowRun,
        revision: WorkflowRevision,
        node_def: AgentNode,
        node: NodeRun,
    ) -> str | None:
        """Revocation gate at every not-yet-started node admission."""

        if node.status is not WorkflowStatus.QUEUED:
            return None
        if not self._is_revoked(revision, node_def):
            if self.transitions.access_guard is not None and node_def.access_mode == "write":
                from morrow.application.workflows.planning_features import ReadOnlyNodeConflict

                try:
                    self.transitions.access_guard(run, (node_def,))
                except ReadOnlyNodeConflict:
                    self.transitions.request_pause(run.workflow_run_id, reason="node_boundary")
                    return "read_only"
            return None
        # The finalizer cancels the queued node in the same transaction as the
        # run/root closure, so no cancellable intermediate state exists.
        self.settlement.finalizer.finalize_cancel(run.workflow_run_id, reason="policy_revoked")
        return "policy_revoked"

    def _is_revoked(self, revision: WorkflowRevision, node_def: AgentNode) -> bool:
        return (
            self.journal.workflows.get_revocation(self.workspace_id, revision.workflow_revision_id)
            is not None
            or self.journal.agent_definitions.get_revocation(
                self.workspace_id, node_def.agent_definition_ref.version_id
            )
            is not None
        )

    def _require_unrevoked(self, revision: WorkflowRevision, node_def: AgentNode) -> None:
        if self._is_revoked(revision, node_def):
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "policy_revoked: the frozen Revision or AgentDefinitionVersion was revoked",
            )

    def _ensure_leaf(self, run: WorkflowRun, node_def: AgentNode, node: NodeRun) -> tuple[str, str]:
        if node_def.conversation_scope == "invoking_session":
            root = self.journal.get_task_run(self.workspace_id, run.root_task_run_id)
            if root is None:
                raise ApplicationError(
                    ApplicationErrorCode.NEEDS_RECOVERY,
                    "Workflow invoking root TaskRun is missing",
                )
            return root.session_id, root.task_run_id
        owned = self._leaf_ownership(node.node_run_id)
        if owned is not None:
            return owned
        session_id = self.id_source.new_id("ses")
        task_run_id = self.id_source.new_id("task")
        stamp = self.clock()
        self.lifecycle.create_leaf(
            node.node_run_id,
            DurableSession(
                session_id=session_id,
                workspace_id=self.workspace_id,
                created_at=stamp,
                updated_at=stamp,
            ),
            DurableTaskRun(
                task_run_id=task_run_id,
                session_id=session_id,
                workspace_id=self.workspace_id,
                purpose=TaskRunPurpose.WORKFLOW_NODE,
                created_at=stamp,
                updated_at=stamp,
            ),
        )
        return session_id, task_run_id

    @staticmethod
    def _client_message_id(run: WorkflowRun, node_def: AgentNode, node: NodeRun) -> str:
        if node_def.conversation_scope == "invoking_session":
            if run.invoking_client_message_id is None:
                raise ApplicationError(
                    ApplicationErrorCode.NEEDS_RECOVERY,
                    "Direct Workflow client-message binding is missing",
                )
            return run.invoking_client_message_id
        return f"workflow:{node.node_run_id}"

    def _leaf_ownership(self, node_run_id: str) -> tuple[str, str] | None:
        return self.journal.workflows.get_leaf_ownership(self.workspace_id, node_run_id)

    def _nodes_by_id(self, run: WorkflowRun) -> dict[str, NodeRun]:
        nodes = self.journal.workflows.list_nodes(self.workspace_id, run.workflow_run_id)
        return {node.node_id: node for node in nodes}

    def _compose_leaf_runtime(self, prepared, hooks: WorkflowLeafHooks):
        """Inject mechanism tools and freeze Coder bash to the native sandbox."""

        return replace(
            prepared, tool_executor=self._compose_leaf_executor(prepared.tool_executor, hooks)
        )

    def _compose_leaf_executor(self, executor, hooks):
        if executor is None:
            return None
        node = hooks.context.node
        isolation = executor.expected_process_isolation
        patch_required = any(
            contract.kind == "ImplementationPatch" and contract.required_for_node_completion
            for contract in node.output_contracts
        )
        has_bash = "bash" in executor.tool_set.tools
        if patch_required and has_bash and isolation is ProcessIsolation.HOST:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "uncapturable_host_bash: complete ImplementationPatch cannot use Host-mode bash",
            )
        if patch_required and has_bash:
            isolation = ProcessIsolation.NATIVE_SANDBOX
        self._attach_delivery_boundary(hooks, executor)
        registry = ToolRegistry()
        for tool in executor.tool_set.tools.values():
            registry.register(tool)
        registry.register(
            make_submit_node_result_tool(
                hooks.output_committer,
                node.output_contracts,
                protocol_version=hooks.context.submission_protocol_version,
            )
        )
        return executor.with_tool_set(registry.snapshot(), isolation=isolation)

    def _attach_delivery_boundary(self, hooks, executor) -> None:
        """Delivery files are read through the node's own frozen workspace boundary."""

        files = self.mutation.files if self.mutation is not None else None
        policy = executor.capability_policy
        read = executor.tool_set.tools.get("read")
        workspace = policy.workspace if policy is not None else None
        if (
            workspace is None
            or workspace.workspace_id != self.workspace_id
            or files is None
            or files.resolver.root != workspace.root
            or read is None
            or read.runtime_contract is None
            or read.runtime_contract.intent_kind is not OperationKind.WORKSPACE_READ
        ):
            hooks.output_committer.delivery_files = None
            hooks.output_committer.authorize_delivery_read = None
            return

        def authorize(path: str) -> None:
            intent = OperationIntent(kind=OperationKind.WORKSPACE_READ, relative_paths=(path,))
            if policy.evaluate(intent).verdict is not PolicyVerdict.ALLOW:
                raise ToolExecutionError(
                    ToolErrorCode.PERMISSION_DENIED, f"此节点无权读取交付文件：{path}"
                )

        hooks.output_committer.delivery_files = files
        hooks.output_committer.authorize_delivery_read = authorize

    def _frozen_generation(self, revision: WorkflowRevision, node_def: AgentNode):
        from morrow.application.workflows.frozen_selections import revision_selections

        frozen = revision_selections(self.journal, revision)
        item = next(
            (row for row in frozen if row.node_id == node_def.node_id),
            None,
        )
        if item is None:
            return None, None
        from morrow.core.agent_runs import SettingSource
        from morrow.core.models import GenerationOptions

        scope = {
            "node": "explicit",
            "agent": "explicit",
            "session_snapshot": "session",
            "adapter_default": "adapter",
        }[item.generation_source]
        return (
            GenerationOptions(reasoning_effort=item.resolved_generation),
            {"generation": SettingSource(scope=scope, revision=0)},
        )

    def _restore_open_leaf(self, factory, persistence, session, agent_run):
        try:
            validate_frozen_runtime_evidence(agent_run.snapshot)
            factory.bind_recovery_prompt(agent_run.snapshot)
            persistence.restore_into(session)
        except (
            AgentDefinitionAdmissionError,
            AgentRunPreparationError,
            ConversationLogError,
            ValueError,
        ):
            raise ApplicationError(
                ApplicationErrorCode.NEEDS_RECOVERY, "Open Workflow turn evidence is inconsistent"
            ) from None
        if (
            session.health is not SessionHealth.OK
            or not session.log.has_active_turn
            or persistence.current_agent_run_id != agent_run.agent_run_id
        ):
            raise ApplicationError(
                ApplicationErrorCode.NEEDS_RECOVERY, "Open Workflow turn needs recovery"
            )

    def _node_for(self, run: WorkflowRun, node_def: AgentNode) -> NodeRun:
        nodes = self.journal.workflows.list_nodes(self.workspace_id, run.workflow_run_id)
        return next(node for node in nodes if node.node_id == node_def.node_id)


class _BoundReasoningObserver:
    """Binds one leaf drive's identity to the activity reasoning seam."""

    def __init__(self, activity_observer, identity: dict, session_id: str) -> None:
        self._observer = activity_observer
        self._identity = identity
        self._session_id = session_id

    def reasoning_delta(self, *, turn_id: str, attempt_ordinal: int, fragment: str) -> None:
        self._observer.leaf_reasoning(
            self._identity,
            session_id=self._session_id,
            turn_id=turn_id,
            attempt_ordinal=attempt_ordinal,
            fragment=fragment,
        )

    def tool_observation(self, **fact) -> None:
        self._observer.leaf_tool_observation(self._identity, self._session_id, fact)

    def tool_output(self, *, call_id: str, text: str) -> None:
        self._observer.leaf_tool_output(self._identity, self._session_id, call_id, text)

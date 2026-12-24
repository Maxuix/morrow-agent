"""Read-only Workflow/Node projections for inspection; no business state here."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from morrow.application.workflows.builtins import resolve_builtin_placeholders
from morrow.application.workflows.outputs import EffectiveOutputResolver
from morrow.core.artifacts import ArtifactMetadata
from morrow.core.contracts import ExecutionSegmentIdentity
from morrow.core.domain import DurableTaskRun, TaskOutcome
from morrow.core.execution_pause import WorkflowPausePoint
from morrow.core.workflows.contracts import ArtifactBinding
from morrow.core.workflows.definitions import WorkflowRevision
from morrow.core.workflows.runs import NodeRun, WorkflowArtifactImport, WorkflowRun, WorkflowStatus

#: Frozen execution-projection states for one node (BUG-GUI-002, P02).
NODE_EXECUTION_STATES = ("running", "pausing", "paused", "resuming", "needs_recovery")


@dataclass(frozen=True)
class NodeExecutionView:
    """Per-node execution projection, separate from the business NodeRun status.

    ``None`` (not projected) means the GUI falls back to the business status:
    terminal/queued nodes never carry an execution state, so a paused parent
    run can never paint a finished node as paused. While a pause is accepted,
    the state is derived from the node's OWN segments; the run-level pause
    point only supplies lifecycle/generation/reason.
    """

    state: str
    segment_id: str | None = None
    control_generation: int | None = None
    reason: str | None = None
    settled_at: datetime | None = None


def project_node_execution(
    *,
    run: WorkflowRun,
    node: NodeRun,
    segments: tuple[ExecutionSegmentIdentity, ...],
    pause_point: WorkflowPausePoint | None,
) -> NodeExecutionView | None:
    """Shared node execution projection for run views and plan admission."""
    if node.status in (
        WorkflowStatus.COMPLETED,
        WorkflowStatus.FAILED,
        WorkflowStatus.CANCELLED,
        WorkflowStatus.QUEUED,
    ):
        return None
    if node.status is WorkflowStatus.BLOCKED:
        return NodeExecutionView(state="needs_recovery")
    if node.status is not WorkflowStatus.RUNNING:
        return None
    lifecycle = pause_point.fact.lifecycle if pause_point is not None else None
    latest = segments[-1] if segments else None
    if (
        pause_point is not None
        and pause_point.continuation_command_id is not None
        and pause_point.cancel_command_id is None
        and lifecycle in {"suspended", "resumed"}
        and not run.pause_requested
        and latest is not None
        and latest.status == "interrupted"
    ):
        return NodeExecutionView(
            state="resuming",
            segment_id=latest.segment_id,
            control_generation=pause_point.fact.control_generation,
            reason=latest.pause_reason or pause_point.fact.reason,
            settled_at=pause_point.fact.suspended_at,
        )
    pause_accepted = (
        run.pause_requested
        or run.status is WorkflowStatus.DRAINING
        or lifecycle in ("requested", "quiescing", "suspended")
    )
    if not pause_accepted:
        return NodeExecutionView(state="running")
    generation = pause_point.fact.control_generation if pause_point is not None else None
    reason = pause_point.fact.reason if pause_point is not None else None
    if latest is None:
        # A pause was accepted but the node has no segment row: the barrier
        # cannot prove where the turn parks; invite recovery, never guess.
        return NodeExecutionView(state="needs_recovery")
    if latest.status == "active" or lifecycle in ("requested", "quiescing"):
        return NodeExecutionView(state="pausing", control_generation=generation, reason=reason)
    if latest.status == "interrupted" and lifecycle == "suspended":
        return NodeExecutionView(
            state="paused",
            segment_id=latest.segment_id,
            control_generation=generation,
            reason=latest.pause_reason or reason,
            settled_at=(
                (pause_point.fact.suspended_at if pause_point is not None else None)
                or (pause_point.updated_at if pause_point is not None else None)
            ),
        )
    # Contradictory segment facts (e.g. a completed segment under a running
    # node) can never be projected as a coherent pause state.
    return NodeExecutionView(state="needs_recovery")


def node_execution_wire(view: NodeExecutionView | None) -> dict | None:
    if view is None:
        return None
    return {
        "state": view.state,
        "segment_id": view.segment_id,
        "control_generation": view.control_generation,
        "reason": view.reason,
        "settled_at": view.settled_at.isoformat() if view.settled_at is not None else None,
    }


@dataclass(frozen=True)
class WorkflowNodeView:
    node: NodeRun
    output_bindings: tuple[ArtifactBinding, ...]
    artifacts: tuple[ArtifactMetadata, ...]
    approval_pending: bool = False
    agent_generation_request_count: int = 0
    execution: NodeExecutionView | None = None


@dataclass(frozen=True)
class WorkflowEffectiveOutputView:
    node_id: str
    output_slot: str
    binding: ArtifactBinding
    artifact: ArtifactMetadata | None
    inherited: bool


@dataclass(frozen=True)
class WorkflowRunView:
    run: WorkflowRun
    revision: WorkflowRevision
    nodes: tuple[WorkflowNodeView, ...]
    input_artifacts: tuple[ArtifactMetadata, ...]
    agent_generation_request_count: int
    lineage_agent_generation_request_count: int
    inherited_artifacts: tuple[WorkflowArtifactImport, ...]
    effective_outputs: tuple[WorkflowEffectiveOutputView, ...]
    usage_availability: str
    terminal_outcome: TaskOutcome | None
    actionable_status: str | None
    root_task: DurableTaskRun | None
    continuation_input_undelivered: bool = False
    pending_replan_count: int = 0


@dataclass(frozen=True)
class WorkflowRunRecoveryView:
    """Minimum authoritative context needed to compose run recovery."""

    workflow_run_id: str
    session_id: str


@dataclass(frozen=True)
class AgentDefinitionView:
    definition_id: str
    source: object | None
    source_revision: int | None
    origin: str
    head: object | None
    published_version: object | None
    revoked: bool
    desired_ahead_of_published: bool


@dataclass(frozen=True)
class WorkflowDefinitionView:
    workflow_definition_id: str
    source: object | None
    source_revision: int | None
    origin: str
    head: object | None
    published_revision: WorkflowRevision | None
    revoked: bool
    desired_ahead_of_published: bool


@dataclass(frozen=True)
class WorkflowRevisionView:
    revision: WorkflowRevision
    revoked: bool


@dataclass(frozen=True)
class AgentDefinitionVersionView:
    version: object
    revoked: bool


class WorkflowQueryService:
    """Minimum projection needed to inspect a run, its nodes and its Artifacts."""

    def __init__(
        self,
        journal,
        *,
        workspace_id: str,
        agent_sources=None,
        workflow_sources=None,
        agent_builtins=(),
        workflow_builtins=(),
    ) -> None:
        self.journal = journal
        self.workspace_id = workspace_id
        self.agent_sources = agent_sources
        self.workflow_sources = workflow_sources
        self.agent_builtins = {item.definition_id: item for item in agent_builtins}
        self.workflow_builtins = {item.workflow_definition_id: item for item in workflow_builtins}
        self.outputs = EffectiveOutputResolver(journal, workspace_id=workspace_id)

    def list_runs(self, *, limit: int = 100, after: str | None = None) -> tuple[WorkflowRun, ...]:
        return self.list_run_page(limit=limit, after=after)[0]

    def list_run_page(self, *, limit, after=None, session_id=None):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("query limit must be between 1 and 100")
        runs = self.journal.workflows.list_runs(
            self.workspace_id, limit=limit + 1, after=after, session_id=session_id
        )
        cursor = runs[limit - 1].workflow_run_id if len(runs) > limit else None
        return runs[:limit], cursor

    def list_agent_definitions(
        self, *, limit: int = 100, after: str | None = None
    ) -> tuple[AgentDefinitionView, ...]:
        self._validate_limit(limit)
        desired, source_revision = self._desired_agents()
        page = self.journal.agent_definitions.definition_page(
            self.workspace_id,
            desired.keys() | self.agent_builtins.keys(),
            after=after,
            limit=limit,
        )
        views = []
        for identity, head, version, revocation in page:
            source = self.agent_builtins.get(identity) or desired.get(identity)
            builtin = identity in self.agent_builtins
            views.append(
                AgentDefinitionView(
                    definition_id=identity,
                    source=source,
                    source_revision=0 if builtin else source_revision,
                    origin="builtin" if builtin else "user",
                    head=head,
                    published_version=version,
                    revoked=revocation is not None,
                    desired_ahead_of_published=bool(
                        source is not None
                        and (head is None or head.source_hash != source.content_hash)
                    ),
                )
            )
        return tuple(views)

    def get_agent_definition(self, definition_id: str) -> AgentDefinitionView | None:
        desired, source_revision = self._desired_agents()
        source = self.agent_builtins.get(definition_id) or desired.get(definition_id)
        head = self.journal.agent_definitions.get_head(self.workspace_id, definition_id)
        version = (
            self.journal.agent_definitions.get_version(self.workspace_id, head.version_id)
            if head is not None
            else None
        )
        if source is None and head is None:
            versions = self.journal.agent_definitions.list_versions(self.workspace_id)
            version = next(
                (item for item in versions if item.source.definition_id == definition_id), None
            )
            if version is None:
                return None
        origin = "builtin" if definition_id in self.agent_builtins else "user"
        return AgentDefinitionView(
            definition_id=definition_id,
            source=source,
            source_revision=0 if origin == "builtin" else source_revision,
            origin=origin,
            head=head,
            published_version=version,
            revoked=bool(
                version
                and self.journal.agent_definitions.get_revocation(
                    self.workspace_id, version.version_id
                )
            ),
            desired_ahead_of_published=bool(
                source is not None and (head is None or head.source_hash != source.content_hash)
            ),
        )

    def get_agent_version(self, version_id: str) -> AgentDefinitionVersionView | None:
        version = self.journal.agent_definitions.get_version(self.workspace_id, version_id)
        if version is None:
            return None
        return AgentDefinitionVersionView(
            version=version,
            revoked=bool(
                self.journal.agent_definitions.get_revocation(self.workspace_id, version_id)
            ),
        )

    def list_workflow_definitions(
        self, *, limit: int = 100, after: str | None = None
    ) -> tuple[WorkflowDefinitionView, ...]:
        self._validate_limit(limit)
        desired, source_revision = self._desired_workflows()
        page = self.journal.workflows.definition_page(
            self.workspace_id,
            desired.keys() | self.workflow_builtins.keys(),
            after=after,
            limit=limit,
        )
        views = []
        for identity, head, revision, revocation in page:
            source = self.workflow_builtins.get(identity) or desired.get(identity)
            builtin = identity in self.workflow_builtins
            if builtin:
                source = resolve_builtin_placeholders(source, self.journal, self.workspace_id)
            views.append(
                WorkflowDefinitionView(
                    workflow_definition_id=identity,
                    source=source,
                    source_revision=0 if builtin else source_revision,
                    origin="builtin" if builtin else "user",
                    head=head,
                    published_revision=revision,
                    revoked=revocation is not None,
                    desired_ahead_of_published=bool(
                        source is not None
                        and (head is None or head.source_hash != source.content_hash)
                    ),
                )
            )
        return tuple(views)

    def get_workflow_definition(self, definition_id: str) -> WorkflowDefinitionView | None:
        desired, source_revision = self._desired_workflows()
        source = self.workflow_builtins.get(definition_id) or desired.get(definition_id)
        if definition_id in self.workflow_builtins:
            source = resolve_builtin_placeholders(source, self.journal, self.workspace_id)
        head = self.journal.workflows.get_head(self.workspace_id, definition_id)
        revision = (
            self.journal.workflows.get_revision(self.workspace_id, head.workflow_revision_id)
            if head is not None
            else None
        )
        if source is None and head is None:
            revisions = self.journal.workflows.list_revisions(self.workspace_id)
            revision = next(
                (item for item in revisions if item.workflow_definition_id == definition_id), None
            )
            if revision is None:
                return None
        origin = "builtin" if definition_id in self.workflow_builtins else "user"
        return WorkflowDefinitionView(
            workflow_definition_id=definition_id,
            source=source,
            source_revision=0 if origin == "builtin" else source_revision,
            origin=origin,
            head=head,
            published_revision=revision,
            revoked=bool(
                revision
                and self.journal.workflows.get_revocation(
                    self.workspace_id, revision.workflow_revision_id
                )
            ),
            desired_ahead_of_published=bool(
                source is not None and (head is None or head.source_hash != source.content_hash)
            ),
        )

    def list_workflow_revisions(
        self,
        *,
        workflow_definition_id: str | None = None,
        limit: int = 100,
        after: str | None = None,
    ) -> tuple[WorkflowRevisionView, ...]:
        self._validate_limit(limit)
        return tuple(
            WorkflowRevisionView(revision, revocation is not None)
            for revision, revocation in self.journal.workflows.published_revision_page(
                self.workspace_id,
                definition_id=workflow_definition_id,
                after=after,
                limit=limit,
            )
        )

    def get_run_view(self, workflow_run_id: str) -> WorkflowRunView | None:
        repo = self.journal.workflows
        facts = repo.get_run_with_revision(self.workspace_id, workflow_run_id)
        if facts is None:
            return None
        run, revision = facts
        pause_point = repo.execution_pause.latest_pause_point(
            self.workspace_id, owner="workflow_run", owner_id=workflow_run_id
        )
        node_runs = repo.list_nodes(self.workspace_id, workflow_run_id)
        outputs, imports = self.outputs.resolve_run(workflow_run_id)
        artifact_ids = {binding.artifact_id for binding in run.input_artifacts}
        artifact_ids.update(binding.artifact_id for binding, _ in outputs.values())
        artifacts = self.journal.get_artifacts(self.workspace_id, artifact_ids)
        effective_outputs = []
        node_outputs = {}
        for declared in revision.nodes:
            for slot in declared.output_contracts:
                output = outputs.get((declared.node_id, slot.slot))
                if output is None:
                    continue
                binding, inherited = output
                item = WorkflowEffectiveOutputView(
                    node_id=declared.node_id,
                    output_slot=slot.slot,
                    binding=binding,
                    artifact=artifacts.get(binding.artifact_id),
                    inherited=inherited,
                )
                effective_outputs.append(item)
                node_outputs.setdefault(item.node_id, []).append(item)
        inputs = tuple(
            artifacts[binding.artifact_id]
            for binding in run.input_artifacts
            if binding.artifact_id in artifacts
        )
        counts = self.journal.node_agent_request_counts(self.workspace_id, workflow_run_id)
        segments_by_node = repo.segments_for_run(self.workspace_id, workflow_run_id)
        node_agent_run_ids: dict[str, tuple[str, ...]] = {}
        for node in node_runs:
            seg_runs = tuple(
                dict.fromkeys(
                    seg.agent_run_id
                    for seg in segments_by_node.get(node.node_run_id, ())
                    if seg.agent_run_id is not None
                )
            )
            if seg_runs:
                node_agent_run_ids[node.node_run_id] = seg_runs
            elif node.agent_run_id is not None:
                node_agent_run_ids[node.node_run_id] = (node.agent_run_id,)
            else:
                node_agent_run_ids[node.node_run_id] = ()
        approval_runs = self.journal.awaiting_approval_runs(
            self.workspace_id,
            {
                agent_run_id
                for node in node_runs
                if node.status is WorkflowStatus.RUNNING
                for agent_run_id in node_agent_run_ids[node.node_run_id]
            },
        )
        nodes = []
        for node in node_runs:
            finalized = node_outputs.get(node.node_id, ())
            node_segments = segments_by_node.get(node.node_run_id, ())
            latest_segment = node_segments[-1] if node_segments else None
            nodes.append(
                WorkflowNodeView(
                    node=node,
                    output_bindings=tuple(item.binding for item in finalized),
                    artifacts=tuple(
                        item.artifact for item in finalized if item.artifact is not None
                    ),
                    approval_pending=node.status is WorkflowStatus.RUNNING
                    and any(
                        agent_run_id in approval_runs
                        for agent_run_id in node_agent_run_ids[node.node_run_id]
                    ),
                    agent_generation_request_count=counts.get(node.node_run_id, 0),
                    execution=project_node_execution(
                        run=run,
                        node=node,
                        segments=(latest_segment,) if latest_segment else (),
                        pause_point=pause_point,
                    ),
                )
            )
        return WorkflowRunView(
            run=run,
            revision=revision,
            nodes=tuple(nodes),
            input_artifacts=inputs,
            agent_generation_request_count=sum(counts.values()),
            lineage_agent_generation_request_count=self.journal.count_lineage_agent_requests(
                self.workspace_id, run.effective_lineage_budget_root_run_id
            ),
            inherited_artifacts=imports,
            effective_outputs=tuple(effective_outputs),
            usage_availability=self._usage_availability(nodes, node_agent_run_ids),
            terminal_outcome=self._terminal_outcome(run),
            actionable_status=self._actionable_status(run),
            root_task=self.journal.get_task_run(self.workspace_id, run.root_task_run_id),
            pending_replan_count=(
                sum(
                    proposal.status == "pending"
                    for proposal in repo.list_replan_proposals(self.workspace_id, workflow_run_id)
                )
                if run.status is WorkflowStatus.PAUSED
                else 0
            ),
            continuation_input_undelivered=bool(
                pause_point and pause_point.continuation_input_undelivered
            ),
        )

    def get_run_recovery_view(self, workflow_run_id: str) -> WorkflowRunRecoveryView | None:
        run = self.journal.workflows.get_run(self.workspace_id, workflow_run_id)
        if run is None:
            return None
        root = self.journal.get_task_run(self.workspace_id, run.root_task_run_id)
        if root is None:
            raise ValueError("Workflow root TaskRun is missing")
        return WorkflowRunRecoveryView(workflow_run_id=workflow_run_id, session_id=root.session_id)

    def get_node_view(self, node_run_id: str) -> WorkflowNodeView | None:
        node = self.journal.workflows.get_node(self.workspace_id, node_run_id)
        if node is None:
            return None
        run = self.journal.workflows.get_run(self.workspace_id, node.workflow_run_id)
        revision = self.journal.workflows.get_revision(self.workspace_id, run.workflow_revision_id)
        declared = next(item for item in revision.nodes if item.node_id == node.node_id)
        outputs = tuple(
            binding
            for slot in declared.output_contracts
            if (binding := self.outputs.resolve(node.workflow_run_id, node.node_id, slot.slot))
            is not None
        )
        artifacts = tuple(
            metadata
            for metadata in (
                self.journal.get_artifact(self.workspace_id, item.artifact_id) for item in outputs
            )
            if metadata is not None
        )
        pause_point = self.journal.workflows.execution_pause.latest_pause_point(
            self.workspace_id, owner="workflow_run", owner_id=node.workflow_run_id
        )
        node_segments = (
            self.journal.workflows.segments_for_node(self.workspace_id, node.node_run_id)
            if node.node_run_id
            else ()
        )
        return WorkflowNodeView(
            node=node,
            output_bindings=outputs,
            artifacts=artifacts,
            approval_pending=self._approval_pending(node, segments=node_segments),
            agent_generation_request_count=self.journal.count_node_agent_requests(
                self.workspace_id, node.node_run_id
            ),
            execution=project_node_execution(
                run=run,
                node=node,
                segments=node_segments,
                pause_point=pause_point,
            ),
        )

    def _approval_pending(self, node: NodeRun, *, segments=None) -> bool:
        """True while a running node waits on an unconsumed Approval.

        During a drain this is the projection that explains why the Workflow
        stays draining: the node is neither blocked nor finished.
        """

        if node.status is not WorkflowStatus.RUNNING:
            return False
        if segments is None:
            segments = self.journal.workflows.segments_for_node(self.workspace_id, node.node_run_id)
        agent_run_ids = {seg.agent_run_id for seg in segments if seg.agent_run_id is not None}
        if not agent_run_ids and node.agent_run_id is not None:
            agent_run_ids = {node.agent_run_id}
        if not agent_run_ids:
            return False
        return bool(self.journal.awaiting_approval_runs(self.workspace_id, agent_run_ids))

    @staticmethod
    def _actionable_status(run: WorkflowRun) -> str | None:
        if run.status is WorkflowStatus.BLOCKED:
            return "resolve unknown Tool evidence, then resume or abandon this blocked Workflow"
        if run.status is WorkflowStatus.DRAINING:
            return "draining: in-flight nodes settle first, then the Workflow pauses"
        if run.status is WorkflowStatus.PAUSED:
            return "paused: resume with `morrow workflow resume` to continue"
        return None

    def _desired_agents(self):
        if self.agent_sources is None:
            return {}, None
        document = self.agent_sources.load(self.workspace_id)
        return {item.definition_id: item for item in document.definitions}, document.revision

    def _desired_workflows(self):
        if self.workflow_sources is None:
            return {}, None
        document = self.workflow_sources.load(self.workspace_id)
        return (
            {item.workflow_definition_id: item for item in document.definitions},
            document.revision,
        )

    def _usage_availability(
        self, nodes, node_agent_run_ids: dict[str, tuple[str, ...]] | None = None
    ) -> str:
        if node_agent_run_ids is not None:
            admitted = {
                agent_run_id
                for item in nodes
                for agent_run_id in node_agent_run_ids.get(item.node.node_run_id, ())
            }
        else:
            admitted = {
                item.node.agent_run_id for item in nodes if item.node.agent_run_id is not None
            }
        available = self.journal.available_agent_usage(self.workspace_id, admitted)
        return "available" if admitted and admitted == available else "unavailable"

    def _terminal_outcome(self, run):
        if not run.status.terminal:
            return None
        return self.journal.workflow_task_outcome(
            self.workspace_id, run.root_task_run_id, run.workflow_run_id
        )

    @staticmethod
    def _validate_limit(limit):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("query limit must be between 1 and 100")

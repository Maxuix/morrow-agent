"""Wire leaf Turn admission and output settlement to the shared AgentLoop."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from morrow.application.artifacts import ArtifactService
from morrow.application.execution_pause import ExecutionPauseService
from morrow.application.workflows.leaf_outputs import LeafOutputCommitter
from morrow.application.workflows.outputs import EffectiveOutputResolver
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.domain import (
    TaskRunStatus,
)
from morrow.core.workflows.contracts import (
    SUBMIT_SCHEMA_VERSION,
    ArtifactBinding,
    ContractRef,
)
from morrow.core.workflows.definitions import AgentNode
from morrow.core.workflows.runs import WorkflowStatus


@dataclass(frozen=True)
class WorkflowLeafContext:
    """Frozen identity of the single NodeRun one leaf Turn belongs to."""

    workflow_run_id: str
    workflow_revision_id: str
    node_run_id: str
    node: AgentNode
    leaf_session_id: str
    leaf_task_run_id: str
    effective_node_generation_request_cap: int | None
    submission_protocol_version: int = SUBMIT_SCHEMA_VERSION


@dataclass(frozen=True)
class SegmentContinuation:
    """Accepted continuation facts carried into the next Turn admission."""

    command_id: str
    input: str | None = None
    control_generation: int | None = None


class LeafTurnAdmission:
    def __init__(
        self,
        journal,
        *,
        workspace_id: str,
        context: WorkflowLeafContext,
        transitions,
        id_source,
        clock: Callable[[], datetime],
        parallel_read_digest: str | None = None,
        continuation: SegmentContinuation | None = None,
    ) -> None:
        self.journal = journal
        self.workspace_id = workspace_id
        self.context = context
        self.transitions = transitions
        self.pause_service = ExecutionPauseService(
            journal, workspace_id=workspace_id, clock=clock, id_source=id_source
        )
        self.id_source = id_source
        self.clock = clock
        self.outputs = EffectiveOutputResolver(journal, workspace_id=workspace_id)
        self.parallel_read_digest = parallel_read_digest
        self.read_contract_drift = False
        self.continuation = continuation
        self.active_agent_run_id: str | None = None

    def check_turn_admission_in_txn(self, txn, prepared_spec) -> tuple[str, ...]:
        """Frozen-evidence admission: revocation gates, never the mutable head."""

        ctx = self.context
        revision = txn.workflows.get_revision(self.workspace_id, ctx.workflow_revision_id)
        if revision is None:
            raise ApplicationError(
                ApplicationErrorCode.INVALID, "Workflow revision is missing for the admitted node"
            )
        run = txn.workflows.get_run(self.workspace_id, ctx.workflow_run_id)
        if run is None or run.workflow_revision_id != ctx.workflow_revision_id:
            raise ApplicationError(
                ApplicationErrorCode.INVALID, "Workflow run binding is inconsistent"
            )
        # The single authoritative admission gate (runtime contracts C2/C3):
        # Pause and queued→running have exactly one winner because both the
        # pause command and this recheck commit in authoritative transactions.
        # A pause rejection is a control outcome, never a node failure.
        if run.pause_requested or run.status not in (
            WorkflowStatus.QUEUED,
            WorkflowStatus.RUNNING,
        ):
            raise ApplicationError(
                ApplicationErrorCode.CONFLICT,
                "paused: the Workflow pause fact is set; admission is closed",
            )
        if self.transitions.access_guard is not None and ctx.node.access_mode == "write":
            self.transitions.access_guard(run, (ctx.node,))
        if txn.workflows.list_replan_signals(
            self.workspace_id, run.workflow_run_id, pending_only=True
        ):
            raise ApplicationError(
                ApplicationErrorCode.CONFLICT,
                "paused: unconsumed ReplanSignal closes node admission",
            )
        owner = txn.workflows.active_for_root(self.workspace_id, run.root_task_run_id)
        if owner is None or owner.workflow_run_id != run.workflow_run_id:
            raise ApplicationError(
                ApplicationErrorCode.CONFLICT,
                "Workflow root ownership moved before node admission",
            )
        execution_ids = {
            item.node_id
            for item in txn.workflows.list_execution_nodes(self.workspace_id, run.workflow_run_id)
        }
        if ctx.node.node_id not in execution_ids:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "Workflow node is outside the immutable execution set",
            )
        if run.admission_deadline_at is not None and self.clock() > run.admission_deadline_at:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "deadline_exceeded: Workflow admission deadline reached",
            )
        workflow_cap = run.budget_snapshot.max_agent_generation_requests
        if workflow_cap is not None:
            remaining = workflow_cap - txn.count_lineage_agent_requests(
                self.workspace_id, run.effective_lineage_budget_root_run_id
            )
            if remaining <= 0:
                raise ApplicationError(
                    ApplicationErrorCode.INVALID,
                    "budget_exhausted: Workflow lineage budget is exhausted",
                )
        if ctx.node.conversation_scope == "invoking_session":
            root = txn.get_task_run(self.workspace_id, run.root_task_run_id)
            session = txn.get_session(self.workspace_id, ctx.leaf_session_id)
            if (
                root is None
                or session is None
                or ctx.leaf_task_run_id != run.root_task_run_id
                or root.session_id != ctx.leaf_session_id
                or session.current_task_run_id != root.task_run_id
                or root.status is not TaskRunStatus.OPEN
                or root.row_version != run.invoking_root_row_version
                or run.invoking_client_message_id is None
            ):
                raise ApplicationError(
                    ApplicationErrorCode.INVALID,
                    "Direct Workflow Turn admission facts changed; the bound root is no longer current",
                )
        if txn.workflows.get_revocation(self.workspace_id, ctx.workflow_revision_id) is not None:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "policy_revoked: the frozen Workflow revision was revoked",
            )
        ref = ctx.node.agent_definition_ref
        if txn.agent_definitions.get_revocation(self.workspace_id, ref.version_id) is not None:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "policy_revoked: the frozen AgentDefinitionVersion was revoked",
            )
        version = txn.agent_definitions.get_version(self.workspace_id, ref.version_id)
        if version is None or (
            version.source.definition_id,
            version.content_hash,
        ) != (ref.definition_id, ref.content_hash):
            raise ApplicationError(
                ApplicationErrorCode.INVALID, "Workflow node Agent evidence is inconsistent"
            )
        spec = prepared_spec
        if (
            spec is None
            or spec.definition_ref != ref
            or spec.provider_runtime.model != ctx.node.resolved_model_ref
            or spec.conversation_session_id != ctx.leaf_session_id
            or spec.max_agent_generation_requests != ctx.effective_node_generation_request_cap
        ):
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "Workflow leaf preparation does not match the frozen Revision node",
            )
        return version.source.skill_version_ids

    def bind_node_inputs_in_txn(self, txn) -> None:
        """Bind declared inputs inside the authoritative admission transaction.

        Binding inputs and admitting the node are one atomic step (runtime
        contract C2), so a Pause can never land between them. Replay of an
        identical set is a no-op through the journal's immutable-binding rule.
        """

        ctx = self.context
        node = txn.workflows.get_node(self.workspace_id, ctx.node_run_id)
        if node is None or node.status is not WorkflowStatus.QUEUED:
            return
        run = txn.workflows.get_run(self.workspace_id, ctx.workflow_run_id)
        if run is None:
            raise ApplicationError(
                ApplicationErrorCode.NEEDS_RECOVERY, "Workflow run is missing for the admitted node"
            )
        for binding in ctx.node.input_bindings:
            if binding.source == "workflow_input":
                source = run.input_artifacts[0]
                bound = ArtifactBinding(
                    name=binding.input_name,
                    artifact_id=source.artifact_id,
                    contract=source.contract,
                )
            else:
                ref = binding.node_output
                produced = self.outputs.resolve(ctx.workflow_run_id, ref.node_id, ref.output_slot)
                if produced is None:
                    raise ApplicationError(
                        ApplicationErrorCode.NEEDS_RECOVERY,
                        f"node {ctx.node.node_id} is not ready: input {binding.input_name} has "
                        "no bound producer Artifact",
                    )
                bound = ArtifactBinding(
                    name=binding.input_name,
                    artifact_id=produced.artifact_id,
                    contract=ContractRef(
                        kind=binding.accepts.kind, version=binding.accepts.version
                    ),
                )
            txn.workflows.bind_artifact(
                self.workspace_id,
                ctx.workflow_run_id,
                bound,
                node_run_id=ctx.node_run_id,
                direction="input",
            )

    def create_turn_in_txn(self, txn, turn) -> None:
        """Create the leaf's durable Turn row inside the submission transaction.

        First admission keeps the strict workflow guard (queued node). A
        continuation Turn on a running node validates instead that the turn
        carries exactly the accepted continuation command bound to the run's
        suspended pause cycle; the successor segment then binds atomically in
        the same transaction (P04.1). The storage-layer relaxation lives in
        this lane-owned hook, not in the shared journal.
        """

        ctx = self.context
        if self.continuation is None:
            txn.create_workflow_turn(self.workspace_id, ctx.node_run_id, turn)
            return
        self.pause_service.create_workflow_continuation_turn(txn, ctx.node_run_id, turn)

    def admit_node_in_txn(self, txn, *, agent_run_id: str, turn_id: str | None = None) -> None:
        """Bind node admission or continuation segments inside Turn admission.

        The WorkflowTransitionService remains the sole writer; nested
        transactions join this Turn admission transaction. A queued node takes
        the first-admission path (leaf references plus its first execution
        segment); a running node takes the continuation path, which keeps the
        historical ``NodeRun.agent_run_id`` binding untouched and appends the
        successor execution segment atomically with the new Turn/AgentRun
        (P02/P04, spec 3.2.1).
        """

        ctx = self.context
        self.active_agent_run_id = agent_run_id
        current = self.transitions.get_node(ctx.node_run_id)
        if current is not None and current.status is not WorkflowStatus.QUEUED:
            self._admit_continuation_segment_in_txn(txn, agent_run_id=agent_run_id, turn_id=turn_id)
            self.transitions.mark_run_running(ctx.workflow_run_id)
            return
        self.transitions.admit_node(
            ctx.node_run_id,
            conversation_session_id=ctx.leaf_session_id,
            leaf_task_run_id=ctx.leaf_task_run_id,
            agent_run_id=agent_run_id,
            effective_node_generation_request_cap=ctx.effective_node_generation_request_cap,
            parallel_read_digest=self.parallel_read_digest,
        )
        self._bind_first_segment_in_txn(txn, agent_run_id=agent_run_id, turn_id=turn_id)
        self.transitions.mark_run_running(ctx.workflow_run_id)

    def _bind_first_segment_in_txn(self, txn, *, agent_run_id: str, turn_id: str | None) -> None:
        """Bind the node's first execution segment idempotently (P02.3)."""
        ctx = self.context
        if txn.workflows.first_segment(self.workspace_id, ctx.node_run_id) is not None:
            return
        now = self.clock()
        from morrow.core.workflows.segments import WorkflowNodeSegment

        txn.workflows.append_segment(
            WorkflowNodeSegment(
                segment_id=self.id_source.new_id("seg"),
                workspace_id=self.workspace_id,
                workflow_run_id=ctx.workflow_run_id,
                node_run_id=ctx.node_run_id,
                ordinal=1,
                leaf_session_id=ctx.leaf_session_id,
                leaf_task_run_id=ctx.leaf_task_run_id,
                agent_run_id=agent_run_id,
                turn_id=turn_id,
                status="active",
                created_at=now,
                updated_at=now,
            )
        )

    def _admit_continuation_segment_in_txn(
        self, txn, *, agent_run_id: str, turn_id: str | None
    ) -> None:
        """Accept the successor execution segment inside the continuation Turn txn."""

        ctx = self.context
        continuation = self.continuation
        if continuation is None:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "a running node only admits continuation Turns with accepted continuation facts",
            )
        from morrow.application.execution_pause import accept_continuation_in_txn

        accept_continuation_in_txn(
            txn,
            workspace_id=self.workspace_id,
            command_id=continuation.command_id,
            workflow_run_id=ctx.workflow_run_id,
            node_run_id=ctx.node_run_id,
            leaf_session_id=ctx.leaf_session_id,
            leaf_task_run_id=ctx.leaf_task_run_id,
            agent_run_id=agent_run_id,
            turn_id=turn_id,
            expected_control_generation=continuation.control_generation,
            continuation_input=continuation.input,
            clock=self.clock,
            new_segment_id=lambda: self.id_source.new_id("seg"),
        )

    def check_request_admission(self) -> None:
        """Deadline gate at the durable purpose=agent request-admission seam."""

        if self.read_contract_drift:
            from morrow.application.workflows.parallel import read_contract_error

            raise read_contract_error()
        run = self.journal.workflows.get_run(self.workspace_id, self.context.workflow_run_id)
        if (
            run is not None
            and run.admission_deadline_at is not None
            and self.clock() > run.admission_deadline_at
        ):
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "deadline_exceeded: Workflow admission deadline reached",
            )

    # Terminal commit ----------------------------------------------------------


class WorkflowLeafHooks:
    def __init__(
        self,
        journal,
        *,
        workspace_id: str,
        context: WorkflowLeafContext,
        artifacts: ArtifactService,
        transitions,
        id_source,
        clock: Callable[[], datetime],
        parallel_read_digest: str | None = None,
        continuation: SegmentContinuation | None = None,
    ) -> None:
        self.context = context
        self.admission = LeafTurnAdmission(
            journal,
            workspace_id=workspace_id,
            context=context,
            transitions=transitions,
            id_source=id_source,
            clock=clock,
            parallel_read_digest=parallel_read_digest,
            continuation=continuation,
        )
        self.output_committer = LeafOutputCommitter(self.admission, artifacts)

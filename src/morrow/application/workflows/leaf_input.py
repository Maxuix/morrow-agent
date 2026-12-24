"""Validate and render the explicit inputs of a Workflow leaf."""

from __future__ import annotations

from morrow.application.workflows.outputs import EffectiveOutputResolver
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.workflows.contracts import (
    parse_workflow_payload,
    render_workflow_handoff,
)
from morrow.core.workflows.definitions import AgentNode, WorkflowRevision
from morrow.core.workflows.runs import NodeRun, WorkflowRun, WorkflowStatus


class LeafInputRenderer:
    def __init__(self, artifacts, outputs: EffectiveOutputResolver):
        self.artifacts = artifacts
        self.outputs = outputs

    def require_ready(
        self,
        run: WorkflowRun,
        revision: WorkflowRevision,
        node_def: AgentNode,
        nodes_by_id: dict[str, NodeRun],
    ) -> None:
        """Readiness is derived from the frozen graph and durable bindings.

        Every incoming-edge predecessor must be completed and every declared
        node-output input must already be bound to its producer's Artifact.
        A control-only edge orders nodes without inventing an Artifact. The
        serial order plus the fixed failure mapping make a violation here a
        durable-state inconsistency, never an optional-node skip.
        """

        for edge in revision.edges:
            if edge.to_node_id != node_def.node_id:
                continue
            predecessor = nodes_by_id.get(edge.from_node_id)
            if predecessor is None:
                # A missing child NodeRun denotes immutable inherited Past.
                continue
            if predecessor.status is not WorkflowStatus.COMPLETED:
                raise ApplicationError(
                    ApplicationErrorCode.NEEDS_RECOVERY,
                    f"node {node_def.node_id} is not ready: predecessor "
                    f"{edge.from_node_id} is {predecessor.status.value}",
                )
        for binding in node_def.input_bindings:
            if binding.source == "workflow_input":
                continue
            ref = binding.node_output
            if self.outputs.resolve(run.workflow_run_id, ref.node_id, ref.output_slot) is None:
                raise ApplicationError(
                    ApplicationErrorCode.NEEDS_RECOVERY,
                    f"node {node_def.node_id} is not ready: input {binding.input_name} has "
                    "no bound producer Artifact",
                )

    def render(self, run: WorkflowRun, node_def: AgentNode) -> str:
        """Leaf input: its Node Task Contract plus the explicitly bound Artifacts.

        No other leaf's ConversationLog and no unbound Artifact is ever read.
        """

        from morrow.core.workflows.contracts import TaskContract

        def workflow_input():
            source = run.input_artifacts[0]
            stored = self.artifacts.get(source.artifact_id)
            read = self.artifacts.read(source.artifact_id, max_bytes=stored.byte_size)
            return self._format_contract(TaskContract.model_validate_json(read.content))

        if node_def.conversation_scope == "invoking_session":
            return workflow_input()

        parts = [self._format_contract(node_def.task_contract)]
        if run.origin_session_id is not None and not any(
            binding.source == "workflow_input" for binding in node_def.input_bindings
        ):
            parts.append("Confirmed workflow task:\n" + workflow_input())
        per_input_budget = min(8192, 24576 // max(1, len(node_def.input_bindings)))
        for binding in node_def.input_bindings:
            if binding.source == "workflow_input":
                parts.append(f"Bound Workflow input '{binding.input_name}':\n" + workflow_input())
                continue
            ref = binding.node_output
            produced = self.outputs.resolve(run.workflow_run_id, ref.node_id, ref.output_slot)
            if produced is None:
                raise ApplicationError(
                    ApplicationErrorCode.NEEDS_RECOVERY,
                    f"node {node_def.node_id} input {binding.input_name} is missing",
                )
            stored = self.artifacts.get(produced.artifact_id)
            read = self.artifacts.read(produced.artifact_id, max_bytes=stored.byte_size)
            kind = produced.contract.kind
            if kind == "TaskContract":
                payload = TaskContract.model_validate_json(read.content)
            else:
                payload = parse_workflow_payload(kind, read.content)
            rendered = render_workflow_handoff(
                payload,
                artifact_id=produced.artifact_id,
                source_node_id=ref.node_id,
                output_slot=ref.output_slot,
                max_chars=per_input_budget,
            )
            parts.append(
                f"Bound input '{binding.input_name}' "
                f"(node '{ref.node_id}' slot '{ref.output_slot}'):\n{rendered}"
            )
        if run.correction:
            parts.append("User correction for this rerun:\n" + run.correction.instructions)
        return "\n\n".join(parts)

    @staticmethod
    def _format_contract(contract) -> str:
        parts = [contract.objective]
        if contract.scope:
            parts.append("Scope:\n" + "\n".join(f"- {item}" for item in contract.scope))
        if contract.constraints:
            parts.append("Constraints:\n" + "\n".join(f"- {item}" for item in contract.constraints))
        return "\n\n".join(parts)

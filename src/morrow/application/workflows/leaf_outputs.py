"""Publication, terminal outputs and Task settlement for one Workflow leaf."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from morrow.application.artifacts import ArtifactService
from morrow.application.tasks import TaskOutcomeAssembler
from morrow.application.workflows.artifacts import ensure_workflow_payload
from morrow.application.workflows.capture import CHANGE_CAPTURE_ROLE, VALIDATION_REPORT_ROLE
from morrow.application.workflows.deliveries import (
    DeliveryError,
    WorkflowDeliveryReader,
    describe_deliveries,
    marker_payload,
    publish_delivery_snapshots,
    read_submission_marker,
    write_submission_marker,
)
from morrow.application.workflows.evidence import text_result_from_assistant
from morrow.application.workflows.submit import (
    delivery_request_payload,
    parse_submitted_payload,
    submission_digest,
)
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.artifacts import ArtifactError, ArtifactErrorCode, ArtifactState
from morrow.core.domain import (
    TASK_TRANSITION_ID_PREFIX,
    ArtifactReference,
    DurableTaskRunTransition,
    TaskOutcomeTrigger,
    TaskRunStatus,
)
from morrow.core.faults import InjectedFault
from morrow.core.models import FinishReason
from morrow.core.store import StorageError
from morrow.core.workflows.contracts import (
    CAPTURE_OUTPUT_KINDS,
    CAPTURE_SCHEMA_VERSION,
    SUBMISSION_OUTPUT_KINDS,
    SUBMIT_NODE_RESULT_NAME,
    ArtifactBinding,
    ChangeCapture,
    ContractRef,
    ImplementationPatch,
    NodeSubmissionMarker,
    TestReport,
    TestReportItem,
    capture_artifact_id,
    node_output_artifact_id,
    node_submission_artifact_id,
)
from morrow.core.workflows.replan import ReplanRequest, ReplanSignal
from morrow.runtime.conversation import TurnTerminalRecord
from morrow.runtime.tools import ToolErrorCode, ToolExecutionError

if TYPE_CHECKING:
    from morrow.application.workflows.leaf import LeafTurnAdmission


def _node_segment_agent_run_ids(journal, workspace_id: str, node_run) -> tuple[str, ...]:
    """Ordered unique AgentRun IDs for one NodeRun across all segments."""
    segments = journal.workflows.segments_for_node(workspace_id, node_run.node_run_id)
    agent_run_ids: list[str] = []
    for seg in segments:
        if (
            seg.workflow_run_id != node_run.workflow_run_id
            or seg.node_run_id != node_run.node_run_id
        ):
            raise ApplicationError(
                ApplicationErrorCode.NEEDS_RECOVERY,
                "Workflow node execution segment binding is inconsistent",
            )
        if seg.agent_run_id is not None and seg.agent_run_id not in agent_run_ids:
            agent_run_ids.append(seg.agent_run_id)
    if node_run.agent_run_id is not None and node_run.agent_run_id not in agent_run_ids:
        raise ApplicationError(
            ApplicationErrorCode.NEEDS_RECOVERY,
            "Workflow node execution segments do not include the initial AgentRun",
        )
    return tuple(agent_run_ids)


class LeafOutputCommitter:
    def __init__(self, admission: LeafTurnAdmission, artifacts: ArtifactService) -> None:
        self.admission = admission
        self.journal = admission.journal
        self.workspace_id = admission.workspace_id
        self.context = admission.context
        self.id_source = admission.id_source
        self.clock = admission.clock
        self.artifacts = artifacts
        self.delivery_files = None
        self.authorize_delivery_read: Callable[[str], None] | None = None

    def prepare_terminal_outputs(self) -> tuple[ArtifactBinding, ...]:
        """Publish every required TextResult from the durable final Assistant message.

        Runs after the final Assistant commit and before the terminal transaction;
        replay-safe through the deterministic ``(node_run_id, output_slot)`` identity.
        A known Artifact failure becomes one bounded application error so the
        existing AgentLoop error path can close the leaf as failed.
        """

        if self.admission.read_contract_drift:
            from morrow.application.workflows.parallel import read_contract_error

            raise read_contract_error()
        try:
            return self._prepare_required_outputs()
        except ApplicationError:
            raise
        except InjectedFault:
            # A crash stays a crash; recovery replays the committer from
            # durable facts instead of manufacturing a failure mapping.
            raise
        except Exception as exc:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                f"output_contract_unsatisfied: {exc}",
            ) from None

    def submit_node_result(
        self,
        arguments,
        *,
        call_id: str | None = None,
        agent_run_id: str | None = None,
    ) -> tuple[dict[str, object], tuple[ArtifactReference, ...]]:
        """Validate and publish one submission for this NodeRun.

        Files are verified before their byte-exact snapshots are published, and
        the submission marker is written last. A completed identical request is
        answered from its marker without reading the workspace again.
        """

        ctx = self.context
        protocol_version = ctx.submission_protocol_version
        if arguments.schema_version != protocol_version:
            raise ToolExecutionError(ToolErrorCode.INVALID_ARGUMENTS, "unsupported schema_version")
        declared = {
            contract.slot: contract
            for contract in ctx.node.output_contracts
            if contract.kind in SUBMISSION_OUTPUT_KINDS
        }
        parsed: dict[str, object] = {}
        for slot, raw in arguments.outputs.items():
            contract = declared.get(slot)
            if contract is None:
                raise ToolExecutionError(
                    ToolErrorCode.INVALID_ARGUMENTS,
                    f"undeclared structured slot '{slot}'",
                )
            if not isinstance(raw, dict):
                raise ToolExecutionError(
                    ToolErrorCode.INVALID_ARGUMENTS,
                    f"slot '{slot}' payload must be an object",
                )
            parsed[slot] = parse_submitted_payload(contract.kind, raw, slot=slot)
        missing = sorted(
            slot
            for slot, contract in declared.items()
            if contract.required_for_node_completion and slot not in parsed
        )
        if missing:
            raise ToolExecutionError(
                ToolErrorCode.INVALID_ARGUMENTS,
                "required structured slots are missing: " + ",".join(missing),
            )
        self._require_in_scope_evidence(arguments.evidence_refs)
        deliverables = self._declared_deliverables(arguments)
        request_payload = delivery_request_payload(deliverables)
        digest = submission_digest(
            parsed,
            arguments.summary,
            arguments.evidence_refs,
            arguments.replan,
            request_payload,
        )
        marker_id = node_submission_artifact_id(ctx.node_run_id)
        recorded = self._replay_submission(marker_id, digest)
        if recorded is not None:
            return recorded
        reads = self._read_deliveries(deliverables) if request_payload else ()
        execution_id = (
            self._submission_execution_id(call_id, agent_run_id=agent_run_id)
            if agent_run_id is not None
            else self._submission_execution_id(call_id)
        )
        try:
            marker = NodeSubmissionMarker(
                schema_version=protocol_version,
                digest=digest,
                slots=tuple(sorted(parsed)),
                replan=arguments.replan.model_dump(mode="json") if arguments.replan else None,
                deliverables=describe_deliveries(reads, node_run_id=ctx.node_run_id),
                tool_execution_id=execution_id,
            )
            payload_bytes = marker_payload(marker)
            artifact_ids = [marker_id]
            artifact_ids.extend(node_output_artifact_id(ctx.node_run_id, slot) for slot in parsed)
            for item in marker.deliverables:
                artifact_ids.append(item.artifact_id)
                artifact_ids.extend(resource.artifact_id for resource in item.resources)

            def publish(_):
                receipt = self._replay_submission(marker_id, digest)
                if receipt is not None:
                    return receipt
                for slot, payload in parsed.items():
                    ensure_workflow_payload(
                        self.artifacts,
                        payload,
                        session_id=ctx.leaf_session_id,
                        task_run_id=ctx.leaf_task_run_id,
                        artifact_id=node_output_artifact_id(ctx.node_run_id, slot),
                        producer_node_run_id=ctx.node_run_id,
                        output_slot=slot,
                    )
                publish_delivery_snapshots(
                    self.artifacts,
                    reads,
                    marker.deliverables,
                    session_id=ctx.leaf_session_id,
                    task_run_id=ctx.leaf_task_run_id,
                    tool_execution_id=execution_id,
                )
                write_submission_marker(
                    self.artifacts,
                    payload_bytes,
                    node_run_id=ctx.node_run_id,
                    session_id=ctx.leaf_session_id,
                    task_run_id=ctx.leaf_task_run_id,
                )
                return None

            replay = self.artifacts.transact_workflow_publication(artifact_ids, publish)
            if replay is not None:
                return replay
        except DeliveryError as exc:
            raise ToolExecutionError(ToolErrorCode.PUBLISH_FAILED, str(exc)) from None
        except ArtifactError as exc:
            if exc.code is ArtifactErrorCode.CONFLICT:
                raise ToolExecutionError(
                    ToolErrorCode.CONFLICT,
                    "a conflicting structured submission already exists for this node",
                ) from None
            raise ToolExecutionError(ToolErrorCode.PUBLISH_FAILED, exc.message) from None
        except StorageError as exc:
            raise ToolExecutionError(ToolErrorCode.PUBLISH_FAILED, exc.message) from None
        return self._submission_receipt(
            marker, digest=digest, reused=False
        ), self._marker_snapshot_refs(marker)

    def _replay_submission(self, marker_id, digest):
        stored = self.artifacts.get(marker_id)
        if stored is None or stored.state is not ArtifactState.AVAILABLE:
            return None
        recorded = read_submission_marker(self.artifacts, node_run_id=self.context.node_run_id)
        if recorded is None:
            raise ToolExecutionError(
                ToolErrorCode.PUBLISH_FAILED, "the recorded submission of this node cannot be read"
            )
        if recorded.digest != digest:
            raise ToolExecutionError(
                ToolErrorCode.CONFLICT,
                "a conflicting structured submission already exists for this node",
            )
        return self._submission_receipt(
            recorded, digest=digest, reused=True
        ), self._marker_snapshot_refs(recorded)

    def _marker_snapshot_refs(self, marker: NodeSubmissionMarker) -> tuple[ArtifactReference, ...]:
        """The submission marker and every delivered byte it names.

        The submitting ToolExecution owns all of them, so the durable reference
        scan (Doctor/Cleanup) sees real ownership instead of a JSON id alone.
        """

        refs: list[ArtifactReference] = []
        seen: set[tuple[str, str]] = set()
        marker_ref = (
            node_submission_artifact_id(self.context.node_run_id),
            "submission_marker",
        )
        seen.add(marker_ref)
        refs.append(ArtifactReference(artifact_id=marker_ref[0], role=marker_ref[1]))
        for item in marker.deliverables:
            candidates = [(item.artifact_id, "delivery")]
            candidates.extend(
                (resource.artifact_id, "delivery_resource") for resource in item.resources
            )
            for identity, role in candidates:
                if (identity, role) in seen:
                    continue
                seen.add((identity, role))
                refs.append(ArtifactReference(artifact_id=identity, role=role))
        return tuple(refs)

    def _declared_deliverables(self, arguments) -> dict:
        """Reject a delivery slot this node never declared."""

        requested = arguments.deliverables
        if not requested:
            return {}
        declared = {contract.slot for contract in self.context.node.output_contracts}
        for slot in requested:
            if slot not in declared:
                raise ToolExecutionError(
                    ToolErrorCode.INVALID_ARGUMENTS,
                    f"undeclared delivery slot '{slot}'",
                )
        return dict(requested)

    def _read_deliveries(self, deliverables) -> tuple:
        if self.delivery_files is None or self.authorize_delivery_read is None:
            raise ToolExecutionError(
                ToolErrorCode.PERMISSION_DENIED, "此节点没有工作区文件读取权限，无法登记交付文件"
            )
        reader = WorkflowDeliveryReader(
            self.delivery_files,
            workspace_id=self.workspace_id,
            authorize_read=self.authorize_delivery_read,
        )
        try:
            return reader.read_all(deliverables)
        except DeliveryError as exc:
            raise ToolExecutionError(ToolErrorCode.INVALID_ARGUMENTS, str(exc)) from None

    def _submission_execution_id(
        self, call_id: str | None, *, agent_run_id: str | None = None
    ) -> str | None:
        """The submitting ToolExecution in the current AgentRun, when visible."""

        if not call_id:
            return None
        try:
            current_agent_run_id = self._resolve_current_agent_run_id(preferred=agent_run_id)
        except ApplicationError:
            return None
        if not current_agent_run_id:
            return None
        executions = self.journal.list_executions(
            self.workspace_id, agent_run_id=current_agent_run_id
        )
        for item in executions:
            if item.call_id == call_id and item.tool_name == SUBMIT_NODE_RESULT_NAME:
                return item.tool_execution_id
        return None

    def _resolve_current_agent_run_id(self, *, preferred: str | None = None) -> str | None:
        ctx = self.context
        node_run = self.journal.workflows.get_node(self.workspace_id, ctx.node_run_id)
        if (
            node_run is None
            or node_run.workflow_run_id != ctx.workflow_run_id
            or node_run.agent_run_id is None
        ):
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "Workflow node AgentRun binding is missing or inconsistent",
            )
        agent_run_ids = _node_segment_agent_run_ids(self.journal, self.workspace_id, node_run)
        if preferred is not None:
            return preferred if preferred in agent_run_ids else None
        active_seg = self.journal.workflows.current_segment(ctx.node_run_id)
        if active_seg is not None and active_seg.agent_run_id is not None:
            return active_seg.agent_run_id
        if (
            self.admission.active_agent_run_id
            and self.admission.active_agent_run_id in agent_run_ids
        ):
            return self.admission.active_agent_run_id
        return agent_run_ids[-1] if agent_run_ids else None

    def _submission_receipt(self, marker: NodeSubmissionMarker, *, digest: str, reused: bool):
        receipt: dict[str, object] = {
            "submitted": True,
            "digest": digest,
            "reused": reused,
        }
        receipt["deliverables"] = [
            {
                "slot": item.slot,
                "path": item.path,
                "name": item.name,
                "mime": item.mime,
                "artifact_id": item.artifact_id,
                "byte_size": item.byte_size,
            }
            for item in marker.deliverables
        ]
        return receipt

    def _require_in_scope_evidence(self, refs: tuple[str, ...]) -> None:
        if not refs:
            return
        ctx = self.context
        node_executions = self._node_executions()
        executions = {item.tool_execution_id for item in node_executions}
        execution_artifacts = {
            reference.artifact_id
            for execution in node_executions
            for reference in execution.artifact_refs
        }
        for ref in refs:
            if ref.startswith("tex_"):
                if ref not in executions:
                    raise ToolExecutionError(
                        ToolErrorCode.INVALID_ARGUMENTS,
                        "evidence_refs must name ToolExecutions from this node",
                    )
                continue
            if ref.startswith("art_"):
                stored = self.artifacts.get(ref)
                if stored is None or not (
                    stored.producer_node_run_id == ctx.node_run_id or ref in execution_artifacts
                ):
                    raise ToolExecutionError(
                        ToolErrorCode.INVALID_ARGUMENTS,
                        "evidence_refs must name Artifacts from this node",
                    )
                continue
            raise ToolExecutionError(
                ToolErrorCode.INVALID_ARGUMENTS,
                "evidence_refs must be Artifact or ToolExecution identifiers",
            )

    def _node_executions(self):
        """Return all ToolExecutions owned by this NodeRun across its execution segments."""

        ctx = self.context
        node_run = self.journal.workflows.get_node(self.workspace_id, ctx.node_run_id)
        if (
            node_run is None
            or node_run.workflow_run_id != ctx.workflow_run_id
            or node_run.agent_run_id is None
        ):
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "Workflow node AgentRun binding is missing or inconsistent",
            )
        agent_run_ids = _node_segment_agent_run_ids(self.journal, self.workspace_id, node_run)
        ordered = []
        seen_ids: set[str] = set()
        for agent_run_id in agent_run_ids:
            for item in self.journal.list_executions(self.workspace_id, agent_run_id=agent_run_id):
                if item.tool_execution_id in seen_ids:
                    continue
                seen_ids.add(item.tool_execution_id)
                ordered.append(item)
        return tuple(ordered)

    def _prepare_required_outputs(self) -> tuple[ArtifactBinding, ...]:
        ctx = self.context
        bindings = []
        for contract in ctx.node.output_contracts:
            if not contract.required_for_node_completion:
                continue
            if contract.kind == "TextResult":
                bindings.append(self._commit_text_result(contract))
            elif contract.kind in CAPTURE_OUTPUT_KINDS:
                bindings.append(self._commit_capture_slot(contract))
            elif contract.kind in SUBMISSION_OUTPUT_KINDS:
                bindings.append(self._commit_submission_slot(contract))
            else:
                raise ApplicationError(
                    ApplicationErrorCode.INVALID,
                    f"output_contract_unsatisfied: unsupported kind {contract.kind}",
                )
        return tuple(bindings)

    def _commit_text_result(self, contract) -> ArtifactBinding:
        record_id, text = self._final_assistant()
        result = text_result_from_assistant(record_id, text)
        return self._bind_payload(contract, result)

    def _commit_submission_slot(self, contract) -> ArtifactBinding:
        ctx = self.context
        marker = self.artifacts.get(node_submission_artifact_id(ctx.node_run_id))
        artifact_id = node_output_artifact_id(ctx.node_run_id, contract.slot)
        stored = self.artifacts.get(artifact_id)
        if marker is None or marker.state is not ArtifactState.AVAILABLE or stored is None:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "output_contract_unsatisfied: required structured submission is missing",
            )
        return ArtifactBinding(
            name=contract.slot,
            artifact_id=artifact_id,
            contract=ContractRef(kind=contract.kind, version=contract.version),
        )

    def _commit_capture_slot(self, contract) -> ArtifactBinding:
        executions = self._node_executions()
        if contract.kind == "ImplementationPatch":
            payload = self._implementation_patch(executions)
        else:
            payload = self._aggregate_test_report(executions)
        return self._bind_payload(contract, payload)

    def _implementation_patch(self, executions) -> ImplementationPatch:
        refs: list[str] = []
        paths: list[str] = []
        complete = True
        omissions: list[str] = []
        writes_known = False
        seen: set[str] = set()

        def note_omission(reason: str) -> None:
            nonlocal complete
            complete = False
            if reason and reason not in omissions:
                omissions.append(reason)

        def consume(artifact_id: str) -> None:
            if artifact_id in seen:
                return
            seen.add(artifact_id)
            refs.append(artifact_id)
            stored = self.artifacts.get(artifact_id)
            if stored is None or stored.state is not ArtifactState.AVAILABLE:
                note_omission("change_capture_missing")
                return
            read = self.artifacts.read(artifact_id, max_bytes=stored.byte_size)
            capture = ChangeCapture.model_validate_json(read.content)
            paths.append(capture.path)
            if not capture.content_complete:
                note_omission(capture.omission_reason or "structural_manifest")

        for execution in executions:
            fact_paths: list[str] = []
            if execution.facts is not None:
                fact_paths.extend(item.relative_path for item in execution.facts.files)
            fact_paths.extend(item.relative_path for item in execution.intent.file_evidence)
            if fact_paths:
                writes_known = True
            for reference in execution.artifact_refs:
                if reference.role == CHANGE_CAPTURE_ROLE:
                    consume(reference.artifact_id)
            for path in dict.fromkeys(fact_paths):
                expected = capture_artifact_id(
                    execution.tool_execution_id,
                    CHANGE_CAPTURE_ROLE,
                    CAPTURE_SCHEMA_VERSION,
                    path=path,
                )
                stored = self.artifacts.get(expected)
                if stored is not None and stored.state is ArtifactState.AVAILABLE:
                    consume(expected)
                elif expected not in seen:
                    note_omission("change_capture_missing")
        if writes_known and not refs:
            note_omission("change_capture_missing")
        all_paths = tuple(dict.fromkeys(paths))
        all_refs = tuple(dict.fromkeys(refs))
        omitted_refs = 0
        if len(all_refs) > 64:
            omitted_refs = len(all_refs) - 64
            all_refs = all_refs[:64]
            note_omission(f"change_refs_truncated:{omitted_refs}_omitted")
        omitted_paths = 0
        if len(all_paths) > 256:
            omitted_paths = len(all_paths) - 256
            all_paths = all_paths[:256]
            note_omission(f"changed_paths_truncated:{omitted_paths}_omitted")
        return self._fit_implementation_patch(
            all_paths, all_refs, complete, omissions, omitted_paths, omitted_refs
        )

    def _fit_implementation_patch(
        self, all_paths, all_refs, complete, omissions, omitted_paths, omitted_refs
    ) -> ImplementationPatch:
        rationale = self._assistant_rationale()

        def build(cur_paths, cur_refs, cur_rationale, cur_complete, cur_omissions):
            reason = "; ".join(cur_omissions)[:256] if not cur_complete and cur_omissions else None
            return ImplementationPatch(
                changed_paths=cur_paths,
                change_refs=cur_refs,
                content_complete=cur_complete,
                rationale=cur_rationale,
                omission_reason=reason,
            )

        try:
            return build(all_paths, all_refs, rationale, complete, omissions)
        except ValueError:
            pass
        try:
            return build(all_paths, all_refs, "", complete, omissions)
        except ValueError:
            pass
        cur_paths = list(all_paths)
        cur_refs = list(all_refs)
        while cur_paths or cur_refs:
            if len(cur_paths) > len(cur_refs):
                drop = max(1, len(cur_paths) // 4)
                omitted_paths += drop
                cur_paths = cur_paths[:-drop]
            else:
                drop = max(1, len(cur_refs) // 4)
                omitted_refs += drop
                cur_refs = cur_refs[:-drop]
            extra = [
                item
                for item in omissions
                if not item.startswith(("change_refs_truncated:", "changed_paths_truncated:"))
            ]
            if omitted_refs:
                extra.append(f"change_refs_truncated:{omitted_refs}_omitted")
            if omitted_paths:
                extra.append(f"changed_paths_truncated:{omitted_paths}_omitted")
            extra.append("payload_budget_exceeded")
            try:
                return build(tuple(cur_paths), tuple(cur_refs), "", False, extra)
            except ValueError:
                continue
        return build((), (), "", False, [*omissions, "payload_budget_exceeded"])

    def _aggregate_test_report(self, executions) -> TestReport:
        items: list[TestReportItem] = []
        complete = True
        omissions: list[str] = []

        def note_omission(reason: str) -> None:
            nonlocal complete
            complete = False
            if reason and reason not in omissions:
                omissions.append(reason)

        for execution in executions:
            for reference in execution.artifact_refs:
                if reference.role != VALIDATION_REPORT_ROLE:
                    continue
                stored = self.artifacts.get(reference.artifact_id)
                if stored is None:
                    note_omission("validation_report_missing")
                    continue
                read = self.artifacts.read(reference.artifact_id, max_bytes=stored.byte_size)
                report = TestReport.model_validate_json(read.content)
                items.extend(report.items)
                if not report.content_complete:
                    note_omission(report.omission_reason or "command_output_unavailable")
        omitted_items = 0
        if len(items) > 64:
            omitted_items = len(items) - 64
            items = items[:64]
            note_omission(f"test_report_items_truncated:{omitted_items}_omitted")

        def build(cur_items, cur_complete, cur_omissions):
            reason = "; ".join(cur_omissions)[:256] if not cur_complete and cur_omissions else None
            return TestReport(
                items=tuple(cur_items),
                content_complete=cur_complete,
                omission_reason=reason,
            )

        try:
            return build(items, complete, omissions)
        except ValueError:
            pass
        cur_items = list(items)
        while cur_items:
            drop = max(1, len(cur_items) // 4)
            omitted_items += drop
            cur_items = cur_items[:-drop]
            extra = [
                item for item in omissions if not item.startswith("test_report_items_truncated:")
            ]
            extra.append(f"test_report_items_truncated:{omitted_items}_omitted")
            extra.append("payload_budget_exceeded")
            try:
                return build(cur_items, False, extra)
            except ValueError:
                continue
        return build((), False, [*omissions, "payload_budget_exceeded"])

    def _bind_payload(self, contract, payload) -> ArtifactBinding:
        ctx = self.context
        metadata = ensure_workflow_payload(
            self.artifacts,
            payload,
            session_id=ctx.leaf_session_id,
            task_run_id=ctx.leaf_task_run_id,
            artifact_id=node_output_artifact_id(ctx.node_run_id, contract.slot),
            producer_node_run_id=ctx.node_run_id,
            output_slot=contract.slot,
        )
        return ArtifactBinding(
            name=contract.slot,
            artifact_id=metadata.artifact_id,
            contract=ContractRef(kind=contract.kind, version=contract.version),
        )

    def _final_assistant(self) -> tuple[str, str]:
        ctx = self.context
        records = self.journal.load_effective_records(self.workspace_id, ctx.leaf_session_id)
        final = None
        for record in records:
            if (
                record.kind == "message"
                and record.payload.get("role") == "assistant"
                and not record.payload.get("tool_calls")
            ):
                final = record
        if final is None:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "output_contract_unsatisfied: no committed final Assistant message",
            )
        return final.record_id, str(final.payload.get("content") or "")

    def _assistant_rationale(self) -> str:
        try:
            _record_id, text = self._final_assistant()
        except ApplicationError:
            return ""
        return text[:4096]

    def apply_terminal_in_txn(
        self,
        txn,
        session,
        terminal: TurnTerminalRecord,
        bindings: tuple[ArtifactBinding, ...],
        *,
        turn_id: str | None,
    ) -> bool:
        """Bind outputs and apply the leaf Task terminal inside the commit transaction."""

        ctx = self.context
        task = txn.get_task_run(self.workspace_id, ctx.leaf_task_run_id)
        if task is None:
            raise RuntimeError("Workflow leaf TaskRun is missing for the active turn")
        if terminal.finish_reason is FinishReason.STEERED:
            return False
        if terminal.finish_reason is FinishReason.INTERRUPTED:
            # A user pause closes the Turn, not the node's business task
            # (D02/D05): the leaf TaskRun stays open so the continuation turn
            # is accepted on the same identity. No output binding runs.
            return False
        if terminal.finish_reason is FinishReason.STOP:
            target = TaskRunStatus.READY_FOR_ACCEPTANCE
            reason = "workflow_leaf_completed"
            declared = {
                contract.slot
                for contract in ctx.node.output_contracts
                if contract.required_for_node_completion
            }
            bound = {binding.name for binding in bindings}
            missing = declared - bound
            if missing:
                raise ApplicationError(
                    ApplicationErrorCode.INVALID,
                    "output_contract_unsatisfied: required outputs are not bound: "
                    + ",".join(sorted(missing)),
                )
            for binding in () if self.admission.parallel_read_digest is not None else bindings:
                txn.workflows.bind_artifact(
                    self.workspace_id,
                    ctx.workflow_run_id,
                    binding,
                    node_run_id=ctx.node_run_id,
                    direction="output",
                )
        elif terminal.finish_reason is FinishReason.CANCELLED:
            target = TaskRunStatus.CANCELLED
            reason = "workflow_leaf_cancelled"
        else:
            target = TaskRunStatus.FAILED
            reason = "workflow_leaf_failed"
        txn.transition_workflow_task(
            self.workspace_id,
            ctx.workflow_run_id,
            ctx.leaf_task_run_id,
            target=target,
            transition=DurableTaskRunTransition(
                transition_id=self.id_source.new_id(TASK_TRANSITION_ID_PREFIX),
                workspace_id=self.workspace_id,
                session_id=ctx.leaf_session_id,
                task_run_id=ctx.leaf_task_run_id,
                from_status=task.status,
                to_status=target,
                reason=reason,
                turn_id=turn_id,
                attempt=task.attempt,
                created_at=self.clock(),
            ),
            expected_row_version=task.row_version,
        )
        recorded = read_submission_marker(self.artifacts, node_run_id=ctx.node_run_id)
        if recorded is not None and recorded.replan is not None:
            txn.workflows.put_replan_signal(
                ReplanSignal(
                    signal_id="rsig_" + ctx.node_run_id.removeprefix("nrun_"),
                    workspace_id=self.workspace_id,
                    workflow_run_id=ctx.workflow_run_id,
                    node_run_id=ctx.node_run_id,
                    request=ReplanRequest.model_validate(recorded.replan),
                    created_at=self.clock(),
                )
            )
        if ctx.node.conversation_scope == "invoking_session" and target in {
            TaskRunStatus.CANCELLED,
            TaskRunStatus.FAILED,
        }:
            updated = txn.get_task_run(self.workspace_id, ctx.leaf_task_run_id)
            outcome = TaskOutcomeAssembler(
                txn,
                workspace_id=self.workspace_id,
                id_source=self.id_source,
                clock=self.clock,
            ).build(
                updated,
                trigger=TaskOutcomeTrigger.TERMINAL_CLOSE,
                workflow_profile=True,
            )
            txn.put_task_outcome(self.workspace_id, outcome)
        # Isolated leaf evidence stays in its Turn/ToolExecution records; only
        # the root TaskRun ever produces a TaskOutcome. In invoking-session
        # scope this exact Task is the root, so ERROR/CANCEL uses the internal
        # Workflow safety profile above.
        return target.is_terminal

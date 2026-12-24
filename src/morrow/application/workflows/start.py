"""Idempotent Workflow Start command.

Start never implicitly selects, creates, abandons or resumes a root Task; the
caller uses the existing TaskService first. One final transaction rechecks the
request-digest-bound receipt plus every mutable admission fact before freezing
the clock and creating the run, its input binding and the queued NodeRuns.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from morrow.application.artifacts import ArtifactService
from morrow.application.workflows.artifacts import ensure_workflow_payload
from morrow.application.workflows.planning_features import require_node_access
from morrow.core.application import (
    ApplicationCommandReceipt,
    ApplicationError,
    ApplicationErrorCode,
)
from morrow.core.domain import (
    CLIENT_MESSAGE_ID_PATTERN,
    DurableSession,
    DurableTaskRun,
    TaskRunPurpose,
    TaskRunStatus,
    canonical_json_bytes,
    session_can_start_work,
    sha256_digest,
    validate_prefixed_id,
)
from morrow.core.models import utc_now
from morrow.core.workflows.contracts import (
    ArtifactBinding,
    ContractRef,
    TaskContract,
    workflow_input_artifact_id,
)
from morrow.core.workflows.definitions import WorkflowRevision, workflow_admission_deadline
from morrow.core.workflows.runs import NodeRun, WorkflowRun

START_OPERATION = "workflow_start"


def require_workflow_agent_admission(reader, workspace_id, nodes) -> None:
    for node in nodes:
        ref = node.agent_definition_ref
        version = reader.agent_definitions.get_version(workspace_id, ref.version_id)
        if version is None:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                f"Node {node.node_id}: referenced AgentDefinitionVersion is missing",
            )
        definition_id = version.source.definition_id
        head = reader.agent_definitions.get_head(workspace_id, definition_id)
        if head is None or not head.enabled:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                f"Node {node.node_id}: Agent definition {definition_id} is disabled",
            )
        if reader.agent_definitions.get_revocation(workspace_id, ref.version_id) is not None:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                f"policy_revoked: Node {node.node_id}'s Agent version was revoked",
            )


@dataclass(frozen=True)
class StartWorkflowCommand:
    workflow_definition_id: str
    workflow_revision_id: str
    session_id: str
    root_task_run_id: str
    expected_root_row_version: int
    contract: TaskContract
    command_id: str
    client_message_id: str | None = None


@dataclass(frozen=True)
class WorkflowStartResult:
    run: WorkflowRun
    receipt: ApplicationCommandReceipt
    replayed: bool


def start_request_digest(command: StartWorkflowCommand) -> str:
    return sha256_digest(
        canonical_json_bytes(
            {
                "operation": START_OPERATION,
                "workflow_definition_id": command.workflow_definition_id,
                "workflow_revision_id": command.workflow_revision_id,
                "session_id": command.session_id,
                "root_task_run_id": command.root_task_run_id,
                "expected_root_row_version": command.expected_root_row_version,
                "client_message_id": command.client_message_id,
                "contract": sha256_digest(
                    canonical_json_bytes(command.contract.model_dump(mode="json"))
                ),
            }
        )
    )


class WorkflowStartService:
    def __init__(
        self,
        journal,
        *,
        workspace_id: str,
        artifacts: ArtifactService,
        id_source,
        clock: Callable[[], datetime] = utc_now,
        access_guard=None,
    ) -> None:
        self.journal = journal
        self.workspace_id = validate_prefixed_id(workspace_id, "ws")
        self.artifacts = artifacts
        self.id_source = id_source
        self.clock = clock
        self.access_guard = access_guard

    def start(self, command: StartWorkflowCommand) -> WorkflowStartResult:
        validate_prefixed_id(command.command_id, "cmd")
        digest = start_request_digest(command)
        replay = self._replay(self.journal, command.command_id, digest)
        if replay is not None:
            return replay

        revision = self._check_revision(command)
        self._check_access(command, revision)
        self._check_direct_binding(command, revision)
        root = self._check_root(command)
        artifact_id = workflow_input_artifact_id(command.command_id)
        # The value-sensitive input projection already ran at TaskContract
        # construction; publication revalidates the same profile. A failure here
        # leaves at most an unbound immutable Artifact, never a partial Run.
        ensure_workflow_payload(
            self.artifacts,
            command.contract,
            session_id=root.session_id,
            task_run_id=root.task_run_id,
            artifact_id=artifact_id,
        )

        def work(txn) -> WorkflowStartResult:
            replayed = self._replay(txn, command.command_id, digest)
            if replayed is not None:
                return replayed
            self._check_mutable_facts(txn, command, revision)
            return self._create(txn, command, revision, digest, artifact_id)

        return self.journal.transact(work)

    def start_isolated(self, proposal, contract, *, recheck, consume):
        """Prepare input bytes, then create and record one confirmed isolated start."""
        command_id = proposal.command_id
        identity = sha256_digest(canonical_json_bytes([self.workspace_id, command_id]))
        command = StartWorkflowCommand(
            workflow_definition_id=proposal.definition_id,
            workflow_revision_id=proposal.target_id,
            session_id=f"ses_workflow_{identity}",
            root_task_run_id=f"task_workflow_{identity}",
            expected_root_row_version=1,
            contract=contract,
            command_id=command_id,
        )
        revision = self.check_isolated_revision(command, proposal.access_mode)
        digest = start_request_digest(command)
        artifact_id = workflow_input_artifact_id(command_id)
        metadata = self.artifacts.prepare_workflow_task_input(
            contract,
            session_id=command.session_id,
            task_run_id=command.root_task_run_id,
            artifact_id=artifact_id,
        )

        def work(txn):
            current = recheck(txn)
            if current.state != "pending":
                return current
            stamp = self.clock()
            txn.create_session(
                DurableSession(
                    workspace_id=self.workspace_id,
                    session_id=command.session_id,
                    created_at=stamp,
                    updated_at=stamp,
                ),
                task=DurableTaskRun(
                    workspace_id=self.workspace_id,
                    session_id=command.session_id,
                    task_run_id=command.root_task_run_id,
                    created_at=stamp,
                    updated_at=stamp,
                ),
            )
            self._check_mutable_facts(txn, command, revision)
            self.artifacts.register_workflow_task_input(txn, metadata)
            result = self._create(
                txn, command, revision, digest, artifact_id, origin_session_id=proposal.session_id
            )
            return consume(txn, current, result.run)

        try:
            result = self.journal.transact(work)
        except Exception:
            self.artifacts.discard_unregistered_input(metadata)
            raise
        if getattr(result, "result_run_id", None) is None:
            self.artifacts.discard_unregistered_input(metadata)
        return result

    def check_isolated_revision(self, command, access_mode):
        revision = self._check_revision(command)
        if revision.revision <= 0:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Published revision is missing")
        if any(node.conversation_scope != "isolated" for node in revision.nodes):
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "Use the explicit workflow entry point for invoking-session revisions",
            )
        require_node_access(revision.nodes, access_mode)
        return revision

    def _create(self, txn, command, revision, digest, artifact_id, *, origin_session_id=None):
        started_at = self.clock()
        workflow_run_id = self.id_source.new_id("wrun")
        launch_position = None
        if origin_session_id is None:
            session = txn.get_session(self.workspace_id, command.session_id)
            launch_position = session.conversation_position + 1
        run = WorkflowRun(
            workflow_run_id=workflow_run_id,
            workspace_id=self.workspace_id,
            workflow_revision_id=revision.workflow_revision_id,
            launch_position=launch_position,
            root_task_run_id=command.root_task_run_id,
            budget_snapshot=revision.budget,
            started_at=started_at,
            admission_deadline_at=(
                workflow_admission_deadline(started_at, revision.budget.admission_timeout_seconds)
            ),
            input_artifacts=(
                ArtifactBinding(
                    name="task",
                    artifact_id=artifact_id,
                    contract=ContractRef(kind="TaskContract"),
                ),
            ),
            invoking_client_message_id=command.client_message_id,
            invoking_root_row_version=(
                command.expected_root_row_version if command.client_message_id is not None else None
            ),
            lineage_budget_root_run_id=workflow_run_id,
            origin_session_id=origin_session_id,
            origin_command_id=command.command_id if origin_session_id is not None else None,
        )
        nodes = tuple(
            NodeRun(
                node_run_id=self.id_source.new_id("nrun"),
                workspace_id=self.workspace_id,
                workflow_run_id=run.workflow_run_id,
                node_id=node.node_id,
            )
            for node in revision.nodes
        )
        txn.workflows.create_run(run, nodes)
        receipt = txn.put_application_command_receipt_in_txn(
            self.workspace_id,
            ApplicationCommandReceipt(
                command_id=command.command_id,
                workspace_id=self.workspace_id,
                session_id=origin_session_id or command.session_id,
                operation=START_OPERATION,
                request_digest=digest,
                result_kind="workflow_run",
                result_id=run.workflow_run_id,
                created_at=started_at,
            ),
        )
        return WorkflowStartResult(run, receipt, False)

    # Admission facts ------------------------------------------------------------

    def _replay(self, reader, command_id: str, digest: str) -> WorkflowStartResult | None:
        receipt = reader.get_application_command_receipt(self.workspace_id, command_id)
        if receipt is None:
            return None
        if receipt.request_digest != digest:
            raise ApplicationError(
                ApplicationErrorCode.CONFLICT,
                "workflow start command ID was reused with a different request",
            )
        run = reader.workflows.get_run(self.workspace_id, receipt.result_id or "")
        if run is None:
            raise ApplicationError(
                ApplicationErrorCode.NEEDS_RECOVERY, "workflow start command result is missing"
            )
        return WorkflowStartResult(run, receipt, True)

    def _check_revision(self, command: StartWorkflowCommand) -> WorkflowRevision:
        revision = self.journal.workflows.get_revision(
            self.workspace_id, command.workflow_revision_id
        )
        if revision is None:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "Workflow revision is not published; publish the definition first",
            )
        if self.journal.workflows.get_task_plan_provenance(
            self.workspace_id, command.workflow_revision_id
        ):
            raise ApplicationError(
                ApplicationErrorCode.INVALID, "task plans require start_workflow_plan"
            )
        if revision.workflow_definition_id != command.workflow_definition_id:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "Workflow revision does not belong to the requested definition",
            )
        self._check_gates(self.journal, revision)
        return revision

    def _check_access(self, command, revision):
        from morrow.application.workflows.planning_features import read_only_constraints

        task = command.contract
        if read_only_constraints((task.objective, *task.constraints, *task.scope)):
            require_node_access(revision.nodes, "read")
        if self.access_guard:
            self.access_guard(task, revision.nodes)

    @staticmethod
    def _check_direct_binding(command: StartWorkflowCommand, revision: WorkflowRevision) -> None:
        direct = revision.nodes[0].conversation_scope == "invoking_session"
        if direct:
            if command.client_message_id is None:
                raise ApplicationError(
                    ApplicationErrorCode.INVALID,
                    "invoking_session Workflow requires a distinct client-message ID",
                )
            if not CLIENT_MESSAGE_ID_PATTERN.match(command.client_message_id):
                raise ApplicationError(
                    ApplicationErrorCode.INVALID,
                    "client-message ID must be a bounded opaque command field",
                )
        elif command.client_message_id is not None:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "client-message ID is only valid for an invoking_session Workflow",
            )

    def _check_gates(self, reader, revision: WorkflowRevision) -> None:
        """Head enable gates and revocation absence (rechecked in the final txn)."""

        head = reader.workflows.get_head(self.workspace_id, revision.workflow_definition_id)
        if head is None or not head.enabled:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "Workflow head is disabled; enable it before starting a run",
            )
        if (
            reader.workflows.get_revocation(self.workspace_id, revision.workflow_revision_id)
            is not None
        ):
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "policy_revoked: the Workflow revision was revoked",
            )
        require_workflow_agent_admission(reader, self.workspace_id, revision.nodes)

    def _check_root(self, command: StartWorkflowCommand):
        session = self.journal.get_session(self.workspace_id, command.session_id)
        if session is None or not session_can_start_work(session.lifecycle, session.health):
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "invoking Session is missing or cannot start work",
            )
        root = self.journal.get_task_run(self.workspace_id, command.root_task_run_id)
        if (
            root is None
            or root.session_id != command.session_id
            or root.purpose is not TaskRunPurpose.USER
        ):
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "root TaskRun must be an explicit purpose=user task of the invoking Session",
            )
        if root.status is not TaskRunStatus.OPEN:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                f"root TaskRun is {root.status.value}; use the explicit TaskService command first",
            )
        if root.row_version != command.expected_root_row_version:
            raise ApplicationError(ApplicationErrorCode.STALE, "root TaskRun row version is stale")
        if session.current_task_run_id != root.task_run_id:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "root TaskRun is not the Session's current task",
            )
        return root

    def _check_mutable_facts(
        self, txn, command: StartWorkflowCommand, revision: WorkflowRevision
    ) -> None:
        self._check_gates(txn, revision)
        self._check_access(command, revision)
        session = txn.get_session(self.workspace_id, command.session_id)
        root = txn.get_task_run(self.workspace_id, command.root_task_run_id)
        if (
            session is None
            or not session_can_start_work(session.lifecycle, session.health)
            or root is None
            or root.session_id != command.session_id
            or root.purpose is not TaskRunPurpose.USER
            or root.status is not TaskRunStatus.OPEN
            or root.row_version != command.expected_root_row_version
            or session.current_task_run_id != root.task_run_id
        ):
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "Workflow start admission facts changed; retry with current state",
            )
        if txn.workflows.active_for_root(self.workspace_id, root.task_run_id) is not None:
            raise ApplicationError(
                ApplicationErrorCode.CONFLICT,
                "root TaskRun already has an active WorkflowRun; use its foreground "
                "cancellation or recovery path",
            )
        if txn.has_open_turn_submission(
            self.workspace_id, command.session_id
        ) or txn.has_nonterminal_agent_run(self.workspace_id, command.session_id):
            raise ApplicationError(
                ApplicationErrorCode.CONFLICT,
                "invoking Session already has work in progress",
            )

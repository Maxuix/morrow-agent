"""Main-chat proposals and the explicit user command that consumes them."""

from dataclasses import dataclass

from pydantic import ValidationError

from morrow.application.workflows.patching import workflow_past_node_ids
from morrow.application.workflows.planning_features import (
    current_task_access,
    pure_workflow_reference,
    read_only_constraints,
    task_requests_write,
)
from morrow.application.workflows.session_ownership import SessionWorkflowOwnership
from morrow.application.workflows.start import require_workflow_agent_admission
from morrow.application.workflows.transitions import available_run_actions
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.domain import (
    TaskOutcomeEvidenceKind,
    TaskOutcomeEvidenceRef,
    canonical_json_bytes,
    session_can_start_work,
    sha256_digest,
)
from morrow.core.workflow_operations import (
    WORKFLOW_INDEX_PREFIX,
    WorkflowOperation,
    WorkflowOperationDecision,
    WorkflowPlanImpact,
    WorkflowTargetedControlArguments,
)
from morrow.core.workflows.contracts import TaskContract
from morrow.core.workflows.drafts import WorkflowDraftStatus
from morrow.core.workflows.runs import (
    WorkflowStatus,
    workflow_run_action_reason,
)


@dataclass(frozen=True)
class PublishedRevision:
    workflow_definition_id: str
    workflow_revision_id: str


class ChatWorkflowOperations:
    def __init__(self, context):
        self.context = context
        self.journal = context.journal
        self.workspace_id = context.workspace_id
        from morrow.application.workflows.structured_plans import StructuredPlans

        self.drafts = StructuredPlans(self)

    def render_index(self, session_id, agent_run_id=None):
        runs = self.journal.workflows.runs_for_origin_session(
            self.workspace_id, session_id, limit=8
        )
        entry = (
            self.journal.interactions.by_agent_run(self.workspace_id, session_id, agent_run_id)
            if agent_run_id is not None
            else None
        )
        reference = entry["request"].get("workflow_reference") if entry is not None else None
        return (
            WORKFLOW_INDEX_PREFIX
            + canonical_json_bytes(
                {
                    **(
                        {
                            "selected_revision": reference,
                            "resolution": "Ask for clarification if the chat text and selected revision conflict.",
                        }
                        if reference is not None
                        else {}
                    ),
                    "runs": [
                        dict(
                            id=run.workflow_run_id,
                            kind="run",
                            status=run.status.value,
                            version=run.row_version,
                        )
                        for run in runs
                    ],
                    "drafts": self.drafts.index(session_id),
                    "user_message_record_ids": list(
                        reversed(
                            self.journal.recent_user_record_ids(
                                self.workspace_id, session_id, limit=8
                            )
                        )
                    ),
                }
            ).decode()
        )

    def _run(self, session_id, run_id):
        owner = SessionWorkflowOwnership(self.journal, self.workspace_id).for_run(run_id)
        if owner["origin_session_id"] != session_id:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Workflow run is missing")
        return owner["run"]

    def _actions(self, run):
        return available_run_actions(self.journal, run)

    def _run_summary(self, run):
        actions = self._actions(run)
        return dict(
            workflow_run_id=run.workflow_run_id,
            workflow_revision_id=run.workflow_revision_id,
            status=run.status.value,
            row_version=run.row_version,
            pause_requested=run.pause_requested,
            pending_terminal_intent=run.pending_terminal_intent,
            allowed_actions=actions,
            unavailable_actions={
                action: workflow_run_action_reason(run, action)
                or "Workflow pause is settling an accepted continuation"
                for action in ("pause", "resume", "cancel")
                if action not in actions
            },
        )

    def get(self, session_id, command_id):
        self.context.chat.require_session(session_id)
        value = self.journal.workflow_operations.get(self.workspace_id, session_id, command_id)
        if value is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Workflow operation is missing")
        return value

    def list(self, session_id, *, limit=20):
        return self.page(session_id, limit=limit)[0]

    def page(self, session_id, *, before=None, limit=20):
        self.context.chat.require_session(session_id)
        records = self.journal.workflow_operations
        if before is not None:
            before = records.page_position(self.workspace_id, session_id, before)
            if before is None:
                raise ApplicationError(
                    ApplicationErrorCode.INVALID, "Unknown workflow operation cursor"
                )
        return records.page(self.workspace_id, session_id, before=before, limit=limit)

    def _user_record(self, session_id, record_id):
        record = self.journal.get_conversation_record(self.workspace_id, session_id, record_id)
        if (
            record is None
            or record.kind != "message"
            or record.payload.get("role") != "user"
            or not isinstance(record.payload.get("content"), str)
        ):
            raise ApplicationError(
                ApplicationErrorCode.INVALID, "Source must be this Session's user message"
            )
        return record

    def _corrective_input(self, session_id, record_id):
        text = self._user_record(session_id, record_id).payload["content"]
        try:
            return TaskContract(objective=text).objective
        except ValidationError:
            raise ApplicationError(
                ApplicationErrorCode.INVALID, "Workflow input exceeds content or size limits"
            ) from None

    def _contract(self, session_id, record_ids):
        if len(set(record_ids)) != len(record_ids):
            raise ApplicationError(ApplicationErrorCode.INVALID, "Task sources must be distinct")
        records = [self._user_record(session_id, record_id) for record_id in record_ids]
        records.sort(key=lambda record: record.conversation_position)
        texts = tuple(record.payload["content"] for record in records)
        task_texts = tuple(text for text in texts if not pure_workflow_reference(text))
        if not task_texts:
            raise ApplicationError(
                ApplicationErrorCode.INVALID, "Select the user message containing the actual task"
            )
        if any(map(task_requests_write, task_texts)) and read_only_constraints(task_texts):
            raise ApplicationError(
                ApplicationErrorCode.CONFLICT,
                "The selected task instructions conflict about file changes; ask the user to clarify",
            )
        try:
            return TaskContract(
                objective=task_texts[0],
                constraints=task_texts[1:],
                source_refs=tuple(
                    TaskOutcomeEvidenceRef(
                        kind=TaskOutcomeEvidenceKind.CONVERSATION_RECORD,
                        reference_id=record.record_id,
                        role="task_source",
                    )
                    for record in records
                ),
            )
        except ValidationError:
            raise ApplicationError(
                ApplicationErrorCode.INVALID, "Workflow task exceeds input or content limits"
            ) from None

    def _access(self, contract):
        try:
            return current_task_access(self.context, contract)
        except ValueError:
            raise ApplicationError(
                ApplicationErrorCode.STALE, "Workspace task constraints are unavailable"
            ) from None

    @staticmethod
    def _digest(contract):
        return sha256_digest(canonical_json_bytes(contract.model_dump(mode="json")))

    def _published(self, revision_id):
        value = self.journal.workflows.get_published_revision(self.workspace_id, revision_id)
        if value is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Published revision is missing")
        return value

    def _publication_state(self, revision):
        repo = self.journal.workflows
        head = repo.get_head(self.workspace_id, revision.workflow_definition_id)
        return {
            "enabled": bool(head and head.enabled),
            "revoked": repo.get_revocation(self.workspace_id, revision.workflow_revision_id)
            is not None,
        }

    def _check_reference(self, session_id, client_message_id, revision_id=None):
        entry = self.journal.interactions.get(self.workspace_id, session_id, client_message_id)
        reference = entry["request"].get("workflow_reference") if entry is not None else None
        if reference is not None and reference["workflow_revision_id"] != revision_id:
            raise ApplicationError(
                ApplicationErrorCode.CONFLICT,
                "Ask the user which revision to use; the selected revision conflicts with the request",
            )

    def check_published_start(self, session_id, client_message_id, arguments):
        self._check_reference(session_id, client_message_id, arguments.workflow_revision_id)
        contract = self._contract(session_id, arguments.source_record_ids)
        access = self._access(contract)
        revision = self._published(arguments.workflow_revision_id)
        self.context.runtime.start.check_isolated_revision(
            PublishedRevision(revision.workflow_definition_id, revision.workflow_revision_id),
            access,
        )
        return revision, contract, access

    def propose_start(self, session_id, client_message_id, arguments):
        revision, contract, access = self.check_published_start(
            session_id, client_message_id, arguments
        )
        return self._propose(
            session_id,
            client_message_id,
            action="start",
            target_id=revision.workflow_revision_id,
            definition_id=revision.workflow_definition_id,
            source_record_ids=tuple(ref.reference_id for ref in contract.source_refs),
            input_digest=self._digest(contract),
            access_mode=access,
        )

    def check_draft_start(self, session_id, client_message_id, args):
        self._check_reference(session_id, client_message_id)
        return self._draft_target(
            session_id,
            args.draft_id,
            args.expected_draft_version,
            None,
            args.parent_run_id,
            args.parent_row_version,
        )

    def propose_draft_start(self, session_id, client_message_id, args):
        binding, draft, view, bound_digest = self.check_draft_start(
            session_id, client_message_id, args
        )
        candidate = view.get("candidate") or {}
        impact = WorkflowPlanImpact(
            writing_nodes=view["writing_nodes"],
            **{
                key: candidate[key]
                for key in (
                    "added_node_ids",
                    "removed_node_ids",
                    "changed_node_ids",
                    "added_edges",
                    "removed_edges",
                )
                if key in candidate
            },
        )
        return self._propose(
            session_id,
            client_message_id,
            plan_impact=impact,
            action="apply_change" if binding.mode == "change" else "start_draft",
            target_id=args.draft_id,
            draft_version=args.expected_draft_version,
            admission_digest=bound_digest,
            parent_run_id=args.parent_run_id,
            target_row_version=args.parent_row_version,
        )

    def _draft_target(self, sid, draft_id, version, digest, parent_id, parent_version):
        binding, draft = self.drafts.find(sid, draft_id)
        if (
            binding.status != "active"
            or draft.row_version != version
            or binding.parent_run_id != parent_id
        ):
            raise ApplicationError(ApplicationErrorCode.STALE, "Workflow draft version changed")
        parent = (
            self.drafts.require_parent(sid, parent_id, parent_version, binding.mode)
            if parent_id
            else None
        )
        nodes = draft.source.nodes
        if binding.mode == "change":
            if self.journal.workflows.get_revocation(
                self.workspace_id, parent.workflow_revision_id
            ):
                raise ApplicationError(ApplicationErrorCode.STALE, "Parent Workflow was revoked")
            self.context.chat.admission.check_change_access(binding, parent, draft.source)
            past = workflow_past_node_ids(self.journal, parent)
            nodes = tuple(node for node in nodes if node.node_id not in past)
        require_workflow_agent_admission(self.journal, self.workspace_id, nodes)
        view = self.drafts.details(binding, draft, raise_access_conflict=True)
        if binding.mode == "change":
            candidate = view.get("candidate")
            if (
                candidate is None
                or not candidate["stable"]
                or draft.status is not WorkflowDraftStatus.VALID
                or view.get("blockers")
            ):
                raise ApplicationError(
                    ApplicationErrorCode.STALE,
                    "Workflow change needs a valid draft and a stable paused parent",
                )
            actual_digest = candidate["digest"]
        else:
            actual_digest = view.get("admission_digest")
        if actual_digest is None or (digest is not None and digest != actual_digest):
            raise ApplicationError(ApplicationErrorCode.STALE, "Workflow draft admission changed")
        return binding, draft, view, actual_digest

    def _submit_draft_start(self, proposal, apply):
        from morrow.core.workflows.planning import (
            ApplyWorkflowChangeRequest,
            StartWorkflowPlanRequest,
        )

        binding, draft, _, _ = self._draft_target(
            proposal.session_id,
            proposal.target_id,
            proposal.draft_version,
            proposal.admission_digest,
            proposal.parent_run_id,
            proposal.target_row_version,
        )
        fields = dict(
            command_id=proposal.command_id,
            session_id=proposal.session_id,
            action_source="button",
            interaction_id=proposal.client_message_id,
        )
        if proposal.action == "start_draft":
            return self.context.chat.admission.start(
                StartWorkflowPlanRequest(
                    **fields,
                    draft_id=draft.draft_id,
                    draft_version=draft.row_version,
                    execution_digest=proposal.admission_digest,
                ),
                isolated=True,
                consume=lambda txn, run: apply(txn, proposal, run),
            )

        def work(txn):
            run = self.drafts.require_parent(
                proposal.session_id, proposal.parent_run_id, proposal.target_row_version, "change"
            )
            application = self.context.chat.changes.apply(
                ApplyWorkflowChangeRequest(
                    **fields,
                    decision="accept_change",
                    candidate_digest=proposal.admission_digest,
                    expected_parent_row_version=proposal.target_row_version,
                ),
                exact_target=(run, binding),
                drive=False,
            )
            return apply(txn, proposal, application.child)

        return self.journal.transact(work)

    def propose_control(self, session_id, client_message_id, arguments):
        fields = dict(
            action=arguments.action,
            target_id=arguments.workflow_run_id,
            target_row_version=arguments.expected_row_version,
        )
        key = self._operation_id(session_id, client_message_id, fields)
        prior = self.journal.workflow_operations.get(self.workspace_id, session_id, key)
        if prior is not None:
            return prior
        run = self._run(session_id, arguments.workflow_run_id)
        if run.row_version != arguments.expected_row_version:
            raise ApplicationError(ApplicationErrorCode.STALE, "Workflow run version has changed")
        if arguments.action not in self._actions(run):
            raise ApplicationError(ApplicationErrorCode.INVALID, "Workflow action is unavailable")
        return self._propose(session_id, client_message_id, **fields)

    def propose_targeted_control(self, session_id, client_message_id, args):
        text = self._corrective_input(session_id, args.source_record_id)
        fields = dict(
            action=args.action,
            target_id=args.workflow_run_id,
            target_row_version=args.expected_row_version,
            node_run_id=args.node_run_id,
            segment_id=args.segment_id,
            source_record_ids=(args.source_record_id,),
            input_digest=sha256_digest(text),
        )
        key = self._operation_id(session_id, client_message_id, fields)
        prior = self.journal.workflow_operations.get(self.workspace_id, session_id, key)
        if prior is not None:
            return prior
        run = self._run(session_id, args.workflow_run_id)
        if run.row_version != args.expected_row_version:
            raise ApplicationError(ApplicationErrorCode.STALE, "Workflow run version has changed")
        _, point = self._target(run, args.action, args.node_run_id, args.segment_id)
        return self._propose(
            session_id,
            client_message_id,
            **fields,
            control_generation=point.fact.control_generation if point is not None else None,
        )

    def _latest_pause(self, run_id):
        return self.journal.workflows.execution_pause.latest_pause_point(
            self.workspace_id, owner="workflow_run", owner_id=run_id
        )

    def _targets(self, run, action):
        if run.pending_terminal_intent or run.status.terminal:
            return ()
        if action == "steer":
            if run.status is not WorkflowStatus.RUNNING or run.pause_requested:
                return ()
            point = None
        else:
            if run.status is not WorkflowStatus.PAUSED:
                return ()
            point = self._latest_pause(run.workflow_run_id)
            if (
                point is None
                or point.fact.lifecycle != "suspended"
                or point.continuation_command_id
                or point.continuation_segment_id
                or point.cancel_command_id
            ):
                return ()
        targets = []
        for node in self.journal.workflows.list_nodes(self.workspace_id, run.workflow_run_id):
            if node.status is not WorkflowStatus.RUNNING:
                continue
            segments = self.journal.workflows.segments_for_node(self.workspace_id, node.node_run_id)
            if not segments:
                continue
            segment = segments[-1]
            if segment.workflow_run_id != run.workflow_run_id:
                continue
            # The latest interrupted segment remains parked until that node
            # is admitted again, even if another sibling has since paused.
            required = "active" if point is None else "interrupted"
            if segment.status == required:
                targets.append((node, segment, point))
        return tuple(targets)

    def _target(self, run, action, node_id, segment_id):
        for node, segment, point in self._targets(run, action):
            if node.node_run_id == node_id and segment.segment_id == segment_id:
                return node, point
        raise ApplicationError(
            ApplicationErrorCode.STALE, "The selected Workflow node or segment is unavailable"
        )

    def apply_panel_control(self, session_id, arguments):
        client_message_id = (
            "panel."
            + sha256_digest(
                canonical_json_bytes(arguments.model_dump(mode="json", exclude_none=True))
            )[:40]
        )
        proposal = (
            self.propose_targeted_control(session_id, client_message_id, arguments)
            if isinstance(arguments, WorkflowTargetedControlArguments)
            else self.propose_control(session_id, client_message_id, arguments)
        )
        if (
            not isinstance(arguments, WorkflowTargetedControlArguments)
            and proposal.state == "applied"
        ):
            run = self._run(session_id, arguments.workflow_run_id)
            if run.row_version != proposal.result_row_version:
                raise ApplicationError(
                    ApplicationErrorCode.STALE, "Workflow run version changed; refresh and retry"
                )
        return self.decide(
            session_id,
            proposal.command_id,
            WorkflowOperationDecision(expected_revision=1, choice="confirm"),
        )

    def _operation_id(self, session_id, client_message_id, fields):
        digest = sha256_digest(
            canonical_json_bytes(
                [
                    self.workspace_id,
                    session_id,
                    client_message_id,
                    {key: value for key, value in fields.items() if key != "control_generation"},
                ]
            )
        )
        return f"cmd_wop_{digest[:40]}"

    def _propose(self, session_id, client_message_id, *, plan_impact=None, **fields):
        command_id = self._operation_id(session_id, client_message_id, fields)

        def work(txn):
            prior = txn.workflow_operations.get(self.workspace_id, session_id, command_id)
            if prior is not None:
                return prior
            stamp = txn.now()
            proposal = WorkflowOperation(
                command_id=command_id,
                workspace_id=self.workspace_id,
                session_id=session_id,
                client_message_id=client_message_id,
                created_at=stamp,
                updated_at=stamp,
                plan_impact=plan_impact,
                **fields,
            )
            txn.workflow_operations.insert(proposal)
            txn.after_commit(lambda: self.context.chat.streams.changed(session_id))
            return proposal

        return self.journal.transact(work)

    def _checked_start_task(self, proposal):
        revision = self._published(proposal.target_id)
        publication = self._publication_state(revision)
        if not publication["enabled"] or publication["revoked"]:
            raise ApplicationError(ApplicationErrorCode.STALE, "Published revision is unavailable")
        require_workflow_agent_admission(self.journal, self.workspace_id, revision.nodes)
        contract = self._contract(proposal.session_id, proposal.source_record_ids)
        if self._digest(contract) != proposal.input_digest or self._access(contract) != (
            proposal.access_mode
        ):
            raise ApplicationError(
                ApplicationErrorCode.STALE, "Workflow task or access scope changed"
            )
        return contract

    def _pending_details(self, proposal, *, include_input, verify_admission):
        session = self.context.chat.require_session(proposal.session_id)
        if not session_can_start_work(session.lifecycle, session.health):
            raise ApplicationError(ApplicationErrorCode.STALE, "Origin Session is unavailable")
        if proposal.action in {"start_draft", "apply_change"}:
            binding, draft = self.drafts.find(proposal.session_id, proposal.target_id)
            if binding.status != "active" or draft.row_version != proposal.draft_version:
                raise ApplicationError(ApplicationErrorCode.STALE, "Workflow draft version changed")
            if proposal.parent_run_id:
                self.drafts.require_parent(
                    proposal.session_id,
                    proposal.parent_run_id,
                    proposal.target_row_version,
                    binding.mode,
                )
            details = {"admission_status": "requires_recheck"}
            if verify_admission:
                self._draft_target(
                    proposal.session_id,
                    proposal.target_id,
                    proposal.draft_version,
                    proposal.admission_digest,
                    proposal.parent_run_id,
                    proposal.target_row_version,
                )
                details["admission_status"] = "verified"
            if include_input:
                access = self.context.chat.admission.draft_access_mode(binding, draft)
                if access is not None:
                    details["access_mode"] = access
            contract = binding.context_ref.task_contract
            if include_input and contract is not None:
                details["task"] = contract.model_dump(mode="json", exclude={"source_refs"})
            return details
        if proposal.action == "start":
            contract = self._checked_start_task(proposal)
            return (
                {"task": contract.model_dump(mode="json", exclude={"source_refs"})}
                if include_input
                else {}
            )
        target = self._check_run_target(
            proposal, self._run(proposal.session_id, proposal.target_id)
        )
        return {"input_preview": target[2]} if include_input and target is not None else {}

    def _check_run_target(self, proposal, run):
        if run.row_version != proposal.target_row_version or (
            proposal.node_run_id is None and proposal.action not in self._actions(run)
        ):
            raise ApplicationError(
                ApplicationErrorCode.STALE, "Workflow run version or allowed actions changed"
            )
        if proposal.node_run_id is None:
            return None
        node, point = self._target(run, proposal.action, proposal.node_run_id, proposal.segment_id)
        text = self._corrective_input(proposal.session_id, proposal.source_record_ids[0])
        if sha256_digest(text) != proposal.input_digest or (
            point is not None and point.fact.control_generation != proposal.control_generation
        ):
            raise ApplicationError(ApplicationErrorCode.STALE, "Workflow input target changed")
        return node, point, text

    def preview(self, proposal, *, include_input=True, include_run=False, verify_admission=False):
        payload = proposal.model_dump(mode="json", exclude_none=True)
        if proposal.state == "pending":
            try:
                payload.update(
                    self._pending_details(
                        proposal, include_input=include_input, verify_admission=verify_admission
                    )
                )
            except ApplicationError as exc:
                if exc.code not in {
                    ApplicationErrorCode.STALE,
                    ApplicationErrorCode.NOT_FOUND,
                    ApplicationErrorCode.INVALID,
                    ApplicationErrorCode.CONFLICT,
                }:
                    raise
                payload.update(state="stale", message=exc.message)
        if include_run and proposal.client_message_id:
            interaction = self.journal.interactions.get(
                self.workspace_id, proposal.session_id, proposal.client_message_id
            )
            if interaction and interaction["user_record_id"]:
                payload["origin_user_record_id"] = interaction["user_record_id"]
        if include_run and proposal.node_run_id is not None and proposal.state == "applied":
            payload["input_delivery"] = self._input_delivery(proposal)
        if include_run and proposal.result_run_id:
            run = self.journal.workflows.get_run(self.workspace_id, proposal.result_run_id)
            if run is not None:
                summary = self._run_summary(run)
                if run.pending_terminal_intent and not run.status.terminal:
                    summary["status"] = "stopping"
                elif run.workflow_run_id in getattr(
                    getattr(self.context, "workflow_drivers", None), "waiting_for_provider", ()
                ):
                    summary["status"] = "waiting_for_provider"
                payload["run"] = summary
                original = run
                while run.status.terminal:
                    successor = self.journal.workflows.successor_after(run)
                    if successor is None:
                        break
                    run = successor
                if run.workflow_run_id != original.workflow_run_id:
                    payload["successor_run_id"] = run.workflow_run_id
        return payload

    def _input_delivery(self, proposal):
        if proposal.action == "steer":
            node = self.journal.workflows.get_node(self.workspace_id, proposal.node_run_id)
            if node is None or node.conversation_session_id is None:
                return "expired"
            entry = self.journal.get_node_steer(
                self.workspace_id, node.conversation_session_id, proposal.command_id
            )
            return entry["status"] if entry is not None else "expired"
        segments = self.journal.workflows.segments_for_node(self.workspace_id, proposal.node_run_id)
        if any(
            segment.accepted_command_id == proposal.command_id
            and segment.previous_segment_id == proposal.segment_id
            and segment.turn_id
            for segment in segments
        ):
            return "consumed"
        run = self.journal.workflows.get_run(self.workspace_id, proposal.target_id)
        return "expired" if run is None or run.status.terminal else "pending"

    def inspect(self, session_id, arguments):
        key = arguments.target_id
        if arguments.kind == "draft":
            if key:
                return self.drafts.view(session_id, key)
            return {"drafts": self.drafts.summaries(session_id)}
        if arguments.kind == "messages":
            ids = self.journal.recent_user_record_ids(self.workspace_id, session_id, limit=12)
            return {
                "user_message_record_ids": list(reversed(ids)),
            }
        if arguments.kind == "operation":
            if key:
                return self.preview(self.get(session_id, key), include_input=False)
            return {
                "operations": [
                    self.preview(item, include_input=False)
                    for item in self.list(session_id, limit=8)
                ]
            }
        if arguments.kind == "run":
            if key:
                run = self._run(session_id, key)
                return {
                    **self._run_summary(run),
                    "input_targets": [
                        dict(
                            action=action,
                            node_run_id=node.node_run_id,
                            node_id=node.node_id,
                            segment_id=segment.segment_id,
                        )
                        for action in ("resume_with_input", "steer")
                        for node, segment, _ in self._targets(run, action)[:24]
                    ],
                    "nodes": [
                        self._node_summary(node)
                        for node in self.journal.workflows.list_nodes(self.workspace_id, key)[:24]
                    ],
                }
            return {
                "runs": [
                    self._run_summary(run)
                    for run in self.journal.workflows.runs_for_origin_session(
                        self.workspace_id, session_id, limit=12
                    )
                ]
            }
        if arguments.kind == "node":
            node = self.journal.workflows.get_node(self.workspace_id, key or "")
            if node is None:
                raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Workflow node is missing")
            self._run(session_id, node.workflow_run_id)
            return self._node_summary(node)
        if key:
            revision = self._published(key)
            return dict(
                workflow_definition_id=revision.workflow_definition_id,
                workflow_revision_id=key,
                **self._publication_state(revision),
                nodes=[
                    dict(
                        id=node.node_id,
                        access=node.access_mode,
                        conversation_scope=node.conversation_scope,
                    )
                    for node in revision.nodes
                ],
            )
        return {
            "published": [
                dict(
                    definition_id=view.revision.workflow_definition_id,
                    revision_id=view.revision.workflow_revision_id,
                    **self._publication_state(view.revision),
                )
                for view in self.context.runtime.queries.list_workflow_revisions(limit=12)
            ]
        }

    @staticmethod
    def _node_summary(node):
        return dict(
            node_run_id=node.node_run_id,
            node_id=node.node_id,
            status=node.status.value,
            row_version=node.row_version,
        )

    def decide(self, session_id, command_id, decision):
        def load(_txn):
            proposal = self.get(session_id, command_id)
            if proposal.decision is not None:
                if proposal.decision == decision:
                    return proposal
                raise ApplicationError(
                    ApplicationErrorCode.CONFLICT, "Workflow operation has a different decision"
                )
            if proposal.revision != decision.expected_revision:
                raise ApplicationError(ApplicationErrorCode.STALE, "Workflow operation is stale")
            return proposal

        def apply(txn, proposal, run):
            resolved = self._resolve(txn, proposal, decision, "applied", run=run)
            txn.after_commit(lambda: self._after_apply(resolved, run))
            return resolved

        def recheck(txn):
            proposal = load(txn)
            session = self.context.chat.require_session(session_id)
            if proposal.state == "pending" and not session_can_start_work(
                session.lifecycle, session.health
            ):
                raise ApplicationError(ApplicationErrorCode.STALE, "Origin Session is unavailable")
            return proposal

        def execute(txn):
            proposal = recheck(txn)
            if proposal.state != "pending":
                return proposal
            run = self._run(session_id, proposal.target_id)
            target = self._check_run_target(proposal, run)
            return apply(txn, proposal, self._control(proposal, run, target))

        def settle(txn, state, message=None):
            proposal = load(txn)
            if proposal.state != "pending":
                return proposal
            return self._resolve(txn, proposal, decision, state, message=message)

        first = load(self.journal)
        if first.state != "pending":
            if first.state == "applied" and first.action in {
                "start",
                "start_draft",
                "apply_change",
            }:
                self.context.workflow_drivers.reconcile(first.result_run_id)
            return first
        if decision.choice == "reject":
            return self.journal.transact(lambda txn: settle(txn, "rejected"))
        try:
            if first.action in {"start_draft", "apply_change"}:
                return self._submit_draft_start(first, apply)
            if first.action == "start":
                contract = self._checked_start_task(first)
                return self.context.runtime.start.start_isolated(
                    first, contract, recheck=recheck, consume=apply
                )
            return self.journal.transact(execute)
        except ApplicationError as exc:
            if exc.code not in {
                ApplicationErrorCode.STALE,
                ApplicationErrorCode.INVALID,
                ApplicationErrorCode.NOT_FOUND,
            }:
                raise
            message = exc.message
            return self.journal.transact(lambda txn: settle(txn, "stale", message))

    def _resolve(self, txn, proposal, decision, state, *, run=None, message=None):
        resolved = WorkflowOperation.model_validate(
            {
                **proposal.model_dump(),
                "state": state,
                "decision": decision,
                "revision": proposal.revision + 1,
                "updated_at": txn.now(),
                "result_run_id": run.workflow_run_id if run else None,
                "result_row_version": run.row_version if run else None,
                "result_status": run.status.value if run else None,
                "message": message,
            }
        )
        txn.workflow_operations.save(resolved, expected_revision=proposal.revision)
        txn.after_commit(lambda: self.context.chat.streams.changed(proposal.session_id))
        return resolved

    def _control(self, proposal, run, target):
        if proposal.node_run_id is not None:
            return self._apply_targeted_control(proposal, run, target)
        return self.context.workflow_controls.apply(proposal.action, run, proposal.command_id)

    def _apply_targeted_control(self, proposal, run, target):
        node, point, text = target
        if proposal.action == "steer":
            from morrow.application.node_steer import NodeSteerService

            NodeSteerService(
                self.journal,
                workspace_id=self.workspace_id,
                id_source=self.context.application.id_source,
                clock=self.journal.now,
            ).node_steer(
                proposal.session_id,
                workflow_run_id=run.workflow_run_id,
                node_run_id=node.node_run_id,
                text=text,
                command_id=proposal.command_id,
                expected_revision=run.workflow_revision_id,
            )
            return run
        transitions = self.context.runtime.transitions
        transitions.pause_service.bind_targeted_continuation(
            self.journal,
            point,
            command_id=proposal.command_id,
            text=text,
            node_run_id=node.node_run_id,
            segment_id=proposal.segment_id,
            source_record_id=proposal.source_record_ids[0],
        )
        transitions.dismiss_replan_on_resume(self.journal, run.workflow_run_id, proposal.command_id)
        return transitions.resume_run(run.workflow_run_id)

    def _after_apply(self, proposal, run):
        drivers = self.context.workflow_drivers
        run_id = run.workflow_run_id
        if proposal.action in {"start", "start_draft", "apply_change"}:
            drivers.emit_created(run, relation="chat")
            drivers.reconcile(run_id)
        elif proposal.action in {"resume", "resume_with_input"}:
            drivers.resume_after_drain(run_id)
        elif proposal.action == "pause":
            self.context.workflow_controls.wake("pause", run)
        elif proposal.action == "cancel":
            drivers.schedule_cancel(run_id)

"""Admit, dispatch, account for and recover model-generated task plans."""

import asyncio
from dataclasses import dataclass

from morrow.application.workflows import planning_features
from morrow.application.workflows.patching import workflow_past_node_ids
from morrow.application.workflows.plan_editing import PlanEditingService
from morrow.application.workflows.plan_spec import (
    enforce_review,
    normalize,
    pin_past,
    selection_key,
)
from morrow.application.workflows.planning_model import (
    ModelPlanGenerator,
    PlanningPayloadError,
    PlanningProviderUnavailableError,
    PlanningRequestCapture,
)
from morrow.application.workflows.planning_workspace import (
    PlanningOperationLifecycle,
    PlanningWorkspace,
    digest,
)
from morrow.core.application import (
    ApplicationCommandReceipt,
    ApplicationError,
    ApplicationErrorCode,
)
from morrow.core.domain import (
    canonical_json_bytes,
    validate_prefixed_id,
)
from morrow.core.execution import StaleRowVersionError
from morrow.core.models import ModelCost, ModelUsage
from morrow.core.observability import ObservationPoint, ObservationSpan
from morrow.core.workflows.drafts import WorkflowDraftStatus
from morrow.core.workflows.planning import (
    PlanningBinding,
    PlanningContextRef,
    PlanningOperation,
    PlanWorkflowRequest,
    ReplanPreparation,
)

#: Validation retry budget (spec 4.1).
PLANNING_ATTEMPT_BUDGET = 3
_INVALID_PLAN_DIAGNOSTIC = (
    "invalid_plan: return a valid bounded graph using listed agents and dependencies"
)

#: The stable prefix clients already match on, optionally suffixed with the
#: sanitized provider failure code so the durable evidence records the cause.
PROVIDER_UNAVAILABLE_REASON = "planning_provider_unavailable"


def _provider_unavailable_reason(error):
    detail = getattr(error, "detail", None)
    if not detail or detail == "unknown":
        return PROVIDER_UNAVAILABLE_REASON
    return f"{PROVIDER_UNAVAILABLE_REASON}:{detail}"


@dataclass(frozen=True)
class PreparedTaskPlan:
    request: object
    operation: PlanningOperation
    context: PlanningContextRef
    conversation: tuple
    catalog_wire: tuple
    authority_digest: str
    base_source: object = None
    parent_row_version: int | None = None
    signal_ids: tuple = ()
    past_node_ids: tuple = ()
    replan_facts: object = None


class PlanGenerationService:
    def __init__(
        self,
        workspace: PlanningWorkspace,
        operations: PlanningOperationLifecycle,
        editing: PlanEditingService,
    ):
        self.workspace = workspace
        self.context = workspace.context
        self.journal = workspace.journal
        self.workspace_id = workspace.workspace_id
        self.repo = workspace.repo
        self.jobs = {}
        self.operations = operations
        self.editing = editing
        self.generator = ModelPlanGenerator(
            self.context.application.provider_service, self.context.api.artifacts
        )

    def _authority(self, session_id):
        from morrow.adapters.state.preset_preference_yaml import AgentPresetPreferenceYamlStore

        _, settings_digest = self.context.chat.settings.resolve_for_planning(session_id)
        preferences = AgentPresetPreferenceYamlStore(self.context.application.data_root.root).load(
            self.workspace_id
        )
        config = self.context.application.global_store.load().value
        return digest(
            {
                "settings": settings_digest,
                "catalog": [e.ref.model_dump(mode="json") for e in self.workspace.catalog.nodes()],
                "preferences": preferences.model_dump(mode="json"),
                "config_revision": config.revision,
                "constraints": planning_features.workspace_task_constraints(
                    self.context.application, self.workspace_id
                ),
            }
        )

    def _discard_identity(self, session_id, key):
        request_hash = digest(["planning_discard", session_id, key])
        return f"cmd_planning_discard_{request_hash}", request_hash

    def discard_unadmitted(self, session_id, key):
        """Settle a lost-response admission race without cancelling accepted work."""
        self.context.chat.require_session(session_id)
        validate_prefixed_id(key, "cmd")
        discard_id, request_hash = self._discard_identity(session_id, key)

        def discard(_):
            existing = self.repo.command(self.workspace_id, key)
            if existing is not None:
                if existing.session_id != session_id:
                    raise ApplicationError(
                        ApplicationErrorCode.NOT_FOUND, "Planning command is missing"
                    )
                return existing
            self.journal.put_application_command_receipt_in_txn(
                self.workspace_id,
                ApplicationCommandReceipt(
                    command_id=discard_id,
                    operation="planning_discard",
                    workspace_id=self.workspace_id,
                    session_id=session_id,
                    request_digest=request_hash,
                    created_at=self.journal.now(),
                ),
            )
            return None

        return self.journal.transact(discard)

    def _begin_replay(self, request):
        old = self.repo.command(self.workspace_id, request.command_id)
        if old:
            if old.session_id != request.session_id or old.request_digest != request.digest:
                raise ApplicationError(
                    ApplicationErrorCode.CONFLICT, "Planning command payload changed"
                )
            return old
        discard_id, _ = self._discard_identity(request.session_id, request.command_id)
        discarded = self.journal.get_application_command_receipt(self.workspace_id, discard_id)
        if discarded is not None and discarded.operation == "planning_discard":
            raise ApplicationError(ApplicationErrorCode.CONFLICT, "Planning command was discarded")
        return None

    def begin(self, request, *, replan_preparation=None):
        """Bus command: preflight before any Provider call; persist receipt identity."""
        self.workspace.require_active_session(request.session_id)
        if (old := self._begin_replay(request)) is not None:
            return old
        self.operations.require_planning_idle(request.session_id)
        settings, settings_digest = self.context.chat.settings.resolve_for_planning(
            request.session_id
        )
        caps = self.workspace.capabilities(settings.model)
        self.context.chat.attachments.validate(
            request.session_id, request.attachments, image_supported="image" in caps.input_types
        )
        if request.session_id in self.context.chat.drivers:
            raise ApplicationError(ApplicationErrorCode.BUSY, "Session is executing")
        self.workspace.guard_live_run(
            request.session_id, allow_change=request.operation != "generate"
        )
        from morrow.application.agent_definitions.presets import AgentPresetMaterializationService

        def work(_):
            if (old := self._begin_replay(request)) is not None:
                return old, None, None
            self.operations.require_planning_idle(request.session_id)
            self.workspace.guard_live_run(
                request.session_id, allow_change=request.operation != "generate"
            )
            binding = self.repo.binding(
                self.workspace_id, request.session_id, request.planning_binding_id
            )
            started = binding is not None and self.repo.binding_has_started(
                self.workspace_id, binding.planning_binding_id
            )
            if request.planning_binding_id and binding is None:
                raise ApplicationError(
                    ApplicationErrorCode.NOT_FOUND, "Planning binding is missing"
                )
            if binding is None and not request.planning_binding_id:
                options = self.repo.active_bindings(self.workspace_id, request.session_id)
                if len(options) > 1:
                    raise ApplicationError(
                        ApplicationErrorCode.CONFLICT,
                        "Select a planning binding: "
                        + ", ".join(item.planning_binding_id for item in options),
                    )
            if request.operation != "generate" and (
                binding is None or not binding.current_draft_id
            ):
                raise ApplicationError(
                    ApplicationErrorCode.INVALID, "Revision requires a current draft"
                )
            base = (
                self.workspace.drafts.get(binding.current_draft_id).draft
                if binding and binding.current_draft_id
                else None
            )
            baseline = base.row_version if base else 0
            consumed = None
            if binding is not None and binding.status != "active":
                raise ApplicationError(
                    ApplicationErrorCode.CONFLICT, "Planning binding is terminal"
                )
            if started:
                if request.operation != "generate":
                    raise ApplicationError(
                        ApplicationErrorCode.CONFLICT, "Started plans require a change or repair"
                    )
                if request.base_draft_version != 0:
                    raise StaleRowVersionError("stale planning baseline")
                consumed, binding, base = binding, None, None
            elif request.base_draft_version != baseline:
                raise StaleRowVersionError("stale planning baseline")
            if base and base.status in {WorkflowDraftStatus.REJECTED, WorkflowDraftStatus.FROZEN}:
                raise ApplicationError(ApplicationErrorCode.CONFLICT, "Planning draft is terminal")
            now = self.journal.now()
            session = self.workspace.require_active_session(request.session_id)
            constraints = planning_features.workspace_task_constraints(
                self.context.application, self.workspace_id
            )
            context_ref = PlanningContextRef(
                conversation_position=session.conversation_position,
                attachments=request.attachments,
                constraints=constraints,
                model=settings.model,
                generation=settings.generation,
                settings_digest=settings_digest,
                task_access_mode=planning_features.current_task_access(
                    self.context, request.task, constraints=constraints
                ),
                task_contract=request.task,
            )
            if binding and context_ref.attachments != binding.context_ref.attachments:
                raise ApplicationError(
                    ApplicationErrorCode.CONFLICT, "Retain the task attachment snapshot"
                )
            AgentPresetMaterializationService(
                self.journal,
                workspace_id=self.workspace_id,
                catalog=self.workspace.drafts.management.agent_publication.catalog,
                id_source=self.context.application.id_source,
            ).prepare(command_id=request.command_id)

            if consumed is not None:
                self.repo.save_binding(
                    consumed.model_copy(
                        update={
                            "status": "superseded",
                            "updated_at": now,
                            "row_version": consumed.row_version + 1,
                        }
                    ),
                    expected=consumed.row_version,
                )
            if binding is None:
                # The first accepted business goal names the Session in the same
                # transaction; default_title only fills an untitled Session,
                # so user custom titles always win (D10).
                self.journal.session_metadata.default_title(
                    self.workspace_id, request.session_id, request.task.objective
                )
                artifact_ids = set()
                for ref in request.attachments:
                    representation = self.context.chat.attachments.representation(ref)
                    artifact_ids.update(
                        {
                            ref.representation_id,
                            *(p.artifact_id for p in representation.parts),
                            *(p.artifact_id for p in representation.previews),
                        }
                    )
                binding = PlanningBinding(
                    planning_binding_id=self.context.application.id_source.new_id("wplan"),
                    workspace_id=self.workspace_id,
                    session_id=request.session_id,
                    origin_interaction_id=request.origin_interaction_id,
                    context_ref=context_ref,
                    artifact_ids=tuple(sorted(artifact_ids)),
                    row_version=1,
                    created_at=now,
                    updated_at=now,
                )
                self.repo.save_binding(binding)
            operation = PlanningOperation(
                planning_operation_id=self.context.application.id_source.new_id("wop"),
                workspace_id=self.workspace_id,
                session_id=request.session_id,
                planning_binding_id=binding.planning_binding_id,
                operation=request.operation,
                command_id=request.command_id,
                request_digest=request.digest,
                accepted_request_json=canonical_json_bytes(
                    request.model_dump(mode="json")
                ).decode(),
                replan_preparation=replan_preparation,
                base_draft_id=base.draft_id if base else None,
                base_draft_version=base.row_version if base else 0,
                status="running",
                row_version=1,
                observation_start=ObservationPoint.capture(wall=lambda: now),
                created_at=now,
                updated_at=now,
            )
            saved = self.repo.save_operation(operation)
            self.operations.operation_outcome_in_txn(saved, outcome="running")
            self.operations.notify_change(saved.session_id)
            return saved, binding, base

        operation, binding, base = self.journal.transact(work)
        if binding is None:
            return operation
        entries = self.workspace.catalog.nodes()
        return PreparedTaskPlan(
            request,
            operation,
            binding.context_ref,
            self._conversation_slice(binding),
            tuple(
                {
                    "agent": selection_key(e),
                    "name": e.version.source.name,
                    "purpose": e.version.source.description,
                    "access": e.version.source.access_mode_ceiling,
                }
                for e in entries
            ),
            self._authority(request.session_id),
            base.source if base else None,
        )

    def _conversation_slice(self, binding):
        """Bounded conversation rebuild used by begin() and durable resume."""
        conversation = []
        remaining = 16384
        records = self.journal.load_records(self.workspace_id, binding.session_id)
        for record in reversed(records):
            if record.conversation_position > binding.context_ref.conversation_position:
                continue
            role = record.payload.get("role")
            text = record.payload.get("content")
            if role not in {"user", "assistant"} or not isinstance(text, str):
                continue
            text = text[-remaining:]
            conversation.append({"role": role, "content": text})
            remaining -= len(text)
            if remaining <= 0:
                break
        return tuple(reversed(conversation))

    def begin_replan(
        self, request, *, parent_row_version, signal_ids=(), past_node_ids=(), facts=None
    ):
        prepared = self.begin(
            request,
            replan_preparation=ReplanPreparation(
                parent_row_version=parent_row_version,
                signal_ids=tuple(signal_ids),
                past_node_ids=tuple(past_node_ids),
                facts=facts or {},
            ),
        )
        if isinstance(prepared, PlanningOperation):
            return prepared
        return PreparedTaskPlan(
            prepared.request,
            prepared.operation,
            prepared.context,
            prepared.conversation,
            prepared.catalog_wire,
            prepared.authority_digest,
            prepared.base_source,
            parent_row_version=parent_row_version,
            signal_ids=tuple(signal_ids),
            past_node_ids=tuple(past_node_ids),
            replan_facts=facts,
        )

    def get_operation(self, session_id, operation_id):
        self.workspace.require_active_session(session_id)
        operation = self.repo.operation(self.workspace_id, session_id, operation_id)
        if operation is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Planning operation is missing")
        return operation

    def cancel(self, session_id, operation_id):
        # Cooperative user cancel (P05.2): the terminal fact commits at once, but
        # an in-flight model wait is not interrupted; the generation task observes
        # the terminal state when the wait resolves and settles its own request
        # evidence with the real outcome.
        old = self.get_operation(session_id, operation_id)
        if old.status not in {"running", "queued"}:
            return old
        return self.operations.finish(
            old, status="cancelled", cancelled_at=self.journal.now(), cancel_reason="user"
        )

    def _revalidate_prepared(self, old, prepared):
        """Check frozen model availability before dispatching a recovered preparation."""
        try:
            self.workspace.capabilities(prepared.context.model)
        except Exception as error:
            raise ApplicationError(
                ApplicationErrorCode.UNAVAILABLE,
                "the frozen planning model is no longer available",
            ) from error
        try:
            self.context.chat.settings.resolve_for_planning(old.session_id)
        except ApplicationError as error:
            raise ApplicationError(
                ApplicationErrorCode.INVALID, f"planning settings changed: {error}"
            ) from error

    def _attempt_progress(self, operation_id):
        """Read retry progress by validation attempt."""
        model_rows = self.repo.outcomes(self.workspace_id, operation_id, layer="model_request")
        if not model_rows:
            return 0, ()
        validation_rows = self.repo.outcomes(
            self.workspace_id, operation_id, layer="candidate_validation"
        )
        diagnostics = tuple(row[6] for row in validation_rows if row[3] == "invalid" and row[6])
        invalid_count = len({row[2] for row in validation_rows if row[3] == "invalid"})
        if invalid_count >= PLANNING_ATTEMPT_BUDGET:
            return PLANNING_ATTEMPT_BUDGET, diagnostics
        closed = {row[1] for row in validation_rows}
        max_display = max(row[1] for row in model_rows)
        for display in range(1, max_display + 2):
            if display not in closed:
                return max(display - 1, invalid_count), diagnostics
        return max(max_display, invalid_count), diagnostics

    def _rebuild_prepared(self, operation) -> PreparedTaskPlan:
        """Rebuild the prepared planning input from durable state (spec 3.4)."""

        if operation.accepted_request_json is None:
            raise ApplicationError(
                ApplicationErrorCode.NEEDS_RECOVERY, "accepted planning request payload is missing"
            )
        payload = PlanWorkflowRequest.model_validate_json(operation.accepted_request_json)
        if payload.digest != operation.request_digest:
            raise ApplicationError(
                ApplicationErrorCode.NEEDS_RECOVERY, "accepted planning request digest mismatch"
            )
        binding = self.repo.binding(
            self.workspace_id, operation.session_id, operation.planning_binding_id
        )
        if binding is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "planning binding is missing")
        base = (
            self.workspace.drafts.get(binding.current_draft_id).draft
            if binding.current_draft_id
            else None
        )
        replan = operation.replan_preparation
        parent_row_version = None
        signal_ids = ()
        past_node_ids = ()
        facts = None
        if replan:
            parent_row_version = replan.parent_row_version
            signal_ids = replan.signal_ids
            past_node_ids = replan.past_node_ids
            facts = replan.facts
        return PreparedTaskPlan(
            payload,
            operation,
            binding.context_ref,
            self._conversation_slice(binding),
            tuple(
                {
                    "agent": selection_key(e),
                    "name": e.version.source.name,
                    "purpose": e.version.source.description,
                    "access": e.version.source.access_mode_ceiling,
                }
                for e in self.workspace.catalog.nodes()
            ),
            self._authority(operation.session_id),
            base.source if base else None,
            parent_row_version=parent_row_version,
            signal_ids=signal_ids,
            past_node_ids=past_node_ids,
            replan_facts=facts,
        )

    def recover_undispatched_replan(self, operation):
        """Rebuild a committed preparation that never admitted a model request."""
        identity = operation.planning_operation_id
        if (
            operation.replan_preparation is None
            or operation.status not in {"queued", "running"}
            or identity in self.jobs
            or self.repo.outcomes(self.workspace_id, identity, layer="model_request")
        ):
            return None
        prepared = self._rebuild_prepared(operation)
        self._revalidate_prepared(operation, prepared)
        return prepared

    def _open_request(self, operation_id):
        """(0-based attempt, request_sequence) of the in-flight model request."""
        row = self.repo.latest_model_request(operation_id)
        if row is None:
            return None
        attempt, raw = row
        if raw.get("status") != "running":
            return None
        sequence = int(raw.get("request_sequence") or 0)
        if sequence < 1:
            return None
        return attempt, sequence

    def _settle_model_request_in_txn(
        self,
        operation_id,
        attempt,
        request_sequence,
        *,
        outcome,
        reason=None,
        usage=None,
        cost=None,
        first_response=None,
        session_id=None,
    ):
        """Settle one open model request in the caller's write transaction.

        Normal settlement allocates the next ``model_request`` revision
        in-transaction, writes that same revision to the outcome row and public
        event, and rejects duplicate or late settlements by running state and
        ``request_sequence``.
        """
        previous = self.repo.model_request(operation_id, attempt)
        if previous is None:
            return False
        if (
            previous.get("request_sequence") != request_sequence
            or previous.get("status") != "running"
        ):
            return False
        ordinal = attempt + 1
        started_at = previous.get("started_at") or self.journal.now().isoformat()
        ended_at = self.journal.now().isoformat()
        usage_payload = (
            usage.model_dump(mode="json") if usage is not None else previous.get("usage")
        )
        cost_payload = cost.model_dump(mode="json") if cost is not None else previous.get("cost")
        value = {
            **previous,
            "status": outcome,
            "ended_at": ended_at,
            "usage": usage_payload,
            "cost": cost_payload,
        }
        self.repo.update_model_request(operation_id, attempt, value)
        revision = self.repo.next_outcome_revision(self.workspace_id, operation_id, "model_request")
        self.repo.save_outcome(
            self.workspace_id,
            operation_id,
            layer="model_request",
            attempt=ordinal,
            request_sequence=request_sequence,
            outcome=outcome,
            started_at=started_at,
            ended_at=ended_at,
            reason=reason,
            revision=revision,
            body_json=canonical_json_bytes(
                {
                    "model": previous.get("model"),
                    "usage": usage_payload,
                    "cost": cost_payload,
                    "timing": self._request_timing(previous, first_response),
                }
            ).decode(),
        )
        if session_id is None:
            session_id = self.repo.operation_session_id(operation_id)
        if session_id is not None:
            self.repo.event(
                self.workspace_id,
                session_id,
                {
                    "operation_id": operation_id,
                    "stage": "model_finished",
                    "status": outcome,
                    "attempt": ordinal,
                    "request_sequence": request_sequence,
                    "ended_at": ended_at,
                },
            )
            self.repo.event(
                self.workspace_id,
                session_id,
                {
                    "operation_id": operation_id,
                    "stage": "request_outcome",
                    "layer": "model_request",
                    "attempt": ordinal,
                    "request_sequence": request_sequence,
                    "outcome": outcome,
                    "started_at": started_at,
                    "ended_at": ended_at,
                    "reason": reason,
                    "revision": revision,
                },
            )
        return True

    def _settle_open_request_in_txn(self, old, *, outcome, reason):
        """Settle the in-flight model request evidence, if one is open.

        The per-request outcome row is written with its own started_at and a
        fresh request_sequence identity; usage stays unavailable when the call
        never completed (cost is unknown, never fabricated zero — A11).
        """
        open_request = self._open_request(old.planning_operation_id)
        if open_request is None:
            return False
        attempt, request_sequence = open_request
        return self._settle_model_request_in_txn(
            old.planning_operation_id,
            attempt,
            request_sequence,
            outcome=outcome,
            reason=reason,
            session_id=old.session_id,
        )

    def _validation_outcome_in_txn(
        self,
        operation_id,
        session_id,
        *,
        attempt_display,
        request_sequence,
        outcome,
        reason,
        saved=None,
    ):

        now = self.journal.now().isoformat()
        revision = self.repo.next_outcome_revision(
            self.workspace_id, operation_id, "candidate_validation"
        )
        body = canonical_json_bytes({"saved": saved}).decode() if saved else None
        self.repo.save_outcome(
            self.workspace_id,
            operation_id,
            layer="candidate_validation",
            attempt=attempt_display,
            request_sequence=request_sequence,
            outcome=outcome,
            started_at=now,
            ended_at=now,
            reason=(reason[:256] if reason else None),
            revision=revision,
            body_json=body,
        )
        self.repo.event(
            self.workspace_id,
            session_id,
            {
                "operation_id": operation_id,
                "stage": "request_outcome",
                "layer": "candidate_validation",
                "attempt": attempt_display,
                "request_sequence": request_sequence,
                "outcome": outcome,
                "started_at": now,
                "ended_at": now,
                "reason": reason[:256] if reason else None,
                "revision": revision,
            },
        )
        return body

    def request_started(self, operation_id, attempt, model, session_id, request_sequence):
        # Attempts are 0-based durable attempt identities; the projection and
        # outcome boundary is 1-based so attempt 0 and 1 can never collide
        # (D10). ``request_sequence`` is the per-operation ordinal of each real
        # model call; a resume in the same attempt upserts the attempt row and
        # takes the next sequence, never overwriting request evidence.
        ordinal = attempt + 1
        started = ObservationPoint.capture(wall=self.journal.now)
        started_at = started.at_utc.isoformat()
        value = {
            "source": "planning",
            "model": model.model_dump(mode="json"),
            "status": "running",
            "stage": "awaiting_model",
            "started_at": started_at,
            "request_sequence": request_sequence,
            "timing_start": started.model_dump(mode="json"),
            "usage": ModelUsage.unavailable().model_dump(mode="json"),
            "cost": ModelCost.unavailable().model_dump(mode="json"),
        }

        def work(_):
            if (
                self._open_request(operation_id) is not None
                or self.repo.next_request_sequence(self.workspace_id, operation_id)
                != request_sequence
            ):
                raise ValueError("planning model request admission is stale")
            self.repo.begin_model_request(operation_id, attempt, value)
            self.repo.event(
                self.workspace_id,
                session_id,
                {
                    "operation_id": operation_id,
                    "status": "running",
                    "stage": "awaiting_model",
                    "attempt": ordinal,
                    "request_sequence": request_sequence,
                    "started_at": started_at,
                },
            )

        self.journal.transact(work)

    def request_settled(
        self,
        operation_id,
        attempt,
        request_sequence,
        usage,
        cost,
        outcome,
        reason=None,
        *,
        first_response=None,
    ):
        """Settle one real model request with its layered outcome (P05.3/P05.4).

        Commits the per-request outcome row and the attempt-level evidence in
        one transaction; the operation terminal is always a later commit.
        """
        settled_usage = usage if usage is not None else ModelUsage.unavailable()
        settled_cost = cost if cost is not None else ModelCost.unavailable()
        self.journal.transact(
            lambda _: self._settle_model_request_in_txn(
                operation_id,
                attempt,
                request_sequence,
                outcome=outcome,
                reason=reason,
                usage=settled_usage,
                cost=settled_cost,
                first_response=first_response,
            )
        )

    def _request_timing(self, row, first_response=None):
        start = row.get("timing_start")
        if start is None:
            return None
        return ObservationSpan(
            start=ObservationPoint.model_validate(start),
            end=ObservationPoint.capture(wall=self.journal.now),
            first_response=first_response,
        ).model_dump(mode="json")

    async def dispatch(self, prepared, *, command):
        job = self.schedule(prepared, command=command)
        return await asyncio.shield(job) if job else prepared

    def schedule(self, prepared, *, command):
        if isinstance(prepared, PlanningOperation):
            return self.jobs.get(prepared.planning_operation_id)
        identity = prepared.operation.planning_operation_id
        if identity in self.jobs:
            return self.jobs[identity]
        job = asyncio.create_task(self.generate(prepared, command=command))
        self.jobs[identity] = job
        job.add_done_callback(
            lambda done: (
                self.jobs.pop(identity, None),
                done.exception() if not done.cancelled() else None,
            )
        )
        return job

    async def shutdown(self):
        """Stop generation and settle admitted requests before closing storage."""
        jobs = tuple(self.jobs.values())
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        self._recover_operations(shutdown=True)

    async def generate(self, prepared, *, command):
        """Runs on Core loop outside its bus; each durable mutation reenters the bus.

        Interruption persistence runs directly on this thread instead: it must
        also land while the bus is draining during shutdown.
        """
        if isinstance(prepared, PlanningOperation):
            return prepared
        identity = prepared.operation.planning_operation_id
        session_id = prepared.request.session_id
        attempt, diagnostics = self._attempt_progress(identity)
        while attempt < PLANNING_ATTEMPT_BUDGET:
            old = self.get_operation(session_id, identity)
            if old.status not in {"queued", "running"}:
                return old
            request_sequence = self.repo.next_request_sequence(self.workspace_id, identity)
            capture = PlanningRequestCapture()

            def settle(
                outcome,
                reason=None,
                *,
                attempt=attempt,
                request_sequence=request_sequence,
                capture=capture,
            ):
                self.request_settled(
                    identity,
                    attempt,
                    request_sequence,
                    capture.usage,
                    capture.cost,
                    outcome,
                    reason,
                    first_response=capture.first_response,
                )

            await command(
                lambda old=old, attempt=attempt, request_sequence=request_sequence: (
                    self.request_started(
                        old.planning_operation_id,
                        attempt,
                        prepared.context.model,
                        old.session_id,
                        request_sequence,
                    )
                )
            )
            if self.get_operation(session_id, identity).status not in {"queued", "running"}:
                settle("interrupted", "cancelled_before_dispatch")
                return self.get_operation(session_id, identity)
            try:
                spec = await self.generator.generate(
                    prepared, diagnostics=diagnostics, observe=capture
                )
            except asyncio.CancelledError:
                settle("interrupted", "shutdown")
                raise
            except PlanningPayloadError as error:
                if error.transport_ok:
                    await command(lambda: settle("succeeded"))
                    await self._invalid_payload(
                        old,
                        command=command,
                        attempt=attempt,
                        request_sequence=request_sequence,
                        reason=error.code,
                    )
                else:
                    return await self._failed_request(
                        old,
                        command=command,
                        attempt=attempt,
                        request_sequence=request_sequence,
                        settle=settle,
                        reason=error.code,
                    )
                diagnostics = (_INVALID_PLAN_DIAGNOSTIC,)
                attempt += 1
                continue
            except PlanningProviderUnavailableError as error:
                # Transport-level failure with a sanitized provider code: the
                # compound reason keeps the stable prefix for existing clients
                # while recording why the provider was unreachable (D10).
                return await self._failed_request(
                    old,
                    command=command,
                    attempt=attempt,
                    request_sequence=request_sequence,
                    settle=settle,
                    reason=_provider_unavailable_reason(error),
                )
            except ValueError:
                await command(lambda: settle("succeeded"))
                await self._invalid_payload(
                    old,
                    command=command,
                    attempt=attempt,
                    request_sequence=request_sequence,
                    reason="invalid_plan",
                )
                diagnostics = (_INVALID_PLAN_DIAGNOSTIC,)
                attempt += 1
                continue
            except Exception:
                return await self._failed_request(
                    old,
                    command=command,
                    attempt=attempt,
                    request_sequence=request_sequence,
                    settle=settle,
                    reason="planning_provider_unavailable",
                )
            # The request outcome is durably settled before any operation
            # terminal commit (P05.4): "model returned" is never "plan valid".
            try:
                await command(lambda: settle("succeeded"))
                result = await command(
                    lambda spec=spec, attempt=attempt, request_sequence=request_sequence: (
                        self.complete(
                            prepared,
                            spec,
                            attempt=attempt,
                            request_sequence=request_sequence,
                        )
                    )
                )
            except asyncio.CancelledError:
                settle("succeeded")
                raise
            except Exception:
                return await command(
                    lambda: self.fail(prepared, "unavailable", ("planning_completion_failed",))
                )
            if isinstance(result, PlanningOperation):
                return result
            # The candidate failed validation: the layered outcome is already
            # committed by complete(); carry the diagnostics into the next attempt.
            diagnostics = result
            attempt += 1
        return await command(lambda: self.fail(prepared, "invalid", diagnostics))

    async def _invalid_payload(self, old, *, command, attempt, request_sequence, reason):
        await command(
            lambda: self.journal.transact(
                lambda _: self._validation_outcome_in_txn(
                    old.planning_operation_id,
                    old.session_id,
                    attempt_display=attempt + 1,
                    request_sequence=request_sequence,
                    outcome="invalid",
                    reason=reason,
                )
            )
        )

    async def _failed_request(self, old, *, command, attempt, request_sequence, settle, reason):
        """Settle a transport-level failure, then terminate the operation."""
        await command(lambda: settle("failed", reason))
        await command(
            lambda old=old, attempt=attempt, request_sequence=request_sequence, reason=reason: (
                self.journal.transact(
                    lambda _: self._validation_outcome_in_txn(
                        old.planning_operation_id,
                        old.session_id,
                        attempt_display=attempt + 1,
                        request_sequence=request_sequence,
                        outcome="not_produced",
                        reason=reason,
                    )
                )
            )
        )
        return await command(
            lambda prepared_old=old: self._fail_by_operation(prepared_old, "unavailable", (reason,))
        )

    def _fail_by_operation(self, old, code, diagnostics):
        fresh = self.repo.operation(self.workspace_id, old.session_id, old.planning_operation_id)
        if fresh is None or fresh.status not in {"running", "queued"}:
            return fresh if fresh is not None else old
        return self.operations.finish(
            fresh, status="failed", error_code=code, diagnostics=diagnostics
        )

    def fail(self, prepared, code, diagnostics):
        old = self.get_operation(
            prepared.request.session_id, prepared.operation.planning_operation_id
        )
        if old.status not in {"running", "queued"}:
            return old
        return self.operations.finish(
            old, status="failed", error_code=code, diagnostics=diagnostics
        )

    def _normalize_candidate(self, prepared, spec, binding, base):
        source, metadata = normalize(
            spec,
            prepared.request.task,
            binding.planning_binding_id,
            self.workspace.catalog.nodes(),
            constraints=prepared.context.constraints,
            saved_access_mode=prepared.context.task_access_mode,
            scope_task=prepared.context.task_contract,
        )
        parent = None
        if binding.mode == "change" and binding.parent_run_id and base is not None:
            parent = self.journal.workflows.get_run(self.workspace_id, binding.parent_run_id)
            past = (
                workflow_past_node_ids(self.journal, parent)
                if parent is not None
                else set(prepared.past_node_ids)
            )
            version = self.repo.version(self.workspace_id, base.draft_id, base.row_version)
            previous = version.node_metadata if version is not None else {}
            metadata = {
                **{node_id: info for node_id, info in previous.items() if node_id in past},
                **{node_id: info for node_id, info in metadata.items() if node_id not in past},
            }
            source = enforce_review(pin_past(base.source, source, past), metadata)
        return source, metadata, parent

    def complete(self, prepared, spec, *, attempt=None, request_sequence=None):
        old = self.get_operation(
            prepared.request.session_id, prepared.operation.planning_operation_id
        )
        if old.status not in {"running", "queued"}:
            return old
        binding = self.repo.binding(self.workspace_id, old.session_id, old.planning_binding_id)
        base = (
            self.workspace.drafts.get(binding.current_draft_id).draft
            if binding.current_draft_id
            else None
        )
        source, metadata, parent = self._normalize_candidate(prepared, spec, binding, base)
        stale_parent = parent is not None and (
            (
                prepared.parent_row_version is not None
                and parent.row_version != prepared.parent_row_version
            )
            or (
                bool((prepared.replan_facts or {}).get("user_change"))
                and not parent.pause_requested
            )
        )
        if (
            parent is not None
            and not stale_parent
            and source.content_hash == base.source.content_hash
        ):
            return self.operations.finish(
                old,
                status="failed",
                error_code="invalid",
                diagnostics=("replan_no_progress",),
            )
        live_authority = binding.mode == "initial" or binding.parent_run_id is None
        if (
            binding.status != "active"
            or (base.draft_id if base else None) != old.base_draft_id
            or (base.row_version if base else 0) != old.base_draft_version
            or stale_parent
            or (live_authority and self._authority(old.session_id) != prepared.authority_digest)
        ):
            return self.operations.finish(
                old, status="expired", error_code="stale", candidate_source=source
            )
        result, diagnostics = self.workspace.drafts.validate(source)
        errors = tuple(f"{d.code}: {d.message}"[:512] for d in diagnostics if d.severity == "error")
        if attempt is not None and request_sequence is not None:
            attempt_display = int(attempt) + 1
            resolved_sequence = int(request_sequence)
        else:
            open_request = self._open_request(old.planning_operation_id)
            if open_request is not None:
                attempt_display = int(open_request[0]) + 1
                resolved_sequence = int(open_request[1])
            else:
                model_rows = self.repo.outcomes(
                    self.workspace_id, old.planning_operation_id, layer="model_request"
                )
                if model_rows:
                    latest = max(model_rows, key=lambda row: (row[2], row[1]))
                    attempt_display = int(latest[1])
                    resolved_sequence = int(latest[2])
                else:
                    attempt_display = 1
                    resolved_sequence = 0
        request_sequence = resolved_sequence
        if errors or result.candidate is None:
            reason = "; ".join(errors)[:256] if errors else "invalid_graph"
            if request_sequence >= 1:
                self.journal.transact(
                    lambda _: self._validation_outcome_in_txn(
                        old.planning_operation_id,
                        old.session_id,
                        attempt_display=attempt_display,
                        request_sequence=request_sequence,
                        outcome="invalid",
                        reason=reason,
                    )
                )
            return errors or ("invalid_graph",)
        selections = self.editing.resolve_selections(
            source, binding.context_ref, metadata, old.session_id
        )

        def work(_):
            draft, version = self.editing.save_candidate_version(
                source,
                metadata,
                selections,
                old.command_id,
                "llm_generate" if old.operation == "generate" else "llm_revise",
                base=base,
            )
            if request_sequence >= 1:
                self._validation_outcome_in_txn(
                    old.planning_operation_id,
                    old.session_id,
                    attempt_display=attempt_display,
                    request_sequence=request_sequence,
                    outcome="valid",
                    reason=None,
                    saved={"draft_id": draft.draft_id, "draft_version": version.version},
                )
            self.repo.save_binding(
                binding.model_copy(
                    update={
                        "current_draft_id": draft.draft_id,
                        "row_version": binding.row_version + 1,
                        "updated_at": self.journal.now(),
                    }
                ),
                expected=binding.row_version,
            )
            return self.operations.finish(
                old,
                status="succeeded",
                result_draft_id=draft.draft_id,
                result_draft_version=version.version,
            )

        return self.journal.transact(work)

    def recover(self):
        self._recover_operations(shutdown=False)

    def _recover_operations(self, *, shutdown):
        reason = "shutdown" if shutdown else "needs_recovery"
        for stale in self.repo.active_operations(self.workspace_id):
            identity = stale.planning_operation_id
            preparation = stale.replan_preparation
            diagnostic = "planning_interrupted: retry with a new command"
            if preparation is not None and not self.repo.outcomes(
                self.workspace_id, identity, layer="model_request"
            ):
                diagnostic = "planning_undispatched: retry with a new command"

            def work(_journal, stale=stale, diagnostic=diagnostic, preparation=preparation):
                self._settle_open_request_in_txn(stale, outcome="interrupted", reason=reason)
                if shutdown:
                    self.operations.finish(
                        stale,
                        status="cancelled",
                        cancelled_at=self.journal.now(),
                        cancel_reason="shutdown",
                    )
                else:
                    self.operations.finish(
                        stale,
                        status="failed",
                        error_code="needs_recovery",
                        diagnostics=(diagnostic,),
                    )
                coordinator = getattr(self.context.runtime, "replan", None)
                if coordinator is not None and preparation is not None:
                    parent_run_id = preparation.facts.get("parent_run_id")
                    if parent_run_id and preparation.signal_ids:
                        coordinator.dismiss_signals(
                            parent_run_id,
                            signal_ids=preparation.signal_ids,
                            status="dispatch_failed",
                            reason="planning_interrupted",
                            decided_by="system",
                            command_id=stale.command_id,
                        )

            self.journal.transact(work)

        # User cancellation can commit before its in-flight model wait resolves.
        # Settle any such request left open by shutdown or a process crash.
        for operation in self.repo.terminal_operations_with_open_requests(self.workspace_id):
            self.journal.transact(
                lambda _, operation=operation: self._settle_open_request_in_txn(
                    operation,
                    outcome="interrupted",
                    reason=reason,
                )
            )

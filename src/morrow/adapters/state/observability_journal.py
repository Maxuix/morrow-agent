"""SQLite persistence for bounded AgentRun request and terminal observations."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from datetime import UTC, datetime

from morrow.adapters.state.transaction import SqliteJournalBackend
from morrow.core.compaction import TokenAccountingBasis
from morrow.core.context_manifest import ContextManifest, verify_context_request_chain
from morrow.core.domain import DurableAgentRun
from morrow.core.models import (
    AgentStopCode,
    FinishReason,
    ModelCost,
    ModelErrorCode,
    ModelFinishReason,
    ModelUsage,
    ModelUsageDetails,
    UsageAvailability,
)
from morrow.core.observability import (
    MODEL_REQUEST_ID_PREFIX,
    AgentRunObservation,
    AgentRunRetryProgress,
    AgentRunTerminalMetrics,
    ModelRequestObservation,
    ModelRequestPurpose,
    ModelRequestState,
    ObservationPoint,
    ObservationSpan,
    ToolTerminalCounts,
)
from morrow.core.ports import IdSource
from morrow.core.prompt import PromptProfileEvidence
from morrow.core.store import StorageError, StorageErrorCode
from morrow.core.workflows.runs import WorkflowRun


def _unix(value: datetime) -> int:
    return int(value.timestamp())


def _from_unix(value: object) -> datetime:
    return datetime.fromtimestamp(int(value), UTC)


def _optional_unix(value: datetime | None) -> int | None:
    return _unix(value) if value is not None else None


def _optional_bool(value: object) -> bool | None:
    if value is None:
        return None
    if value not in (0, 1, False, True):
        raise StorageError(
            StorageErrorCode.NEEDS_REPAIR,
            "AgentRun boolean observation is not safe to read",
        )
    return bool(value)


def _optional_json(value) -> str | None:
    if value is None:
        return None
    return json.dumps(
        value.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _optional_model(raw: object, schema):
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise StorageError(
            StorageErrorCode.NEEDS_REPAIR,
            "AgentRun request evidence is not safe to read",
        )
    try:
        value = schema.model_validate_json(raw)
    except (TypeError, ValueError):
        raise StorageError(
            StorageErrorCode.NEEDS_REPAIR,
            "AgentRun request evidence is not safe to read",
        ) from None
    if _optional_json(value) != raw:
        raise StorageError(
            StorageErrorCode.NEEDS_REPAIR,
            "AgentRun request evidence is not canonical",
        )
    return value


_REQUEST_COLUMNS = (
    "model_request_id, workspace_id, agent_run_id, attempt_ordinal, state, admitted_at_unix, "
    "settled_at_unix, estimated_request_chars, request_char_budget, cleared_cycle_count, "
    "dropped_turn_count, dropped_cycle_count, dropped_record_count, tool_rounds, tool_calls, "
    "finish_reason, error_code, usage_availability, input_tokens, output_tokens, total_tokens, "
    "cost_availability, cost_amount_minor, cost_currency, cost_source, purpose, "
    "prompt_evidence_json, policy_schema_version, "
    "estimated_context_tokens, context_window_tokens, reserve_tokens, keep_recent_tokens, "
    "accounting_basis, compaction_required, usage_details_json, timing_json, context_manifest_json"
)
_REQUEST_VALUE_COUNT = 37


class SqliteObservabilityJournal:
    """One narrow repository for request admission, settlement and run finalization."""

    def __init__(
        self,
        backend: SqliteJournalBackend,
        *,
        id_source: IdSource,
        get_agent_run: Callable[[str, str], DurableAgentRun | None],
        list_tool_executions: Callable[[str, str], tuple] | None = None,
    ) -> None:
        self.backend = backend
        self.id_source = id_source
        self.get_agent_run = get_agent_run
        self.list_tool_executions = list_tool_executions
        # One committed immutable prefix per active run. Never trust a cached
        # prefix across a connection change, external commit or explicit audit.
        self._verified_tails = {}

    def count_lineage_agent_requests(
        self, workspace_id: str, lineage_budget_root_run_id: str
    ) -> int:
        """Durable purpose=agent admissions across one whole continuation lineage.

        Stage 8 continuation children share their root's budget; an initial run
        is its own root.
        """

        row = self.backend.read_one(
            "SELECT COUNT(*) FROM agent_run_model_requests r "
            "WHERE r.workspace_id=? AND r.purpose='agent' AND r.agent_run_id IN ("
            "SELECT s.agent_run_id FROM workflow_node_segments s "
            "JOIN workflow_runs wr ON s.workflow_run_id = wr.workflow_run_id "
            "WHERE wr.workspace_id=? AND wr.lineage_budget_root_run_id=? "
            "AND s.agent_run_id IS NOT NULL)",
            (workspace_id, workspace_id, lineage_budget_root_run_id),
        )
        return int(row[0]) if row else 0

    def admit_model_request(
        self,
        workspace_id: str,
        *,
        agent_run_id: str,
        attempt_ordinal: int,
        estimated_request_chars: int,
        request_char_budget: int,
        cleared_cycle_count: int = 0,
        dropped_turn_count: int = 0,
        dropped_cycle_count: int = 0,
        dropped_record_count: int = 0,
        tool_rounds: int = 0,
        tool_calls: int = 0,
        purpose: ModelRequestPurpose | str = ModelRequestPurpose.AGENT,
        prompt_evidence: PromptProfileEvidence | None = None,
        context_manifest: ContextManifest | None = None,
        policy_schema_version: int = 2,
        estimated_context_tokens: int | None = None,
        context_window_tokens: int | None = None,
        reserve_tokens: int | None = None,
        keep_recent_tokens: int | None = None,
        accounting_basis: TokenAccountingBasis | str | None = None,
        compaction_required: bool | None = None,
        model_request_id: str | None = None,
        admitted_at: datetime | None = None,
        started: ObservationPoint | None = None,
    ) -> ModelRequestObservation:
        run = self._require_run(workspace_id, agent_run_id)
        stamp = admitted_at or self.backend.now()
        request_id = (
            model_request_id
            or (context_manifest.model_request_id if context_manifest is not None else None)
            or self.id_source.new_id(MODEL_REQUEST_ID_PREFIX)
        )
        if context_manifest is not None:
            if context_manifest.model_request_id not in (None, request_id):
                raise ValueError("request context manifest identity differs")
            context_manifest = ContextManifest.model_validate(
                {
                    **context_manifest.model_dump(mode="json"),
                    "model_request_id": request_id,
                }
            )
        candidate = ModelRequestObservation(
            model_request_id=request_id,
            workspace_id=workspace_id,
            agent_run_id=agent_run_id,
            attempt_ordinal=attempt_ordinal,
            admitted_at=stamp,
            timing=ObservationSpan(start=started) if started is not None else None,
            estimated_request_chars=estimated_request_chars,
            request_char_budget=request_char_budget,
            cleared_cycle_count=cleared_cycle_count,
            dropped_turn_count=dropped_turn_count,
            dropped_cycle_count=dropped_cycle_count,
            dropped_record_count=dropped_record_count,
            tool_rounds=tool_rounds,
            tool_calls=tool_calls,
            purpose=purpose,
            prompt_evidence=prompt_evidence,
            context_manifest=context_manifest,
            policy_schema_version=policy_schema_version,
            estimated_context_tokens=estimated_context_tokens,
            context_window_tokens=context_window_tokens,
            reserve_tokens=reserve_tokens,
            keep_recent_tokens=keep_recent_tokens,
            accounting_basis=accounting_basis,
            compaction_required=compaction_required,
        )

        def work() -> ModelRequestObservation:
            existing = self._request_by_ordinal(workspace_id, agent_run_id, attempt_ordinal)
            if existing is not None:
                if self._same_admission(existing, candidate):
                    return existing
                raise StorageError(
                    StorageErrorCode.UNAVAILABLE,
                    "AgentRun model request admission conflicts with an existing ordinal",
                )
            by_id = self.get_model_request(workspace_id, candidate.model_request_id)
            if by_id is not None:
                if self._same_admission(by_id, candidate):
                    return by_id
                raise StorageError(
                    StorageErrorCode.UNAVAILABLE,
                    "AgentRun model request identifier is already in use",
                )
            if candidate.context_manifest is not None:
                key = (workspace_id, agent_run_id)
                version = self.backend.read_one("PRAGMA data_version", ())[0]
                tail = self._verified_tails.get(key)
                if tail and tail[0] == version and tail[1] + 1 == attempt_ordinal:
                    try:
                        verify_context_request_chain(run.snapshot, (candidate,), previous=tail[2])
                    except ValueError as exc:
                        raise StorageError(
                            StorageErrorCode.NEEDS_REPAIR,
                            "request context revision lineage differs",
                        ) from exc
                else:
                    self._verify_context_lineage(run, candidate)
            cap = run.snapshot.max_agent_generation_requests
            if cap is not None and candidate.purpose is ModelRequestPurpose.AGENT:
                count = self.backend.read_one(
                    "WITH RECURSIVE lineage(id) AS (SELECT ? UNION "
                    "SELECT r.resume_of_agent_run_id FROM agent_runs r JOIN lineage l "
                    "ON r.agent_run_id=l.id WHERE r.resume_of_agent_run_id IS NOT NULL) "
                    "SELECT COUNT(*) FROM agent_run_model_requests WHERE agent_run_id IN "
                    "(SELECT id FROM lineage) AND purpose='agent'",
                    (agent_run_id,),
                )[0]
                if count >= cap:
                    raise StorageError(
                        StorageErrorCode.BUDGET_EXHAUSTED,
                        "budget_exhausted: Agent generation request limit reached",
                    )
            if candidate.purpose in {ModelRequestPurpose.AGENT, ModelRequestPurpose.COMPACTION}:
                workflow_rows = self.backend.read_all(
                    "SELECT wr.body_json FROM workflow_runs wr "
                    "WHERE wr.workspace_id=? AND wr.workflow_run_id IN ("
                    "SELECT s.workflow_run_id FROM workflow_node_segments s "
                    "WHERE s.workspace_id=? AND s.agent_run_id=?)",
                    (workspace_id, workspace_id, agent_run_id),
                )
                if len(workflow_rows) > 1:
                    raise StorageError(
                        StorageErrorCode.NEEDS_REPAIR,
                        "AgentRun belongs to more than one Workflow lineage",
                    )
                if workflow_rows:
                    workflow = WorkflowRun.model_validate_json(workflow_rows[0][0])
                    workflow_cap = workflow.budget_snapshot.max_agent_generation_requests
                    if (
                        candidate.purpose is ModelRequestPurpose.AGENT
                        and workflow_cap is not None
                        and self.count_lineage_agent_requests(
                            workspace_id, workflow.effective_lineage_budget_root_run_id
                        )
                        >= workflow_cap
                    ):
                        raise StorageError(
                            StorageErrorCode.BUDGET_EXHAUSTED,
                            "budget_exhausted: Workflow lineage request limit reached",
                        )
                    if (
                        workflow.admission_deadline_at is not None
                        and stamp > workflow.admission_deadline_at
                    ):
                        raise StorageError(
                            StorageErrorCode.UNAVAILABLE,
                            "deadline_exceeded: Workflow lineage admission deadline reached",
                        )
            self.backend.executor().execute(
                f"INSERT INTO agent_run_model_requests({_REQUEST_COLUMNS}) VALUES ({', '.join('?' for _ in range(_REQUEST_VALUE_COUNT))})",
                self._request_values(candidate),
            )
            stored = self.get_model_request(workspace_id, candidate.model_request_id)
            if stored is None:
                raise StorageError(
                    StorageErrorCode.NEEDS_REPAIR,
                    "AgentRun model request could not be read after admission",
                )
            if stored.context_manifest is not None:

                def remember():
                    if len(self._verified_tails) >= 32:
                        self._verified_tails.pop(next(iter(self._verified_tails)))
                    self._verified_tails[key] = (
                        version,
                        attempt_ordinal,
                        stored.context_manifest.revision,
                    )

                self.backend.after_commit(remember)
            return stored

        return self.backend.transact(work)

    def settle_model_request(
        self,
        workspace_id: str,
        model_request_id: str,
        *,
        state: ModelRequestState | str,
        finish_reason: ModelFinishReason | str | None = None,
        error_code: ModelErrorCode | str | None = None,
        usage: ModelUsage | None = None,
        cost: ModelCost | None = None,
        settled_at: datetime | None = None,
        ended: ObservationPoint | None = None,
        first_response: ObservationPoint | None = None,
    ) -> ModelRequestObservation:
        selected_state = ModelRequestState(state)
        if selected_state is ModelRequestState.ADMITTED:
            raise StorageError(
                StorageErrorCode.UNAVAILABLE,
                "AgentRun model request cannot settle to admitted",
            )
        existing = self.get_model_request(workspace_id, model_request_id)
        if existing is None:
            raise StorageError(StorageErrorCode.NOT_FOUND, "AgentRun model request is missing")
        timing = existing.timing
        if timing is not None and ended is not None:
            timing = ObservationSpan(start=timing.start, end=ended, first_response=first_response)
        try:
            candidate = ModelRequestObservation.model_validate(
                {
                    **existing.model_dump(mode="python"),
                    "state": selected_state,
                    # The settled_at_unix column is ordered by contract. The measured
                    # UTC endpoints in timing retain any wall-clock regression.
                    "settled_at": settled_at or max(self.backend.now(), existing.admitted_at),
                    "timing": timing,
                    "finish_reason": (
                        ModelFinishReason(finish_reason) if finish_reason is not None else None
                    ),
                    "error_code": ModelErrorCode(error_code) if error_code is not None else None,
                    "usage": usage or ModelUsage.unavailable(),
                    "cost": cost or ModelCost.unavailable(),
                },
                strict=True,
            )
        except (TypeError, ValueError):
            raise StorageError(
                StorageErrorCode.UNAVAILABLE,
                "AgentRun model request settlement is invalid",
            ) from None

        def work() -> ModelRequestObservation:
            current = self.get_model_request(workspace_id, model_request_id)
            if current is None:
                raise StorageError(StorageErrorCode.NOT_FOUND, "AgentRun model request is missing")
            if current.state is not ModelRequestState.ADMITTED:
                if current.model_copy(update={"settled_at": candidate.settled_at}) == candidate:
                    return current
                raise StorageError(
                    StorageErrorCode.UNAVAILABLE,
                    "AgentRun model request was already settled differently",
                )
            self.backend.executor().execute(
                "UPDATE agent_run_model_requests SET state = ?, settled_at_unix = ?, "
                "finish_reason = ?, error_code = ?, usage_availability = ?, input_tokens = ?, "
                "output_tokens = ?, total_tokens = ?, cost_availability = ?, "
                "cost_amount_minor = ?, cost_currency = ?, cost_source = ?, "
                "usage_details_json = ?, timing_json = ? "
                "WHERE model_request_id = ? AND workspace_id = ? AND state = 'admitted'",
                (
                    candidate.state.value,
                    _unix(candidate.settled_at),
                    candidate.finish_reason.value if candidate.finish_reason else None,
                    candidate.error_code.value if candidate.error_code else None,
                    candidate.usage.availability.value,
                    candidate.usage.input_tokens,
                    candidate.usage.output_tokens,
                    candidate.usage.total_tokens,
                    candidate.cost.availability.value,
                    candidate.cost.amount_minor,
                    candidate.cost.currency,
                    candidate.cost.source,
                    _optional_json(candidate.usage.details),
                    _optional_json(candidate.timing),
                    model_request_id,
                    workspace_id,
                ),
            )
            stored = self.get_model_request(workspace_id, model_request_id)
            if stored is None:
                raise StorageError(
                    StorageErrorCode.NEEDS_REPAIR,
                    "AgentRun model request could not be read after settlement",
                )
            return stored

        return self.backend.transact(work)

    def finalize_agent_run(
        self,
        workspace_id: str,
        *,
        agent_run_id: str,
        finish_reason: FinishReason | str,
        stop_code: AgentStopCode | str | None = None,
        stop_detail: str | None = None,
        model_attempts: int = 0,
        retry_count: int = 0,
        tool_rounds: int = 0,
        tool_calls: int = 0,
        max_estimated_request_chars: int | None = None,
        request_char_budget: int | None = None,
        cleared_cycle_count: int | None = None,
        dropped_turn_count: int | None = None,
        dropped_cycle_count: int | None = None,
        dropped_record_count: int | None = None,
        usage: ModelUsage | None = None,
        cost: ModelCost | None = None,
        policy_schema_version: int = 2,
        max_context_tokens: int | None = None,
        last_context_tokens: int | None = None,
        context_window_tokens: int | None = None,
        reserve_tokens: int | None = None,
        keep_recent_tokens: int | None = None,
        accounting_basis: TokenAccountingBasis | str | None = None,
        compaction_count: int = 0,
        overflow_recovery_count: int = 0,
        validation_outcome: str = "not_run",
        execution_finished: bool = False,
        goal_verification: str = "unverified",
        finalized_at: datetime | None = None,
        timing: ObservationSpan | None = None,
    ) -> AgentRunTerminalMetrics:
        run = self._require_run(workspace_id, agent_run_id)
        task_run_id = self._task_run_id(run)
        try:
            selected_finish_reason = FinishReason(finish_reason)
            selected_stop_code = AgentStopCode(stop_code) if stop_code is not None else None
        except (TypeError, ValueError):
            raise StorageError(
                StorageErrorCode.UNAVAILABLE,
                "AgentRun terminal metrics finish facts are invalid",
            ) from None
        if (
            selected_finish_reason
            in (FinishReason.STOP, FinishReason.STEERED, FinishReason.CANCELLED)
            and selected_stop_code is not None
        ) or (
            selected_finish_reason in (FinishReason.ERROR, FinishReason.INTERRUPTED)
            and selected_stop_code is None
        ):
            raise StorageError(
                StorageErrorCode.UNAVAILABLE,
                "AgentRun terminal metrics finish facts are inconsistent",
            )
        requests = self.list_model_requests(workspace_id, agent_run_id)
        if any(item.state is ModelRequestState.ADMITTED for item in requests):
            raise StorageError(
                StorageErrorCode.UNAVAILABLE,
                "unsettled AgentRun model requests prevent terminal finalization",
            )
        aggregate_usage = usage or _aggregate_usage(requests)
        aggregate_cost = cost or _aggregate_cost(requests)
        executions = self._tool_executions(workspace_id, agent_run_id)
        if any(item.state.value != "closed" for item in executions):
            raise StorageError(
                StorageErrorCode.UNAVAILABLE,
                "non-terminal ToolExecutions prevent terminal finalization",
            )
        counts = self._tool_counts(executions)
        persisted_tool_calls = len(executions)
        persisted_tool_rounds = len(
            {getattr(item, "assistant_record_id", None) or item.turn_id for item in executions}
        )
        candidate = AgentRunTerminalMetrics(
            agent_run_id=agent_run_id,
            workspace_id=workspace_id,
            session_id=run.session_id,
            task_run_id=task_run_id,
            turn_id=run.turn_id,
            finish_reason=selected_finish_reason,
            stop_code=selected_stop_code,
            stop_detail=stop_detail,
            model_attempts=model_attempts,
            retry_count=retry_count,
            tool_rounds=max(tool_rounds, persisted_tool_rounds),
            tool_calls=max(tool_calls, persisted_tool_calls),
            max_estimated_request_chars=(
                max_estimated_request_chars
                if max_estimated_request_chars is not None
                else max((item.estimated_request_chars for item in requests), default=0)
            ),
            request_char_budget=request_char_budget
            or max((item.request_char_budget for item in requests), default=1),
            cleared_cycle_count=(
                cleared_cycle_count
                if cleared_cycle_count is not None
                else sum(item.cleared_cycle_count for item in requests)
            ),
            dropped_turn_count=(
                dropped_turn_count
                if dropped_turn_count is not None
                else sum(item.dropped_turn_count for item in requests)
            ),
            dropped_cycle_count=(
                dropped_cycle_count
                if dropped_cycle_count is not None
                else sum(item.dropped_cycle_count for item in requests)
            ),
            dropped_record_count=(
                dropped_record_count
                if dropped_record_count is not None
                else sum(item.dropped_record_count for item in requests)
            ),
            usage=aggregate_usage,
            cost=aggregate_cost,
            tool_terminal_counts=counts,
            policy_schema_version=policy_schema_version,
            max_context_tokens=max_context_tokens,
            last_context_tokens=last_context_tokens,
            context_window_tokens=context_window_tokens,
            reserve_tokens=reserve_tokens,
            keep_recent_tokens=keep_recent_tokens,
            accounting_basis=accounting_basis,
            compaction_count=compaction_count,
            overflow_recovery_count=overflow_recovery_count,
            validation_outcome=validation_outcome,
            execution_finished=execution_finished,
            goal_verification=goal_verification,
            finalized_at=finalized_at or self.backend.now(),
            timing=timing,
        )

        def work() -> AgentRunTerminalMetrics:
            existing = self._metrics_for_run(workspace_id, agent_run_id)
            if existing is not None:
                if (
                    existing.model_copy(update={"finalized_at": candidate.finalized_at})
                    == candidate
                ):
                    return existing
                raise StorageError(
                    StorageErrorCode.UNAVAILABLE,
                    "AgentRun terminal metrics were already finalized differently",
                )
            self.backend.executor().execute(
                "UPDATE agent_runs SET terminal_metrics_json=? "
                "WHERE agent_run_id=? AND terminal_metrics_json IS NULL",
                (candidate.model_dump_json(), agent_run_id),
            )
            stored = self._metrics_for_run(workspace_id, agent_run_id)
            if stored is None:
                raise StorageError(
                    StorageErrorCode.NEEDS_REPAIR,
                    "AgentRun terminal metrics could not be read after finalization",
                )
            return stored

        return self.backend.transact(work)

    def get_model_request(
        self, workspace_id: str, model_request_id: str
    ) -> ModelRequestObservation | None:
        row = self.backend.read_one(
            f"SELECT {_REQUEST_COLUMNS} FROM agent_run_model_requests "
            "WHERE workspace_id = ? AND model_request_id = ?",
            (workspace_id, model_request_id),
        )
        return _request_from_row(row) if row is not None else None

    def list_model_requests(
        self, workspace_id: str, agent_run_id: str
    ) -> tuple[ModelRequestObservation, ...]:
        rows = self.backend.read_all(
            f"SELECT {_REQUEST_COLUMNS} FROM agent_run_model_requests "
            "WHERE workspace_id = ? AND agent_run_id = ? ORDER BY attempt_ordinal ASC",
            (workspace_id, agent_run_id),
        )
        return tuple(_request_from_row(row) for row in rows)

    def recent_model_requests(self, workspace_id: str, agent_run_id: str, limit: int):
        rows = self.backend.read_all(
            f"SELECT {_REQUEST_COLUMNS}, (SELECT count(*) FROM agent_run_model_requests "
            "WHERE workspace_id = ?1 AND agent_run_id = ?2) FROM agent_run_model_requests "
            "WHERE workspace_id = ?1 AND agent_run_id = ?2 ORDER BY attempt_ordinal DESC LIMIT ?3",
            (workspace_id, agent_run_id, limit),
        )
        return tuple(_request_from_row(row[:-1]) for row in reversed(rows)), rows[0][
            -1
        ] if rows else 0

    def get_terminal_metrics(
        self, workspace_id: str, agent_run_id: str
    ) -> AgentRunTerminalMetrics | None:
        return self._metrics_for_run(workspace_id, agent_run_id)

    def turn_completion_times(
        self, workspace_id: str, turn_ids: Sequence[str]
    ) -> dict[str, datetime]:
        """Return finalized AgentRun completion timestamps keyed by turn_id."""
        unique_ids = sorted({turn_id for turn_id in turn_ids if turn_id})
        if not unique_ids:
            return {}
        rows = self.backend.read_all(
            "SELECT r.turn_id, r.terminal_metrics_json FROM agent_runs r "
            "JOIN sessions s ON s.session_id = r.session_id "
            "WHERE s.workspace_id = ? "
            "AND r.turn_id IN (SELECT value FROM json_each(?)) "
            "AND r.terminal_metrics_json IS NOT NULL "
            "ORDER BY r.created_at_unix ASC, r.rowid ASC",
            (workspace_id, json.dumps(unique_ids)),
        )
        times: dict[str, datetime] = {}
        for row in rows:
            stamp = _finalized_at_from_metrics_json(row[1])
            if stamp is not None:
                times[str(row[0])] = stamp
        return times

    def available_usage(self, workspace_id: str, agent_run_ids) -> set[str]:
        if not agent_run_ids:
            return set()
        return {
            row[0]
            for row in self.backend.read_all(
                "SELECT r.agent_run_id FROM agent_runs r JOIN sessions s ON s.session_id=r.session_id "
                "WHERE s.workspace_id=? AND r.agent_run_id IN (SELECT value FROM json_each(?)) "
                "AND CASE WHEN json_valid(r.terminal_metrics_json) THEN "
                "json_extract(r.terminal_metrics_json,'$.usage.availability') END='available'",
                (workspace_id, json.dumps(sorted(agent_run_ids))),
            )
        }

    def get_agent_run_observation(
        self, workspace_id: str, agent_run_id: str
    ) -> AgentRunObservation | None:
        run = self.get_agent_run(workspace_id, agent_run_id)
        if run is None:
            return None
        task_run_id = self._task_run_id(run)
        metrics = self.get_terminal_metrics(workspace_id, agent_run_id)
        requests = self.list_model_requests(workspace_id, agent_run_id)
        # Finalizing metrics itself requires all admissions to be settled.
        # A durable terminal record independently proves the turn has ended.
        incomplete = any(item.state is ModelRequestState.ADMITTED for item in requests) and (
            metrics is not None
            or self.backend.read_one(
                "SELECT 1 FROM conversation_records WHERE session_id=? AND kind='terminal' "
                "AND json_extract(payload_json,'$.turn_id')=? LIMIT 1",
                (run.session_id, run.turn_id),
            )
            is not None
        )
        return AgentRunObservation(
            agent_run_id=run.agent_run_id,
            workspace_id=workspace_id,
            session_id=run.session_id,
            task_run_id=task_run_id,
            turn_id=run.turn_id,
            resume_of_agent_run_id=run.resume_of_agent_run_id,
            created_at=run.created_at,
            terminal_metrics=metrics,
            retry_progress=self.get_retry_progress(workspace_id, agent_run_id),
            requests=requests,
            settlement_incomplete=incomplete,
        )

    def get_retry_progress(
        self, workspace_id: str, agent_run_id: str
    ) -> AgentRunRetryProgress | None:
        row = self.backend.read_one(
            "SELECT retry_progress_json FROM agent_runs r JOIN sessions s ON s.session_id=r.session_id "
            "WHERE s.workspace_id = ? AND r.agent_run_id = ?",
            (workspace_id, agent_run_id),
        )
        return _retry_progress_from_json(row[0]) if row is not None and row[0] is not None else None

    def record_retry_progress(
        self,
        workspace_id: str,
        *,
        agent_run_id: str,
        consecutive_model_retries: int,
        total_retry_count: int,
        summary_retry_count: int,
        retry_wait_seconds: float,
        total_retry_wait_seconds: float,
        retry_window_started_at: datetime | None = None,
        updated_at: datetime | None = None,
    ) -> AgentRunRetryProgress:
        self._require_run(workspace_id, agent_run_id)
        candidate = AgentRunRetryProgress(
            agent_run_id=agent_run_id,
            workspace_id=workspace_id,
            consecutive_model_retries=consecutive_model_retries,
            total_retry_count=total_retry_count,
            summary_retry_count=summary_retry_count,
            retry_wait_seconds=retry_wait_seconds,
            total_retry_wait_seconds=total_retry_wait_seconds,
            retry_window_started_at=retry_window_started_at,
            updated_at=updated_at or self.backend.now(),
        )

        def work() -> AgentRunRetryProgress:
            current = self.get_retry_progress(workspace_id, agent_run_id)
            if current is not None:
                if (
                    candidate.total_retry_count < current.total_retry_count
                    or candidate.summary_retry_count < current.summary_retry_count
                    or candidate.total_retry_wait_seconds < current.total_retry_wait_seconds
                ):
                    raise StorageError(
                        StorageErrorCode.UNAVAILABLE,
                        "AgentRun retry progress cannot move backwards",
                    )
                if (
                    candidate.consecutive_model_retries == current.consecutive_model_retries
                    and candidate.total_retry_count == current.total_retry_count
                    and candidate.summary_retry_count == current.summary_retry_count
                    and candidate.retry_wait_seconds == current.retry_wait_seconds
                    and candidate.total_retry_wait_seconds == current.total_retry_wait_seconds
                    and candidate.retry_window_started_at == current.retry_window_started_at
                ):
                    return current
                self.backend.executor().execute(
                    "UPDATE agent_runs SET retry_progress_json=? WHERE agent_run_id=?",
                    (candidate.model_dump_json(), agent_run_id),
                )
            else:
                self.backend.executor().execute(
                    "UPDATE agent_runs SET retry_progress_json=? WHERE agent_run_id=?",
                    (candidate.model_dump_json(), agent_run_id),
                )
            stored = self.get_retry_progress(workspace_id, agent_run_id)
            if stored is None:
                raise StorageError(
                    StorageErrorCode.NEEDS_REPAIR,
                    "AgentRun retry progress could not be read after update",
                )
            return stored

        return self.backend.transact(work)

    def _require_run(self, workspace_id: str, agent_run_id: str) -> DurableAgentRun:
        run = self.get_agent_run(workspace_id, agent_run_id)
        if run is None:
            raise StorageError(StorageErrorCode.NOT_FOUND, "AgentRun is missing")
        return run

    def _task_run_id(self, run: DurableAgentRun) -> str:
        row = self.backend.read_one(
            "SELECT task_run_id FROM turns WHERE turn_id = ? AND session_id = ?",
            (run.turn_id, run.session_id),
        )
        if row is None:
            raise StorageError(
                StorageErrorCode.NEEDS_REPAIR,
                "AgentRun observation subject is not safe to read",
            )
        return str(row[0])

    def _request_by_ordinal(
        self, workspace_id: str, agent_run_id: str, attempt_ordinal: int
    ) -> ModelRequestObservation | None:
        row = self.backend.read_one(
            f"SELECT {_REQUEST_COLUMNS} FROM agent_run_model_requests "
            "WHERE workspace_id = ? AND agent_run_id = ? AND attempt_ordinal = ?",
            (workspace_id, agent_run_id, attempt_ordinal),
        )
        return _request_from_row(row) if row is not None else None

    @staticmethod
    def _same_admission(
        existing: ModelRequestObservation, candidate: ModelRequestObservation
    ) -> bool:
        manifest = existing.context_manifest
        if manifest is not None:
            manifest = manifest.model_copy(update={"model_request_id": candidate.model_request_id})
        return (
            existing.model_copy(
                update={
                    "model_request_id": candidate.model_request_id,
                    "admitted_at": candidate.admitted_at,
                    "timing": candidate.timing,
                    "context_manifest": manifest,
                }
            )
            == candidate
        )

    @staticmethod
    def _request_values(request: ModelRequestObservation) -> tuple[object, ...]:
        return (
            request.model_request_id,
            request.workspace_id,
            request.agent_run_id,
            request.attempt_ordinal,
            request.state.value,
            _unix(request.admitted_at),
            _optional_unix(request.settled_at),
            request.estimated_request_chars,
            request.request_char_budget,
            request.cleared_cycle_count,
            request.dropped_turn_count,
            request.dropped_cycle_count,
            request.dropped_record_count,
            request.tool_rounds,
            request.tool_calls,
            request.finish_reason.value if request.finish_reason else None,
            request.error_code.value if request.error_code else None,
            request.usage.availability.value,
            request.usage.input_tokens,
            request.usage.output_tokens,
            request.usage.total_tokens,
            request.cost.availability.value,
            request.cost.amount_minor,
            request.cost.currency,
            request.cost.source,
            request.purpose.value,
            _optional_json(request.prompt_evidence),
            request.policy_schema_version,
            request.estimated_context_tokens,
            request.context_window_tokens,
            request.reserve_tokens,
            request.keep_recent_tokens,
            request.accounting_basis.value if request.accounting_basis else None,
            int(request.compaction_required) if request.compaction_required is not None else None,
            _optional_json(request.usage.details),
            _optional_json(request.timing),
            _optional_json(request.context_manifest),
        )

    def _verify_context_lineage(self, run, candidate: ModelRequestObservation) -> None:
        try:
            history = self.list_model_requests(candidate.workspace_id, candidate.agent_run_id)
            verify_context_request_chain(run.snapshot, (*history, candidate))
            first = next(
                (item.context_manifest for item in history if item.context_manifest is not None),
                candidate.context_manifest,
            )
            revision = first.revision
            if run.resume_of_agent_run_id is not None or revision.parent_run_digest is not None:
                owner = run.resume_of_agent_run_id
                seen = set()
                parent = None
                while owner is not None and owner not in seen:
                    seen.add(owner)
                    parent = next(
                        (
                            item.context_manifest
                            for item in reversed(
                                self.list_model_requests(candidate.workspace_id, owner)
                            )
                            if item.context_manifest is not None
                        ),
                        None,
                    )
                    if parent is not None:
                        break
                    ancestor = self._require_run(candidate.workspace_id, owner)
                    owner = ancestor.resume_of_agent_run_id
                if revision.parent_run_digest != (
                    parent.revision.digest if parent is not None else None
                ):
                    raise ValueError("request context parent run lineage differs")
        except ValueError as exc:
            raise StorageError(
                StorageErrorCode.NEEDS_REPAIR, "request context revision lineage differs"
            ) from exc

    def verify_context_history(self, workspace_id: str, agent_run_id: str) -> None:
        run = self._require_run(workspace_id, agent_run_id)
        self._verified_tails.pop((workspace_id, agent_run_id), None)
        rows = self.list_model_requests(workspace_id, agent_run_id)
        last = next((row for row in reversed(rows) if row.context_manifest is not None), None)
        if last is not None:
            self._verify_context_lineage(run, last)

    def _metrics_for_run(
        self, workspace_id: str, agent_run_id: str
    ) -> AgentRunTerminalMetrics | None:
        row = self.backend.read_one(
            "SELECT r.terminal_metrics_json FROM agent_runs r JOIN sessions s ON s.session_id=r.session_id "
            "WHERE s.workspace_id = ? AND r.agent_run_id = ?",
            (workspace_id, agent_run_id),
        )
        if row is None or row[0] is None:
            return None
        run = self.get_agent_run(workspace_id, agent_run_id)
        if run is None:
            raise StorageError(
                StorageErrorCode.NEEDS_REPAIR,
                "AgentRun terminal observation subject is not safe to read",
            )
        return _metrics_from_json(
            row[0], workspace_id=workspace_id, run=run, task_run_id=self._task_run_id(run)
        )

    def _tool_executions(self, workspace_id: str, agent_run_id: str) -> tuple:
        if self.list_tool_executions is None:
            return ()
        return tuple(self.list_tool_executions(workspace_id, agent_run_id))

    @staticmethod
    def _tool_counts(executions: tuple) -> ToolTerminalCounts:
        values = {name: 0 for name in ToolTerminalCounts.model_fields}
        for execution in executions:
            name = execution.disposition.value
            if name in values:
                values[name] += 1
        return ToolTerminalCounts(**values)


def _usage_from_columns(
    availability: object, input_tokens, output_tokens, total_tokens, *, details=None
) -> ModelUsage:
    try:
        return ModelUsage(
            availability=UsageAvailability(str(availability)),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            details=details,
        )
    except (TypeError, ValueError) as exc:
        raise StorageError(
            StorageErrorCode.NEEDS_REPAIR, "AgentRun usage observation is not safe to read"
        ) from exc


def _cost_from_columns(availability: object, amount_minor, currency, source) -> ModelCost:
    try:
        return ModelCost(
            availability=UsageAvailability(str(availability)),
            amount_minor=amount_minor,
            currency=currency,
            source=source,
        )
    except (TypeError, ValueError) as exc:
        raise StorageError(
            StorageErrorCode.NEEDS_REPAIR, "AgentRun cost observation is not safe to read"
        ) from exc


def _retry_progress_from_json(raw: object) -> AgentRunRetryProgress:
    try:
        if not isinstance(raw, str):
            raise ValueError("retry progress payload must be text")
        return AgentRunRetryProgress.model_validate_json(raw)
    except (TypeError, ValueError) as exc:
        raise StorageError(
            StorageErrorCode.NEEDS_REPAIR, "AgentRun retry progress is not safe to read"
        ) from exc


def _request_from_row(row: tuple[object, ...]) -> ModelRequestObservation:
    try:
        return ModelRequestObservation(
            model_request_id=str(row[0]),
            workspace_id=str(row[1]),
            agent_run_id=str(row[2]),
            attempt_ordinal=int(row[3]),
            state=ModelRequestState(str(row[4])),
            admitted_at=_from_unix(row[5]),
            settled_at=_from_unix(row[6]) if row[6] is not None else None,
            estimated_request_chars=int(row[7]),
            request_char_budget=int(row[8]),
            cleared_cycle_count=int(row[9]),
            dropped_turn_count=int(row[10]),
            dropped_cycle_count=int(row[11]),
            dropped_record_count=int(row[12]),
            tool_rounds=int(row[13]),
            tool_calls=int(row[14]),
            finish_reason=ModelFinishReason(str(row[15])) if row[15] is not None else None,
            error_code=ModelErrorCode(str(row[16])) if row[16] is not None else None,
            usage=_usage_from_columns(
                row[17],
                row[18],
                row[19],
                row[20],
                details=_optional_model(row[34], ModelUsageDetails),
            ),
            cost=_cost_from_columns(row[21], row[22], row[23], row[24]),
            purpose=ModelRequestPurpose(str(row[25])),
            prompt_evidence=_optional_model(row[26], PromptProfileEvidence),
            policy_schema_version=int(row[27]),
            estimated_context_tokens=int(row[28]) if row[28] is not None else None,
            context_window_tokens=int(row[29]) if row[29] is not None else None,
            reserve_tokens=int(row[30]) if row[30] is not None else None,
            keep_recent_tokens=int(row[31]) if row[31] is not None else None,
            accounting_basis=(TokenAccountingBasis(str(row[32])) if row[32] is not None else None),
            compaction_required=_optional_bool(row[33]),
            timing=_optional_model(row[35], ObservationSpan),
            context_manifest=_optional_model(row[36], ContextManifest),
        )
    except StorageError:
        raise
    except (IndexError, TypeError, ValueError) as exc:
        raise StorageError(
            StorageErrorCode.NEEDS_REPAIR, "AgentRun model request observation is not safe to read"
        ) from exc


def _finalized_at_from_metrics_json(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    finalized_at = data.get("finalized_at")
    if isinstance(finalized_at, str) and finalized_at:
        try:
            parsed = datetime.fromisoformat(finalized_at)
            return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
        except ValueError:
            return None
    return None


def _metrics_from_json(
    raw: object, *, workspace_id: str, run: DurableAgentRun, task_run_id: str
) -> AgentRunTerminalMetrics:
    try:
        value = AgentRunTerminalMetrics.model_validate_json(raw)
        if value.session_id != run.session_id or value.task_run_id != task_run_id:
            raise ValueError("terminal metrics subject mismatch")
        if value.agent_run_id != run.agent_run_id or value.workspace_id != workspace_id:
            raise ValueError("terminal metrics identity mismatch")
        return value
    except StorageError:
        raise
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise StorageError(
            StorageErrorCode.NEEDS_REPAIR, "AgentRun terminal observation is not safe to read"
        ) from exc


def _aggregate_usage(requests: tuple[ModelRequestObservation, ...]) -> ModelUsage:
    if not requests or any(
        item.usage.availability is UsageAvailability.UNAVAILABLE for item in requests
    ):
        return ModelUsage.unavailable()
    input_values = [item.usage.input_tokens for item in requests]
    output_values = [item.usage.output_tokens for item in requests]
    total_values = [item.usage.total_tokens for item in requests]
    values: dict[str, int] = {}
    if all(value is not None for value in input_values):
        values["input_tokens"] = sum(value for value in input_values if value is not None)
    if all(value is not None for value in output_values):
        values["output_tokens"] = sum(value for value in output_values if value is not None)
    if all(value is not None for value in total_values):
        values["total_tokens"] = sum(value for value in total_values if value is not None)
    if "input_tokens" in values and "output_tokens" in values:
        values["total_tokens"] = values["input_tokens"] + values["output_tokens"]
    if not values:
        return ModelUsage.unavailable()
    return ModelUsage(availability=UsageAvailability.AVAILABLE, **values)


def _aggregate_cost(requests: tuple[ModelRequestObservation, ...]) -> ModelCost:
    if not requests or any(
        item.cost.availability is UsageAvailability.UNAVAILABLE for item in requests
    ):
        return ModelCost.unavailable()
    currencies = {item.cost.currency for item in requests}
    sources = {item.cost.source for item in requests}
    if len(currencies) != 1 or len(sources) != 1:
        return ModelCost.unavailable()
    amount = sum(item.cost.amount_minor or 0 for item in requests)
    return ModelCost(
        availability=UsageAvailability.AVAILABLE,
        amount_minor=amount,
        currency=next(iter(currencies)),
        source=next(iter(sources)),
    )


__all__ = ["SqliteObservabilityJournal"]

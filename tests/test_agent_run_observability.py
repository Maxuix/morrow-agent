"""Focused S7P-01 tests for safe AgentRun request and terminal observations."""

from __future__ import annotations

import asyncio
import json
import random
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import BaseModel, ConfigDict

from fixtures.testing import FixedClock, FixedIdSource, ScriptedModelProvider, make_context_builder
from morrow.adapters.state.journal import SqliteOperationalJournal
from morrow.adapters.state.operational import BusyRetryPolicy, OperationalStore
from morrow.application.backup import OperationalBackupService
from morrow.application.bash_tool import BASH_PROVIDER_SCHEMA, BashArguments
from morrow.application.doctor import OperationalDoctor
from morrow.application.tool_persistence import _envelope_from_outcome
from morrow.application.turns import SessionPersistence
from morrow.core.application import ApplicationError
from morrow.core.capabilities import ProcessIsolation
from morrow.core.domain import DurableSession
from morrow.core.execution import ToolExecutionDisposition, ToolExecutionState, tool_declaration
from morrow.core.models import (
    AgentStopCode,
    AssistantMessage,
    FinishReason,
    FunctionToolCall,
    ModelCompletion,
    ModelCost,
    ModelErrorCode,
    ModelEvent,
    ModelFailure,
    ModelFailureOrigin,
    ModelFinishReason,
    ModelRef,
    ModelUsage,
    ModelUsageDetails,
    UsageAvailability,
)
from morrow.core.observability import ObservationPoint
from morrow.core.store import (
    StorageError,
    StorageErrorCode,
    StoreOpenMode,
)
from morrow.runtime.agent import AgentLoop
from morrow.runtime.ids import RandomIdSource
from morrow.runtime.session import Session
from morrow.runtime.tools import (
    ToolErrorCode,
    ToolExecutionOutcome,
    ToolExecutor,
    ToolRegistry,
    make_tool,
)


def _retry() -> BusyRetryPolicy:
    return BusyRetryPolicy(busy_timeout_ms=0, sleep=lambda _delay: None, rng=random.Random(0))


def _open(tmp_path: Path, *, skill_usage=None):
    clock = FixedClock()
    store = OperationalStore(
        tmp_path / "state",
        retry_policy=_retry(),
        clock=clock,
        maintenance_timeout=0,
    )
    handle = store.initialize()
    journal = SqliteOperationalJournal(handle)
    session = Session(session_id="ses_1")
    persistence = SessionPersistence(
        workspace_id="ws_1",
        journal=journal,
        store_session=handle,
        id_source=FixedIdSource(),
        model=ModelRef(provider_id="p", model_id="m"),
        run_policy=make_context_builder().run_policy,
        runtime_instance_id="host-1",
        clock=clock,
        skill_usage=skill_usage,
    )
    journal.create_session(DurableSession(session_id="ses_1", workspace_id="ws_1"))
    persistence.attach(session)
    return handle, journal, session, persistence


def test_terminal_agent_run_records_selected_skill_usage_best_effort(tmp_path):
    class RecordingSkillUsage:
        def __init__(self) -> None:
            self.terminals = []

        def record_terminal(self, terminal) -> None:
            self.terminals.append(terminal)

    skill_usage = RecordingSkillUsage()
    handle, _journal, session, persistence = _open(tmp_path, skill_usage=skill_usage)
    try:
        persistence.submit_user(
            session,
            "use the selected skill",
            "cmsg_1",
            turn_id="turn_1",
            agent_run_id="arun_1",
        )

        terminal = persistence.finalize_agent_run(
            finish_reason=FinishReason.STOP,
            model_attempts=1,
        )

        assert skill_usage.terminals == [terminal]
    finally:
        handle.close()


def test_fresh_schema_embeds_terminal_observation_on_agent_runs(tmp_path):
    handle, _journal, _session, _persistence = _open(tmp_path)
    try:
        objects = handle.run_read(
            lambda executor: executor.execute(
                "SELECT type, name FROM sqlite_master WHERE name = 'agent_run_model_requests'"
            )
        )
        assert objects == (("table", "agent_run_model_requests"),)
        columns = handle.run_read(
            lambda executor: executor.execute("PRAGMA table_info(agent_runs)")
        )
        assert {row[1] for row in columns} >= {"retry_progress_json", "terminal_metrics_json"}
    finally:
        handle.close()


def test_durable_normal_appends_do_not_reload_conversation(tmp_path, monkeypatch):
    handle, journal, session, persistence = _open(tmp_path)
    try:

        def unexpected_reload(*args, **kwargs):
            pytest.fail("normal append must not reload the whole durable conversation")

        monkeypatch.setattr(journal, "load_effective_records", unexpected_reload)
        persistence.submit_user(session, "hello", "cmsg_1", turn_id="turn_1", agent_run_id="arun_1")
        session.append_assistant(AssistantMessage(content="done"))
        session.finish_turn(FinishReason.STOP)
        assert len(session.log.snapshot().public_turns(require_closed=True)) == 1
    finally:
        handle.close()


@pytest.mark.parametrize(
    ("code", "message"),
    [
        (
            StorageErrorCode.BUDGET_EXHAUSTED,
            "budget_exhausted: Workflow lineage request limit reached",
        ),
        (
            StorageErrorCode.UNAVAILABLE,
            "deadline_exceeded: Workflow lineage admission deadline reached",
        ),
    ],
)
def test_session_persistence_preserves_authoritative_lineage_admission_reason(
    tmp_path, monkeypatch, code, message
):
    handle, journal, session, persistence = _open(tmp_path)
    try:
        persistence.submit_user(
            session,
            "hello",
            "cmsg_1",
            turn_id="turn_1",
            agent_run_id="arun_1",
        )

        def reject(*_args, **_kwargs):
            raise StorageError(code, message)

        monkeypatch.setattr(journal, "admit_model_request", reject)
        with pytest.raises(ApplicationError, match=message):
            persistence.admit_model_request(agent_run_id="arun_1")
    finally:
        handle.close()


def test_agent_run_observation_admission_settlement_and_safe_terminal_projection(tmp_path):
    handle, journal, session, persistence = _open(tmp_path)
    try:
        accepted = persistence.submit_user(
            session,
            "hello",
            "cmsg_1",
            turn_id="turn_1",
            agent_run_id="arun_1",
        )
        assert accepted.kind == "accepted"
        assert persistence.current_agent_run_id == "arun_1"

        admitted = persistence.admit_model_request(
            agent_run_id="arun_1",
            attempt_ordinal=1,
            estimated_request_chars=321,
            request_char_budget=1000,
            cleared_cycle_count=2,
            dropped_turn_count=1,
            dropped_cycle_count=3,
            dropped_record_count=8,
            tool_rounds=1,
            tool_calls=2,
        )
        assert admitted.state.value == "admitted"
        assert admitted.attempt_ordinal == 1
        assert admitted.settled_at is None

        settled = persistence.settle_model_request(
            admitted.model_request_id,
            state="completed",
            finish_reason=ModelFinishReason.STOP,
            usage=ModelUsage(
                availability=UsageAvailability.AVAILABLE,
                input_tokens=7,
                output_tokens=5,
                total_tokens=12,
            ),
        )
        assert settled.state.value == "completed"
        assert settled.usage.total_tokens == 12

        terminal = persistence.finalize_agent_run(
            agent_run_id="arun_1",
            finish_reason=FinishReason.STOP,
            stop_code=None,
            model_attempts=1,
            retry_count=0,
            tool_rounds=1,
            tool_calls=2,
            cleared_cycle_count=2,
            dropped_turn_count=1,
            dropped_cycle_count=3,
            dropped_record_count=8,
        )
        assert terminal.finish_reason is FinishReason.STOP
        assert terminal.usage.total_tokens == 12

        inspection = persistence.get_agent_run_observation("arun_1")
        assert inspection.agent_run_id == "arun_1"
        assert [row.attempt_ordinal for row in inspection.requests] == [1]
        encoded = json.dumps(inspection.model_dump(mode="json"), ensure_ascii=False)
        assert "hello" not in encoded
        assert inspection.requests[0].prompt_evidence is None
        assert "project_instructions" not in encoded
        assert "argument" not in encoded
        assert "result" not in encoded
    finally:
        handle.close()


def test_agent_run_observation_settlement_and_terminal_finalization_are_idempotent(tmp_path):
    handle, _journal, session, persistence = _open(tmp_path)
    try:
        persistence.submit_user(
            session,
            "hello",
            "cmsg_1",
            turn_id="turn_1",
            agent_run_id="arun_1",
        )
        admitted = persistence.admit_model_request(
            agent_run_id="arun_1",
            attempt_ordinal=1,
            estimated_request_chars=10,
            request_char_budget=100,
        )
        first = persistence.settle_model_request(
            admitted.model_request_id,
            state="failed",
            error_code=ModelErrorCode.INVALID_RESPONSE,
        )
        second = persistence.settle_model_request(
            admitted.model_request_id,
            state="failed",
            error_code=ModelErrorCode.INVALID_RESPONSE,
        )
        assert second == first

        first_terminal = persistence.finalize_agent_run(
            agent_run_id="arun_1",
            finish_reason=FinishReason.ERROR,
            stop_code=AgentStopCode.INVALID_RESPONSE,
            model_attempts=1,
            retry_count=0,
            tool_rounds=0,
            tool_calls=0,
        )
        second_terminal = persistence.finalize_agent_run(
            agent_run_id="arun_1",
            finish_reason=FinishReason.ERROR,
            stop_code=AgentStopCode.INVALID_RESPONSE,
            model_attempts=1,
            retry_count=0,
            tool_rounds=0,
            tool_calls=0,
        )
        assert second_terminal == first_terminal
    finally:
        handle.close()


def test_agent_run_observation_idempotency_ignores_retry_timestamps(tmp_path):
    handle, _journal, session, persistence = _open(tmp_path)
    try:
        persistence.submit_user(
            session,
            "hello",
            "cmsg_1",
            turn_id="turn_1",
            agent_run_id="arun_1",
        )
        admitted = persistence.admit_model_request(
            agent_run_id="arun_1",
            attempt_ordinal=1,
            estimated_request_chars=10,
            request_char_budget=100,
        )
        persistence.clock.value = persistence.clock.value + timedelta(seconds=1)
        settled = persistence.settle_model_request(
            admitted.model_request_id,
            state="completed",
            finish_reason=ModelFinishReason.STOP,
        )
        persistence.clock.value = persistence.clock.value + timedelta(seconds=1)
        repeated_settlement = persistence.settle_model_request(
            admitted.model_request_id,
            state="completed",
            finish_reason=ModelFinishReason.STOP,
        )
        assert repeated_settlement == settled

        first_terminal = persistence.finalize_agent_run(
            agent_run_id="arun_1",
            finish_reason=FinishReason.STOP,
            model_attempts=1,
        )
        persistence.clock.value = persistence.clock.value + timedelta(seconds=1)
        repeated_terminal = persistence.finalize_agent_run(
            agent_run_id="arun_1",
            finish_reason=FinishReason.STOP,
            model_attempts=1,
        )
        assert repeated_terminal == first_terminal
    finally:
        handle.close()


def test_agent_run_usage_aggregation_marks_incompatible_partial_usage_unavailable(tmp_path):
    handle, _journal, session, persistence = _open(tmp_path)
    try:
        persistence.submit_user(
            session,
            "hello",
            "cmsg_1",
            turn_id="turn_1",
            agent_run_id="arun_1",
        )
        first = persistence.admit_model_request(
            agent_run_id="arun_1",
            attempt_ordinal=1,
            estimated_request_chars=10,
            request_char_budget=100,
        )
        second = persistence.admit_model_request(
            agent_run_id="arun_1",
            attempt_ordinal=2,
            estimated_request_chars=10,
            request_char_budget=100,
        )
        persistence.settle_model_request(
            first.model_request_id,
            state="completed",
            finish_reason=ModelFinishReason.STOP,
            usage=ModelUsage(
                availability=UsageAvailability.AVAILABLE,
                input_tokens=3,
            ),
        )
        persistence.settle_model_request(
            second.model_request_id,
            state="completed",
            finish_reason=ModelFinishReason.STOP,
            usage=ModelUsage(
                availability=UsageAvailability.AVAILABLE,
                output_tokens=4,
            ),
        )

        terminal = persistence.finalize_agent_run(
            agent_run_id="arun_1", finish_reason=FinishReason.STOP, model_attempts=2
        )

        assert terminal.usage.availability is UsageAvailability.UNAVAILABLE
    finally:
        handle.close()


def test_agent_run_observation_rejects_illegal_transition_and_cross_workspace_access(tmp_path):
    handle, journal, session, persistence = _open(tmp_path)
    try:
        persistence.submit_user(
            session,
            "hello",
            "cmsg_1",
            turn_id="turn_1",
            agent_run_id="arun_1",
        )
        admitted = persistence.admit_model_request(
            agent_run_id="arun_1",
            attempt_ordinal=1,
            estimated_request_chars=10,
            request_char_budget=100,
        )
        with pytest.raises(StorageError) as error:
            persistence.finalize_agent_run(
                agent_run_id="arun_1", finish_reason=FinishReason.STOP, model_attempts=1
            )
        assert error.value.code is StorageErrorCode.UNAVAILABLE
        with pytest.raises(StorageError) as error:
            journal.admit_model_request(
                "ws_2",
                agent_run_id="arun_1",
                attempt_ordinal=1,
                estimated_request_chars=10,
                request_char_budget=100,
            )
        assert error.value.code is StorageErrorCode.NOT_FOUND
        persistence.settle_model_request(admitted.model_request_id, state="cancelled")
    finally:
        handle.close()


def test_agent_run_observation_rejects_incomplete_terminal_facts(tmp_path):
    handle, _journal, session, persistence = _open(tmp_path)
    try:
        persistence.submit_user(
            session,
            "hello",
            "cmsg_1",
            turn_id="turn_1",
            agent_run_id="arun_1",
        )
        admitted = persistence.admit_model_request(
            agent_run_id="arun_1",
            attempt_ordinal=1,
            estimated_request_chars=10,
            request_char_budget=100,
        )
        with pytest.raises(StorageError) as error:
            persistence.settle_model_request(admitted.model_request_id, state="completed")
        assert error.value.code is StorageErrorCode.UNAVAILABLE

        with pytest.raises(StorageError) as error:
            persistence.settle_model_request(admitted.model_request_id, state="failed")
        assert error.value.code is StorageErrorCode.UNAVAILABLE

        persistence.settle_model_request(admitted.model_request_id, state="cancelled")
        with pytest.raises(StorageError) as error:
            persistence.finalize_agent_run(
                agent_run_id="arun_1",
                finish_reason=FinishReason.STOP,
                stop_code=AgentStopCode.INTERNAL,
                model_attempts=1,
            )
        assert error.value.code is StorageErrorCode.UNAVAILABLE
    finally:
        handle.close()


def test_model_cost_source_rejects_credential_like_values():
    with pytest.raises(ValueError):
        ModelCost(
            availability=UsageAvailability.AVAILABLE,
            amount_minor=0,
            currency="USD",
            source="token=sk-" + "a" * 20,
        )


def test_agent_run_observation_tampered_typed_json_fails_closed(tmp_path):
    handle, _journal, session, persistence = _open(tmp_path)
    try:
        persistence.submit_user(
            session,
            "hello",
            "cmsg_1",
            turn_id="turn_1",
            agent_run_id="arun_1",
        )
        persistence.finalize_agent_run(
            agent_run_id="arun_1", finish_reason=FinishReason.STOP, model_attempts=0
        )
        handle.run_write(
            lambda executor: executor.execute(
                "UPDATE agent_runs SET terminal_metrics_json = ? WHERE agent_run_id = ?",
                ("{", "arun_1"),
            )
        )
        with pytest.raises(StorageError) as error:
            persistence.get_agent_run_observation("arun_1")
        assert error.value.code is StorageErrorCode.NEEDS_REPAIR
    finally:
        handle.close()


def test_doctor_reports_agent_run_observation_counts_without_writing(tmp_path):
    handle, _journal, session, persistence = _open(tmp_path)
    try:
        persistence.submit_user(
            session,
            "hello",
            "cmsg_1",
            turn_id="turn_1",
            agent_run_id="arun_1",
        )
        persistence.finalize_agent_run(
            agent_run_id="arun_1", finish_reason=FinishReason.STOP, model_attempts=0
        )
    finally:
        handle.close()

    report = OperationalDoctor(OperationalStore(tmp_path / "state")).inspect("ws_1")

    assert "agent_run_observations" in report.checks
    assert report.counts["agent_run_observations"] == 1
    assert report.counts["agent_run_terminal_metrics"] == 1
    assert report.counts["agent_run_open_model_requests"] == 0


def test_backup_carries_agent_run_observation_rows(tmp_path):
    handle, journal, session, persistence = _open(tmp_path)
    try:
        persistence.submit_user(
            session,
            "backup me",
            "cmsg_1",
            turn_id="turn_1",
            agent_run_id="arun_1",
        )
        admitted = persistence.admit_model_request(
            agent_run_id="arun_1",
            attempt_ordinal=1,
            estimated_request_chars=10,
            request_char_budget=100,
        )
        persistence.settle_model_request(
            admitted.model_request_id,
            state="completed",
            finish_reason=ModelFinishReason.STOP,
        )
        persistence.finalize_agent_run(
            agent_run_id="arun_1", finish_reason=FinishReason.STOP, model_attempts=1
        )

        store = OperationalStore(tmp_path / "state", clock=FixedClock())
        backup = OperationalBackupService(store, journal=journal)
        report = backup.create("observability")
        bundle = store.layout.backups_dir / report.bundle_name

        assert backup.verify(bundle).ok
        with sqlite3.connect(bundle / "database.sqlite") as connection:
            rows = connection.execute(
                "SELECT COUNT(*), (SELECT COUNT(*) FROM agent_runs "
                "WHERE terminal_metrics_json IS NOT NULL) "
                "FROM agent_run_model_requests"
            ).fetchone()
        assert rows == (1, 1)
    finally:
        handle.close()


@pytest.mark.asyncio
async def test_agent_loop_observation_records_retry_attempts(tmp_path):
    handle, _journal, session, persistence = _open(tmp_path)
    try:
        provider = ScriptedModelProvider([RuntimeError("transient"), "done"])
        loop = AgentLoop(
            provider,
            ModelRef(provider_id="p", model_id="m"),
            make_context_builder(),
            id_source=FixedIdSource(),
            clock=FixedClock(),
        )

        events = [event async for event in loop.run_task(session, "retry once")]

        assert events[-1].payload["finish_reason"] == FinishReason.STOP.value
        observation = persistence.get_agent_run_observation()
        assert observation is not None
        assert [item.attempt_ordinal for item in observation.requests] == [1, 2]
        assert [item.state.value for item in observation.requests] == ["failed", "completed"]
        assert observation.terminal_metrics is not None
        assert observation.terminal_metrics.model_attempts == 2
        assert observation.terminal_metrics.retry_count == 1
        assert observation.retry_progress is not None
        assert observation.retry_progress.total_retry_count == 1
        assert observation.retry_progress.consecutive_model_retries == 0
        assert observation.retry_progress.retry_wait_seconds == 0
        assert observation.retry_progress.total_retry_wait_seconds > 0
    finally:
        handle.close()


def test_request_timing_survives_wall_clock_rollback_and_readonly_reopen(tmp_path):
    handle, journal, session, persistence = _open(tmp_path)
    try:
        persistence.submit_user(
            session, "private prompt", "cmsg_1", turn_id="turn_1", agent_run_id="arun_1"
        )
        task = persistence.current_task_run_id
        stamp = journal.now()
        start = ObservationPoint(clock_domain_id="1" * 32, offset_seconds=10, at_utc=stamp)
        admitted = persistence.admit_model_request(
            attempt_ordinal=1,
            estimated_request_chars=2,
            request_char_budget=10,
            started=start,
        )
        usage = ModelUsage(
            availability="available",
            input_tokens=7,
            output_tokens=5,
            total_tokens=12,
            details=ModelUsageDetails(
                source="openai_chat_completions",
                snapshot="final",
                cache_read_tokens=2,
                cache_read_in_input=True,
                reasoning_tokens=1,
                reasoning_in_output=True,
            ),
        )
        end = ObservationPoint(
            clock_domain_id=start.clock_domain_id,
            offset_seconds=12,
            at_utc=stamp - timedelta(seconds=5),
        )
        first = start.model_copy(update={"offset_seconds": 11})
        settled = persistence.settle_model_request(
            admitted.model_request_id,
            state="completed",
            finish_reason="stop",
            usage=usage,
            ended=end,
            first_response=first,
        )
        assert settled.timing.seconds == 2
        assert settled.timing.first_response_seconds == 1
        assert settled.timing.end.at_utc < settled.timing.start.at_utc
        open_request = persistence.admit_model_request(
            attempt_ordinal=2,
            estimated_request_chars=2,
            request_char_budget=10,
            started=start,
        )
    finally:
        handle.close()

    store = OperationalStore(tmp_path / "state")
    with store.open(StoreOpenMode.READ_ONLY) as reopened:
        journal = SqliteOperationalJournal(reopened)
        assert journal.accounting.root_task("ws_other", task) is None
        ledger = journal.accounting.root_task("ws_1", task)
        assert ledger == journal.accounting.root_task("ws_1", task)
        assert not ledger.inventory_complete
        assert len(ledger.requests) == 2
        rows = {row.request_id: row for row in ledger.requests}
        assert rows[admitted.model_request_id].usage == usage
        assert rows[admitted.model_request_id].timing.seconds == 2
        assert rows[open_request.model_request_id].state == "admitted"
        assert rows[open_request.model_request_id].timing.seconds is None
        assert "private prompt" not in ledger.model_dump_json()


def test_retry_progress_is_bounded_and_monotonic(tmp_path):
    handle, _journal, session, persistence = _open(tmp_path)
    try:
        persistence.submit_user(
            session,
            "hello",
            "cmsg_1",
            turn_id="turn_1",
            agent_run_id="arun_1",
        )
        saved = persistence.record_retry_progress(
            agent_run_id="arun_1",
            consecutive_model_retries=1,
            total_retry_count=2,
            summary_retry_count=1,
            retry_wait_seconds=3.0,
            total_retry_wait_seconds=5.0,
            retry_window_started_at=FixedClock().now(),
        )
        assert saved.total_retry_count == 2
        assert saved.total_retry_wait_seconds == 5.0
        assert persistence.get_agent_run_observation("arun_1").retry_progress == saved

        with pytest.raises(StorageError) as wait_error:
            persistence.record_retry_progress(
                agent_run_id="arun_1",
                consecutive_model_retries=0,
                total_retry_count=2,
                summary_retry_count=1,
                retry_wait_seconds=0.0,
                total_retry_wait_seconds=4.0,
            )
        assert wait_error.value.code is StorageErrorCode.UNAVAILABLE

        with pytest.raises(StorageError) as error:
            persistence.record_retry_progress(
                agent_run_id="arun_1",
                consecutive_model_retries=0,
                total_retry_count=1,
                summary_retry_count=1,
                retry_wait_seconds=0.0,
                total_retry_wait_seconds=5.0,
            )
        assert error.value.code is StorageErrorCode.UNAVAILABLE
    finally:
        handle.close()


@pytest.mark.asyncio
async def test_agent_loop_cancellation_settles_the_admitted_request(tmp_path):
    class BlockingProvider:
        def __init__(self) -> None:
            self.entered = asyncio.Event()

        async def stream(self, _model, _messages, _tools=()):
            self.entered.set()
            await asyncio.Event().wait()
            yield  # pragma: no cover

    handle, _journal, session, persistence = _open(tmp_path)
    try:
        provider = BlockingProvider()
        loop = AgentLoop(
            provider,
            ModelRef(provider_id="p", model_id="m"),
            make_context_builder(),
            id_source=FixedIdSource(),
            clock=FixedClock(),
        )
        task = asyncio.create_task(_collect_events(loop.run_task(session, "cancel this")))
        await provider.entered.wait()
        task.cancel()
        events = await task

        assert events[-1].payload["finish_reason"] == FinishReason.CANCELLED.value
        observation = persistence.get_agent_run_observation()
        assert observation is not None
        assert observation.requests[0].state.value == "cancelled"
        assert observation.terminal_metrics is not None
        assert observation.terminal_metrics.finish_reason is FinishReason.CANCELLED
    finally:
        handle.close()


@pytest.mark.asyncio
async def test_agent_loop_context_budget_error_still_finalizes_the_agent_run(tmp_path):
    handle, _journal, session, persistence = _open(tmp_path)
    try:
        loop = AgentLoop(
            ScriptedModelProvider(["unreachable"]),
            ModelRef(provider_id="p", model_id="m"),
            make_context_builder(request_char_limit=64),
            id_source=FixedIdSource(),
            clock=FixedClock(),
        )

        events = [event async for event in loop.run_task(session, "too long")]

        assert events[-1].payload["finish_reason"] == FinishReason.ERROR.value
        assert events[-1].payload["stop_code"] == AgentStopCode.CONTEXT_BUDGET.value
        observation = persistence.get_agent_run_observation()
        assert observation is not None
        assert observation.requests == ()
        assert observation.terminal_metrics is not None
        assert observation.terminal_metrics.finish_reason is FinishReason.ERROR
        assert observation.terminal_metrics.stop_code is AgentStopCode.CONTEXT_BUDGET
        assert observation.terminal_metrics.model_attempts == 0
    finally:
        handle.close()


async def _collect_events(aiter):
    return [item async for item in aiter]


def test_unsettled_model_request_is_visible_after_reopen(tmp_path):
    handle, _journal, session, persistence = _open(tmp_path)
    persistence.submit_user(
        session,
        "hello",
        "cmsg_1",
        turn_id="turn_1",
        agent_run_id="arun_1",
    )
    admitted = persistence.admit_model_request(
        agent_run_id="arun_1",
        attempt_ordinal=1,
        estimated_request_chars=10,
        request_char_budget=100,
    )
    assert admitted.state.value == "admitted"
    handle.close()

    with OperationalStore(
        tmp_path / "state", retry_policy=_retry(), clock=FixedClock(), maintenance_timeout=0
    ).open(StoreOpenMode.READ_ONLY) as reopened:
        inspection = SqliteOperationalJournal(reopened).get_agent_run_observation("ws_1", "arun_1")
        assert inspection.requests[0].state.value == "admitted"
        assert inspection.terminal_metrics is None


def test_invalid_argument_diagnostics_retain_only_bounded_path_and_type():
    outcome = ToolExecutionOutcome(
        call_id="call_1",
        name="validate",
        ok=False,
        envelope=json.dumps(
            {
                "ok": False,
                "error": {
                    "code": "invalid_arguments",
                    "message": "bad value",
                    "details": [
                        {"path": "first", "type": "int_parsing", "value": "secret"},
                        {"path": "api_key", "type": "string_type"},
                        {"path": "second", "type": "missing"},
                    ],
                },
            }
        ),
        error_code=ToolErrorCode.INVALID_ARGUMENTS,
    )

    envelope = _envelope_from_outcome(outcome)
    assert [(item.path, item.type) for item in envelope.validation_diagnostics] == [
        ("first", "int_parsing"),
        ("second", "missing"),
    ]
    encoded = json.dumps(envelope.model_dump(mode="json"), ensure_ascii=False)
    assert "secret" not in encoded
    assert "value" not in encoded


@pytest.mark.asyncio
async def test_scripted_agent_repairs_command_shape_without_durable_raw_sentinel(tmp_path):
    async def handler(arguments: BashArguments):
        return {"status": "executed", "command": arguments.command}

    registry = ToolRegistry()
    registry.register(
        make_tool(
            name="bash",
            description="run command",
            arguments_model=BashArguments,
            provider_schema=BASH_PROVIDER_SCHEMA,
            handler=handler,
            recovery_declaration=tool_declaration("bash", process_isolation=ProcessIsolation.HOST),
        )
    )
    executor = ToolExecutor(registry.snapshot(), make_context_builder().run_policy)
    handle, journal, session, persistence = _open(tmp_path)
    sentinel = "raw-command-sentinel"
    provider = ScriptedModelProvider(
        [
            AssistantMessage(
                tool_calls=(
                    FunctionToolCall(
                        id="bad",
                        name="bash",
                        arguments=json.dumps({"command": {"value": sentinel}}),
                    ),
                )
            ),
            AssistantMessage(
                tool_calls=(
                    FunctionToolCall(
                        id="good",
                        name="bash",
                        arguments='{"command":"echo"}',
                    ),
                )
            ),
            AssistantMessage(content="done"),
        ]
    )
    try:
        loop = AgentLoop(
            provider,
            ModelRef(provider_id="p", model_id="m"),
            make_context_builder(),
            id_source=FixedIdSource(),
            clock=FixedClock(),
            tool_executor=executor,
        )
        events = [event async for event in loop.run_task(session, "run it")]

        assert events[-1].payload["finish_reason"] == FinishReason.STOP.value
        first_tool_message = provider.stream_calls[1][-1]
        first_error = json.loads(first_tool_message.content)
        assert first_error["error"]["code"] == ToolErrorCode.INVALID_ARGUMENTS.value
        assert sentinel not in first_tool_message.content
        assert sentinel not in json.dumps([event.payload for event in events], ensure_ascii=False)

        observation = persistence.get_agent_run_observation()
        assert observation is not None
        executions = journal.list_executions("ws_1", agent_run_id=observation.agent_run_id)
        assert len(executions) == 2
        invalid_envelope = executions[0].result_envelope
        assert invalid_envelope is not None
        assert invalid_envelope.validation_diagnostics
        assert sentinel not in json.dumps(invalid_envelope.model_dump(mode="json"))
        assert json.loads(provider.stream_calls[2][-1].content)["result"] == {
            "command": "echo",
            "status": "executed",
        }
    finally:
        handle.close()


@pytest.mark.parametrize(
    "envelope",
    [
        {
            "ok": True,
            "error": {
                "code": "invalid_arguments",
                "details": [{"path": "count", "type": "int_type"}],
            },
        },
        {
            "ok": False,
            "error": {
                "code": "internal",
                "details": [{"path": "count", "type": "int_type"}],
            },
        },
        {"ok": False, "error": {"code": "invalid_arguments", "details": "not-a-list"}},
    ],
)
def test_invalid_argument_diagnostics_require_a_matching_error_envelope(envelope):
    outcome = ToolExecutionOutcome(
        call_id="call_1",
        name="validate",
        ok=bool(envelope["ok"]),
        envelope=json.dumps(envelope),
        error_code=ToolErrorCode.INVALID_ARGUMENTS,
    )

    assert _envelope_from_outcome(outcome).validation_diagnostics == ()


@pytest.mark.asyncio
async def test_agent_loop_persists_invalid_argument_diagnostics_without_values(tmp_path):
    class StrictArguments(BaseModel):
        model_config = ConfigDict(extra="forbid")

        count: int

    async def handler(arguments: StrictArguments):
        return {"count": arguments.count}

    builder = make_context_builder()
    registry = ToolRegistry()
    registry.register(
        make_tool(
            name="strict_count",
            description="strict count",
            arguments_model=StrictArguments,
            handler=handler,
        )
    )
    executor = ToolExecutor(registry.snapshot(), builder.run_policy)
    handle, journal, session, persistence = _open(tmp_path)
    try:
        provider = ScriptedModelProvider(
            [
                AssistantMessage(
                    tool_calls=(
                        FunctionToolCall(
                            id="call_1",
                            name="strict_count",
                            arguments='{"count":"secret"}',
                        ),
                    )
                ),
                AssistantMessage(content="done"),
            ]
        )
        loop = AgentLoop(
            provider,
            ModelRef(provider_id="p", model_id="m"),
            builder,
            id_source=FixedIdSource(),
            clock=FixedClock(),
            tool_executor=executor,
        )

        events = [event async for event in loop.run_task(session, "validate")]

        assert events[-1].payload["finish_reason"] == FinishReason.STOP.value
        observation = persistence.get_agent_run_observation()
        assert observation is not None
        executions = journal.list_executions("ws_1", agent_run_id=observation.agent_run_id)
        assert len(executions) == 1
        envelope = executions[0].result_envelope
        assert envelope is not None
        assert envelope.validation_diagnostics
        assert envelope.validation_diagnostics[0].path == "count"
        assert envelope.validation_diagnostics[0].type == "int_type"
        encoded = json.dumps(executions[0].model_dump(mode="json"), ensure_ascii=False)
        assert "secret" not in encoded
    finally:
        handle.close()


@pytest.mark.asyncio
async def test_agent_loop_records_one_durable_request_and_terminal_metrics(tmp_path):
    handle, _journal, session, persistence = _open(tmp_path)
    try:
        provider = ScriptedModelProvider(["done"])
        loop = AgentLoop(
            provider,
            ModelRef(provider_id="p", model_id="m"),
            make_context_builder(),
            id_source=FixedIdSource(),
            clock=FixedClock(),
        )

        events = [event async for event in loop.run_task(session, "question")]

        assert events[-1].type == "turn.completed"
        assert events[-1].payload["finish_reason"] == FinishReason.STOP.value
        observation = persistence.get_agent_run_observation()
        assert observation is not None
        assert observation.agent_run_id != observation.turn_id
        assert len(observation.requests) == 1
        assert observation.requests[0].state.value == "completed"
        assert observation.requests[0].usage.availability is UsageAvailability.UNAVAILABLE
        assert observation.terminal_metrics is not None
        assert observation.terminal_metrics.finish_reason is FinishReason.STOP
        assert observation.terminal_metrics.model_attempts == 1
        assert observation.terminal_metrics.usage.availability is UsageAvailability.UNAVAILABLE
    finally:
        handle.close()


@pytest.mark.asyncio
async def test_deadline_records_failed_request_and_terminal_metrics(tmp_path):
    class FakeMonotonic:
        value = 0.0

        def __call__(self):
            return self.value

    clock = FakeMonotonic()

    class ContinuousProvider:
        async def stream(self, model, messages, tools=(), *, generation=None):
            del model, messages, tools, generation
            while True:
                clock.value += 1
                yield ModelEvent(kind="activity", activity="reasoning")

    handle, _journal, session, persistence = _open(tmp_path)
    try:
        loop = AgentLoop(
            ContinuousProvider(),
            ModelRef(provider_id="p", model_id="m"),
            make_context_builder(),
            id_source=FixedIdSource(),
            clock=FixedClock(),
            monotonic_clock=clock,
        )

        events = [
            event async for event in loop.run_task(session, "question", run_timeout_seconds=10)
        ]

        assert events[-1].payload["stop_code"] == AgentStopCode.RUN_TIMEOUT.value
        observation = persistence.get_agent_run_observation()
        assert observation is not None
        assert len(observation.requests) == 1
        assert observation.requests[0].state.value == "failed"
        assert observation.requests[0].error_code is ModelErrorCode.TIMEOUT
        assert observation.terminal_metrics is not None
        assert observation.terminal_metrics.stop_code is AgentStopCode.RUN_TIMEOUT
        assert observation.terminal_metrics.model_attempts == 1
    finally:
        handle.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [True, False])
async def test_response_overflow_settles_request_and_preserves_terminal_metrics(tmp_path, streamed):
    class OversizedProvider:
        async def stream(self, model, messages, tools=(), *, generation=None):
            del model, messages, tools, generation
            if streamed:
                yield ModelEvent(kind="text_delta", text="x" * (256 * 1024 + 1))
            else:
                yield ModelEvent(
                    kind="completed",
                    finish_reason=ModelFinishReason.STOP,
                    message=AssistantMessage(content='"' * (128 * 1024)),
                )

    handle, _journal, session, persistence = _open(tmp_path)
    try:
        loop = AgentLoop(
            OversizedProvider(),
            ModelRef(provider_id="p", model_id="m"),
            make_context_builder(),
            id_source=FixedIdSource(),
            clock=FixedClock(),
        )

        events = [event async for event in loop.run_task(session, "question")]

        assert events[-1].payload["stop_code"] == AgentStopCode.MODEL_OUTPUT_LIMIT.value
        observation = persistence.get_agent_run_observation()
        assert observation is not None
        assert len(observation.requests) == 1
        assert observation.requests[0].state.value == "failed"
        assert observation.requests[0].error_code is ModelErrorCode.INVALID_RESPONSE
        assert observation.requests[0].usage.availability is UsageAvailability.UNAVAILABLE
        assert observation.terminal_metrics is not None
        assert observation.terminal_metrics.stop_code is AgentStopCode.MODEL_OUTPUT_LIMIT
        assert observation.terminal_metrics.model_attempts == 1
        terminal = session.log.snapshot().public_turns()[-1].terminal
        assert terminal.output_limit_cause == "message_storage_limit"
        assert observation.terminal_metrics.stop_detail is None
        assert any(event.payload.get("cause_code") == "message_storage_limit" for event in events)
    finally:
        handle.close()


@pytest.mark.asyncio
async def test_unexpected_context_failure_records_internal_source_without_public_change(
    tmp_path, monkeypatch
):
    handle, _journal, session, persistence = _open(tmp_path)
    try:
        builder = make_context_builder()

        def fail_build(*_args, **_kwargs):
            raise RuntimeError("private context failure")

        monkeypatch.setattr(builder, "build", fail_build)
        loop = AgentLoop(
            ScriptedModelProvider(["unused"]),
            ModelRef(provider_id="p", model_id="m"),
            builder,
            id_source=FixedIdSource(),
            clock=FixedClock(),
        )

        events = [event async for event in loop.run_task(session, "question")]

        assert events[-1].payload["finish_reason"] == FinishReason.ERROR.value
        assert events[-1].payload["stop_code"] == AgentStopCode.INTERNAL.value
        assert "stop_detail" not in events[-1].payload
        diagnostics = [
            event.payload
            for event in events
            if event.type == "status.changed" and event.payload.get("status") == "internal_error"
        ]
        assert diagnostics[0]["error_class"] == "RuntimeError"
        assert diagnostics[0]["phase"] == "context_build"
        assert "private context failure" not in str(diagnostics)
        observation = persistence.get_agent_run_observation()
        assert observation is not None and observation.terminal_metrics is not None
        assert observation.terminal_metrics.stop_detail == "context_build"
    finally:
        handle.close()


@pytest.mark.asyncio
async def test_model_internal_failure_origin_reaches_safe_terminal_evidence(tmp_path):
    class Provider:
        async def stream(self, _model, _messages, _tools=()):
            yield ModelEvent(
                kind="error",
                failure=ModelFailure(
                    code=ModelErrorCode.INTERNAL,
                    origin=ModelFailureOrigin.PROVIDER,
                    message="模型服务暂时不可用",
                ),
            )

    handle, _journal, session, persistence = _open(tmp_path)
    try:
        loop = AgentLoop(
            Provider(),
            ModelRef(provider_id="p", model_id="m"),
            make_context_builder(),
            id_source=FixedIdSource(),
            clock=FixedClock(),
        )

        events = [event async for event in loop.run_task(session, "question")]

        assert events[-1].payload["stop_code"] == AgentStopCode.INTERNAL.value
        assert "stop_detail" not in events[-1].payload
        diagnostics = [
            event.payload
            for event in events
            if event.type == "status.changed" and event.payload.get("status") == "internal_error"
        ]
        assert diagnostics[0]["error_class"] == "ModelFailure"
        assert diagnostics[0]["phase"] == "provider_internal"
        observation = persistence.get_agent_run_observation()
        assert observation is not None and observation.terminal_metrics is not None
        assert observation.requests[0].error_code is ModelErrorCode.INTERNAL
        assert observation.terminal_metrics.stop_detail == "provider_internal"
    finally:
        handle.close()


@pytest.mark.asyncio
async def test_terminal_observation_failure_never_changes_task_result(tmp_path, monkeypatch):
    handle, _journal, session, persistence = _open(tmp_path)
    try:

        def fail_observation(**_kwargs):
            raise RuntimeError("observation unavailable")

        monkeypatch.setattr(persistence, "finalize_agent_run", fail_observation)
        loop = AgentLoop(
            ScriptedModelProvider(["done"]),
            ModelRef(provider_id="p", model_id="m"),
            make_context_builder(),
            id_source=FixedIdSource(),
            clock=FixedClock(),
        )

        events = [event async for event in loop.run_task(session, "question")]

        assert events[-1].payload["finish_reason"] == FinishReason.STOP.value
        assert events[-1].payload["text"] == "done"
    finally:
        handle.close()


@pytest.mark.asyncio
async def test_agent_loop_marks_an_empty_provider_stream_as_invalid_response(tmp_path):
    class EmptyProvider:
        async def stream(self, _model, _messages, _tools=()):
            if False:
                yield ModelEvent(kind="text_delta", text="unreachable")

    handle, _journal, session, persistence = _open(tmp_path)
    try:

        async def _no_retry_sleep(_delay: float) -> None:
            return None

        loop = AgentLoop(
            EmptyProvider(),
            ModelRef(provider_id="p", model_id="m"),
            make_context_builder(),
            id_source=FixedIdSource(),
            clock=FixedClock(),
            retry_sleep=_no_retry_sleep,
        )

        events = [event async for event in loop.run_task(session, "empty")]

        assert events[-1].payload["stop_code"] == AgentStopCode.INVALID_RESPONSE.value
        observation = persistence.get_agent_run_observation()
        assert observation is not None and observation.terminal_metrics is not None
        assert len(observation.requests) == 6
        assert [item.state.value for item in observation.requests] == ["failed"] * 6
        assert observation.requests[0].error_code is ModelErrorCode.INVALID_RESPONSE
        assert observation.terminal_metrics.stop_code is AgentStopCode.INVALID_RESPONSE
        assert [message.role for message in session.log.messages_view()] == ["user"]
    finally:
        handle.close()


@pytest.mark.asyncio
async def test_agent_loop_persists_normalized_usage_on_request_and_terminal_metrics(tmp_path):
    class UsageProvider:
        async def stream(self, _model, _messages, _tools=()):
            yield ModelEvent(
                kind="completed",
                finish_reason=ModelFinishReason.STOP,
                message=AssistantMessage(content="done"),
                usage=ModelUsage(
                    availability=UsageAvailability.AVAILABLE,
                    input_tokens=4,
                    output_tokens=2,
                    total_tokens=6,
                ),
            )

    handle, _journal, session, persistence = _open(tmp_path)
    try:
        loop = AgentLoop(
            UsageProvider(),
            ModelRef(provider_id="p", model_id="m"),
            make_context_builder(),
            id_source=FixedIdSource(),
            clock=FixedClock(),
        )

        await _collect_events(loop.run_task(session, "question"))

        observation = persistence.get_agent_run_observation()
        assert observation is not None and observation.terminal_metrics is not None
        assert observation.requests[0].usage.total_tokens == 6
        assert observation.terminal_metrics.usage.input_tokens == 4
        assert observation.terminal_metrics.usage.output_tokens == 2
        assert observation.terminal_metrics.usage.total_tokens == 6
    finally:
        handle.close()


@pytest.mark.asyncio
async def test_agent_loop_uses_a_new_agent_run_for_each_new_turn(tmp_path):
    handle, _journal, session, persistence = _open(tmp_path)
    try:
        loop = AgentLoop(
            ScriptedModelProvider(["first", "second"]),
            ModelRef(provider_id="p", model_id="m"),
            make_context_builder(),
            id_source=FixedIdSource(),
            clock=FixedClock(),
        )

        await _collect_events(loop.run_task(session, "one"))
        first = persistence.get_agent_run_observation()
        await _collect_events(loop.run_task(session, "two"))
        second = persistence.get_agent_run_observation()

        assert first is not None and second is not None
        assert first.agent_run_id != second.agent_run_id
        assert first.turn_id != second.turn_id
        assert first.terminal_metrics is not None
        assert second.terminal_metrics is not None
        assert first.terminal_metrics.finish_reason is FinishReason.STOP
        assert second.terminal_metrics.finish_reason is FinishReason.STOP
    finally:
        handle.close()


@pytest.mark.asyncio
async def test_agent_loop_resume_continues_the_same_agent_run_after_settled_request(tmp_path):
    handle, _journal, session, persistence = _open(tmp_path)
    try:
        persistence.submit_user(
            session,
            "resume me",
            "cmsg_1",
            turn_id="turn_1",
            agent_run_id="arun_1",
        )
        admitted = persistence.admit_model_request(
            agent_run_id="arun_1",
            attempt_ordinal=1,
            estimated_request_chars=10,
            request_char_budget=100,
            cleared_cycle_count=2,
            dropped_turn_count=1,
            dropped_cycle_count=3,
            dropped_record_count=4,
        )
        persistence.settle_model_request(
            admitted.model_request_id,
            state="failed",
            error_code=ModelErrorCode.NETWORK,
        )
        persistence.record_retry_progress(
            agent_run_id="arun_1",
            consecutive_model_retries=1,
            total_retry_count=1,
            summary_retry_count=0,
            retry_wait_seconds=3.0,
            total_retry_wait_seconds=5.0,
            retry_window_started_at=FixedClock().now(),
        )
    finally:
        handle.close()

    store = OperationalStore(
        tmp_path / "state",
        retry_policy=_retry(),
        clock=FixedClock(),
        maintenance_timeout=0,
    )
    reopened = store.open(StoreOpenMode.READ_WRITE)
    try:
        journal = SqliteOperationalJournal(reopened)
        resumed_session = Session(session_id="ses_1")
        resumed_persistence = SessionPersistence(
            workspace_id="ws_1",
            journal=journal,
            store_session=reopened,
            id_source=RandomIdSource(),
            model=ModelRef(provider_id="p", model_id="m"),
            run_policy=make_context_builder().run_policy,
            runtime_instance_id="host-2",
            clock=FixedClock(),
        )
        resumed_persistence.restore_into(resumed_session)
        loop = AgentLoop(
            ScriptedModelProvider(["resumed"]),
            ModelRef(provider_id="p", model_id="m"),
            make_context_builder(),
            id_source=RandomIdSource(),
            clock=FixedClock(),
        )

        events = [
            event async for event in loop.run_task(resumed_session, "", resume_current_turn=True)
        ]

        assert events[-1].payload["finish_reason"] == FinishReason.STOP.value
        observation = resumed_persistence.get_agent_run_observation("arun_1")
        assert observation is not None and observation.terminal_metrics is not None
        assert observation.agent_run_id == "arun_1"
        assert observation.turn_id == "turn_1"
        assert [item.attempt_ordinal for item in observation.requests] == [1, 2]
        assert [item.state.value for item in observation.requests] == ["failed", "completed"]
        assert observation.terminal_metrics.model_attempts == 2
        assert observation.terminal_metrics.cleared_cycle_count == 2
        assert observation.terminal_metrics.dropped_turn_count == 1
        assert observation.terminal_metrics.dropped_cycle_count == 3
        assert observation.terminal_metrics.dropped_record_count == 4
        assert observation.terminal_metrics.retry_count == 1
        assert observation.retry_progress is not None
        assert observation.retry_progress.retry_wait_seconds == 0
        assert observation.retry_progress.total_retry_wait_seconds == 5.0
        assert observation.retry_progress.retry_window_started_at is None
    finally:
        reopened.close()


@pytest.mark.asyncio
async def test_agent_loop_terminal_metrics_count_durable_tool_dispositions(tmp_path):
    class EchoArguments(BaseModel):
        model_config = ConfigDict(extra="forbid")

        value: str

    async def echo(arguments: EchoArguments):
        return {"echo": arguments.value}

    registry = ToolRegistry()
    registry.register(
        make_tool(name="echo", description="echo", arguments_model=EchoArguments, handler=echo)
    )
    executor = ToolExecutor(registry.snapshot(), make_context_builder().run_policy)
    handle, _journal, session, persistence = _open(tmp_path)
    try:
        provider = ScriptedModelProvider(
            [
                AssistantMessage(
                    tool_calls=(
                        FunctionToolCall(
                            id="call_1", name="echo", arguments=json.dumps({"value": "ok"})
                        ),
                    )
                ),
                AssistantMessage(content="done"),
            ]
        )
        loop = AgentLoop(
            provider,
            ModelRef(provider_id="p", model_id="m"),
            make_context_builder(),
            id_source=FixedIdSource(),
            clock=FixedClock(),
            tool_executor=executor,
        )

        events = [event async for event in loop.run_task(session, "use echo")]

        assert events[-1].payload["finish_reason"] == FinishReason.STOP.value
        observation = persistence.get_agent_run_observation()
        assert observation is not None
        assert len(observation.requests) == 2
        assert all(item.state.value == "completed" for item in observation.requests)
        assert observation.terminal_metrics is not None
        metrics = observation.terminal_metrics
        assert metrics.tool_rounds == 1
        assert metrics.tool_calls == 1
        assert metrics.tool_terminal_counts.succeeded == 1
        assert metrics.tool_terminal_counts.terminal_total == 1
        assert metrics.execution_finished
        assert metrics.validation_outcome == "not_run"
        assert metrics.goal_verification == "unverified"
    finally:
        handle.close()


@pytest.mark.asyncio
async def test_agent_loop_closes_multiple_durable_tool_executions_before_finalization(tmp_path):
    class EchoArguments(BaseModel):
        model_config = ConfigDict(extra="forbid")

        value: str

    async def echo(arguments: EchoArguments):
        return {"echo": arguments.value}

    builder = make_context_builder()
    registry = ToolRegistry()
    registry.register(
        make_tool(name="echo", description="echo", arguments_model=EchoArguments, handler=echo)
    )
    executor = ToolExecutor(registry.snapshot(), builder.run_policy)
    handle, journal, session, persistence = _open(tmp_path)
    try:
        provider = ScriptedModelProvider(
            [
                AssistantMessage(
                    tool_calls=(
                        FunctionToolCall(id="call_1", name="echo", arguments='{"value":"one"}'),
                    )
                ),
                AssistantMessage(
                    tool_calls=(
                        FunctionToolCall(id="call_2", name="echo", arguments='{"value":"two"}'),
                    )
                ),
                AssistantMessage(content="done"),
            ]
        )
        loop = AgentLoop(
            provider,
            ModelRef(provider_id="p", model_id="m"),
            builder,
            id_source=FixedIdSource(),
            clock=FixedClock(),
            tool_executor=executor,
        )

        events = [event async for event in loop.run_task(session, "use echo")]

        assert events[-1].payload["finish_reason"] == FinishReason.STOP.value
        observation = persistence.get_agent_run_observation()
        assert observation is not None and observation.terminal_metrics is not None
        executions = journal.list_executions("ws_1", agent_run_id=observation.agent_run_id)
        assert len(executions) == 2
        assert all(item.state is ToolExecutionState.CLOSED for item in executions)
        dispositions = [item.disposition for item in executions]
        assert dispositions.count(ToolExecutionDisposition.SUCCEEDED) == 2
        assert observation.terminal_metrics.tool_terminal_counts.succeeded == 2
        assert observation.terminal_metrics.tool_terminal_counts.cancelled == 0
        assert observation.terminal_metrics.tool_terminal_counts.terminal_total == 2
    finally:
        handle.close()


@pytest.mark.parametrize("summary_finish", (ModelFinishReason.STOP, ModelFinishReason.LENGTH))
@pytest.mark.asyncio
async def test_compaction_shares_request_accounting_and_preserves_usage(tmp_path, summary_finish):
    class Provider:
        calls = 0
        output_limit = None

        async def stream(self, model, messages, tools=()):
            self.calls += 1
            usage = ModelUsage(
                availability="available", input_tokens=100, output_tokens=10, total_tokens=110
            )
            if self.calls == 1:
                yield ModelEvent(
                    kind="error",
                    failure=ModelFailure(
                        code=ModelErrorCode.CONTEXT_OVERFLOW,
                        origin=ModelFailureOrigin.PROVIDER,
                        message="context window exceeded",
                    ),
                    usage=usage,
                )
            else:
                yield ModelEvent(
                    kind="completed",
                    message=AssistantMessage(content="continued"),
                    finish_reason="stop",
                    usage=usage,
                )

        async def complete_result(self, model, messages, *, max_output_tokens):
            self.output_limit = max_output_tokens
            return ModelCompletion(
                content='{"goal":"Continue with API compatibility"}',
                finish_reason=summary_finish,
                usage=ModelUsage(
                    availability="available", input_tokens=400, output_tokens=50, total_tokens=450
                ),
            )

    handle, _, session, persistence = _open(tmp_path)
    builder = make_context_builder(keep_recent_tokens=1)
    ids = FixedIdSource()
    model = ModelRef(provider_id="p", model_id="m")
    try:
        seed_loop = AgentLoop(
            ScriptedModelProvider(["acknowledged"]), model, builder, id_source=ids
        )
        for text in ("Preserve API compatibility", "Continue implementation"):
            [event async for event in seed_loop.run_task(session, text)]
        provider = Provider()
        loop = AgentLoop(provider, model, builder, id_source=ids)
        events = [event async for event in loop.run_task(session, "continue")]
        observation = persistence.get_agent_run_observation()
        assert observation is not None and observation.terminal_metrics is not None
        requests = observation.requests
        assert [r.attempt_ordinal for r in requests] == list(range(1, len(requests) + 1))
        assert requests[0].error_code is ModelErrorCode.CONTEXT_OVERFLOW
        assert requests[0].state.value == "failed"
        assert requests[1].purpose.value == "compaction"
        assert requests[1].usage.total_tokens == 450
        assert provider.output_limit == min(4_096, builder.run_policy.reserve_tokens)
        if summary_finish is ModelFinishReason.STOP:
            assert [r.purpose.value for r in requests] == ["agent", "compaction", "agent"]
            assert session.compaction_entries[-1].usage.total_tokens == 450
            assert observation.terminal_metrics.usage.total_tokens == 670
            assert events[-1].payload["finish_reason"] == "stop"
        else:
            assert requests[1].state.value == "failed"
            assert requests[1].finish_reason is ModelFinishReason.LENGTH
            assert any(
                event.payload.get("status") == "compaction_failure"
                and event.payload["cause_phase"] == "summary_parse"
                and event.payload["cause_code"] == "invalid_response"
                for event in events
            )
            assert not session.compaction_entries
            assert [item.purpose.value for item in requests] == ["agent", "compaction", "agent"]
            assert observation.terminal_metrics.usage.total_tokens == 670
            assert events[-1].payload["finish_reason"] == "stop"
    finally:
        handle.close()


def test_v58_model_request_round_trips_all_tail_fields_without_dead_column(tmp_path):
    from morrow.core.compaction import TokenAccountingBasis
    from morrow.core.context_manifest import ContextManifest, ContextRevision
    from morrow.core.domain import canonical_json_bytes, sha256_digest
    from morrow.core.models import ModelUsage, ModelUsageDetails
    from morrow.core.observability import ObservationPoint, ObservationSpan
    from morrow.core.prompt import PromptProfileEvidence, project_source_selection_digest

    handle, journal, session, persistence = _open(tmp_path)
    try:
        cols = handle.run_read(
            lambda ex: tuple(
                r[1] for r in ex.execute("PRAGMA table_info(agent_run_model_requests)")
            )
        )
        assert "resolved_outcome_contract_json" not in cols
        assert len(cols) == 37

        persistence.submit_user(
            session,
            "check tail columns",
            "cmsg_tail",
            turn_id="turn_tail",
            agent_run_id="arun_tail",
        )
        start = ObservationPoint(
            clock_domain_id="a" * 32,
            offset_seconds=10,
            at_utc=FixedClock().now(),
        )
        end = start.model_copy(update={"offset_seconds": 12})
        first = start.model_copy(update={"offset_seconds": 11})
        selection_digest = project_source_selection_digest([])
        prompt_evidence = PromptProfileEvidence(
            profile_id="main",
            profile_version="1",
            profile_digest="e" * 64,
            project_instruction_resolver_version="v2",
            project_instruction_selection_digest=selection_digest,
        )
        run = journal.get_agent_run("ws_1", "arun_tail")
        patched_snapshot = run.snapshot.model_copy(
            update={
                "prompt_profile_id": prompt_evidence.profile_id,
                "prompt_profile_version": prompt_evidence.profile_version,
                "prompt_profile_digest": prompt_evidence.profile_digest,
                "project_instruction_resolver_version": prompt_evidence.project_instruction_resolver_version,
                "project_instruction_sources": prompt_evidence.project_instruction_sources,
                "project_instruction_selection_digest": prompt_evidence.project_instruction_selection_digest,
            }
        )
        handle.run_write(
            lambda ex: ex.execute(
                "UPDATE agent_runs SET snapshot_json=? WHERE agent_run_id='arun_tail'",
                (patched_snapshot.model_dump_json(),),
            )
        )
        anchor_digest = sha256_digest(canonical_json_bytes(prompt_evidence.model_dump(mode="json")))
        revision = ContextRevision.create(
            agent_run_id="arun_tail",
            number=1,
            admission_digest=anchor_digest,
            selection_digest=selection_digest,
            reason="initial",
            targets=(),
            bindings=(),
            coverage="complete",
        )
        manifest = ContextManifest(
            schema_version=2,
            agent_run_id="arun_tail",
            revision=revision,
            sources=(),
            estimated_context_tokens=200,
            estimator="chars",
            compaction_boundary=0,
            coverage_scope="request",
        )
        admitted = persistence.admit_model_request(
            attempt_ordinal=1,
            estimated_request_chars=42,
            request_char_budget=100,
            started=start,
            prompt_evidence=prompt_evidence,
            policy_schema_version=2,
            estimated_context_tokens=200,
            context_window_tokens=8000,
            reserve_tokens=1000,
            keep_recent_tokens=500,
            accounting_basis=TokenAccountingBasis.PROVIDER_USAGE,
            compaction_required=True,
            context_manifest=manifest,
        )
        usage = ModelUsage(
            availability="available",
            input_tokens=10,
            output_tokens=5,
            total_tokens=15,
            details=ModelUsageDetails(
                source="openai_compatible",
                snapshot="cumulative",
            ),
        )
        settled = persistence.settle_model_request(
            admitted.model_request_id,
            state="completed",
            finish_reason="stop",
            usage=usage,
            ended=end,
            first_response=first,
        )
        loaded = journal.get_model_request("ws_1", admitted.model_request_id)
        listed = journal.list_model_requests("ws_1", "arun_tail")
        recent, total = journal.recent_model_requests("ws_1", "arun_tail", 5)
        assert total == 1

        expected_manifest = manifest.model_copy(
            update={"model_request_id": admitted.model_request_id}
        )
        for obs in (settled, loaded, listed[0], recent[0]):
            assert obs.prompt_evidence == prompt_evidence
            assert obs.policy_schema_version == 2
            assert obs.estimated_context_tokens == 200
            assert obs.context_window_tokens == 8000
            assert obs.reserve_tokens == 1000
            assert obs.keep_recent_tokens == 500
            assert obs.accounting_basis is TokenAccountingBasis.PROVIDER_USAGE
            assert obs.compaction_required is True
            assert obs.usage.details == usage.details
            assert obs.timing == ObservationSpan(start=start, first_response=first, end=end)
            assert obs.context_manifest == expected_manifest
    finally:
        handle.close()

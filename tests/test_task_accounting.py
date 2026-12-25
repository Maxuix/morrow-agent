"""The RealTask collector consumes durable facts with fixed request keys."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from morrow.core.accounting import RequestAccount, TaskRequestLedger, task_accounting_summary
from morrow.core.models import ModelCost, ModelRef, ModelUsage, ModelUsageDetails
from morrow.core.observability import ObservationPoint, ObservationSpan

with pytest.MonkeyPatch.context() as path:
    path.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from evals.project_metrics.accounting import rollup


def point(offset, *, clock="a"):
    return ObservationPoint(
        clock_domain_id=clock * 32,
        offset_seconds=offset,
        at_utc=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=offset),
    )


def request(number, *, purpose="agent", state="completed", usage=None, cost=None):
    return RequestAccount(
        source="agent_run",
        request_id=f"mreq_{number}",
        purpose=purpose,
        state=state,
        ordinal=number,
        model=ModelRef(provider_id="fixture", model_id="scripted"),
        admitted_at=point(number).at_utc,
        settled_at=point(number + 1).at_utc,
        usage=usage or ModelUsage.unavailable(),
        cost=cost or ModelCost.unavailable(),
    )


def test_rollup_deduplicates_preserves_partial_usage_and_unions_parallel_spans():
    usd = ModelCost(availability="available", amount_minor=2, currency="USD", source="fixture")
    eur = ModelCost(availability="available", amount_minor=1, currency="EUR", source="fixture")
    first = request(
        1,
        usage=ModelUsage(
            availability="available", input_tokens=6, output_tokens=4, total_tokens=10
        ),
        cost=usd,
    )
    failed = request(
        2,
        state="failed",
        usage=ModelUsage(availability="available", input_tokens=3),
    )
    summary = request(
        3,
        purpose="compaction",
        usage=ModelUsage(
            availability="available",
            input_tokens=2,
            output_tokens=1,
            total_tokens=3,
            details=ModelUsageDetails(source="openai_compatible", snapshot="cumulative"),
        ),
        cost=eur,
    )
    ledger = TaskRequestLedger(
        root_task_run_id="task_root",
        inventory_complete=True,
        requests=(first, failed, first, summary),
        admitted_at=point(0).at_utc,
        delivered_at=point(10).at_utc,
        task_timing=ObservationSpan(start=point(0), end=point(10)),
        execution_spans=(
            ObservationSpan(start=point(1), end=point(5)),
            ObservationSpan(start=point(3), end=point(7)),
            ObservationSpan(start=point(8), end=point(9)),
        ),
        execution_timing_complete=True,
    )

    stats = rollup(ledger)
    assert len(stats.requests) == 3
    assert stats.requests_by_purpose == {"agent": 2, "compaction": 1}
    assert stats.tokens["total_tokens"].known_lower_bound == 16
    assert stats.tokens["total_tokens"].observed_requests == 2
    assert stats.tokens["total_tokens"].contributing_requests == 3
    assert stats.complete_usage_requests == 1
    assert stats.reported_cost_requests == 2 and not stats.reported_cost_complete
    assert [(row.currency, row.amount_minor) for row in stats.reported_cost_lower_bounds] == [
        ("EUR", 1),
        ("USD", 2),
    ]
    assert stats.task_wall.seconds == 10
    assert stats.execution_span_seconds_by_clock == {"a" * 32: 7}
    assert stats.execution_timing_complete
    assert not stats.requests[-1].complete
    projection = task_accounting_summary(ledger)
    assert projection.observed_requests == 3
    assert projection.complete_usage_requests == 1 and not projection.usage_complete
    assert projection.known_total_tokens_lower_bound == 16
    assert projection.reported_cost.observed_requests == 2
    assert projection.reported_cost.availability == "partial"
    assert projection.task_wall_seconds == 10

    conflicting = first.model_copy(update={"state": "failed"})
    with pytest.raises(ValueError, match="conflicting facts"):
        rollup(ledger.model_copy(update={"requests": (first, conflicting)}))


def test_cross_process_wall_time_retains_utc_endpoints_and_separates_execution_domains():
    start, end = point(25), point(2, clock="b")
    ledger = TaskRequestLedger(
        root_task_run_id="task_root",
        inventory_complete=False,
        requests=(),
        admitted_at=start.at_utc,
        delivered_at=end.at_utc,
        task_timing=ObservationSpan(start=start, end=end),
        execution_spans=(
            ObservationSpan(start=start, end=point(26)),
            ObservationSpan(start=point(1, clock="b"), end=end),
            ObservationSpan(start=point(30)),
        ),
        execution_timing_complete=False,
    )

    stats = rollup(ledger)
    assert stats.task_wall.completeness == "unavailable" and stats.task_wall.seconds is None
    assert stats.task_wall.started_at_utc == start.at_utc
    assert stats.task_wall.ended_at_utc == end.at_utc
    assert stats.execution_span_seconds_by_clock == {"a" * 32: 1, "b" * 32: 1}
    assert not stats.execution_timing_complete
    assert stats.tokens["total_tokens"].known_lower_bound is None
    assert not stats.reported_cost_complete

    projection = task_accounting_summary(ledger)
    assert projection.observed_requests == 0
    assert projection.task_wall_seconds is None
    assert "credential" not in projection.model_dump_json()

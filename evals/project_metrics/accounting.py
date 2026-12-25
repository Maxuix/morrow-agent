"""Reproducible rollups of the product request ledger, without estimating prices."""

from __future__ import annotations

from collections import Counter
from datetime import UTC

from morrow.core.accounting import (
    ReportedCostLowerBound,
    RequestAccount,
    TaskRequestLedger,
    reported_request_costs,
    unique_requests,
)
from morrow.core.observability import ObservationSpan

from .contracts import (
    Count,
    Duration,
    Record,
    RequestKey,
    RequestUsage,
    TimeMeasurement,
)


class TokenCoverage(Record):
    known_lower_bound: Count | None
    observed_requests: Count
    contributing_requests: Count


class TaskAccounting(Record):
    requests: tuple[RequestUsage, ...]
    request_inventory_complete: bool
    requests_by_purpose: dict[str, Count]
    tokens: dict[str, TokenCoverage]
    reported_cost_lower_bounds: tuple[ReportedCostLowerBound, ...]
    complete_usage_requests: Count
    reported_cost_requests: Count
    reported_cost_complete: bool
    task_wall: TimeMeasurement
    # Union within a clock domain. These execution spans may include awaits
    # and cannot be interpreted as exclusive CPU or wait-free runtime.
    execution_span_seconds_by_clock: dict[str, float]
    execution_timing_complete: bool


def _request_usage(row: RequestAccount) -> RequestUsage:
    span = row.timing
    first = None
    if span is not None:
        seconds = span.first_response_seconds
        first = Duration(
            completeness="complete" if seconds is not None else "unavailable",
            seconds=seconds,
            clock_domain_id=span.start.clock_domain_id,
            started_at_utc=span.start.at_utc.astimezone(UTC),
            ended_at_utc=(
                span.first_response.at_utc.astimezone(UTC) if span.first_response else None
            ),
        )
    return RequestUsage(
        key=RequestKey(source=row.source, request_id=row.request_id),
        purpose=row.purpose,
        input_tokens=row.usage.input_tokens,
        output_tokens=row.usage.output_tokens,
        total_tokens=row.usage.total_tokens,
        first_response_token=first,
        snapshot_complete=None if row.usage_complete else False,
    )


def _span_union(spans: tuple[ObservationSpan, ...]) -> dict[str, float]:
    by_clock: dict[str, list[tuple[float, float]]] = {}
    for span in spans:
        if span.seconds is not None:
            by_clock.setdefault(span.start.clock_domain_id, []).append(
                (span.start.offset_seconds, span.end.offset_seconds)
            )
    totals = {}
    for clock, points in sorted(by_clock.items()):
        merged = []
        for start, end in sorted(points):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
            else:
                merged.append((start, end))
        totals[clock] = sum(end - start for start, end in merged)
    return totals


def rollup(ledger: TaskRequestLedger) -> TaskAccounting:
    rows = unique_requests(ledger.requests)
    usage = tuple(_request_usage(row) for row in rows)
    tokens = {}
    for name in ("input_tokens", "output_tokens", "total_tokens"):
        known = [value for row in usage if (value := getattr(row, name)) is not None]
        lower_bound = known
        if name == "total_tokens":
            lower_bound = known + [
                (row.input_tokens or 0) + (row.output_tokens or 0)
                for row in usage
                if row.total_tokens is None
                and (row.input_tokens is not None or row.output_tokens is not None)
            ]
        tokens[name] = TokenCoverage(
            known_lower_bound=sum(lower_bound) if lower_bound else None,
            observed_requests=len(known),
            contributing_requests=len(lower_bound),
        )

    reported = reported_request_costs(rows, inventory_complete=ledger.inventory_complete)
    timing = ledger.task_timing
    wall = timing.seconds if timing else None
    return TaskAccounting(
        requests=usage,
        request_inventory_complete=ledger.inventory_complete,
        requests_by_purpose=dict(sorted(Counter(row.purpose for row in rows).items())),
        tokens=tokens,
        reported_cost_lower_bounds=reported.amounts,
        complete_usage_requests=sum(row.complete for row in usage),
        reported_cost_requests=reported.observed_requests,
        reported_cost_complete=reported.observed_requests == reported.expected_requests,
        task_wall=TimeMeasurement(
            scope="task_wall",
            completeness="complete" if wall is not None else "unavailable",
            seconds=wall,
            clock_domain_id=timing.start.clock_domain_id if timing else None,
            started_at_utc=ledger.admitted_at.astimezone(UTC),
            ended_at_utc=ledger.delivered_at.astimezone(UTC) if ledger.delivered_at else None,
        ),
        execution_span_seconds_by_clock=_span_union(ledger.execution_spans),
        execution_timing_complete=ledger.execution_timing_complete,
    )

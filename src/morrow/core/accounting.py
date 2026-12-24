"""Read-only request facts shared by product and evaluation collectors."""

from collections import Counter
from collections.abc import Iterable
from datetime import datetime
from typing import Literal

from pydantic import Field

from morrow.core.models import ModelCost, ModelRef, ModelUsage, ProtocolModel
from morrow.core.observability import ObservationSpan


class RequestAccount(ProtocolModel):
    source: Literal["agent_run", "planning"]
    request_id: str
    purpose: Literal["agent", "compaction", "outcome_intent", "planning"]
    state: Literal["admitted", "completed", "failed", "cancelled", "interrupted"]
    ordinal: int = Field(ge=1)
    model: ModelRef
    agent_run_id: str | None = None
    workflow_run_id: str | None = None
    planning_operation_id: str | None = None
    admitted_at: datetime
    settled_at: datetime | None = None
    usage: ModelUsage
    cost: ModelCost
    timing: ObservationSpan | None = None

    @property
    def usage_complete(self) -> bool:
        details = self.usage.details
        final = details.snapshot == "final" if details else self.state == "completed"
        return final and None not in (
            self.usage.input_tokens,
            self.usage.output_tokens,
            self.usage.total_tokens,
        )


class PlanningRequestLedger(ProtocolModel):
    operation_id: str
    inventory_complete: bool
    requests: tuple[RequestAccount, ...]


class TaskRequestLedger(ProtocolModel):
    root_task_run_id: str
    inventory_complete: bool
    requests: tuple[RequestAccount, ...]
    admitted_at: datetime
    delivered_at: datetime | None
    task_timing: ObservationSpan | None
    # AgentLoop and planning execution observations can overlap, and include
    # waits within the corresponding execution slice.
    execution_spans: tuple[ObservationSpan, ...]
    execution_timing_complete: bool


def unique_requests(requests: Iterable[RequestAccount]) -> tuple[RequestAccount, ...]:
    unique = {}
    for row in requests:
        previous = unique.setdefault((row.source, row.request_id), row)
        if previous != row:
            raise ValueError("conflicting facts for the same request key")
    return tuple(row for _, row in sorted(unique.items()))


class ReportedCostLowerBound(ProtocolModel):
    currency: str
    source: str
    amount_minor: int = Field(ge=0)
    observed_requests: int = Field(ge=1)


class ReportedRequestCosts(ProtocolModel):
    schema_version: Literal[1] = 1
    availability: Literal["complete", "partial", "unavailable"]
    observed_requests: int = Field(ge=0)
    expected_requests: int | None
    amounts: tuple[ReportedCostLowerBound, ...]


def reported_request_costs(
    requests: tuple[RequestAccount, ...], *, inventory_complete: bool
) -> ReportedRequestCosts:
    """Group normalized Provider facts by both currency and cost source."""
    requests = unique_requests(requests)
    amounts = Counter()
    counts = Counter()
    for row in requests:
        cost = row.cost
        if cost.amount_minor is not None:
            key = (cost.currency, cost.source)
            amounts[key] += cost.amount_minor
            counts[key] += 1
    observed = sum(counts.values())
    expected = len(requests) if inventory_complete else None
    return ReportedRequestCosts(
        availability=(
            "unavailable" if not amounts else "complete" if observed == expected else "partial"
        ),
        observed_requests=observed,
        expected_requests=expected,
        amounts=tuple(
            ReportedCostLowerBound(
                currency=currency,
                source=source,
                amount_minor=amount,
                observed_requests=counts[(currency, source)],
            )
            for (currency, source), amount in sorted(amounts.items())
        ),
    )


class TaskAccountingSummary(ProtocolModel):
    """Small public projection; no prompts, SDK values, or raw request rows."""

    schema_version: Literal[1] = 1
    root_task_run_id: str
    inventory_complete: bool
    observed_requests: int
    complete_usage_requests: int
    usage_complete: bool
    known_total_tokens_lower_bound: int | None
    requests_by_purpose: dict[str, int]
    reported_cost: ReportedRequestCosts
    task_wall_seconds: float | None
    cost_scope: Literal["product_model"] = "product_model"
    excluded_cost_scopes: tuple[str, ...] = ("tools", "infrastructure", "human", "evaluation")


def task_accounting_summary(ledger: TaskRequestLedger) -> TaskAccountingSummary:
    rows = unique_requests(ledger.requests)
    known = [
        row.usage.total_tokens
        if row.usage.total_tokens is not None
        else (row.usage.input_tokens or 0) + (row.usage.output_tokens or 0)
        for row in rows
        if any(
            value is not None
            for value in (row.usage.total_tokens, row.usage.input_tokens, row.usage.output_tokens)
        )
    ]
    complete = sum(row.usage_complete for row in rows)
    return TaskAccountingSummary(
        root_task_run_id=ledger.root_task_run_id,
        inventory_complete=ledger.inventory_complete,
        observed_requests=len(rows),
        complete_usage_requests=complete,
        usage_complete=ledger.inventory_complete and complete == len(rows),
        known_total_tokens_lower_bound=sum(known) if known else None,
        requests_by_purpose=dict(sorted(Counter(row.purpose for row in rows).items())),
        reported_cost=reported_request_costs(rows, inventory_complete=ledger.inventory_complete),
        task_wall_seconds=ledger.task_timing.seconds if ledger.task_timing else None,
    )

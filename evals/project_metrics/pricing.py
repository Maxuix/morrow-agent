"""Frozen text API rate cards and reproducible, read-only product cost valuation."""

from __future__ import annotations

from datetime import date
from decimal import Context, Decimal, localcontext
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

from pydantic import AwareDatetime, Field, StringConstraints, model_validator

from morrow.core.accounting import RequestAccount, TaskRequestLedger, unique_requests

from ._identity import digest
from .contracts import CostEstimate, Count, Identifier, Money, Record, RequestKey, Sha256

Rate = Annotated[str, StringConstraints(pattern=r"^(0|[1-9][0-9]{0,9})(\.[0-9]{1,12})?$")]
Currency = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
UnknownPrice = Literal[
    "missing_usage",
    "missing_route",
    "model_mismatch",
    "service_tier_mismatch",
    "unsupported_usage",
    "outside_validity",
    "no_applicable_band",
]


class TextRateBand(Record):
    max_input_tokens: Annotated[int, Field(gt=0, le=1_000_000_000)]
    uncached_input_per_million: Rate
    cached_input_per_million: Rate
    output_per_million: Rate


class PriceSnapshot(Record):
    schema_version: Literal[1] = 1
    algorithm: Literal["openai-chat-text-v1"] = "openai-chat-text-v1"
    pricing_id: Identifier
    provider: Literal["openai"] = "openai"
    deployment: Literal["api.openai.com/v1/chat/completions"] = "api.openai.com/v1/chat/completions"
    model_snapshot: Annotated[
        str,
        StringConstraints(
            pattern=r"^gpt-[a-zA-Z0-9.-]+-[0-9]{4}-[0-9]{2}-[0-9]{2}$", max_length=128
        ),
    ]
    service_tier: Literal["default", "flex", "priority", "scale"]
    currency: Currency
    source_url: Annotated[str, Field(max_length=512)]
    retrieved_on: date
    valid_from: AwareDatetime
    valid_until: AwareDatetime
    context_window_tokens: Annotated[int, Field(gt=0, le=1_000_000_000)]
    bands: tuple[TextRateBand, ...] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def validate_price_card(self) -> Self:
        url = urlsplit(self.source_url)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
        ):
            raise ValueError("price source must be an HTTPS page without auth, query or fragment")
        if self.valid_until <= self.valid_from:
            raise ValueError("invalid price validity window")
        limits = [band.max_input_tokens for band in self.bands]
        if limits != sorted(set(limits)) or limits[-1] > self.context_window_tokens:
            raise ValueError("price bands must be ordered, unique, and within the context window")
        return self

    @property
    def sha256(self) -> str:
        return digest(self.model_dump(mode="json"))

    @property
    def valuation_id(self) -> str:
        return f"valuation-{self.sha256}"


class BillableTextTokens(Record):
    uncached_input: Count
    cached_input: Count
    output: Count


class RequestPrice(Record):
    key: RequestKey
    amount: Money | None = None
    billable_tokens: BillableTextTokens | None = None
    band_max_input_tokens: Count | None = None
    unknown_reason: UnknownPrice | None = None


class TaskPrice(Record):
    root_task_run_id: Identifier
    ledger_sha256: Sha256
    estimate: CostEstimate
    requests: tuple[RequestPrice, ...]


def _unpriced_reason(row: RequestAccount, snapshot: PriceSnapshot) -> UnknownPrice | None:
    if row.admitted_at.utcoffset() is None or not (
        snapshot.valid_from <= row.admitted_at < snapshot.valid_until
    ):
        return "outside_validity"
    details = row.usage.details
    if details is None or not row.usage_complete:
        return "missing_usage"
    route = details.billing_route
    if details.source != "openai_chat_completions" or route is None or route.service_tier is None:
        return "missing_route"
    if (
        route.requested_model != snapshot.model_snapshot
        or route.served_model != snapshot.model_snapshot
    ):
        return "model_mismatch"
    if route.service_tier != snapshot.service_tier:
        return "service_tier_mismatch"
    if (
        not route.text_only
        or details.cache_write_tokens
        or details.input_audio_tokens
        or details.output_audio_tokens
        or details.cache_read_in_input is not True
        or details.reasoning_in_output is not True
    ):
        return "unsupported_usage"
    if details.cache_read_tokens is None:
        return "missing_usage"
    return None


def price_request(row: RequestAccount, snapshot: PriceSnapshot) -> RequestPrice:
    """Use the applicable band over mutually exclusive inputs and inclusive output."""
    key = RequestKey(source=row.source, request_id=row.request_id)
    reason = _unpriced_reason(row, snapshot)
    if reason is not None:
        return RequestPrice(key=key, unknown_reason=reason)

    usage = row.usage
    band = next(
        (item for item in snapshot.bands if usage.input_tokens <= item.max_input_tokens), None
    )
    if band is None or usage.total_tokens > snapshot.context_window_tokens:
        return RequestPrice(key=key, unknown_reason="no_applicable_band")
    cached = usage.details.cache_read_tokens
    units = BillableTextTokens(
        uncached_input=usage.input_tokens - cached,
        cached_input=cached,
        output=usage.output_tokens,
    )
    # The rate and token bounds keep this exact even under a caller's Decimal context.
    with localcontext(Context(prec=64)):
        amount = (
            units.uncached_input * Decimal(band.uncached_input_per_million)
            + units.cached_input * Decimal(band.cached_input_per_million)
            + units.output * Decimal(band.output_per_million)
        ) / Decimal(1_000_000)
    return RequestPrice(
        key=key,
        amount=Money(currency=snapshot.currency, amount=format(amount, "f")),
        billable_tokens=units,
        band_max_input_tokens=band.max_input_tokens,
    )


def price_task(ledger: TaskRequestLedger, snapshot: PriceSnapshot) -> TaskPrice:
    """Derive a new valuation from raw facts, keeping missing requests and prices visible."""
    rows = tuple(price_request(row, snapshot) for row in unique_requests(ledger.requests))
    amounts = [Decimal(row.amount.amount) for row in rows if row.amount is not None]
    expected = len(rows) if ledger.inventory_complete else None
    reasons = {
        "missing_usage" if row.unknown_reason == "missing_usage" else "missing_price"
        for row in rows
        if row.unknown_reason is not None
    }
    if expected is None:
        reasons.add("unknown_requests")
    with localcontext(Context(prec=64)):
        known = (
            (Money(currency=snapshot.currency, amount=format(sum(amounts, Decimal(0)), "f")),)
            if amounts or expected == 0
            else ()
        )
    reason = next(iter(reasons)) if len(reasons) == 1 else "mixed" if reasons else None
    return TaskPrice(
        root_task_run_id=ledger.root_task_run_id,
        ledger_sha256=digest(ledger.model_dump(mode="json")),
        estimate=CostEstimate(
            source="rate_card_estimate",
            scope="product_model",
            valuation_id=snapshot.valuation_id,
            price_snapshot_sha256=snapshot.sha256,
            known_amounts=known,
            priced_requests=len(amounts),
            expected_requests=expected,
            unknown_reason=reason,
        ),
        requests=rows,
    )

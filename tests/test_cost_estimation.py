"""Frozen rate cards, exact request pricing, and historical valuation replay."""

from datetime import timedelta
from decimal import ROUND_UP, Context, localcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from morrow.core.accounting import RequestAccount, TaskRequestLedger
from morrow.core.models import ModelBillingRoute, ModelCost, ModelRef, ModelUsage, ModelUsageDetails
from test_provider import (
    AsyncChunks,
    collect_stream,
    provider_with_stream,
    stream_chunk,
    usage_only_chunk,
)
from test_realtask_contracts import campaign, estimate, report, trial

ROOT = Path(__file__).resolve().parents[1]
with pytest.MonkeyPatch.context() as path:
    path.syspath_prepend(str(ROOT))
    from evals.project_metrics.accounting import rollup
    from evals.project_metrics.pricing import PriceSnapshot, price_request, price_task


@pytest.fixture
def card():
    return PriceSnapshot.model_validate_json(
        (ROOT / "evals/project_metrics/prices/openai-gpt-5.4-mini-2026-11-08.json").read_bytes()
    )


def request(card, number=1, *, purpose="agent", state="completed"):
    return RequestAccount(
        source="agent_run",
        request_id=f"mreq_{number}",
        purpose=purpose,
        state=state,
        ordinal=number,
        model=ModelRef(provider_id="openai-production", model_id="logical-alias"),
        admitted_at=card.valid_from + timedelta(minutes=1),
        usage=ModelUsage(
            availability="available",
            input_tokens=2,
            output_tokens=1,
            total_tokens=3,
            details=ModelUsageDetails(
                source="openai_chat_completions",
                snapshot="final",
                cache_read_tokens=1,
                cache_read_in_input=True,
                reasoning_tokens=1,
                reasoning_in_output=True,
                billing_route=ModelBillingRoute(
                    requested_model=card.model_snapshot,
                    served_model=card.model_snapshot,
                    service_tier="default",
                    text_only=True,
                ),
            ),
        ),
        cost=ModelCost(availability="available", amount_minor=4, currency="USD", source="fixture"),
    )


def ledger(card, *requests, complete=True):
    return TaskRequestLedger(
        root_task_run_id="task_fixture",
        inventory_complete=complete,
        requests=requests,
        admitted_at=card.valid_from,
        delivered_at=None,
        task_timing=None,
        execution_spans=(),
        execution_timing_complete=False,
    )


def test_decimal_counts_inclusive_reasoning_once_and_sub_cent_requests_survive(card):
    first = request(card)
    second = request(card, 2, purpose="compaction", state="failed")
    raw = ledger(card, first, first, second)
    with localcontext(Context(prec=1, rounding=ROUND_UP)):
        valuation = price_task(raw, card)
    assert valuation == price_task(raw, card)
    assert valuation.estimate.completeness == "complete"
    assert valuation.estimate.known_amounts[0].amount == "0.000010650"
    assert valuation.estimate.priced_requests == 2
    assert valuation.estimate.valuation_id == card.valuation_id
    assert valuation.estimate.price_snapshot_sha256 == card.sha256
    assert valuation.requests[0].amount.amount == "0.000005325"
    assert valuation.requests[0].billable_tokens.model_dump() == {
        "uncached_input": 1,
        "cached_input": 1,
        "output": 1,
    }
    assert raw.requests[0].cost.amount_minor == 4


@pytest.mark.parametrize(
    ("detail_changes", "route_changes", "reason"),
    [
        ({"snapshot": "cumulative"}, {}, "missing_usage"),
        ({"cache_read_tokens": None}, {}, "missing_usage"),
        ({"billing_route": None}, {}, "missing_route"),
        ({"source": "openai_compatible"}, {}, "missing_route"),
        ({"reasoning_in_output": None}, {}, "unsupported_usage"),
        ({"cache_read_in_input": False}, {}, "unsupported_usage"),
        ({"cache_write_tokens": 1}, {}, "unsupported_usage"),
        ({}, {"text_only": False}, "unsupported_usage"),
        ({}, {"service_tier": None}, "missing_route"),
        ({}, {"service_tier": "priority"}, "service_tier_mismatch"),
        ({}, {"served_model": "gpt-5.4-mini"}, "model_mismatch"),
        ({}, {"requested_model": "gpt-5.4-mini"}, "model_mismatch"),
    ],
)
def test_unknown_pricing_has_explicit_reason_and_no_zero(
    card, detail_changes, route_changes, reason
):
    raw = request(card)
    details = raw.usage.details
    if route_changes:
        details = details.model_copy(
            update={"billing_route": details.billing_route.model_copy(update=route_changes)}
        )
    row = raw.model_copy(
        update={
            "usage": raw.usage.model_copy(
                update={"details": details.model_copy(update=detail_changes)}
            )
        }
    )
    result = price_request(row, card)
    assert result.unknown_reason == reason
    assert result.amount is None and result.billable_tokens is None


def test_partial_and_unknown_inventory_keep_only_known_lower_bounds(card):
    known = request(card)
    unknown = request(card, 2, state="failed").model_copy(
        update={"usage": ModelUsage.unavailable()}
    )
    complete = price_task(ledger(card, known, unknown), card).estimate
    assert complete.completeness == "partial" and complete.expected_requests == 2
    assert complete.unknown_reason == "missing_usage"
    assert complete.known_amounts[0].amount == "0.000005325"
    incomplete = price_task(ledger(card, known, unknown, complete=False), card).estimate
    assert incomplete.completeness == "partial" and incomplete.expected_requests is None
    assert incomplete.unknown_reason == "mixed"
    assert price_task(ledger(card, unknown), card).estimate.known_amounts == ()
    assert price_task(ledger(card), card).estimate.known_amounts[0].amount == "0"
    assert price_task(ledger(card, complete=False), card).estimate.known_amounts == ()


def test_validity_and_context_band_boundaries_and_new_valuation_identity(card):
    row = request(card)
    for stamp in (card.valid_until, card.valid_from - timedelta(microseconds=1)):
        result = price_request(row.model_copy(update={"admitted_at": stamp}), card)
        assert result.unknown_reason == "outside_validity"

    first = card.bands[0].model_copy(update={"max_input_tokens": 1})
    higher = card.bands[0].model_copy(update={"max_input_tokens": 2, "output_per_million": "9.00"})
    revalued = PriceSnapshot.model_validate(
        {
            **card.model_dump(),
            "bands": (first, higher),
        }
    )
    evidence = ledger(card, row)
    frozen = price_task(evidence, card)
    derived = price_task(evidence, revalued)
    assert frozen.ledger_sha256 == derived.ledger_sha256
    assert frozen.estimate.valuation_id != derived.estimate.valuation_id
    assert frozen.estimate.known_amounts[0].amount == "0.000005325"
    assert derived.estimate.known_amounts[0].amount == "0.000009825"
    historical = PriceSnapshot.model_validate(
        {**revalued.model_dump(), "retrieved_on": card.valid_until.date()}
    )
    assert price_task(evidence, historical).estimate.known_amounts == derived.estimate.known_amounts
    assert historical.valuation_id != revalued.valuation_id
    assert derived.requests[0].band_max_input_tokens == 2
    capped = PriceSnapshot.model_validate(
        {
            **card.model_dump(),
            "bands": (first, higher),
            "context_window_tokens": 2,
        }
    )
    assert price_request(row, capped).unknown_reason == "no_applicable_band"
    with pytest.raises(ValueError, match="ordered, unique"):
        PriceSnapshot.model_validate({**card.model_dump(), "bands": (higher, first)})
    with pytest.raises(ValueError, match="https|HTTPS"):
        PriceSnapshot.model_validate(
            {**card.model_dump(), "source_url": "https://example.test/?key=fixture"}
        )


@pytest.mark.parametrize(
    ("endpoint", "served", "tier", "conflict", "reason"),
    [
        ("https://api.openai.com/v1", "exact", "default", False, None),
        ("https://api.openai.com/v1", "exact", "default", True, "missing_route"),
        ("https://api.openai.com/v1", "gpt-5.4-mini", "default", False, "model_mismatch"),
        ("https://api.openai.com/v1", "exact", "priority", False, "service_tier_mismatch"),
        ("https://api.openai.com/v1", "exact", None, False, "missing_route"),
        ("https://relay.example/v1", "exact", "default", False, "missing_route"),
    ],
)
async def test_fake_sdk_stream_binds_actual_model_and_tier_to_final_usage(
    card,
    endpoint,
    served,
    tier,
    conflict,
    reason,
):
    model = card.model_snapshot if served == "exact" else served
    text = stream_chunk(text="done", finish="stop")
    text.model, text.service_tier = model, tier
    usage = usage_only_chunk(prompt_tokens=2, completion_tokens=1, total_tokens=3)
    usage.model = "different-model" if conflict else model
    usage.usage.prompt_tokens_details = SimpleNamespace(cached_tokens=1)
    usage.usage.completion_tokens_details = SimpleNamespace(reasoning_tokens=1)
    provider = provider_with_stream(AsyncChunks([text, usage]))
    provider.base_url = endpoint
    provider.api_model_ids = {"m": card.model_snapshot}
    events = await collect_stream(provider)
    assert events[-1].kind == "completed"
    row = request(card).model_copy(update={"usage": events[-1].usage})
    result = price_request(row, card)
    assert result.unknown_reason == reason
    assert (result.amount is not None) == (reason is None)


async def test_fake_sdk_non_streaming_usage_keeps_billing_route(card):
    usage = usage_only_chunk(prompt_tokens=2, completion_tokens=1, total_tokens=3).usage
    usage.prompt_tokens_details = {"cached_tokens": 1}
    response = SimpleNamespace(
        model=card.model_snapshot,
        service_tier="default",
        usage=usage,
        choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="summary"))],
    )
    provider = provider_with_stream(response)
    provider.base_url = "https://api.openai.com/v1"
    provider.api_model_ids = {"m": card.model_snapshot}
    model = ModelRef(provider_id="p", model_id="m")
    result = await provider.complete_result(model, [])
    row = request(card, purpose="compaction").model_copy(update={"usage": result.usage})
    assert price_request(row, card).amount.amount == "0.000005325"


def test_campaign_aggregates_task_estimates_and_separates_reported_and_invoice_costs(card):
    base = campaign()
    variant = base.variants[0].model_copy(
        update={"valuation_id": card.valuation_id, "price_snapshot_sha256": card.sha256}
    )
    frozen = base.model_copy(update={"variants": (variant,)})
    tasks = [ledger(card, request(card, number)) for number in (1, 2)]
    rows = []
    for index, raw in enumerate(tasks):
        cost = price_task(raw, card).estimate
        rows.append(
            trial(
                frozen,
                index,
                request_inventory_complete=True,
                requests=rollup(raw).requests,
                termination="delivered" if index == 0 else "timeout",
                costs=(
                    cost,
                    estimate(
                        ("EUR", "0.01"), source="provider_reported", price_snapshot_sha256=None
                    ),
                    estimate(
                        ("USD", "0.10"), source="invoice_reconciled", price_snapshot_sha256=None
                    ),
                ),
            )
        )
    projected = report(frozen, *rows)["autonomous"]
    assert projected["product_model_cost"]["total_usd"] == "0.000010650"
    assert projected["product_model_cost"]["usd_per_attempt"] == "0.000005325"
    assert projected["product_model_cost"]["effective_usd_per_success"] == "0.000010650"
    assert projected["product_model_cost"]["successful_trial_usd_average"] == "0.000005325"
    evidence = projected["product_model_cost_evidence"]
    assert evidence["provider_reported"]["total_by_currency"] == {"EUR": "0.02"}
    assert evidence["invoice_reconciled"]["total_by_currency"] == {"USD": "0.20"}
    with pytest.raises(ValueError, match="appears in more than one trial"):
        report(frozen, rows[0], rows[1].model_copy(update={"requests": rows[0].requests}))
    with pytest.raises(ValueError, match="frozen valuation"):
        report(base, *(row.model_copy(update={"campaign_sha256": base.sha256}) for row in rows))

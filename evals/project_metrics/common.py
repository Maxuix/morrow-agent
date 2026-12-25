"""Validate frozen evidence and project it onto the versioned RealTask summary wire."""

from collections import Counter
from collections.abc import Iterable
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext

from .contracts import (
    CampaignSpec,
    CostEstimate,
    RequestKey,
    SealedTrial,
    SystemVariant,
    TrialKey,
    TrialResult,
)

REPORT_SCHEMA_VERSION = 1
PRODUCT_CURRENCY = "USD"


def _validated_results(
    campaign: CampaignSpec, records: Iterable[SealedTrial]
) -> dict[TrialKey, TrialResult]:
    expected = set(campaign.schedule)
    cases = {case.case_id: case for case in campaign.cases}
    variants = {variant.variant_id: variant for variant in campaign.variants}
    found = {}
    seen_requests: set[RequestKey] = set()
    seen_roots: set[str] = set()
    campaign_sha256 = campaign.sha256
    for record in records:
        result = SealedTrial.model_validate(record).result
        if result.key not in expected or result.campaign_sha256 != campaign_sha256:
            raise ValueError("result does not bind to a scheduled trial in this campaign")
        if result.key in found:
            raise ValueError("duplicate trial result")
        if result.root_task_id is not None:
            if result.root_task_id in seen_roots:
                raise ValueError("root task appears in more than one trial")
            seen_roots.add(result.root_task_id)
        if (
            result.grader_sha256 is not None
            and result.grader_sha256 != cases[result.key.case_id].grader_sha256
        ):
            raise ValueError("result grader differs from the frozen case")
        variant = variants[result.key.variant_id]
        for cost in result.costs:
            if (
                cost.scope == "product_model"
                and cost.source == "rate_card_estimate"
                and (cost.price_snapshot_sha256, cost.valuation_id)
                != (variant.price_snapshot_sha256, variant.valuation_id)
            ):
                raise ValueError("result estimate differs from the frozen valuation")
        # Old and external wires can use trial-local IDs. Journal request keys
        # identify actual Provider attempts across the whole campaign.
        request_keys = {
            row.key
            for row in result.requests
            if row.key.source in {"agent_run", "planning", "legacy_planning"}
        }
        if seen_requests.intersection(request_keys):
            raise ValueError("journal request appears in more than one trial")
        seen_requests.update(request_keys)
        found[result.key] = result
    return found


def _cost_bounds(costs: list[CostEstimate]) -> dict[str, Decimal]:
    bounds: dict[str, Decimal] = {}
    with localcontext(Context(prec=42 + len(str(len(costs))), rounding=ROUND_HALF_EVEN)):
        for cost in costs:
            for money in cost.known_amounts:
                bounds[money.currency] = bounds.get(money.currency, Decimal(0)) + Decimal(
                    money.amount
                )
    return bounds


def _other_model_costs(rows: list[TrialResult], planned: int) -> dict:
    evidence = {}
    for source in ("provider_reported", "invoice_reconciled"):
        costs = [
            (row, cost)
            for row in rows
            for cost in row.costs
            if cost.source == source and cost.scope == "product_model"
        ]
        if not costs:
            continue
        complete = sum(
            row.execution_status == "finished" and cost.completeness == "complete"
            for row, cost in costs
        )
        bounds = {
            currency: format(amount, "f")
            for currency, amount in sorted(_cost_bounds([cost for _, cost in costs]).items())
        }
        evidence[source] = {
            "complete_trials": complete,
            "planned_trials": planned,
            "known_lower_bound_by_currency": bounds,
            "total_by_currency": bounds if planned and complete == planned else None,
        }
    return evidence


def _model_cost(rows: list[TrialResult], planned: int, successes: int | None) -> dict:
    costs = [
        (row, cost)
        for row in rows
        for cost in row.costs
        if cost.source == "rate_card_estimate" and cost.scope == "product_model"
    ]
    covered = sum(
        row.execution_status == "finished"
        and cost.completeness == "complete"
        and {money.currency for money in cost.known_amounts} == {PRODUCT_CURRENCY}
        for row, cost in costs
    )
    # Money allows 24 whole and 18 fractional digits, plus carry across trials.
    bounds = _cost_bounds([cost for _, cost in costs])
    with localcontext(Context(prec=42 + len(str(len(costs))), rounding=ROUND_HALF_EVEN)):
        total = bounds[PRODUCT_CURRENCY] if planned and covered == planned else None
        return {
            "scope": "product_model",
            "source": "rate_card_estimate",
            "currency": PRODUCT_CURRENCY,
            "complete_trials": covered,
            "planned_trials": planned,
            "coverage": covered / planned if planned else None,
            "known_lower_bound_by_currency": {
                currency: format(value, "f") for currency, value in sorted(bounds.items())
            },
            "total_usd": format(total, "f") if total is not None else None,
            "usd_per_attempt": format(total / planned, "f") if total is not None else None,
            "successful_trial_usd_average": (
                format(
                    _cost_bounds([cost for row, cost in costs if row.autonomous_success is True])[
                        PRODUCT_CURRENCY
                    ]
                    / successes,
                    "f",
                )
                if total is not None and successes
                else None
            ),
            "effective_usd_per_success": (
                format(total / successes, "f") if total is not None and successes else None
            ),
        }


def _measurements(rows: list[TrialResult], planned: int, successes: int | None = None) -> dict:
    timing = [
        row
        for row in rows
        if row.execution_status == "finished"
        and any(
            item.scope == "task_wall" and item.completeness == "complete" for item in row.timing
        )
    ]
    known_tokens = [
        request.known_tokens
        for row in rows
        for request in row.requests
        if request.known_tokens is not None
    ]
    usage_complete = sum(
        row.execution_status == "finished" and row.usage_completeness == "complete" for row in rows
    )
    return {
        "task_wall": {
            "complete_trials": len(timing),
            "planned_trials": planned,
            "coverage": len(timing) / planned if planned else None,
        },
        "usage": {
            "complete_trials": usage_complete,
            "planned_trials": planned,
            "coverage": usage_complete / planned if planned else None,
            "known_tokens_lower_bound": sum(known_tokens)
            if known_tokens or usage_complete
            else None,
        },
        "product_model_cost": _model_cost(rows, planned, successes),
        "product_model_cost_evidence": _other_model_costs(rows, planned),
    }


def summarize(campaign: CampaignSpec, records: Iterable[SealedTrial]) -> dict:
    """Produce a deterministic coverage summary, with one denominator per frozen variant."""
    campaign = CampaignSpec.model_validate(campaign)
    found = _validated_results(campaign, records)
    variants = {}
    for variant in campaign.variants:
        keys = [key for key in campaign.schedule if key.variant_id == variant.variant_id]
        rows = [found[key] for key in keys if key in found]
        planned = len(keys)
        decisions = [row.autonomous_success for row in rows]
        successes = decisions.count(True)
        decided = successes + decisions.count(False)
        by_autonomy = {}
        for lane in ("human_assisted", "external_controller_assisted", None):
            lane_rows = [row for row in rows if row.autonomy == lane]
            by_autonomy[lane or "unknown"] = {
                "observed_trials": len(lane_rows),
                "grader_passed_trials": sum(row.grader_verdict == "pass" for row in lane_rows),
                **_measurements(lane_rows, len(lane_rows)),
            }
        variants[variant.variant_id] = {
            "valuation_id": variant.valuation_id,
            "price_snapshot_sha256": variant.price_snapshot_sha256,
            "planned_trials": planned,
            "observed_trials": len(rows),
            "missing_records": planned - len(rows),
            "execution_counts": dict(sorted(Counter(row.execution_status for row in rows).items())),
            "decided_trials": decided,
            "outcome_complete": decided == planned,
            "unresolved_trials": planned - decided,
            "outcome_coverage": decided / planned,
            "successful_trials": successes,
            "success_rate_lower_bound": successes / planned,
            "autonomous_success_rate": successes / planned if decided == planned else None,
            "decided_success_rate": successes / decided if decided else None,
            "autonomous": _measurements(
                [row for row in rows if row.autonomy == "autonomous"],
                planned,
                successes if decided == planned else None,
            ),
            "other_autonomy_lanes": by_autonomy,
        }
    return {
        "protocol": campaign.protocol,
        "report_schema_version": REPORT_SCHEMA_VERSION,
        "campaign_sha256": campaign.sha256,
        "kind": campaign.kind,
        "variants": variants,
    }


def comparison_differences(
    reference: CampaignSpec, reference_variant: str, candidate: CampaignSpec, candidate_variant: str
) -> dict[str, tuple[object, object]]:
    """Identify undeclared differences before comparing paired RealTask results."""

    def variant(spec: CampaignSpec, name: str) -> SystemVariant:
        match = next((row for row in spec.variants if row.variant_id == name), None)
        if match is None:
            raise ValueError(f"unknown system variant {name!r}")
        return match

    def paired_keys(spec: CampaignSpec, name: str) -> tuple[tuple[str, int], ...]:
        return tuple(
            sorted((k.case_id, k.repetition) for k in spec.schedule if k.variant_id == name)
        )

    def paired_cases(spec: CampaignSpec, keys: tuple[tuple[str, int], ...]) -> dict:
        case_ids = {case_id for case_id, _ in keys}
        return {
            case.case_id: case.model_dump(mode="json")
            for case in spec.cases
            if case.case_id in case_ids
        }

    reference_keys = paired_keys(reference, reference_variant)
    candidate_keys = paired_keys(candidate, candidate_variant)
    left, right = variant(reference, reference_variant), variant(candidate, candidate_variant)
    differences: dict[str, tuple[object, object]] = {}
    if reference.kind not in ("baseline", "comparison") or candidate.kind not in (
        "baseline",
        "comparison",
    ):
        differences["campaign_kind"] = (reference.kind, candidate.kind)
    for name, a, b in (
        ("protocol", reference.protocol, candidate.protocol),
        ("schema_version", reference.schema_version, candidate.schema_version),
        ("cases", paired_cases(reference, reference_keys), paired_cases(candidate, candidate_keys)),
        ("paired_keys", reference_keys, candidate_keys),
        ("price_snapshot", left.price_snapshot_sha256, right.price_snapshot_sha256),
        ("valuation_id", left.valuation_id, right.valuation_id),
    ):
        if a != b:
            differences[name] = (a, b)
    for name, value in left.identity.model_dump().items():
        other = getattr(right.identity, name)
        if value != other and name != candidate.allowed_comparison_change:
            differences[name] = (value, other)
    return differences

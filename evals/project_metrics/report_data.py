"""Read sealed RealTask evidence and compute the versioned report projection."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from random import Random

from morrow.core.accounting import TaskRequestLedger

from ._identity import digest
from .accounting import rollup
from .campaign import LIVE_MODES, FrozenCampaign, campaign_directory
from .common import _cost_bounds, _model_cost, summarize
from .contracts import SealedTrial, TrialKey, TrialResult
from .pricing import PriceSnapshot, TaskPrice, price_task
from .trial_store import RelayTransport, Slot, audit, inspect, open_campaign, read

REPORT_VERSION = 2
BOOTSTRAP_SEED = 20261108
BOOTSTRAP_DRAWS = 2000
MIN_CASE_CLUSTERS = 5
CURVE_SECONDS = (0, 1, 5, 15, 30, 60, 120, 300, 600, 900)


def percentile(ordered: Sequence[float], probability: float) -> float | None:
    """Linear interpolation between zero-based ranks (type 7)."""
    if not ordered:
        return None
    rank = (len(ordered) - 1) * probability
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (rank - low) * (ordered[high] - ordered[low])


def cluster_draws[T](clusters: Sequence[T]):
    rng = Random(BOOTSTRAP_SEED)
    for _ in range(BOOTSTRAP_DRAWS):
        yield rng.choices(clusters, k=len(clusters))


def interval_95(samples: Sequence[float], support: int) -> list[float] | None:
    if len(samples) != BOOTSTRAP_DRAWS or support < MIN_CASE_CLUSTERS:
        return None
    ordered = sorted(samples)
    return [percentile(ordered, 0.025), percentile(ordered, 0.975)]


def distribution(values: Sequence[float], expected: int) -> dict:
    ordered = sorted(values)
    return {
        "observed": len(ordered),
        "expected": expected,
        "coverage": len(ordered) / expected if expected else None,
        "p50": percentile(ordered, 0.5),
        "p95": percentile(ordered, 0.95),
    }


def time_seconds(row: TrialResult, scope: str = "task_wall") -> float | None:
    return next(
        (
            item.seconds
            for item in row.timing
            if item.scope == scope and item.completeness == "complete"
        ),
        None,
    )


@dataclass(frozen=True)
class Evidence:
    campaign: FrozenCampaign
    slots: dict[TrialKey, Slot]
    audit: dict

    @classmethod
    def load(cls, directory: Path) -> Evidence:
        directory = campaign_directory(directory)
        frozen = open_campaign(directory)
        slots = inspect(directory, frozen)
        return cls(frozen, slots, audit(frozen, slots))

    @property
    def results(self) -> dict[TrialKey, TrialResult]:
        return {
            key: adjudicate(slot) for key, slot in self.slots.items() if slot.sealed is not None
        }


def adjudicate(slot: Slot) -> TrialResult:
    """Apply the E5 same-artifact recheck policy to a derived view."""
    if slot.sealed is None:
        raise ValueError("cannot adjudicate an unsealed trial")
    row = slot.sealed.result
    if (
        isinstance(slot.transport, RelayTransport)
        and slot.transport.stop_reason == "codex_tool_use"
    ):
        return row.model_copy(
            update={
                "failure_causes": tuple(dict.fromkeys((*row.failure_causes, "harness"))),
            }
        )
    if row.grader_verdict != "grader_error":
        return row
    checks = [
        check
        for check in slot.verifications
        if check.recheck_of == slot.sealed.sha256 and check.grade.verdict in {"pass", "fail"}
    ]
    decisions = {
        (check.grade.verdict, check.grade.reason not in {"out_of_scope", "unsupported_artifact"})
        for check in checks
    }
    if len(decisions) != 1:
        return row
    check = checks[0]
    verdict, scope_ok = next(iter(decisions))
    return TrialResult.model_validate(
        row.model_copy(
            update={
                "grader_verdict": verdict,
                "graded_artifact_sha256": check.artifact_sha256,
                "grader_sha256": check.grader_sha256,
                "grader_evidence_sha256": digest(check.model_dump(mode="json")),
                "scope_ok": scope_ok,
                # E5 uses this singleton to classify its original verifier error.
                "failure_causes": () if row.failure_causes == ("harness",) else row.failure_causes,
            }
        )
    )


def _pricing(
    slot: Slot, row: TrialResult, frozen: PriceSnapshot
) -> tuple[TaskRequestLedger, TaskPrice] | None:
    refs = {ref.artifact_id for ref in row.artifacts}
    if "valuation.json" not in refs:
        return None
    valuation = read(slot.folder / "valuation.json", TaskPrice)
    ledger_name = next(
        (
            name
            for name in ("interrupted-ledger.json", "turn-1.json", "turn-0.json")
            if name in refs
        ),
        None,
    )
    if ledger_name is None:
        raise ValueError("valuation has no sealed request ledger")
    ledger = read(slot.folder / ledger_name, TaskRequestLedger)
    accounting = rollup(ledger)
    if (
        ledger.root_task_run_id != row.root_task_id
        or accounting.requests != row.requests
        or accounting.request_inventory_complete != row.request_inventory_complete
        or price_task(ledger, frozen) != valuation
        or valuation.estimate not in row.costs
    ):
        raise ValueError("sealed valuation differs from the bound request ledger")
    return ledger, valuation


def _valuation(
    evidence: Evidence, results: dict[TrialKey, TrialResult], price: PriceSnapshot | None
):
    projected = {}
    reasons = {}
    reported = {}
    for key, row in results.items():
        source = _pricing(evidence.slots[key], row, evidence.campaign.price)
        valuation = None
        if source:
            ledger, original = source
            valuation = price_task(ledger, price) if price else original
            reported[key] = [
                item.model_dump(mode="json") for item in rollup(ledger).reported_cost_lower_bounds
            ]
        reasons[key] = (
            dict(
                sorted(
                    Counter(
                        item.unknown_reason for item in valuation.requests if item.unknown_reason
                    ).items()
                )
            )
            if valuation
            else {}
        )
        if price is None:
            projected[key] = row
            continue
        costs = tuple(
            cost
            for cost in row.costs
            if (cost.source, cost.scope) != ("rate_card_estimate", "product_model")
        )
        projected[key] = row.model_copy(
            update={"costs": (*costs, valuation.estimate) if valuation else costs}
        )
    return projected, reasons, reported


def _tokens(rows: Sequence[TrialResult]) -> dict:
    requests = [request for row in rows for request in row.requests]
    measured = [request.known_tokens for request in requests if request.known_tokens is not None]
    known_inventory = all(row.request_inventory_complete for row in rows)
    return {
        "observed_requests": len(requests),
        "complete_usage_requests": sum(request.complete for request in requests),
        "known_total_tokens_lower_bound": sum(measured)
        if measured
        else 0
        if rows and known_inventory and not requests
        else None,
        "known_input_tokens_lower_bound": _known_sum(request.input_tokens for request in requests),
        "known_output_tokens_lower_bound": _known_sum(
            request.output_tokens for request in requests
        ),
        "requests_by_purpose": dict(
            sorted(Counter(request.purpose for request in requests).items())
        ),
    }


def _known_sum(values) -> int | None:
    known = [value for value in values if value is not None]
    return sum(known) if known else None


def _cost_groups(rows: Sequence[TrialResult]) -> list[dict]:
    groups = defaultdict(list)
    for row in rows:
        for cost in row.costs:
            key = (cost.scope, cost.source, cost.valuation_id, cost.price_snapshot_sha256)
            groups[key].append(cost)
    return [
        {
            "scope": key[0],
            "source": key[1],
            "valuation_id": key[2],
            "price_snapshot_sha256": key[3],
            "observed_trials": len(costs),
            "complete_trials": sum(cost.completeness == "complete" for cost in costs),
            "known_lower_bound_by_currency": {
                currency: format(amount, "f")
                for currency, amount in sorted(_cost_bounds(costs).items())
            },
        }
        for key, costs in sorted(groups.items(), key=lambda item: (*item[0][:3], item[0][3] or ""))
    ]


def _trial_row(audit_row: dict, row: TrialResult | None, reasons: dict, reported: list) -> dict:
    values = dict(audit_row)
    values.update(
        {
            "effective_verifier_verdict": row.grader_verdict if row else None,
            "autonomous_success": row.autonomous_success if row else None,
            "failure_causes": list(row.failure_causes) if row else [],
            "scope_ok": row.scope_ok if row else None,
            "within_limits": row.within_limits if row else None,
            "final_artifact_sha256": row.final_artifact_sha256 if row else None,
            "grader_sha256": row.grader_sha256 if row else None,
            "grader_evidence_sha256": row.grader_evidence_sha256 if row else None,
            "timing": {item.scope: item.model_dump(mode="json") for item in row.timing}
            if row
            else {},
            "requests": _tokens([row]) if row else None,
            "request_inventory_complete": row.request_inventory_complete if row else None,
            "costs": [item.model_dump(mode="json") for item in row.costs] if row else [],
            "product_cost": next(
                (
                    item.completeness
                    for item in row.costs
                    if (item.scope, item.source) == ("product_model", "rate_card_estimate")
                ),
                "unavailable",
            )
            if row
            else "unavailable",
            "unpriced_requests_by_reason": reasons,
            "reported_cost_lower_bounds_minor": reported,
            "artifacts": [item.model_dump(mode="json") for item in row.artifacts] if row else [],
        }
    )
    return values


def _case_summary(keys: list[TrialKey], results: dict[TrialKey, TrialResult]) -> dict:
    groups = defaultdict(list)
    for key in keys:
        row = results.get(key)
        groups[key.case_id].append(row.autonomous_success if row else None)
    complete = [values for _, values in sorted(groups.items()) if None not in values]
    samples = []
    if len(complete) == len(groups) and len(complete) >= MIN_CASE_CLUSTERS:
        counts = [(sum(values), len(values)) for values in complete]
        samples = [
            sum(success for success, _ in drawn) / sum(total for _, total in drawn)
            for drawn in cluster_draws(counts)
        ]
    return {
        "success_rate_interval_95": interval_95(samples, len(complete)),
        "planned_cases": len(groups),
        "fully_adjudicated_cases": len(complete),
        "all_repetitions_successful": sum(all(group) for group in complete),
        "inconsistent_repetitions": sum(any(group) and not all(group) for group in complete),
    }


def _timing(rows: list[TrialResult], planned: int) -> dict:
    ended = [row for row in rows if row.execution_status in {"finished", "interrupted"}]
    successful = [row for row in rows if row.autonomous_success is True]
    success_times = [seconds for row in successful if (seconds := time_seconds(row)) is not None]
    return {
        "task_wall_all_ended_seconds": distribution(
            [seconds for row in ended if (seconds := time_seconds(row)) is not None], planned
        ),
        "ended_trials": len(ended),
        "task_wall_successful_seconds": distribution(success_times, len(successful)),
        "setup_seconds": distribution(
            [seconds for row in rows if (seconds := time_seconds(row, "setup")) is not None],
            planned,
        ),
        "external_grader_seconds": distribution(
            [
                seconds
                for row in rows
                if (seconds := time_seconds(row, "external_grader")) is not None
            ],
            planned,
        ),
        "trial_wall_seconds": distribution(
            [seconds for row in rows if (seconds := time_seconds(row, "trial_wall")) is not None],
            planned,
        ),
        "timeouts": sum(row.termination == "timeout" for row in rows),
        "cancelled": sum(row.termination == "cancelled" for row in rows),
        "completion_curve_lower_bound": [
            {
                "seconds": cutoff,
                "verified_successes": count,
                "planned_trials": planned,
                "rate": count / planned,
            }
            for cutoff in CURVE_SECONDS
            for count in [sum(value <= cutoff for value in success_times)]
        ],
    }


def report(evidence: Evidence, price: PriceSnapshot | None = None) -> dict:
    """Derive a deterministic v2 view. Original sealed results never leave the reader modified."""
    frozen = evidence.campaign
    if frozen.mode == "codex-relay" and price is not None:
        raise ValueError("an API price snapshot does not value Codex subscription usage")
    results = evidence.results
    projected, reasons, reported = _valuation(evidence, results, price)
    # Recheck adjudications stay in memory. E1 still validates the original plan and valuation.
    summary = summarize(frozen.spec, map(SealedTrial.seal, results.values()))
    variants = summary["variants"]
    for variant in frozen.spec.variants:
        keys = [key for key in frozen.spec.schedule if key.variant_id == variant.variant_id]
        rows = [projected[key] for key in keys if key in projected]
        stats = variants[variant.variant_id]
        n = len(keys)
        successes = stats["successful_trials"] if stats["outcome_complete"] else None
        timing = _timing(rows, n)
        cost = _model_cost(rows, n, successes)
        stats.update(
            {
                "identity": variant.identity.model_dump(mode="json"),
                "case_repetition": _case_summary(keys, results),
                "timing": timing,
                "timeout_rate_lower_bound": timing["timeouts"] / n,
                "cancellation_rate_lower_bound": timing["cancelled"] / n,
                "product_model_cost": cost,
                "cost_groups": _cost_groups(rows),
                "requests": _tokens(rows),
                "failure_causes": dict(
                    sorted(
                        Counter(
                            cause
                            for row in rows
                            if row.autonomous_success is not True
                            for cause in row.failure_causes
                        ).items()
                    )
                ),
                "scope_violations": sum(row.scope_ok is False for row in rows),
                "data_complete": (
                    stats["outcome_complete"]
                    and timing["task_wall_all_ended_seconds"]["observed"] == n
                    and cost["complete_trials"] == n
                    and stats["autonomous"]["usage"]["complete_trials"] == n
                    and (frozen.mode not in LIVE_MODES or evidence.audit["evidence_complete"])
                ),
            }
        )
        if price is not None:
            stats["valuation_id"] = price.valuation_id
            stats["price_snapshot_sha256"] = price.sha256
            for name, lane in (
                ("autonomous", stats["autonomous"]),
                *stats["other_autonomy_lanes"].items(),
            ):
                lane_rows = [row for row in rows if (row.autonomy or "unknown") == name]
                expected = n if name == "autonomous" else len(lane_rows)
                lane["product_model_cost"] = _model_cost(
                    lane_rows, expected, successes if name == "autonomous" else None
                )

    raw_rows = evidence.audit["trials"]
    by_id = {key.trial_id: key for key in frozen.spec.schedule}
    table = [
        _trial_row(audit_row, projected.get(key), reasons.get(key, {}), reported.get(key, []))
        for audit_row in raw_rows
        for key in [by_id[audit_row["trial_id"]]]
    ]
    snapshot = price or frozen.price
    complete = all(value["data_complete"] for value in variants.values())
    result = {
        **summary,
        "report_schema_version": REPORT_VERSION,
        "report_kind": frozen.spec.kind
        if frozen.spec.kind == "diagnostic" or complete
        else "in_progress",
        "baseline_registration": (
            ("awaiting_stability_audit" if complete else "incomplete")
            if frozen.spec.kind == "baseline"
            else "not_applicable"
        ),
        "campaign_id": frozen.spec.campaign_id,
        "frozen_manifest_sha256": frozen.sha256,
        "suite": frozen.selection.suite,
        "split": frozen.selection.split,
        "mode": frozen.mode,
        "model": frozen.model_profile,
        "policy": frozen.policy_profile,
        "planned_trials": len(frozen.spec.schedule),
        "sealed_trials": evidence.audit["sealed_trials"],
        "budget_at_execution_valuation": evidence.audit["budget"],
        "measurement_protocol": {
            "duration_unit": "seconds",
            "quantile": "linear-rank-type-7",
            "completion_curve_denominator": "all_frozen_trials",
            "charge_scope": "product_model",
            "uncertainty": {
                "resampling_unit": "case_id",
                "seed": BOOTSTRAP_SEED,
                "draws": BOOTSTRAP_DRAWS,
                "min_case_clusters": MIN_CASE_CLUSTERS,
            },
        },
        "valuation": {
            "kind": "revaluation" if price is not None else "execution",
            "id": snapshot.valuation_id,
            "pricing_id": snapshot.pricing_id,
            "algorithm": snapshot.algorithm,
            "price_snapshot_sha256": snapshot.sha256,
            "execution_price_snapshot_sha256": frozen.price.sha256,
            "currency": snapshot.currency,
        }
        if snapshot
        else {
            "kind": "unavailable",
            "id": frozen.spec.variants[0].valuation_id,
            "currency": None,
            "reason": "codex_subscription_cost_unavailable",
        },
        "trials": table,
    }
    if price is not None:
        result["valuation"]["derived_from_report_sha256"] = report(evidence)["report_sha256"]
        result["valuation"]["reason"] = "rate_card_revaluation"
    return {**result, "report_sha256": digest(result)}

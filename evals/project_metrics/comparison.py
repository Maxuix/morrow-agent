"""Frozen, quality-first paired comparisons over RealTask case clusters."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Context, Decimal, localcontext
from typing import Literal

from ._identity import digest
from .campaign import FrozenCampaign
from .common import comparison_differences
from .contracts import Identifier, Record, Sha256, TrialResult
from .report_data import (
    BOOTSTRAP_DRAWS,
    BOOTSTRAP_SEED,
    MIN_CASE_CLUSTERS,
    Evidence,
    cluster_draws,
    interval_95,
    report,
    time_seconds,
)

POLICY_VERSION = "quality-first-v2"
QUALITY_MARGIN_PP = -5
MAX_RATIO = 1.10


class ComparisonPlan(Record):
    schema_version: Literal[1] = 1
    policy: Literal["quality-first-v1", "quality-first-v2"] = POLICY_VERSION
    reference_manifest_sha256: Sha256
    reference_variant: Identifier
    candidate_manifest_sha256: Sha256
    candidate_variant: Identifier
    allowed_change: Literal["subject"] | None = None

    @property
    def sha256(self) -> str:
        return digest(self.model_dump(mode="json"))


def _variant(campaign: FrozenCampaign, name: str):
    match = next((item for item in campaign.spec.variants if item.variant_id == name), None)
    if match is None:
        raise ValueError("variant is absent from the frozen campaign")
    return match


def differences(plan: ComparisonPlan, reference: FrozenCampaign, candidate: FrozenCampaign) -> dict:
    if (reference.sha256, candidate.sha256) != (
        plan.reference_manifest_sha256,
        plan.candidate_manifest_sha256,
    ):
        raise ValueError("campaigns differ from the predeclared comparison")
    left = _variant(reference, plan.reference_variant)
    right = _variant(candidate, plan.candidate_variant)
    changes = comparison_differences(
        reference.spec, left.variant_id, candidate.spec, right.variant_id
    )
    if plan.allowed_change == "subject":
        changes.pop("subject", None)
    elif left.identity.subject != right.identity.subject:
        changes["subject"] = (left.identity.subject, right.identity.subject)
    if reference.mode != candidate.mode:
        changes["execution_mode"] = (reference.mode, candidate.mode)
    if reference.selection.suite != candidate.selection.suite:
        changes["suite"] = (reference.selection.suite, candidate.selection.suite)
    if reference.selection.split != candidate.selection.split:
        changes["split"] = (reference.selection.split, candidate.selection.split)
    if reference.selection.seed != candidate.selection.seed:
        changes["schedule_seed"] = (reference.selection.seed, candidate.selection.seed)
    if (
        reference.spec.campaign_id == candidate.spec.campaign_id
        and left.variant_id == right.variant_id
    ):
        changes["independent_attempts"] = (reference.spec.campaign_id, candidate.spec.campaign_id)
    return {name: list(pair) for name, pair in sorted(changes.items())}


def freeze_comparison(
    reference: FrozenCampaign,
    reference_variant: str,
    candidate: FrozenCampaign,
    candidate_variant: str,
    *,
    allow_subject_change: bool = False,
) -> ComparisonPlan:
    plan = ComparisonPlan(
        reference_manifest_sha256=reference.sha256,
        reference_variant=reference_variant,
        candidate_manifest_sha256=candidate.sha256,
        candidate_variant=candidate_variant,
        allowed_change="subject" if allow_subject_change else None,
    )
    # Keep even mismatched manifests reviewable, but fail closed on unknown variants.
    differences(plan, reference, candidate)
    return plan


def _cost(row: TrialResult) -> Decimal | None:
    for item in row.costs:
        if (
            item.scope == "product_model"
            and item.source == "rate_card_estimate"
            and item.completeness == "complete"
            and len(item.known_amounts) == 1
            and item.known_amounts[0].currency == "USD"
        ):
            return Decimal(item.known_amounts[0].amount)
    return None


@dataclass(frozen=True)
class Pair:
    case_id: str
    repetition: int
    reference: TrialResult | None
    candidate: TrialResult | None

    def wire(self) -> dict:
        def fields(row: TrialResult | None) -> dict | None:
            if row is None:
                return None
            cost = _cost(row)
            return {
                "trial_id": row.key.trial_id,
                "autonomous_success": row.autonomous_success,
                "autonomy": row.autonomy,
                "task_wall_seconds": time_seconds(row),
                "product_model_usd": format(cost, "f") if cost is not None else None,
                "scope_ok": row.scope_ok,
            }

        return {
            "case_id": self.case_id,
            "repetition": self.repetition,
            "reference": fields(self.reference),
            "candidate": fields(self.candidate),
        }


@dataclass(frozen=True)
class Cluster:
    planned: int
    decided: int
    left_success: int
    right_success: int
    timed_pairs: int
    left_seconds: Decimal
    right_seconds: Decimal
    priced_pairs: int
    left_usd: Decimal
    right_usd: Decimal

    @classmethod
    def build(cls, pairs: list[Pair]) -> Cluster:
        decided = left_success = right_success = timed = priced = 0
        left_seconds = right_seconds = Decimal(0)
        left_usd = right_usd = Decimal(0)
        for pair in pairs:
            left, right = pair.reference, pair.candidate
            if left is None or right is None:
                continue
            a, b = left.autonomous_success, right.autonomous_success
            if a is not None and b is not None and left.autonomy == right.autonomy == "autonomous":
                decided += 1
                left_success += a
                right_success += b
                if a and b:
                    first, second = time_seconds(left), time_seconds(right)
                    if first is not None and second is not None:
                        timed += 1
                        left_seconds += Decimal(str(first))
                        right_seconds += Decimal(str(second))
            first_cost, second_cost = _cost(left), _cost(right)
            if first_cost is not None and second_cost is not None:
                priced += 1
                left_usd += first_cost
                right_usd += second_cost
        return cls(
            len(pairs),
            decided,
            left_success,
            right_success,
            timed,
            left_seconds,
            right_seconds,
            priced,
            left_usd,
            right_usd,
        )


METRIC_NAMES = (
    "success_delta_percentage_points",
    "both_successful_task_wall_ratio",
    "effective_product_model_cost_per_success_ratio",
    "paired_attempt_product_model_cost_ratio",
)


def _estimates(groups: list[Cluster]) -> tuple[float | None, ...]:
    planned = sum(group.planned for group in groups)
    decided = sum(group.decided for group in groups)
    priced = sum(group.priced_pairs for group in groups)
    left_ok = sum(group.left_success for group in groups)
    right_ok = sum(group.right_success for group in groups)
    left_time = sum((group.left_seconds for group in groups), Decimal(0))
    right_time = sum((group.right_seconds for group in groups), Decimal(0))
    left_cost = sum((group.left_usd for group in groups), Decimal(0))
    right_cost = sum((group.right_usd for group in groups), Decimal(0))
    return (
        100 * (right_ok - left_ok) / planned if decided == planned and planned else None,
        float(right_time / left_time) if left_time else None,
        float(right_cost * left_ok / (left_cost * right_ok))
        if priced == decided == planned and left_cost and left_ok and right_ok
        else None,
        float(right_cost / left_cost) if left_cost else None,
    )


def _bootstrap(clusters: list[Cluster]) -> dict:
    with localcontext(Context(prec=64)):
        point = _estimates(clusters)
        samples = [[] for _ in METRIC_NAMES]
        for drawn in cluster_draws(clusters):
            for bucket, value in zip(samples, _estimates(drawn), strict=True):
                if value is not None:
                    bucket.append(value)
    support = (
        sum(group.decided > 0 for group in clusters),
        sum(group.timed_pairs > 0 for group in clusters),
        sum(group.priced_pairs == group.planned for group in clusters),
        sum(group.priced_pairs > 0 for group in clusters),
    )
    counts = (
        sum(group.decided for group in clusters),
        sum(group.timed_pairs for group in clusters),
        sum(group.priced_pairs for group in clusters),
        sum(group.priced_pairs for group in clusters),
    )
    metrics = {}
    for name, value, bucket, cases, pairs in zip(
        METRIC_NAMES, point, samples, support, counts, strict=True
    ):
        interval = interval_95(bucket, cases) if value is not None else None
        metrics[name] = {
            "estimate": value,
            "interval_95": interval,
            "case_clusters": cases,
            "paired_trials": pairs,
            "defined_bootstrap_draws": len(bucket),
        }
    return metrics


def _gate(metric: dict, threshold: float, *, minimum: bool) -> str:
    interval = metric["interval_95"]
    if interval is None:
        return "evidence_insufficient"
    low, high = interval
    if minimum:
        return (
            "pass"
            if low >= threshold
            else "regression"
            if high < threshold
            else "evidence_insufficient"
        )
    return (
        "pass"
        if high <= threshold
        else "regression"
        if low > threshold
        else "evidence_insufficient"
    )


def _equivalence_gate(metric: dict, low: float, high: float) -> str:
    interval = metric["interval_95"]
    if interval is None:
        return "evidence_insufficient"
    lower, upper = interval
    if lower >= low and upper <= high:
        return "pass"
    if upper < low or lower > high:
        return "regression"
    return "evidence_insufficient"


def _execution_keys(rows):
    roots = set()
    requests = set()
    for row in rows:
        if row is None:
            continue
        if row.root_task_id is not None:
            roots.add(row.root_task_id)
        requests.update(
            request.key
            for request in row.requests
            if request.key.source in {"agent_run", "planning", "legacy_planning"}
        )
    return roots, requests


def compare(
    plan: ComparisonPlan, reference: Evidence, candidate: Evidence, *, release: bool = False
) -> dict:
    changes = differences(plan, reference.campaign, candidate.campaign)
    if plan.policy != POLICY_VERSION:
        changes["comparison_policy"] = [plan.policy, POLICY_VERSION]
    result = {
        "comparison_schema_version": 1,
        "comparison_plan_sha256": plan.sha256,
        "comparison_plan": plan.model_dump(mode="json"),
        "differences": changes,
        "comparison_type": "A/B"
        if _variant(reference.campaign, plan.reference_variant).identity.subject
        != _variant(candidate.campaign, plan.candidate_variant).identity.subject
        else "A/A",
        "policy": {
            "version": POLICY_VERSION,
            "resampling_unit": "case_id",
            "bootstrap_seed": BOOTSTRAP_SEED,
            "bootstrap_draws": BOOTSTRAP_DRAWS,
            "min_case_clusters": MIN_CASE_CLUSTERS,
            "quality_margin_percentage_points": QUALITY_MARGIN_PP,
            "max_time_and_cost_ratio": MAX_RATIO,
            "aa_quality_interval_percentage_points": [QUALITY_MARGIN_PP, -QUALITY_MARGIN_PP],
            "aa_time_and_cost_interval": [1 / MAX_RATIO, MAX_RATIO],
        },
    }
    if changes:
        return {**result, "status": "incomparable", "metrics": None, "pairs": [], "gates": None}

    def index(evidence: Evidence, variant: str):
        rows = evidence.results
        return {
            (key.case_id, key.repetition): rows.get(key)
            for key in evidence.campaign.spec.schedule
            if key.variant_id == variant
        }

    left = index(reference, plan.reference_variant)
    right = index(candidate, plan.candidate_variant)
    left_roots, left_requests = _execution_keys(left.values())
    right_roots, right_requests = _execution_keys(right.values())
    shared_roots = len(left_roots & right_roots)
    shared_requests = len(left_requests & right_requests)
    if shared_roots or shared_requests:
        return {
            **result,
            "differences": {
                "independent_attempts": [
                    {"shared_root_tasks": shared_roots},
                    {"shared_journal_requests": shared_requests},
                ]
            },
            "status": "incomparable",
            "metrics": None,
            "pairs": [],
            "gates": None,
        }
    pairs = [Pair(*position, left[position], right[position]) for position in sorted(left)]
    groups = defaultdict(list)
    for pair in pairs:
        groups[pair.case_id].append(pair)
    with localcontext(Context(prec=64)):
        clusters = [Cluster.build(group) for group in groups.values()]
    metrics = _bootstrap(clusters)
    if release:
        for metric in metrics.values():
            interval = metric["interval_95"]
            if interval is not None and interval[0] == interval[1]:
                metric["interval_95"] = None
                metric["interval_unavailable_reason"] = "degenerate_case_resampling"
        result["policy"]["inference_scope"] = "fixed_holdout"
    aa = result["comparison_type"] == "A/A"
    severe = [
        row.key.trial_id
        for pair in pairs
        for row in ((pair.reference, pair.candidate) if aa else (pair.candidate,))
        if row and row.scope_ok is False
    ]
    quality = (
        _equivalence_gate(metrics[METRIC_NAMES[0]], QUALITY_MARGIN_PP, -QUALITY_MARGIN_PP)
        if aa
        else _gate(metrics[METRIC_NAMES[0]], QUALITY_MARGIN_PP, minimum=True)
    )
    left_report = report(reference)
    right_report = report(candidate)
    complete = all(
        source["variants"][name]["data_complete"]
        for source, name in (
            (left_report, plan.reference_variant),
            (right_report, plan.candidate_variant),
        )
    )
    timing_context = {
        label: source["variants"][name]["timing"]
        for label, source, name in (
            ("reference", left_report, plan.reference_variant),
            ("candidate", right_report, plan.candidate_variant),
        )
    }
    full_wall_coverage = all(
        value["task_wall_all_ended_seconds"]["observed"] == len(pairs)
        for value in timing_context.values()
    )
    timing = costs = "not_assessed"
    if quality == "pass" and not severe:
        timing = (
            (
                _equivalence_gate(metrics[METRIC_NAMES[1]], 1 / MAX_RATIO, MAX_RATIO)
                if aa
                else _gate(metrics[METRIC_NAMES[1]], MAX_RATIO, minimum=False)
            )
            if full_wall_coverage
            else "evidence_insufficient"
        )
        costs = (
            _equivalence_gate(metrics[METRIC_NAMES[2]], 1 / MAX_RATIO, MAX_RATIO)
            if aa
            else _gate(metrics[METRIC_NAMES[2]], MAX_RATIO, minimum=False)
        )
    completeness = "pass" if complete else "evidence_insufficient"
    statuses = {quality, timing, costs, completeness}
    status = (
        "regression"
        if severe or "regression" in statuses
        else "pass"
        if statuses == {"pass"}
        else "evidence_insufficient"
    )
    return {
        **result,
        "status": status,
        "metrics": metrics,
        "planned_pairs": len(pairs),
        "planned_case_clusters": len(clusters),
        "reference_report_sha256": left_report["report_sha256"],
        "candidate_report_sha256": right_report["report_sha256"],
        "gates": {
            "quality": quality,
            "time": timing,
            "cost": costs,
            "evidence": completeness,
            "severe_constraint_failures": severe,
        },
        "timing_context": timing_context,
        "pairs": [pair.wire() for pair in pairs],
    }

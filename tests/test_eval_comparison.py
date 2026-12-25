from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from test_realtask_contracts import SHA, task_wall, trial

with pytest.MonkeyPatch.context() as path:
    path.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from evals.project_metrics._identity import digest
    from evals.project_metrics.campaign import (
        DEFAULT_PRICE,
        FrozenCampaign,
        Limits,
        Selection,
        reserve,
        schedule,
    )
    from evals.project_metrics.comparison import METRIC_NAMES, compare, freeze_comparison
    from evals.project_metrics.contracts import (
        CampaignSpec,
        ComparisonIdentity,
        CostEstimate,
        Money,
        RequestKey,
        RequestUsage,
        SealedTrial,
        SystemVariant,
        TaskCase,
        TimeMeasurement,
    )
    from evals.project_metrics.pricing import PriceSnapshot
    from evals.project_metrics.report import write_bundle
    from evals.project_metrics.report_data import Evidence, report
    from evals.project_metrics.trial_store import Admission, Slot


def manifest(name, *, cases=6, repeats=3, subject=SHA, model=None, request_limit=3, official=False):
    price = PriceSnapshot.model_validate_json(DEFAULT_PRICE.read_bytes())
    cards = tuple(
        TaskCase(
            case_id=f"RT-{index:02}",
            family_id=f"family-{index}",
            split="holdout",
            source_kind="synthetic",
            entrypoint="cli_run",
            case_sha256=SHA,
            fixture_sha256=SHA,
            grader_sha256=SHA,
            qualification_sha256=SHA,
        )
        for index in range(cases)
    )
    catalog_sha = SHA
    if official:
        from evals.project_metrics.qualification import HERE, load_cases

        catalog = HERE / "realtask" / "cases.json"
        catalog_sha = digest(catalog.read_bytes())
        cards = tuple(
            TaskCase(
                case_id=card.case_id,
                family_id=card.family_id,
                split=card.split,
                source_kind=card.source_kind,
                entrypoint=card.entrypoint,
                case_sha256=card.sha256,
                fixture_sha256=SHA,
                grader_sha256=SHA,
                qualification_sha256=SHA,
            )
            for card in load_cases(catalog)
            if card.split == "holdout"
        )[:cases]
    selection = Selection(suite="all", split="holdout", repetitions=repeats, seed=27)
    limits = Limits(
        campaign_tokens=100_000_000,
        campaign_usd=Money(currency="USD", amount="100"),
        max_output_tokens=128,
    )
    fields = {
        "mode": "real-plan",
        "selection": selection,
        "catalog_sha256": catalog_sha,
        "price": price,
        "limits": limits,
        "script_sha256": None,
        "reservations": {card.case_id: reserve(price, limits, request_limit) for card in cards},
    }
    profiles = FrozenCampaign.model_construct(**fields)
    identity = ComparisonIdentity(
        subject=subject,
        harness=SHA,
        dataset=catalog_sha,
        model=model or digest(profiles.model_profile),
        environment=SHA,
        policy=digest(profiles.policy_profile),
        valuation=price.sha256,
    )
    variant = SystemVariant(
        variant_id="morrow",
        identity=identity,
        valuation_id=price.valuation_id,
        price_snapshot_sha256=price.sha256,
    )
    spec = CampaignSpec(
        campaign_id=name,
        kind="baseline",
        cases=cards,
        variants=(variant,),
        schedule=schedule(name, cards, ("morrow",), selection),
    )
    return FrozenCampaign(spec=spec, **fields)


def evidence(frozen, *, failures=(), elapsed=10.0, amount="0.01", missing=(), overrides=None):
    from datetime import UTC, datetime

    slots = {}
    rows = []
    for index, key in enumerate(frozen.spec.schedule):
        if (key.case_id, key.repetition) in missing:
            rows.append({"trial_id": key.trial_id, "status": "unstarted", "result_sha256": None})
            continue
        request = RequestUsage(
            key=RequestKey(source="agent_run", request_id=f"{frozen.spec.campaign_id}-{index}"),
            purpose="agent",
            input_tokens=4,
            output_tokens=3,
            total_tokens=7,
        )
        costs = (
            (
                CostEstimate(
                    source="rate_card_estimate",
                    scope="product_model",
                    valuation_id=frozen.price.valuation_id,
                    price_snapshot_sha256=frozen.price.sha256,
                    known_amounts=(Money(currency="USD", amount=amount),),
                    priced_requests=1,
                    expected_requests=1,
                ),
            )
            if amount is not None
            else ()
        )
        fields = {
            "root_task_id": f"root-{frozen.spec.campaign_id}-{index}",
            "grader_verdict": "fail" if key.case_id in failures else "pass",
            "timing": (task_wall(elapsed),),
            "requests": (request,),
            "request_inventory_complete": True,
            "costs": costs,
        }
        fields.update((overrides or {}).get((key.case_id, key.repetition), {}))
        result = trial(frozen.spec, index, **fields)
        sealed = SealedTrial.seal(result)
        slots[key] = Slot(
            Path("."),
            Admission(
                key=key,
                campaign_sha256=frozen.sha256,
                reservation=frozen.reservations[key.case_id],
                started_at=datetime(2026, 11, 8, tzinfo=UTC),
            ),
            sealed,
            (),
            0,
        )
        rows.append(
            {
                **key.model_dump(mode="json"),
                "trial_id": key.trial_id,
                "status": "finished",
                "result_sha256": sealed.sha256,
                "original_verdict": result.grader_verdict,
                "termination": result.termination,
                "autonomy": result.autonomy,
                "usage": result.usage_completeness,
            }
        )
    for row in rows:
        key = next(key for key in frozen.spec.schedule if key.trial_id == row["trial_id"])
        row.update(
            {
                "variant_id": key.variant_id,
                "case_id": key.case_id,
                "repetition": key.repetition,
                **{
                    name: row.get(name)
                    for name in ("termination", "autonomy", "original_verdict", "usage")
                },
            }
        )
    return Evidence(frozen, slots, {"trials": rows, "sealed_trials": len(slots), "budget": {}})


def compare_lanes(left, right, *, allow=False):
    plan = freeze_comparison(
        left.campaign, "morrow", right.campaign, "morrow", allow_subject_change=allow
    )
    return compare(plan, left, right)


def test_fixed_denominator_early_failure_and_root_clock(tmp_path):
    frozen = manifest("partial", cases=1, repeats=3)
    failed = {
        "termination": "timeout",
        "timing": (
            task_wall(0.1),
            TimeMeasurement(
                scope="active_runtime",
                completeness="complete",
                seconds=100.0,
                clock_domain_id="leaf-union",
            ),
        ),
    }
    source = evidence(frozen, elapsed=8, missing={("RT-00", 2)}, overrides={("RT-00", 1): failed})
    data = report(source)
    assert data["report_kind"] == "in_progress"
    assert data["baseline_registration"] == "incomplete"
    variant = data["variants"]["morrow"]
    assert variant["autonomous_success_rate"] is None
    assert variant["decided_success_rate"] == 0.5
    assert variant["success_rate_lower_bound"] == 1 / 3
    timing = variant["timing"]
    assert timing["task_wall_all_ended_seconds"]["p50"] == 4.05
    assert timing["task_wall_successful_seconds"]["p50"] == 8
    assert timing["completion_curve_lower_bound"][-1]["rate"] == 1 / 3
    assert timing["completion_curve_lower_bound"][2]["verified_successes"] == 0
    assert variant["product_model_cost"]["effective_usd_per_success"] is None
    assert variant["product_model_cost"]["known_lower_bound_by_currency"] == {"USD": "0.02"}
    write_bundle(tmp_path / "report", data)
    with (tmp_path / "report/trials.csv").open() as file:
        table = {int(row["repetition"]): row for row in csv.DictReader(file)}
    assert table[1]["task_wall_seconds"] == "0.1"
    assert table[2]["task_wall_seconds"] == ""
    assert "自主成功 1/3" in (tmp_path / "report/report.md").read_text()
    assert json.loads((tmp_path / "report/report.json").read_bytes()) == data


def test_complete_zero_success_and_unknown_spend_are_distinct():
    frozen = manifest("failed", cases=2, repeats=1)
    source = evidence(frozen, failures={"RT-00", "RT-01"})
    variant = report(source)["variants"]["morrow"]
    assert variant["autonomous_success_rate"] == 0
    assert variant["product_model_cost"]["total_usd"] == "0.02"
    assert variant["product_model_cost"]["effective_usd_per_success"] is None
    unknown = report(evidence(frozen, amount=None))["variants"]["morrow"]["product_model_cost"]
    assert unknown["total_usd"] is None
    assert unknown["known_lower_bound_by_currency"] == {}


def test_quality_first_comparison_bounds_and_severe_failure():
    reference = evidence(manifest("reference"))
    candidate = evidence(manifest("candidate", subject="b" * 64), elapsed=11, amount="0.011")
    passed = compare_lanes(reference, candidate, allow=True)
    assert passed["status"] == "pass"
    assert passed["comparison_type"] == "A/B"
    assert passed["metrics"][METRIC_NAMES[1]]["interval_95"] == [1.1, 1.1]
    assert passed["metrics"][METRIC_NAMES[2]]["interval_95"] == [1.1, 1.1]
    assert compare_lanes(reference, candidate, allow=True) == passed
    assert compare_lanes(reference, candidate)["differences"].keys() == {"subject"}
    expensive = compare_lanes(reference, evidence(manifest("expensive"), amount="0.012"))
    assert expensive["gates"]["quality"] == expensive["gates"]["time"] == "pass"
    assert expensive["gates"]["cost"] == expensive["status"] == "regression"

    fast_failure = evidence(
        manifest("fast-failure"),
        failures={"RT-00", "RT-01", "RT-02", "RT-03", "RT-04", "RT-05"},
        elapsed=0.1,
    )
    failed = compare_lanes(reference, fast_failure)
    assert failed["status"] == "regression"
    assert failed["gates"]["quality"] == "regression"
    assert failed["gates"]["time"] == failed["gates"]["cost"] == "not_assessed"
    assert failed["metrics"][METRIC_NAMES[2]]["estimate"] is None

    severe = evidence(manifest("scope"), overrides={("RT-00", 0): {"scope_ok": False}})
    scoped = compare_lanes(reference, severe)
    assert scoped["status"] == "regression"
    assert len(scoped["gates"]["severe_constraint_failures"]) == 1


def test_pair_identity_scope_and_missing_evidence():
    reference = evidence(manifest("reference"))
    candidate = evidence(manifest("different", cases=5, request_limit=4))
    mismatched = compare_lanes(reference, candidate)
    assert mismatched["status"] == "incomparable"
    assert {"cases", "paired_keys", "policy"} <= mismatched["differences"].keys()
    assert mismatched["metrics"] is None
    assert compare_lanes(reference, reference)["status"] == "incomparable"
    reused_roots = evidence(
        manifest("copied"),
        overrides={
            (key.case_id, key.repetition): {"root_task_id": slot.sealed.result.root_task_id}
            for key, slot in reference.slots.items()
        },
    )
    reused = compare_lanes(reference, reused_roots)
    assert reused["status"] == "incomparable"
    assert reused["differences"]["independent_attempts"][0]["shared_root_tasks"] == 18
    incomplete = compare_lanes(reference, evidence(manifest("missing"), missing={("RT-00", 0)}))
    assert incomplete["gates"]["quality"] == "evidence_insufficient"
    assert incomplete["metrics"][METRIC_NAMES[0]]["estimate"] is None
    no_time = compare_lanes(
        reference, evidence(manifest("missing-time"), overrides={("RT-00", 0): {"timing": ()}})
    )
    assert no_time["gates"]["quality"] == "pass"
    assert no_time["gates"]["time"] == "evidence_insufficient"


def test_case_resampling_keeps_all_repetitions_and_rejects_tiny_support():
    left = evidence(manifest("reference", cases=10))
    right = evidence(manifest("candidate", cases=10), failures={"RT-03"})
    data = compare_lanes(left, right)
    metric = data["metrics"][METRIC_NAMES[0]]
    assert metric["paired_trials"] == 30 and metric["case_clusters"] == 10
    assert metric["estimate"] == -10
    assert metric["interval_95"] == [-30, 0]
    assert data["status"] == "evidence_insufficient"

    small_left = evidence(manifest("reference", cases=4, repeats=20))
    small_right = evidence(manifest("candidate", cases=4, repeats=20))
    small = compare_lanes(small_left, small_right)
    assert small["metrics"][METRIC_NAMES[0]]["paired_trials"] == 80
    assert small["metrics"][METRIC_NAMES[0]]["interval_95"] is None


def test_aa_requires_equivalence_in_both_directions_and_complete_accounting():
    left = evidence(manifest("primary"))
    assert compare_lanes(left, evidence(manifest("repeat")))["status"] == "pass"
    faster = compare_lanes(left, evidence(manifest("faster"), elapsed=5, amount="0.005"))
    assert faster["gates"]["time"] == faster["gates"]["cost"] == "regression"
    # An unexpectedly large improvement also invalidates same-configuration stability.
    improved = compare_lanes(
        evidence(manifest("failed-primary"), failures={f"RT-{i:02}" for i in range(6)}),
        evidence(manifest("improved-repeat")),
    )
    assert improved["gates"]["quality"] == "regression"
    from evals.project_metrics.contracts import RequestUsage

    unknown = RequestUsage(
        key=RequestKey(source="agent_run", request_id="missing-usage"), purpose="agent"
    )
    incomplete = evidence(
        manifest("missing-usage"), overrides={("RT-00", 0): {"requests": (unknown,)}}
    )
    assert compare_lanes(left, incomplete)["gates"]["evidence"] == "evidence_insufficient"
    old = freeze_comparison(left.campaign, "morrow", manifest("other"), "morrow")
    old = old.model_copy(update={"policy": "quality-first-v1"})
    assert compare(old, left, evidence(manifest("other")))["status"] == "incomparable"


def test_reusing_one_root_as_multiple_trials_is_rejected():
    frozen = manifest("copied-roots")
    copied = evidence(
        frozen,
        overrides={
            ("RT-00", 0): {"root_task_id": "same-root"},
            ("RT-00", 1): {"root_task_id": "same-root"},
        },
    )
    with pytest.raises(ValueError, match="root task appears"):
        report(copied)

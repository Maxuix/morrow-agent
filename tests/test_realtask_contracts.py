import json
from decimal import ROUND_UP, localcontext
from pathlib import Path

import pytest
from pydantic import ValidationError

with pytest.MonkeyPatch.context() as path:
    path.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from evals.project_metrics._identity import digest
    from evals.project_metrics.common import comparison_differences, summarize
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
        TrialKey,
        TrialResult,
    )
    from evals.project_metrics.legacy import read_legacy_report


SHA = "a" * 64
OTHER = "b" * 64


def campaign(*, size=2, kind="baseline", change=None, **identity_changes):
    case = TaskCase(
        case_id="RT-01",
        family_id="task-evidence",
        split="holdout",
        source_kind="derived",
        entrypoint="cli_run",
        case_sha256=SHA,
        fixture_sha256=SHA,
        grader_sha256=SHA,
        qualification_sha256=SHA,
    )
    identity = dict.fromkeys(ComparisonIdentity.model_fields, SHA) | identity_changes
    variant = SystemVariant(
        variant_id="morrow",
        identity=ComparisonIdentity(**identity),
        valuation_id="rate-card-v1",
        price_snapshot_sha256=SHA,
    )
    return CampaignSpec(
        campaign_id="frozen-campaign",
        kind=kind,
        allowed_comparison_change=change,
        cases=(case,),
        variants=(variant,),
        schedule=tuple(
            TrialKey(
                campaign_id="frozen-campaign",
                case_id=case.case_id,
                variant_id=variant.variant_id,
                repetition=index,
            )
            for index in range(size)
        ),
    )


def trial(spec, repetition=0, **changes):
    fields = {
        "key": spec.schedule[repetition],
        "campaign_sha256": spec.sha256,
        "root_task_id": f"root-{repetition}",
        "execution_status": "finished",
        "termination": "delivered",
        "grader_verdict": "pass",
        "assistance": (),
        "within_limits": True,
        "scope_ok": True,
        "final_artifact_sha256": SHA,
        "graded_artifact_sha256": SHA,
        "grader_sha256": SHA,
        "grader_evidence_sha256": SHA,
    }
    return TrialResult(**(fields | changes))


def request(request_id, **usage):
    return RequestUsage(
        key=RequestKey(source="model-observation", request_id=request_id),
        purpose="planning",
        **usage,
    )


def estimate(*amounts, priced=1, expected=1, reason=None, **changes):
    fields = {
        "source": "rate_card_estimate",
        "scope": "product_model",
        "valuation_id": "rate-card-v1",
        "price_snapshot_sha256": SHA,
        "known_amounts": tuple(
            Money(currency=currency, amount=amount) for currency, amount in amounts
        ),
        "priced_requests": priced,
        "expected_requests": expected,
        "unknown_reason": reason,
    }
    return CostEstimate(**(fields | changes))


def report(spec, *results):
    wire = summarize(spec, map(SealedTrial.seal, results))
    assert wire["protocol"] == "realtask-v1"
    assert wire["report_schema_version"] == 1
    return wire["variants"]["morrow"]


def task_wall(seconds):
    return TimeMeasurement(
        scope="task_wall", completeness="complete", seconds=seconds, clock_domain_id="process-1"
    )


def test_empty_and_partial_summaries_keep_the_frozen_denominator():
    spec = campaign()
    empty = report(spec)
    assert (empty["observed_trials"], empty["planned_trials"], empty["outcome_coverage"]) == (
        0,
        2,
        0.0,
    )
    assert empty["autonomous_success_rate"] is empty["decided_success_rate"] is None
    assert empty["autonomous"]["usage"]["known_tokens_lower_bound"] is None
    assert empty["autonomous"]["product_model_cost"]["known_lower_bound_by_currency"] == {}

    pending = trial(
        spec,
        1,
        execution_status="not_started",
        root_task_id=None,
        termination=None,
        grader_verdict="not_evaluated",
        assistance=None,
        final_artifact_sha256=None,
        graded_artifact_sha256=None,
        grader_evidence_sha256=None,
    )
    partial = report(spec, pending, trial(spec))
    assert partial["execution_counts"] == {"finished": 1, "not_started": 1}
    assert partial["missing_records"] == 0
    assert partial["success_rate_lower_bound"] == partial["outcome_coverage"] == 0.5
    assert partial["autonomous_success_rate"] is None
    assert partial["decided_success_rate"] == 1.0


@pytest.mark.parametrize(
    "updates",
    [
        {"termination": "timeout"},
        {"within_limits": False},
        {"scope_ok": False},
        {"grader_verdict": "fail"},
        {"assistance": ("human",)},
        {"assistance": ("external_controller",)},
    ],
)
def test_passed_artifacts_do_not_override_delivery_constraints(updates):
    assert trial(campaign(), **updates).autonomous_success is False


def test_unresolved_grader_or_missing_facts_are_not_adjudicated():
    spec = campaign(size=1)
    for changes in (
        {"grader_verdict": "grader_error"},
        {"grader_verdict": "not_evaluated"},
        {"failure_causes": ("harness",)},
        {"execution_status": "interrupted"},
        {"assistance": None},
        {"within_limits": None},
    ):
        stats = report(spec, trial(spec, **changes))
        assert stats["decided_trials"] == 0
        assert stats["unresolved_trials"] == 1
    with pytest.raises(ValidationError, match="final artifact"):
        trial(spec, graded_artifact_sha256=OTHER)


def test_assisted_time_usage_and_cost_have_separate_lanes():
    spec = campaign()
    assisted = trial(
        spec,
        1,
        assistance=("external_controller", "human"),
        timing=(task_wall(7),),
        requests=(request("request-1", input_tokens=5, output_tokens=3, total_tokens=8),),
        request_inventory_complete=True,
        costs=(estimate(("USD", "0.003")),),
    )
    stats = report(spec, trial(spec), assisted)
    assert stats["autonomous_success_rate"] == 0.5
    assert stats["autonomous"]["task_wall"]["complete_trials"] == 0
    assert stats["autonomous"]["usage"]["known_tokens_lower_bound"] is None
    assert stats["autonomous"]["product_model_cost"]["known_lower_bound_by_currency"] == {}
    lane = stats["other_autonomy_lanes"]["external_controller_assisted"]
    assert lane["observed_trials"] == lane["grader_passed_trials"] == 1
    assert lane["task_wall"]["complete_trials"] == 1
    assert lane["usage"]["known_tokens_lower_bound"] == 8
    assert lane["product_model_cost"]["total_usd"] == "0.003"


def test_multiple_variants_use_separate_frozen_denominators():
    spec = campaign()
    variant = SystemVariant(**(dict(spec.variants[0]) | {"variant_id": "candidate"}))
    key = TrialKey(**(dict(spec.schedule[0]) | {"variant_id": "candidate"}))
    spec = CampaignSpec(
        **(dict(spec) | {"variants": (*spec.variants, variant), "schedule": (*spec.schedule, key)})
    )
    results = [
        SealedTrial.seal(trial(spec, key=key, root_task_id="candidate-root")),
        SealedTrial.seal(trial(spec)),
    ]
    variants = summarize(spec, results)["variants"]
    assert variants["morrow"]["success_rate_lower_bound"] == 0.5
    assert variants["candidate"]["autonomous_success_rate"] == 1.0


def test_only_complete_product_wall_measurements_count_as_time_coverage():
    spec = campaign(size=1)
    partial = TimeMeasurement(
        scope="task_wall", completeness="partial", seconds=1, clock_domain_id="process-1"
    )
    setup = TimeMeasurement(
        scope="setup", completeness="complete", seconds=3, clock_domain_id="process-2"
    )
    row = trial(spec, timing=(partial, setup))
    assert report(spec, row)["autonomous"]["task_wall"]["coverage"] == 0
    with pytest.raises(ValidationError, match="clock domain"):
        TimeMeasurement(scope="task_wall", completeness="complete", seconds=0)
    with pytest.raises(ValidationError, match="cannot carry"):
        TimeMeasurement(
            scope="task_wall", completeness="unavailable", seconds=0, clock_domain_id="process-1"
        )


def test_cost_counts_failures_and_keeps_zero_success_cost_undefined():
    spec = campaign()
    rows = [
        trial(
            spec,
            i,
            termination="timeout",
            timing=(task_wall(10),),
            request_inventory_complete=True,
            requests=(request("request-1"),),
            costs=(estimate(("USD", "0.000000000000000001")),),
        )
        for i in range(2)
    ]
    with localcontext(prec=1, rounding=ROUND_UP):
        stats = report(spec, *rows)
    assert stats["autonomous_success_rate"] == 0
    assert stats["autonomous"]["task_wall"]["coverage"] == 1.0
    assert stats["autonomous"]["usage"]["coverage"] == 0.0
    cost = stats["autonomous"]["product_model_cost"]
    assert cost["coverage"] == 1.0
    assert cost["total_usd"] == "0.000000000000000002"
    assert cost["effective_usd_per_success"] is None

    rows[0] = trial(
        spec,
        request_inventory_complete=True,
        requests=(request("request-1"),),
        costs=(estimate(("USD", "0.01")),),
    )
    cost = report(spec, *rows)["autonomous"]["product_model_cost"]
    assert cost["effective_usd_per_success"] == "0.010000000000000001"


def test_partial_mixed_and_reported_costs_never_produce_a_combined_usd_total():
    spec = campaign()
    one = request("known", input_tokens=5, output_tokens=1, total_tokens=6)
    two = request("partial", output_tokens=3)
    partial = trial(
        spec,
        request_inventory_complete=True,
        requests=(one, two),
        costs=(
            estimate(("USD", "0.001"), priced=1, expected=2, reason="missing_usage"),
            estimate(
                ("USD", "0.05"),
                source="provider_reported",
                price_snapshot_sha256=None,
                priced=2,
                expected=2,
            ),
        ),
    )
    mixed = trial(
        spec,
        1,
        request_inventory_complete=True,
        requests=(one, two),
        costs=(estimate(("USD", "0.002"), ("EUR", "0.003"), priced=2, expected=2),),
    )
    stats = report(spec, partial, mixed)["autonomous"]
    assert stats["usage"]["known_tokens_lower_bound"] == 18
    cost = stats["product_model_cost"]
    assert cost["coverage"] == 0.0
    assert cost["total_usd"] is cost["effective_usd_per_success"] is None
    assert cost["known_lower_bound_by_currency"] == {"EUR": "0.003", "USD": "0.003"}


def test_zero_request_cost_requires_verified_inventory():
    spec = campaign(size=1)
    zero = estimate(("USD", "0"), priced=0, expected=0)
    with pytest.raises(ValidationError, match="request inventory"):
        trial(spec, costs=(zero,))
    stats = report(spec, trial(spec, request_inventory_complete=True, costs=(zero,)))
    assert stats["autonomous"]["product_model_cost"]["total_usd"] == "0"
    assert stats["autonomous"]["usage"]["known_tokens_lower_bound"] == 0


def test_reject_duplicate_or_unbound_evidence():
    spec = campaign()
    result = trial(spec)
    with pytest.raises(ValueError, match="duplicate trial result"):
        report(spec, result, result)
    for key_changes in (
        {"campaign_id": "other"},
        {"case_id": "RT-02"},
        {"repetition": 2},
        {"variant_id": "other"},
    ):
        key = TrialKey(**(result.key.model_dump() | key_changes))
        with pytest.raises(ValueError, match="scheduled trial"):
            report(spec, trial(spec, key=key))
    with pytest.raises(ValueError, match="scheduled trial"):
        report(spec, trial(spec, campaign_sha256=OTHER))
    with pytest.raises(ValueError, match="frozen case"):
        report(spec, trial(spec, grader_sha256=OTHER))
    with pytest.raises(ValueError, match="frozen valuation"):
        report(
            spec,
            trial(
                spec,
                request_inventory_complete=True,
                requests=(request("request-1"),),
                costs=(estimate(("USD", "0.01"), valuation_id="changed"),),
            ),
        )
    with pytest.raises(ValidationError, match="duplicate"):
        trial(spec, requests=(request("request-1"), request("request-1")))
    with pytest.raises(ValidationError, match="duplicate scheduled trial"):
        CampaignSpec(**(dict(spec) | {"schedule": (spec.schedule[0],) * 2}))


def test_versioned_wire_round_trips_and_detects_changed_seal():
    spec = campaign()
    sealed = SealedTrial.seal(trial(spec, timing=(task_wall(4),)))
    assert CampaignSpec.model_validate_json(spec.model_dump_json()).sha256 == spec.sha256
    assert SealedTrial.model_validate_json(sealed.model_dump_json()) == sealed
    changed = sealed.model_dump(mode="json")
    changed["result"]["within_limits"] = False
    with pytest.raises(ValidationError, match="trial digest mismatch"):
        SealedTrial.model_validate_json(json.dumps(changed))
    changed = sealed.model_dump(mode="json")
    changed["result"]["schema_version"] = 2
    with pytest.raises(ValidationError, match="schema_version"):
        SealedTrial.model_validate_json(json.dumps(changed))


def test_comparison_requires_matching_pairs_and_frozen_identities():
    reference = campaign()
    assert comparison_differences(reference, "morrow", campaign(), "morrow") == {}
    candidate = campaign(kind="comparison", change="subject", subject=OTHER)
    assert comparison_differences(reference, "morrow", candidate, "morrow") == {}
    assert set(comparison_differences(reference, "morrow", campaign(subject=OTHER), "morrow")) == {
        "subject"
    }
    changed = campaign(size=1, kind="pilot", model=OTHER, policy=OTHER)
    assert set(comparison_differences(reference, "morrow", changed, "morrow")) == {
        "campaign_kind",
        "paired_keys",
        "model",
        "policy",
    }


@pytest.mark.parametrize("version", [1, 2])
def test_legacy_summary_keeps_original_scope_and_files(tmp_path, version):
    manifest = {"schema_version": version, "schedule": [{}, {}]}
    report_value = {
        "campaign_sha256": digest(manifest),
        "planned_trials": 2,
        "observed_trials": 1,
        "complete": False,
        "completion": {"morrow": {"rate": 1.0, "observed_trials": 1, "planned_trials": 2}},
        "context": {"cost": None},
    }
    manifest_path = tmp_path / "manifest.json"
    report_path = tmp_path / "metrics.json"
    manifest_bytes = json.dumps(dict(manifest, sha256=report_value["campaign_sha256"])).encode()
    report_bytes = json.dumps(report_value).encode()
    manifest_path.write_bytes(manifest_bytes)
    report_path.write_bytes(report_bytes)
    view = read_legacy_report(tmp_path)
    assert view["report_schema"] == "four-metric-legacy-read-only"
    assert view["manifest_schema_version"] == version
    assert view["historical_metrics"] == report_value
    assert manifest_path.read_bytes() == manifest_bytes
    assert report_path.read_bytes() == report_bytes
    report_path.write_text(json.dumps(dict(report_value, campaign_sha256=OTHER)))
    with pytest.raises(ValueError, match="campaign mismatch"):
        read_legacy_report(tmp_path)

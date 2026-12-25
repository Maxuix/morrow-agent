"""A registered baseline is immutable, and a candidate cannot bypass evidence gates."""

from dataclasses import replace

import pytest

from test_eval_comparison import evidence, manifest

with pytest.MonkeyPatch.context() as path:
    from pathlib import Path

    path.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from evals.project_metrics.comparison import freeze_comparison
    from evals.project_metrics.regression import evaluate_gate, prepare_gate, register


def test_live_baseline_requires_exact_approved_scope_and_matching_authorization(
    tmp_path, monkeypatch
):
    import json
    import sys

    from evals.project_metrics import run
    from evals.project_metrics._identity import digest
    from evals.project_metrics.campaign import FrozenCampaign, validate_approval

    approved = manifest("approved", cases=30)
    fields = approved.model_dump(mode="json")
    fields.update(mode="live-baseline", approved_plan_sha256=approved.sha256)
    profile = FrozenCampaign.model_construct(
        mode="live-baseline",
        approved_plan_sha256=approved.sha256,
        selection=approved.selection,
        limits=approved.limits,
        reservations=approved.reservations,
        price=approved.price,
        script_sha256=None,
    )
    identity = fields["spec"]["variants"][0]["identity"]
    identity.update(model=digest(profile.model_profile), policy=digest(profile.policy_profile))
    live = FrozenCampaign.model_validate_json(json.dumps(fields))
    validate_approval(approved, live)
    changed = live.model_copy(
        update={"limits": live.limits.model_copy(update={"max_output_tokens": 256})}
    )
    with pytest.raises(ValueError, match="differs from the approved"):
        validate_approval(approved, changed)
    fields["selection"]["repetitions"] = 2
    with pytest.raises(ValueError):
        FrozenCampaign.model_validate_json(json.dumps(fields))
    # Pilot consent cannot authorize a 90-position baseline.
    monkeypatch.setattr(run, "campaign_directory", lambda p: p)
    monkeypatch.setattr(run, "private_path", lambda p: p)
    monkeypatch.setattr(run, "open_campaign", lambda p: live)
    monkeypatch.setattr(run, "read_qualifications", lambda p: ())
    monkeypatch.setattr(run, "preflight", lambda *a: ())
    monkeypatch.setattr(run, "credential", lambda *a: pytest.fail("must not read credentials"))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run",
            "execute",
            str(tmp_path),
            "--qualification",
            str(tmp_path / "q.json"),
            "--authorize-live-pilot",
        ],
    )
    with pytest.raises(SystemExit) as stopped:
        run.main()
    assert stopped.value.code == 2


def test_paid_workflow_is_manual_only_and_hash_bound():
    import yaml

    root = Path(__file__).resolve().parents[1]
    workflow = yaml.load(
        (root / ".github/workflows/task-metrics-live.yml").read_text(), Loader=yaml.BaseLoader
    )
    assert set(workflow["on"]) == {"workflow_dispatch"}
    assert workflow["on"]["workflow_dispatch"]["inputs"]["authorize_paid_run"]["default"] == "false"
    job = workflow["jobs"]["evaluate"]
    assert job["if"] == "inputs.authorize_paid_run"
    assert "self-hosted" in job["runs-on"]
    command = "\n".join(step.get("run", "") for step in job["steps"])
    assert "EVAL_EXPECTED_SHA" in command and "--authorize-live-baseline" in command


def release_manifest(name, **kwargs):
    return manifest(name, cases=30, official=True, **kwargs)


def differing_evidence(campaign):
    from test_realtask_contracts import task_wall

    return evidence(
        campaign,
        overrides={
            (campaign.spec.cases[0].case_id, 0): {"grader_verdict": "fail"},
            (campaign.spec.cases[1].case_id, 0): {"timing": (task_wall(10.5),)},
        },
    )


def test_review_registration_preserves_limits_and_rejects_posthoc_gate(tmp_path):
    from evals.project_metrics.report import write_bundle

    reference = evidence(release_manifest("reference"))
    registered = register(
        "reviewed", reference, "morrow", review=b"Offline review; no empirical A/A."
    )
    assert registered.acceptance == "code_review" and registered.limitations
    candidate = differing_evidence(release_manifest("candidate", subject="b" * 64))
    empty = replace(candidate, slots={})
    plan = prepare_gate(registered, reference, empty, "morrow")
    result = evaluate_gate(plan, registered, reference, candidate)
    assert result["release_gate_passed"]
    assert result["baseline_acceptance"] == "code_review"
    assert result["baseline_limitations"]
    write_bundle(tmp_path / "gate-report", result, comparison=True)
    rendered = (tmp_path / "gate-report/report.md").read_text()
    assert "code_review" in rendered and "empirical repeatability remains unmeasured" in rendered
    with pytest.raises(ValueError, match="before any candidate"):
        prepare_gate(registered, reference, candidate, "morrow")
    with pytest.raises(ValueError, match="baseline evidence changed"):
        evaluate_gate(plan, registered, evidence(release_manifest("other")), candidate)
    wrong = registered.model_copy(update={"baseline_id": "different"})
    with pytest.raises(ValueError, match="registered baseline or policy"):
        evaluate_gate(plan, wrong, reference, candidate)


def test_empirical_aa_registration_requires_independent_equivalence_and_complete_inputs():
    reference = evidence(release_manifest("primary"))
    repeat = differing_evidence(release_manifest("repeat"))
    plan = freeze_comparison(reference.campaign, "morrow", repeat.campaign, "morrow")
    assert (
        register("stable", reference, "morrow", stability=(plan, repeat)).acceptance
        == "empirical_aa"
    )
    with pytest.raises(ValueError, match="passing independent A/A"):
        register(
            "unstable", reference, "morrow", stability=(plan, evidence(repeat.campaign, elapsed=1))
        )
    with pytest.raises(ValueError, match="complete, measured"):
        register(
            "incomplete", evidence(reference.campaign, amount=None), "morrow", review=b"review"
        )
    with pytest.raises(ValueError, match="choose independent"):
        register("missing", reference, "morrow")


def test_registered_candidate_still_blocks_scope_failure_and_unknown_spend():
    reference = evidence(release_manifest("primary"))
    registered = register("reviewed", reference, "morrow", review=b"review")
    candidate = evidence(release_manifest("candidate", subject="b" * 64))
    plan = prepare_gate(registered, reference, replace(candidate, slots={}), "morrow")
    scope = evidence(
        candidate.campaign,
        overrides={(candidate.campaign.spec.cases[0].case_id, 0): {"scope_ok": False}},
    )
    assert not evaluate_gate(plan, registered, reference, scope)["release_gate_passed"]
    unknown = evidence(candidate.campaign, amount=None)
    result = evaluate_gate(plan, registered, reference, unknown)
    assert not result["release_gate_passed"]
    assert result["status"] == "evidence_insufficient"


def test_subsets_and_degenerate_full_holdout_cannot_support_release():
    subset = evidence(manifest("subset", cases=5, repeats=1, official=True))
    with pytest.raises(ValueError, match="complete approved holdout"):
        register("subset", subset, "morrow", review=b"review")
    reference = evidence(release_manifest("reference"))
    repeat = evidence(release_manifest("repeat"))
    stability = freeze_comparison(reference.campaign, "morrow", repeat.campaign, "morrow")
    with pytest.raises(ValueError, match="passing independent A/A"):
        register("degenerate", reference, "morrow", stability=(stability, repeat))
    registration = register("reviewed", reference, "morrow", review=b"review")
    with pytest.raises(ValueError, match="complete approved holdout"):
        prepare_gate(registration, reference, replace(subset, slots={}), "morrow")
    candidate = evidence(release_manifest("candidate", subject="b" * 64))
    plan = prepare_gate(registration, reference, replace(candidate, slots={}), "morrow")
    result = evaluate_gate(plan, registration, reference, candidate)
    assert not result["release_gate_passed"]
    assert result["status"] == "evidence_insufficient"
    assert result["metrics"]["success_delta_percentage_points"]["interval_95"] is None

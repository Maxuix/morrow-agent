import json
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

with pytest.MonkeyPatch.context() as path:
    path.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from evals.project_metrics import run, trial_store
    from evals.project_metrics._identity import digest
    from evals.project_metrics.campaign import FrozenCampaign, validate_approval
    from evals.project_metrics.contracts import Money
    from evals.project_metrics.report_data import report

    from test_eval_comparison import evidence, manifest


def baseline():
    approved = manifest("approved", cases=30)
    profile = approved.model_copy(
        update={"mode": "live-baseline", "approved_plan_sha256": approved.sha256}
    )
    fields = profile.model_dump(mode="json")
    fields["spec"]["variants"][0]["identity"].update(
        model=digest(profile.model_profile), policy=digest(profile.policy_profile)
    )
    return approved, FrozenCampaign.model_validate_json(json.dumps(fields))


@pytest.mark.parametrize("change", ["price", "currency_cap", "reservation", "harness", "valuation"])
def test_baseline_still_rejects_changes_to_approved_cost_and_identity(change):
    approved, live = baseline()
    validate_approval(approved, live)
    if change == "price":
        live = live.model_copy(
            update={"price": live.price.model_copy(update={"pricing_id": "changed"})}
        )
    elif change == "currency_cap":
        live = live.model_copy(
            update={
                "limits": live.limits.model_copy(
                    update={"campaign_usd": Money(currency="USD", amount="200")}
                )
            }
        )
    elif change == "reservation":
        case, reservation = next(iter(live.reservations.items()))
        live = live.model_copy(
            update={
                "reservations": {
                    **live.reservations,
                    case: reservation.model_copy(
                        update={"usd": Money(currency="USD", amount="200")}
                    ),
                }
            }
        )
    else:
        variant = live.spec.variants[0]
        identity = variant.identity.model_copy(update={change: "f" * 64})
        live = live.model_copy(
            update={
                "spec": live.spec.model_copy(
                    update={"variants": (variant.model_copy(update={"identity": identity}),)}
                )
            }
        )
    with pytest.raises(ValueError, match="differs from the approved"):
        validate_approval(approved, live)


def test_api_baseline_cannot_take_relays_unpriced_reservation():
    _, live = baseline()
    fields = live.model_dump(mode="json")
    fields["price"] = None
    fields["limits"]["campaign_usd"] = None
    for reservation in fields["reservations"].values():
        reservation["usd"] = None
    with pytest.raises(ValueError, match="token-only"):
        FrozenCampaign.model_validate_json(json.dumps(fields))


def test_open_baseline_keeps_approved_manifest_check(tmp_path):
    approved, live = baseline()
    trial_store.publish(tmp_path / "campaign.json", live)
    trial_store.publish(tmp_path / "approved-plan.json", approved)
    assert trial_store.open_campaign(tmp_path) == live
    changed = manifest("different-approved", cases=30)
    (tmp_path / "approved-plan.json").unlink()
    trial_store.publish(tmp_path / "approved-plan.json", changed)
    with pytest.raises(ValueError, match="differs from the approved"):
        trial_store.open_campaign(tmp_path)


def test_prepare_baseline_cli_does_not_access_pilot_only_codex_fields(tmp_path, monkeypatch):
    calls = []
    live = SimpleNamespace(mode="live-baseline")
    monkeypatch.setattr(run, "campaign_directory", lambda p: p)
    monkeypatch.setattr(run, "private_path", lambda p: p)
    monkeypatch.setattr(run, "open_campaign", lambda p: object())
    monkeypatch.setattr(run, "read_qualifications", lambda p: ())
    monkeypatch.setattr(run, "prepare_baseline", lambda *a: live)
    monkeypatch.setattr(
        run, "prepare_pilot", lambda *a, **k: pytest.fail("baseline must not prepare a Pilot")
    )
    monkeypatch.setattr(run, "identify", lambda *a: pytest.fail("baseline must not inspect Codex"))
    monkeypatch.setattr(run, "preflight", lambda *a: ())
    monkeypatch.setattr(run, "create", lambda *a: None)
    monkeypatch.setattr(run, "publish", lambda p, value: calls.append(p.name))
    monkeypatch.setattr(run, "plan", lambda *a: {"mode": "live-baseline"})
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run",
            "prepare-baseline",
            str(tmp_path),
            "--id",
            "baseline",
            "--approved-plan",
            str(tmp_path / "approved"),
            "--qualification",
            str(tmp_path / "qualifications"),
        ],
    )
    assert run.main() == 0
    assert calls == ["approved-plan.json"]


def test_baseline_consent_does_not_authorize_codex_pilot(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "campaign_directory", lambda p: p)
    monkeypatch.setattr(run, "private_path", lambda p: p)
    monkeypatch.setattr(run, "open_campaign", lambda p: SimpleNamespace(mode="codex-relay"))
    monkeypatch.setattr(run, "read_qualifications", lambda p: ())
    monkeypatch.setattr(run, "preflight", lambda *a: ())
    monkeypatch.setattr(
        run, "verify_relay", lambda *a: pytest.fail("must not access signed-in CLI")
    )
    monkeypatch.setattr(run, "credential", lambda *a: pytest.fail("must not read API credentials"))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run",
            "execute",
            str(tmp_path),
            "--qualification",
            str(tmp_path / "q.json"),
            "--authorize-live-baseline",
        ],
    )
    with pytest.raises(SystemExit) as stopped:
        run.main()
    assert stopped.value.code == 2


def test_baseline_report_still_requires_complete_transport_evidence():
    _, live = baseline()
    complete = evidence(live)
    missing = replace(complete, audit={**complete.audit, "evidence_complete": False})
    complete = replace(complete, audit={**complete.audit, "evidence_complete": True})
    assert not report(missing)["variants"]["morrow"]["data_complete"]
    assert report(complete)["variants"]["morrow"]["data_complete"]

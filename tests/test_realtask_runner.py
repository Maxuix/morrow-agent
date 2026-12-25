from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

with pytest.MonkeyPatch.context() as path:
    path.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from evals.project_metrics import run, trial_store, worker
    from evals.project_metrics._identity import digest
    from evals.project_metrics.campaign import (
        DEFAULT_PRICE,
        FrozenCampaign,
        Limits,
        Selection,
        build_campaign,
        campaign_directory,
        preflight,
    )
    from evals.project_metrics.contracts import Money, SealedTrial
    from evals.project_metrics.pricing import PriceSnapshot
    from evals.project_metrics.qualification import (
        CaseCard,
        binding,
        environment_identity,
        qualify,
    )
    from evals.project_metrics.report import write_bundle
    from evals.project_metrics.report_data import Evidence
    from evals.project_metrics.report_data import report as build_report


requires_seatbelt = pytest.mark.skipif(
    sys.platform != "darwin" or os.environ.get("CODEX_SANDBOX") == "seatbelt",
    reason="RealTask-v1 uses the qualified macOS Seatbelt layout",
)


@pytest.fixture
def private():
    with tempfile.TemporaryDirectory(prefix="morrow-e5-test-", dir=Path.home()) as directory:
        yield Path(directory)


@pytest.fixture
def campaign(private):
    case = CaseCard(
        case_id="session-probe",
        family_id="session-family",
        split="development",
        source_kind="synthetic",
        source_ref="E5 runner fixture",
        entrypoint="session",
        category="continuation",
        follow_up="Confirm the state as JSON.",
        follow_up_trigger="first_turn_terminal",
        instruction="Read the public fixture and wait for a follow-up.",
        fixture={"state.txt": "complete"},
        expected_answer={"state": "complete"},
        request_limit=5,
    )
    catalog = private / "cases.json"
    catalog.write_text(json.dumps([case.model_dump(mode="json")]))
    current = binding(
        case, dataset_sha256=digest(catalog.read_bytes()), environment=environment_identity()
    )
    qualification = qualify(case, private / "qualification", current)

    def freeze(*, unknown=False, repetitions=1, variants=("morrow",)):
        script = private / "script.json"
        usage = {"input": 20, "output": 4, "cached": 5}
        replies = [
            {"tools": [{"name": "read", "arguments": {"path": "state.txt"}}], "usage": usage},
            {"text": "Ready for the follow-up.", "usage": usage},
            {"text": '{"state":"complete"}', "usage": None if unknown else usage},
        ]
        script.write_text(json.dumps({name: {case.case_id: replies} for name in variants}))
        original = PriceSnapshot.model_validate_json(DEFAULT_PRICE.read_bytes())
        today = datetime.now(UTC)
        price = original.model_copy(
            update={
                "valid_from": today - timedelta(days=1),
                "valid_until": today + timedelta(days=1),
            }
        )
        frozen = build_campaign(
            "e5-test",
            Selection(suite="all", split="development", repetitions=repetitions, seed=42),
            variants,
            mode="scripted",
            kind="diagnostic",
            limits=Limits(
                campaign_tokens=10_000_000,
                campaign_usd=Money(currency="USD", amount="100"),
                max_output_tokens=128,
            ),
            price=price,
            catalog=catalog,
            qualifications=(qualification,),
            script_sha256=digest(script.read_bytes()),
        )
        directory = private / "run"
        run.create(directory, frozen)
        return directory, frozen, case, catalog, script, qualification

    return freeze


def test_schedule_rejects_missing_duplicate_and_foreign_positions(campaign):
    _, frozen, _, _, _, _ = campaign(repetitions=3, variants=("a", "b"))
    rows = frozen.spec.schedule
    assert [(row.variant_id, row.repetition) for row in rows] == [
        ("a", 1),
        ("b", 1),
        ("b", 0),
        ("a", 0),
        ("a", 2),
        ("b", 2),
    ]
    for modified in (
        rows[1:],
        (*rows, rows[0]),
        (*rows[1:], rows[0].model_copy(update={"campaign_id": "wrong"})),
    ):
        data = frozen.model_dump(mode="json")
        data["spec"]["schedule"] = [row.model_dump(mode="json") for row in modified]
        with pytest.raises(ValueError):
            FrozenCampaign.model_validate_json(json.dumps(data))


@requires_seatbelt
def test_native_session_followup_preserves_root_and_exact_pricing(campaign):
    directory, frozen, case, catalog, script, qualification = campaign()
    cards = preflight(frozen, catalog, (qualification,), digest(script.read_bytes()))
    with run.campaign_lease(directory) as lease:
        run.execute(directory, frozen, cards, catalog, script, resume=False, lease=lease)
    slots = trial_store.inspect(directory, frozen)
    report = trial_store.audit(frozen, slots)
    assert report["scope_complete"] and report["evidence_complete"]
    assert report["budget"]["charged_tokens"] == 72
    assert report["budget"]["charged_usd"] == "0.000088875"
    slot = next(iter(slots.values()))
    assert slot.sealed.result.autonomous_success is True
    assert len(slot.sealed.result.requests) == 3
    assert (slot.folder / "turn-1.json").is_file()
    raw = (slot.folder / "result.json").read_bytes()
    with run.campaign_lease(directory) as lease:
        run.execute(directory, frozen, (case,), catalog, script, resume=True, lease=lease)
    assert (slot.folder / "result.json").read_bytes() == raw
    (slot.folder / "result.json").rename(directory / "removed-result.json")
    with pytest.raises(ValueError, match="sealed result is missing"):
        trial_store.inspect(directory, frozen)
    (directory / "removed-result.json").rename(slot.folder / "result.json")
    with pytest.raises(ValueError, match="admission inventory"):
        slot.folder.rename(directory / "missing-trial")
        trial_store.inspect(directory, frozen)


@requires_seatbelt
def test_unknown_usage_retains_reservation_and_stops_next_trial(campaign):
    directory, frozen, case, catalog, script, _ = campaign(unknown=True, repetitions=2)
    with run.campaign_lease(directory) as lease:
        run.execute(directory, frozen, (case,), catalog, script, resume=False, lease=lease)
    slots = trial_store.inspect(directory, frozen)
    report = trial_store.audit(frozen, slots)
    assert report["sealed_trials"] == 1 and not report["scope_complete"]
    assert report["budget"]["charged_tokens"] == frozen.reservations[case.case_id].tokens
    assert report["budget"]["charged_usd"] == frozen.reservations[case.case_id].usd.amount
    assert len(report["budget"]["unknown_exposure"]) == 1
    assert report["trials"][0]["usage"] == "partial"
    assert report["trials"][1]["status"] == "unstarted"


def test_killed_worker_retains_admission_and_does_not_replay(campaign, monkeypatch):
    directory, frozen, case, catalog, script, _ = campaign(repetitions=2)
    key = frozen.spec.schedule[0]
    with run.campaign_lease(directory) as lease:
        slot = run.admit(directory, frozen, key)
        process = subprocess.Popen(
            [sys.executable, "-c", "import sys; print('ready', flush=True); sys.stdin.read()"],
            pass_fds=(lease,),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        assert process.stdout.readline().strip() == "ready"
    try:
        with pytest.raises(ValueError, match="already executing"):
            with run.campaign_lease(directory):
                pass
        assert (
            trial_store.audit(frozen, trial_store.inspect(directory, frozen))["trials"][0]["status"]
            == "pending_recovery"
        )
    finally:
        process.send_signal(signal.SIGKILL)
        process.communicate(timeout=5)

    def no_worker(*args, **kwargs):
        pytest.fail("resume must not launch a replacement Agent after an unknown request")

    monkeypatch.setattr(run, "run_worker", no_worker)
    with run.campaign_lease(directory) as lease:
        run.execute(directory, frozen, (case,), catalog, script, resume=True, lease=lease)
    report = trial_store.audit(frozen, trial_store.inspect(directory, frozen))
    result = SealedTrial.model_validate_json((slot.folder / "result.json").read_bytes()).result
    assert result.execution_status == "interrupted"
    assert all(timing.seconds is None for timing in result.timing)
    assert report["budget"]["unknown_exposure"] == [key.trial_id]
    assert report["trials"][1]["status"] == "unstarted"


@requires_seatbelt
def test_verifier_can_retry_same_artifact_without_changing_original(campaign, monkeypatch):
    directory, frozen, case, catalog, script, _ = campaign()
    original_grade = run.grade

    def fail(*args, **kwargs):
        raise OSError("sk-scripted-sensitive-marker")

    monkeypatch.setattr(run, "grade", fail)
    with run.campaign_lease(directory) as lease:
        run.execute(directory, frozen, (case,), catalog, script, resume=False, lease=lease)
    slot = next(iter(trial_store.inspect(directory, frozen).values()))
    assert slot.sealed.result.grader_verdict == "grader_error"
    assert (
        "sk-scripted-sensitive-marker" not in (slot.folder / "checks/0001/grade.json").read_text()
    )
    initial = (slot.folder / "result.json").read_bytes()
    monkeypatch.setattr(run, "grade", original_grade)
    finished = trial_store.read(slot.folder / "worker.json", trial_store.WorkerResult)
    record = run.verify(slot, frozen, case, finished, recheck_of=slot.sealed.sha256)
    assert record.grade.verdict == "pass"
    assert record.artifact_sha256 == slot.sealed.result.final_artifact_sha256
    assert (slot.folder / "result.json").read_bytes() == initial
    audit = trial_store.audit(frozen, trial_store.inspect(directory, frozen))
    assert audit["trials"][0]["effective_verifier_verdict"] == "pass"
    projected = build_report(Evidence.load(directory))
    trial = projected["trials"][0]
    assert trial["original_verdict"] == "grader_error"
    assert trial["effective_verifier_verdict"] == "pass"
    assert trial["autonomous_success"] is True
    assert trial["result_sha256"] == slot.sealed.sha256
    assert (slot.folder / "result.json").read_bytes() == initial
    (slot.folder / "submission/state.txt").write_text("operator edit")
    with pytest.raises(ValueError, match="settled delivery digest changed"):
        run.verify(slot, frozen, case, finished, recheck_of=slot.sealed.sha256)


@requires_seatbelt
def test_changed_qualification_does_not_admit(campaign):
    _, frozen, _, catalog, script, certificate = campaign()
    changed = certificate.model_copy(
        update={"binding": certificate.binding.model_copy(update={"grader_sha256": "1" * 64})}
    )
    with pytest.raises(ValueError, match="stale or unqualified"):
        preflight(frozen, catalog, (changed,), digest(script.read_bytes()))


def test_campaign_cannot_bind_to_an_enclosing_checkout(private):
    checkout = private / "checkout"
    checkout.mkdir()
    (checkout / ".git").write_text("gitdir: elsewhere\n")
    with pytest.raises(ValueError, match="outside every Git checkout"):
        campaign_directory(checkout / ".scratch" / "run")


@requires_seatbelt
async def test_interrupted_root_keeps_durable_request_facts(campaign, monkeypatch):
    directory, frozen, case, _, script, _ = campaign()
    key = frozen.spec.schedule[0]
    original_publish = worker.publish

    def stop_before_checkpoint(path, record):
        if path.name == "turn-0.json":
            raise SystemExit(91)
        original_publish(path, record)

    with run.campaign_lease(directory):
        slot = run.admit(directory, frozen, key)
        monkeypatch.setattr(worker, "publish", stop_before_checkpoint)
        with pytest.raises(SystemExit):
            await worker.drive(
                slot.folder,
                frozen,
                case,
                key,
                worker.read_script(script, frozen)[key.variant_id][key.case_id],
            )
        sealed = run.seal(slot, frozen, case)
    assert sealed.result.execution_status == "interrupted"
    assert not sealed.result.request_inventory_complete
    assert sum(row.known_tokens for row in sealed.result.requests) == 48
    assert not (slot.folder / "turn-0.json").exists()
    assert (slot.folder / "interrupted-ledger.json").is_file()
    assert all(item.seconds is None for item in sealed.result.timing)


@requires_seatbelt
def test_sealed_session_report_reprices_to_a_separate_bundle(campaign):
    directory, frozen, case, catalog, script, _ = campaign()
    with run.campaign_lease(directory) as lease:
        run.execute(directory, frozen, (case,), catalog, script, resume=False, lease=lease)
    source = Evidence.load(directory)
    slot = next(iter(source.slots.values()))
    original_paths = [
        directory / "campaign.json",
        slot.folder / "result.json",
        slot.folder / "valuation.json",
        slot.folder / "turn-1.json",
    ]
    original_bytes = [path.read_bytes() for path in original_paths]
    first = build_report(source)
    assert first["report_kind"] == "diagnostic"
    assert first["variants"]["morrow"]["product_model_cost"]["total_usd"] == "0.000088875"
    write_bundle(directory.parent / "view-1", first)
    write_bundle(directory.parent / "view-2", build_report(Evidence.load(directory)))
    for name in ("report.json", "report.md", "trials.csv"):
        assert (directory.parent / "view-1" / name).read_bytes() == (
            directory.parent / "view-2" / name
        ).read_bytes()
    with pytest.raises(FileExistsError):
        write_bundle(directory.parent / "view-1", first)

    price = frozen.price.model_copy(
        update={
            "bands": (
                frozen.price.bands[0].model_copy(update={"uncached_input_per_million": "1.50"}),
            ),
        }
    )
    repriced = build_report(source, price)
    assert repriced["valuation"]["id"] != first["valuation"]["id"]
    assert repriced["valuation"]["derived_from_report_sha256"] == first["report_sha256"]
    assert repriced["trials"][0]["result_sha256"] == first["trials"][0]["result_sha256"]
    assert repriced["variants"]["morrow"]["product_model_cost"]["total_usd"] == "0.000122625"
    assert repriced["budget_at_execution_valuation"] == first["budget_at_execution_valuation"]
    write_bundle(directory.parent / "repriced", repriced)
    assert [path.read_bytes() for path in original_paths] == original_bytes

"""Freeze, run, and audit RealTask campaigns from a repository checkout."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Context, Decimal, localcontext
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError

from morrow.adapters.state.journal import SqliteOperationalJournal
from morrow.adapters.state.operational import OperationalStore
from morrow.core.accounting import TaskRequestLedger
from morrow.core.store import StorageError, StoreOpenMode

from ._identity import digest
from .accounting import rollup
from .campaign import (
    DEFAULT_PRICE,
    LIVE_MODES,
    FrozenCampaign,
    Limits,
    Selection,
    build_campaign,
    campaign_directory,
    preflight,
    prepare_baseline,
    prepare_pilot,
    private_path,
    read_qualifications,
)
from .contracts import ArtifactRef, Money, SealedTrial, TimeMeasurement, TrialResult
from .live_pilot import PilotPreflightError, credential, validate_key, verify_access
from .pricing import PriceSnapshot, price_task
from .qualification import ROOT, Grade, grade, prepare
from .qualify import CATALOG
from .relay import RelayUnavailable, identify, verify_relay
from .trial_store import (
    Admission,
    ContinuationReceipt,
    Delivery,
    PilotTransport,
    RelayTransport,
    SealReceipt,
    Slot,
    Verification,
    WorkerIdentity,
    WorkerResult,
    audit,
    budget,
    can_admit,
    delivery_identity,
    inspect,
    open_campaign,
    pilot_stop_reason,
    publish,
    read,
    sync_directory,
)
from .worker import measure, now, read_script


@contextmanager
def campaign_lease(directory: Path):
    with (directory / "campaign.lock").open("ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("campaign is already executing or recovering") from None
        # Close this descriptor without an explicit unlock. An orphaned worker
        # that inherited the same open file description still owns the lease.
        yield lock.fileno()


def create(directory: Path, frozen: FrozenCampaign) -> None:
    directory = campaign_directory(directory)
    directory.mkdir(mode=0o700)
    (directory / "trials").mkdir(mode=0o700)
    (directory / "admissions").mkdir(mode=0o700)
    (directory / "seals").mkdir(mode=0o700)
    publish(directory / "campaign.json", frozen)
    sync_directory(directory.parent)


def plan(frozen: FrozenCampaign, cards) -> dict:
    rows = []
    by_id = {case.case_id: case for case in cards}
    with localcontext(Context(prec=64)):
        for key in frozen.spec.schedule:
            card = by_id[key.case_id]
            reservation = frozen.reservations[key.case_id]
            rows.append(
                {
                    **key.model_dump(mode="json"),
                    "trial_id": key.trial_id,
                    "entrypoint": card.entrypoint,
                    "max_requests": card.request_limit,
                    "root_timeout_seconds": card.root_timeout_seconds,
                    "reservation": reservation.model_dump(mode="json"),
                }
            )
        return {
            "campaign_id": frozen.spec.campaign_id,
            "campaign_sha256": frozen.sha256,
            "kind": frozen.spec.kind,
            "suite": frozen.selection.suite,
            "mode": frozen.mode,
            "execution_available": frozen.mode in {"scripted", *LIVE_MODES, "codex-relay"},
            "authorization_required": frozen.mode != "scripted",
            **(
                {"approved_plan_sha256": frozen.approved_plan_sha256}
                if frozen.mode in {*LIVE_MODES, "codex-relay"}
                else {}
            ),
            "model": frozen.model_profile,
            "policy": frozen.policy_profile,
            "identities": {
                item.variant_id: item.identity.model_dump(mode="json")
                for item in frozen.spec.variants
            },
            "price_valid_until": frozen.price.valid_until.isoformat() if frozen.price else None,
            "scope_upper_bound_tokens": sum(row["reservation"]["tokens"] for row in rows),
            "scope_upper_bound_usd": format(
                sum((Decimal(row["reservation"]["usd"]["amount"]) for row in rows), Decimal(0)), "f"
            )
            if frozen.price
            else None,
            "first_trial_admissible": can_admit(
                budget({}, frozen), frozen.reservations[frozen.spec.schedule[0].case_id]
            ),
            "schedule": rows,
        }


def admit(directory: Path, frozen: FrozenCampaign, key) -> Slot:
    folder = directory / "trials" / key.trial_id
    admission = Admission(
        key=key,
        campaign_sha256=frozen.sha256,
        reservation=frozen.reservations[key.case_id],
        started_at=datetime.now(UTC),
    )
    # A crash cannot leave a visible trial directory without its reservation.
    with tempfile.TemporaryDirectory(prefix=".admission-", dir=directory) as temporary:
        stage = Path(temporary) / "trial"
        stage.mkdir()
        publish(stage / "admission.json", admission)
        stage.rename(folder)
        sync_directory(folder.parent)
    publish(directory / "admissions" / f"{key.trial_id}.json", admission)
    return Slot(folder, admission, None, (), 0)


def run_worker(
    directory: Path,
    slot: Slot,
    case,
    catalog: Path,
    script: Path | None,
    lease: int,
    *,
    secret: str | None = None,
) -> str:
    # The child inherits the campaign lease. The credential pipe closes before
    # Session or tools start, and the sanitized worker environment carries no key.
    argv = [
        sys.executable,
        "-m",
        "evals.project_metrics.worker",
        str(slot.folder),
        str(directory),
        str(catalog),
    ]
    passed = (lease,)
    reader = None
    if script is not None:
        argv.append(str(script))
    if secret is not None:
        validate_key(secret)
        reader, writer = os.pipe()
        with os.fdopen(writer, "wb") as pipe:
            pipe.write(secret.encode("ascii"))
        argv.extend(("--credential-fd", str(reader)))
        passed = (*passed, reader)
    try:
        process = subprocess.Popen(
            argv,
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={
                "HOME": str(Path.home()),
                "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                "LANG": "C.UTF-8",
                "PYTHONNOUSERSITE": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
            },
            pass_fds=passed,
            start_new_session=True,
        )
    finally:
        if reader is not None:
            os.close(reader)
    try:
        return "finished" if process.wait(timeout=case.root_timeout_seconds + 30) == 0 else "lost"
    except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()
        if isinstance(exc, KeyboardInterrupt):
            raise
        return "timeout"


def export_delivery(folder: Path, worker: WorkerResult) -> Delivery:
    path = folder / "delivery.json"
    if path.exists():
        delivery = read(path, Delivery)
        if delivery != worker.delivery:
            raise ValueError("delivery differs from the worker's terminal artifact")
        return delivery
    candidate = folder / "candidate"
    submission = folder / "submission"
    delivery = worker.delivery
    if delivery_identity(candidate, worker.answer) != delivery:
        raise ValueError("candidate changed after the worker's terminal snapshot")
    if delivery.supported:
        if not submission.exists():
            with tempfile.TemporaryDirectory(prefix=".export-", dir=folder) as temporary:
                staged = Path(temporary) / "submission"
                shutil.copytree(candidate, staged, symlinks=True)
                if delivery_identity(staged, worker.answer) != delivery:
                    raise ValueError("candidate changed while exporting delivery")
                staged.rename(submission)
                sync_directory(folder)
        if delivery_identity(submission, worker.answer) != delivery:
            raise ValueError("export differs from the settled candidate")
    publish(path, delivery)
    return delivery


def verify(
    slot: Slot, frozen: FrozenCampaign, case, worker: WorkerResult, *, recheck_of=None
) -> Verification:
    folder = slot.folder
    delivery = export_delivery(folder, worker)
    submission = folder / "submission"
    if delivery.supported and delivery_identity(submission, worker.answer) != delivery:
        raise ValueError("settled delivery digest changed")
    if (
        recheck_of is not None
        and delivery.artifact_sha256 != slot.sealed.result.final_artifact_sha256
    ):
        raise ValueError("reverification would grade a different artifact")
    checks = folder / "checks"
    checks.mkdir(exist_ok=True)
    attempt = checks / f"{len(list(checks.iterdir())) + 1:04d}"
    attempt.mkdir()
    started = now()
    if not delivery.supported:
        verdict = Grade(
            verdict="fail", reason="unsupported_artifact", artifact_sha256=delivery.artifact_sha256
        )
    else:
        try:
            with tempfile.TemporaryDirectory(prefix="starter-", dir=attempt) as temporary:
                starter = Path(temporary) / "fixture"
                prepare(case, starter)
                verdict = grade(
                    case, submission, starter, attempt / "evidence", answer=worker.answer
                )
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            verdict = Grade(
                verdict="grader_error",
                reason="verification_failed",
                artifact_sha256=delivery.artifact_sha256,
            )
    if verdict.artifact_sha256 != delivery.artifact_sha256:
        raise ValueError("verifier evaluated a different artifact")
    frozen_case = next(item for item in frozen.spec.cases if item.case_id == case.case_id)
    record = Verification(
        key=slot.admission.key,
        campaign_sha256=frozen.sha256,
        grader_sha256=frozen_case.grader_sha256,
        artifact_sha256=delivery.artifact_sha256,
        grade=verdict,
        timing=measure("external_grader", uuid4().hex, started),
        recheck_of=recheck_of,
    )
    publish(attempt / "grade.json", record)
    return record


def _interrupted_ledger(folder: Path) -> TaskRequestLedger | None:
    identity_path = folder / "worker-identity.json"
    if not identity_path.exists():
        return None
    identity = read(identity_path, WorkerIdentity)
    try:
        with OperationalStore(folder / "state").open(StoreOpenMode.READ_ONLY) as store:
            journal = SqliteOperationalJournal(store)
            session = journal.get_session(identity.workspace_id, identity.session_id)
            if session and session.current_task_run_id:
                return journal.accounting.root_task(
                    identity.workspace_id, session.current_task_run_id
                )
    except StorageError:
        # Preserve any completed-turn export and retain the full reservation.
        return None
    return None


def _collect(folder: Path, worker: WorkerResult | None):
    paths = [folder / f"turn-{index}.json" for index in range(2)]
    ledgers = [(path, read(path, TaskRequestLedger)) for path in paths if path.exists()]
    if worker is not None and (
        [path for path, _ in ledgers] != paths[: worker.turns]
        or any(row.root_task_run_id != worker.root_task_id for _, row in ledgers)
    ):
        raise ValueError("worker terminal record has incomplete or wrong root accounting")
    if worker is None:
        recovered = folder / "interrupted-ledger.json"
        if not recovered.exists():
            ledger = _interrupted_ledger(folder) or (ledgers[-1][1] if ledgers else None)
            if ledger is not None:
                publish(
                    recovered,
                    ledger.model_copy(
                        update={
                            "inventory_complete": False,
                            "task_timing": None,
                            "delivered_at": None,
                            "execution_timing_complete": False,
                        }
                    ),
                )
        if recovered.exists():
            ledger = read(recovered, TaskRequestLedger)
            if ledger.inventory_complete or ledger.task_timing is not None:
                raise ValueError("interrupted ledger overstates its evidence coverage")
            ledgers.append((recovered, ledger))
    if not ledgers:
        return None, ()
    ledger = ledgers[-1][1]
    refs = tuple(
        ArtifactRef(artifact_id=path.name, sha256=digest(path.read_bytes())) for path, _ in ledgers
    )
    return ledger, refs


def seal(
    slot: Slot, frozen: FrozenCampaign, case, *, worker_exit=None, started=None
) -> SealedTrial:
    folder = slot.folder
    worker_path = folder / "worker.json"
    worker = read(worker_path, WorkerResult) if worker_path.exists() else None
    if worker and worker.key != slot.admission.key:
        raise ValueError("worker output belongs to another trial")
    ledger, refs = _collect(folder, worker)
    accounting = rollup(ledger) if ledger else None
    pricing = price_task(ledger, frozen.price) if ledger and frozen.price else None
    timings = list(worker.timing) if worker else []
    timings.append(
        accounting.task_wall
        if accounting
        else TimeMeasurement(scope="task_wall", completeness="unavailable")
    )
    evidence = {}
    if worker:
        check = next((item for item in slot.verifications if item.recheck_of is None), None)
        check = check or verify(slot, frozen, case, worker)
        timings.append(check.timing)
        evidence = {
            "grader_verdict": check.grade.verdict,
            "final_artifact_sha256": check.artifact_sha256,
            "graded_artifact_sha256": check.artifact_sha256,
            "grader_sha256": check.grader_sha256,
            "grader_evidence_sha256": digest(check.model_dump(mode="json")),
            "scope_ok": None
            if check.grade.verdict == "grader_error"
            else check.grade.reason not in {"out_of_scope", "unsupported_artifact"},
        }
        refs = (
            *refs,
            *(
                ArtifactRef(artifact_id=name, sha256=digest((folder / name).read_bytes()))
                for name in ("worker.json", "delivery.json")
            ),
        )
    if started is not None:
        timings.append(measure("trial_wall", uuid4().hex, started))
    else:
        timings.append(
            TimeMeasurement(
                scope="trial_wall",
                completeness="unavailable",
                started_at_utc=slot.admission.started_at,
            )
        )
    termination = worker.termination if worker else "timeout" if worker_exit == "timeout" else None
    if (
        worker
        and accounting
        and (
            len(accounting.requests) > case.request_limit
            or (
                accounting.task_wall.seconds is not None
                and accounting.task_wall.seconds > case.root_timeout_seconds
            )
        )
    ):
        termination = (
            "budget_exhausted" if len(accounting.requests) > case.request_limit else "timeout"
        )
    failure_causes = (
        ("harness",)
        if worker is None or evidence.get("grader_verdict") == "grader_error"
        else ("budget",)
        if termination == "budget_exhausted"
        else ("cancelled",)
        if termination == "cancelled"
        else ("agent",)
        if termination in {"timeout", "failed"}
        else ()
    )
    if pricing:
        valuation = folder / "valuation.json"
        if not valuation.exists():
            publish(valuation, pricing)
        if read(valuation, type(pricing)) != pricing:
            raise ValueError("stored valuation differs from root request facts")
        refs = (
            *refs,
            ArtifactRef(
                artifact_id="valuation.json",
                sha256=digest((folder / "valuation.json").read_bytes()),
            ),
        )
    transport_path = folder / "transport.json"
    if frozen.mode in {*LIVE_MODES, "codex-relay"} and transport_path.exists():
        read(transport_path, RelayTransport if frozen.mode == "codex-relay" else PilotTransport)
        refs = (
            *refs,
            ArtifactRef(artifact_id="transport.json", sha256=digest(transport_path.read_bytes())),
        )
    result = TrialResult(
        key=slot.admission.key,
        campaign_sha256=frozen.spec.sha256,
        root_task_id=ledger.root_task_run_id if ledger else None,
        execution_status="finished" if worker else "interrupted",
        termination=termination,
        assistance=() if worker else None,
        failure_causes=failure_causes,
        within_limits=termination not in {"budget_exhausted", "timeout"} if worker else None,
        timing=tuple(timings),
        request_inventory_complete=ledger.inventory_complete if ledger else False,
        requests=accounting.requests if accounting else (),
        costs=(pricing.estimate,) if pricing else (),
        artifacts=refs,
        **({"grader_verdict": "not_evaluated"} | evidence),
    )
    sealed = SealedTrial.seal(result)
    publish(folder / "result.json", sealed)
    return sealed


def execute(
    directory: Path,
    frozen: FrozenCampaign,
    cards,
    catalog: Path,
    script: Path | None,
    *,
    resume: bool,
    lease: int,
    secret: str | None = None,
) -> None:
    by_id = {card.case_id: card for card in cards}
    slots = inspect(directory, frozen)
    if slots and not resume:
        raise ValueError("campaign already has admissions; use resume")
    for key in frozen.spec.schedule:
        seal_receipt = directory / "seals" / f"{key.trial_id}.json"
        slot = slots.get(key)
        case = by_id[key.case_id]
        if slot is not None:
            if slot.sealed is None:
                receipt = directory / "admissions" / f"{key.trial_id}.json"
                if not receipt.exists():
                    publish(receipt, slot.admission)
                sealed = seal(slot, frozen, case)
                publish(seal_receipt, SealReceipt(result_sha256=sealed.sha256))
                slots = inspect(directory, frozen)
            elif not seal_receipt.exists():
                publish(seal_receipt, SealReceipt(result_sha256=slot.sealed.sha256))
            continue
        if not can_admit(budget(slots, frozen), frozen.reservations[key.case_id]):
            break
        if pilot_stop_reason(slots, frozen):
            break
        if frozen.mode in LIVE_MODES and secret is None:
            raise PilotPreflightError("direct OpenAI API credential is missing")
        started = now()
        slot = admit(directory, frozen, key)
        worker_exit = run_worker(directory, slot, case, catalog, script, lease, secret=secret)
        sealed = seal(slot, frozen, case, worker_exit=worker_exit, started=started)
        publish(seal_receipt, SealReceipt(result_sha256=sealed.sha256))
        slots = inspect(directory, frozen)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in (
        "freeze",
        "prepare-pilot",
        "prepare-baseline",
        "preflight",
        "execute",
        "resume",
        "audit",
        "reverify",
    ):
        command = commands.add_parser(name)
        command.add_argument("directory", type=Path)
        if name != "audit":
            command.add_argument("--catalog", type=Path, default=CATALOG)
            command.add_argument("--qualification", type=Path, required=True)
            command.add_argument("--script", type=Path)
    freeze = commands.choices["freeze"]
    freeze.add_argument("--id", required=True)
    freeze.add_argument("--kind", choices=("diagnostic", "pilot", "baseline"), required=True)
    freeze.add_argument("--suite", choices=("all", "coding"), default="all")
    freeze.add_argument("--split", choices=("development", "holdout"), required=True)
    freeze.add_argument("--case", action="append", default=[])
    freeze.add_argument("--variant", action="append")
    freeze.add_argument("--repetitions", type=int, default=1)
    freeze.add_argument("--seed", type=int, default=20261108)
    freeze.add_argument("--campaign-tokens", type=int, required=True)
    freeze.add_argument("--campaign-usd", required=True)
    freeze.add_argument("--max-output-tokens", type=int, required=True)
    freeze.add_argument("--price", type=Path, default=DEFAULT_PRICE)
    pilot = commands.choices["prepare-pilot"]
    pilot.add_argument("--id", required=True)
    pilot.add_argument("--approved-plan", type=Path, required=True)
    baseline = commands.choices["prepare-baseline"]
    baseline.add_argument("--id", required=True)
    baseline.add_argument("--approved-plan", type=Path, required=True)
    pilot.add_argument("--codex-cli", type=Path)
    pilot.add_argument("--codex-model-catalog", type=Path)
    pilot.add_argument("--continue-from", type=Path)

    for name in ("execute", "resume"):
        commands.choices[name].add_argument("--authorize-live-pilot", action="store_true")
        commands.choices[name].add_argument("--authorize-live-baseline", action="store_true")
        commands.choices[name].add_argument("--credential-file", type=Path)
    commands.choices["audit"].add_argument("--require-complete", action="store_true")
    commands.choices["reverify"].add_argument("--trial", required=True)
    return parser


def main() -> int:
    parser = _parser()
    args = parser.parse_args()
    os.umask(0o077)
    try:
        directory = campaign_directory(args.directory)
        if args.command == "audit":
            frozen = open_campaign(directory)
            result = audit(frozen, inspect(directory, frozen))
        else:
            catalog = private_path(args.catalog)
            script = private_path(args.script) if args.script else None
            script_sha = digest(script.read_bytes()) if script else None
            qualifications = read_qualifications(private_path(args.qualification))
            if args.command == "freeze":
                frozen = build_campaign(
                    args.id,
                    Selection(
                        suite=args.suite,
                        split=args.split,
                        case_ids=tuple(args.case),
                        repetitions=args.repetitions,
                        seed=args.seed,
                    ),
                    tuple(args.variant or ["morrow"]),
                    mode="scripted" if script else "real-plan",
                    kind=args.kind,
                    limits=Limits(
                        campaign_tokens=args.campaign_tokens,
                        campaign_usd=Money(currency="USD", amount=args.campaign_usd),
                        max_output_tokens=args.max_output_tokens,
                    ),
                    price=read(args.price, PriceSnapshot),
                    catalog=catalog,
                    qualifications=qualifications,
                    script_sha256=script_sha,
                )
            elif args.command in {"prepare-pilot", "prepare-baseline"}:
                approved = open_campaign(campaign_directory(args.approved_plan))
                if args.command == "prepare-baseline":
                    frozen = prepare_baseline(args.id, approved, catalog, qualifications)
                else:
                    if args.codex_model_catalog and not args.codex_cli:
                        raise ValueError("Codex catalog requires the Codex relay")
                    relay = (
                        identify(args.codex_cli, args.codex_model_catalog)
                        if args.codex_cli
                        else None
                    )
                    if relay:
                        verify_relay(relay)
                    continuation = None
                    remaining = ()
                    if args.continue_from:
                        prior_dir = campaign_directory(args.continue_from)
                        prior = open_campaign(prior_dir)
                        slots = inspect(prior_dir, prior)
                        if (
                            not relay
                            or prior.mode != "codex-relay"
                            or prior.approved_plan_sha256 != approved.sha256
                            or not slots
                            or any(slot.sealed is None for slot in slots.values())
                        ):
                            raise ValueError(
                                "continuation requires sealed prior Codex Pilot evidence"
                            )
                        earlier = (
                            read(
                                prior_dir / "continuation.json", ContinuationReceipt
                            ).attempted_cases
                            if prior.continuation_from_sha256
                            else ()
                        )
                        continuation = ContinuationReceipt(
                            parent_manifest_sha256=prior.sha256,
                            attempted_cases=(
                                *earlier,
                                *(key.case_id for key in prior.spec.schedule if key in slots),
                            ),
                        )
                        remaining = tuple(
                            key.case_id for key in prior.spec.schedule if key not in slots
                        )
                        if not remaining:
                            raise ValueError("prior Pilot has no unstarted cases")
                    frozen = prepare_pilot(
                        args.id,
                        approved,
                        catalog,
                        qualifications,
                        relay=relay,
                        continuation_from_sha256=continuation.parent_manifest_sha256
                        if continuation
                        else None,
                        remaining_cases=remaining,
                    )
            else:
                frozen = open_campaign(directory)
            cards = preflight(frozen, catalog, qualifications, script_sha)
            if script:
                read_script(script, frozen)
            if args.command in {"freeze", "prepare-pilot", "prepare-baseline"}:
                create(directory, frozen)
                if args.command in {"prepare-pilot", "prepare-baseline"}:
                    publish(directory / "approved-plan.json", approved)
                    if args.command == "prepare-pilot" and continuation:
                        publish(directory / "continuation.json", continuation)
            if args.command in {"freeze", "prepare-pilot", "prepare-baseline", "preflight"}:
                result = plan(frozen, cards)
            else:
                if frozen.mode == "real-plan":
                    raise ValueError("prepare a live Pilot from the approved plan before execution")
                if frozen.mode == "scripted" and script is None:
                    raise ValueError("script is required for a diagnostic campaign")
                secret = None
                if frozen.mode in LIVE_MODES and args.command != "reverify":
                    authorized = (
                        args.authorize_live_pilot
                        if frozen.mode == "live-pilot"
                        else args.authorize_live_baseline
                    )
                    if not authorized:
                        raise PilotPreflightError(
                            "live execution requires its matching explicit authorization flag"
                        )
                    path = private_path(args.credential_file) if args.credential_file else None
                    secret = credential(path)
                    asyncio.run(verify_access(secret, frozen.price.model_snapshot))
                if frozen.mode == "codex-relay" and args.command != "reverify":
                    if not args.authorize_live_pilot:
                        raise PilotPreflightError(
                            "Codex Pilot requires the explicit authorization flag"
                        )
                    verify_relay(frozen.relay)
                with campaign_lease(directory) as lease:
                    if args.command == "reverify":
                        slots = inspect(directory, frozen)
                        slot = next(
                            (item for key, item in slots.items() if key.trial_id == args.trial),
                            None,
                        )
                        if (
                            slot is None
                            or slot.sealed is None
                            or slot.sealed.result.grader_verdict != "grader_error"
                        ):
                            raise ValueError("reverify requires a sealed grader error")
                        worker = read(slot.folder / "worker.json", WorkerResult)
                        case = next(
                            card for card in cards if card.case_id == slot.admission.key.case_id
                        )
                        result = verify(
                            slot, frozen, case, worker, recheck_of=slot.sealed.sha256
                        ).model_dump(mode="json")
                    else:
                        execute(
                            directory,
                            frozen,
                            cards,
                            catalog,
                            script,
                            resume=args.command == "resume",
                            lease=lease,
                            secret=secret,
                        )
                        result = audit(frozen, inspect(directory, frozen))
    except (PilotPreflightError, RelayUnavailable) as exc:
        parser.exit(2, f"{exc}\n")
    except ValidationError:
        parser.exit(2, "invalid frozen protocol or evidence schema\n")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        parser.exit(2, "campaign preflight or evidence validation failed\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.command == "reverify":
        return 0 if result["grade"]["verdict"] != "grader_error" else 1
    if args.command in {"execute", "resume"} or getattr(args, "require_complete", False):
        return 0 if result["evidence_complete"] else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Append-only campaign evidence, admission accounting, and read-only audit."""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from decimal import Context, Decimal, localcontext
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field, model_validator

from ._identity import digest
from .campaign import LIVE_MODES, FrozenCampaign, Reservation, validate_approval
from .common import _validated_results
from .contracts import (
    Count,
    Identifier,
    Money,
    Record,
    SealedTrial,
    Sha256,
    TimeMeasurement,
    TrialKey,
)
from .qualification import Grade, file_manifest


class Admission(Record):
    key: TrialKey
    campaign_sha256: Sha256
    reservation: Reservation
    started_at: AwareDatetime


class SealReceipt(Record):
    result_sha256: Sha256


class Delivery(Record):
    artifact_sha256: Sha256
    supported: bool


def delivery_identity(workspace: Path, answer: str | None) -> Delivery:
    if workspace.is_symlink() or not workspace.is_dir():
        raise ValueError("settled delivery is not a directory")
    try:
        files = file_manifest(workspace)
    except ValueError:
        return Delivery(artifact_sha256=digest(None), supported=False)
    return Delivery(artifact_sha256=digest({"files": files, "answer": answer}), supported=True)


class WorkerIdentity(Record):
    workspace_id: Identifier
    session_id: Identifier


class WorkerResult(Record):
    key: TrialKey
    root_task_id: Identifier
    termination: Literal["delivered", "failed", "timeout", "cancelled", "budget_exhausted"]
    turns: int = Field(ge=1, le=2)
    answer: str | None
    delivery: Delivery
    timing: tuple[TimeMeasurement, ...]


class PilotTransport(Record):
    dispatched: Count
    priced: Count
    known_tokens: Count | None
    known_usd: str | None
    stop_reason: (
        Literal[
            "unknown_exposure",
            "request_limit",
            "wire_mismatch",
            "input_limit",
            "price_expired",
            "reported_limit_exceeded",
        ]
        | None
    )
    unknown_reason: (
        Literal[
            "response_unsettled",
            "route_mismatch",
            "missing_final_usage",
            "usage_exceeds_cap",
            "unpriced_usage",
        ]
        | None
    )

    @model_validator(mode="after")
    def validate_coverage(self):
        if self.priced > self.dispatched or bool(self.unknown_reason) != (
            self.priced != self.dispatched
        ):
            raise ValueError("invalid Pilot dispatch coverage")
        if any(
            (value is not None) != bool(self.priced)
            for value in (self.known_tokens, self.known_usd)
        ):
            raise ValueError("invalid Pilot cost evidence")
        if self.known_usd is not None:
            Money(currency="USD", amount=self.known_usd)
        return self


class RelayTransport(Record):
    dispatched: Count
    measured: Count
    known_tokens: Count | None
    stop_reason: Identifier | None
    unknown_reason: Literal["unsettled_relay_turn"] | None
    receipts_sha256: Sha256

    @model_validator(mode="after")
    def validate_coverage(self):
        if self.measured > self.dispatched or bool(self.unknown_reason) != (
            self.measured != self.dispatched
        ):
            raise ValueError("invalid Codex relay dispatch coverage")
        if bool(self.measured) != (self.known_tokens is not None):
            raise ValueError("invalid Codex relay token evidence")
        return self


class ContinuationReceipt(Record):
    parent_manifest_sha256: Sha256
    attempted_cases: tuple[Identifier, ...]


class Verification(Record):
    key: TrialKey
    campaign_sha256: Sha256
    grader_sha256: Sha256
    artifact_sha256: Sha256
    grade: Grade
    timing: TimeMeasurement
    recheck_of: Sha256 | None = None


def publish(path: Path, record: BaseModel) -> None:
    """Publish once, atomically, after all record bytes are durable."""
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".pending-") as handle:
        handle.write(record.model_dump_json(indent=2) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
        os.link(handle.name, path)
        sync_directory(path.parent)


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read(path: Path, record_type):
    if not path.is_file() or path.is_symlink():
        raise ValueError("evidence record missing or not a regular file")
    return record_type.model_validate_json(path.read_bytes())


def open_campaign(directory: Path) -> FrozenCampaign:
    frozen = read(directory / "campaign.json", FrozenCampaign)
    if frozen.mode in {*LIVE_MODES, "codex-relay"}:
        approved = read(directory / "approved-plan.json", FrozenCampaign)
        validate_approval(approved, frozen)
        if frozen.continuation_from_sha256 is not None:
            receipt = read(directory / "continuation.json", ContinuationReceipt)
            planned = {case.case_id for case in approved.spec.cases}
            attempted = set(receipt.attempted_cases)
            remaining = {case.case_id for case in frozen.spec.cases}
            if (
                receipt.parent_manifest_sha256 != frozen.continuation_from_sha256
                or not attempted
                or len(attempted) != len(receipt.attempted_cases)
                or attempted & remaining
                or attempted | remaining != planned
            ):
                raise ValueError("Codex continuation does not account for the authorized Pilot")

    return frozen


@dataclass(frozen=True)
class Slot:
    folder: Path
    admission: Admission
    sealed: SealedTrial | None
    verifications: tuple[Verification, ...]
    incomplete_verifications: int
    transport: PilotTransport | RelayTransport | None = None


def _check_verification(record: Verification, admission: Admission, frozen: FrozenCampaign) -> None:
    grader = next(
        case.grader_sha256 for case in frozen.spec.cases if case.case_id == record.key.case_id
    )
    if (
        record.key != admission.key
        or record.campaign_sha256 != frozen.sha256
        or record.grader_sha256 != grader
        or record.grade.artifact_sha256 != record.artifact_sha256
        or record.timing.scope != "external_grader"
    ):
        raise ValueError("verifier record does not bind to frozen evidence")


def inspect(directory: Path, frozen: FrozenCampaign) -> dict[TrialKey, Slot]:
    trials = directory / "trials"
    if not trials.is_dir() or trials.is_symlink():
        raise ValueError("trial directory missing or unsafe")
    receipts_dir = directory / "admissions"
    if not receipts_dir.is_dir() or receipts_dir.is_symlink():
        raise ValueError("admission inventory missing or unsafe")
    receipts = {path.stem: read(path, Admission) for path in receipts_dir.glob("*.json")}
    seals_dir = directory / "seals"
    if not seals_dir.is_dir() or seals_dir.is_symlink():
        raise ValueError("seal inventory missing or unsafe")
    seals = {path.stem: read(path, SealReceipt) for path in seals_dir.glob("*.json")}
    expected = {key.trial_id: key for key in frozen.spec.schedule}
    slots = {}
    for folder in sorted(trials.iterdir()):
        if not folder.is_dir() or folder.is_symlink() or folder.name not in expected:
            raise ValueError("unexpected or duplicate trial directory")
        admission = read(folder / "admission.json", Admission)
        if (
            admission.key != expected[folder.name]
            or admission.campaign_sha256 != frozen.sha256
            or admission.reservation != frozen.reservations[admission.key.case_id]
        ):
            raise ValueError("trial admission differs from frozen schedule")
        receipt = receipts.pop(folder.name, None)
        if receipt is not None and receipt != admission:
            raise ValueError("trial and campaign admission records differ")
        result_path = folder / "result.json"
        sealed = read(result_path, SealedTrial) if result_path.exists() else None
        seal_receipt = seals.pop(folder.name, None)
        if seal_receipt is not None and (
            sealed is None or sealed.sha256 != seal_receipt.result_sha256
        ):
            raise ValueError("sealed result is missing or differs from its receipt")
        if sealed is not None and (receipt is None or sealed.result.key != admission.key):
            raise ValueError("sealed result belongs to another trial directory")
        checks = []
        incomplete = 0
        checks_dir = folder / "checks"
        if checks_dir.exists():
            if not checks_dir.is_dir() or checks_dir.is_symlink():
                raise ValueError("invalid verification directory")
            for check in sorted(checks_dir.iterdir()):
                if not check.is_dir() or check.is_symlink():
                    raise ValueError("invalid verification attempt")
                check_path = check / "grade.json"
                if not check_path.exists():
                    incomplete += 1
                    continue
                record = read(check_path, Verification)
                if record.key != admission.key:
                    raise ValueError("verification belongs to another trial directory")
                _check_verification(record, admission, frozen)
                delivery = read(folder / "delivery.json", Delivery)
                if record.artifact_sha256 != delivery.artifact_sha256:
                    raise ValueError("verification differs from the settled delivery")
                if record.recheck_of is not None and (
                    sealed is None
                    or sealed.result.grader_verdict != "grader_error"
                    or record.recheck_of != sealed.sha256
                    or record.artifact_sha256 != sealed.result.final_artifact_sha256
                ):
                    raise ValueError("reverification must reference a sealed grader error")
                checks.append(record)
        if sealed is not None:
            for ref in sealed.result.artifacts:
                path = folder / ref.artifact_id
                if (
                    not path.is_file()
                    or path.is_symlink()
                    or digest(path.read_bytes()) != ref.sha256
                ):
                    raise ValueError("sealed evidence artifact digest mismatch")
            outcome = sealed.result
            if outcome.grader_evidence_sha256 is not None and not any(
                check.recheck_of is None
                and check.grade.verdict == outcome.grader_verdict
                and check.artifact_sha256 == outcome.final_artifact_sha256
                and digest(check.model_dump(mode="json")) == outcome.grader_evidence_sha256
                for check in checks
            ):
                raise ValueError("sealed result has no matching verifier evidence")
        transport = (
            read(
                folder / "transport.json",
                RelayTransport if frozen.mode == "codex-relay" else PilotTransport,
            )
            if sealed
            and any(ref.artifact_id == "transport.json" for ref in sealed.result.artifacts)
            else None
        )
        if isinstance(transport, RelayTransport):
            receipt_dir = folder / "relay-receipts"
            if not receipt_dir.is_dir() or receipt_dir.is_symlink():
                raise ValueError("missing Codex relay receipts")
            actual = digest(
                {path.name: digest(path.read_bytes()) for path in receipt_dir.glob("*.json")}
            )
            if actual != transport.receipts_sha256:
                raise ValueError("Codex relay receipts differ from sealed evidence")
        slots[admission.key] = Slot(folder, admission, sealed, tuple(checks), incomplete, transport)
    if receipts or seals or set(slots) != set(frozen.spec.schedule[: len(slots)]):
        raise ValueError("admission inventory has missing or out-of-order trial rows")
    _validated_results(frozen.spec, [slot.sealed for slot in slots.values() if slot.sealed])
    return slots


def pilot_exposure(slot: Slot, known_tokens: int, known_usd: Decimal) -> bool:
    result = slot.sealed.result if slot.sealed else None
    transport = slot.transport
    return (
        result is None
        or not isinstance(transport, PilotTransport)
        or transport.unknown_reason is not None
        or transport.dispatched != len(result.requests)
        or (transport.known_tokens or 0) != known_tokens
        or Decimal(transport.known_usd or "0") != known_usd
    )


def _relay_budget(slots: dict[TrialKey, Slot], frozen: FrozenCampaign) -> dict:
    charged = 0
    known = []
    unresolved = []
    for key, slot in slots.items():
        row = slot.sealed.result if slot.sealed else None
        evidence = slot.transport
        measured = (
            [item.known_tokens for item in row.requests if item.known_tokens is not None]
            if row
            else []
        )
        journal_tokens = sum(measured)
        if isinstance(evidence, RelayTransport) and evidence.known_tokens is not None:
            measured = [max(journal_tokens, evidence.known_tokens)]
        known.extend(measured)
        used = sum(measured)
        complete = (
            row is not None
            and row.execution_status == "finished"
            and row.usage_completeness == "complete"
            and isinstance(evidence, RelayTransport)
            and evidence.unknown_reason is None
            and evidence.dispatched == len(row.requests)
            and (evidence.known_tokens or 0) == journal_tokens
        )
        if complete:
            charged += used
        else:
            charged += max(used, slot.admission.reservation.tokens)
            unresolved.append(key.trial_id)
    return {
        "charged_tokens": charged,
        "charged_usd": None,
        "known_tokens_lower_bound": sum(known) if known else None,
        "known_usd_lower_bound": None,
        "remaining_tokens": frozen.limits.campaign_tokens - charged,
        "remaining_usd": None,
        "unknown_exposure": sorted(unresolved),
        "monetary_status": "codex_subscription_cost_unavailable",
    }


def budget(slots: dict[TrialKey, Slot], frozen: FrozenCampaign) -> dict:
    if frozen.mode == "codex-relay":
        return _relay_budget(slots, frozen)
    tokens = 0
    known_token_total = 0
    has_known_tokens = False
    has_known_usd = False
    unknown = []
    with localcontext(Context(prec=64)):
        usd = Decimal(0)
        known_usd = Decimal(0)
        for slot in slots.values():
            result = slot.sealed.result if slot.sealed is not None else None
            hold = slot.admission.reservation
            cost = (
                next(
                    (
                        cost
                        for cost in result.costs
                        if cost.scope == "product_model" and cost.source == "rate_card_estimate"
                    ),
                    None,
                )
                if result is not None
                else None
            )
            known_tokens = sum(row.known_tokens or 0 for row in result.requests) if result else 0
            bound = (
                sum(
                    (Decimal(row.amount) for row in cost.known_amounts if row.currency == "USD"),
                    Decimal(0),
                )
                if cost
                else Decimal(0)
            )
            known_token_total += known_tokens
            has_known_tokens |= result is not None and (
                result.usage_completeness == "complete"
                or any(row.known_tokens is not None for row in result.requests)
            )
            known_usd += bound
            has_known_usd |= cost is not None and any(
                row.currency == "USD" for row in cost.known_amounts
            )
            if (
                result is None
                or result.execution_status != "finished"
                or result.usage_completeness != "complete"
                or cost is None
                or cost.completeness != "complete"
                or (frozen.mode in LIVE_MODES and pilot_exposure(slot, known_tokens, bound))
            ):
                unknown.append(slot.admission.key.trial_id)
                tokens += max(known_tokens, hold.tokens)
                usd += max(bound, Decimal(hold.usd.amount))
            else:
                tokens += known_tokens
                usd += bound
        return {
            "charged_tokens": tokens,
            "charged_usd": format(usd, "f"),
            "known_tokens_lower_bound": known_token_total if has_known_tokens else None,
            "known_usd_lower_bound": format(known_usd, "f") if has_known_usd else None,
            "remaining_tokens": frozen.limits.campaign_tokens - tokens,
            "remaining_usd": format(Decimal(frozen.limits.campaign_usd.amount) - usd, "f"),
            "unknown_exposure": sorted(unknown),
        }


def can_admit(current: dict, reservation: Reservation) -> bool:
    return (
        not current["unknown_exposure"]
        and current["remaining_tokens"] >= reservation.tokens
        and (
            reservation.usd is None
            or Decimal(current["remaining_usd"]) >= Decimal(reservation.usd.amount)
        )
    )


def pilot_stop_reason(slots: dict[TrialKey, Slot], frozen: FrozenCampaign) -> str | None:
    if frozen.mode not in {*LIVE_MODES, "codex-relay"}:
        return None
    completed = [slots[key] for key in frozen.spec.schedule if key in slots and slots[key].sealed]
    for slot in completed:
        if slot.transport and slot.transport.stop_reason in {
            "wire_mismatch",
            "input_limit",
            "price_expired",
        }:
            return slot.transport.stop_reason
    if len(completed) >= 2 and all(
        slot.sealed.result.termination == "failed" for slot in completed[-2:]
    ):
        return "repeated_execution_failure"
    return None


def audit(frozen: FrozenCampaign, slots: dict[TrialKey, Slot]) -> dict:
    rows = []
    for key in frozen.spec.schedule:
        slot = slots.get(key)
        result = slot.sealed.result if slot and slot.sealed else None
        if result is not None and result.final_artifact_sha256 is not None:
            worker = read(slot.folder / "worker.json", WorkerResult)
            delivery = read(slot.folder / "delivery.json", Delivery)
            if (
                delivery != worker.delivery
                or delivery.artifact_sha256 != result.final_artifact_sha256
                or (
                    delivery.supported
                    and delivery_identity(slot.folder / "submission", worker.answer) != delivery
                )
            ):
                raise ValueError("settled delivery digest changed")
        rechecks = (
            [check for check in slot.verifications if check.recheck_of is not None] if slot else []
        )
        resolved = {
            check.grade.verdict for check in rechecks if check.grade.verdict != "grader_error"
        }
        rows.append(
            {
                **key.model_dump(mode="json"),
                "trial_id": key.trial_id,
                "status": result.execution_status
                if result
                else "pending_recovery"
                if slot
                else "unstarted",
                "result_sha256": slot.sealed.sha256 if result else None,
                "original_verdict": result.grader_verdict if result else None,
                "termination": result.termination if result else None,
                "autonomy": result.autonomy if result else None,
                "usage": result.usage_completeness if result else "unavailable",
                "product_cost": next(
                    (
                        item.completeness
                        for item in result.costs
                        if item.source == "rate_card_estimate"
                    ),
                    "unavailable",
                )
                if result
                else "unavailable",
                "effective_verifier_verdict": next(iter(resolved))
                if len(resolved) == 1
                else result.grader_verdict
                if result
                else None,
                "reverifications": [
                    {
                        "sha256": digest(check.model_dump(mode="json")),
                        "verdict": check.grade.verdict,
                    }
                    for check in rechecks
                ],
                "incomplete_verifications": slot.incomplete_verifications if slot else 0,
                **(
                    {
                        "pilot_transport": slot.transport.model_dump(mode="json")
                        if slot and slot.transport
                        else None
                    }
                    if frozen.mode in {*LIVE_MODES, "codex-relay"}
                    else {}
                ),
            }
        )
    sealed = sum(row["result_sha256"] is not None for row in rows)
    current = budget(slots, frozen)
    next_key = next((key for key in frozen.spec.schedule if key not in slots), None)
    return {
        "campaign_id": frozen.spec.campaign_id,
        "campaign_sha256": frozen.sha256,
        "suite": frozen.selection.suite,
        "case_ids": [case.case_id for case in frozen.spec.cases],
        "planned_trials": len(rows),
        "sealed_trials": sealed,
        "missing_trials": [row["trial_id"] for row in rows if row["result_sha256"] is None],
        "scope_complete": sealed == len(rows),
        "next_unstarted_trial_id": next_key.trial_id if next_key else None,
        "admission_blocker": (
            "unknown_exposure"
            if current["unknown_exposure"]
            else "insufficient_budget"
            if next_key and not can_admit(current, frozen.reservations[next_key.case_id])
            else pilot_stop_reason(slots, frozen)
        ),
        "evidence_complete": not current["unknown_exposure"]
        and all(
            row["status"] == "finished" and row["effective_verifier_verdict"] in {"pass", "fail"}
            for row in rows
        ),
        "budget": current,
        "trials": rows,
    }

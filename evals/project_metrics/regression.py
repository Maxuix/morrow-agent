"""Immutable baseline registration and predeclared candidate gates. Never calls a model."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Literal

from pydantic import ValidationError, model_validator

from ._identity import digest
from .campaign import campaign_directory, private_path
from .comparison import POLICY_VERSION, ComparisonPlan, compare, differences, freeze_comparison
from .contracts import Identifier, Record, Sha256
from .qualification import HERE, load_cases
from .report import write_bundle
from .report_data import Evidence, report
from .trial_store import publish, read


class BaselineRegistration(Record):
    schema_version: Literal[1] = 1
    baseline_id: Identifier
    manifest_sha256: Sha256
    variant: Identifier
    report_sha256: Sha256
    acceptance: Literal["empirical_aa", "code_review"]
    acceptance_evidence_sha256: Sha256
    limitations: tuple[str, ...] = ()

    @model_validator(mode="after")
    def honest_review(self):
        if self.acceptance == "code_review" and not self.limitations:
            raise ValueError("code review registration must disclose unmeasured stability")
        return self

    @property
    def sha256(self):
        return digest(self.model_dump(mode="json"))


class CandidateGatePlan(Record):
    schema_version: Literal[1] = 1
    baseline_registration_sha256: Sha256
    comparison: ComparisonPlan


def _require_release_scope(campaign) -> None:
    catalog = HERE / "realtask" / "cases.json"
    approved = {
        card.case_id: card.sha256 for card in load_cases(catalog) if card.split == "holdout"
    }
    selected = {case.case_id: case.case_sha256 for case in campaign.spec.cases}
    selection = campaign.selection
    if (
        campaign.spec.kind != "baseline"
        or campaign.mode not in {"real-plan", "live-baseline"}
        or campaign.catalog_sha256 != digest(catalog.read_bytes())
        or selection.suite != "all"
        or selection.split != "holdout"
        or selection.repetitions != 3
        or (selection.case_ids and sorted(selection.case_ids) != sorted(approved))
        or selected != approved
        or any(
            variant.identity.dataset != campaign.catalog_sha256
            for variant in campaign.spec.variants
        )
        or any(case.split != "holdout" for case in campaign.spec.cases)
    ):
        raise ValueError(
            "release decisions require the complete approved holdout and three repeats"
        )


def _complete_primary(source: Evidence, variant: str) -> dict:
    _require_release_scope(source.campaign)
    data = report(source)
    stats = data["variants"].get(variant)
    if stats is None or not stats["data_complete"]:
        raise ValueError("registration requires a complete, measured holdout baseline")
    return data


def register(
    name: str,
    source: Evidence,
    variant: str,
    *,
    stability: tuple[ComparisonPlan, Evidence] | None = None,
    review: bytes | None = None,
) -> BaselineRegistration:
    data = _complete_primary(source, variant)
    if (stability is None) == (review is None):
        raise ValueError("choose independent A/A evidence or explicit code review acceptance")
    if review is not None:
        if not review.strip():
            raise ValueError("code review evidence is empty")
        method, proof = "code_review", digest(review)
    else:
        plan, repeated = stability
        _require_release_scope(repeated.campaign)
        result = compare(plan, source, repeated, release=True)
        if (
            plan.reference_variant != variant
            or plan.allowed_change is not None
            or result["comparison_type"] != "A/A"
            or result["status"] != "pass"
        ):
            raise ValueError("baseline stability requires a passing independent A/A audit")
        method, proof = "empirical_aa", digest(result)
    return BaselineRegistration(
        baseline_id=name,
        manifest_sha256=source.campaign.sha256,
        variant=variant,
        report_sha256=data["report_sha256"],
        acceptance=method,
        acceptance_evidence_sha256=proof,
        limitations=(
            "A/A implementation accepted by code review; empirical repeatability remains unmeasured.",
        )
        if review is not None
        else (),
    )


def validate_reference(registration: BaselineRegistration, source: Evidence) -> None:
    data = _complete_primary(source, registration.variant)
    if (registration.manifest_sha256, registration.report_sha256) != (
        source.campaign.sha256,
        data["report_sha256"],
    ):
        raise ValueError("registered baseline evidence changed")


def prepare_gate(
    registration: BaselineRegistration, reference: Evidence, candidate: Evidence, variant: str
):
    validate_reference(registration, reference)
    if candidate.slots or candidate.campaign.spec.kind != "baseline":
        raise ValueError("candidate gate must be frozen before any candidate admission")
    _require_release_scope(candidate.campaign)
    comparison = freeze_comparison(
        reference.campaign,
        registration.variant,
        candidate.campaign,
        variant,
        allow_subject_change=True,
    )
    if differences(comparison, reference.campaign, candidate.campaign):
        raise ValueError("candidate protocol is incomparable with the registered baseline")
    return CandidateGatePlan(
        baseline_registration_sha256=registration.sha256, comparison=comparison
    )


def evaluate_gate(plan, registration, reference, candidate):
    validate_reference(registration, reference)
    if (
        plan.baseline_registration_sha256 != registration.sha256
        or plan.comparison.policy != POLICY_VERSION
    ):
        raise ValueError("candidate gate differs from the registered baseline or policy")
    _require_release_scope(candidate.campaign)
    result = compare(plan.comparison, reference, candidate, release=True)
    return {
        **result,
        "baseline_registration_sha256": registration.sha256,
        "baseline_acceptance": registration.acceptance,
        "baseline_limitations": list(registration.limitations),
        "release_gate_passed": result["status"] == "pass",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    registration = commands.add_parser("register")
    registration.add_argument("reference", type=Path)
    registration.add_argument("output", type=Path)
    registration.add_argument("--id", required=True)
    registration.add_argument("--variant", required=True)
    acceptance = registration.add_mutually_exclusive_group(required=True)
    acceptance.add_argument("--accept-code-review", type=Path)
    acceptance.add_argument("--stability", type=Path)
    registration.add_argument("--stability-plan", type=Path)
    for name in ("prepare", "gate"):
        command = commands.add_parser(name)
        command.add_argument("registration", type=Path)
        command.add_argument("reference", type=Path)
        command.add_argument("candidate", type=Path)
        command.add_argument("output", type=Path)
    commands.choices["prepare"].add_argument("--candidate-variant", required=True)
    commands.choices["gate"].add_argument("--plan", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        reference = Evidence.load(campaign_directory(args.reference))
        destination = private_path(args.output)
        inputs = [campaign_directory(args.reference)]
        if args.command != "register":
            inputs.append(campaign_directory(args.candidate))
        if any(destination.is_relative_to(source) for source in inputs):
            raise ValueError("derived records must be outside their input campaigns")
        if args.command == "register":
            if args.stability and not args.stability_plan:
                raise ValueError("empirical registration needs the predeclared A/A plan")
            value = register(
                args.id,
                reference,
                args.variant,
                review=private_path(args.accept_code_review).read_bytes()
                if args.accept_code_review
                else None,
                stability=(
                    read(private_path(args.stability_plan), ComparisonPlan),
                    Evidence.load(campaign_directory(args.stability)),
                )
                if args.stability
                else None,
            )
            publish(destination, value)
        else:
            registered = read(private_path(args.registration), BaselineRegistration)
            candidate = Evidence.load(inputs[1])
            if args.command == "prepare":
                publish(
                    destination,
                    prepare_gate(registered, reference, candidate, args.candidate_variant),
                )
            else:
                plan = read(private_path(args.plan), CandidateGatePlan)
                value = evaluate_gate(plan, registered, reference, candidate)
                write_bundle(destination, value, comparison=True)
                return 0 if value["release_gate_passed"] else 1
    except (OSError, ValueError, KeyError, TypeError, ValidationError):
        parser.exit(2, "baseline registration or candidate gate evidence validation failed\n")
    print(json.dumps({"command": args.command, "output": str(destination)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

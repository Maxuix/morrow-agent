"""Regrade an immutable historical code submission under a new, explicit grader version."""

from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path

from ._identity import digest
from .campaign import private_path
from .qualification import binding, environment_identity, grade, load_cases, prepare
from .qualify import CATALOG
from .trial_store import delivery_identity


def review(case, submission: Path, destination: Path, expected_artifact: str) -> dict:
    before = delivery_identity(submission, None)
    if not before.supported or before.artifact_sha256 != expected_artifact:
        raise ValueError("historical artifact identity differs")
    destination.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix="starter-", dir=destination) as work:
        starter = Path(work) / "fixture"
        prepare(case, starter)
        verdict = grade(case, submission, starter, destination / "grade")
    if (
        delivery_identity(submission, None) != before
        or verdict.artifact_sha256 != expected_artifact
    ):
        raise ValueError("historical submission changed during review")
    identity = binding(
        case, dataset_sha256=digest(CATALOG.read_bytes()), environment=environment_identity()
    )
    result = {
        "protocol": "historical-collection-review-v2",
        "case_id": case.case_id,
        "original_artifact_sha256": expected_artifact,
        "grader_binding": identity.model_dump(mode="json"),
        "grade": verdict.model_dump(mode="json"),
        "changes_historical_score": False,
    }
    (destination / "review.json").write_text(json.dumps(result, sort_keys=True, indent=2) + "\n")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case_id")
    parser.add_argument("submission", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--expected-artifact-sha256", required=True)
    args = parser.parse_args()
    try:
        case = next(c for c in load_cases(CATALOG) if c.case_id == args.case_id and c.base_commit)
        submission = private_path(args.submission)
        destination = private_path(args.destination)
        if destination.is_relative_to(submission):
            raise ValueError("review output must be outside the submission")
        value = review(case, submission, destination, args.expected_artifact_sha256)
    except (OSError, ValueError, StopIteration):
        parser.exit(2, "historical review identity or evidence validation failed\n")
    print(
        json.dumps(
            {
                "case_id": case.case_id,
                "verdict": value["grade"]["verdict"],
                "reason": value["grade"]["reason"],
            }
        )
    )
    return 0 if value["grade"]["verdict"] != "grader_error" else 1


if __name__ == "__main__":
    raise SystemExit(main())

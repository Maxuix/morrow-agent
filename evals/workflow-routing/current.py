"""Run or rescore the frozen workflow-c trial matrix using scripted Providers."""

import argparse
import asyncio
import json
import re
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

from current_contract import HERE, MANIFEST_FILES, VERSION, load_matrix
from current_score import score


def validate_manifest(record):
    metadata = record.get("manifest")
    if (
        not isinstance(metadata, dict)
        or metadata.get("version") != VERSION
        or metadata.get("mode") != "scripted"
        or metadata.get("workflow_mode") != "3"
        or type(metadata.get("tracked_worktree_clean")) is not bool
    ):
        raise ValueError("Expected a current-version scripted manifest")
    source = metadata.get("source_commit")
    if not isinstance(source, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", source):
        raise ValueError("Invalid source commit in manifest")

    digests = metadata.get("fixture_digests")
    if (
        not isinstance(digests, dict)
        or digests.keys() != set(MANIFEST_FILES)
        or any(
            not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            for digest in digests.values()
        )
    ):
        raise ValueError("Invalid manifest file digests")

    current = {name: sha256((HERE / name).read_bytes()).hexdigest() for name in MANIFEST_FILES}
    if any(digests[name] != current[name] for name in ("holdout.json", "current-v1.json")):
        raise ValueError("Manifest fixture digests differ from the frozen mapping")
    if digests == current:
        return

    # Historical evidence may predate a scorer change. Check its entire source tree projection.
    try:
        for name in MANIFEST_FILES:
            recorded = subprocess.check_output(
                ["git", "show", f"{source}:evals/workflow-routing/{name}"],
                cwd=HERE,
                stderr=subprocess.DEVNULL,
            )
            if sha256(recorded).hexdigest() != digests[name]:
                raise ValueError(f"Manifest digest mismatch for {name}")
    except (subprocess.CalledProcessError, OSError) as exc:
        raise ValueError(
            "Manifest digests could not be verified against its source commit"
        ) from exc


def read_results(path):
    records = []
    with path.open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON on line {line_number}") from exc
            if not isinstance(record, dict):
                raise ValueError(f"Expected a JSON object on line {line_number}")
            records.append(record)
    if not records:
        raise ValueError("Missing scripted manifest")
    validate_manifest(records[0])
    return records[1:]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--scripted-output", type=Path, help="Run offline and write one JSONL record per case"
    )
    mode.add_argument("--score", type=Path, help="Rescore a current-version JSONL file offline")
    args = parser.parse_args()
    try:
        matrix = load_matrix()
        if args.score:
            rows = read_results(args.score)
        else:
            from current_runner import run

            rows = asyncio.run(run(matrix, args.scripted_output))
        report = score([mapping for _, mapping in matrix], rows)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["result"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())

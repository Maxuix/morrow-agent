"""Replay an offline RealTask qualification bundle under the frozen local environment."""

from __future__ import annotations

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ._identity import digest
from .qualification import (
    HERE,
    binding,
    environment_identity,
    load_cases,
    qualify,
)

CATALOG = HERE / "realtask" / "cases.json"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path, help="new directory under the operator home")
    parser.add_argument("--case", action="append", default=[], help="optional case ID filter")
    parser.add_argument("--workers", type=int, choices=range(1, 9), default=4)
    args = parser.parse_args()
    destination = args.destination.expanduser().resolve()
    if not destination.is_relative_to(Path.home().resolve()):
        parser.error("qualification evidence must be under the operator home")
    all_cases = load_cases(CATALOG)
    selected = tuple(case for case in all_cases if not args.case or case.case_id in args.case)
    if args.case and set(args.case) != {case.case_id for case in selected}:
        parser.error("unknown case ID")
    dataset = digest(CATALOG.read_bytes())
    environment = environment_identity()
    destination.mkdir(parents=True)

    def replay(case):
        current = binding(case, dataset_sha256=dataset, environment=environment)
        folder = destination / case.case_id
        certificate = qualify(case, folder, current)
        (folder / "certificate.json").write_text(certificate.model_dump_json(indent=2) + "\n")
        print(f"{case.case_id} {'qualified' if certificate.qualified else 'excluded'}", flush=True)
        return certificate

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        certificates = tuple(pool.map(replay, selected))
    result = {
        "schema_version": 1,
        "dataset_sha256": dataset,
        "environment": environment,
        "environment_sha256": digest(environment),
        "full_catalog": selected == all_cases,
        "qualified": [record.case_id for record in certificates if record.qualified],
        "excluded": [record.case_id for record in certificates if not record.qualified],
        "certificates": [record.model_dump(mode="json") for record in certificates],
    }
    (destination / "qualification.json").write_text(json.dumps(result, indent=2) + "\n")
    return 0 if not result["excluded"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

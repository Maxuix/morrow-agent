"""Explicit fixed-tree M7 measurements. No models, project execution, or downloads.

PYTHONPATH=src:tests uv run python tests/measure_repository_context_m7.py EVIDENCE_DIR
"""

from __future__ import annotations

import io
import json
import resource
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

from fixtures.repository_context import materialize, scenarios
from measure_repository_context_m5 import measure as measure_large
from measure_repository_context_m5 import p95, service
from morrow.application.code_tools import _fit
from morrow.core.domain import canonical_json_bytes, sha256_digest


def elapsed(start):
    return (time.perf_counter_ns() - start) / 1_000_000


def output_budget(value):
    fitted = _fit(value, 7 * 1024)
    return {
        "service_bytes": len(canonical_json_bytes(value.model_dump(mode="json"))),
        "fitted_bytes": len(canonical_json_bytes(fitted.model_dump(mode="json"))),
        "fitted_budget_bytes": 7 * 1024,
        "fitted_items": len(fitted.items),
        "truncated": fitted.truncated,
        "budget_reason": fitted.budget_reason,
    }


def measure_retrieval(evidence):
    """Recheck disclosed golden positions without changing their denominators."""
    cases = {case.scenario_id: case for case in scenarios(include_holdout=True)}
    partitions = {}
    for prefix, partition in (("D", "development"), ("H", "holdout")):
        definitions, relations = cases[prefix + "09"], cases[prefix + "10"]
        with tempfile.TemporaryDirectory(prefix="morrow-m7-golden-") as temporary:
            root, _ = materialize(Path(temporary))
            code = service(root, None)
            hits, tests = [], []
            for query in definitions.actions[0]["queries"]:
                result = code.query(
                    "code_symbols", query=query["symbol"], path=query["path"], limit=5
                )
                golden = next(loc for loc in definitions.locations if loc.path == query["path"])
                rank, item = next(
                    (rank, item)
                    for rank, item in enumerate(result.items, 1)
                    if item.path == golden.path and item.start_line == golden.line
                )
                assert item.file_sha256 == sha256_digest((root / item.path).read_bytes())
                hits.append({"query": query, "rank": rank, "raw_sha256": item.file_sha256})
            for query, source_index in zip(
                relations.actions[1]["queries"], (0, 2, 4, 3), strict=True
            ):
                source = definitions.actions[0]["queries"][source_index]["path"]
                result = code.query(
                    "code_related_tests", path=source, symbol=query["symbol"], limit=5
                )
                golden = next(
                    loc
                    for loc in relations.locations
                    if loc.path == query["golden_path"] and loc.relation == "related_test"
                )
                rank, item = next(
                    (rank, item)
                    for rank, item in enumerate(result.items, 1)
                    if item.path == golden.path and item.start_line == golden.line
                )
                assert item.file_sha256 == sha256_digest((root / item.path).read_bytes())
                tests.append(
                    {
                        "query": query,
                        "rank": rank,
                        "reason": item.reason,
                        "precision": item.precision,
                    }
                )
            partitions[partition] = {
                "definitions": hits,
                "definition_hit_at_5": len(hits) / 6,
                "related_tests": tests,
                "related_test_hit_at_5": len(tests) / 4,
            }
    (evidence / "retrieval-metrics.json").write_text(
        json.dumps(
            {
                "scope": "Previously disclosed M0 goldens; no new blind evaluation",
                "partitions": partitions,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )


def cold(root, cache):
    code = service(root, cache)
    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    start = time.perf_counter_ns()
    result = code.query("code_symbols", query="*", limit=100)
    duration = elapsed(start)
    after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    multiplier = 1 if sys.platform == "darwin" else 1024
    return {
        "milliseconds": duration,
        "baseline_rss_bytes": before * multiplier,
        "peak_rss_bytes": after * multiplier,
        "rss_delta_bytes": (after - before) * multiplier,
        "scanned_files": result.scanned_files,
        "index_complete": result.index_complete,
        "total_candidates": result.total_candidates,
        "status": result.status,
        "diagnostics": [note.model_dump() for note in result.diagnostics],
        "omitted_diagnostic_count": result.omitted_diagnostic_count,
        "output": output_budget(result),
        "cache_bytes": cache.stat().st_size,
    }


def measure_morrow(evidence):
    workload_path = evidence / "morrow-workload.json"
    workload = json.loads(workload_path.read_text())
    commit = workload["source_commit"]
    archive = subprocess.check_output(["git", "archive", commit])
    with tempfile.TemporaryDirectory(prefix="morrow-m7-snapshot-") as temporary:
        parent = Path(temporary)
        root = parent / "source"
        root.mkdir()
        with tarfile.open(fileobj=io.BytesIO(archive)) as exported:
            exported.extractall(root, filter="data")
        inventory = service(root, None)
        notes = []
        paths = inventory._paths(".", None, notes)
        assert not notes
        manifest = {path: sha256_digest((root / path).read_bytes()) for path in paths}
        rows = []
        for index in range(workload["cold_runs"]):
            cache = parent / f"cold-{index}.sqlite3"
            result = subprocess.check_output(
                [sys.executable, __file__, "--cold-worker", str(root), str(cache)], text=True
            )
            rows.append(json.loads(result))
        code = service(root, cache)
        samples, queries = [], workload["queries"]
        by_language = {"python": [], "typescript": [], "tsx": []}
        selected = {}
        for index in range(workload["warmup"] + workload["repetitions"]):
            query = queries[index % len(queries)]
            start = time.perf_counter_ns()
            value = code.query(
                "code_symbols", query=query["symbol"], path=query["path"], limit=workload["limit"]
            )
            duration = elapsed(start)
            item = next(item for item in value.items if item.symbol == query["symbol"])
            assert item.file_sha256 == sha256_digest((root / item.path).read_bytes())
            selected[query["path"] + ":" + query["symbol"]] = {
                "engine": value.engine,
                "precision": value.precision,
                "status": value.status,
                "diagnostics": [note.code for note in value.diagnostics],
                "output": output_budget(value),
            }
            if index >= workload["warmup"]:
                samples.append(duration)
                language = (
                    "python"
                    if query["path"].endswith(".py")
                    else "tsx"
                    if query["path"].endswith(".tsx")
                    else "typescript"
                )
                by_language[language].append(duration)
        update = workload["update"]
        target = root / update["path"]
        original = target.read_bytes()
        changed = original.replace(update["old"].encode(), update["new"].encode())
        assert changed != original and len(changed) == len(original)
        updates = []
        for index in range(update["repetitions"]):
            code.invalidate(update["path"])
            raw = changed if index % 2 == 0 else original
            start = time.perf_counter_ns()
            target.write_bytes(raw)
            result = code.query(
                "code_symbols", path=update["path"], query="CodeQueryResult", limit=5
            )
            updates.append(elapsed(start))
            assert result.items[0].file_sha256 == sha256_digest(raw)
        assert target.read_bytes() == original
        record = {
            "scope": "M7 fixed tracked Morrow export; does not execute exported project",
            "source_commit": commit,
            "tree": subprocess.check_output(
                ["git", "rev-parse", commit + "^{tree}"], text=True
            ).strip(),
            "workload_sha256": sha256_digest(workload_path.read_bytes()),
            "eligible_source_files": len(paths),
            "source_bytes": sum((root / path).stat().st_size for path in paths),
            "source_manifest_sha256": sha256_digest(canonical_json_bytes(manifest)),
            "cold_runs": rows,
            "cold_median_ms": statistics.median(row["milliseconds"] for row in rows),
            "cold_disk_cache_flushed": False,
            "hot_samples_ms": samples,
            "hot_p95_ms": p95(samples),
            "hot_by_language": {
                key: {"samples_ms": values, "p95_ms": p95(values)}
                for key, values in by_language.items()
            },
            "update_samples_ms": updates,
            "update_p95_ms": p95(updates),
            "queries": selected,
            "threshold": "Descriptive Morrow measurements; original M0 gates apply only to frozen 10k corpus",
            "model_calls": 0,
        }
        (evidence / "morrow-performance.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2) + "\n"
        )
        print(
            json.dumps(
                {
                    key: record[key]
                    for key in (
                        "eligible_source_files",
                        "source_bytes",
                        "cold_median_ms",
                        "hot_p95_ms",
                        "update_p95_ms",
                    )
                },
                indent=2,
            )
        )


if __name__ == "__main__":
    if sys.argv[1] == "--cold-worker":
        print(json.dumps(cold(Path(sys.argv[2]), Path(sys.argv[3]))))
    elif sys.argv[1] == "--retrieval-only":
        measure_retrieval(Path(sys.argv[2]).resolve())
    else:
        destination = Path(sys.argv[1]).resolve()
        measure_large(destination / "large-performance.json")
        value = json.loads((destination / "large-performance.json").read_text())
        value["scope"] = "M7: unmodified M0 10k corpus and measurement protocol"
        (destination / "large-performance.json").write_text(
            json.dumps(value, ensure_ascii=False, indent=2) + "\n"
        )
        measure_morrow(destination)
        measure_retrieval(destination)

"""Explicit M5 index measurements, outside pytest collection; no model calls.

PYTHONPATH=src:tests uv run python tests/measure_repository_context_m5.py OUTPUT.json
"""

from __future__ import annotations

import json
import math
import platform
import resource
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from fixtures.repository_context import materialize_large, read_frozen
from morrow.core.domain import sha256_digest
from morrow.services.code_intelligence import WorkspaceCodeIntelligenceService
from morrow.services.files import WorkspaceFileService, WorkspacePathResolver


def service(root, cache):
    return WorkspaceCodeIntelligenceService(
        WorkspaceFileService(WorkspacePathResolver(root)), cache_path=cache
    )


def milliseconds(start):
    return (time.perf_counter_ns() - start) / 1_000_000


def p95(samples):
    return sorted(samples)[math.ceil(0.95 * len(samples)) - 1]


def cold(root, cache):
    code = service(root, cache)
    baseline = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    start = time.perf_counter_ns()
    result = code.query("code_symbols", query="*", limit=100)
    elapsed = milliseconds(start)
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    multiplier = 1 if sys.platform == "darwin" else 1024
    assert result.scanned_files == 10_000 and result.index_complete
    return {
        "milliseconds": elapsed,
        "scanned_files": result.scanned_files,
        "total_candidates": result.total_candidates,
        "baseline_rss_bytes": baseline * multiplier,
        "peak_rss_bytes": peak * multiplier,
        "rss_delta_bytes": (peak - baseline) * multiplier,
        "cache_bytes": cache.stat().st_size,
    }


def measure(output):
    spec = read_frozen("performance.json")
    with tempfile.TemporaryDirectory(prefix="morrow-m5-perf-") as temporary:
        parent = Path(temporary)
        root = materialize_large(parent)
        paths = tuple(path for path in root.rglob("*") if path.is_file())
        cold_runs = []
        for index in range(spec["measurement"]["cold_runs"]):
            cache = parent / f"cold-{index}.sqlite3"
            value = subprocess.check_output(
                [sys.executable, __file__, "--cold-worker", str(root), str(cache)], text=True
            )
            cold_runs.append(json.loads(value))
        code = service(root, cache)
        hot = spec["hot_query"]
        samples, languages = [], {language: [] for language in spec["languages"]}
        for index in range(hot["warmup"] + hot["repetitions"]):
            query = hot["queries"][index % len(hot["queries"])]
            start = time.perf_counter_ns()
            result = code.query(
                "code_symbols", query=query["symbol"], path=query["path"], limit=hot["limit"]
            )
            elapsed = milliseconds(start)
            assert result.items and result.items[0].symbol == query["symbol"]
            assert result.index_complete
            if index >= hot["warmup"]:
                samples.append(elapsed)
                languages[query["path"].split("/")[0]].append(elapsed)
        update = spec["single_file_update"]
        path = root / update["path"]
        original = path.read_text()
        changed = original.replace(update["old"], update["new"])
        assert original != changed and len(original.encode()) == len(changed.encode())
        updates = []
        for index in range(update["repetitions"]):
            code.invalidate(update["path"])
            start = time.perf_counter_ns()
            raw = (changed if index % 2 == 0 else original).encode()
            path.write_bytes(raw)
            result = code.query("code_symbols", query="unit_1250", path=update["path"], limit=5)
            elapsed = milliseconds(start)
            assert result.items[0].file_sha256 == sha256_digest(raw)
            updates.append(elapsed)
        record = {
            "scope": "M5 structural-index queries; M7 integrated acceptance remains pending",
            "platform": platform.platform(),
            "machine": platform.machine(),
            "python": sys.version,
            "hardware": subprocess.check_output(
                ["sysctl", "-n", "machdep.cpu.brand_string"], text=True
            ).strip()
            if sys.platform == "darwin"
            else platform.processor(),
            "memory_bytes": int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True))
            if sys.platform == "darwin"
            else None,
            "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
            "file_count": len(paths),
            "source_bytes": sum(path.stat().st_size for path in paths),
            "cold_runs": cold_runs,
            "cold_median_ms": statistics.median(row["milliseconds"] for row in cold_runs),
            "cold_disk_cache_flushed": False,
            "hot_warmup": hot["warmup"],
            "hot_samples_ms": samples,
            "hot_p95_ms": p95(samples),
            "hot_by_language": {
                key: {"samples_ms": values, "p95_ms": p95(values)}
                for key, values in languages.items()
            },
            "update_samples_ms": updates,
            "update_p95_ms": p95(updates),
            "hot_gate_ms": hot["p95_ms_less_than"],
            "update_gate_ms": update["p95_ms_less_than"],
            "gates_passed": p95(samples) < hot["p95_ms_less_than"]
            and all(p95(values) < hot["p95_ms_less_than"] for values in languages.values())
            and p95(updates) < update["p95_ms_less_than"],
            "model_calls": 0,
        }
        output.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n")
        print(
            json.dumps(
                {
                    key: record[key]
                    for key in (
                        "file_count",
                        "source_bytes",
                        "cold_median_ms",
                        "hot_p95_ms",
                        "update_p95_ms",
                        "gates_passed",
                    )
                },
                indent=2,
            )
        )
        assert record["gates_passed"]


if __name__ == "__main__":
    if sys.argv[1] == "--cold-worker":
        print(json.dumps(cold(Path(sys.argv[2]), Path(sys.argv[3]))))
    else:
        measure(Path(sys.argv[1]))

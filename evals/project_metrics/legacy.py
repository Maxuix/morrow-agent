"""Read-only views of the historical four-metric schemas 1 and 2."""

import json
from pathlib import Path

from ._identity import digest

LEGACY_REPORT_SCHEMA = "four-metric-legacy-read-only"


def read_legacy_report(directory: Path) -> dict:
    """Expose the original report fields and denominators under their historical identity."""
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    version = manifest.get("schema_version")
    if "protocol" in manifest or type(version) is not int or version not in (1, 2):
        raise ValueError("unsupported historical four-metric manifest")
    campaign_sha256 = manifest.pop("sha256", None)
    if digest(manifest) != campaign_sha256:
        raise ValueError("historical manifest digest mismatch")
    report_bytes = (directory / "metrics.json").read_bytes()
    report = json.loads(report_bytes)
    if report.get("campaign_sha256") != campaign_sha256:
        raise ValueError("historical report campaign mismatch")
    planned, observed = report.get("planned_trials"), report.get("observed_trials")
    if (
        type(planned) is not int
        or type(observed) is not int
        or planned != len(manifest["schedule"])
        or not 0 <= observed <= planned
        or report.get("complete") is not (observed == planned)
    ):
        raise ValueError("historical report denominators differ from the schedule")
    return {
        "report_schema": LEGACY_REPORT_SCHEMA,
        "manifest_schema_version": version,
        "campaign_sha256": campaign_sha256,
        "source_report_sha256": digest(report_bytes),
        "historical_metrics": report,
    }

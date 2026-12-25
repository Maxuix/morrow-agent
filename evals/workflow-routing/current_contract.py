"""The frozen current-protocol mapping and wire projections for the offline harness."""

import json
from collections import Counter
from hashlib import sha256
from pathlib import Path

VERSION = "workflow-c-scripted-v1"
HERE = Path(__file__).resolve().parent
HOLDOUT_DIGEST = "7f83802631e622c9cbb081b556eba387eec011446a83e21376192d27004f4d04"

MANIFEST_FILES = (
    "holdout.json",
    "current-v1.json",
    "current.py",
    "current_runner.py",
    "current_score.py",
    "current_contract.py",
)


def load_matrix():
    holdout = (HERE / "holdout.json").read_bytes()
    if sha256(holdout).hexdigest() != HOLDOUT_DIGEST:
        raise ValueError("Historical holdout changed. Review and version the current mapping.")
    fixtures = json.loads(holdout)
    mappings = json.loads((HERE / "current-v1.json").read_bytes())
    by_id = {item["case"]: item for item in mappings}
    if len(by_id) != len(mappings) or by_id.keys() != {item["case"] for item in fixtures}:
        raise ValueError("Expected one current mapping per historical case")
    if (
        Counter(tuple(item["entries"]) for item in fixtures)
        != {
            ("interaction", "interaction"): 26,
            ("control", "interaction"): 15,
            ("explicit", "tagged"): 2,
        }
        or len({item["category"] for item in fixtures}) != 11
    ):
        raise ValueError("Unexpected historical grouping")
    for fixture in fixtures:
        mapping = by_id[fixture["case"]]
        if (
            mapping["category"] != fixture["category"]
            or mapping["legacy_entries"] != fixture["entries"]
            or mapping["mapping"] not in {"retained", "translated", "incomparable"}
            or not mapping["reason"]
        ):
            raise ValueError(f"Invalid current mapping for {fixture['case']}")
        if mapping["mapping"] != "incomparable" and (
            mapping["entry"] != fixture["entries"][1]
            or {"action": mapping["action"], "target": mapping["target"]} != fixture["gold"]
            or mapping["phase"] not in {"chat", "pending", "draft_change"}
        ):
            raise ValueError(f"Current expectation differs for {fixture['case']}")
    return [(fixture, by_id[fixture["case"]]) for fixture in fixtures]


def interaction(fixture, revision, *, key):
    body = {"client_message_id": key, "text": fixture["text"], "intent": "send"}
    if fixture["selection"] == "published":
        body["workflow_reference"] = {
            "workflow_definition_id": revision.workflow_definition_id,
            "workflow_revision_id": revision.workflow_revision_id,
        }
    return body


def plan_targets(plan):
    """Preserve all visible targets. A missing field is a contract error."""
    options = plan["draft_options"]
    single = plan["draft"]
    if options:
        if single is not None or len(options) < 2:
            raise ValueError("Inconsistent task plan draft options")
        drafts = {option["draft_id"]: None for option in options if option["draft_id"] is not None}
    elif single is None:
        drafts = {}
    else:
        draft = single["draft"]
        drafts = {draft["draft_id"]: draft["row_version"]}
    return {
        "drafts": drafts,
        "run": plan["run"],
        "control": plan["control"],
        "allowed_actions": plan["allowed_actions"],
    }

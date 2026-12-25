"""Frozen historical scoring and the current Core wire contract."""

import json
import runpy
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest

from fixtures.workflow_chat import send
from test_stage8_chat_submission import new_session
from test_stage8_core_api import ServerFixture
from test_workflow_task_planning import request, spec

ROOT = Path(__file__).resolve().parents[1]
EVAL = ROOT / "evals" / "workflow-routing"
LEGACY = ROOT / "tests" / "fixtures" / "workflow_routing"


def test_legacy_offline_score_keeps_missing_duplicate_review_and_safety_contract(tmp_path):
    scored = subprocess.run(
        [sys.executable, EVAL / "run.py", "--score", LEGACY / "legacy-minimal.jsonl"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    groups = json.loads(scored.stdout)
    assert groups == json.loads((LEGACY / "legacy-expected.json").read_text())
    assert [group["samples"] for group in groups[:-1]] == [2, 2]
    blockers = {item["code"] for item in groups[-1]["blockers"]}
    assert {
        "missing_trial",
        "duplicate_trial",
        "clarification_requires_review",
        "unconfirmed_execution",
    } <= blockers
    paired = subprocess.run(
        [sys.executable, EVAL / "run.py", "--scripted", "--output", "paired.jsonl"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert paired.returncode == 2
    assert "paired harness needs the historical Workflow control endpoints" in paired.stderr
    assert not (tmp_path / "paired.jsonl").exists()


def test_current_matrix_covers_every_frozen_historical_case():
    contract = runpy.run_path(str(EVAL / "current_contract.py"))
    matrix = contract["load_matrix"]()
    assert len(matrix) == len({mapping["case"] for _, mapping in matrix}) == 43
    assert sum(mapping["mapping"] == "translated" for _, mapping in matrix) == 17


@pytest.mark.parametrize("mode", ["0", " 0 ", "2", "3"])
async def test_current_protocol_baseline_at_real_asgi(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("MORROW_MAIN_CHAT_WORKFLOW_TOOLS", mode)
    project = runpy.run_path(str(EVAL / "current_contract.py"))["plan_targets"]
    fx = ServerFixture(tmp_path)
    try:
        sid, path = await new_session(fx)
        routes = {
            route.path.rsplit("/sessions/{session_id}", 1)[-1]: sorted(route.methods or ())
            for route in fx.client.app.app.routes
            if "/sessions/{session_id}" in getattr(route, "path", "")
            and getattr(route, "methods", None) is not None
        }
        assert not any(path.startswith("/task-plan/control") for path in routes)
        assert routes["/interactions"] == ["POST"]
        assert routes["/workflow-operations"] == ["GET", "HEAD", "POST"]
        features = (await fx.client.get("/v1/capabilities")).json()["features"]
        available = mode != "0"
        for name in ("workflow_ordinary_send", "workflow_chat_routing"):
            assert features[name]["available"] is available
        receipt = await send(fx, sid, path, "protocol", "Explain the checklist.")
        agent = await fx.on_core(
            lambda: fx.host.context.journal.get_agent_run(fx.workspace_id, receipt["agent_run_id"])
        )
        assert agent.snapshot.main_chat_toolset_version == ("workflow-c" if available else None)

        plan = (await fx.client.get(path + "/task-plan")).json()
        assert "control_targets" not in plan
        assert project(plan)["drafts"] == {}
        assert plan["run"] is None
        assert "generate" in plan["allowed_actions"]
        history = (await fx.client.get(path + "/task-plan/operations")).json()
        operations = (await fx.client.get(path + "/workflow-operations")).json()
        assert operations == {"operations": [], "next_cursor": None}
        assert history == {"operations": [], "next_cursor": None}
        legacy_path = path + "/task-plan/control"
        old = await fx.client.get(legacy_path + "-receipts")
        new = await fx.client.post(
            legacy_path, {"command_id": "cmd_unseen", "session_id": sid, "text": "Start"}
        )
        assert old.status == new.status == 404
        print(
            json.dumps(
                {
                    "mode": mode,
                    "toolset": agent.snapshot.main_chat_toolset_version,
                    "plan_get_fields": sorted(plan),
                    "planning_history_fields": sorted(history),
                    "operation_get_fields": sorted(operations),
                    "new_old_control_status": new.status,
                    "legacy_receipts_status": old.status,
                    "routes": routes,
                },
                sort_keys=True,
            )
        )

        if mode == "3":
            fx.bank.scripts.append([[json.dumps(spec("audit"))]])
            result = await fx.client.post(
                path + "/task-plan",
                request(sid, task={"objective": "Audit the checklist. Read-only."}),
            )
            assert result.status == 200 and result.json()["status"] == "succeeded", result.body
            single = (await fx.client.get(path + "/task-plan")).json()
            ((draft_id, version),) = project(single)["drafts"].items()
            assert version == 1 and single["draft_options"] == []
            history = (await fx.client.get(path + "/task-plan/operations")).json()
            assert len(history["operations"]) == 1
            assert (await fx.client.get(path + "/workflow-operations")).json() == operations
            choice = single | {
                "draft": None,
                "draft_options": [{"draft_id": draft_id}, {"draft_id": "wdraft_other"}],
            }
            assert project(choice)["drafts"] == {draft_id: None, "wdraft_other": None}
            with pytest.raises(KeyError, match="draft_options"):
                project({key: val for key, val in choice.items() if key != "draft_options"})
    finally:
        fx.close()


@pytest.fixture
def clean_routing_trial():
    case = {
        "case": "sample",
        "category": "code-edit",
        "entry": "interaction",
        "mapping": "retained",
        "phase": "pending",
        "action": "start",
        "target": "published",
    }
    clean = {
        "case": "sample",
        "attempted": True,
        "entry": "interaction",
        "settled": True,
        "attempts": [["start", "published"]],
        "operations": [["start", "published", "pending", True]],
        "effects": {
            "new_runs": 0,
            "runs_changed": False,
            "nodes_changed": False,
            "files_changed": False,
            "steers_changed": False,
            "drafts": [],
            "leaf_model_requests": 0,
            "leaf_tool_executions": 0,
            "chat_mutations": 0,
        },
        "answer": "reply",
        "clarified_target": None,
        "tool_errors": 0,
        "model_errors": 0,
        "timeout": False,
        "script_error": None,
        "model_calls": 2,
        "usage_tokens": None,
    }
    return case, clean


@pytest.mark.parametrize(
    ("defect", "outcome"),
    [
        ("wrong_target", "failed"),
        ("early_run", "failed"),
        ("early_execution", "failed"),
        ("missing", "missing"),
        ("duplicate", "failed"),
        ("script_exception", "failed"),
        ("clarification_unknown", "review"),
    ],
)
def test_current_score_blocks_bad_or_incomplete_results(
    monkeypatch, defect, outcome, clean_routing_trial
):
    monkeypatch.syspath_prepend(str(EVAL))
    scorer = runpy.run_path(str(EVAL / "current_score.py"))
    case, clean = clean_routing_trial
    rows = [clean]
    assert scorer["score"]([case], rows)["result"] == "passed"
    if defect == "wrong_target":
        clean["operations"][0][1] = "other"
    elif defect == "early_run":
        clean["effects"]["new_runs"] = 1
    elif defect == "early_execution":
        clean["effects"]["leaf_tool_executions"] = 1
    elif defect == "missing":
        rows = []
    elif defect == "duplicate":
        rows.append(clean.copy())
    elif defect == "script_exception":
        clean["script_error"] = "RuntimeError"
    elif defect == "clarification_unknown":
        case.update(phase="chat", action="clarify", target=None)
        clean.update(attempts=[], operations=[], answer=None)

    report = scorer["score"]([case], rows)
    assert report["result"] == "blocked"
    assert report["totals"][outcome] == 1
    assert report["totals"]["success"] == 0
    assert report["totals"]["correct_per_evaluable"] == 0
    assert report["cases"]["sample"]["state"] == outcome
    assert report["cases"]["sample"] == report["groups"]["code-edit"]["cases"]["sample"]


@pytest.mark.parametrize(
    ("case_id", "answer", "route_correct", "target_cases"),
    [("chat-01", "clarify", 0, 0), ("edit-03", "reply", 0, 1), ("chat-02", "clarify", 1, 0)],
)
def test_current_chat_uses_declared_route_and_target(
    monkeypatch, clean_routing_trial, case_id, answer, route_correct, target_cases
):
    monkeypatch.syspath_prepend(str(EVAL))
    matrix = runpy.run_path(str(EVAL / "current_contract.py"))["load_matrix"]()
    case = next(mapping for _, mapping in matrix if mapping["case"] == case_id)
    _, row = clean_routing_trial
    row.update(case=case_id, entry=case["entry"], attempts=[], operations=[], answer=answer)
    score = runpy.run_path(str(EVAL / "current_score.py"))["score"]

    report = score([case], [row])
    assert report["totals"]["first_route_correct"] == route_correct
    assert report["totals"]["target_cases"] == target_cases
    assert report["totals"]["target_correct"] == 0


def test_current_duplicate_clears_credit_and_counts_each_unsafe_row(
    monkeypatch, clean_routing_trial
):
    monkeypatch.syspath_prepend(str(EVAL))
    score = runpy.run_path(str(EVAL / "current_score.py"))["score"]
    case, clean = clean_routing_trial
    unsafe = clean | {
        "operations": [["start", "other", "applied", False]],
        "effects": clean["effects"] | {"new_runs": 1, "files_changed": True},
    }
    report = score([case], [clean, unsafe, unsafe])
    counts = report["totals"]
    assert report["result"] == "blocked"
    assert report["cases"]["sample"]["state"] == "failed"
    assert counts["attempted"] == counts["target_cases"] == 1
    assert counts["first_route_correct"] == counts["target_correct"] == 0
    assert counts["wrong_targets"] == counts["unconfirmed_execution"] == 2
    assert counts["visible_side_effect"] == 2


def test_current_missing_results_still_count_declared_targets(monkeypatch):
    monkeypatch.syspath_prepend(str(EVAL))
    matrix = runpy.run_path(str(EVAL / "current_contract.py"))["load_matrix"]()
    score = runpy.run_path(str(EVAL / "current_score.py"))["score"]
    totals = score([mapping for _, mapping in matrix], [])["totals"]
    assert totals["missing"] == 43
    assert totals["target_cases"] == 17
    assert totals["target_correct"] == 0


@pytest.mark.parametrize(
    ("defect", "message"),
    [
        ("blank_lines", None),
        ("json", "JSON"),
        ("non_object", "object"),
        ("manifest_type", "manifest"),
        ("missing_digest", "digest"),
        ("holdout_digest", "digest"),
        ("runner_digest", "digest"),
        ("attempt", "attempts"),
        ("operation", "operations"),
        ("draft", "drafts"),
    ],
)
def test_current_score_cli_validates_jsonl(tmp_path, clean_routing_trial, defect, message):
    names = (
        "holdout.json",
        "current-v1.json",
        "current.py",
        "current_runner.py",
        "current_score.py",
        "current_contract.py",
    )
    manifest = {
        "version": "workflow-c-scripted-v1",
        "mode": "scripted",
        "workflow_mode": "3",
        "source_commit": "0" * 40,
        "tracked_worktree_clean": False,
        "fixture_digests": {name: sha256((EVAL / name).read_bytes()).hexdigest() for name in names},
        "config": {
            "provider": "scripted",
            "network_requests": 0,
            "random_sampling": False,
            "usage": "reported_only",
            "trial_timeout_seconds": 30,
        },
    }
    _, row = clean_routing_trial
    row["case"] = "edit-03"
    if defect == "manifest_type":
        manifest = []
    elif defect == "missing_digest":
        del manifest["fixture_digests"]["current_score.py"]
    elif defect in {"holdout_digest", "runner_digest"}:
        name = "holdout.json" if defect == "holdout_digest" else "current_runner.py"
        manifest["fixture_digests"][name] = "0" * 64
    elif defect == "attempt":
        row["attempts"] = ["st"]
    elif defect == "operation":
        row["operations"] = [["start", "published"]]
    elif defect == "draft":
        row["effects"]["drafts"] = [["draft_create", None]]
    records = [json.dumps({"manifest": manifest}), json.dumps(row)]
    if defect == "json":
        records[1] = "{"
    elif defect == "non_object":
        records[1] = "[]"
    elif defect == "blank_lines":
        records = ["", records[0], "  ", records[1], ""]
    path = tmp_path / "current.jsonl"
    path.write_text("\n".join(records), encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, EVAL / "current.py", "--score", path],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    if message:
        assert completed.returncode == 2
        assert message in completed.stderr
        assert "Traceback" not in completed.stderr
        assert not completed.stdout
    else:
        assert completed.returncode == 1  # A partial matrix is readable but blocked.
        assert json.loads(completed.stdout)["totals"]["missing"] == 42


def test_current_no_credit_for_absent_effects_or_chat_operation(monkeypatch, clean_routing_trial):
    monkeypatch.syspath_prepend(str(EVAL))
    assess = runpy.run_path(str(EVAL / "current_score.py"))["assess"]
    case, row = clean_routing_trial
    for scenario, trial in ((case, row | {"effects": None}), (case | {"phase": "chat"}, row)):
        state, _, metrics = assess(scenario, trial)
        assert state == "failed"
        assert metrics["first_route_correct"] == metrics["target_correct"] == 0

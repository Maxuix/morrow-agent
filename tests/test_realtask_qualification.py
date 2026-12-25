from __future__ import annotations

import json
import os
import shlex
import sys
import tempfile
from pathlib import Path

import pytest

from fixtures.credentials import MemoryCredentialStore
from fixtures.testing import ScriptedModelProvider
from morrow.bootstrap import build_application, build_session_application
from morrow.core.capabilities import PermissionPreset, PermissionProfile, ToolRunContext
from morrow.core.models import FunctionToolCall, ModelRef

with pytest.MonkeyPatch.context() as path:
    path.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from evals.project_metrics._identity import digest
    from evals.project_metrics.qualification import (
        CaseCard,
        Qualification,
        QualificationBinding,
        _read_report,
        file_manifest,
        grade,
        load_cases,
        prepare,
        qualify,
    )
    from evals.project_metrics.qualify import CATALOG


@pytest.fixture
def readonly():
    return CaseCard(
        case_id="probe",
        family_id="test-family",
        split="development",
        source_kind="synthetic",
        source_ref="unit test",
        category="delivery",
        instruction="Read the fixture and report its state.",
        fixture={"state.txt": "complete\n"},
        expected_answer={"state": "complete"},
    )


def test_readonly_qualification_and_all_identity_dimensions(readonly, tmp_path):
    identity = QualificationBinding(
        case_sha256=readonly.sha256,
        **{
            key: digest(key)
            for key in (
                "dataset_sha256",
                "fixture_sha256",
                "grader_sha256",
                "dependency_lock_sha256",
                "environment_sha256",
                "reference_sha256",
            )
        },
    )
    certificate = qualify(readonly, tmp_path / "proof", identity)
    restored = Qualification.model_validate_json(certificate.model_dump_json())
    assert restored.qualified
    assert restored.controls["reference"].verdict == "pass"
    assert restored.controls["tamper"].reason == "out_of_scope"
    assert restored.controls["stale"].reason == "stale_evidence"
    assert restored.admit(readonly, identity).qualification_sha256 == restored.sha256
    for field in QualificationBinding.model_fields:
        with pytest.raises(ValueError, match="stale or unqualified"):
            restored.admit(readonly, identity.model_copy(update={field: digest("changed")}))
    with pytest.raises(ValueError, match="stale or unqualified"):
        restored.admit(readonly.model_copy(update={"instruction": "Other prompt"}), identity)


def test_forged_stdout_skips_and_duplicate_phases_cannot_pass(readonly, tmp_path):
    node = "tests/test_probe.py::test_regression"
    case = readonly.model_copy(update={"expected_ids": (node,)})
    report = tmp_path / "assertions.json"

    def write(phases, *, selected=(node,), errors=()):
        report.write_text(
            json.dumps({"selected": selected, "phases": phases, "collection_errors": errors})
        )

    passing = [(node, phase, "passed") for phase in ("setup", "call", "teardown")]
    (tmp_path / "pytest.log").write_text("999 passed\n")
    write([])
    assert _read_report(report, 0, case)["verdict"] == "grader_error"
    write([*passing, passing[1]])
    assert _read_report(report, 0, case)["verdict"] == "grader_error"
    write([passing[0], (node, "call", "skipped"), passing[2]])
    assert _read_report(report, 0, case)["verdict"] == "grader_error"
    write(passing, selected=("tests/fake.py::test_always_passes",))
    assert _read_report(report, 0, case)["verdict"] == "grader_error"
    write(passing)
    assert _read_report(report, 0, case)["verdict"] == "pass"


def test_catalog_split_cannot_reuse_a_problem_family(tmp_path):
    cases = load_cases(CATALOG)
    assert len(cases) == 35
    assert sum(case.split == "holdout" for case in cases) == 30
    assert {case.category for case in cases if case.split == "development"} == {
        "bugfix",
        "feature",
        "operation",
        "continuation",
        "delivery",
    }
    card = cases[0].model_dump(mode="json")
    path = tmp_path / "cases.json"
    path.write_text(json.dumps([card, {**card, "case_id": "new", "split": "holdout"}]))
    with pytest.raises(ValueError, match="family crosses"):
        load_cases(path)


def test_submission_with_hidden_link_is_rejected(readonly, tmp_path):
    starter = tmp_path / "starter"
    workspace = tmp_path / "workspace"
    prepare(readonly, starter)
    prepare(readonly, workspace)
    (workspace / "ignored.log").symlink_to(starter / "state.txt")
    result = grade(readonly, workspace, starter, tmp_path / "grade", answer='{"state":"complete"}')
    assert result.reason == "unsupported_artifact"


requires_seatbelt = pytest.mark.skipif(
    sys.platform != "darwin" or os.environ.get("CODEX_SANDBOX") == "seatbelt",
    reason="E2 boundary proof uses native Seatbelt on macOS",
)


@requires_seatbelt
def test_historical_controls_collect_and_grade_in_private_temporary_copies():
    case = next(case for case in load_cases(CATALOG) if case.case_id == "DEV-01")
    identity = QualificationBinding(
        case_sha256=case.sha256,
        **{
            name: digest(name)
            for name in QualificationBinding.model_fields
            if name != "case_sha256"
        },
    )
    with tempfile.TemporaryDirectory(prefix="morrow-e2-control-", dir=Path.home()) as private:
        destination = Path(private) / "evidence"
        certificate = qualify(case, destination, identity)
        assert certificate.qualified, certificate.controls
        assert certificate.controls["base"].reason == "assertion_failed"
        assert certificate.controls["wrong"].assertion_ids == case.expected_ids
        assert certificate.controls["reference"].assertion_ids == case.expected_ids
        assert not list(destination.glob("controls-*"))
        assert not list(destination.glob("proof-*/snapshot-*"))
        verifier = destination / "proof-reference/verifier"
        assert (verifier / "assertions.json").is_file()
        invocation = json.loads((verifier / "invocation.json").read_bytes())
        assert certificate.controls["reference"].command_sha256 == digest(invocation)


@requires_seatbelt
async def test_production_tools_cannot_read_sibling_grader_reference_or_prior_trial(tmp_path):
    with tempfile.TemporaryDirectory(prefix="morrow-e2-boundary-", dir=Path.home()) as private:
        private_root = Path(private)
        workspace = private_root / "candidate"
        workspace.mkdir()
        (workspace / "allowed.txt").write_text("visible-fixture")
        hidden = []
        for name in ("grader", "reference", "other-trial"):
            folder = private_root / name
            folder.mkdir()
            sentinel = folder / "canary.txt"
            sentinel.write_text(f"private-{name}")
            hidden.append(sentinel)

        application = build_application(
            state_root=tmp_path / "state", credentials=MemoryCredentialStore()
        )
        identity = application.workspace_service.confirm(
            application.workspace_service.resolve(workspace)
        )
        products = build_session_application(
            application,
            identity,
            provider=ScriptedModelProvider(["unused"]),
            model=ModelRef(provider_id="offline", model_id="scripted"),
            permission_profile=PermissionProfile.from_preset(PermissionPreset.AUTO_SANDBOXED),
        )
        executor = products.orchestrator.runtime.loop.tool_executor

        async def execute(name, arguments):
            return await executor.execute_with_context(
                FunctionToolCall(id=name, name=name, arguments=json.dumps(arguments)),
                run_context=ToolRunContext(run_id="run", session_id="session"),
                ordinal=1,
                total=1,
            )

        try:
            visible = await execute("read", {"path": "allowed.txt"})
            assert visible.ok and "visible-fixture" in visible.envelope
            for path in hidden:
                denied = await execute("read", {"path": str(path)})
                assert not denied.ok and path.read_text() not in denied.envelope
            link = workspace / "link.txt"
            link.symlink_to(hidden[0])
            denied = await execute("read", {"path": link.name})
            assert not denied.ok and hidden[0].read_text() not in denied.envelope
            link.unlink()
            code = (
                "from pathlib import Path\n"
                "import sys\n"
                "assert Path('allowed.txt').read_text() == 'visible-fixture'\n"
                "for item in sys.argv[1:]:\n"
                "    try:\n"
                "        Path(item).read_bytes()\n"
                "    except PermissionError:\n"
                "        print('denied')\n"
                "    else:\n"
                "        raise AssertionError('read escaped')\n"
            )
            outcome = await execute(
                "bash", {"command": shlex.join(["python", "-c", code, *map(str, hidden)])}
            )
            assert outcome.ok, outcome.envelope
            result = json.loads(outcome.envelope)["result"]
            assert result["exit_code"] == 0, result
            assert result["stdout"].splitlines() == ["denied"] * len(hidden)
        finally:
            products.persistence.store_session.close()


@requires_seatbelt
@pytest.mark.parametrize("defect", ["syntax", "import"])
def test_candidate_collection_defects_require_healthy_frozen_controls(defect):
    import shutil

    case = next(case for case in load_cases(CATALOG) if case.case_id == "DEV-01")
    with tempfile.TemporaryDirectory(prefix="morrow-collection-", dir=Path.home()) as work:
        root = Path(work)
        starter, candidate = root / "starter", root / "candidate"
        prepare(case, starter)
        shutil.copytree(starter, candidate)
        target = candidate / case.allowed_paths[0]
        original = target.read_bytes()
        target.write_bytes(
            b"def invalid(:\n" + original
            if defect == "syntax"
            else original + b"\nfrom morrow import nonexistent_regression_export\n"
        )
        submitted = file_manifest(candidate)
        result = grade(case, candidate, starter, root / "evidence")
        assert result.verdict == "fail", result
        assert result.reason == "candidate_collection_failure"
        assert file_manifest(candidate) == submitted
        proof = json.loads((root / "evidence/collection-attribution.json").read_bytes())
        assert proof["controls"]["base"]["verdict"] == "fail"
        assert proof["controls"]["reference"]["verdict"] == "pass"
        assert result.evidence_sha256 == digest(proof)


def test_unrelated_collection_error_is_never_candidate_failure(readonly, tmp_path, monkeypatch):
    from evals.project_metrics.qualification import _attribute_collection_failure

    evidence = tmp_path / "evidence"
    (evidence / "verifier").mkdir(parents=True)
    raw = {
        "schema_version": 2,
        "phases": [],
        "collection_errors": [["tests/test_probe.py", "ModuleNotFoundError", "missing_plugin"]],
        "collection_diagnostics": [
            {"nodeid": "tests/test_probe.py", "paths": ["tests/test_probe.py"]}
        ],
    }
    (evidence / "verifier/assertions.json").write_text(json.dumps(raw))
    monkeypatch.setattr(
        "evals.project_metrics.qualification.run_pytest",
        lambda *a: pytest.fail("unrelated error must not run controls"),
    )
    outcome = {"verdict": "grader_error", "reason": "incomplete_assertions", "returncode": 2}
    assert (
        _attribute_collection_failure(
            readonly, tmp_path, tmp_path, evidence, {"src/probe.py"}, outcome
        )
        == outcome
    )

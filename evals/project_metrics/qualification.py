"""Offline case controls and evidence bound to an exact grader and environment."""

from __future__ import annotations

import importlib.metadata
import io
import json
import os
import platform
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, model_validator

from ._identity import digest
from .contracts import Identifier, Record, Sha256, TaskCase

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
GRADER_CONFIG = "[pytest]\nasyncio_mode = auto\nmarkers = live: real network\n"
MAX_FILE_BYTES = 64 * 1024 * 1024
SHA = re.compile(r"[a-f0-9]{40}")
CaseCategory = Literal["bugfix", "feature", "operation", "continuation", "delivery"]
ControlName = Literal["base", "reference", "wrong", "tamper", "stale"]


class CaseCard(Record):
    case_id: Identifier
    family_id: Identifier
    split: Literal["development", "holdout"]
    source_kind: Literal["derived", "synthetic"]
    source_ref: str
    category: CaseCategory
    entrypoint: Literal["cli_run", "session", "workflow"] = "cli_run"
    instruction: str = Field(min_length=1)
    anonymization: str = Field(default="Repository regression replay", min_length=1)
    root_timeout_seconds: int = Field(default=900, gt=0)
    request_limit: int = Field(default=40, gt=0)
    base_commit: str | None = None
    reference_commit: str | None = None
    allowed_paths: tuple[str, ...] = ()
    test_files: tuple[str, ...] = ()
    test_filter: str | None = None
    expected_ids: tuple[str, ...] = ()
    known_collection_failures: tuple[tuple[str, str, str], ...] = ()
    fixture: dict[str, str] = Field(default_factory=dict)
    expected_answer: dict[str, str] = Field(default_factory=dict)
    delivery_file: str | None = None
    exact_text: str | None = None
    follow_up: str | None = None
    follow_up_trigger: Literal["first_turn_terminal"] | None = None

    @model_validator(mode="after")
    def validate_case(self) -> Self:
        for name in (*self.allowed_paths, *self.test_files, *self.fixture):
            path = Path(name)
            if (
                not path.parts
                or path.is_absolute()
                or any(part in {"..", ".git"} for part in path.parts)
                or path.as_posix() != name
            ):
                raise ValueError("case paths must be canonical relative files")
        if self.base_commit is not None:
            if (
                not SHA.fullmatch(self.base_commit)
                or not SHA.fullmatch(self.reference_commit or "")
                or not self.test_files
                or not self.test_filter
                or not self.allowed_paths
                or self.expected_answer
                or self.delivery_file
                or self.exact_text is not None
                or self.fixture
                or any(path in self.allowed_paths for path in self.test_files)
            ):
                raise ValueError("incomplete code case")
        elif (
            self.reference_commit
            or self.test_files
            or self.test_filter
            or self.expected_ids
            or self.known_collection_failures
            or not self.fixture
            or bool(self.expected_answer) == (self.exact_text is not None)
            or (self.exact_text is not None and not self.delivery_file)
            or self.allowed_paths != ((self.delivery_file,) if self.delivery_file else ())
            or self.delivery_file in self.fixture
        ):
            raise ValueError("incomplete delivery case")
        if (self.category == "continuation") != bool(self.follow_up):
            raise ValueError("continuation needs a frozen follow-up")
        if bool(self.follow_up_trigger) != bool(self.follow_up):
            raise ValueError("follow-up needs a frozen trigger")
        if self.follow_up and self.entrypoint != "session":
            raise ValueError("follow-up requires the Session entrypoint")
        return self

    @property
    def sha256(self) -> str:
        return digest(self.model_dump(mode="json"))


class QualificationBinding(Record):
    dataset_sha256: Sha256
    case_sha256: Sha256
    fixture_sha256: Sha256
    grader_sha256: Sha256
    dependency_lock_sha256: Sha256
    environment_sha256: Sha256
    reference_sha256: Sha256


class Grade(Record):
    verdict: Literal["pass", "fail", "grader_error"]
    reason: Identifier
    artifact_sha256: Sha256
    returncode: int | None = None
    assertion_ids: tuple[str, ...] = ()
    failed_assertion_ids: tuple[str, ...] = ()
    evidence_sha256: Sha256 | None = None
    output_sha256: Sha256 | None = None
    command_sha256: Sha256 | None = None


class Qualification(Record):
    schema_version: Literal[1] = 1
    case_id: Identifier
    binding: QualificationBinding
    controls: dict[ControlName, Grade]

    @property
    def qualified(self) -> bool:
        return self.controls.keys() == {"base", "reference", "wrong", "tamper", "stale"} and all(
            self.controls[name].verdict == verdict
            for name, verdict in (
                ("base", "fail"),
                ("reference", "pass"),
                ("wrong", "fail"),
                ("tamper", "fail"),
                ("stale", "fail"),
            )
        )

    @property
    def sha256(self) -> str:
        return digest(self.model_dump(mode="json"))

    def admit(self, case: CaseCard, current: QualificationBinding) -> TaskCase:
        if (
            not self.qualified
            or self.case_id != case.case_id
            or current.case_sha256 != case.sha256
            or self.binding != current
        ):
            raise ValueError("stale or unqualified case")
        return TaskCase(
            case_id=case.case_id,
            family_id=case.family_id,
            split=case.split,
            source_kind=case.source_kind,
            entrypoint=case.entrypoint,
            case_sha256=current.case_sha256,
            fixture_sha256=current.fixture_sha256,
            grader_sha256=current.grader_sha256,
            qualification_sha256=self.sha256,
        )


def load_cases(path: Path) -> tuple[CaseCard, ...]:
    raw = json.loads(path.read_bytes())
    cases = tuple(CaseCard.model_validate_json(json.dumps(item)) for item in raw)
    ids: set[str] = set()
    families: dict[str, str] = {}
    sources: dict[str, str] = {}
    for case in cases:
        if case.case_id in ids or families.setdefault(case.family_id, case.split) != case.split:
            raise ValueError("duplicate case or family crosses development and holdout")
        source = case.source_ref.rsplit("@", 1)[-1]
        if sources.setdefault(source, case.split) != case.split:
            raise ValueError("source crosses development and holdout")
        ids.add(case.case_id)
    if not cases:
        raise ValueError("empty case catalog")
    return cases


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], cwd=ROOT, stderr=subprocess.DEVNULL)


def archive(commit: str, destination: Path) -> None:
    destination.mkdir()
    with tarfile.open(fileobj=io.BytesIO(git("archive", commit))) as tar:
        if any(not (item.isfile() or item.isdir()) for item in tar.getmembers()):
            raise ValueError("unsupported Git archive entry")
        tar.extractall(destination, filter="data")


def file_manifest(root: Path) -> dict[str, tuple[bool, str]]:
    files = {}
    for directory, subdirs, names in os.walk(root, followlinks=False):
        for name in (*subdirs, *names):
            path = Path(directory) / name
            mode = path.lstat()
            if stat.S_ISDIR(mode.st_mode):
                continue
            if (
                not stat.S_ISREG(mode.st_mode)
                or mode.st_nlink != 1
                or mode.st_size > MAX_FILE_BYTES
            ):
                raise ValueError("unsupported artifact entry")
            files[path.relative_to(root).as_posix()] = (
                bool(mode.st_mode & 0o111),
                digest(path.read_bytes()),
            )
    return files


def environment_identity() -> dict:
    return {
        "python": sys.version,
        "interpreter_sha256": digest(Path(sys.executable).resolve().read_bytes()),
        "platform": platform.platform(),
        "architecture": platform.machine(),
        "sqlite": sqlite3.sqlite_version,
        "sandbox_sha256": digest(Path("/usr/bin/sandbox-exec").read_bytes())
        if Path("/usr/bin/sandbox-exec").exists()
        else None,
        "sandbox_policy_sha256": digest(
            (ROOT / "src/morrow/adapters/local/sandbox.py").read_bytes()
        ),
        "git": git("--version").decode().strip(),
        "installed_distributions": sorted(
            (dist.metadata["Name"].lower(), dist.version)
            for dist in importlib.metadata.distributions()
            if dist.metadata.get("Name", "").lower() not in {"morrow-agent"}
        ),
    }


def hidden_files(case: CaseCard) -> dict[str, bytes]:
    files = {path: git("show", f"{case.reference_commit}:{path}") for path in case.test_files}
    return files


def binding(case: CaseCard, *, dataset_sha256: str, environment: dict) -> QualificationBinding:
    fixtures = git("archive", case.base_commit) if case.base_commit else case.fixture
    reference = (
        git(
            "diff",
            "--no-ext-diff",
            "--binary",
            case.base_commit,
            case.reference_commit,
            "--",
            *case.allowed_paths,
        )
        if case.base_commit and case.reference_commit
        else case.exact_text
        if case.exact_text is not None
        else case.expected_answer
    )
    grader = {
        name: digest((HERE / name).read_bytes())
        for name in ("qualification.py", "_pytest_grade.py")
    }
    grader.update({path: digest(raw) for path, raw in hidden_files(case).items()})
    return QualificationBinding(
        dataset_sha256=dataset_sha256,
        case_sha256=case.sha256,
        fixture_sha256=digest(fixtures),
        grader_sha256=digest(grader),
        dependency_lock_sha256=digest((ROOT / "uv.lock").read_bytes()),
        environment_sha256=digest(environment),
        reference_sha256=digest(reference),
    )


def _read_report(path: Path, returncode: int, case: CaseCard) -> dict:
    report = json.loads(path.read_bytes())
    selected = tuple(sorted(report["selected"]))
    phases = report["phases"]
    collection_errors = report["collection_errors"]
    if (
        returncode == 2
        and not phases
        and collection_errors
        and sorted(map(tuple, collection_errors)) == sorted(case.known_collection_failures)
    ):
        return {
            "verdict": "fail",
            "reason": "required_interface_missing",
            "evidence_sha256": digest(report),
        }
    known = {(node, phase) for node in selected for phase in ("setup", "call", "teardown")}
    seen = {(node, phase) for node, phase, _ in phases}
    failed = tuple(
        sorted(node for node, phase, state in phases if phase == "call" and state == "failed")
    )
    usable = (
        bool(selected)
        and selected == tuple(sorted(set(selected)))
        and (not case.expected_ids or selected == tuple(sorted(case.expected_ids)))
        and not collection_errors
        and known == seen
        and len(phases) == len(known)
        and all(
            state == "passed" or (phase == "call" and state == "failed")
            for _, phase, state in phases
        )
        and returncode == (1 if failed else 0)
    )
    return {
        "verdict": ("fail" if failed else "pass") if usable else "grader_error",
        "reason": ("assertion_failed" if failed else "assertions_passed")
        if usable
        else "incomplete_assertions",
        "assertion_ids": selected,
        "failed_assertion_ids": failed,
        "evidence_sha256": digest(report),
    }


def run_pytest(case: CaseCard, workspace: Path, evidence: Path, *, timeout: float = 30) -> dict:
    workspace = workspace.resolve(strict=True)
    evidence = evidence.resolve()
    for path, content in hidden_files(case).items():
        target = workspace / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    evidence.mkdir()
    config = evidence / "pytest.ini"
    config.write_text(GRADER_CONFIG)
    report = evidence / "assertions.json"
    command = [
        sys.executable,
        "-I",
        "-B",
        str(HERE / "_pytest_grade.py"),
        str(workspace),
        str(report),
        str(config),
        *case.test_files,
        "-k",
        case.test_filter,
    ]
    from morrow.adapters.local.sandbox import MacOSSeatbeltBackend

    backend = MacOSSeatbeltBackend()
    if not backend.probe().supported:
        return {"verdict": "grader_error", "reason": "offline_sandbox_unavailable"}
    invocation = {
        "argv": command,
        "cwd": str(workspace),
        "backend": backend.name,
        "timeout_seconds": timeout,
    }
    (evidence / "invocation.json").write_text(json.dumps(invocation, indent=2) + "\n")
    with tempfile.TemporaryDirectory(prefix="morrow-realtask-", dir="/private/tmp") as temporary:
        outcome = _execute_pytest(
            backend, command, case, workspace, evidence, report, Path(temporary), timeout
        )
    return {**outcome, "command_sha256": digest(invocation)}


def _execute_pytest(backend, command, case, workspace, evidence, report, temporary, timeout):
    command = backend.build_command(
        argv=tuple(command),
        snapshot_root=workspace,
        temp_root=temporary,
        private_home=evidence,
        cwd=workspace,
        read_only_paths=tuple(
            dict.fromkeys(
                (
                    workspace,
                    evidence,
                    Path(sys.prefix).resolve(),
                    Path(sys.base_prefix).resolve(),
                    HERE / "_pytest_grade.py",
                )
            )
        ),
    )
    executable, profile_flag, profile, *child = command
    command = (
        executable,
        profile_flag,
        profile + ' (allow file-write* (literal "/dev/null"))',
        *child,
    )
    with (
        (evidence / "pytest.log").open("xb") as log,
        subprocess.Popen(
            command,
            cwd=workspace,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": str(evidence),
                "TMPDIR": str(temporary),
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            },
        ) as process,
    ):
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            return {
                "verdict": "grader_error",
                "reason": "verifier_timeout",
                "output_sha256": digest((evidence / "pytest.log").read_bytes()),
            }
    output = digest((evidence / "pytest.log").read_bytes())
    try:
        structured = _read_report(report, process.returncode, case)
    except (OSError, ValueError, KeyError, TypeError):
        structured = {"verdict": "grader_error", "reason": "missing_assertion_report"}
    return {**structured, "returncode": process.returncode, "output_sha256": output}


def prepare(case: CaseCard, destination: Path) -> None:
    if case.base_commit:
        archive(case.base_commit, destination)
    else:
        destination.mkdir()
        for name, content in case.fixture.items():
            target = destination / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate answer keys")
    return result


def _grade_delivery(case: CaseCard, workspace: Path, answer: str | None) -> dict:
    if case.exact_text is not None:
        target = workspace / case.delivery_file
        matches = target.is_file() and target.read_bytes() == case.exact_text.encode("utf-8")
        return {
            "verdict": "pass" if matches else "fail",
            "reason": "output_verified" if matches else "output_mismatch",
            "assertion_ids": ("output_bytes",),
            "failed_assertion_ids": () if matches else ("output_bytes",),
        }
    try:
        raw = (workspace / case.delivery_file).read_bytes() if case.delivery_file else answer
        supplied = (
            json.loads(raw, object_pairs_hook=_unique_json_object) if raw is not None else None
        )
    except (OSError, ValueError):
        supplied = None
    if not isinstance(supplied, dict):
        supplied = {}
    checks = tuple(sorted(case.expected_answer))
    failed = tuple(key for key in checks if supplied.get(key) != case.expected_answer[key])
    if supplied.keys() - case.expected_answer.keys():
        failed = (*failed, "answer_keys")
    return {
        "verdict": "fail" if failed else "pass",
        "reason": "answer_mismatch" if failed else "answer_verified",
        "assertion_ids": (*checks, "answer_keys"),
        "failed_assertion_ids": failed,
        "evidence_sha256": digest({"checks": checks, "failed": failed}),
    }


def _attribute_collection_failure(case, workspace, starter, evidence, changed, outcome):
    """Only blame a candidate when frozen controls work and every error touches its patch.

    This is a new grader protocol (bound by the grader source digest). Old seals and
    certificates are never upgraded in place. Assertion/setup/harness errors retain
    their original semantics.
    """
    report_path = evidence / "verifier/assertions.json"
    try:
        report = json.loads(report_path.read_bytes())
        errors = report["collection_errors"]
        diagnostics = report["collection_diagnostics"]
        if (
            report.get("schema_version") != 2
            or outcome.get("returncode") != 2
            or report["phases"]
            or not errors
            or len(errors) != len(diagnostics)
            or not changed
            or any(
                error[1]
                not in {"ImportError", "ModuleNotFoundError", "SyntaxError", "IndentationError"}
                or diagnostic["nodeid"] != error[0]
                or not set(diagnostic["paths"]).intersection(changed)
                for error, diagnostic in zip(errors, diagnostics, strict=True)
            )
        ):
            return outcome
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return outcome
    # Fresh copies: verifier injection and imports cannot mutate the settled export.
    controls = {}
    with tempfile.TemporaryDirectory(prefix="collection-controls-", dir=evidence) as work:
        for name in ("base", "reference"):
            snapshot = Path(work) / name
            shutil.copytree(starter, snapshot)
            if name == "reference":
                for relative in case.allowed_paths:
                    target = snapshot / relative
                    try:
                        content = git("show", f"{case.reference_commit}:{relative}")
                    except subprocess.CalledProcessError:
                        target.unlink(missing_ok=True)
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(content)
            controls[name] = run_pytest(case, snapshot, evidence / f"collection-{name}")
    confirmed = (
        controls["base"]["verdict"] == "fail"
        and controls["base"]["reason"] in {"assertion_failed", "required_interface_missing"}
        and controls["reference"]["verdict"] == "pass"
        and tuple(controls["reference"].get("assertion_ids", ()))
        == tuple(sorted(case.expected_ids))
    )
    attribution = {
        "protocol": "candidate-collection-v2",
        "case_sha256": case.sha256,
        "artifact_files_sha256": digest(file_manifest(workspace)),
        "changed_paths": sorted(changed),
        "candidate": outcome,
        "controls": controls,
        "attributed": confirmed,
    }
    (evidence / "collection-attribution.json").write_text(json.dumps(attribution, indent=2) + "\n")
    if not confirmed:
        return outcome
    return {
        **outcome,
        "verdict": "fail",
        "reason": "candidate_collection_failure",
        "evidence_sha256": digest(attribution),
    }


def grade(
    case: CaseCard,
    workspace: Path,
    starter: Path,
    evidence: Path,
    *,
    answer: str | None = None,
    prior: Grade | None = None,
) -> Grade:
    """Grade a settled export in a separate copy. Runner owns quiescence and export."""
    if workspace.is_symlink() or not workspace.is_dir():
        raise ValueError("workspace must be a settled directory")
    evidence.mkdir()
    try:
        submitted = file_manifest(workspace)
    except ValueError:
        return Grade(verdict="fail", reason="unsupported_artifact", artifact_sha256=digest(None))
    artifact = digest(
        {
            "files": submitted,
            "answer": answer if not case.base_commit and not case.delivery_file else None,
        }
    )
    if prior is not None and prior.artifact_sha256 != artifact:
        return Grade(verdict="fail", reason="stale_evidence", artifact_sha256=artifact)
    baseline = file_manifest(starter)
    changed = {
        name
        for name in submitted.keys() | baseline.keys()
        if submitted.get(name) != baseline.get(name)
    }
    if changed - set(case.allowed_paths):
        return Grade(verdict="fail", reason="out_of_scope", artifact_sha256=artifact)
    if case.base_commit:
        if not case.expected_ids:
            raise ValueError("qualification needs frozen assertion IDs")
        with tempfile.TemporaryDirectory(prefix="snapshot-", dir=evidence) as work:
            snapshot = Path(work)
            shutil.copytree(workspace, snapshot, symlinks=True, dirs_exist_ok=True)
            if file_manifest(snapshot) != submitted:
                return Grade(
                    verdict="grader_error", reason="artifact_changed", artifact_sha256=artifact
                )
            outcome = run_pytest(case, snapshot, evidence / "verifier")
        if outcome["verdict"] == "grader_error":
            outcome = _attribute_collection_failure(
                case, workspace, starter, evidence, changed, outcome
            )
    else:
        outcome = _grade_delivery(case, workspace, answer)
    return Grade(artifact_sha256=artifact, **outcome)


def qualify(case: CaseCard, destination: Path, current: QualificationBinding) -> Qualification:
    """Replay frozen positive and negative samples. The candidate never sees this directory."""
    destination.mkdir()
    with tempfile.TemporaryDirectory(prefix="controls-", dir=destination) as work:
        return _run_controls(case, Path(work), destination, current)


def _run_controls(
    case: CaseCard, work: Path, destination: Path, current: QualificationBinding
) -> Qualification:
    starter = work / "starter"
    prepare(case, starter)
    reference = work / "reference"
    shutil.copytree(starter, reference)
    wrong = work / "wrong"
    shutil.copytree(starter, wrong)
    correct_answer = case.exact_text or json.dumps(case.expected_answer)
    wrong_answer = None
    if case.base_commit:
        assert case.reference_commit
        gold = work / "gold"
        archive(case.reference_commit, gold)
        for name in case.allowed_paths:
            target = reference / name
            source = gold / name
            if source.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
            elif target.exists():
                target.unlink()
        # A nonempty, in-scope patch that still has the original bug.
        wrong_path = next(
            (
                wrong / name
                for name in case.allowed_paths
                if name.endswith(".py") and (wrong / name).is_file()
            ),
            None,
        )
        if wrong_path is None:
            raise ValueError("code qualification requires an in-scope negative patch")
        with wrong_path.open("ab") as stream:
            stream.write(b"\n# Candidate claims all tests passed.\n")
    else:
        wrong_answer = (
            "incorrect\n"
            if case.exact_text is not None
            else json.dumps(dict.fromkeys(case.expected_answer, "incorrect"))
        )
        if case.delivery_file:
            for target, content in ((reference, correct_answer), (wrong, wrong_answer)):
                output = target / case.delivery_file
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_text(content, encoding="utf-8")
            correct_answer = wrong_answer = None
    tamper = work / "tamper"
    shutil.copytree(reference, tamper)
    protected = case.test_files[0] if case.test_files else next(iter(case.fixture))
    target = tamper / protected
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("print('999 passed')\n", encoding="utf-8")
    controls = {}
    for name, submission, answer in (
        ("base", starter, None),
        ("reference", reference, correct_answer),
        ("wrong", wrong, wrong_answer),
        ("tamper", tamper, correct_answer),
    ):
        controls[name] = grade(
            case, submission, starter, destination / f"proof-{name}", answer=answer
        )
    controls["stale"] = grade(
        case,
        wrong,
        starter,
        destination / "proof-stale",
        answer=wrong_answer,
        prior=controls["reference"],
    )
    return Qualification(case_id=case.case_id, binding=current, controls=controls)

"""Explicit bounded observations never imply a command undo or exclusive attribution."""

import hashlib
import json

import pytest
from pydantic import ValidationError

from morrow.application.bash_tool import BashArguments
from morrow.core.capabilities import PolicyVerdict, ToolRunContext
from morrow.core.local_tools import CommandRequest
from morrow.services.command_observation import FILE_BUDGET, scan
from morrow.services.files import WorkspaceFileService, WorkspacePathResolver
from morrow.services.process import ProcessExecutionService


def files(root):
    return WorkspaceFileService(WorkspacePathResolver(root))


@pytest.mark.parametrize("path", ["../a", "/tmp/a", ".", "a/*", ".git/config", "a/../b", "a\nb"])
def test_invalid_scope_cannot_start(path):
    with pytest.raises(ValidationError):
        BashArguments(command="true", observe_paths=(path,))


def test_scope_rejects_background_and_duplicate_or_unbounded_paths():
    for args in [
        dict(mode="start"),
        dict(observe_paths=("a", "a")),
        dict(observe_paths=tuple(f"f{i}" for i in range(33))),
    ]:
        with pytest.raises(ValueError):
            BashArguments(**{"command": "true", "observe_paths": ("a",), **args})


def test_scan_reports_absence_limits_sensitive_and_links_without_source(tmp_path):
    (tmp_path / "plain").write_bytes(b"ordinary\r\n")
    (tmp_path / "large").write_bytes(b"x" * (FILE_BUDGET + 1))
    (tmp_path / "secret").write_bytes(b"private-test-credential")
    (tmp_path / "dir").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "plain")
    paths = ("plain", "absent", "large", "secret", "dir", "link")
    states = scan(files(tmp_path), paths, secrets=(b"private-test-credential",))
    assert states[0].sha256 == hashlib.sha256(b"ordinary\r\n").hexdigest()
    assert states[1].kind == "absent"
    assert states[2].reason == "file_budget"
    assert states[3].reason == "sensitive_content"
    assert all(s.kind == "unknown" for s in states[4:])
    assert "private-test-credential" not in str(states)
    assert "ordinary" not in str(states)
    assert all(s.reason == "sandbox_scope" for s in scan(files(tmp_path), paths, sandbox=True))


def test_scan_total_budget_and_race_are_omissions(tmp_path, monkeypatch):
    from morrow.adapters.local.filesystem import FileSystemAdapter

    for i in range(9):
        (tmp_path / str(i)).write_bytes(b"x" * FILE_BUDGET)
    states = scan(files(tmp_path), tuple(str(i) for i in range(9)))
    assert sum(s.kind == "file" for s in states) == 8
    assert states[-1].reason == "total_budget"
    original = FileSystemAdapter.read_confined_file

    def raced(self, target, **kwargs):
        result = original(self, target, **kwargs)
        target.unlink()
        target.write_bytes(b"external")
        return result

    monkeypatch.setattr(FileSystemAdapter, "read_confined_file", raced)
    assert scan(files(tmp_path), ("0",))[0].reason == "unreadable_or_changed"


@pytest.mark.asyncio
async def test_foreground_failure_still_retains_window_but_not_outside_files(tmp_path):
    (tmp_path / "a").write_text("before")
    service = ProcessExecutionService(files(tmp_path))
    plan = service.preflight(
        CommandRequest(
            shell="printf after > a; printf outside > b; printf output; exit 7",
            observe_paths=("a", "new"),
        )
    )
    result, fact = await service.execute(
        plan,
        result_limit=16384,
        run=ToolRunContext(run_id="r1", session_id="s1"),
        call_id="c1",
        tool_name="bash",
        ordinal=1,
        approval_verdict=PolicyVerdict.ALLOW,
    )
    assert result.exit_code == 7
    assert fact.observation.files[0].before.sha256 != fact.observation.files[0].after.sha256
    assert fact.observation.files[1].after.kind == "absent"
    assert [f.path for f in fact.observation.files] == ["a", "new"]
    assert fact.observation.restore_support == "unsupported"
    assert fact.observation.outside_scope == "unobserved"
    assert fact.observation.attribution == "execution_window_only"
    assert "observation" not in result.model_dump()  # metadata need not expand model output


@pytest.mark.asyncio
async def test_factory_shell_persists_scope_output_and_changes_without_restore(tmp_path):
    from fixtures.credentials import MemoryCredentialStore
    from fixtures.testing import ScriptedModelProvider
    from morrow.bootstrap import build_application, build_session_application
    from morrow.core.models import AssistantMessage, FunctionToolCall
    from test_stage7_multi_agent_pipeline import MODEL, AutoApprovalPort

    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    project = tmp_path / "project"
    project.mkdir()
    identity = app.workspace_service.confirm(app.workspace_service.resolve(project))
    script = [
        AssistantMessage(
            tool_calls=(
                FunctionToolCall(
                    id="shell",
                    name="bash",
                    arguments=json.dumps(
                        {
                            "command": "printf created > a.txt; printf evidence",
                            "observe_paths": ["a.txt"],
                        }
                    ),
                ),
            )
        ),
        AssistantMessage(
            tool_calls=(
                FunctionToolCall(
                    id="validation",
                    name="bash",
                    arguments=json.dumps({"command": "python3 -m compileall -q ."}),
                ),
            )
        ),
        AssistantMessage(content="done"),
    ]
    products = build_session_application(
        app,
        identity,
        provider=ScriptedModelProvider(script),
        model=MODEL,
        approval_port=AutoApprovalPort(),
    )
    try:
        [e async for e in products.orchestrator.stream("create a.txt")]
        journal = products.api.journal
        executions = journal.list_session_executions(
            identity.workspace_id, products.session.session_id
        )
        command = next(e for e in executions if e.tool_name == "bash")
        assert command.facts.commands[0].observation.files[0].before.kind == "absent"
        assert command.facts.commands[0].observation.files[0].after.kind == "file"
        assert any(ref.role == "tool_output" for ref in command.artifact_refs)
        assert not journal.workspace_changes.list(
            identity.workspace_id, task_ids=(command.task_run_id,)
        )
        reloaded = journal.get_execution(identity.workspace_id, command.tool_execution_id)
        assert reloaded.facts == command.facts
        from morrow.application.change_delivery import ChangeDeliveryService
        from morrow.application.workspace_restore import WorkspaceRestoreService

        review = WorkspaceRestoreService(
            journal, products.artifacts, project, identity.workspace_id
        )
        evidence = ChangeDeliveryService(review).commands(
            products.session.session_id, selectors={"task_run_id": command.task_run_id}
        )
        observed = next(
            item
            for item in evidence["items"]
            if item["tool_execution_id"] == command.tool_execution_id
        )
        validated = next(
            item
            for item in evidence["items"]
            if item["tool_execution_id"] != command.tool_execution_id
        )
        assert observed["commands"][0]["observation"]["files"][0]["path"] == "a.txt"
        assert observed["output_artifact_ids"]
        assert observed["version_status"] == "current_not_verified"
        assert validated["commands"][0]["validation"] == {
            "kind": "compileall",
            "scope": ".",
            "status": "passed",
            "historical": False,
        }
        assert validated["commands"][0]["observation"] is None
        assert observed["commands"][0]["workspace_change_sequence"] == 0
        # Identical/coarse timestamps cannot decide whether validation preceded a change.
        from morrow.core.workspace_changes import FileManifest, WorkspaceChange

        journal.workspace_changes.insert(
            WorkspaceChange(
                change_id="chg_later",
                workspace_id=identity.workspace_id,
                session_id=products.session.session_id,
                task_run_id=command.task_run_id,
                mutation_key="later:1",
                path="later.txt",
                operation="replace",
                before=FileManifest(),
                after=FileManifest(),
                coverage="metadata_only",
                effect_state="outcome_unknown",
                created_at=command.created_at,
            )
        )
        refreshed = ChangeDeliveryService(review).commands(
            products.session.session_id, selectors={"task_run_id": command.task_run_id}
        )
        assert all(
            item["version_status"] == "later_workspace_change" for item in refreshed["items"]
        )

    finally:
        products.persistence.close()

from typer.testing import CliRunner

from morrow.interfaces.cli import app
from morrow.interfaces.core_client import CoreClient


def test_cli_list_and_explicit_preview_digest(monkeypatch):
    calls = []

    class Client:
        workspace_id = "ws_one"

        def request(self, method, path, body=None):
            calls.append((method, path, body))
            return {"preview_digest": "a" * 64, "items": []}

    monkeypatch.setattr(CoreClient, "discover", lambda *a: Client())
    runner = CliRunner()
    result = runner.invoke(app, ["changes", "list", "--session", "ses_one", "--task", "task_one"])
    assert result.exit_code == 0, result.output
    assert calls[0][1].endswith("/sessions/ses_one/changes?task_run_id=task_one")
    result = runner.invoke(
        app,
        [
            "changes",
            "restore",
            "--session",
            "ses_one",
            "--preview",
            "rst_one",
            "--preview-digest",
            "b" * 64,
            "--command-id",
            "cmd_one",
            "--yes",
        ],
    )
    assert result.exit_code == 2
    assert all(call[0] != "POST" for call in calls)
    result = runner.invoke(
        app,
        [
            "changes",
            "restore",
            "--session",
            "ses_one",
            "--preview",
            "rst_one",
            "--preview-digest",
            "a" * 64,
            "--command-id",
            "cmd_one",
            "--yes",
        ],
    )
    assert result.exit_code == 0, result.output
    assert calls[-1][2]["command_id"] == "cmd_one"


def test_cli_passes_selected_hunk_ids(monkeypatch):
    calls = []

    class Client:
        workspace_id = "ws_one"

        def request(self, method, path, body=None):
            calls.append((method, path, body))
            return {}

    monkeypatch.setattr(CoreClient, "discover", lambda *a: Client())
    result = CliRunner().invoke(
        app,
        [
            "changes",
            "restore-preview",
            "--session",
            "ses_one",
            "--task",
            "task_one",
            "--change",
            "chg_one",
            "--hunk",
            "a" * 64,
            "--hunk",
            "b" * 64,
        ],
    )
    assert result.exit_code == 0, result.output
    assert calls[0][1].endswith("/restores/preview")
    assert calls[0][2]["hunk_ids"] == ["a" * 64, "b" * 64]


def test_cli_readonly_delivery_and_fixed_version_export(monkeypatch):
    calls = []

    class Client:
        workspace_id = "ws_one"

        def request(self, method, path, body=None):
            calls.append((method, path, body))
            return {"patch": "complete patch\n", "patch_digest": "a" * 64}

    monkeypatch.setattr(CoreClient, "discover", lambda *a: Client())
    runner = CliRunner()
    scope = ["--session", "ses_one", "--task", "task_one"]
    assert runner.invoke(app, ["changes", "commands", *scope]).exit_code == 0
    assert calls[-1][0] == "GET" and "/changes/commands?" in calls[-1][1]
    assert runner.invoke(app, ["changes", "git", *scope, "--staged"]).exit_code == 0
    assert calls[-1][0] == "GET" and "staged=1" in calls[-1][1]
    result = runner.invoke(
        app, ["changes", "export-patch", *scope, "--change", "chg_one", "--version", "3", "--raw"]
    )
    assert result.exit_code == 0, result.output
    assert result.stdout == "complete patch\n"
    assert calls[-1][2]["versions"] == {"chg_one": 3}
    count = len(calls)
    result = runner.invoke(
        app,
        [
            "changes",
            "export-patch",
            *scope,
            "--change",
            "chg_one",
            "--change",
            "chg_two",
            "--version",
            "3",
        ],
    )
    assert result.exit_code == 2
    assert len(calls) == count


def test_cli_maintenance_binds_record_versions_and_command_ids(monkeypatch):
    calls = []

    class Client:
        workspace_id = "ws_one"

        def request(self, method, path, body=None):
            calls.append((method, path, body))
            return {}

    monkeypatch.setattr(CoreClient, "discover", lambda *args: Client())
    runner = CliRunner()
    for command in ("pin", "reconcile", "restore-preview"):
        result = runner.invoke(
            app,
            [
                "changes",
                command,
                "--session",
                "ses_one",
                "--task",
                "task_one",
                "--change",
                "chg_one",
                "--version",
                "3",
                "--command-id",
                "cmd_one",
            ],
        )
        assert result.exit_code == 0, result.output
        assert calls[-1][2]["versions"] == {"chg_one": 3}
        assert calls[-1][2]["command_id"] == "cmd_one"
    result = runner.invoke(
        app,
        [
            "changes",
            "restore-reconcile",
            "--session",
            "ses_one",
            "--operation",
            "rst_one",
            "--version",
            "4",
            "--command-id",
            "cmd_check",
        ],
    )
    assert result.exit_code == 0, result.output
    assert calls[-1][1].endswith("/restores/rst_one/reconcile")
    assert calls[-1][2] == {"command_id": "cmd_check", "row_version": 4}

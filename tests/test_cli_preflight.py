from __future__ import annotations

import pytest
from typer.testing import CliRunner

from morrow.application.command_catalog import validate_headless_prompt
from morrow.interfaces import attach_cli
from morrow.interfaces.cli import app

runner = CliRunner()


@pytest.mark.parametrize(
    "extra_args",
    [
        ["--client-message-id", "bad key", "--message", "valid"],
        ["--message", "secret-prefix-" + ("x" * 4083)],
    ],
)
def test_attach_new_session_preflight_rejects_before_discover_without_leaking_body(
    monkeypatch: pytest.MonkeyPatch, tmp_path, extra_args: list[str]
) -> None:
    def fail_discover(*args, **kwargs):
        raise AssertionError("CoreClient.discover must not run on invalid attach message preflight")

    monkeypatch.setattr(attach_cli.CoreClient, "discover", fail_discover)

    result = runner.invoke(
        app,
        ["attach", "--new-session", "--state-root", str(tmp_path), *extra_args],
    )

    assert result.exit_code == 2
    assert "Invalid attach message or --client-message-id" in result.stderr
    assert "secret-prefix-" not in result.stderr
    assert "secret-prefix-" not in result.stdout


def test_attach_preflight_allows_valid_message_with_workflow_reference() -> None:
    intent = attach_cli._plan_attach_intent(
        workspace_id=None,
        session_id=None,
        core_workspace_id=None,
        message="hello",
        client_message_id=None,
        wait_seconds=30.0,
        workflow_reference="wf_demo@wrev_1",
        workflow_run_id=None,
        action=None,
        operation_id=None,
        expected_revision=None,
        title=None,
        checkpoint_id=None,
        command_id=None,
        create_command_id=None,
        new_session=True,
        open_gui=False,
        list_sessions=False,
        json_output=False,
    )

    assert intent.mode == "message"
    assert intent.workflow_reference == {
        "workflow_reference": {
            "workflow_definition_id": "wf_demo",
            "workflow_revision_id": "wrev_1",
        }
    }


@pytest.mark.parametrize(
    ("args", "expected_detail"),
    [
        (["run", "hello"], "headless run requires an explicit --workspace"),
        (
            ["run", "--workspace", "{ws}", "--prompt", "hi", "there"],
            "provide the prompt either as an argument or with --prompt",
        ),
        (["run", "--workspace", "{ws}", "   "], "headless run requires an explicit prompt"),
        (["run", "--workspace", "{ws}", "/help"], validate_headless_prompt("/help")),
        (
            ["run", "--workspace", "{ws}", "--reasoning-effort", "bogus", "hello"],
            "invalid --reasoning-effort",
        ),
        (
            ["run", "--workspace", "{ws}", "--run-timeout-seconds", "0", "hello"],
            "invalid --run-timeout-seconds",
        ),
    ],
)
def test_run_headless_manual_validation_emits_start_rejected_prefix(
    tmp_path, args: list[str], expected_detail: str | None
) -> None:
    assert expected_detail is not None
    resolved_args = [arg.format(ws=str(tmp_path)) for arg in args]
    result = runner.invoke(app, resolved_args)

    assert result.exit_code == 2
    assert result.stdout == ""
    assert f"headless_outcome=start_rejected: {expected_detail}" in result.stderr


def test_run_headless_rejects_missing_workspace_and_slash_command_distinctly_with_empty_stdout(
    tmp_path,
) -> None:
    missing_ws = runner.invoke(app, ["run", "/accept"])
    slash_with_ws = runner.invoke(app, ["run", "--workspace", str(tmp_path), "/accept"])

    assert missing_ws.exit_code == 2
    assert slash_with_ws.exit_code == 2
    assert missing_ws.stdout == ""
    assert slash_with_ws.stdout == ""
    assert "headless_outcome=start_rejected: headless run requires an explicit --workspace" in (
        missing_ws.stderr
    )
    assert (
        "headless_outcome=start_rejected: headless run does not execute local command /accept"
        in (slash_with_ws.stderr)
    )
    assert missing_ws.stderr != slash_with_ws.stderr

    help_res = runner.invoke(app, ["run", "--help"], env={"COLUMNS": "120", "NO_COLOR": "1"})
    assert help_res.exit_code == 0
    normalized_help = " ".join(help_res.output.replace("│", " ").split())
    assert "schema_version=2" in normalized_help
    assert "--workspace" in normalized_help
    assert "--prompt" in normalized_help

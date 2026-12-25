import json
import os

import pytest
from typer.testing import CliRunner

from morrow.interfaces.cli import app
from morrow.interfaces.core_client import CoreClient, CoreConnectionError, _read, publish_connection


def test_private_discovery_permissions_cleanup_and_unsafe_address(tmp_path):
    with publish_connection(
        tmp_path, "ws_test", "http://127.0.0.1:12345", "synthetic-private-token"
    ):
        path = tmp_path / "core-connections/ws_test.json"
        assert path.stat().st_mode & 0o777 == 0o600
        assert path.parent.stat().st_mode & 0o777 == 0o700
        assert _read(path)["workspace_id"] == "ws_test"
        os.chmod(path, 0o644)
        with pytest.raises(CoreConnectionError, match="private"):
            _read(path)
        os.chmod(path, 0o600)
    assert not path.exists()
    for address in (
        "https://example.test",
        "http://example.test:80",
        "http://u:p@127.0.0.1:80",
        "http://127.0.0.1:80/bad",
    ):
        with pytest.raises(CoreConnectionError):
            CoreClient({"base_url": address, "token": "never-print", "workspace_id": "ws_test"})


def test_attach_uses_scoped_api_external_id_and_no_writer(monkeypatch):
    calls = []

    class FakeClient:
        workspace_id = "ws_default"

        def request(self, method, path, body=None):
            calls.append((method, path, body))
            if path.endswith("/interactions"):
                return {
                    "receipt": {"status": "queued", "client_message_id": body["client_message_id"]}
                }
            return {"session": {"session_id": "ses_test"}}

    monkeypatch.setattr(CoreClient, "discover", lambda *_: FakeClient())
    result = CliRunner().invoke(
        app,
        [
            "attach",
            "--workspace-id",
            "ws_second",
            "--session-id",
            "ses_test",
            "--message",
            "CLI hello",
            "--client-message-id",
            "cli.once",
            "--workflow-reference",
            "pipeline@wrev_published",
        ],
    )
    assert result.exit_code == 0, result.output
    assert calls[-1] == (
        "POST",
        "/v1/workspaces/ws_second/sessions/ses_test/interactions",
        {
            "client_message_id": "cli.once",
            "text": "CLI hello",
            "workflow_reference": {
                "workflow_definition_id": "pipeline",
                "workflow_revision_id": "wrev_published",
            },
        },
    )
    assert json.loads(result.stdout)["receipt"]["status"] == "queued"
    assert "cli.once" in result.stderr


def test_attach_keeps_prompting_after_invalid_workflow_command(monkeypatch):
    calls = []

    class FakeClient:
        workspace_id = "ws_default"

        def request(self, method, path, body=None):
            calls.append((method, path, body))
            return {"session": {"session_id": "ses_test"}}

    monkeypatch.setattr(CoreClient, "discover", lambda *_: FakeClient())
    result = CliRunner().invoke(
        app,
        ["attach", "--session-id", "ses_test"],
        input="/workflow-confirm cmd_wrong invalid\n/stop wrun_selected 7\n/exit\n",
    )
    assert result.exit_code == 0, result.output
    assert "Invalid command version" in result.output
    method, path, body = calls[-1]
    assert method == "POST" and path.endswith("/ses_test/workflow-operations")
    assert (body["action"], body["workflow_run_id"], body["expected_row_version"]) == (
        "cancel",
        "wrun_selected",
        7,
    )


@pytest.mark.parametrize("workflow_count", [0, 1, 2])
def test_bare_attach_stop_lists_only_controllable_workflows(monkeypatch, workflow_count):
    calls = []

    def workflow(index, actions):
        return {
            "owner": "workflow",
            "control_channel": "workflow_operation" if index == 0 else "workflow_run",
            "workflow_run_id": f"wrun_test{index}",
            "row_version": index + 4,
            "allowed_actions": actions,
        }

    class Client:
        workspace_id = "ws_default"

        def request(self, method, path, body=None):
            calls.append((method, path, body))
            if path.endswith("/queue"):
                return {"active_agent_run_id": None, "revision": 3}
            if path.endswith("/snapshot"):
                return {
                    "execution": {
                        "revision": 99,
                        "executions": [
                            *[workflow(i, ["stop"]) for i in range(workflow_count)],
                            workflow(9, ["resume"]),
                        ],
                    }
                }
            return {"session": {"session_id": "ses_test"}}

    monkeypatch.setattr(CoreClient, "discover", lambda *_: Client())
    for args, input_text in ((["--action", "stop"], None), ([], "/stop\n/exit\n")):
        result = CliRunner().invoke(
            app, ["attach", "--session-id", "ses_test", *args], input=input_text
        )
        assert result.exit_code == 0, result.output
        if workflow_count:
            for i in range(workflow_count):
                assert f"/stop wrun_test{i} {i + 4}" in result.stdout
        else:
            assert "No stoppable run" in result.stdout
        assert "wrun_test9" not in result.stdout
    assert all(method == "GET" for method, _, _ in calls)


def test_attach_stop_uses_queue_revision_and_does_not_retry_stale_workflow(monkeypatch):
    calls = []

    class Client:
        workspace_id = "ws_default"

        def request(self, method, path, body=None):
            calls.append((method, path, body))
            if path.endswith("/queue"):
                return {"active_agent_run_id": "arun_live", "revision": 12}
            if path.endswith("/control"):
                return {"stopped": True}
            if path.endswith("/workflow-operations"):
                raise CoreConnectionError("Core rejected this operation (HTTP 409)")
            return {"session": {"session_id": "ses_test"}}

    monkeypatch.setattr(CoreClient, "discover", lambda *_: Client())
    run = CliRunner().invoke(
        app, ["attach", "--session-id", "ses_test", "--action", "stop", "--command-id", "cmd_stop"]
    )
    assert run.exit_code == 0, run.output
    assert calls[-1][2] == {
        "command_id": "cmd_stop",
        "action": "stop",
        "target_agent_run_id": "arun_live",
        "expected_revision": 12,
    }
    stale = CliRunner().invoke(
        app,
        ["attach", "--session-id", "ses_test"],
        input="/stop wrun_stale 3\n/stop\n/exit\n",
    )
    assert stale.exit_code == 0 and "HTTP 409" in stale.stderr
    assert sum(path.endswith("/workflow-operations") for _, path, _ in calls) == 1
    assert calls[-1][1].endswith("/control")


@pytest.mark.parametrize(
    "receipt_state", ["queued", "consumed", "blocked", "withdrawn", "disconnect"]
)
def test_attach_wait_is_bounded_and_returns_to_prompt(monkeypatch, receipt_state):
    from types import SimpleNamespace

    from morrow.interfaces import attach_cli

    submitted = []
    lookups = []
    delays = []
    clock = 0.0

    def sleep(delay):
        nonlocal clock
        delays.append(delay)
        clock += delay

    monkeypatch.setattr(attach_cli, "time", SimpleNamespace(monotonic=lambda: clock, sleep=sleep))

    class Client:
        workspace_id = "ws_default"

        def request(self, method, path, body=None, *, timeout=30):
            if path.endswith("/queue"):
                return {"paused": True, "active_agent_run_id": None, "revision": 1}
            if method == "POST":
                submitted.append(body["client_message_id"])
                return {"receipt": {"status": "queued"}}
            if "/interactions/" in path:
                key = path.rsplit("/", 1)[-1]
                lookups.append((key, timeout))
                if len(submitted) == 1 and timeout < 30:
                    if receipt_state == "disconnect":
                        raise CoreConnectionError("Connection interrupted")
                    return {"receipt": {"status": receipt_state, "reason": "fixture_reason"}}
                return {"receipt": {"status": "settled", "turn_id": "turn_ok"}}
            if path.endswith("/timeline"):
                return {
                    "items": [
                        {
                            "kind": "assistant_message",
                            "source": {"turn_id": "turn_ok"},
                            "content": "Second reply received",
                        }
                    ]
                }
            if path.endswith("/workflow-operations"):
                return {"operations": []}
            return {"session": {"session_id": "ses_test"}}

    monkeypatch.setattr(CoreClient, "discover", lambda *_: Client())
    result = CliRunner().invoke(
        app,
        ["attach", "--session-id", "ses_test"],
        input="first request\n/receipt cli.old\nsecond request\n/exit\n",
    )
    assert result.exit_code == 0, result.output
    assert len(submitted) == 2 and submitted[0] != submitted[1]
    assert any(key == "cli.old" for key, _ in lookups)
    assert "Second reply received" in result.stdout
    assert all(0 < timeout <= 5 for key, timeout in lookups if key != "cli.old")
    if receipt_state == "consumed":
        assert clock == pytest.approx(30)
        assert delays[:4] == [0.1, 0.2, 0.4, 0.8] and max(delays) <= 1
        assert "等待回执超时" in result.stdout
        assert "wait expired" not in result.stdout
        assert f"/receipt {submitted[0]}" in result.stdout
        assert f"/reply {submitted[0]}" in result.stdout
        assert "等待期间本终端输入暂不受理" in result.stderr
        assert "--action stop" in result.stderr
        assert result.stderr.count("--action stop") == 1
    elif receipt_state == "queued":
        assert clock == 0
        assert "处于暂停队列中" in result.stdout
        assert "paused session" not in result.stdout
        assert f"/receipt {submitted[0]}" in result.stdout
        assert f"/reply {submitted[0]}" in result.stdout
    elif receipt_state == "disconnect":
        assert clock == 0
        assert "回执查询中断" in result.stderr
        assert "Receipt lookup interrupted" not in result.stderr
        assert f"/receipt {submitted[0]}" in result.stderr
        assert f"/reply {submitted[0]}" in result.stderr
    else:
        assert clock == 0 and "fixture_reason" in result.stdout
    assert submitted[0] in result.output


def test_attach_reply_recovers_an_older_full_body_without_resubmitting(monkeypatch):
    from types import SimpleNamespace

    from morrow.interfaces import attach_cli

    key = "cli.fixed"
    long_body = "完整内容 " * 3500
    clock = 0.0
    reads = []
    posts = []

    def sleep(seconds):
        nonlocal clock
        clock += seconds

    class Client:
        workspace_id = "ws_default"

        def request(self, method, path, body=None, *, timeout=30):
            prefix = "/v1/workspaces/ws_default/sessions/ses_test"
            assert path.startswith(prefix)
            suffix = path.removeprefix(prefix)
            if method == "POST":
                posts.append(body)
                return {"receipt": {"status": "queued"}}
            reads.append(suffix)
            if suffix == "/interactions/" + key:
                return {
                    "receipt": {
                        "status": "consumed" if timeout <= 5 else "settled",
                        "turn_id": "turn_bound",
                    }
                }
            if suffix == "/timeline":
                return {
                    "items": [
                        {
                            "kind": "assistant_message",
                            "source": {"turn_id": "turn_other"},
                            "content": "OTHER INPUT",
                        }
                    ],
                    "next_cursor": "older+page",
                }
            if suffix == "/timeline?before=older%2Bpage":
                return {
                    "items": [
                        {
                            "kind": "assistant_message",
                            "source": {"turn_id": "turn_bound", "record_id": "rec_final"},
                            "content_ref": "/ignored/content/rec_final",
                            "content": None,
                        }
                    ],
                    "next_cursor": None,
                }
            if suffix == "/content/rec_final":
                return {"content": long_body}
            return {"session": {"session_id": "ses_test"}}

    monkeypatch.setattr(CoreClient, "discover", lambda *_: Client())
    monkeypatch.setattr(attach_cli, "uuid4", lambda: SimpleNamespace(hex="fixed"))
    monkeypatch.setattr(attach_cli, "time", SimpleNamespace(monotonic=lambda: clock, sleep=sleep))
    result = CliRunner().invoke(
        app,
        ["attach", "--session-id", "ses_test", "--wait-seconds", "0.25"],
        input="check history\n/reply cli.fixed\n/exit\n",
    )
    assert result.exit_code == 0, result.output
    assert clock == pytest.approx(0.25)
    assert posts == [{"client_message_id": key, "text": "check history"}]
    assert "/reply " + key in result.stdout
    assert long_body in result.stdout
    assert "OTHER INPUT" not in result.stdout
    assert reads[-3:] == ["/timeline", "/timeline?before=older%2Bpage", "/content/rec_final"]


def test_discover_other_workspace_after_startup_removal(tmp_path, monkeypatch):
    with publish_connection(tmp_path, "ws_start", "http://127.0.0.1:12345", "fixture"):
        meta = {
            "workspace_id": "",
            "core_workspace_id": "ws_start",
            "workspace_scoped_workflows": True,
        }
        monkeypatch.setattr(CoreClient, "request", lambda *_: meta)
        client = CoreClient.discover(tmp_path, target_workspace_id="ws_other")
        assert client.workspace_id == "ws_start"
        assert client.workspace_scoped_workflows


def test_attach_help_shows_subset_and_blocks_local_commands_while_allowing_clear_paths(monkeypatch):
    interactions = []

    class Client:
        workspace_id = "ws_default"

        def request(self, method, path, body=None, **_kwargs):
            if method == "POST" and path.endswith("/interactions"):
                interactions.append(body["text"])
                return {"receipt": {"status": "settled", "turn_id": "turn_1"}}
            if method == "GET" and "/interactions/" in path:
                return {"receipt": {"status": "settled", "turn_id": "turn_1"}}
            if path.endswith("/timeline"):
                return {
                    "items": [
                        {
                            "kind": "assistant_message",
                            "source": {"turn_id": "turn_1"},
                            "content": "ok",
                        }
                    ]
                }
            if path.endswith("/workflow-operations"):
                return {"operations": []}
            return {"session": {"session_id": "ses_test"}}

    monkeypatch.setattr(CoreClient, "discover", lambda *_: Client())
    result = CliRunner().invoke(
        app,
        ["attach", "--session-id", "ses_test"],
        input=(
            "/help\n"
            "/accept\n"
            "/new\n"
            "/task show\n"
            "/status\n"
            "/foo\n"
            "/exit extra\n"
            "/tmp/a.py 解释一下\n"
            "ordinary chat\n"
            "/exit\n"
        ),
    )

    assert result.exit_code == 0, result.output
    assert "attach 模式可用命令" in result.stdout
    help_block = result.stdout.split("attach 模式可用命令", 1)[1].split("attach 控制：", 1)[0]
    for supported in (
        "/stop",
        "/receipt",
        "/reply",
        "/workflow-operations",
        "/workflow-details",
        "/workflow-confirm",
        "/workflow-reject",
        "/exit",
    ):
        assert supported in help_block
    for local_only in ("/accept", "/task", "/workspace", "/preferences", "/compact", "/recovery"):
        assert local_only not in help_block
    assert "不支持本地命令 /accept" in result.stderr
    assert "不支持本地命令 /new" in result.stderr
    assert "不支持本地命令 /task" in result.stderr
    assert "不支持本地命令 /status" in result.stderr
    assert "单段输入未发送给模型" in result.stderr
    assert "用法：/exit" in result.stderr
    assert interactions == ["/tmp/a.py 解释一下", "ordinary chat"]


def test_attach_interactive_help_supports_short_all_and_command_lookup(monkeypatch):
    import unicodedata

    def display_width(text: str) -> int:
        return sum(2 if unicodedata.east_asian_width(ch) in {"W", "F"} else 1 for ch in text)

    class Client:
        workspace_id = "ws_core"

        def request(self, method, path, body=None, **_kwargs):
            return {"session": {"session_id": "ses_live"}}

    monkeypatch.setattr(CoreClient, "discover", lambda *_: Client())

    short_res = CliRunner().invoke(
        app, ["attach", "--session-id", "ses_live"], input="/help\n/exit\n"
    )
    assert short_res.exit_code == 0, short_res.output
    short_lines = short_res.stdout.split("attach 模式可用命令", 1)[1].split(
        "已断开 attach 连接", 1
    )[0]
    short_lines = [
        "attach 模式可用命令" + short_lines.splitlines()[0],
        *short_lines.splitlines()[1:],
    ]
    assert all(display_width(line) <= 80 for line in short_lines)
    assert "/help all" in short_res.stdout
    assert "/help <命令>" in short_res.stdout

    full_res = CliRunner().invoke(
        app,
        ["attach", "--session-id", "ses_live"],
        input="/help all\n/help /stop\n/help stop\n/help /status\n/help nonexistent\n/help a b\n/exit\n",
    )
    assert full_res.exit_code == 0, full_res.output
    assert "attach 模式完整命令" in full_res.stdout
    assert "/workflow-confirm <OPERATION_ID> <REVISION>" in full_res.stdout
    assert "作用范围：指定工作流操作与修订" in full_res.stdout
    assert "用法：/stop [RUN_ID ROW_VERSION]" in full_res.stdout
    assert full_res.stdout.count("用法：/stop [RUN_ID ROW_VERSION]") == 2
    assert "/status 仅用于本地 REPL 模式，attach 客户端不支持" in full_res.stdout
    assert "未找到命令：nonexistent" in full_res.stdout
    assert "usage: /help [all|<命令>]" in full_res.stderr


def test_attach_m03_02_create_replay_message_identity_and_independent_sessions(monkeypatch):
    from morrow.interfaces.core_client import CoreRequestUncertainError

    sessions = {}
    session_commands = {}
    interactions = {}
    calls = []
    fail_create_once = {"armed": True}
    fail_post_once = {"armed": False}
    counter = {"ses": 0, "turn": 0}

    class StatefulCoreClient:
        workspace_id = "ws_core"

        def request(self, method, path, body=None, **_kwargs):
            calls.append((method, path, body))
            if method == "GET" and path == "/v1/workspaces/ws_core/sessions?archived=false":
                return {"sessions": list(sessions.values())}
            if method == "POST" and path == "/v1/workspaces/ws_core/sessions":
                cid = body["command_id"]
                if fail_create_once["armed"]:
                    fail_create_once["armed"] = False
                    if cid not in session_commands:
                        counter["ses"] += 1
                        sid = f"ses_{counter['ses']}"
                        sessions[sid] = {"session_id": sid, "updated_at": "2026-01-01T00:00:00Z"}
                        session_commands[cid] = sid
                    raise CoreRequestUncertainError("Simulated lost create response")
                if cid in session_commands:
                    sid = session_commands[cid]
                else:
                    counter["ses"] += 1
                    sid = f"ses_{counter['ses']}"
                    sessions[sid] = {"session_id": sid, "updated_at": "2026-01-01T00:00:00Z"}
                    session_commands[cid] = sid
                return {"result": {"session": sessions[sid]}}
            if method == "GET" and path.startswith("/v1/workspaces/ws_core/sessions/ses_"):
                parts = path.split("/")
                sid = parts[5]
                if len(parts) == 6:
                    return {"session": sessions[sid]}
                if parts[6] == "interactions" and len(parts) == 8:
                    key = parts[7]
                    return {"receipt": interactions[(sid, key)]["receipt"]}
            if method == "POST" and path.endswith("/interactions"):
                sid = path.split("/")[5]
                key = body["client_message_id"]
                payload_sig = (body["text"], body.get("workflow_reference"))
                existing = interactions.get((sid, key))
                if existing is not None and existing["sig"] != payload_sig:
                    raise CoreConnectionError("Core rejected this operation (HTTP 409)")
                if existing is None:
                    counter["turn"] += 1
                    interactions[(sid, key)] = {
                        "sig": payload_sig,
                        "receipt": {
                            "status": "settled",
                            "client_message_id": key,
                            "turn_id": f"turn_{counter['turn']}",
                        },
                    }
                if fail_post_once["armed"]:
                    fail_post_once["armed"] = False
                    raise CoreRequestUncertainError("Simulated lost interaction response")
                return {"receipt": interactions[(sid, key)]["receipt"]}
            raise AssertionError(f"Unexpected call: {method} {path}")

    monkeypatch.setattr(CoreClient, "discover", lambda *_: StatefulCoreClient())

    # 1. Create POST loses response: stops with --create-command-id and --list hint, no blind retry.
    lost_create = CliRunner().invoke(
        app,
        [
            "attach",
            "--new-session",
            "--create-command-id",
            "cmd_create_1",
            "--message",
            "hello",
            "--client-message-id",
            "cli.msg1",
        ],
    )
    assert lost_create.exit_code == 2
    assert "create_command_id: cmd_create_1" in lost_create.stderr
    assert "--list" in lost_create.stderr
    assert len(sessions) == 1
    assert sum(1 for m, p, _ in calls if m == "POST" and p.endswith("/sessions")) == 1

    # 2. Replaying with same --create-command-id recovers same session; message POST loses response.
    fail_post_once["armed"] = True
    lost_msg = CliRunner().invoke(
        app,
        [
            "attach",
            "--new-session",
            "--create-command-id",
            "cmd_create_1",
            "--message",
            "hello",
            "--client-message-id",
            "cli.msg1",
        ],
    )
    assert lost_msg.exit_code == 2
    assert len(sessions) == 1
    assert "workspace_id: ws_core" in lost_msg.stderr
    assert "session_id: ses_1" in lost_msg.stderr
    assert "client_message_id: cli.msg1" in lost_msg.stderr
    assert "--action receipt" in lost_msg.stderr

    # 3. Retrying message against recovered ses_1 with identical identity returns same turn.
    retry_msg = CliRunner().invoke(
        app,
        [
            "attach",
            "--session-id",
            "ses_1",
            "--message",
            "hello",
            "--client-message-id",
            "cli.msg1",
        ],
    )
    assert retry_msg.exit_code == 0, retry_msg.output
    assert json.loads(retry_msg.stdout)["receipt"]["turn_id"] == "turn_1"
    assert len(interactions) == 1

    # 4. Same session + same client_message_id + different text raises 409 conflict and stops.
    conflict = CliRunner().invoke(
        app,
        [
            "attach",
            "--session-id",
            "ses_1",
            "--message",
            "changed text",
            "--client-message-id",
            "cli.msg1",
        ],
    )
    assert conflict.exit_code == 2
    assert "HTTP 409" in conflict.stderr

    # 5. Two independent --new-session invocations with identical message create two distinct sessions.
    for _ in range(2):
        res = CliRunner().invoke(app, ["attach", "--new-session", "--message", "identical text"])
        assert res.exit_code == 0, res.output
    assert len(sessions) == 3
    create_cids = [b["command_id"] for m, p, b in calls if m == "POST" and p.endswith("/sessions")]
    assert len(set(create_cids[-2:])) == 2


@pytest.mark.parametrize(
    "bad_args",
    [
        ["--session-id", "ses_1", "--new-session"],
        ["--session-id", "ses_1", "--message", "hi", "--action", "history"],
        ["--list", "--message", "hi"],
        ["--list", "--action", "history"],
        ["--list", "--session-id", "ses_1"],
        ["--list", "--new-session"],
        ["--open-gui", "--action", "history"],
        ["--open-gui", "--message", "hi"],
        ["--open-gui", "--list"],
        ["--open-gui", "--session-id", "ses_1"],
        ["--session-id", "ses_1", "--action", "unknown-action"],
        ["--session-id", "ses_1", "--action", "rename"],
        ["--session-id", "ses_1", "--action", "pin", "--title", "bad"],
        ["--session-id", "ses_1", "--action", "workflow-details"],
        ["--session-id", "ses_1", "--action", "workflow-confirm", "--operation-id", "op_1"],
        ["--session-id", "ses_1", "--action", "workflow-reject", "--expected-revision", "2"],
        ["--session-id", "ses_1", "--action", "workflow-stop", "--workflow-run-id", "wrun_1"],
        ["--session-id", "ses_1", "--action", "stop", "--expected-revision", "2"],
        ["--session-id", "ses_1", "--action", "stop", "--workflow-run-id", "wrun_1"],
        ["--session-id", "ses_1", "--action", "receipt"],
        ["--session-id", "ses_1", "--action", "reply"],
        ["--new-session", "--action", "receipt", "--client-message-id", "cli.1"],
        ["--session-id", "ses_1", "--create-command-id", "cmd_c"],
        ["--session-id", "ses_1", "--message", "hi", "--command-id", "cmd_1"],
        ["--session-id", "ses_1", "--action", "history", "--command-id", "cmd_1"],
        ["--session-id", "ses_1", "--action", "history", "--workflow-reference", "p@v1"],
        ["--session-id", "ses_1", "--message", "hi", "--workflow-reference", "invalid"],
        ["--session-id", "ses_1", "--wait-seconds", "nan"],
    ],
)
def test_attach_m03_03_preflight_rejects_invalid_args_before_any_side_effect(monkeypatch, bad_args):
    import webbrowser

    from morrow.interfaces import attach_cli

    discovered = []
    browser_opened = []
    requests = []

    def fail_discover(*_args, **_kwargs):
        discovered.append(True)
        raise AssertionError("discover must not run on invalid attach arguments")

    monkeypatch.setattr(CoreClient, "discover", fail_discover)
    monkeypatch.setattr(webbrowser, "open", lambda url: browser_opened.append(url))
    monkeypatch.setattr(attach_cli.CoreClient, "request", lambda *a, **kw: requests.append(a))

    result = CliRunner().invoke(app, ["attach", *bad_args])
    assert result.exit_code == 2
    assert discovered == []
    assert browser_opened == []
    assert requests == []


@pytest.mark.parametrize(
    ("args", "input_text", "expected_methods", "expected_sessions"),
    [
        (["--list"], None, ["GET"], 1),
        (["--new-session"], "/exit\n", ["POST", "GET"], 2),
        (["--session-id", "ses_1", "--message", "hello"], None, ["GET", "POST"], 1),
        (["--session-id", "ses_1", "--action", "history"], None, ["GET", "GET"], 1),
        (["--session-id", "ses_1", "--action", "workflow-operations"], None, ["GET", "GET"], 1),
        (
            [
                "--session-id",
                "ses_1",
                "--action",
                "workflow-confirm",
                "--operation-id",
                "op_1",
                "--expected-revision",
                "3",
            ],
            None,
            ["GET", "POST"],
            1,
        ),
    ],
)
def test_attach_m03_03_valid_matrix_and_session_counts(
    monkeypatch, args, input_text, expected_methods, expected_sessions
):
    sessions = {"ses_1": {"session_id": "ses_1", "updated_at": "2026-01-01T00:00:00Z"}}
    calls = []

    class Client:
        workspace_id = "ws_default"

        def request(self, method, path, body=None, **_kwargs):
            calls.append((method, path, body))
            if path.endswith("/sessions?archived=false"):
                return {"sessions": list(sessions.values())}
            if method == "POST" and path.endswith("/sessions"):
                sessions["ses_2"] = {"session_id": "ses_2", "updated_at": "2026-01-01T00:00:01Z"}
                return {"result": {"session": sessions["ses_2"]}}
            if path.endswith("/timeline"):
                return {"items": []}
            if path.endswith("/workflow-operations"):
                return {"operations": []}
            if path.endswith("/workflow-operations/op_1"):
                return {"operation": {"command_id": "op_1", "state": "confirmed"}}
            if path.endswith("/interactions"):
                return {
                    "receipt": {"status": "queued", "client_message_id": body["client_message_id"]}
                }
            return {"session": sessions["ses_1"]}

    monkeypatch.setattr(CoreClient, "discover", lambda *_: Client())
    result = CliRunner().invoke(app, ["attach", *args], input=input_text)
    assert result.exit_code == 0, result.output
    assert [m for m, _, _ in calls] == expected_methods
    assert len(sessions) == expected_sessions


def test_attach_m03_03_server_conflict_stops_after_read(monkeypatch):
    calls = []

    class Client:
        workspace_id = "ws_default"

        def request(self, method, path, body=None, **_kwargs):
            calls.append((method, path, body))
            if path.endswith("/metadata") and method == "GET":
                return {"revision": 4}
            if path.endswith("/metadata") and method == "PATCH":
                raise CoreConnectionError("Core rejected this operation (HTTP 409)")
            return {"session": {"session_id": "ses_1", "updated_at": "t1"}}

    monkeypatch.setattr(CoreClient, "discover", lambda *_: Client())
    result = CliRunner().invoke(
        app,
        ["attach", "--session-id", "ses_1", "--action", "rename", "--title", "Updated"],
    )
    assert result.exit_code == 2
    assert "HTTP 409" in result.stderr
    assert [m for m, _, _ in calls] == ["GET", "GET", "PATCH"]


def test_attach_m03_04_slash_commands_and_verbatim_submission(monkeypatch):
    posts = []
    controls = []

    class Client:
        workspace_id = "ws_default"

        def request(self, method, path, body=None, **_kwargs):
            if method == "POST" and path.endswith("/interactions"):
                posts.append(body["text"])
                return {"receipt": {"status": "settled", "turn_id": "turn_1"}}
            if method == "POST" and path.endswith("/control"):
                controls.append(body)
                return {"result": {"disposition": "requested"}}
            if method == "GET" and "/interactions/" in path:
                return {"receipt": {"status": "settled", "turn_id": "turn_1"}}
            if method == "GET" and path.endswith("/timeline"):
                return {
                    "items": [
                        {
                            "kind": "assistant_message",
                            "source": {"turn_id": "turn_1"},
                            "content": "reply ok",
                        }
                    ]
                }
            if method == "GET" and path.endswith("/workflow-operations"):
                return {"operations": []}
            return {"session": {"session_id": "ses_1"}}

    monkeypatch.setattr(CoreClient, "discover", lambda *_: Client())

    # Whitespace around /exit disconnects without POST or stop; invalid arity stays at prompt.
    res = CliRunner().invoke(
        app,
        ["attach", "--session-id", "ses_1"],
        input=(
            "/exit extra\n"
            "/stop wrun_only\n"
            "/workflow-confirm op_1 x\n"
            "/workflow-operations extra\n"
            "/status\n"
            "  leading and trailing  \n"
            "  /exit  \n"
        ),
    )
    assert res.exit_code == 0, res.output
    assert posts == ["  leading and trailing  "]
    assert controls == []
    assert "usage:" in res.stderr
    assert "不支持本地命令 /status" in res.stderr

    # Non-interactive --message still sends literal slash text verbatim.
    literal = CliRunner().invoke(
        app,
        ["attach", "--session-id", "ses_1", "--message", "/exit"],
    )
    assert literal.exit_code == 0, literal.output
    assert posts[-1] == "/exit"


def test_attach_m03_06_readonly_receipt_reply_stop_outcomes_and_real_subprocess_eof(
    monkeypatch, tmp_path
):
    import subprocess
    import sys

    # 1. Non-interactive --action receipt & reply reuse same helpers across states & pagination/expiry.
    receipt_map = {
        "cli.q": {"status": "queued", "turn_id": None},
        "cli.noturn": {"status": "settled", "turn_id": None},
        "cli.expired": {"status": "settled", "turn_id": "turn_exp"},
    }
    posts = []
    controls = []

    class Client:
        workspace_id = "ws_default"

        def request(self, method, path, body=None, **_kwargs):
            if method == "POST" and path.endswith("/interactions"):
                posts.append(body)
                return {
                    "receipt": {"status": "queued", "client_message_id": body["client_message_id"]}
                }
            if method == "GET" and "/interactions/" in path:
                key = path.rsplit("/", 1)[-1]
                return {"receipt": receipt_map[key]}
            if method == "GET" and path.endswith("/timeline"):
                return {
                    "items": [
                        {
                            "kind": "assistant_message",
                            "source": {"turn_id": "turn_other"},
                            "content": "UNRELATED REPLY",
                        }
                    ],
                    "next_cursor": "cursor_loop",
                }
            if method == "GET" and path.endswith("/timeline?before=cursor_loop"):
                return {
                    "items": [
                        {
                            "kind": "assistant_message",
                            "source": {"turn_id": "turn_exp", "record_id": "rec_exp"},
                            "content_ref": "/content/rec_exp",
                            "content": None,
                        }
                    ],
                    "next_cursor": "cursor_loop",
                }
            if method == "GET" and path.endswith("/content/rec_exp"):
                raise CoreConnectionError("Core rejected this operation (HTTP 410)")
            if method == "GET" and path.endswith("/queue"):
                return {"active_agent_run_id": "arun_1", "revision": 9}
            if method == "POST" and path.endswith("/control"):
                controls.append(body)
                return {"result": {"disposition": "requested"}, "command_disposition": "accepted"}
            return {"session": {"session_id": "ses_1"}}

    monkeypatch.setattr(CoreClient, "discover", lambda *_: Client())

    help_res = CliRunner().invoke(
        app, ["attach", "--help"], env={"COLUMNS": "200", "NO_COLOR": "1"}
    )
    assert "interactive prompt only" in " ".join(help_res.output.replace("│", " ").split())

    msg_only = CliRunner().invoke(
        app,
        ["attach", "--session-id", "ses_1", "--message", "hi", "--wait-seconds", "15"],
    )
    assert msg_only.exit_code == 0, msg_only.output
    assert len(posts) == 1

    queued_receipt = CliRunner().invoke(
        app,
        ["attach", "--session-id", "ses_1", "--action", "receipt", "--client-message-id", "cli.q"],
    )
    assert queued_receipt.exit_code == 0
    queued_data = json.loads(queued_receipt.stdout)
    assert queued_data["workspace_id"] == "ws_default"
    assert queued_data["session_id"] == "ses_1"
    assert queued_data["receipt"]["status"] == "queued"
    assert "not completed yet" in queued_receipt.stderr

    no_turn = CliRunner().invoke(
        app,
        [
            "attach",
            "--session-id",
            "ses_1",
            "--action",
            "reply",
            "--client-message-id",
            "cli.noturn",
        ],
    )
    assert no_turn.exit_code == 0
    assert "settled without a chat turn" in no_turn.stdout

    expired = CliRunner().invoke(
        app,
        [
            "attach",
            "--session-id",
            "ses_1",
            "--action",
            "reply",
            "--client-message-id",
            "cli.expired",
        ],
    )
    assert expired.exit_code == 0
    assert "expired" in expired.stdout
    assert "UNRELATED REPLY" not in expired.stdout

    # 2. Stop outcome distinguishes requested vs confirmed (with queue revision & target run).
    stop_req = CliRunner().invoke(
        app,
        ["attach", "--session-id", "ses_1", "--action", "stop", "--json"],
    )
    assert stop_req.exit_code == 0, stop_req.output
    stop_payload = json.loads(stop_req.stdout)
    assert stop_payload["stop_outcome"] == "requested"
    assert stop_payload["target_agent_run_id"] == "arun_1"
    assert stop_payload["expected_revision"] == 9
    assert controls[-1]["expected_revision"] == 9

    # 3. Real subprocess empty stdin -> catches Typer/Click Abort on EOF and exits 0 with 0 POSTs.
    post_log = tmp_path / "sub_posts.json"
    sub_code = (
        "import json, pathlib\n"
        "from morrow.interfaces.core_client import CoreClient\n"
        "from morrow.interfaces.cli import app\n"
        "log = pathlib.Path(" + repr(str(post_log)) + ")\n"
        "class C:\n"
        "    workspace_id = 'ws_live'\n"
        "    def request(self, method, path, body=None, **_kw):\n"
        "        if method == 'POST':\n"
        "            log.write_text(json.dumps([method, path]))\n"
        "        return {'session': {'session_id': 'ses_live', 'updated_at': '2026-01-01T00:00:00Z'}}\n"
        "CoreClient.discover = classmethod(lambda cls, *_a, **_kw: C())\n"
        "app()\n"
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            sub_code,
            "attach",
            "--workspace-id",
            "ws_live",
            "--session-id",
            "ses_live",
            "--state-root",
            str(tmp_path),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
    )

    assert proc.returncode == 0, proc.stderr
    assert "Disconnected; Core work continues." in proc.stdout
    assert not post_log.exists()

    # 4. Interactive abort after uncertain write never swallows error as exit 0.
    from morrow.interfaces.core_client import CoreRequestUncertainError

    class UncertainPostClient:
        workspace_id = "ws_default"

        def request(self, method, path, body=None, **_kwargs):
            if method == "POST" and path.endswith("/interactions"):
                raise CoreRequestUncertainError("Simulated write timeout")
            return {"session": {"session_id": "ses_1"}}

    monkeypatch.setattr(CoreClient, "discover", lambda *_: UncertainPostClient())
    uncertain = CliRunner().invoke(
        app,
        ["attach", "--session-id", "ses_1"],
        input="message with lost response\n",
    )
    assert uncertain.exit_code == 2
    assert "unconfirmed write" in uncertain.stderr


def test_attach_interactive_banner_is_concise_and_stop_command_shows_only_while_waiting(
    monkeypatch,
):
    import shlex
    import unicodedata
    from types import SimpleNamespace

    from morrow.interfaces import attach_cli

    def display_width(text: str) -> int:
        return sum(2 if unicodedata.east_asian_width(ch) in {"W", "F"} else 1 for ch in text)

    long_core = "ws_core0123456789abcdef0123456789ab"
    long_ws = "ws_target0123456789abcdef01234567"
    long_ses = "ses_live0123456789abcdef0123456789"
    controls = []
    clock = 0.0

    def sleep(delay):
        nonlocal clock
        clock += delay

    monkeypatch.setattr(attach_cli, "time", SimpleNamespace(monotonic=lambda: clock, sleep=sleep))

    class Client:
        workspace_id = long_core

        def request(self, method, path, body=None, **_kwargs):
            if path.endswith("/queue"):
                return {"paused": False, "active_agent_run_id": "arun_busy", "revision": 5}
            if method == "POST" and path.endswith("/interactions"):
                return {
                    "receipt": {"status": "queued", "client_message_id": body["client_message_id"]}
                }
            if method == "GET" and "/interactions/" in path:
                return {"receipt": {"status": "consumed"}}
            if method == "POST" and path.endswith("/control"):
                controls.append((path, body))
                return {"result": {"disposition": "requested"}}
            return {"session": {"session_id": long_ses}}

    monkeypatch.setattr(CoreClient, "discover", lambda *_: Client())
    result = CliRunner().invoke(
        app,
        ["attach", "--workspace-id", long_ws, "--session-id", long_ses],
        input="/exit\n",
    )

    assert result.exit_code == 0, result.output
    banner_lines = [
        line
        for line in result.stdout.splitlines()
        if line and not line.startswith("你（attach）") and not line.startswith("已断开")
    ]
    assert len(banner_lines) == 3
    assert all(display_width(line) <= 80 for line in banner_lines)
    assert banner_lines[0] == "已连接目标：工作区 ws_target01 / 会话 ses_live0123"
    assert "/exit" in banner_lines[1] and "不停止 Core" in banner_lines[1]
    assert "/stop" in banner_lines[1] and "停止当前会话活动运行" in banner_lines[1]
    assert "停止 Core 运行" not in result.stdout
    assert "--action stop" not in result.stdout
    assert "--core-workspace-id" not in result.stdout
    assert "Connected to " not in result.stdout
    assert "While waiting for a reply" not in result.stdout
    assert "已断开 attach 连接；Core 继续运行。" in result.stdout

    # Copyable cross-terminal stop command is printed once only while waiting/blocking and executes stop.
    waiting = CliRunner().invoke(
        app,
        ["attach", "--workspace-id", long_ws, "--session-id", long_ses, "--wait-seconds", "1.0"],
        input="slow request\n/exit\n",
    )
    assert waiting.exit_code == 0, waiting.output
    assert "--action stop" not in waiting.stdout
    assert "等待期间本终端输入暂不受理" in waiting.stderr
    expected_stop = (
        f"morrow attach --core-workspace-id {long_core} "
        f"--workspace-id {long_ws} --session-id {long_ses} --action stop"
    )
    assert waiting.stderr.count(expected_stop) == 1
    assert "等待回执超时" in waiting.stdout
    assert "wait expired" not in waiting.stdout

    stop_tokens = shlex.split(expected_stop)[1:]
    stop_res = CliRunner().invoke(app, stop_tokens)
    assert stop_res.exit_code == 0, stop_res.output
    assert controls == [
        (
            f"/v1/workspaces/{long_ws}/sessions/{long_ses}/control",
            {
                "command_id": controls[0][1]["command_id"],
                "action": "stop",
                "target_agent_run_id": "arun_busy",
                "expected_revision": 5,
            },
        )
    ]


def test_attach_fast_settled_turn_omits_blocking_wait_warning(monkeypatch):
    class Client:
        workspace_id = "ws_core"

        def request(self, method, path, body=None, **_kwargs):
            if method == "POST" and path.endswith("/interactions"):
                return {
                    "receipt": {"status": "queued", "client_message_id": body["client_message_id"]}
                }
            if method == "GET" and "/interactions/" in path:
                return {"receipt": {"status": "settled", "turn_id": "turn_fast"}}
            if path.endswith("/timeline"):
                return {
                    "items": [
                        {
                            "kind": "assistant_message",
                            "source": {"turn_id": "turn_fast"},
                            "content": "fast ok",
                        }
                    ]
                }
            if path.endswith("/workflow-operations"):
                return {"operations": []}
            return {"session": {"session_id": "ses_live"}}

    monkeypatch.setattr(CoreClient, "discover", lambda *_: Client())
    result = CliRunner().invoke(
        app,
        ["attach", "--workspace-id", "ws_target", "--session-id", "ses_live"],
        input="quick ping\n/exit\n",
    )

    assert result.exit_code == 0, result.output
    assert "fast ok" in result.stdout
    assert "等待期间本终端输入暂不受理" not in result.stderr
    assert "--action stop" not in result.stderr

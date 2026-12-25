"""Production session tests for file intent and interrupted refusal boundaries."""

import asyncio
import json
import multiprocessing
import os

import pytest

from morrow.bootstrap import build_session_application
from morrow.core.capabilities import PermissionPreset, PermissionProfile
from morrow.core.faults import FaultPoint
from morrow.core.models import AssistantMessage, ToolApprovalDecision
from test_agent_run_preparation import ProviderCapabilities, _app, _configure_active
from test_runtime_scoped_context import CheckedProvider, call


def session(tmp_path, calls=(), sid=None, second=()):
    root = tmp_path / "work"
    root.mkdir(exist_ok=True)
    app = _app(tmp_path)
    identity = app.workspace_service.confirm(app.workspace_service.resolve(root))
    provider = CheckedProvider([AssistantMessage(tool_calls=calls), "done"] if calls else ["done"])
    if second:
        provider.responses.insert(1, AssistantMessage(tool_calls=second))
    app.registry.register(
        "fake-adapter",
        lambda *_: provider,
        capabilities=ProviderCapabilities(
            tool_protocol="openai_function", multiple_tool_calls=True
        ),
    )
    _configure_active(app)

    class Deny:
        async def request(self, request):
            return ToolApprovalDecision(approved=False)

    return build_session_application(
        app,
        identity,
        approval_port=Deny(),
        permission_profile=PermissionProfile.from_preset(PermissionPreset.FULL_ACCESS_MANUAL),
        resume_session_id=sid,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["external", "batch", "create"])
async def test_write_requires_original_evidence(tmp_path, case):
    write = call("w", "write", path="a.py", content="after")
    patch = call(
        "e",
        "edit",
        path="a.py",
        edits=[dict(oldText="after" if case == "create" else "before", newText="edited")],
    )
    app = session(
        tmp_path, {"external": (write,), "batch": (patch, write), "create": (write, patch)}[case]
    )
    path = tmp_path / "work/a.py"
    if case != "create":
        path.write_text("before")

    class Save:
        def check(self, point):
            if point == FaultPoint.CONVERSATION_AFTER_COMMIT and case == "external":
                path.write_text("external")

    try:
        app.persistence.tool_conversation.faults = Save()
        await app.orchestrator.dispatch("modify a.py")
        assert (
            path.read_text() == {"external": "external", "batch": "edited", "create": "after"}[case]
        )
        tools = [json.loads(m.content) for m in app.session.log.messages_view() if m.role == "tool"]
        assert tools[-1]["error"]["code"] == "conflict"
    finally:
        app.persistence.close()


def crash_on_denial(tmp_path):
    app = session(tmp_path, (call("cmd", "bash", command="touch unexpected"),))
    (tmp_path / "sid").write_text(app.session.session_id)

    class Crash:
        def check(self, point):
            if point == FaultPoint.CONVERSATION_BEFORE_TOOL_MESSAGE_COMMIT:
                os._exit(17)

    app.session.pending_full_access_grant = True
    app.persistence.tool_conversation.faults = Crash()
    asyncio.run(app.orchestrator.dispatch("check"))


@pytest.mark.asyncio
async def test_denial_crash_repairs_exactly_one_reply(tmp_path):
    child = multiprocessing.get_context("spawn").Process(target=crash_on_denial, args=(tmp_path,))
    child.start()
    child.join(30)
    if child.is_alive():
        child.kill()
        child.join()
    assert child.exitcode == 17
    sid = (tmp_path / "sid").read_text()
    for first in (True, False):
        app = session(tmp_path, sid=sid)
        try:
            assert not app.session.log.unresolved_call_ids
            assert sum(m.role == "tool" for m in app.session.log.messages_view()) == 1
            assert app.persistence.pending_resume is first
            if first:
                events = [e async for e in app.orchestrator.resume_recovery()]
                assert events[-1].payload["finish_reason"] == "stop"
            result = await app.orchestrator.dispatch("next task")
            assert result.events[-1].payload["finish_reason"] == "stop"
            rows = app.persistence.journal.list_session_executions(
                app.persistence.workspace_id, sid
            )
            assert len(rows) == 1 and rows[0].disposition.value == "denied"
            assert rows[0].executing_at is None and not (tmp_path / "work/unexpected").exists()
        finally:
            app.persistence.close()


@pytest.mark.asyncio
async def test_execution_order_follows_assistant_position(tmp_path):
    app = session(
        tmp_path,
        (call("a", "ls"), call("b", "find", pattern="*.py")),
        second=(call("c", "grep", pattern="needle"),),
    )
    try:
        await app.orchestrator.dispatch("inspect")
        j = app.persistence.journal
        wid = app.persistence.workspace_id
        rows = j.list_session_executions(wid, app.session.session_id)
        assert [e.tool_name for e in rows] == ["ls", "find", "grep"]
        assert j.list_executions(wid, agent_run_id=rows[0].agent_run_id) == rows
    finally:
        app.persistence.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("unit", ["a", "中", '\\"'])
async def test_read_reassembles_long_line_at_tool_boundary(tmp_path, unit):
    app = session(tmp_path, ())
    try:
        text = unit * 60000 + "END\n"
        (tmp_path / "work/long.txt").write_bytes(b"\xef\xbb\xbf" + text.encode())
        executor = app.orchestrator.runtime.loop.tool_executor
        args = {}
        chunks = []
        for i in range(12):
            result = await executor.execute(call(f"r{i}", "read", path="long.txt", **args))
            page = json.loads(result.envelope)["result"]
            chunks.append(page["text"])
            if not page["truncated"]:
                break
            assert page["next_start_byte"] > page["start_byte"]
            args = {"start_byte": page["next_start_byte"]}
        assert "".join(chunks) == text
    finally:
        app.persistence.close()

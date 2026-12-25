import asyncio
import sqlite3
from contextlib import closing
from unittest.mock import patch

import pytest

from fixtures.testing import ScriptedModelProvider, make_context_builder
from morrow.adapters.state.operational import OperationalStore
from morrow.application.agent_runs.preparation import _discard_unpublished, prepare_owned
from morrow.application.turns import SessionPersistence
from morrow.bootstrap import build_session_application
from morrow.core.models import (
    AssistantMessage,
    ModelCapabilityOverrides,
    ModelErrorCode,
    ModelEvent,
    ModelFailure,
    ModelFailureOrigin,
    ModelFinishReason,
    UserMessage,
)
from morrow.core.store import StorageError, StorageErrorCode
from morrow.runtime.session import Session
from morrow.server.projections import agent_run_observation_wire
from test_agent_run_preparation import _app, _configure_active, _preparation
from test_node_steer import activity_snapshot, read_call, single_source
from test_runtime_scoped_context import CheckedProvider, call, open_app
from test_stage7_serial_scheduler import reader_agent
from test_stage8_core_api import (
    ServerFixture,
    create_session_and_task,
    publish_pipeline,
    start_run,
    wait_for_run,
)


async def test_compact_rebinds_and_releases_once(tmp_path):
    root = tmp_path
    summaries = []
    entered, release = asyncio.Event(), asyncio.Event()
    app = _app(root)
    clients = []

    class Fake(ScriptedModelProvider):
        def __init__(self, config, credential):
            super().__init__(["ok"])
            self.endpoint = config.base_url
            self.closes = 0
            clients.append(self)

        async def stream(self, model, messages, *args, **kwargs):
            assert (self.endpoint, model.model_id) == ("https://second.example.test/v1", "m2")
            async for event in super().stream(model, messages, *args, **kwargs):
                yield event

        async def complete(self, model, messages):
            entered.set()
            await release.wait()
            contains = any("phase-two" in (m.content or "") for m in messages)
            summaries.append((self.endpoint, model.model_id, contains))
            return '{"goal":"review"}'

        async def aclose(self):
            self.closes += 1

    app.registry.register("fake-adapter", Fake)
    _configure_active(app, model_id="m1", base_url="https://first.example.test/v1")
    repo = root / "repo"
    repo.mkdir()
    identity = app.workspace_service.confirm(app.workspace_service.resolve(repo))
    a = build_session_application(app, identity)
    try:
        _configure_active(app, model_id="m2", base_url="https://second.example.test/v1")
        for text in ("phase-two " + "甲" * 17000, "recent " + "乙" * 17000, "last " + "丙" * 17000):
            result = await a.orchestrator.dispatch(text)
            assert result.events[-1].payload["finish_reason"] == "stop"
        before = a.session.log.snapshot()
        with patch.object(app.credentials, "get", return_value=None):
            refused = await a.orchestrator.dispatch("/compact")
        assert "无法安全" in refused.lines[0] and not summaries
        assert a.session.log.snapshot() == before
        pending = asyncio.create_task(a.orchestrator.dispatch("/compact"))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            assert a.orchestrator.run_active
            for command in ("chat during compact", "/compact", "/new"):
                assert (await a.orchestrator.dispatch(command)).degraded
            with pytest.raises(RuntimeError):
                a.orchestrator.reset_session()
            with pytest.raises(RuntimeError):
                await anext(a.orchestrator.resume_recovery())
            assert a.session.log.snapshot() == before
        finally:
            release.set()
            await pending
        assert not a.orchestrator.run_active
        assert a.session.log.snapshot() == before
        assert a.session.compaction_entries[-1].model.model_id == "m2"
        assert summaries == [("https://second.example.test/v1", "m2", True)]
        assert [c.closes for c in clients] == [0, 1, 1, 1, 1]
        assert (await a.orchestrator.dispatch("after compact")).events[-1].payload[
            "finish_reason"
        ] == "stop"

        def fail(*args):
            raise ValueError("fixture")

        service = _preparation(app, constructions=[], tool_factory=fail)
        with pytest.raises(ValueError, match="fixture"):
            await prepare_owned(service.prepare_new)
        assert clients[-1].closes == 1
    finally:
        a.persistence.close()
        for client in clients:
            if not client.closes:
                await client.aclose()


@pytest.mark.parametrize("mode", ["retry", "batch", "budget", "capacity", "overflow17"])
async def test_steer_attempts(tmp_path, mode, monkeypatch):
    root = tmp_path
    monkeypatch.setattr("morrow.runtime.agent.next_provider_retry_delay", lambda **kwargs: 0)
    budget_count = 17 if mode == "overflow17" else 16
    if mode == "overflow17":
        mode = "budget"
    fx = ServerFixture(root)
    gate = asyncio.Event()
    calls = []

    async def stream(model, messages, tools=(), generation=None):
        calls.append([m.content for m in messages if m.role == "user"])
        if len(calls) == 1:
            yield ModelEvent(
                kind="completed",
                finish_reason=ModelFinishReason.TOOL_CALLS,
                message=AssistantMessage(tool_calls=(read_call("call_first"),)),
            )
            await gate.wait()
        elif len(calls) == 2 and mode == "retry":
            failure = ModelFailure(
                code=ModelErrorCode.NETWORK,
                origin=ModelFailureOrigin.PROVIDER,
                retryable=True,
                message="offline",
            )
            yield ModelEvent(kind="error", failure=failure)
        else:
            yield ModelEvent(
                kind="completed",
                finish_reason=ModelFinishReason.STOP,
                message=AssistantMessage(content="leaf-finished"),
            )

    try:
        (fx.workspace_dir / "notes.md").write_text("text-from-notes\n")
        (fx.workspace_dir / "AGENTS.md").write_text("root-rule-here\n")
        if mode == "budget":

            def configure(v):
                models = v.providers["fake-provider"].models
                caps = ModelCapabilityOverrides(
                    context_window_tokens=67500 if budget_count == 17 else 54000
                )
                models["m1"] = models["m1"].model_copy(update={"capabilities": caps})
                return v

            assert fx.app.global_store.update(configure).status == "ok"
        rev = await publish_pipeline(fx, agent=reader_agent(), make_source=single_source)
        sid, tid, version = await create_session_and_task(fx.client)
        fx.bank.on_create = lambda _: setattr(fx.bank.providers[-1], "stream", stream)
        started = await start_run(fx.client, rev.workflow_revision_id, sid, tid, version)
        rid = started.json()["result"]["run"]["workflow_run_id"]
        async with asyncio.timeout(10):
            while not calls:
                await asyncio.sleep(0)
        view = await wait_for_run(fx.client, rid, "running")
        node = view["nodes"][0]["node"]["node_run_id"]
        url = f"/v1/workspaces/{fx.workspace_id}/sessions/{sid}/task-plan/node-steer"
        for i in range({"retry": 1, "batch": 17, "budget": budget_count, "capacity": 33}[mode]):
            text = f"STEER-{i}" + ("甲" * 3950 if mode == "budget" else "")
            response = await fx.client.post(
                url,
                dict(
                    command_id=f"cmd_s{i}",
                    session_id=sid,
                    workflow_run_id=rid,
                    node_run_id=node,
                    text=text,
                    expected_revision=rev.workflow_revision_id,
                ),
            )
            if i == 32:
                assert response.json().get("disposition") != "accepted"
            else:
                assert response.json()["disposition"] == "accepted"
        await fx.on_core(gate.set)
        view = await wait_for_run(fx.client, rid, "completed", "failed", "paused", "interrupted")
        expected = {"retry": [0, 1, 1], "batch": [0, 17], "budget": [0], "capacity": [0, 32]}[mode]
        assert view["run"]["status"] == ("paused" if mode == "budget" else "completed")
        assert [[t for t in c if t.startswith("STEER-")] for c in calls] == [
            [f"STEER-{i}" for i in range(n)] for n in expected
        ]
        sql = """SELECT state, estimated_context_tokens, context_window_tokens, reserve_tokens,
                 json_extract(context_manifest_json,'$.estimated_context_tokens')
                 FROM agent_run_model_requests ORDER BY attempt_ordinal"""
        status = "SELECT status, count(*) FROM workflow_node_steers GROUP BY status"
        read = fx.host.context.journal._backend.read_all
        rows, counts = await fx.on_core(lambda: (read(sql), read(status)))
        assert counts == (
            (("pending", budget_count) if mode == "budget" else ("consumed", expected[-1])),
        )
        assert len(rows) == len(expected)
        for _, estimate, window, reserve, manifest in rows:
            assert estimate == manifest
            assert window is None or estimate + reserve <= window
        snapshot = await activity_snapshot(fx, sid)
        assert [
            i["payload"]["receipt"] for i in snapshot["activities"] if i["kind"] == "control"
        ] == ["applied"] * expected[-1]
        if mode == "budget":
            late = await fx.client.post(
                url,
                dict(
                    command_id="cmd_late",
                    session_id=sid,
                    workflow_run_id=rid,
                    node_run_id=node,
                    text="late",
                    expected_revision=rev.workflow_revision_id,
                ),
            )
            assert late.status == 409
            url = f"/v1/workflow-runs/{rid}/resume"
            version = view["run"]["row_version"]
            if budget_count == 17:
                fx.close()
                fx = ServerFixture(root)
                fx.bank.on_create = lambda _: setattr(fx.bank.providers[-1], "stream", stream)
                read = fx.host.context.journal._backend.read_all
            for k in range(2):
                refused = await fx.client.post(url, {"command_id": f"cmd_retry{k}"})
                assert refused.status == 409, refused.body
                assert refused.json()["error"]["details"]["blocked_steering_count"] == budget_count
            assert await fx.on_core(lambda: read("SELECT count(*) FROM agent_runs")) == ((1,),)
            assert await fx.on_core(lambda: read(status)) == (("pending", budget_count),)
            body = {
                "command_id": "cmd_drop",
                "expected_row_version": version,
                "discard_blocked_steering": True,
            }
            missing_version = await fx.client.post(
                url, {"command_id": "cmd_noversion", "discard_blocked_steering": True}
            )
            assert missing_version.status == 400
            stale = await fx.client.post(url, {**body, "expected_row_version": version + 1})
            assert stale.status == 409
            if budget_count == 17:
                url = f"/v1/workspaces/{fx.workspace_id}/sessions/{sid}/workflow-operations"
                body.update(workflow_run_id=rid, action="resume")
            ok = await fx.client.post(url, body)
            assert ok.status == 200, ok.body
            await wait_for_run(fx.client, rid, "completed")
            assert await fx.on_core(lambda: read(status)) == (("expired", budget_count),)
            assert len(calls) == 2 and not any(t.startswith("STEER-") for t in calls[-1])
    finally:
        await fx.on_core(gate.set)
        fx.close()


@pytest.mark.parametrize("mode", ["load", "transient", "persistent", "scale"])
async def test_durable_failures_and_lineage(tmp_path, mode, monkeypatch):
    steps = (
        [
            AssistantMessage(tool_calls=(call("r" + str(i), "read", path="gui/src/Card/api.ts"),))
            for i in range(5)
        ]
        if mode == "scale"
        else []
    )
    provider = CheckedProvider([*steps, "done"])
    _, _, _, w, app = open_app(tmp_path, provider)
    journal = app.persistence.journal
    session = app.session
    original = SessionPersistence.settle_model_request
    attempts = []

    def fail(*args, **kwargs):
        attempts.append(kwargs)
        if mode == "transient" and len(attempts) > 1:
            return original(*args, **kwargs)
        raise StorageError(StorageErrorCode.UNAVAILABLE, "fixture")

    if mode == "load":
        monkeypatch.setattr("morrow.application.turn_lifecycle.load_run_context_projection", fail)
    elif mode != "scale":
        monkeypatch.setattr(SessionPersistence, "settle_model_request", fail)
    obs = journal._observability_journal
    verify = obs._verify_context_lineage
    with patch.object(obs, "_verify_context_lineage", wraps=verify) as full:
        try:
            result = await app.orchestrator.dispatch("Inspect gui/src/Card/api.ts")
            if mode == "load":
                assert session.health == "needs_recovery"
                await app.orchestrator.dispatch("Next?")
                assert not provider.stream_calls
                assert len(journal.load_records(w.workspace_id, session.session_id)) == 1
                return
            assert result.events[-1].payload["finish_reason"] == "stop"
            assert len(provider.stream_calls) == len(steps) + 1
            (run,) = journal.list_session_agent_runs(w.workspace_id, session.session_id)
            data = agent_run_observation_wire(
                journal.get_agent_run_observation(w.workspace_id, run.agent_run_id)
            )
            assert data["settlement_incomplete"] == (mode == "persistent")
            if mode == "scale":
                assert full.call_count == 1
                page, count = journal.recent_model_requests(w.workspace_id, run.agent_run_id, 2)
                assert count == 6 and [r.attempt_ordinal for r in page] == [5, 6]
            else:
                assert len(attempts) == 2 and attempts[0] == attempts[1]
                assert data["requests"][0]["state"] == (
                    "admitted" if mode == "persistent" else "completed"
                )
        finally:
            app.persistence.close()


@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_steering_budget_includes_suffix_at_exact_reserve_boundary(delta):
    session = Session(session_id="s")
    session.log.begin_turn(UserMessage(content="question"))

    def estimate(messages, tools):
        return 37616 + delta if messages[-1].content == "纠偏" else 100

    builder = make_context_builder(context_window_tokens=54000, estimate_request_tokens=estimate)
    pack = builder.with_extra_messages(
        session, builder.build(session), [UserMessage(content="纠偏")]
    )
    assert pack.token_threshold == 37616
    assert pack.compaction_required == (delta > 0)
    assert pack.estimated_context_tokens == 37616 + delta


async def test_external_write_invalidates_lineage_cache(tmp_path):
    database = OperationalStore(tmp_path / "state").layout.database

    def mutate(index, _messages):
        if index == 0:
            with closing(sqlite3.connect(database)) as db:
                db.execute("UPDATE agent_run_model_requests SET context_manifest_json='{}'")
                db.commit()

    provider = CheckedProvider(
        [
            AssistantMessage(tool_calls=(call("r0", "read", path="gui/src/Card/api.ts"),)),
            "must not run",
        ],
        check=mutate,
    )
    _, _, _, _, app = open_app(tmp_path, provider)
    try:
        result = await app.orchestrator.dispatch("Inspect gui/src/Card/api.ts")
        assert result.events[-1].payload["finish_reason"] != "stop"
        assert len(provider.stream_calls) == 1
    finally:
        app.persistence.close()


def test_sync_preparation_failure_at_loop_exit(tmp_path):
    events = []

    class Fake(ScriptedModelProvider):
        def __init__(self, *args):
            super().__init__(["ok"])

        async def aclose(self):
            events.append("start")
            await asyncio.sleep(0)
            events.append("done")

    def fail(*args):
        raise ValueError("fixture")

    async def run():
        app = _app(tmp_path)
        app.registry.register("fake-adapter", Fake)
        _configure_active(app)
        service = _preparation(app, constructions=[], tool_factory=fail)
        with pytest.raises(ValueError, match="fixture"):
            service.prepare_new()

    asyncio.run(run())
    assert events == ["start", "done"]


@pytest.mark.parametrize("suspended", ["desktop", "mcp", "provider"])
async def test_cancel_during_failed_preparation_drains_all_owners(suspended):
    from types import SimpleNamespace

    entered, release = asyncio.Event(), asyncio.Event()
    closed = []

    class Resource:
        def __init__(self, name):
            self.name = name

        async def aclose(self):
            if self.name == suspended:
                entered.set()
                await release.wait()
            closed.append(self.name)

        close = aclose

    def fail():
        _discard_unpublished(
            Resource("provider"), SimpleNamespace(pool=Resource("mcp")), Resource("desktop")
        )
        raise ValueError("fixture")

    task = asyncio.create_task(prepare_owned(fail))
    async with asyncio.timeout(5):
        await entered.wait()
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert closed == ["desktop", "mcp", "provider"]


async def test_compaction_cancellation_unlocks_dispatch(tmp_path):
    _, _, _, _, app = open_app(tmp_path, CheckedProvider(["after"]))
    entered = asyncio.Event()

    async def blocked(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    try:
        with patch.object(app.orchestrator.runtime, "compact_idle", blocked):
            task = asyncio.create_task(app.orchestrator.dispatch("/compact"))
            await asyncio.wait_for(entered.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert not app.orchestrator.run_active
        result = await app.orchestrator.dispatch("fresh")
        assert result.events[-1].payload["finish_reason"] == "stop"
    finally:
        app.persistence.close()

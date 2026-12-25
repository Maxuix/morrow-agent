"""Exercise replay recovery through the real Session and Workflow boundaries."""

import json

import httpx
import openai
import pytest

from fixtures.testing import FixedClock, FixedIdSource, make_context_builder
from morrow.adapters.models.openai_compatible import OpenAICompatibleProvider
from morrow.adapters.state.journal import SqliteOperationalJournal
from morrow.adapters.state.operational import OperationalStore
from morrow.application.checkpoints import ContextCheckpointService, SessionForkService
from morrow.application.doctor import OperationalDoctor
from morrow.application.turns import SessionPersistence
from morrow.core.events import lifecycle_is_valid
from morrow.core.execution_pause import LocalTurnPauseControl
from morrow.core.models import AssistantMessage, FinishReason, ModelErrorCode, ModelRef, ToolMessage
from morrow.core.store import StoreOpenMode
from morrow.runtime.agent import AgentLoop
from morrow.runtime.ids import RandomIdSource
from morrow.runtime.session import Session
from test_agent_run_observability import _open
from test_provider import stream_chunk
from test_provider_replay import ENDPOINT, _attach, _signed_reply

MODEL = ModelRef(provider_id="p", model_id="m")
WORKSPACE = "ws_1"
SAFE_STOP = "provider_tool_replay"


def _restore(handle, *, session_id="ses_1"):
    journal = SqliteOperationalJournal(handle)
    persistence = SessionPersistence(
        workspace_id=WORKSPACE,
        journal=journal,
        store_session=handle,
        id_source=RandomIdSource(),
        model=MODEL,
        run_policy=make_context_builder().run_policy,
        runtime_instance_id="host-2",
        clock=FixedClock(),
    )
    session = Session(session_id=session_id)
    persistence.restore_into(session)
    return persistence, session


async def _seed(session, persistence):
    sender = OpenAICompatibleProvider(ENDPOINT, "synthetic-credential", replay_scope="test-config")
    assistant = await _signed_reply(sender)
    # Markers use synthetic data only. Neither original args nor the live
    # tool result can be reconstructed from the durable conversation.
    persistence.submit_user(
        session,
        "inspect previous observation",
        "client_seed",
        turn_id="turn_seed",
        agent_run_id="arun_seed",
    )
    session.append_assistant(assistant)
    session.append_tool_result("a", '{"sample":"synthetic-original-result"}')


def _loop(provider, *, builder=None):
    return AgentLoop(
        provider,
        MODEL,
        builder or make_context_builder(),
        pause_control=LocalTurnPauseControl(),
        id_source=RandomIdSource(),
        clock=FixedClock(),
    )


def _pair(wire):
    calls = [call for message in wire for call in message.get("tool_calls", ())]
    results = [message for message in wire if message["role"] == "tool"]
    assert [call["id"] for call in calls] == [result["tool_call_id"] for result in results]
    return calls, results


def _assert_redacted(calls, results):
    assert len(calls) == len(results) == 1
    assert calls[0]["function"]["arguments"] == "{}"
    assert "extra_content" not in calls[0]
    assert json.loads(results[0]["content"]) == {"redacted": True}


@pytest.mark.parametrize(
    "scenario",
    ["strict_open", "permissive_open", "closed", "checkpoint", "fork"],
)
async def test_restore_and_project_signed_history_at_real_turn_boundary(tmp_path, scenario):
    closed = scenario in {"closed", "checkpoint", "fork"}
    strict = scenario != "permissive_open"
    handle, journal, session, persistence = _open(tmp_path)
    try:
        await _seed(session, persistence)
        if closed:
            session.append_assistant(AssistantMessage(content="settled answer"))
            session.finish_turn(FinishReason.STOP)
        if scenario in {"checkpoint", "fork"}:
            checkpoint = ContextCheckpointService(
                journal,
                workspace_id=WORKSPACE,
                id_source=FixedIdSource(),
                clock=FixedClock(),
            ).create("ses_1", retain_recent_turns=int(scenario == "fork"))
            if scenario == "fork":
                SessionForkService(
                    journal,
                    workspace_id=WORKSPACE,
                    id_source=FixedIdSource(),
                    clock=FixedClock(),
                ).fork(
                    "ses_1", checkpoint_id=checkpoint.checkpoint_id, child_session_id="ses_child"
                )
        session_id = "ses_child" if scenario == "fork" else "ses_1"
    finally:
        handle.close()

    store = OperationalStore(tmp_path / "state", clock=FixedClock(), maintenance_timeout=0)
    with store.open(StoreOpenMode.READ_WRITE) as reopened:
        persistence, restored = _restore(reopened, session_id=session_id)
        provider = OpenAICompatibleProvider(
            ENDPOINT, "synthetic-credential", require_tool_replay=strict
        )
        fake = _attach(provider, stream_chunk(text="finished", finish="stop"))
        events = [
            event
            async for event in _loop(provider).run_task(
                restored,
                "new question" if closed else "",
                resume_current_turn=not closed,
            )
        ]
        assert lifecycle_is_valid(events)
        terminal = events[-1].payload
        observed_tool_results = [
            m for m in restored.log.messages_view() if isinstance(m, ToolMessage)
        ]
        assert len(observed_tool_results) == 1
        assert json.loads(observed_tool_results[0].content) == {"redacted": True}
        if scenario == "strict_open":
            assert fake.kwargs is None
            assert terminal["finish_reason"] == "interrupted"
            assert terminal["stop_code"] == SAFE_STOP
            assert "核对已完成的操作" in terminal["message"]
            new_prompt = _attach(provider, stream_chunk(text="after review", finish="stop"))
            resumed = [
                event async for event in _loop(provider).run_task(restored, "continue after review")
            ]
            assert resumed[-1].payload["finish_reason"] == "stop"
            _assert_redacted(*_pair(new_prompt.kwargs["messages"]))
        else:
            assert terminal["finish_reason"] == "stop"
            wire = fake.kwargs["messages"]
            if scenario == "checkpoint":
                assert _pair(wire) == ([], [])
                assert "settled answer" not in json.dumps(wire)
            else:
                _assert_redacted(*_pair(wire))
                if closed:
                    assert any(
                        m["content"] == "settled answer" for m in wire if m["role"] == "assistant"
                    )
        assert not any(
            "thought_signature" in str(row.payload)
            for row in persistence.journal.load_effective_records(WORKSPACE, session_id)
        )
    assert OperationalDoctor(store).inspect(WORKSPACE).health.value == "ok"
    database = store.layout.database.read_bytes()
    assert b"synthetic-original-result" not in database
    assert b"synthetic-opaque-" not in database


async def test_rollback_projection_refuses_required_replay_before_compaction(tmp_path):
    handle, journal, session, persistence = _open(tmp_path)

    class Rollback(Exception):
        pass

    def abort():
        raise Rollback

    try:
        await _seed(session, persistence)
        with pytest.raises(Rollback):
            journal._backend.transact(abort)
        persistence.synchronize_projection(session)
        provider = OpenAICompatibleProvider(
            ENDPOINT, "synthetic-credential", require_tool_replay=True
        )
        fake = _attach(provider)
        loop = _loop(provider, builder=make_context_builder(request_char_limit=24))
        events = [event async for event in loop.run_task(session, "", resume_current_turn=True)]
        assert events[-1].payload["stop_code"] == SAFE_STOP
        assert fake.kwargs is None
        assert not any(event.payload.get("status") == "compacting" for event in events)
    finally:
        handle.close()
    store = OperationalStore(tmp_path / "state")
    assert OperationalDoctor(store).inspect(WORKSPACE).health.value == "ok"


@pytest.mark.parametrize(
    "error_format",
    [
        "http",
        "envelope",
        "http-list",
        "wrapped-list",
        "wrapped-tuple",
        "string-error",
        "json-body",
        "nested-status",
    ],
)
async def test_deterministic_signature_rejection_stops_identical_retries(tmp_path, error_format):
    handle, _journal, session, persistence = _open(tmp_path)
    try:
        await _seed(session, persistence)
        persistence.synchronize_projection(session)
        upstream_calls = []
        provider = OpenAICompatibleProvider(ENDPOINT, "synthetic-credential")
        completions = _attach(provider)

        failures = []
        stream = provider.stream

        async def observe(*args, **kwargs):
            async for event in stream(*args, **kwargs):
                if event.kind == "error":
                    failures.append(event.failure)
                yield event

        provider.stream = observe

        async def reject(**request):
            upstream_calls.append(request)
            body = {
                "error": {
                    "code": "invalid_request_error",
                    "message": "Missing thought_signature. synthetic-returned-secret",
                }
            }
            if error_format == "envelope":
                from test_provider import AsyncChunks

                return AsyncChunks([body])
            if error_format != "http":
                body["error"]["code"] = 400
            http_request = httpx.Request("POST", ENDPOINT)
            if error_format in {"string-error", "json-body", "nested-status"}:
                detail = {"error": "Missing thought_signature"}
                inner = openai.BadRequestError(
                    "request rejected",
                    response=httpx.Response(400, request=http_request),
                    body='{"code":"missing_thought_signature"}'
                    if error_format == "json-body"
                    else detail,
                )
                if error_format == "nested-status":
                    outer = RuntimeError("wrapped provider response")
                    outer.status_code = 500
                    raise outer from inner
                raise inner
            if error_format == "http":
                raise openai.BadRequestError(
                    body["error"]["message"],
                    response=httpx.Response(400, request=http_request),
                    body=body,
                )

            def respond(_request):
                return httpx.Response(400, json=[body])

            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
                sdk = openai.AsyncOpenAI(
                    api_key="fake", base_url=ENDPOINT, http_client=http, max_retries=0
                )
                try:
                    return await sdk.chat.completions.create(**request)
                except openai.BadRequestError as exc:
                    assert isinstance(exc.body, list)
                    if error_format == "http-list":
                        raise
                    if error_format == "wrapped-tuple":
                        exc.body = tuple(exc.body)
                    raise RuntimeError("Wrapped HTTP error") from exc

        completions.create = reject
        events = [
            event async for event in _loop(provider).run_task(session, "", resume_current_turn=True)
        ]
        assert events[-1].payload["finish_reason"] == "interrupted"
        assert events[-1].payload["stop_code"] == SAFE_STOP
        (failure,) = failures
        assert failure.code == ModelErrorCode.TOOL_REPLAY_UNAVAILABLE and not failure.retryable
        assert len(upstream_calls) == 1
        _assert_redacted(*_pair(upstream_calls[0]["messages"]))
        assert "synthetic-returned-secret" not in "".join(
            event.model_dump_json() for event in events
        )
    finally:
        handle.close()


@pytest.mark.parametrize("strict", [True, False])
async def test_workflow_open_leaf_restart_never_replays_executed_tool(tmp_path, strict):
    import sqlite3
    from contextlib import closing

    from fixtures.parallel_gates import AsyncGate, await_entered
    from morrow.core.agent_runs import ProviderCapabilities
    from morrow.runtime.durable_log import durable_call_id
    from test_provider import AsyncChunks, tool_call_fragment, tool_stream_chunk
    from test_stage8_core_api import ServerFixture, wait_for_run
    from test_workflow_repeat_interruption import _start, _tool_count

    fx = ServerFixture(tmp_path)
    (fx.workspace_dir / "notes.txt").write_text("Synthetic observations", encoding="utf-8")
    gate = AsyncGate()
    restarted = False
    requests = []
    private = "synthetic-workflow-replay-sentinel"

    def provider(config, credential):
        adapter = OpenAICompatibleProvider(
            config.base_url,
            credential,
            replay_scope="workflow-config",
            api_model_ids={key: item.api_model_id for key, item in config.models.items()},
            require_tool_replay=strict,
        )
        fake = _attach(adapter)

        async def create(**payload):
            requests.append(payload)
            if not restarted and len(requests) == 1:
                call = tool_call_fragment(
                    0,
                    call_id="read_once",
                    name="read",
                    arguments='{"path":"notes.txt"}',
                )
                call.model_extra = {"extra_content": {"google": {"thought_signature": private}}}
                return AsyncChunks([tool_stream_chunk([call], finish="stop")])
            if not restarted:
                await gate.wait()
            return AsyncChunks([stream_chunk(text="leaf finished", finish="stop")])

        async def close():
            return None

        fake.create = create
        adapter._client.close = close
        return adapter

    try:

        def install():
            fx.app.registry.register(
                "fake-adapter",
                provider,
                capabilities=ProviderCapabilities(
                    tool_protocol="openai_function", multiple_tool_calls=True
                ),
            )

        await fx.on_core(install)
        run_id = await _start(fx)
        await await_entered(gate)
        assert len(requests) == 2
        calls, results = _pair(requests[1]["messages"])
        assert [call["id"] for call in calls] == ["read_once"]
        assert [result["tool_call_id"] for result in results] == ["read_once"]
        assert calls[0]["extra_content"] == {"google": {"thought_signature": private}}
        assert await _tool_count(fx) == 1

        store = OperationalStore(fx.state_root)
        crash_image = tmp_path / "recover-open-leaf.sqlite"
        database = store.layout.database
        with (
            closing(sqlite3.connect(database)) as source,
            closing(sqlite3.connect(crash_image)) as snapshot,
        ):
            source.backup(snapshot)

        fx.host.stop()
        crash_image.replace(database)
        restarted = True
        fx.host.start()
        await fx.host.execute_command(lambda: fx.host.context.workflow_drivers.reconcile(run_id))

        async def wait_for_recovery():
            await fx.host.context.supervisor.wait_driver(run_id)

        await fx.host.execute_preparation(wait_for_recovery)

        if strict:
            paused = await wait_for_run(fx.client, run_id, "paused")
            assert paused["run"]["status"] == "paused"
            assert len(requests) == 2  # no wire request for the recovered open round
            issues = await fx.on_core(lambda: OperationalDoctor(store).inspect(fx.workspace_id))
            assert issues.health.value == "ok"

            def leaf_stop_code():
                journal = fx.host.context.journal
                leaf = next(
                    n
                    for n in journal.workflows.list_nodes(fx.workspace_id, run_id)
                    if n.node_id == "gamma"
                )
                return journal.get_agent_run_terminal_metrics(
                    fx.workspace_id, leaf.agent_run_id
                ).stop_code.value

            assert await fx.on_core(leaf_stop_code) == SAFE_STOP
            response = await fx.client.post(
                f"/v1/workflow-runs/{run_id}/resume", {"command_id": "cmd_resume_replay"}
            )
            assert response.status == 200, response.body

        finished = await wait_for_run(fx.client, run_id, "completed")
        assert finished["run"]["status"] == "completed"
        assert len(requests) == 4
        _assert_redacted(*_pair(requests[2]["messages"]))
        assert _pair(requests[2]["messages"])[0][0]["id"] == durable_call_id("read_once")
        assert await _tool_count(fx) == 1
        report = await fx.on_core(lambda: OperationalDoctor(store).inspect(fx.workspace_id))
        assert report.health.value == "ok"
        public = await fx.client.get("/v1/events?after=0")
        assert public.status == 200 and private.encode() not in public.body
        assert private not in json.dumps(finished)
    finally:
        fx.close()

    for artifact in fx.state_root.rglob("*"):
        if artifact.is_file() and artifact.suffix in {".sqlite", ".yaml", ".json", ".log"}:
            assert private.encode() not in artifact.read_bytes()

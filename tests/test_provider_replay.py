"""Offline OpenAI-compatible tool-replay and request-budget contracts."""

import json
from types import SimpleNamespace

import pytest

from morrow.adapters.models.openai_compatible import (
    OpenAICompatibleProvider,
    estimate_request_bytes,
    estimate_request_chars,
    serialize_message,
    serialize_messages,
)
from morrow.core.models import (
    AssistantMessage,
    ModelErrorCode,
    ModelProviderError,
    ModelRef,
    ToolMessage,
    ToolReplayMetadata,
    UserMessage,
)
from test_provider import (
    AsyncChunks,
    FakeCompletions,
    demo_tool,
    stream_chunk,
    tool_call_fragment,
    tool_stream_chunk,
)

MODEL = ModelRef(provider_id="replay", model_id="m")
TOOL = demo_tool()
ENDPOINT = "https://example.invalid/private-path"
SIGNATURE = 'synthetic-opaque-安全-\\"'


def _attach(provider, *chunks):
    fake = FakeCompletions(AsyncChunks(chunks))
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=fake))
    return fake


def _fragment(signature, *, index=0, call_id="a", attr=False, ignored=False):
    fragment = tool_call_fragment(index, call_id=call_id, name=TOOL.function.name, arguments="{}")
    google = {"thought_signature": signature}
    extra = {"google": google}
    if ignored:
        google["thought"] = "synthetic-private-reasoning"
        extra["other"] = {"ignored": True}
    if attr:
        fragment.extra_content = extra
    else:
        fragment.model_extra = {"extra_content": extra}
    return fragment


async def _collect(provider, messages=None, *, model=MODEL):
    return [
        ev
        async for ev in provider.stream(
            model, messages or [UserMessage(content="question")], (TOOL,)
        )
    ]


async def _signed_reply(provider):
    _attach(provider, tool_stream_chunk([_fragment(SIGNATURE, ignored=True)], finish="stop"))
    events = await _collect(provider)
    assert events[-1].kind == "completed"
    return events[-1].message


def _history(assistant):
    return [
        UserMessage(content="question"),
        assistant,
        ToolMessage(tool_call_id="a", content='{"ok":true}'),
    ]


async def _followup(provider, history, *, model=MODEL):
    fake = _attach(provider, stream_chunk(text="done", finish="stop"))
    events = await _collect(provider, history, model=model)
    assert events[-1].kind == "completed"
    return fake.kwargs


async def test_send_whitelists_signature_and_requires_target_identity():
    sender = OpenAICompatibleProvider(ENDPOINT, "credential-sentinel")
    assistant = await _signed_reply(sender)
    history = _history(assistant)
    assert "extra_content" not in serialize_message(assistant)["tool_calls"][0]
    assert "extra_content" not in serialize_messages(tuple(history))[1]["tool_calls"][0]
    assert (
        "extra_content"
        not in serialize_messages(tuple(history), for_estimate=True)[1]["tool_calls"][0]
    )
    sent = (await _followup(sender, history))["messages"][1]["tool_calls"][0]
    assert sent["extra_content"] == {"google": {"thought_signature": SIGNATURE}}
    assert (
        "extra_content"
        not in (
            await _followup(OpenAICompatibleProvider(ENDPOINT, "credential-sentinel"), history)
        )["messages"][1]["tool_calls"][0]
    )
    assert set(assistant.tool_calls[0].model_dump()) == {"id", "name", "arguments"}
    assert "thought_signature" not in json.dumps(AssistantMessage.model_json_schema())
    assert SIGNATURE not in repr(assistant) + assistant.model_dump_json()
    cloned = assistant.model_copy(deep=True)
    assert hash(cloned.tool_calls[0]) == hash(assistant.tool_calls[0])
    assert (await _followup(sender, _history(cloned)))["messages"][1]["tool_calls"][0] == sent


async def test_conservative_size_accounts_for_signature_without_public_projection():
    sender = OpenAICompatibleProvider(ENDPOINT, "credential-sentinel")
    history = _history(await _signed_reply(sender))
    wire = await _followup(sender, history)
    expected = json.dumps(
        {key: wire[key] for key in ("messages", "tools", "tool_choice")},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    assert estimate_request_chars(tuple(history), (TOOL,)) == len(expected)
    assert estimate_request_bytes(tuple(history), (TOOL,)) == len(expected.encode("utf-8"))


@pytest.mark.parametrize("bad", ["", [], 10, None])
async def test_invalid_thought_signature_yields_only_safe_failure(bad):
    sender = OpenAICompatibleProvider(ENDPOINT, "credential-sentinel")
    _attach(sender, tool_stream_chunk([_fragment(bad, attr=True)], finish="stop"))
    last = (await _collect(sender))[-1]
    assert last.kind == "error"
    assert last.failure.code == ModelErrorCode.INVALID_RESPONSE
    assert "thought_signature" not in last.model_dump_json()


async def test_conflicting_sdk_attribute_and_extra_cannot_be_replayed():
    sender = OpenAICompatibleProvider(ENDPOINT, "credential-sentinel")
    fragment = _fragment(SIGNATURE, attr=True)
    fragment.model_extra = {"extra_content": {"google": {"thought_signature": "different"}}}
    _attach(sender, tool_stream_chunk([fragment], finish="stop"))
    assert (await _collect(sender))[-1].kind == "error"


@pytest.mark.parametrize(
    "change",
    ["none", "scope", "credential", "credential_binding", "query", "path", "provider", "model"],
)
async def test_replay_scope_is_bound_to_effective_request(change):
    endpoint = "https://Example.invalid:443/private-path/?tenant=one"
    sender = OpenAICompatibleProvider(
        endpoint,
        "one",
        replay_scope="config-a",
        credential_binding="binding-a",
        api_model_ids={"m": "api-one"},
    )
    history = _history(await _signed_reply(sender))
    receiver = OpenAICompatibleProvider(
        "https://example.invalid/private-path?tenant=two"
        if change == "query"
        else "https://example.invalid/different?tenant=one"
        if change == "path"
        else "https://example.invalid/private-path?tenant=one",
        "two" if change == "credential" else "one",
        replay_scope="config-b" if change == "scope" else "config-a",
        credential_binding="binding-b" if change == "credential_binding" else "binding-a",
        api_model_ids={"m": "api-two" if change == "model" else "api-one"},
    )
    request = await _followup(
        receiver,
        history,
        model=ModelRef(provider_id="other" if change == "provider" else "replay", model_id="m"),
    )
    call = request["messages"][1]["tool_calls"][0]
    assert ("extra_content" in call) is (change == "none")


async def test_application_factory_reuses_only_its_own_credential_scope(tmp_path):
    from morrow.bootstrap import build_application
    from morrow.core.models import CredentialRef, ProviderConfig, ProviderModelConfig

    config = ProviderConfig(
        adapter="openai-compatible",
        base_url=ENDPOINT,
        credential_ref=CredentialRef(ref="synthetic", version=1),
        models={"m": ProviderModelConfig(api_model_id="api-m")},
    )
    app = build_application(state_root=tmp_path / "one")
    another = build_application(state_root=tmp_path / "two")
    sender = app.registry.create(config, "key")
    history = _history(await _signed_reply(sender))
    for receiver, expected in (
        (app.registry.create(config.model_copy(deep=True), "key"), True),
        (app.registry.create(config, "rotated"), False),
        (another.registry.create(config, "key"), False),
    ):
        wire = await _followup(receiver, history)
        assert ("extra_content" in wire["messages"][1]["tool_calls"][0]) is expected


async def test_late_and_repeated_metadata_preserve_sequence_and_parallel_position():
    provider = OpenAICompatibleProvider(ENDPOINT, "key")
    start = tool_call_fragment(0, call_id="a", name=TOOL.function.name, arguments="{}")
    late = tool_call_fragment(0)
    late.extra_content = {"google": {"thought_signature": SIGNATURE}}
    late.model_extra = {"extra_content": {"google": {"thought_signature": SIGNATURE}}}
    unsigned = tool_call_fragment(1, call_id="b", name=TOOL.function.name, arguments="{}")
    _attach(
        provider,
        tool_stream_chunk([start, unsigned]),
        tool_stream_chunk([late]),
        tool_stream_chunk([late], finish="stop"),
    )
    first = (await _collect(provider))[-1].message
    history = [*_history(first), ToolMessage(tool_call_id="b", content="ok")]
    _attach(
        provider,
        tool_stream_chunk([_fragment("second-step", call_id="c", attr=True)], finish="stop"),
    )
    second = (await _collect(provider, history))[-1].message
    history.extend([second, ToolMessage(tool_call_id="c", content="ok")])
    wire = (await _followup(provider, history))["messages"]
    calls = [call for message in wire for call in message.get("tool_calls", ())]
    assert [call["id"] for call in calls] == ["a", "b", "c"]
    assert [call.get("extra_content") for call in calls] == [
        {"google": {"thought_signature": SIGNATURE}},
        None,
        {"google": {"thought_signature": "second-step"}},
    ]
    assert [m["tool_call_id"] for m in wire if m["role"] == "tool"] == ["a", "b", "c"]


@pytest.mark.parametrize("overflow", [False, True])
async def test_signature_limit_counts_utf8_and_escaping(overflow):
    from morrow.core.models import PROVIDER_EXTRA_MAX_JSON_BYTES

    provider = OpenAICompatibleProvider(ENDPOINT, "key")
    overhead = len(b'{"google":{"thought_signature":""}}')
    signature = '你"' + "x" * (PROVIDER_EXTRA_MAX_JSON_BYTES - overhead - 5 + overflow)
    fragment = _fragment(signature)
    fragment.model_extra["extra_content"]["ignored"] = "x" * PROVIDER_EXTRA_MAX_JSON_BYTES
    _attach(provider, tool_stream_chunk([fragment], finish="stop"))
    last = (await _collect(provider))[-1]
    if overflow:
        assert last.kind == "error"
        assert last.failure.code == ModelErrorCode.INVALID_RESPONSE
    else:
        wire = await _followup(provider, _history(last.message))
        assert wire["messages"][1]["tool_calls"][0]["extra_content"] == {
            "google": {"thought_signature": signature}
        }


async def test_cumulative_replay_and_actual_send_obey_payload_cap(monkeypatch):
    from morrow.adapters.models import openai_compatible

    provider = OpenAICompatibleProvider(ENDPOINT, "key")
    signature = "x" * 620
    first = _fragment(signature)
    second = _fragment(signature, index=1, call_id="b")
    _attach(provider, tool_stream_chunk([first, second], finish="stop"))
    completed = (await _collect(provider))[-1]
    assert completed.kind == "completed"
    history = [*_history(completed.message), ToolMessage(tool_call_id="b", content="ok")]
    monkeypatch.setattr(openai_compatible, "_REQUEST_BYTES_LIMIT", 1200)
    _attach(provider, tool_stream_chunk([first, second], finish="stop"))
    last = (await _collect(provider))[-1]
    assert last.kind == "error" and last.failure.code == ModelErrorCode.INVALID_RESPONSE
    fake = _attach(provider)
    last = (await _collect(provider, history))[-1]
    assert last.kind == "error" and last.failure.code == ModelErrorCode.CONTEXT_OVERFLOW
    assert fake.kwargs is None


async def test_exact_estimation_rescues_cross_scope_request_at_byte_limit():
    from fixtures.testing import make_run_policy
    from morrow.application.context import ContextBudgetError, ContextBuilder

    sender = OpenAICompatibleProvider(ENDPOINT, "key")
    _attach(
        sender,
        tool_stream_chunk(
            [_fragment(SIGNATURE * 1000), _fragment(SIGNATURE * 1000, index=1, call_id="b")],
            finish="stop",
        ),
    )
    assistant = (await _collect(sender))[-1].message
    history = (*_history(assistant), ToolMessage(tool_call_id="b", content="ok"))
    receiver = OpenAICompatibleProvider(ENDPOINT, "key")
    request = await _followup(receiver, list(history))
    exact_chars, exact_bytes, exact_tokens = receiver.request_estimators(MODEL)
    actual = json.dumps(
        {key: request[key] for key in ("messages", "tools", "tool_choice")},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    ceiling = len(actual.encode("utf-8"))
    assert exact_bytes(history, (TOOL,)) == ceiling
    assert exact_chars(history, (TOOL,)) == len(actual)
    assert estimate_request_bytes(history, (TOOL,)) > ceiling + 20_000
    with pytest.raises(ContextBudgetError, match="传输体积"):
        ContextBuilder(
            run_policy=make_run_policy(),
            estimate_request_chars=estimate_request_chars,
            estimate_request_bytes=estimate_request_bytes,
            payload_byte_limit=ceiling,
        ).validate_request(history, (TOOL,))
    ContextBuilder(
        run_policy=make_run_policy(),
        estimate_request_chars=exact_chars,
        estimate_request_bytes=exact_bytes,
        estimate_request_tokens=exact_tokens,
        payload_byte_limit=ceiling,
    ).validate_request(history, (TOOL,))


async def test_sdk_debug_logs_and_errors_hide_replay_and_endpoint_data(caplog):
    import logging

    import httpx
    from openai import AsyncOpenAI

    private = "synthetic-secret-log-marker"
    url = ENDPOINT + "?tenant=" + private
    provider = OpenAICompatibleProvider(url, "key")
    _attach(provider, tool_stream_chunk([_fragment(private)], finish="stop"))
    history = _history((await _collect(provider))[-1].message)

    def handler(request):
        assert private.encode() in request.content
        return httpx.Response(400, json={"error": {"message": private}})

    caplog.set_level(logging.DEBUG)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider._client = AsyncOpenAI(
            api_key="key", base_url=url, http_client=client, max_retries=0
        )
        last = (await _collect(provider, history))[-1]
    assert last.kind == "error" and not last.failure.retryable
    assert last.failure.code == ModelErrorCode.INVALID_RESPONSE
    assert private not in caplog.text + last.model_dump_json()


async def test_image_text_token_and_tail_estimation_include_allowed_signature():
    import math

    from morrow.adapters.models.openai_compatible import (
        estimate_text_request_chars,
        make_request_token_estimator,
    )
    from morrow.core.image_tokens import (
        estimate_image_part_tokens,
        messages_without_image_payloads,
        select_image_token_algorithm,
    )
    from test_provider_visuals import image_part

    provider = OpenAICompatibleProvider(ENDPOINT, "credential-sentinel")
    assistant = await _signed_reply(provider)
    image = image_part()
    history = (
        UserMessage(content="with image"),
        assistant,
        ToolMessage(tool_call_id="a", content="ok", input_parts=(image,)),
    )
    stripped = messages_without_image_payloads(history)
    request = await _followup(provider, list(stripped))
    raw = json.dumps(
        {key: request[key] for key in ("messages", "tools", "tool_choice")},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    assert estimate_text_request_chars(history, (TOOL,)) == len(raw)
    assert estimate_request_chars(history, (TOOL,)) > len(raw)
    tokens = make_request_token_estimator(MODEL)
    image_tokens = estimate_image_part_tokens(image, algorithm=select_image_token_algorithm(MODEL))
    assert tokens(history, (TOOL,)) == math.ceil(len(raw.encode("utf-8")) / 4) + image_tokens

    tail = history[1:]
    unsigned = AssistantMessage.model_validate(assistant.model_dump())
    unsigned_tail = (unsigned, tail[-1])
    assert tokens(tail, ()) > tokens(unsigned_tail, ())
    assert tokens(tail[-1:], ()) > image_tokens


async def test_mutating_a_cached_provider_cannot_send_on_the_old_client(monkeypatch):
    import openai

    provider = OpenAICompatibleProvider(ENDPOINT, "key")
    completions = FakeCompletions(
        AsyncChunks([tool_stream_chunk([_fragment(SIGNATURE)], finish="stop")])
    )
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: client)
    first = (await _collect(provider))[-1].message
    assert completions.kwargs is not None
    completions.kwargs = None
    provider.credential = "rotated-key"
    last = (await _collect(provider, _history(first)))[-1]
    assert last.kind == "error"
    assert not last.failure.retryable
    assert completions.kwargs is None


@pytest.mark.parametrize(
    ("identity", "payload"), [(1, "{}"), ([], "{}"), ("id", b"{}"), ("id", {})]
)
def test_replay_metadata_rejects_non_string_fields(identity, payload):
    with pytest.raises(ValueError, match="Invalid Provider tool replay metadata"):
        ToolReplayMetadata(identity, payload)


async def test_sdk_response_parse_logging_is_private_during_real_sdk_completion(caplog):
    import logging

    import httpx
    from openai import AsyncOpenAI

    signature = "synthetic-replay-marker"
    provider = OpenAICompatibleProvider(ENDPOINT, "fake")
    _attach(provider, tool_stream_chunk([_fragment(signature)], finish="stop"))
    history = _history((await _collect(provider))[-1].message)
    bodies_contained_signature = []

    def respond(request):
        bodies_contained_signature.append(signature.encode() in request.content)
        return httpx.Response(
            200,
            headers={"content-type": "text/plain", "x-request-id": signature},
            content=signature.encode(),
        )

    caplog.set_level(logging.DEBUG)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        sdk = AsyncOpenAI(api_key="fake", base_url=ENDPOINT, http_client=http, max_retries=0)
        await sdk.chat.completions.create(
            model="m", messages=[{"role": "user", "content": signature}], stream=False
        )
        assert any(
            rec.name == "openai._response" and "Could not read JSON" in rec.getMessage()
            for rec in caplog.records
        )
        assert signature in caplog.text

        caplog.clear()
        provider._client = sdk
        with pytest.raises(ModelProviderError) as raised:
            await provider.complete_result(MODEL, history)
        assert raised.value.code == ModelErrorCode.INVALID_RESPONSE
        assert bodies_contained_signature == [True, True]
        assert signature not in caplog.text + str(raised.value)
        assert all(rec.name != "openai._response" for rec in caplog.records)

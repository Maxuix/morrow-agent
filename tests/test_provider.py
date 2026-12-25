from __future__ import annotations

import asyncio
import os
import sys
from types import SimpleNamespace

import httpx
import openai
import pytest

from fixtures.credentials import MemoryCredentialStore
from morrow.adapters.credentials.keyring import (
    KeyringCredentialStore,
    translate_keyring_error,
)
from morrow.adapters.models.openai_compatible import (
    OpenAICompatibleProvider,
    StreamAccumulator,
    classify_failure,
    normalize_tool_schema,
    provider_error_message,
    serialize_message,
    serialize_messages,
    serialize_tool,
)
from morrow.bootstrap import build_application
from morrow.core.credentials import CredentialAccessError
from morrow.core.models import (
    CredentialRef,
    FinishReason,
    FunctionToolCall,
    ModelErrorCode,
    ModelEvent,
    ModelFailure,
    ModelFailureOrigin,
    ModelFinishReason,
    ModelProviderError,
    ModelRef,
    ProviderConfig,
    ProviderModelConfig,
    ToolDefinition,
    ToolFunction,
    UserMessage,
)
from morrow.core.preference_documents import PreferenceEntriesPayload
from morrow.core.preference_models import PreferenceEntry, PreferenceScope


class AsyncChunks:
    def __init__(self, chunks):
        self.chunks = chunks

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        for chunk in self.chunks:
            yield chunk


class BrokenChunks:
    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        raise ValueError("malformed provider chunk")
        yield  # pragma: no cover


class FakeCompletions:
    def __init__(self, response):
        self.response = response
        self.kwargs = None

    async def create(self, **kwargs):
        self.kwargs = kwargs
        return self.response


def provider_with_stream(response):
    provider = OpenAICompatibleProvider("https://example.test", "credential-sentinel")
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions(response)))
    return provider


@pytest.mark.asyncio
async def test_non_streaming_completion_uses_the_full_review_transport_budget():
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content='{"drafts":[]}'))
        ]
    )
    provider = provider_with_stream(response)

    result = await provider.complete(
        ModelRef(provider_id="test", model_id="reviewer"),
        [UserMessage(content="review")],
    )

    assert result == '{"drafts":[]}'
    assert provider._client.chat.completions.kwargs["stream"] is False
    assert provider._client.chat.completions.kwargs["timeout"] == 300.0


def stream_chunk(*, text=None, reasoning=None, finish=None):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                delta=SimpleNamespace(content=text, reasoning_content=reasoning),
                finish_reason=finish,
            )
        ]
    )


def tool_call_fragment(index, *, call_id=None, name=None, arguments=None, call_type=None):
    return SimpleNamespace(
        index=index,
        id=call_id,
        type=call_type,
        function=SimpleNamespace(name=name, arguments=arguments),
    )


def tool_stream_chunk(fragments, *, text=None, finish=None):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                delta=SimpleNamespace(
                    content=text, reasoning_content=None, tool_calls=list(fragments)
                ),
                finish_reason=finish,
            )
        ]
    )


def usage_only_chunk(*, prompt_tokens=None, completion_tokens=None, total_tokens=None):
    values = {
        name: value
        for name, value in {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
        }.items()
        if value is not None
    }
    return SimpleNamespace(choices=[], usage=SimpleNamespace(**values))


async def test_finish_chunk_can_carry_final_usage():
    chunk = stream_chunk(text="done", finish="stop")
    chunk.usage = SimpleNamespace(prompt_tokens=20, completion_tokens=4, total_tokens=24)
    events = await collect_stream(provider_with_stream(AsyncChunks([chunk])))
    assert events[-1].kind == "completed"
    assert events[-1].usage.details.snapshot == "final"


@pytest.mark.parametrize("after_finish", [False, True])
async def test_http_200_stream_error_never_completes_or_echoes_body(after_finish):
    chunks = [stream_chunk(text="done", finish="stop")] if after_finish else []
    chunks.append(
        SimpleNamespace(
            error={"code": "upstream_payment_required", "message": "credential-sentinel"}
        )
    )
    events = await collect_stream(provider_with_stream(AsyncChunks(chunks)))
    assert events[-1].kind == "error"
    assert events[-1].failure.origin is ModelFailureOrigin.PROVIDER
    assert not events[-1].failure.retryable
    assert not any(event.kind == "completed" for event in events)
    assert "credential-sentinel" not in str(events)


async def test_http_200_completion_error_is_safe_and_nonretryable():
    provider = provider_with_stream(SimpleNamespace(error={"message": "credential-sentinel"}))
    with pytest.raises(ModelProviderError) as caught:
        await provider.complete_result(
            ModelRef(provider_id="p", model_id="m"), [UserMessage(content="test")]
        )
    assert not caught.value.failure.retryable
    assert "credential-sentinel" not in str(caught.value)


def demo_tool(name="lookup_record"):
    return ToolDefinition(
        function=ToolFunction(
            name=name,
            description="Look up an injected in-memory record.",
            parameters={
                "type": "object",
                "properties": {"key": {"type": "string"}},
                "required": ["key"],
            },
        )
    )


async def collect_stream_with_tools(provider, tools):
    return [
        event
        async for event in provider.stream(
            ModelRef(provider_id="p", model_id="m"),
            [UserMessage(content="hello")],
            tools,
        )
    ]


async def collect_stream(provider):
    return [
        event
        async for event in provider.stream(
            ModelRef(provider_id="p", model_id="m"),
            [UserMessage(content="hello")],
        )
    ]


class FakeProvider:
    def __init__(self):
        self.complete_messages = []

    async def complete(self, model, messages):
        self.complete_messages.append(messages)
        return "ok"

    async def stream(self, model, messages):
        yield ModelEvent(kind="completed")


def test_provider_onboarding_publishes_model_after_explicit_test(tmp_path):
    credentials = MemoryCredentialStore()
    app = build_application(state_root=tmp_path / "state", credentials=credentials)
    fake = FakeProvider()
    app.registry.register("openai-compatible", lambda config, credential: fake)
    model = app.provider_service.add("volcengine", "credential-sentinel")
    assert str(model) == "volcengine/glm-5.3-flash"
    config = app.global_store.load().value
    assert config.active_model == model
    assert config.providers["volcengine"].base_url == (
        "https://ark.cn-beijing.volces.com/api/plan/v3"
    )
    assert "credential-sentinel" not in (tmp_path / "state" / "config.yaml").read_text(
        encoding="utf-8"
    )
    assert (
        credentials.get(config.providers["volcengine"].credential_ref.ref) == "credential-sentinel"
    )
    assert all(
        "credential-sentinel" not in path.read_text(encoding="utf-8")
        for path in (tmp_path / "state").rglob("*")
        if path.is_file() and path.suffix in {".yaml", ".log", ".txt"}
    )
    assert fake.complete_messages and fake.complete_messages[0]
    assert fake.complete_messages[0][0].role == "user"


def test_volcengine_preset_registers_glm_5_3_flash(tmp_path):
    credentials = MemoryCredentialStore()
    app = build_application(state_root=tmp_path / "state", credentials=credentials)
    fake = FakeProvider()
    app.registry.register("openai-compatible", lambda config, credential: fake)

    model = app.provider_service.add("volcengine", "credential-sentinel")

    assert str(model) == "volcengine/glm-5.3-flash"
    config = app.global_store.load().value
    provider = config.providers["volcengine"]
    assert provider.models["glm-5.3-flash"].api_model_id == "glm-5.3-flash"
    assert config.active_model == model


def test_adding_existing_provider_preserves_existing_active_model(tmp_path):
    credentials = MemoryCredentialStore()
    app = build_application(state_root=tmp_path / "state", credentials=credentials)
    app.registry.register("openai-compatible", lambda config, credential: FakeProvider())
    first = app.provider_service.add("volcengine", "first")
    second = app.provider_service.add("volcengine", "second")
    assert second == first
    assert app.provider_service.current_model() == first


def test_provider_reconfigure_keeps_active_model_and_global_preferences(tmp_path):
    credentials = MemoryCredentialStore()
    app = build_application(state_root=tmp_path / "state", credentials=credentials)
    app.registry.register("openai-compatible", lambda config, credential: FakeProvider())
    first = app.provider_service.add("volcengine", "first")
    entry = PreferenceEntry(
        preference_id="pref_provider_test",
        statement="默认使用中文。",
        scope=PreferenceScope.GLOBAL,
    )
    app.global_store.update(
        lambda value: value.model_copy(
            update={"preferences": PreferenceEntriesPayload(entries=(entry,))}
        ),
        expected_revision=app.global_store.load().revision,
    )
    app.provider_service.configure("volcengine", secret="second")
    config = app.global_store.load().value
    assert config.active_model == first
    assert config.preferences.entries == (entry,)
    assert credentials.get(config.providers["volcengine"].credential_ref.ref) == "second"


def test_environment_credential_has_precedence_for_active_build_and_non_secret_configure(
    tmp_path, monkeypatch
):
    credentials = MemoryCredentialStore()
    app = build_application(state_root=tmp_path / "state", credentials=credentials)
    seen_credentials = []

    def factory(config, credential):
        seen_credentials.append(credential)
        return FakeProvider()

    app.registry.register("openai-compatible", factory)
    app.provider_service.add("volcengine", "stored-secret")
    config = app.global_store.load().value
    credential_ref = config.providers["volcengine"].credential_ref.ref
    credentials.delete(credential_ref)
    monkeypatch.setenv("MORROW_VOLCENGINE_API_KEY", "environment-secret")

    app.provider_service.build_active()
    app.provider_service.configure("volcengine", base_url="https://updated.example.test")

    updated = app.global_store.load().value.providers["volcengine"]
    assert updated.base_url == "https://updated.example.test"
    assert updated.credential_ref.ref == credential_ref
    assert seen_credentials[-2:] == ["environment-secret", "environment-secret"]


def test_credential_rotation_is_refused_while_environment_masks_store(tmp_path, monkeypatch):
    credentials = MemoryCredentialStore()
    app = build_application(state_root=tmp_path / "state", credentials=credentials)
    app.registry.register("openai-compatible", lambda config, credential: FakeProvider())
    app.provider_service.add("volcengine", "stored-secret")
    before = app.data_root.config_path.read_bytes()
    monkeypatch.setenv("MORROW_VOLCENGINE_API_KEY", "environment-secret")

    with pytest.raises(ValueError, match="环境变量"):
        app.provider_service.configure("volcengine", secret="replacement", replace_credential=True)

    assert app.data_root.config_path.read_bytes() == before


def test_provider_test_distinguishes_unknown_provider_from_missing_credential(tmp_path):
    credentials = MemoryCredentialStore()
    app = build_application(state_root=tmp_path / "state", credentials=credentials)

    with pytest.raises(ValueError, match="未知 Provider: demo"):
        app.provider_service.test("demo")

    written = app.global_store.update(
        lambda value: value.model_copy(
            update={
                "providers": {
                    "demo": ProviderConfig(
                        adapter="openai-compatible",
                        base_url="https://example.test",
                        models={"m": ProviderModelConfig(api_model_id="m")},
                    )
                }
            }
        )
    )
    assert written.status.value == "ok"

    with pytest.raises(ValueError, match="凭据不可用"):
        app.provider_service.test("demo")


def test_keyring_errors_are_translated_without_backend_text():
    denied = translate_keyring_error(RuntimeError("User canceled (-128)"))
    locked = translate_keyring_error(RuntimeError("Keychain is locked"))
    unknown = translate_keyring_error(RuntimeError("(-50, Unknown Error)"))

    assert denied.code == "denied"
    assert locked.code == "locked"
    assert unknown.code == "unavailable"
    for error in (denied, locked, unknown):
        assert "(-50" not in str(error)
        assert "Unknown Error" not in str(error)
        assert "解锁 Keychain" in error.message


def test_keyring_store_get_raises_sanitized_error(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "keyring",
        SimpleNamespace(
            get_password=lambda *args, **kwargs: (_ for _ in ()).throw(
                RuntimeError("(-50, Unknown Error)")
            )
        ),
    )
    with pytest.raises(CredentialAccessError) as caught:
        KeyringCredentialStore().get("provider:demo:abcd")
    assert caught.value.code == "unavailable"
    assert "(-50" not in str(caught.value)


def test_inspect_credential_reports_backend_failure_without_secret(tmp_path):
    class RaisingStore(MemoryCredentialStore):
        def get(self, ref):
            del ref
            raise CredentialAccessError(
                "unavailable",
                "凭据暂时不可用；请解锁 Keychain 或检查钥匙串权限后重试",
            )

    app = build_application(state_root=tmp_path / "state", credentials=RaisingStore())
    written = app.global_store.update(
        lambda value: value.model_copy(
            update={
                "providers": {
                    "demo": ProviderConfig(
                        adapter="openai-compatible",
                        base_url="https://example.test",
                        credential_ref=CredentialRef(ref="provider:demo:test"),
                        models={"m": ProviderModelConfig(api_model_id="m")},
                    )
                }
            }
        )
    )
    assert written.status.value == "ok"
    inspection = app.provider_service.inspect_credential("demo")
    assert inspection.available is False
    assert inspection.code == "unavailable"
    assert app.provider_service.credential_available("demo") is False


def test_provider_error_messages_distinguish_network_auth_rate_limit_and_timeout():
    assert "认证" in provider_error_message(ModelErrorCode.AUTH)
    assert "网络" in provider_error_message(ModelErrorCode.NETWORK)
    assert "限流" in provider_error_message(ModelErrorCode.RATE_LIMIT)
    assert "超时" in provider_error_message(ModelErrorCode.TIMEOUT)
    assert provider_error_message(ModelErrorCode.NETWORK, phase="connect") == "连接模型服务超时"
    assert (
        provider_error_message(ModelErrorCode.TIMEOUT, phase="first_token")
        == "等待模型首个响应超时"
    )
    assert classify_failure(TimeoutError()).code is ModelErrorCode.TIMEOUT


def test_sdk_transport_errors_and_wrapped_causes_are_network_without_io():
    request = httpx.Request("POST", "https://example.test")
    connection = openai.APIConnectionError(request=request)
    timeout = openai.APITimeoutError(request)
    proxy = httpx.ProxyError("proxy refused", request=request)
    wrapped = RuntimeError("provider request failed")
    wrapped.__cause__ = httpx.ConnectError("connection refused", request=request)

    assert classify_failure(connection).code is ModelErrorCode.NETWORK
    assert classify_failure(timeout).code is ModelErrorCode.TIMEOUT
    assert classify_failure(proxy).code is ModelErrorCode.NETWORK
    assert classify_failure(wrapped).code is ModelErrorCode.NETWORK


@pytest.mark.asyncio
async def test_adapter_connect_timeout_is_network_without_waiting_for_token():
    import httpx

    class HangingCompletions:
        async def create(self, **kwargs):
            del kwargs
            raise httpx.ConnectTimeout("socket connect timed out")

    provider = OpenAICompatibleProvider(
        "https://example.test",
        "credential-sentinel",
        connect_timeout=0.01,
    )
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=HangingCompletions()))

    events = await collect_stream(provider)

    assert [event.kind for event in events] == ["error"]
    assert events[0].failure.code == ModelErrorCode.NETWORK
    assert events[0].failure.message == "连接模型服务超时"
    assert events[0].failure.retryable is True


@pytest.mark.asyncio
async def test_nonsemantic_chunks_cannot_extend_first_semantic_timeout():
    class EmptyChunks:
        closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.sleep(0)
            return SimpleNamespace(choices=[], usage=None)

        async def aclose(self):
            self.closed = True

    response = EmptyChunks()
    provider = OpenAICompatibleProvider(
        "https://example.test", "credential-sentinel", first_token_timeout=0.01
    )
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions(response)))

    events = await collect_stream(provider)

    assert [event.kind for event in events] == ["error"]
    assert events[0].failure.code == ModelErrorCode.TIMEOUT
    assert events[0].failure.message == "等待模型首个响应超时"
    assert response.closed is True


@pytest.mark.asyncio
async def test_adapter_first_token_timeout_is_distinct_from_connect_timeout():
    class FirstTokenHang:
        async def create(self, **kwargs):
            del kwargs

            async def gen():
                await asyncio.Event().wait()
                yield stream_chunk(text="late", finish="stop")

            return gen()

    provider = OpenAICompatibleProvider(
        "https://example.test",
        "credential-sentinel",
        first_token_timeout=0.01,
    )
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=FirstTokenHang()))

    events = await collect_stream(provider)

    assert [event.kind for event in events] == ["error"]
    assert events[0].failure.code == ModelErrorCode.TIMEOUT
    assert events[0].failure.message == "等待模型首个响应超时"
    assert events[0].failure.retryable is True


def test_provider_test_persists_typed_failure_code(tmp_path):
    credentials = MemoryCredentialStore()
    app = build_application(state_root=tmp_path / "state", credentials=credentials)

    class FailingProvider(FakeProvider):
        async def complete(self, model, messages):
            raise ModelProviderError(
                ModelFailure(
                    code=ModelErrorCode.AUTH,
                    origin=ModelFailureOrigin.PROVIDER,
                    message="sanitized failure",
                )
            )

    app.registry.register("openai-compatible", lambda config, credential: FakeProvider())
    app.provider_service.add("volcengine", "stored-secret")
    app.registry.register("openai-compatible", lambda config, credential: FailingProvider())

    result = app.provider_service.test("volcengine")

    assert result.ok is False
    assert result.error_code == ModelErrorCode.AUTH
    assert result.message == provider_error_message(ModelErrorCode.AUTH)
    assert app.provider_service.provider("volcengine").last_test.error_code == ModelErrorCode.AUTH


@pytest.mark.asyncio
async def test_adapter_accepts_only_explicit_stop_and_isolates_reasoning():
    provider = provider_with_stream(
        AsyncChunks(
            [
                stream_chunk(reasoning="private reasoning"),
                stream_chunk(text="visible"),
                stream_chunk(finish="stop"),
            ]
        )
    )

    events = await collect_stream(provider)

    # Vendor reasoning flows only through bounded reasoning_delta fragments
    # (master plan D04/P3.1); the reply text channel stays isolated.
    assert [(event.kind, event.text) for event in events] == [
        ("activity", None),
        ("reasoning_delta", None),
        ("text_delta", "visible"),
        ("completed", None),
    ]
    assert events[0].activity == "reasoning"
    assert events[1].reasoning_text == "private reasoning"
    assert events[-1].finish_reason == ModelFinishReason.STOP
    assert events[-1].message is not None
    assert events[-1].message.content == "visible"
    leaks = [
        event
        for event in events
        if event.kind != "reasoning_delta" and "private reasoning" in str(event)
    ]
    assert leaks == []


@pytest.mark.asyncio
async def test_adapter_reasoning_only_stream_has_no_visible_delta():
    provider = provider_with_stream(
        AsyncChunks(
            [
                stream_chunk(reasoning="private reasoning"),
                stream_chunk(finish="stop"),
            ]
        )
    )

    events = await collect_stream(provider)

    # Reasoning-only streams keep the reply channel empty; the fragment rides
    # the dedicated reasoning_delta kind with the content-free marker intact.
    assert [(event.kind, event.activity, event.text) for event in events] == [
        ("activity", "reasoning", None),
        ("reasoning_delta", None, None),
        ("completed", None, None),
    ]
    assert events[1].reasoning_text == "private reasoning"
    assert events[-1].message is None


@pytest.mark.parametrize("finish", ["length", "content_filter"])
@pytest.mark.asyncio
async def test_adapter_normalizes_abnormal_finish_without_assembled_message(finish):
    provider = provider_with_stream(
        AsyncChunks([stream_chunk(text="partial"), stream_chunk(finish=finish)])
    )

    events = await collect_stream(provider)

    assert [event.kind for event in events] == ["text_delta", "completed"]
    assert events[-1].finish_reason == ModelFinishReason(finish)
    assert events[-1].message is None


@pytest.mark.parametrize("finish", ["function_call", "vendor_custom"])
@pytest.mark.asyncio
async def test_adapter_rejects_non_normal_finish_as_invalid_response(finish):
    provider = provider_with_stream(
        AsyncChunks([stream_chunk(text="partial"), stream_chunk(finish=finish)])
    )

    events = await collect_stream(provider)

    assert [event.kind for event in events] == ["text_delta", "error"]
    assert events[-1].failure.code == ModelErrorCode.INVALID_RESPONSE
    assert events[-1].failure.retryable is True


@pytest.mark.asyncio
async def test_adapter_rejects_missing_finish_signal():
    provider = provider_with_stream(AsyncChunks([stream_chunk(text="partial")]))

    stream = provider.stream(
        ModelRef(provider_id="p", model_id="m"),
        [UserMessage(content="hello")],
        (),
    )
    events = [event async for event in stream]

    assert events[0].kind == "text_delta"
    assert events[-1].failure.code is ModelErrorCode.NETWORK
    assert events[-1].failure.origin is ModelFailureOrigin.PROVIDER
    assert events[-1].failure.retryable is True


@pytest.mark.asyncio
async def test_adapter_classifies_malformed_stream_as_invalid_response():
    provider = provider_with_stream(BrokenChunks())

    events = await collect_stream(provider)

    assert [event.kind for event in events] == ["error"]
    assert events[-1].failure.code == ModelErrorCode.INVALID_RESPONSE
    assert events[-1].failure.retryable is True


@pytest.mark.live
@pytest.mark.asyncio
async def test_live_provider_streams_visible_text_without_reasoning():
    credential = os.environ.get("MORROW_VOLCENGINE_API_KEY")
    if not credential:
        pytest.skip("set MORROW_VOLCENGINE_API_KEY for the explicit Live checklist")
    provider = OpenAICompatibleProvider("https://ark.cn-beijing.volces.com/api/plan/v3", credential)
    visible = []
    async for event in provider.stream(
        ModelRef(provider_id="volcengine", model_id="glm-5.3-flash"),
        [UserMessage(content="Reply with the single word 好。")],
    ):
        if event.text:
            visible.append(event.text)
    assert "".join(visible).strip()


# --- Stage 2 request serialization and fragment accumulation ------------------


@pytest.mark.asyncio
async def test_adapter_request_whitelist_sends_tools_and_choice_only_when_present():
    provider = provider_with_stream(AsyncChunks([stream_chunk(text="ok", finish="stop")]))
    events = await collect_stream_with_tools(provider, (demo_tool(), demo_tool("calculate")))
    completions = provider._client.chat.completions
    assert completions.kwargs["tools"] == [
        serialize_tool(demo_tool()),
        serialize_tool(demo_tool("calculate")),
    ]
    assert completions.kwargs["tool_choice"] == "auto"
    assert completions.kwargs["stream"] is True
    assert [event.kind for event in events][-1] == "completed"


@pytest.mark.asyncio
async def test_adapter_omits_tools_and_choice_for_text_only_requests():
    provider = provider_with_stream(AsyncChunks([stream_chunk(text="ok", finish="stop")]))
    await collect_stream(provider)
    kwargs = provider._client.chat.completions.kwargs
    assert "tools" not in kwargs
    assert "tool_choice" not in kwargs
    assert kwargs["messages"] == [{"role": "user", "content": "hello"}]


@pytest.mark.asyncio
async def test_adapter_assembles_split_pure_tool_call_stream():
    provider = provider_with_stream(
        AsyncChunks(
            [
                tool_stream_chunk(
                    [tool_call_fragment(0, call_id="call_1", name="lookup", call_type="function")]
                ),
                tool_stream_chunk([tool_call_fragment(0, name="_record")]),
                tool_stream_chunk([tool_call_fragment(0, arguments='{"dataset": ')]),
                tool_stream_chunk(
                    [tool_call_fragment(0, arguments='"plans"}')], finish="tool_calls"
                ),
            ]
        )
    )

    events = await collect_stream_with_tools(provider, (demo_tool(),))

    # Fragments accumulate internally; only a content-free arrival marker leaks.
    assert [event.kind for event in events] == ["activity", "completed"]
    assert events[0].activity == "tool_call"
    completed = events[-1]
    assert completed.finish_reason == ModelFinishReason.TOOL_CALLS
    assert completed.message is not None
    assert completed.message.content is None
    assert completed.message.tool_calls == (
        FunctionToolCall(id="call_1", name="lookup_record", arguments='{"dataset": "plans"}'),
    )


@pytest.mark.asyncio
async def test_adapter_assembles_mixed_content_and_normalizes_stop_with_calls():
    provider = provider_with_stream(
        AsyncChunks(
            [
                tool_stream_chunk(text="正在查询", fragments=[]),
                tool_stream_chunk(
                    [tool_call_fragment(0, call_id="call_9", name="calculate", arguments="[1, 2]")],
                    finish="stop",
                ),
            ]
        )
    )

    events = await collect_stream_with_tools(provider, (demo_tool("calculate"),))

    assert [event.kind for event in events] == ["text_delta", "activity", "completed"]
    assert events[1].activity == "tool_call"
    completed = events[-1]
    assert completed.finish_reason == ModelFinishReason.TOOL_CALLS
    assert completed.message is not None
    assert completed.message.content == "正在查询"
    assert completed.message.tool_calls[0].id == "call_9"


@pytest.mark.asyncio
async def test_adapter_sorts_interleaved_calls_by_vendor_index():
    provider = provider_with_stream(
        AsyncChunks(
            [
                tool_stream_chunk(
                    [tool_call_fragment(1, call_id="call_b", name="calculate", arguments="{}")]
                ),
                tool_stream_chunk(
                    [
                        tool_call_fragment(
                            0, call_id="call_a", name="lookup_record", arguments='{"k": 1}'
                        )
                    ],
                    finish="tool_calls",
                ),
            ]
        )
    )

    events = await collect_stream_with_tools(provider, (demo_tool(), demo_tool("calculate")))

    completed = events[-1]
    assert [call.id for call in completed.message.tool_calls] == ["call_a", "call_b"]


@pytest.mark.asyncio
async def test_adapter_retains_leading_and_trailing_usage_without_extra_events():
    provider = provider_with_stream(
        AsyncChunks(
            [
                usage_only_chunk(prompt_tokens=2, completion_tokens=1, total_tokens=3),
                stream_chunk(text="vis"),
                stream_chunk(text="ible", finish="stop"),
                usage_only_chunk(prompt_tokens=2, completion_tokens=1, total_tokens=3),
            ]
        )
    )

    events = await collect_stream(provider)

    assert [(event.kind, event.text) for event in events] == [
        ("text_delta", "vis"),
        ("text_delta", "ible"),
        ("completed", None),
    ]
    assert events[-1].usage.availability.value == "available"
    assert events[-1].usage.input_tokens == 2
    assert events[-1].usage.output_tokens == 1
    assert events[-1].usage.total_tokens == 3


@pytest.mark.asyncio
async def test_adapter_accepts_nonsemantic_terminal_echo_with_usage():
    terminal_echo = stream_chunk(finish="stop")
    terminal_echo.usage = SimpleNamespace(
        prompt_tokens=2,
        completion_tokens=1,
        total_tokens=3,
    )
    provider = provider_with_stream(
        AsyncChunks(
            [
                stream_chunk(text="ok"),
                stream_chunk(finish="stop"),
                terminal_echo,
            ]
        )
    )

    events = await collect_stream(provider)

    assert [event.kind for event in events] == ["text_delta", "completed"]
    assert events[-1].finish_reason == ModelFinishReason.STOP
    assert events[-1].usage.total_tokens == 3


@pytest.mark.asyncio
async def test_adapter_marks_missing_usage_unavailable_and_preserves_explicit_zero():
    missing = provider_with_stream(AsyncChunks([stream_chunk(text="ok", finish="stop")]))
    missing_events = await collect_stream(missing)
    assert missing_events[-1].usage.availability.value == "unavailable"
    assert missing_events[-1].usage.total_tokens is None

    zero = provider_with_stream(
        AsyncChunks(
            [
                stream_chunk(text="ok", finish="stop"),
                usage_only_chunk(prompt_tokens=0, completion_tokens=0, total_tokens=0),
            ]
        )
    )
    zero_events = await collect_stream(zero)
    assert zero_events[-1].usage.availability.value == "available"
    assert zero_events[-1].usage.total_tokens == 0


@pytest.mark.asyncio
async def test_adapter_keeps_semantic_completion_when_usage_snapshot_is_malformed():
    events = await collect_stream(
        provider_with_stream(
            AsyncChunks(
                [stream_chunk(text="ok", finish="stop"), usage_only_chunk(total_tokens="3")]
            )
        )
    )

    assert [event.kind for event in events] == ["text_delta", "completed"]
    assert events[-1].usage.availability.value == "unavailable"


@pytest.mark.asyncio
async def test_adapter_uses_latest_cumulative_usage_snapshot_without_model_special_case():
    events = await collect_stream(
        provider_with_stream(
            AsyncChunks(
                [
                    usage_only_chunk(prompt_tokens=1, completion_tokens=1, total_tokens=2),
                    usage_only_chunk(prompt_tokens=1, completion_tokens=2, total_tokens=3),
                    stream_chunk(text="ok", finish="stop"),
                ]
            )
        )
    )

    assert [event.kind for event in events] == ["text_delta", "completed"]
    assert events[-1].usage.input_tokens == 1
    assert events[-1].usage.output_tokens == 2
    assert events[-1].usage.total_tokens == 3


@pytest.mark.parametrize("endpoint", ["https://api.openai.com/v1", "https://relay.example/v1"])
async def test_usage_breakdown_uses_latest_snapshot_and_attests_only_known_inclusion(endpoint):
    final = usage_only_chunk(prompt_tokens=12, completion_tokens=6, total_tokens=18)
    final.usage.prompt_tokens_details = {"cached_tokens": 7, "audio_tokens": 0}
    final.usage.completion_tokens_details = {"reasoning_tokens": 4}
    provider = provider_with_stream(
        AsyncChunks([final, final, stream_chunk(text="done", finish="stop"), final])
    )
    provider.base_url = endpoint
    events = await collect_stream(provider)
    usage = events[-1].usage
    assert usage.total_tokens == 18
    assert usage.details.snapshot == "final"
    assert usage.details.cache_read_tokens == 7 and usage.details.cache_write_tokens is None
    assert usage.details.reasoning_tokens == 4
    assert usage.details.input_audio_tokens == 0
    direct = endpoint.startswith("https://api.openai.com/")
    assert usage.details.cache_read_in_input is (True if direct else None)
    assert usage.details.reasoning_in_output is (True if direct else None)


async def test_stream_disconnect_keeps_partial_snapshot_without_claiming_final_usage():
    partial = usage_only_chunk(prompt_tokens=12)
    malformed = usage_only_chunk(prompt_tokens="secret-token")
    provider = provider_with_stream(AsyncChunks([partial, malformed, stream_chunk(text="partial")]))
    provider.base_url = "https://api.openai.com/v1"
    events = await collect_stream(provider)
    assert events[-1].kind == "error"
    assert events[-1].usage.input_tokens == 12
    assert events[-1].usage.output_tokens is None
    assert events[-1].usage.details.snapshot == "cumulative"
    assert "secret-token" not in events[-1].model_dump_json()


@pytest.mark.asyncio
async def test_adapter_still_rejects_semantic_content_after_finish():
    events = await collect_stream(
        provider_with_stream(
            AsyncChunks([stream_chunk(text="ok", finish="stop"), stream_chunk(text="late")])
        )
    )

    assert events[-1].kind == "error"
    assert events[-1].failure.code == ModelErrorCode.INVALID_RESPONSE
    assert events[-1].usage.availability.value == "unavailable"


@pytest.mark.asyncio
async def test_adapter_preserves_valid_usage_when_later_semantic_chunk_is_invalid():
    events = await collect_stream(
        provider_with_stream(
            AsyncChunks(
                [
                    stream_chunk(text="ok", finish="stop"),
                    usage_only_chunk(prompt_tokens=2, completion_tokens=1, total_tokens=3),
                    stream_chunk(text="late"),
                ]
            )
        )
    )

    assert events[-1].kind == "error"
    assert events[-1].failure.code == ModelErrorCode.INVALID_RESPONSE
    assert events[-1].usage.total_tokens == 3


@pytest.mark.asyncio
async def test_adapter_requests_stream_usage_with_supported_request_field():
    provider = provider_with_stream(AsyncChunks([stream_chunk(text="ok", finish="stop")]))
    await collect_stream(provider)
    assert provider._client.chat.completions.kwargs["stream_options"] == {"include_usage": True}


def test_accumulator_preserves_argument_string_fidelity():
    accumulator = StreamAccumulator()
    accumulator.add_tool_fragment(
        tool_call_fragment(0, call_id="c", name="calculate", arguments='{"a": 1')
    )
    accumulator.add_tool_fragment(tool_call_fragment(0, arguments=', "b": [2, 3]} '))
    accumulator.set_finish("tool_calls")
    message, reason = accumulator.build()
    assert reason == ModelFinishReason.TOOL_CALLS
    assert message.tool_calls[0].arguments == '{"a": 1, "b": [2, 3]} '


def test_accumulator_ignores_whitespace_only_text_alongside_tool_calls():
    accumulator = StreamAccumulator()
    accumulator.add_text(" \n\t")
    accumulator.add_tool_fragment(
        tool_call_fragment(0, call_id="call_1", name="lookup_record", arguments='{"key": 1}')
    )
    accumulator.set_finish("tool_calls")

    message, reason = accumulator.build()

    assert reason == ModelFinishReason.TOOL_CALLS
    assert message.content is None
    assert message.tool_calls[0].name == "lookup_record"


@pytest.mark.asyncio
async def test_adapter_accepts_whitespace_only_text_with_valid_tool_calls():
    provider = provider_with_stream(
        AsyncChunks(
            [
                tool_stream_chunk(
                    [
                        tool_call_fragment(
                            0,
                            call_id="call_1",
                            name="lookup_record",
                            arguments='{"key": 1}',
                        )
                    ],
                    text=" \n\t",
                    finish="tool_calls",
                )
            ]
        )
    )

    events = await collect_stream_with_tools(provider, (demo_tool(),))

    assert events[-1].kind == "completed"
    assert events[-1].finish_reason == ModelFinishReason.TOOL_CALLS
    assert events[-1].message.content is None


@pytest.mark.parametrize(
    "chunks",
    [
        # conflicting id for the same vendor index
        AsyncChunks(
            [
                tool_stream_chunk([tool_call_fragment(0, call_id="call_1", name="lookup_record")]),
                tool_stream_chunk([tool_call_fragment(0, call_id="call_2")]),
                stream_chunk(finish="tool_calls"),
            ]
        ),
        # duplicate ids across vendor indexes
        AsyncChunks(
            [
                tool_stream_chunk([tool_call_fragment(0, call_id="same", name="lookup_record")]),
                tool_stream_chunk([tool_call_fragment(1, call_id="same", name="calculate")]),
                stream_chunk(finish="tool_calls"),
            ]
        ),
        # id never arrives
        AsyncChunks(
            [
                tool_stream_chunk([tool_call_fragment(0, name="lookup_record")]),
                stream_chunk(finish="tool_calls"),
            ]
        ),
        # name never arrives
        AsyncChunks(
            [
                tool_stream_chunk([tool_call_fragment(0, call_id="call_1")]),
                stream_chunk(finish="tool_calls"),
            ]
        ),
        # name violates the Core function-name contract
        AsyncChunks(
            [
                tool_stream_chunk(
                    [tool_call_fragment(0, call_id="call_1", name="not a valid name")]
                ),
                stream_chunk(finish="tool_calls"),
            ]
        ),
        # unsupported fragment type
        AsyncChunks(
            [
                tool_stream_chunk([tool_call_fragment(0, call_id="c", name="x", call_type="code")]),
                stream_chunk(finish="tool_calls"),
            ]
        ),
        # tool_calls finish without any call fragment
        AsyncChunks([stream_chunk(text="partial", finish="tool_calls")]),
        # more than one logical choice
        AsyncChunks(
            [
                SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(content=None, reasoning_content=None),
                            finish_reason=None,
                        ),
                        SimpleNamespace(
                            delta=SimpleNamespace(content=None, reasoning_content=None),
                            finish_reason=None,
                        ),
                    ]
                ),
                stream_chunk(finish="stop"),
            ]
        ),
    ],
)
@pytest.mark.asyncio
async def test_adapter_rejects_malformed_tool_streams(chunks):
    provider = provider_with_stream(chunks)
    events = await collect_stream_with_tools(provider, (demo_tool(),))
    assert events[-1].kind == "error"
    assert events[-1].failure.code == ModelErrorCode.INVALID_RESPONSE
    assert events[-1].failure.retryable is True


@pytest.mark.asyncio
async def test_adapter_rejects_non_string_fragment_arguments():
    provider = provider_with_stream(
        AsyncChunks(
            [
                tool_stream_chunk(
                    [
                        SimpleNamespace(
                            index=0,
                            id="c",
                            type="function",
                            function=SimpleNamespace(name="calculate", arguments=123),
                        )
                    ],
                    finish="tool_calls",
                ),
            ]
        )
    )
    events = await collect_stream_with_tools(provider, (demo_tool("calculate"),))
    assert events[-1].kind == "error"
    assert events[-1].failure.code == ModelErrorCode.INVALID_RESPONSE


def test_accumulator_rejects_conflicting_finish_and_reports_progress():
    accumulator = StreamAccumulator()
    assert accumulator.made_progress is False
    accumulator.set_finish("stop")
    with pytest.raises(ValueError, match="conflicting"):
        accumulator.set_finish("length")
    accumulator.add_text("hi")
    assert accumulator.made_progress is True


def test_serialize_after_assemble_round_trip_is_deterministic():
    accumulator = StreamAccumulator()
    accumulator.add_tool_fragment(
        tool_call_fragment(0, call_id="call_1", name="lookup_record", arguments='{"k": 1}')
    )
    accumulator.set_finish("tool_calls")
    message, reason = accumulator.build()
    assert reason == ModelFinishReason.TOOL_CALLS
    assert serialize_message(message) == {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "lookup_record", "arguments": '{"k": 1}'},
            }
        ],
    }


def test_tool_schema_wire_clamps_non_interoperable_integer_bounds_without_mutation():
    schema = {
        "type": "object",
        "properties": {
            "offset": {
                "type": "integer",
                "minimum": -(10**309 - 1),
                "maximum": 10**309 - 1,
            }
        },
    }

    normalized = normalize_tool_schema(schema)

    assert normalized["properties"]["offset"] == {
        "type": "integer",
        "minimum": -(2**53 - 1),
        "maximum": 2**53 - 1,
    }
    assert schema["properties"]["offset"]["maximum"] == 10**309 - 1


@pytest.mark.parametrize("status_code", [400, 402, 404, 422])
def test_adapter_classifies_provider_request_rejections_as_invalid_response(status_code):
    error = RuntimeError("provider rejected request")
    error.status_code = status_code

    failure = classify_failure(error)
    assert failure.code is ModelErrorCode.INVALID_RESPONSE
    assert failure.retryable is False


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (408, ModelErrorCode.TIMEOUT),
        (409, ModelErrorCode.INTERNAL),
        (429, ModelErrorCode.RATE_LIMIT),
        (500, ModelErrorCode.INTERNAL),
        (502, ModelErrorCode.INTERNAL),
        (503, ModelErrorCode.INTERNAL),
        (504, ModelErrorCode.INTERNAL),
        (524, ModelErrorCode.INTERNAL),
    ],
)
def test_adapter_classifies_pi_transient_provider_statuses(status_code, expected):
    error = RuntimeError("provider request failed")
    error.status_code = status_code

    assert classify_failure(error).code is expected


@pytest.mark.asyncio
async def test_adapter_marks_server_internal_as_confirmed_provider_transient():
    class FailingCompletions:
        async def create(self, **kwargs):
            del kwargs
            error = RuntimeError("provider request failed")
            error.status_code = 503
            raise error

    provider = OpenAICompatibleProvider("https://example.test", "credential-sentinel")
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=FailingCompletions()))

    events = await collect_stream(provider)

    assert events[-1].failure.code is ModelErrorCode.INTERNAL
    assert events[-1].failure.origin is ModelFailureOrigin.PROVIDER
    assert events[-1].failure.retryable is True


@pytest.mark.parametrize(
    "message",
    [
        "GoUsageLimitError",
        "Monthly usage limit reached; enable available balance",
        "insufficient_quota",
        "out of budget",
        "quota exceeded",
        "billing is not active",
        "insufficient balance",
    ],
)
def test_adapter_does_not_classify_terminal_provider_limits_as_retryable(message):
    error = RuntimeError(message)
    error.status_code = 429

    assert classify_failure(error).code is ModelErrorCode.INVALID_RESPONSE


def test_adapter_classifies_nested_value_errors_as_invalid_response():
    error = RuntimeError("provider request failed")
    error.__cause__ = ValueError("malformed provider chunk")

    failure = classify_failure(error)
    assert failure.code is ModelErrorCode.INVALID_RESPONSE
    assert failure.retryable is False
    assert serialize_tool(demo_tool()) == {
        "type": "function",
        "function": {
            "name": "lookup_record",
            "description": "Look up an injected in-memory record.",
            "parameters": {
                "type": "object",
                "properties": {"key": {"type": "string"}},
                "required": ["key"],
            },
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base_url", "budget_field"),
    [
        ("https://example.invalid/v1", "max_tokens"),
        ("https://api.openai.com/v1", "max_completion_tokens"),
    ],
)
async def test_completion_facts_preserve_usage_and_output_limit_and_do_not_hide_truncation(
    base_url, budget_field
):
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason="length", message=SimpleNamespace(content='{"goal":"partial"}')
            )
        ],
        usage=SimpleNamespace(prompt_tokens=200, completion_tokens=30, total_tokens=230),
    )
    provider = provider_with_stream(response)
    provider.base_url = base_url
    model = ModelRef(provider_id="test", model_id="summary")
    messages = [UserMessage(content="Summarize")]
    result = await provider.complete_result(model, messages, max_output_tokens=30)
    assert result.finish_reason is ModelFinishReason.LENGTH
    assert result.usage.total_tokens == 230
    assert provider._client.chat.completions.kwargs[budget_field] == 30
    from morrow.core.models import ModelProviderError

    with pytest.raises(ModelProviderError):
        await provider.complete(model, messages)


@pytest.mark.asyncio
async def test_nonstream_failure_exposes_only_safe_phase_and_http_class():
    class Rejected(Exception):
        status_code = 400

    class RejectingCompletions:
        async def create(self, **_kwargs):
            raise Rejected("secret upstream response body")

    provider = provider_with_stream(None)
    provider._client.chat.completions = RejectingCompletions()
    with pytest.raises(ModelProviderError) as caught:
        await provider.complete_result(
            ModelRef(provider_id="test", model_id="summary"),
            [UserMessage(content="Summarize")],
            max_output_tokens=4_096,
        )
    failure = caught.value
    assert failure.cause_phase == "completion_request"
    assert failure.http_status_class == "4xx"
    assert "secret upstream" not in str(failure)


@pytest.mark.asyncio
async def test_opaque_reasoning_payloads_stay_activity_only():
    """Encrypted/opaque reasoning objects are never decoded into visible text."""
    provider = provider_with_stream(
        AsyncChunks(
            [
                stream_chunk(reasoning={"encrypted": "opaque-blob"}),
                stream_chunk(finish="stop"),
            ]
        )
    )

    events = await collect_stream(provider)

    assert [event.kind for event in events] == ["activity", "completed"]
    assert not any(event.kind == "reasoning_delta" for event in events)
    assert "opaque-blob" not in str(events)


@pytest.mark.asyncio
async def test_oversize_reasoning_fragments_are_clipped_with_marker():
    from morrow.core.models import REASONING_DELTA_MAX_CHARS

    provider = provider_with_stream(
        AsyncChunks([stream_chunk(reasoning="思" * (REASONING_DELTA_MAX_CHARS + 99))])
    )

    events = await collect_stream(provider)

    deltas = [event for event in events if event.kind == "reasoning_delta"]
    assert len(deltas) == 1
    assert len(deltas[0].reasoning_text) == REASONING_DELTA_MAX_CHARS
    assert deltas[0].reasoning_truncated is True


def test_provider_declares_visible_text_reasoning_capability():
    provider = provider_with_stream(AsyncChunks([stream_chunk(finish="stop")]))
    assert provider.reasoning_visibility == "visible_text"


@pytest.mark.asyncio
async def test_streaming_create_survives_slow_vendor_headers_up_to_first_token_budget():
    """Live-verified regression (P7): a reasoning model can hold the response
    headers for 14-32s while thinking server-side. The create() guard must use
    the first-token budget, not the tighter connect timeout."""
    import asyncio

    chunks = [
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="好", reasoning_content=None), finish_reason=None
                )
            ]
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content=None, reasoning_content=None),
                    finish_reason="stop",
                )
            ]
        ),
    ]

    class _SlowStream:
        def __init__(self):
            self._index = 0

        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.sleep(0.02)
            if self._index < len(chunks):
                item = chunks[self._index]
                self._index += 1
                return item
            raise StopAsyncIteration

    class _SlowCreate:
        async def create(self, **kwargs):
            # Slower than the 20s connect guard would allow (scaled-down time),
            # inside the first-token budget.
            await asyncio.sleep(0.05)
            return _SlowStream()

    provider = OpenAICompatibleProvider(
        "https://ark.example.test/api/plan/v3",
        "secret",
        connect_timeout=20.0,
        first_token_timeout=45.0,
    )
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=_SlowCreate()))

    events = []
    async for event in provider.stream(
        ModelRef(provider_id="test", model_id="m"), [UserMessage(content="好")]
    ):
        events.append(event)

    kinds = [event.kind for event in events]
    assert "error" not in kinds
    assert kinds[-1] == "completed"


class HangingChunks:
    """Yields the scripted chunks, then stalls forever (no end signal)."""

    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.closed = False

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        for chunk in self._chunks:
            yield chunk
        await asyncio.Event().wait()
        yield  # pragma: no cover

    async def aclose(self):
        self.closed = True


@pytest.mark.asyncio
async def test_stream_chunk_timeout_bounds_inter_chunk_idle_and_closes_response():
    response = HangingChunks([stream_chunk(text="partial")])
    provider = OpenAICompatibleProvider(
        "https://example.test", "credential-sentinel", chunk_timeout_seconds=0.05
    )
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions(response)))

    # Bounded collection is a failure guard; the chunk timeout itself is what
    # must end the stream deterministically (no further chunk will ever arrive).
    events = await asyncio.wait_for(collect_stream(provider), timeout=5)

    assert [event.kind for event in events] == ["text_delta", "error"]
    assert events[-1].failure.code == ModelErrorCode.TIMEOUT
    assert events[-1].failure.origin == ModelFailureOrigin.PROVIDER
    assert events[-1].failure.retryable is True
    assert response.closed is True


@pytest.mark.asyncio
async def test_stream_chunk_timeout_defaults_to_first_token_budget():
    provider = OpenAICompatibleProvider("https://example.test", "credential-sentinel")
    assert provider.chunk_timeout_seconds == provider.first_token_timeout

    provider = OpenAICompatibleProvider(
        "https://example.test", "credential-sentinel", chunk_timeout_seconds=7.5
    )
    assert provider.chunk_timeout_seconds == 7.5


@pytest.mark.asyncio
async def test_adapter_accepts_unindexed_single_and_parallel_tool_calls():
    provider = provider_with_stream(
        AsyncChunks(
            [
                tool_stream_chunk(
                    [
                        tool_call_fragment(
                            None,
                            call_id="call_a",
                            name="lookup_record",
                            arguments='{"k": 1}',
                        ),
                        tool_call_fragment(
                            None,
                            call_id="call_b",
                            name="calculate",
                            arguments='{"x": 2}',
                        ),
                    ],
                    finish="stop",
                )
            ]
        )
    )

    events = await collect_stream_with_tools(provider, (demo_tool(), demo_tool("calculate")))

    completed = events[-1]
    assert completed.kind == "completed"
    assert completed.finish_reason == ModelFinishReason.TOOL_CALLS
    assert [(c.id, c.name, c.arguments) for c in completed.message.tool_calls] == [
        ("call_a", "lookup_record", '{"k": 1}'),
        ("call_b", "calculate", '{"x": 2}'),
    ]


def test_accumulator_merges_unindexed_fragments_and_rejects_ambiguous_or_invalid_indexes():
    acc = StreamAccumulator()
    acc.add_tool_fragment(tool_call_fragment(None, call_id="call_1", name="lookup_record"))
    acc.add_tool_fragment(tool_call_fragment(None, arguments='{"a": 1}'))
    acc.set_finish("tool_calls")
    msg, reason = acc.build()
    assert reason == ModelFinishReason.TOOL_CALLS
    assert msg.tool_calls[0].arguments == '{"a": 1}'

    by_id = StreamAccumulator()
    by_id.add_tool_fragment(tool_call_fragment(None, call_id="c1", name="lookup_record"))
    by_id.add_tool_fragment(tool_call_fragment(None, call_id="c2", name="calculate"))
    by_id.add_tool_fragment(tool_call_fragment(None, call_id="c1", arguments='{"a": 1}'))
    by_id.add_tool_fragment(tool_call_fragment(None, call_id="c2", arguments='{"b": 2}'))
    by_id.set_finish("stop")
    msg2, _ = by_id.build()
    assert [(c.id, c.arguments) for c in msg2.tool_calls] == [
        ("c1", '{"a": 1}'),
        ("c2", '{"b": 2}'),
    ]

    with pytest.raises(ValueError, match="integer"):
        by_id.add_tool_fragment(tool_call_fragment(None, arguments="{}"))

    for bad_index in (True, "0", 1.5):
        invalid = StreamAccumulator()
        with pytest.raises(ValueError, match="integer"):
            invalid.add_tool_fragment(
                tool_call_fragment(bad_index, call_id="c1", name="lookup_record", arguments="{}")
            )


@pytest.mark.asyncio
async def test_adapter_round_trips_tool_extra_content_for_explicit_scope_without_persisting():
    from morrow.core.models import ToolMessage
    from morrow.runtime.conversation import MessageRecord
    from morrow.runtime.durable_log import durable_from_conversation_record

    extra = {"google": {"thought_signature": "sig_opaque_123"}}
    chunk = tool_stream_chunk(
        [
            SimpleNamespace(
                index=None,
                id="call_sig",
                type="function",
                function=SimpleNamespace(name="lookup_record", arguments='{"k": 1}'),
                model_extra={"extra_content": extra},
            )
        ],
        finish="stop",
    )
    gemini = OpenAICompatibleProvider(
        "https://generativelanguage.googleapis.com/v1beta/openai/",
        "credential-sentinel",
        replay_scope="trusted-config",
    )
    gemini._client = SimpleNamespace(
        chat=SimpleNamespace(completions=FakeCompletions(AsyncChunks([chunk])))
    )

    events = []
    async for ev in gemini.stream(
        ModelRef(provider_id="google", model_id="m1"),
        [UserMessage(content="check")],
        tools=(demo_tool(),),
    ):
        events.append(ev)

    assistant_msg = events[-1].message
    call = assistant_msg.tool_calls[0]
    assert hash(call) is not None
    # Never leaked into model_dump or durable conversation projections.
    assert "provider_extra_json" not in call.model_dump()
    assert "provider_origin" not in call.model_dump()
    durable = durable_from_conversation_record(
        MessageRecord(sequence=1, message=assistant_msg),
        record_id="rec_1",
        session_id="ses_1",
    )
    assert "thought_signature" not in str(durable.payload)

    history = [
        UserMessage(content="check"),
        assistant_msg,
        ToolMessage(tool_call_id="call_sig", content='{"ok": true}'),
    ]

    # The explicit scope and normalized endpoint allow replay across instances.
    same_origin = OpenAICompatibleProvider(
        "https://generativelanguage.googleapis.com/v1beta/openai",
        "credential-sentinel",
        replay_scope="trusted-config",
    )
    same_origin._client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=FakeCompletions(AsyncChunks([stream_chunk(text="done", finish="stop")]))
        )
    )
    async for _ in same_origin.stream(ModelRef(provider_id="google", model_id="m1"), history):
        pass
    sent_same = same_origin._client.chat.completions.kwargs["messages"][1]["tool_calls"][0]
    assert sent_same["extra_content"] == extra

    # Different origin omits vendor extra_content cleanly.
    other_origin = OpenAICompatibleProvider("https://api.openai.com/v1", "credential-sentinel")
    other_origin._client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=FakeCompletions(AsyncChunks([stream_chunk(text="done", finish="stop")]))
        )
    )
    async for _ in other_origin.stream(ModelRef(provider_id="openai", model_id="m1"), history):
        pass
    sent_other = other_origin._client.chat.completions.kwargs["messages"][1]["tool_calls"][0]
    assert "extra_content" not in sent_other

    assert "extra_content" not in serialize_messages(tuple(history))[1]["tool_calls"][0]


@pytest.mark.asyncio
async def test_adapter_rejects_invalid_or_oversized_tool_extra_content():
    for bad_extra in ("not-a-dict", {"google": {"thought_signature": "x" * 70_000}}):
        provider = provider_with_stream(
            AsyncChunks(
                [
                    tool_stream_chunk(
                        [
                            SimpleNamespace(
                                index=0,
                                id="call_1",
                                type="function",
                                function=SimpleNamespace(name="lookup_record", arguments="{}"),
                                extra_content=bad_extra,
                            )
                        ],
                        finish="tool_calls",
                    )
                ]
            )
        )
        events = await collect_stream_with_tools(provider, (demo_tool(),))
        assert events[-1].kind == "error"
        assert events[-1].failure.code == ModelErrorCode.INVALID_RESPONSE


@pytest.mark.parametrize("finish", ["length", "content_filter"])
@pytest.mark.parametrize("same_chunk", [True, False])
@pytest.mark.parametrize(
    "call_id,name", [(None, "lookup_record"), ("c", None), ("c", "lookup_record")]
)
async def test_incomplete_tool_batch_preserves_abnormal_finish(finish, same_chunk, call_id, name):
    chunk = tool_stream_chunk(
        [tool_call_fragment(0, call_id=call_id, name=name, arguments='{"key":')],
        finish=finish if same_chunk else None,
    )
    chunks = [chunk] if same_chunk else [chunk, tool_stream_chunk([], finish=finish)]
    chunks.append(usage_only_chunk(prompt_tokens=10, completion_tokens=2, total_tokens=12))
    events = await collect_stream_with_tools(
        provider_with_stream(AsyncChunks(chunks)), (demo_tool(),)
    )
    completed = events[-1]
    assert completed.kind == "completed"
    assert completed.finish_reason == ModelFinishReason(finish)
    assert completed.usage.total_tokens == 12
    assert completed.message is None


async def test_mixed_call_forms_keep_verified_order_and_argument_bytes():
    fragments = [
        tool_call_fragment(None, call_id="first", name="lookup_record", arguments='{"key": "a"} '),
        tool_call_fragment(1, call_id="later", name="lookup_record", arguments='{"key": "c"}'),
        tool_call_fragment(None, call_id="earlier", name="lookup_record", arguments='{"key": '),
        tool_call_fragment(0, call_id="earlier", arguments='"b"}'),
    ]
    events = await collect_stream_with_tools(
        provider_with_stream(
            AsyncChunks(
                [tool_stream_chunk([part]) for part in fragments]
                + [tool_stream_chunk([], finish="stop")]
            )
        ),
        (demo_tool(),),
    )
    assert events[-1].kind == "completed"
    assert [(call.id, call.name, call.arguments) for call in events[-1].message.tool_calls] == [
        ("first", "lookup_record", '{"key": "a"} '),
        ("earlier", "lookup_record", '{"key": "b"}'),
        ("later", "lookup_record", '{"key": "c"}'),
    ]


@pytest.mark.parametrize(
    "fragments",
    [
        [tool_call_fragment(-1, call_id="a", name="lookup_record", arguments="{}")],
        [tool_call_fragment(0, call_id="a", name="lookup_record", arguments='{"n":')],
        [tool_call_fragment(None, call_id="a", name="lookup_record", arguments="{}")] * 2,
        [
            tool_call_fragment(1, call_id="c", name="lookup_record", arguments="{}"),
            tool_call_fragment(None, call_id="b", name="lookup_record", arguments="{}"),
            tool_call_fragment(0, call_id="a", name="lookup_record", arguments="{}"),
        ],
    ],
)
async def test_inconsistent_tool_batch_has_no_completed_prefix(fragments):
    events = await collect_stream_with_tools(
        provider_with_stream(
            AsyncChunks(
                [tool_stream_chunk([part]) for part in fragments]
                + [tool_stream_chunk([], finish="tool_calls")]
            )
        ),
        (demo_tool(),),
    )
    assert events[-1].kind == "error"
    assert events[-1].failure.code == ModelErrorCode.INVALID_RESPONSE
    assert not any(event.kind == "completed" for event in events)


async def test_unindexed_late_id_can_bind_the_only_open_anonymous_call():
    events = await collect_stream_with_tools(
        provider_with_stream(
            AsyncChunks(
                [
                    tool_stream_chunk([tool_call_fragment(None, name="lookup_record")]),
                    tool_stream_chunk(
                        [tool_call_fragment(None, call_id="late", arguments='{"key": "a"}')],
                        finish="stop",
                    ),
                ]
            )
        ),
        (demo_tool(),),
    )
    assert events[-1].kind == "completed"
    assert [call.id for call in events[-1].message.tool_calls] == ["late"]


@pytest.mark.parametrize("fragment_layout", ["ambiguous", "complete", "duplicate_header"])
async def test_mixed_stream_executes_only_proven_calls(fragment_layout):
    from pydantic import BaseModel

    from fixtures.testing import make_context_builder
    from morrow.runtime.agent import AgentLoop
    from morrow.runtime.session import Session
    from morrow.runtime.tools import ToolExecutor, ToolRegistry, make_tool

    class Arguments(BaseModel):
        n: int

    seen = []

    async def record(arguments: Arguments) -> dict:
        seen.append(arguments.n)
        return {"n": arguments.n}

    registry = ToolRegistry()
    registry.register(
        make_tool(name="record", description="record", arguments_model=Arguments, handler=record)
    )
    provider = provider_with_stream(
        AsyncChunks(
            [
                tool_stream_chunk(
                    [
                        tool_call_fragment(0, call_id="a", name="record", arguments='{"n":1'),
                        tool_call_fragment(None, call_id="b", name="record", arguments='{"n":2'),
                    ]
                ),
                tool_stream_chunk(
                    [
                        tool_call_fragment(
                            None,
                            call_id=None if fragment_layout == "ambiguous" else "b",
                            arguments="0",
                        )
                    ]
                ),
                tool_stream_chunk(
                    [
                        tool_call_fragment(0, arguments="}"),
                        tool_call_fragment(None, call_id="b", arguments="}"),
                    ],
                    finish="stop",
                ),
            ]
        )
    )
    completions = provider._client.chat.completions
    if fragment_layout == "duplicate_header":
        registry.register(
            make_tool(
                name="recordrecord", description="record", arguments_model=Arguments, handler=record
            )
        )
        first = AsyncChunks(
            [
                tool_stream_chunk(
                    [tool_call_fragment(0, call_id="a", name="record", arguments="")]
                ),
                tool_stream_chunk(
                    [tool_call_fragment(0, call_id="a", name="record", arguments="")]
                ),
                tool_stream_chunk(
                    [tool_call_fragment(0, arguments='{"n":1}')], finish="tool_calls"
                ),
            ]
        )
    else:
        first = completions.response
    requests = []

    async def create(**request):
        requests.append(request)
        return (
            first if len(requests) == 1 else AsyncChunks([stream_chunk(text="done", finish="stop")])
        )

    provider._client.chat.completions.create = create
    builder = make_context_builder(retry_enabled=False)
    executor = ToolExecutor(registry.snapshot(), builder.run_policy)
    session = Session(session_id="ses_test")
    loop = AgentLoop(
        provider,
        ModelRef(provider_id="p", model_id="m"),
        builder,
        tool_executor=executor,
    )
    events = [event async for event in loop.run_task(session, "record two numbers")]
    if fragment_layout != "complete":
        assert seen == []
        assert len(requests) == 1
        assert events[-1].payload["finish_reason"] == FinishReason.ERROR.value
    else:
        assert seen == [1, 20]
        assert len(requests) == 2
        assert events[-1].payload["finish_reason"] == FinishReason.STOP.value
        followup = requests[1]["messages"]
        assert [message["tool_call_id"] for message in followup if message["role"] == "tool"] == [
            "a",
            "b",
        ]


@pytest.mark.parametrize(
    "url, budget_field",
    [
        ("https://example.test/v1", "max_tokens"),
        ("https://api.openai.com/v1", "max_completion_tokens"),
    ],
)
@pytest.mark.parametrize("max_output_tokens", [None, 2048])
async def test_stream_and_summary_output_limits_are_separate_from_capability(
    url, budget_field, max_output_tokens
):
    from morrow.adapters.models.openai_compatible import make_openai_compatible
    from morrow.core.models import ModelCapabilityOverrides

    config = ProviderConfig(
        adapter="openai-compatible",
        base_url=url,
        models={
            "choice": ProviderModelConfig(
                api_model_id="frozen-choice",
                capabilities=ModelCapabilityOverrides(max_output_tokens=1024),
            )
        },
    )
    provider = (
        make_openai_compatible(config, "fixture")
        if max_output_tokens is None
        else OpenAICompatibleProvider(url, "fixture", max_output_tokens=max_output_tokens)
    )
    fake = FakeCompletions(AsyncChunks([stream_chunk(text="answer", finish="stop")]))
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=fake))
    model = ModelRef(provider_id="test", model_id="choice")
    messages = [UserMessage(content="Answer")]
    response = [event async for event in provider.stream(model, messages)]
    assert response[-1].finish_reason is ModelFinishReason.STOP
    stream_budget = {
        key: fake.kwargs[key]
        for key in ("max_tokens", "max_completion_tokens")
        if key in fake.kwargs
    }
    assert stream_budget == ({} if max_output_tokens is None else {budget_field: max_output_tokens})
    if max_output_tokens is None:
        assert fake.kwargs["model"] == "frozen-choice"

    fake.response = SimpleNamespace(
        choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="summary"))],
    )
    for requested in (512, 4096):
        result = await provider.complete_result(model, messages, max_output_tokens=requested)
        assert result.finish_reason is ModelFinishReason.STOP
        assert fake.kwargs[budget_field] == (
            min(requested, max_output_tokens) if max_output_tokens is not None else requested
        )


@pytest.mark.parametrize("first_id", ["a", None])
async def test_equal_name_fragments_without_a_repeated_call_id_are_concatenated(first_id):
    events = await collect_stream_with_tools(
        provider_with_stream(
            AsyncChunks(
                [
                    tool_stream_chunk(
                        [tool_call_fragment(0, call_id=first_id, name="a", arguments="")]
                    ),
                    tool_stream_chunk(
                        [
                            tool_call_fragment(
                                0, call_id=None if first_id else "a", name="a", arguments="{}"
                            )
                        ],
                        finish="tool_calls",
                    ),
                ]
            )
        ),
        (demo_tool(),),
    )
    assert events[-1].kind == "completed"
    (call,) = events[-1].message.tool_calls
    assert (call.name, call.id, call.arguments) == ("aa", "a", "{}")

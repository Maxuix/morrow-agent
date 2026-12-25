from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from morrow.adapters.models.openai_compatible import OpenAICompatibleProvider
from morrow.core.models import GenerationOptions, ModelProviderError, ModelRef, UserMessage

with pytest.MonkeyPatch.context() as path:
    path.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from evals.project_metrics import run
    from evals.project_metrics.campaign import DEFAULT_PRICE
    from evals.project_metrics.live_pilot import (
        OPENAI_URL,
        PilotChat,
        PilotPreflightError,
        credential,
    )
    from evals.project_metrics.pricing import PriceSnapshot


@pytest.fixture
def frozen():
    original = PriceSnapshot.model_validate_json(DEFAULT_PRICE.read_bytes())
    today = datetime.now(UTC)
    price = original.model_copy(
        update={"valid_from": today - timedelta(days=1), "valid_until": today + timedelta(days=1)}
    )
    return SimpleNamespace(price=price, limits=SimpleNamespace(max_output_tokens=4096))


class Stream:
    def __init__(self, chunks):
        self.chunks = iter(chunks)
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        chunk = next(self.chunks, None)
        if chunk is None:
            raise StopAsyncIteration
        return chunk

    async def close(self):
        self.closed = True


class SDK:
    def __init__(self, response):
        self.calls = []
        self.chat = SimpleNamespace(completions=self)
        self.response = response

    async def create(self, **wire):
        self.calls.append(wire)
        return self.response


USAGE = {
    "prompt_tokens": 20,
    "completion_tokens": 4,
    "total_tokens": 24,
    "prompt_tokens_details": {"cached_tokens": 5},
}


def adapter(frozen, client, *, limit=1):
    guarded = PilotChat(frozen, limit, client)
    provider = OpenAICompatibleProvider(OPENAI_URL, "test-fixture", max_output_tokens=4096)
    provider._client = guarded
    return provider, guarded


@pytest.mark.parametrize("mode", ["known", "missing", "tier_changed", "model_changed", "over_cap"])
async def test_live_stream_stops_on_unknown_and_enforces_wire_cap(frozen, mode):
    route = {"model": frozen.price.model_snapshot, "service_tier": "default"}
    choice = SimpleNamespace(index=0, finish_reason="stop", delta=SimpleNamespace(content="done"))
    chunks = [SimpleNamespace(**route, choices=[choice], usage=None)]
    if mode != "missing":
        used = (
            USAGE
            if mode != "over_cap"
            else {**USAGE, "completion_tokens": 4097, "total_tokens": 4117}
        )
        tier = "priority" if mode == "tier_changed" else "default"
        chunks.append(
            SimpleNamespace(
                model="unexpected-alias" if mode == "model_changed" else route["model"],
                service_tier=tier,
                choices=[],
                usage=used,
            )
        )
    stream = Stream(chunks)
    client = SDK(stream)
    provider, guard = adapter(frozen, client)
    model = ModelRef(provider_id="openai", model_id=route["model"])
    messages = [UserMessage(content="fixture")]
    generation = GenerationOptions(reasoning_effort="medium")
    events = [event async for event in provider.stream(model, messages, generation=generation)]
    assert events[-1].kind == "completed"
    assert stream.closed
    assert client.calls[0]["max_completion_tokens"] == 4096
    assert client.calls[0]["service_tier"] == "default"
    assert client.calls[0]["store"] is False
    assert client.calls[0]["stream_options"] == {"include_usage": True}
    evidence = guard.evidence()
    assert evidence.dispatched == 1
    if mode in {"known", "over_cap"}:
        assert evidence.priced == 1
        assert evidence.known_usd == ("0.000029625" if mode == "known" else "0.018448125")
        assert evidence.known_tokens == (24 if mode == "known" else 4117)
    else:
        assert evidence.priced == 0 and evidence.known_usd is None
        assert (
            evidence.unknown_reason
            == {
                "missing": "missing_final_usage",
                "tier_changed": "route_mismatch",
                "model_changed": "route_mismatch",
            }[mode]
        )
    retry = [event async for event in provider.stream(model, messages, generation=generation)]
    assert retry[-1].kind == "error" and not retry[-1].failure.retryable
    assert guard.evidence().stop_reason == (
        "request_limit"
        if mode == "known"
        else "reported_limit_exceeded"
        if mode == "over_cap"
        else "unknown_exposure"
    )
    assert len(client.calls) == 1


async def test_nonstream_cap_and_text_only_share_the_same_guard(frozen):
    response = SimpleNamespace(
        model=frozen.price.model_snapshot,
        service_tier="default",
        usage=USAGE,
        choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="summary"))],
    )
    client = SDK(response)
    provider, guard = adapter(frozen, client, limit=2)
    model = ModelRef(provider_id="openai", model_id=frozen.price.model_snapshot)
    result = await provider.complete_result(
        model, [UserMessage(content="fixture")], max_output_tokens=128
    )
    assert result.content == "summary"
    assert client.calls[0]["max_completion_tokens"] == 128
    assert client.calls[0]["reasoning_effort"] == "medium"
    with pytest.raises(ModelProviderError):
        await guard.create(
            model=model.model_id,
            messages=[{"content": [{"type": "image_url", "image_url": {"url": "fixture"}}]}],
            stream=False,
            max_completion_tokens=128,
        )
    assert guard.evidence().stop_reason == "wire_mismatch"
    assert len(client.calls) == 1


async def test_pilot_settles_usage_on_finish_chunk_and_holds_truncated_stream(frozen):
    route = {"model": frozen.price.model_snapshot, "service_tier": "default"}
    choice = SimpleNamespace(index=0, finish_reason="stop", delta=SimpleNamespace(content="done"))
    response = Stream([SimpleNamespace(**route, choices=[choice], usage=USAGE)])
    provider, guard = adapter(frozen, SDK(response))
    events = [
        event
        async for event in provider.stream(
            ModelRef(provider_id="openai", model_id=route["model"]),
            [UserMessage(content="fixture")],
            generation=GenerationOptions(reasoning_effort="medium"),
        )
    ]
    assert events[-1].kind == "completed"
    assert events[-1].usage.details.snapshot == "final"
    assert guard.evidence().priced == 1
    # Usage seen before a finish signal cannot settle a truncated response.
    incomplete = Stream([SimpleNamespace(**route, choices=[], usage=USAGE)])
    provider, guard = adapter(frozen, SDK(incomplete))
    events = [
        event
        async for event in provider.stream(
            ModelRef(provider_id="openai", model_id=route["model"]),
            [UserMessage(content="fixture")],
            generation=GenerationOptions(reasoning_effort="medium"),
        )
    ]
    assert events[-1].kind == "error"
    assert guard.evidence().priced == 0
    assert guard.evidence().unknown_reason == "missing_final_usage"


async def test_http_402_and_sse_error_keep_unknown_exposure(frozen):
    import httpx
    import openai

    class PaymentSDK(SDK):
        async def create(self, **wire):
            self.calls.append(wire)
            response = httpx.Response(
                402, request=httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
            )
            raise openai.APIStatusError("private-provider-body", response=response, body=None)

    for client in (
        PaymentSDK(None),
        SDK(
            Stream(
                [
                    SimpleNamespace(
                        error={
                            "code": "upstream_payment_required",
                            "message": "private-provider-body",
                        }
                    )
                ]
            )
        ),
    ):
        provider, guard = adapter(frozen, client, limit=2)
        model = ModelRef(provider_id="openai", model_id=frozen.price.model_snapshot)
        messages = [UserMessage(content="fixture")]
        events = [event async for event in provider.stream(model, messages)]
        assert events[-1].kind == "error"
        assert "private-provider-body" not in str(events)
        assert guard.evidence().dispatched == 1 and guard.evidence().priced == 0
        assert guard.evidence().known_usd is None
        assert guard.evidence().unknown_reason == "response_unsettled"
        _ = [event async for event in provider.stream(model, messages)]
        assert guard.evidence().stop_reason == "unknown_exposure"
        assert len(client.calls) == 1


def test_credentials_pass_only_through_worker_pipe(tmp_path, monkeypatch):
    fixture = "synthetic-fixture-key"

    def start(argv, *, env, pass_fds, **options):
        assert fixture not in argv and fixture not in env.values()
        assert "OPENAI_API_KEY" not in env
        assert argv[-2] == "--credential-fd"
        with os.fdopen(os.dup(int(argv[-1])), "rb") as pipe:
            assert pipe.read() == fixture.encode()
        assert pass_fds == (91, int(argv[-1]))
        return SimpleNamespace(wait=lambda timeout: 0)

    monkeypatch.setattr(run.subprocess, "Popen", start)
    monkeypatch.setenv("OPENAI_API_KEY", fixture)
    assert (
        run.run_worker(
            tmp_path,
            SimpleNamespace(folder=tmp_path),
            SimpleNamespace(root_timeout_seconds=1),
            tmp_path / "catalog",
            None,
            91,
            secret=fixture,
        )
        == "finished"
    )


def test_local_credential_file_requires_private_permissions(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("MORROW_OPENAI_API_KEY", raising=False)
    path = tmp_path / "secret.env"
    with pytest.raises(PilotPreflightError, match="missing"):
        credential(path)
    path.write_text("OPENAI_API_KEY=synthetic-fixture-key\n")
    path.chmod(0o644)
    with pytest.raises(PilotPreflightError, match="0600"):
        credential(path)
    path.chmod(0o600)
    assert credential(path) == "synthetic-fixture-key"

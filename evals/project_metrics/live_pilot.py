"""Direct OpenAI SDK transport restricted to the authorized E7 Pilot."""

from __future__ import annotations

import json
import os
import shlex
from datetime import UTC, datetime
from decimal import Context, Decimal, localcontext
from pathlib import Path
from types import SimpleNamespace

import httpx
from openai import AsyncOpenAI

from morrow.adapters.models.openai_compatible import _normalize_usage, _reject_error_envelope
from morrow.core.accounting import RequestAccount
from morrow.core.models import (
    ModelBillingRoute,
    ModelCost,
    ModelErrorCode,
    ModelFailure,
    ModelFailureOrigin,
    ModelProviderError,
    ModelRef,
)

from .campaign import FrozenCampaign
from .pricing import price_request
from .trial_store import PilotTransport

OPENAI_URL = "https://api.openai.com/v1"
KEY_VARIABLES = ("OPENAI_API_KEY", "MORROW_OPENAI_API_KEY")
MAX_KEY_BYTES = 1024


class PilotPreflightError(RuntimeError):
    """Operator-facing, fixed credential or account failure."""


def credential(path: Path | None = None) -> str:
    values = {os.environ[name] for name in KEY_VARIABLES if os.environ.get(name)}
    if not values:
        path = path or Path.home() / ".morrow-evals" / "openai.env"
        if path.is_file() and not path.is_symlink():
            if path.stat().st_mode & 0o077:
                raise PilotPreflightError("OpenAI credential file permissions must be 0600")
            for line in path.read_text(encoding="utf-8").splitlines():
                name, separator, raw = line.strip().removeprefix("export ").partition("=")
                if separator and name.strip() in KEY_VARIABLES:
                    try:
                        fields = shlex.split(raw, comments=True)
                    except ValueError:
                        raise PilotPreflightError(
                            "OpenAI credential assignment is invalid"
                        ) from None
                    if len(fields) != 1:
                        raise PilotPreflightError("OpenAI credential assignment is invalid")
                    values.add(fields[0])
    if not values:
        raise PilotPreflightError("direct OpenAI API credential is missing")
    if len(values) != 1:
        raise PilotPreflightError("direct OpenAI API credential is ambiguous")
    return validate_key(values.pop())


def validate_key(value: str) -> str:
    if not value or len(value) > MAX_KEY_BYTES or any(not 33 <= ord(char) <= 126 for char in value):
        raise PilotPreflightError("direct OpenAI API credential format is invalid")
    return value


def sdk(key: str) -> AsyncOpenAI:
    http = httpx.AsyncClient(
        trust_env=False, follow_redirects=False, timeout=httpx.Timeout(60, connect=20)
    )
    return AsyncOpenAI(
        api_key=key, base_url=OPENAI_URL, max_retries=0, http_client=http, timeout=http.timeout
    )


async def verify_access(key: str, model_snapshot: str) -> None:
    """Check credential and snapshot access using a model metadata request."""
    try:
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=20) as client:
            response = await client.get(
                f"{OPENAI_URL}/models/{model_snapshot}", headers={"Authorization": f"Bearer {key}"}
            )
            response.raise_for_status()
            if response.json().get("id") != model_snapshot:
                raise PilotPreflightError("direct OpenAI returned a different model snapshot")
    except httpx.HTTPStatusError as exc:
        reason = {
            401: "direct OpenAI API credential was rejected",
            403: "direct OpenAI project does not permit model metadata access",
            404: "direct OpenAI project cannot access the frozen model snapshot",
            429: "direct OpenAI metadata access is rate limited",
        }.get(exc.response.status_code, "direct OpenAI metadata request failed")
        raise PilotPreflightError(reason) from None
    except (httpx.RequestError, ValueError, AttributeError):
        raise PilotPreflightError("direct OpenAI metadata request could not be verified") from None


def _text_only(messages: list[dict]) -> bool:
    for message in messages:
        content = message.get("content")
        if content is None or isinstance(content, str):
            continue
        if not isinstance(content, list) or any(
            not isinstance(item, dict) or item.get("type") != "text" for item in content
        ):
            return False
    return True


class PilotChat:
    """Per-trial guard shared by all adapters, retries, and Session turns."""

    def __init__(self, frozen: FrozenCampaign, request_limit: int, client):
        self.frozen = frozen
        self.request_limit = request_limit
        self.client = client
        self.chat = SimpleNamespace(completions=self)
        self.dispatched = 0
        self.priced = 0
        self.known_tokens = 0
        self.known_usd = Decimal(0)
        self.stop_reason = None
        self.unknown_reason = None

    @property
    def stopped(self) -> bool:
        return self.stop_reason is not None

    @property
    def invalid_script(self) -> bool:
        return False

    async def close(self):
        # Production can close one adapter after a turn. The trial owns the SDK.
        pass

    def evidence(self) -> PilotTransport:
        return PilotTransport(
            dispatched=self.dispatched,
            priced=self.priced,
            known_tokens=self.known_tokens if self.priced else None,
            known_usd=format(self.known_usd, "f") if self.priced else None,
            stop_reason=self.stop_reason,
            unknown_reason=self.unknown_reason,
        )

    def stop(self, reason) -> None:
        if self.stop_reason is None:
            self.stop_reason = reason

    def _deny(self, reason) -> None:
        self.stop(reason)
        raise ModelProviderError(
            ModelFailure(
                code=ModelErrorCode.INTERNAL,
                origin=ModelFailureOrigin.ADAPTER,
                retryable=False,
                message="Pilot request admission refused",
            )
        )

    async def create(self, *, model, messages, stream, max_completion_tokens, **options):
        if self.stop_reason is not None:
            self._deny(self.stop_reason)
        if self.dispatched != self.priced:
            self._deny("unknown_exposure")
        if self.dispatched >= self.request_limit:
            self._deny("request_limit")
        price = self.frozen.price
        started = datetime.now(UTC)
        if not price.valid_from <= started < price.valid_until:
            self._deny("price_expired")
        tools = options.get("tools", [])
        # The byte guard is conservative. The fixed remote snapshot also enforces
        # the 400k token context, which bounds admitted input for pricing.
        payload = json.dumps([messages, tools], ensure_ascii=False, allow_nan=False).encode()
        if (
            model != price.model_snapshot
            or type(max_completion_tokens) is not int
            or not 0 < max_completion_tokens <= self.frozen.limits.max_output_tokens
            or not _text_only(messages)
            or any(tool.get("type") != "function" for tool in tools)
            or options.get("reasoning_effort", "medium") != "medium"
            or (stream and options.get("stream_options") != {"include_usage": True})
            or set(options).difference(
                {"tools", "tool_choice", "stream_options", "reasoning_effort", "timeout"}
            )
        ):
            self._deny("wire_mismatch")
        if len(payload) + max_completion_tokens + 4096 > price.context_window_tokens:
            self._deny("input_limit")
        self.dispatched += 1
        self.unknown_reason = "response_unsettled"
        options["reasoning_effort"] = "medium"
        response = await self.client.chat.completions.create(
            model=model,
            messages=messages,
            stream=stream,
            max_completion_tokens=max_completion_tokens,
            service_tier="default",
            store=False,
            **options,
        )
        observation = _ObservedResponse(self, started, max_completion_tokens)
        if stream:
            return _ObservedStream(response, observation)
        observation.observe(response, final=True)
        observation.settle()
        return response


class _ObservedResponse:
    def __init__(self, gate: PilotChat, started: datetime, output_cap: int):
        self.gate = gate
        self.started = started
        self.output_cap = output_cap
        self.models = set()
        self.tiers = set()
        self.usage = None
        self.invalid_usage = False

    def observe(self, response, *, final: bool):
        _reject_error_envelope(response)
        model = getattr(response, "model", None)
        tier = getattr(response, "service_tier", None)
        if isinstance(model, str):
            self.models.add(model)
        if isinstance(tier, str):
            self.tiers.add(tier)
        raw = getattr(response, "usage", None)
        if not final or raw is None:
            return
        try:
            usage = _normalize_usage(raw, official=True, final=True)
        except (TypeError, ValueError):
            self.invalid_usage = True
            return
        if self.usage is not None and self.usage != usage:
            self.invalid_usage = True
        self.usage = usage

    def settle(self):
        gate = self.gate
        price = gate.frozen.price
        if self.models != {price.model_snapshot} or self.tiers != {price.service_tier}:
            gate.unknown_reason = "route_mismatch"
            return
        usage = self.usage
        if (
            self.invalid_usage
            or usage is None
            or usage.details is None
            or usage.output_tokens is None
        ):
            gate.unknown_reason = "missing_final_usage"
            return
        route = ModelBillingRoute(
            requested_model=price.model_snapshot,
            served_model=price.model_snapshot,
            service_tier=price.service_tier,
            text_only=True,
        )
        usage = usage.model_copy(
            update={
                "details": usage.details.model_copy(update={"billing_route": route}),
            }
        )
        evidence = RequestAccount(
            source="agent_run",
            request_id=f"pilot-{gate.dispatched}",
            purpose="agent",
            state="completed",
            ordinal=gate.dispatched,
            model=ModelRef(provider_id="openai", model_id=price.model_snapshot),
            admitted_at=self.started,
            usage=usage,
            cost=ModelCost.unavailable(),
        )
        priced = price_request(evidence, price)
        if priced.amount is None:
            gate.unknown_reason = "unpriced_usage"
            return
        gate.priced += 1
        gate.known_tokens += usage.total_tokens
        with localcontext(Context(prec=64)):
            gate.known_usd += Decimal(priced.amount.amount)
        gate.unknown_reason = None
        if usage.output_tokens > self.output_cap:
            # A contract violation is still a real, priced request. Preserve its
            # full cost and stop further admission instead of losing settlement.
            gate.stop("reported_limit_exceeded")


class _ObservedStream:
    def __init__(self, response, observation: _ObservedResponse):
        self.response = response
        self.iterator = aiter(response)
        self.observation = observation
        self.finished = False
        self.drained = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            chunk = await anext(self.iterator)
        except StopAsyncIteration:
            if not self.drained:
                self.drained = True
                self.observation.settle()
            raise
        choices = getattr(chunk, "choices", None) or []
        finishing = any(getattr(choice, "finish_reason", None) for choice in choices)
        self.observation.observe(chunk, final=(self.finished and not choices) or finishing)
        self.finished |= finishing
        return chunk

    async def close(self):
        await self.response.close()

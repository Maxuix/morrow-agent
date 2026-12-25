"""One isolated RealTask worker using the production headless Session composition."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

from pydantic import TypeAdapter, model_validator
from tests.fixtures.credentials import MemoryCredentialStore

from morrow.adapters.models.openai_compatible import OpenAICompatibleProvider
from morrow.bootstrap import build_application, build_session_application
from morrow.core.capabilities import PermissionPreset, PermissionProfile
from morrow.core.models import (
    AgentEvent,
    CredentialRef,
    GenerationOptions,
    ModelCapabilityOverrides,
    ModelRef,
    ProviderConfig,
    ProviderModelConfig,
    StateWriteStatus,
)

from ._identity import digest
from .campaign import (
    LIVE_MODES,
    RELAY_CONTEXT,
    RELAY_MODEL,
    FrozenCampaign,
    campaign_directory,
    private_path,
)
from .contracts import Count, Identifier, Record, TimeMeasurement, TrialKey
from .live_pilot import MAX_KEY_BYTES, OPENAI_URL, PilotChat, sdk, validate_key
from .qualification import CaseCard, load_cases, prepare
from .relay import CodexRelay
from .trial_store import (
    Admission,
    WorkerIdentity,
    WorkerResult,
    delivery_identity,
    open_campaign,
    publish,
)


class Tokens(Record):
    input: Count
    output: Count
    cached: Count

    @model_validator(mode="after")
    def validate_cache(self):
        if self.cached > self.input:
            raise ValueError("script cache usage exceeds input")
        return self


class ToolCall(Record):
    name: Identifier
    arguments: dict


class Reply(Record):
    text: str = ""
    tools: tuple[ToolCall, ...] = ()
    usage: Tokens | None = None


Script = TypeAdapter(dict[Identifier, dict[Identifier, tuple[Reply, ...]]])


def read_script(path: Path, frozen: FrozenCampaign) -> dict:
    raw = path.read_bytes()
    if digest(raw) != frozen.script_sha256:
        raise ValueError("script differs from frozen manifest")
    script = Script.validate_json(raw)
    variants = {variant.variant_id for variant in frozen.spec.variants}
    cases = {case.case_id for case in frozen.spec.cases}
    if script.keys() != variants or any(book.keys() != cases for book in script.values()):
        raise ValueError("script must cover exactly the frozen variants and cases")
    if any(not replies for book in script.values() for replies in book.values()):
        raise ValueError("script has an empty case")
    return script


class FakeChat:
    """Script SDK chunks through the real adapter without creating an SDK client."""

    def __init__(self, frozen: FrozenCampaign, case: CaseCard, replies: tuple[Reply, ...]):
        self.frozen = frozen
        self.request_limit = case.request_limit
        self.replies = iter(replies)
        self.calls = 0
        self.unknown_usage = False
        self.stopped = False
        self.invalid_script = False
        self.chat = SimpleNamespace(completions=self)

    async def close(self):
        pass

    async def create(self, *, model, messages, stream, max_completion_tokens, **options):
        if self.calls >= self.request_limit or self.unknown_usage:
            self.stopped = True
            raise ValueError("frozen budget admission refused")
        if (
            model != self.frozen.price.model_snapshot
            or not 0 < max_completion_tokens <= self.frozen.limits.max_output_tokens
            or (stream and options.get("stream_options") != {"include_usage": True})
            or (stream and options.get("reasoning_effort") != "medium")
        ):
            self.invalid_script = True
            raise ValueError("request differs from frozen model wire")
        reply = next(self.replies, None)
        if reply is None:
            self.invalid_script = True
            raise ValueError("script exhausted")
        self.calls += 1
        usage = reply.usage
        self.unknown_usage = usage is None
        if usage is not None and (
            usage.output > max_completion_tokens
            or usage.input + usage.output > self.frozen.price.context_window_tokens
        ):
            self.invalid_script = True
            raise ValueError("scripted usage exceeds request cap")
        raw_usage = (
            {
                "prompt_tokens": usage.input,
                "completion_tokens": usage.output,
                "total_tokens": usage.input + usage.output,
                "prompt_tokens_details": {"cached_tokens": usage.cached},
            }
            if usage is not None
            else None
        )
        route = {"model": model, "service_tier": self.frozen.price.service_tier}
        if not stream:
            if reply.tools:
                self.invalid_script = True
                raise ValueError("non-streaming reply cannot include tools")
            return SimpleNamespace(
                **route,
                choices=[
                    SimpleNamespace(
                        finish_reason="stop", message=SimpleNamespace(content=reply.text)
                    )
                ],
                usage=raw_usage,
            )
        tool_calls = [
            SimpleNamespace(
                index=index,
                id=f"script-{self.calls}-{index}",
                type="function",
                function=SimpleNamespace(name=tool.name, arguments=json.dumps(tool.arguments)),
            )
            for index, tool in enumerate(reply.tools)
        ]

        async def chunks() -> AsyncIterator:
            yield SimpleNamespace(
                **route,
                usage=None,
                choices=[
                    SimpleNamespace(
                        index=0,
                        delta=SimpleNamespace(content=reply.text or None, tool_calls=tool_calls),
                        finish_reason="tool_calls" if tool_calls else "stop",
                    )
                ],
            )
            if raw_usage is not None:
                yield SimpleNamespace(**route, usage=raw_usage, choices=[])

        return chunks()


def measure(scope, clock: str, started: tuple[datetime, float]) -> TimeMeasurement:
    return TimeMeasurement(
        scope=scope,
        completeness="complete",
        seconds=monotonic() - started[1],
        clock_domain_id=clock,
        started_at_utc=started[0],
        ended_at_utc=datetime.now(UTC),
    )


def now() -> tuple[datetime, float]:
    return datetime.now(UTC), monotonic()


async def drive(
    folder: Path,
    frozen: FrozenCampaign,
    case: CaseCard,
    key: TrialKey,
    replies: tuple[Reply, ...],
    *,
    transport=None,
    relay: CodexRelay | None = None,
    credential: str = "scripted-offline",
) -> None:
    clock = uuid4().hex
    started = now()
    workspace = campaign_directory(folder / "candidate")
    prepare(case, workspace)
    chat = relay or transport or FakeChat(frozen, case, replies)
    credentials = MemoryCredentialStore()
    credential_ref = CredentialRef(
        ref="morrow-realtask-pilot" if transport else "morrow-realtask-scripted"
    )
    credentials.set(credential_ref.ref, credential)
    app = build_application(state_root=folder / "state", credentials=credentials)
    model = ModelRef(
        provider_id="codex-relay" if relay else "openai",
        model_id=RELAY_MODEL if relay else frozen.price.model_snapshot,
    )
    config = ProviderConfig(
        adapter="openai-compatible",
        base_url="" if relay else OPENAI_URL,
        credential_ref=credential_ref,
        models={
            model.model_id: ProviderModelConfig(
                api_model_id=model.model_id,
                capabilities=ModelCapabilityOverrides(
                    input_types=("text",),
                    context_window_tokens=RELAY_CONTEXT
                    if relay
                    else frozen.price.context_window_tokens,
                    max_output_tokens=frozen.limits.max_output_tokens,
                    reasoning_efforts=("medium",),
                ),
            )
        },
    )
    written = app.global_store.update(
        lambda value: value.model_copy(
            update={"active_model": model, "providers": {model.provider_id: config}}
        )
    )
    if written.status != StateWriteStatus.OK:
        raise ValueError("worker could not configure its isolated model")

    def build_provider(selected, credential):
        if selected != config:
            raise ValueError("worker model configuration changed")
        if relay is not None:
            return relay
        provider = OpenAICompatibleProvider(
            config.base_url,
            credential,
            max_output_tokens=frozen.limits.max_output_tokens,
        )
        provider._client = chat
        return provider

    app.registry.register("openai-compatible", build_provider, reasoning_implementation=("medium",))

    def verify_workspace(path: Path) -> None:
        if path != workspace:
            raise ValueError("product workspace resolves outside the isolated candidate")

    identity = app.workspace_service.confirm(
        app.workspace_service.resolve(workspace), validate_path=verify_workspace
    )
    verify_workspace(Path(identity.path))
    products = build_session_application(
        app,
        identity,
        permission_profile=PermissionProfile.from_preset(PermissionPreset.AUTO_SANDBOXED),
        headless=case.entrypoint == "cli_run",
    )
    persistence = products.persistence
    try:
        if (
            not products.sandbox_capability.supported
            or products.sandbox_capability.backend != "macos-seatbelt"
        ):
            raise ValueError("worker cannot use qualified Seatbelt sandbox")
        products.orchestrator.prepare_options = lambda _: {
            "generation": GenerationOptions(reasoning_effort="medium")
        }
        journal = persistence.journal
        publish(
            folder / "worker-identity.json",
            WorkerIdentity(
                workspace_id=identity.workspace_id,
                session_id=products.session.session_id,
            ),
        )
        timings = [measure("setup", clock, started)]
        root_id = None
        terminal = None
        turns = 0
        timed_out = False
        try:
            async with asyncio.timeout(case.root_timeout_seconds):
                for prompt in (case.instruction, case.follow_up):
                    if prompt is None:
                        break
                    terminal = None
                    async for event in products.orchestrator.stream(
                        prompt, interpret_commands=False
                    ):
                        if isinstance(event, AgentEvent) and event.type == "turn.completed":
                            terminal = event
                    if terminal is None:
                        break
                    turn = journal.get_turn(identity.workspace_id, terminal.turn_id)
                    if turn is None or (root_id is not None and turn.task_run_id != root_id):
                        raise ValueError("turn does not bind to the original root task")
                    root_id = turn.task_run_id
                    ledger = journal.accounting.root_task(identity.workspace_id, root_id)
                    if ledger is None:
                        raise ValueError("root task accounting missing")
                    publish(folder / f"turn-{turns}.json", ledger)
                    turns += 1
                    if terminal.payload.get("finish_reason") != "stop":
                        break
                    if (
                        (transport is not None or relay is not None)
                        and turns == 1
                        and case.follow_up
                        and chat.unknown_reason is not None
                    ):
                        chat.stop("unknown_exposure")
                        break
        except TimeoutError:
            timed_out = True
            root_id = persistence.current_task_run_id
            ledger = (
                journal.accounting.root_task(identity.workspace_id, root_id) if root_id else None
            )
            if ledger is None or turns >= 2:
                raise
            publish(folder / f"turn-{turns}.json", ledger)
            turns += 1
        if root_id is None or (terminal is None and not timed_out):
            raise ValueError("worker did not produce a terminal turn")
        reason = terminal.payload.get("finish_reason") if terminal else None
        stop = terminal.payload.get("stop_code") if terminal else None
        termination = (
            "budget_exhausted"
            if chat.stopped or stop in {"model_call_limit", "tool_call_limit"}
            else "timeout"
            if timed_out or stop == "run_timeout"
            else "cancelled"
            if reason == "cancelled"
            else "delivered"
            if reason == "stop"
            else "failed"
        )
        # Only the private delivery record carries answer text for a same-artifact regrade.
        answer = None
        if termination == "delivered" and not case.base_commit and not case.delivery_file:
            messages = products.session.log.messages_view()
            answer = next(
                (message.content for message in reversed(messages) if message.role == "assistant"),
                None,
            )
        if chat.invalid_script:
            raise ValueError("script does not match the requested trace")
        result = WorkerResult(
            key=key,
            root_task_id=root_id,
            termination=termination,
            turns=turns,
            answer=answer,
            delivery=delivery_identity(workspace, answer),
            timing=tuple(timings),
        )
    finally:
        persistence.close()
        if transport is not None or relay is not None:
            publish(folder / "transport.json", chat.evidence())
    publish(folder / "worker.json", result)


async def drive_live(
    folder: Path, frozen: FrozenCampaign, case: CaseCard, key: TrialKey, secret: str
) -> None:
    async with sdk(secret) as client:
        transport = PilotChat(frozen, case.request_limit, client)
        await drive(folder, frozen, case, key, (), transport=transport, credential=secret)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("folder", "campaign", "catalog"):
        parser.add_argument(name, type=Path)
    parser.add_argument("script", type=Path, nargs="?")
    parser.add_argument("--credential-fd", type=int)
    args = parser.parse_args()
    try:
        os.umask(0o077)
        directory = campaign_directory(args.campaign)
        folder = campaign_directory(args.folder)
        catalog = private_path(args.catalog)
        frozen = open_campaign(directory)
        admission = Admission.model_validate_json((folder / "admission.json").read_bytes())
        if (
            admission.key not in frozen.spec.schedule
            or admission.campaign_sha256 != frozen.sha256
            or folder != directory / "trials" / admission.key.trial_id
            or digest(catalog.read_bytes()) != frozen.catalog_sha256
        ):
            raise ValueError("worker admission differs from campaign")
        key = admission.key
        case = next(card for card in load_cases(catalog) if card.case_id == key.case_id)
        if frozen.mode == "scripted" and args.script is not None and args.credential_fd is None:
            replies = read_script(private_path(args.script), frozen)[key.variant_id][key.case_id]
            asyncio.run(drive(folder, frozen, case, key, replies))
        elif frozen.mode in LIVE_MODES and args.script is None and args.credential_fd is not None:
            with os.fdopen(args.credential_fd, "rb") as pipe:
                secret = validate_key(pipe.read(MAX_KEY_BYTES + 1).decode("ascii"))
            asyncio.run(drive_live(folder, frozen, case, key, secret))
        elif frozen.mode == "codex-relay" and args.script is None and args.credential_fd is None:
            relay = CodexRelay(folder, frozen, case)
            asyncio.run(
                drive(folder, frozen, case, key, (), relay=relay, credential="local-codex-session")
            )
        else:
            raise ValueError("worker inputs do not match the frozen transport")

    except Exception:
        # The supervisor stores only a fixed failure classification.
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

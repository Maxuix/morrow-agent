from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from morrow.core.models import ModelRef, ToolDefinition, UserMessage

with pytest.MonkeyPatch.context() as path:
    path.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from evals.project_metrics.campaign import RELAY_MODEL
    from evals.project_metrics.relay import SCHEMA, CodexRelay, _assistant, parse_events
    from evals.project_metrics.trial_store import can_admit


def events(*, usage=True, native_tool=False, output=8):
    rows = [
        {"type": "thread.started"},
        {"type": "turn.started"},
        {
            "type": "item.completed",
            "item": {
                "type": "agent_message",
                "text": json.dumps({"content": "fixture", "tool_calls": []}),
            },
        },
    ]
    if native_tool:
        rows.insert(2, {"type": "item.started", "item": {"type": "command_execution"}})
    if usage:
        rows.append(
            {
                "type": "turn.completed",
                "usage": {
                    "input_tokens": 20,
                    "cached_input_tokens": 5,
                    "output_tokens": output,
                    "reasoning_output_tokens": 2,
                },
            }
        )
    return b"\n".join(json.dumps(row).encode() for row in rows)


@pytest.fixture
def relay(tmp_path):
    case = SimpleNamespace(case_id="probe", request_limit=2)
    frozen = SimpleNamespace(
        relay=object(),
        limits=SimpleNamespace(max_output_tokens=4096),
        reservations={"probe": SimpleNamespace(tokens=16_000_000)},
    )
    return CodexRelay(tmp_path, frozen, case)


def test_relay_rejects_native_tool_event_while_preserving_known_usage():
    _, usage, failure = parse_events(events(native_tool=True))
    assert failure == "codex_tool_use"
    assert usage.input_tokens == 20
    assert usage.cached_input_tokens == 5
    assert usage.reasoning_output_tokens == 2


@pytest.mark.parametrize("mode", ["measured", "missing", "over_cap"])
async def test_relay_freezes_usage_and_stops_unsettled_or_over_cap_turns(relay, monkeypatch, mode):
    dispatched = 0

    async def codex(_prompt):
        nonlocal dispatched
        dispatched += 1
        return events(usage=mode != "missing", output=4097 if mode == "over_cap" else 8), 0

    monkeypatch.setattr(relay, "_codex", codex)
    model = ModelRef(provider_id="codex-relay", model_id=RELAY_MODEL)
    messages = [UserMessage(content="fixture")]
    results = [event async for event in relay.stream(model, messages)]
    outcome = results[-1]
    assert outcome.kind == ("completed" if mode == "measured" else "error")
    assert dispatched == 1
    record = relay.evidence()
    assert record.dispatched == 1 and record.measured == (0 if mode == "missing" else 1)
    assert record.known_tokens == {"measured": 28, "missing": None, "over_cap": 4117}[mode]
    if mode != "measured":
        retry = [event async for event in relay.stream(model, messages)]
        assert retry[-1].kind == "error"
        assert dispatched == 1
    else:
        assert outcome.usage.total_tokens == 28
        assert outcome.cost.amount_minor is None
    for path in relay.folder.glob("*.json"):
        assert "fixture" not in path.read_text()


def test_token_only_relay_admission_keeps_currency_missing():
    reservation = SimpleNamespace(tokens=16_000_000, usd=None)
    current = {"unknown_exposure": [], "remaining_tokens": 16_000_000, "remaining_usd": None}
    assert can_admit(current, reservation)
    assert not can_admit({**current, "unknown_exposure": ["unsettled"]}, reservation)


@pytest.mark.parametrize("content", [None, "", "   ", "Read the file."])
def test_relay_tool_content_matches_schema_and_core_contract(content):
    from jsonschema import validate

    reply = {
        "content": content,
        "tool_calls": [{"name": "read", "arguments_json": '{"path":"state.txt"}'}],
    }
    validate(reply, SCHEMA)
    tool = ToolDefinition(
        function={"name": "read", "description": "Read a file", "parameters": {"type": "object"}}
    )
    message = _assistant(json.dumps(reply), [tool], 1)
    assert message.content == (content if content and content.strip() else None)
    assert len(message.tool_calls) == 1
    assert message.tool_calls[0].name == "read"


@pytest.mark.parametrize("content", [None, "", "   "])
def test_relay_empty_answer_without_tools_is_still_invalid(content):
    with pytest.raises(ValueError):
        _assistant(json.dumps({"content": content, "tool_calls": []}), [], 1)


@pytest.mark.parametrize(
    "calls",
    [
        [{"name": "unlisted", "arguments_json": "{}"}],
        [{"name": "read", "arguments_json": "[]"}],
        [{"name": "read", "arguments_json": "{}"}] * 9,
    ],
)
def test_relay_blank_content_does_not_relax_tool_validation(calls):
    tool = ToolDefinition(
        function={"name": "read", "description": "Read a file", "parameters": {"type": "object"}}
    )
    with pytest.raises(ValueError):
        _assistant(json.dumps({"content": " ", "tool_calls": calls}), [tool], 1)

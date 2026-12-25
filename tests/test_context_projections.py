"""Purpose-safe context projections, canonical sizing, and legal reduction."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from fixtures.testing import make_context_builder, seed_user_turn
from morrow.adapters.models.openai_compatible import estimate_request_chars
from morrow.application.context import ContextBudgetError
from morrow.core.context import ContextRunLabel, PromptConstraintSource
from morrow.core.models import (
    AssistantMessage,
    FinishReason,
    FunctionToolCall,
    ToolDefinition,
    ToolFunction,
    ToolMessage,
    UserMessage,
)
from morrow.runtime.session import Session


def _call(call_id: str, *, arguments: str = "{}") -> FunctionToolCall:
    return FunctionToolCall(id=call_id, name="lookup_record", arguments=arguments)


def _append_cycle(session: Session, calls, results) -> None:
    session.log.append_assistant(AssistantMessage(tool_calls=tuple(calls)))
    for call, result in zip(calls, results, strict=True):
        session.log.append_tool_result(call.id, result)


def _seed_tool_turn(session: Session, *, result: str = "secret-tool-data") -> None:
    session.log.begin_turn(UserMessage(content="completed user"))
    _append_cycle(session, [_call("c1")], [result])
    session.log.append_assistant(AssistantMessage(content="completed final"))
    session.log.finish_turn(FinishReason.STOP)


def test_explicit_projections_keep_tool_data_out_of_structured_view():
    session = Session(session_id="s")
    _seed_tool_turn(session)
    seed_user_turn(session, "failed latest user", finish=FinishReason.ERROR)
    builder = make_context_builder()

    chat_session = Session(session_id="chat", log=session.log)
    chat_session.log.begin_turn(UserMessage(content="current chat"))
    chat = builder.build(chat_session)
    structured = builder.build(chat_session, purpose="structured")

    assert len([message for message in chat.messages if message.role == "system"]) == 2
    assert any(isinstance(message, ToolMessage) for message in chat.messages)
    assert all(not isinstance(message, ToolMessage) for message in structured.messages)
    assert all(not getattr(message, "tool_calls", ()) for message in structured.messages)
    assert "secret-tool-data" not in "\n".join(
        message.content or "" for message in structured.messages
    )
    assert structured.tools == ()
    system_state = "\n".join(message.content for message in structured.messages[:2])
    assert '"handoff"' not in system_state
    assert "current_goal" not in system_state


def test_context_request_pack_and_source_snapshot_are_immutable_and_build_is_pure():
    session = Session(session_id="s")
    _seed_tool_turn(session)
    session.log.begin_turn(UserMessage(content="current"))
    builder = make_context_builder()
    before = session.log.snapshot()
    request = builder._request(session, "chat", ())

    first = builder.build(session)
    second = builder.build(session)

    assert first == second
    assert session.log.snapshot() == before
    with pytest.raises(ValidationError):
        request.request_char_limit = 1
    with pytest.raises(ValidationError):
        first.messages = ()


def test_multi_result_cycle_is_retained_atomically_while_compaction_is_requested():
    session = Session(session_id="s")
    session.log.begin_turn(UserMessage(content="old tool request"))
    calls = (_call("c1"), _call("c2"))
    _append_cycle(session, calls, ["x" * 1000, "y" * 1000])
    session.log.append_assistant(AssistantMessage(content="old final"))
    session.log.finish_turn(FinishReason.STOP)
    session.log.begin_turn(UserMessage(content="current"))
    source = session.log.snapshot()
    probe = make_context_builder()
    mandatory = (*probe._system_messages(session), UserMessage(content="current"))
    pack = make_context_builder(estimate_request_chars(mandatory, ())).build(session)

    results = [message for message in pack.messages if isinstance(message, ToolMessage)]
    assert [message.content for message in results] == ["x" * 1000, "y" * 1000]
    assert pack.compaction_required is True
    assert pack.cleared_cycle_count == 0
    assert session.log.snapshot() == source
    assert [record.message.content for record in source.records if hasattr(record, "message")][
        2:4
    ] == [
        "x" * 1000,
        "y" * 1000,
    ]


def test_over_budget_context_retains_oldest_whole_turn_for_compaction():
    session = Session(session_id="s")
    seed_user_turn(session, "old user" * 100, assistant="old answer" * 100)
    session.log.begin_turn(UserMessage(content="current"))
    probe = make_context_builder()
    mandatory = (*probe._system_messages(session), UserMessage(content="current"))
    limit = estimate_request_chars(mandatory, ())

    pack = make_context_builder(limit).build(session)

    assert [message.content for message in pack.messages if message.role != "system"] == [
        "old user" * 100,
        "old answer" * 100,
        "current",
    ]
    assert pack.compaction_required is True
    assert pack.dropped_record_count == 0
    assert pack.dropped_turn_count == 0
    assert pack.dropped_cycle_count == 0


def test_over_budget_context_retains_closed_cycles_for_compaction():
    session = Session(session_id="s")
    session.log.begin_turn(UserMessage(content="current"))
    _append_cycle(session, [_call("large", arguments="x" * 2000)], ["small"])
    _append_cycle(session, [_call("keep")], ["kept-result"])
    probe = make_context_builder(100_000)
    systems = probe._system_messages(session)
    limit = estimate_request_chars((*systems, UserMessage(content="current")), ())

    pack = make_context_builder(limit).build(session)

    assert [
        call.id for message in pack.messages for call in getattr(message, "tool_calls", ())
    ] == ["large", "keep"]
    assert pack.compaction_required is True
    assert pack.messages[2].content == "current"
    assert pack.dropped_record_count == 0
    assert pack.dropped_turn_count == 0
    assert pack.dropped_cycle_count == 0


def test_protected_context_overflow_rejects_uncompactable_current_input():
    session = Session(session_id="s")
    session.log.begin_turn(UserMessage(content="x" * 1000))
    with pytest.raises(ContextBudgetError, match="当前输入超过模型上下文限制") as exc:
        make_context_builder(10).build(session)
    assert exc.value.kind == "input"


def test_canonical_estimator_counts_tool_schema_and_rejects_wire_oversize():
    session = Session(session_id="s")
    session.log.begin_turn(UserMessage(content="short"))
    tool = ToolDefinition(
        function=ToolFunction(
            name="lookup_record",
            description="d" * 500,
            parameters={"type": "object", "properties": {"key": {"type": "string"}}},
        )
    )
    probe = make_context_builder()
    no_tools = (*probe._system_messages(session), UserMessage(content="short"))
    content_only_limit = estimate_request_chars(no_tools, ())

    builder = make_context_builder(content_only_limit)
    pack = builder.build(session)
    assert pack.compaction_required is False
    with pytest.raises(ContextBudgetError, match="当前输入超过模型上下文限制") as exc:
        builder.build(session, tools=(tool,))
    assert exc.value.kind == "input"


def test_inspector_context_contract_rejects_unsafe_source_metadata():
    assert PromptConstraintSource(path="AGENTS.md", scope=".", byte_count=12).scope == "."
    with pytest.raises(ValidationError):
        PromptConstraintSource(path="../AGENTS.md", scope="workspace", byte_count=12)
    with pytest.raises(ValidationError):
        PromptConstraintSource(path="C:/outside.txt", scope="workspace", byte_count=12)
    with pytest.raises(ValidationError):
        ContextRunLabel(
            agent_run_id="arun_context",
            label="api_key=abcd",
            task_title="当前任务",
            created_at="2026-09-11T00:00:00Z",
        )


def test_estimator_is_exact_compact_canonical_json_length():
    messages = (UserMessage(content="你好"),)
    expected = json.dumps(
        {"messages": [{"role": "user", "content": "你好"}]},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    assert estimate_request_chars(messages, ()) == len(expected)

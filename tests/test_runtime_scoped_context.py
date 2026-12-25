"""Scripted Provider assertions for M2 admission, scope refresh and actual tool effects."""

from __future__ import annotations

import asyncio
import json

import pytest

from fixtures.credentials import MemoryCredentialStore
from fixtures.repository_context import materialize
from fixtures.testing import ScriptedModelProvider
from morrow.adapters.local.filesystem import FileSystemAdapter
from morrow.application.learning.memory_run_projection import load_run_context_projection
from morrow.bootstrap import build_application, build_session_application
from morrow.core.context_manifest import (
    ContextManifest,
    ContextRevision,
    verify_context_request_chain,
)
from morrow.core.domain import sha256_digest
from morrow.core.execution import ToolExecutionDisposition
from morrow.core.models import AssistantMessage, FunctionToolCall, ModelRef, ToolMessage
from morrow.core.store import StorageError


def call(identifier, name, **arguments):
    return FunctionToolCall(id=identifier, name=name, arguments=json.dumps(arguments))


class CheckedProvider(ScriptedModelProvider):
    def __init__(self, responses, check=lambda *_: None):
        super().__init__(responses)
        self.check = check

    async def stream(self, model, messages, tools=(), generation=None):
        self.check(len(self.stream_calls), messages)
        async for event in super().stream(model, messages, tools, generation):
            yield event


def open_app(tmp_path, provider):
    root, outside = materialize(tmp_path)
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    identity = app.workspace_service.confirm(app.workspace_service.resolve(root))
    session_app = build_session_application(
        app, identity, provider=provider, model=ModelRef(provider_id="p", model_id="m")
    )
    return root, outside, app, identity, session_app


def system(messages):
    return "\n".join(message.content for message in messages if message.role == "system")


def requests(session_app, identity):
    journal = session_app.persistence.journal
    runs = journal.list_session_agent_runs(identity.workspace_id, session_app.session.session_id)
    return runs, journal.list_model_requests(identity.workspace_id, runs[-1].agent_run_id)


@pytest.mark.asyncio
async def test_explicit_gui_task_loads_rules_before_first_provider_request(tmp_path):
    provider = CheckedProvider(["done"])
    _, _, _, identity, session_app = open_app(tmp_path, provider)
    try:
        result = await session_app.orchestrator.dispatch("Review `gui/src/Card/view.tsx`.")
        assert result.events[-1].payload["finish_reason"] == "stop"
        runs, rows = requests(session_app, identity)
        assert "Use pnpm" in system(provider.stream_calls[0])
        assert "Use Python 3.12" not in system(provider.stream_calls[0])
        row = rows[0]
        assert row.context_manifest.revision.number == 1
        assert row.context_manifest.model_request_id == row.model_request_id
        assert row.context_manifest.revision.coverage == "complete"
        assert [ref.path for ref in row.prompt_evidence.project_instruction_sources] == [
            "AGENTS.md",
            "gui/AGENTS.md",
            "gui/src/Card/AGENTS.md",
        ]
        assert (
            row.prompt_evidence.project_instruction_sources
            == runs[-1].snapshot.project_instruction_sources
        )
    finally:
        session_app.persistence.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["modify", "delete", "add_override"])
async def test_active_rule_change_before_write_refreshes_request_and_preserves_old_hash(
    tmp_path, change
):
    target = "gui/src/Card/new.ts"
    provider = CheckedProvider(
        [
            AssistantMessage(tool_calls=(call("old", "write", path=target, content="new\n"),)),
            AssistantMessage(tool_calls=(call("new", "write", path=target, content="new\n"),)),
            "done",
        ]
    )
    root, _, _, identity, app = open_app(tmp_path, provider)
    original_hash = sha256_digest((root / "gui/AGENTS.md").read_bytes())

    def check(index, messages):
        if index == 0:
            assert "Use pnpm" in system(messages)
            if change == "modify":
                (root / "gui/AGENTS.md").write_text("updated frontend rules\n")
            elif change == "delete":
                (root / "gui/AGENTS.md").unlink()
            else:
                (root / "gui/AGENTS.override.md").write_text("new override\n")
        if index == 1:
            assert not (root / target).exists()
            assert any(
                isinstance(message, ToolMessage) and "context_refresh_required" in message.content
                for message in messages
            )
            assert "Use pnpm" not in system(messages)

    provider.check = check
    try:
        result = await app.orchestrator.dispatch("Update `gui/src/Card/new.ts`.")
        assert result.events[-1].payload["finish_reason"] == "stop"
        runs, rows = requests(app, identity)
        before = next(
            ref
            for ref in rows[0].prompt_evidence.project_instruction_sources
            if ref.path == "gui/AGENTS.md"
        )
        assert before.content_sha256 == original_hash
        assert (
            runs[-1].snapshot.project_instruction_selection_digest
            == rows[0].prompt_evidence.project_instruction_selection_digest
        )
        assert rows[1].context_manifest.revision.number == 2
        assert (
            rows[1].context_manifest.revision.previous_digest
            == rows[0].context_manifest.revision.digest
        )
        verify_context_request_chain(runs[-1].snapshot, rows)
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_rule_changed_after_batch_preflight_is_checked_at_handler_entry(
    tmp_path, monkeypatch
):
    target = "gui/src/Card/new.ts"
    provider = CheckedProvider(
        [
            AssistantMessage(
                tool_calls=(
                    call("read", "read", path="gui/src/Card/view.tsx"),
                    call("write", "write", path=target, content="must not be written"),
                )
            ),
            "done",
        ]
    )
    root, _, _, identity, app = open_app(tmp_path, provider)
    read = FileSystemAdapter.read_bytes

    def change_during_read(adapter, path, *, max_bytes):
        data = read(adapter, path, max_bytes=max_bytes)
        if path == root / "gui/src/Card/view.tsx":
            (root / "gui/AGENTS.md").write_text("external update during batch\n")
        return data

    monkeypatch.setattr(FileSystemAdapter, "read_bytes", change_during_read)
    try:
        await app.orchestrator.dispatch("Review and update `gui/src/Card/new.ts`.")
        assert not (root / target).exists()
        runs, rows = requests(app, identity)
        writes = [
            execution
            for execution in app.persistence.journal.list_executions(
                identity.workspace_id, agent_run_id=runs[-1].agent_run_id
            )
            if execution.tool_name == "write"
        ]
        assert len(writes) == 1
        assert writes[0].disposition == ToolExecutionDisposition.DENIED
        assert writes[0].handler_completed_at is None
        assert rows[1].context_manifest.revision.number == 2
        assert "external update during batch" in system(provider.stream_calls[1])
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_find_names_do_not_activate_subtrees_but_grep_snippets_do(tmp_path):
    provider = CheckedProvider(
        [
            AssistantMessage(tool_calls=(call("find", "find", pattern="**/api.ts"),)),
            AssistantMessage(
                tool_calls=(
                    call(
                        "grep",
                        "grep",
                        pattern="calculate",
                        glob="gui/src/Card/api.ts",
                        literal=True,
                    ),
                )
            ),
            "done",
        ]
    )
    _, _, _, identity, app = open_app(tmp_path, provider)
    try:
        await app.orchestrator.dispatch("Locate the requested definition.")
        assert "Use pnpm" not in system(provider.stream_calls[1])
        assert "Use pnpm" in system(provider.stream_calls[2])
        assert "Use Python 3.12" not in system(provider.stream_calls[2])
        _, rows = requests(app, identity)
        assert any(
            target.path == "gui/src/Card/api.ts" and target.origin == "snippet"
            for target in rows[2].context_manifest.revision.targets
        )
        assert not any(
            target.path.startswith("src/") for target in rows[2].context_manifest.revision.targets
        )
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_cancel_after_refresh_does_not_replay_the_old_write(tmp_path):
    target = "gui/src/Card/new.ts"
    provider = CheckedProvider(
        [AssistantMessage(tool_calls=(call("old", "write", path=target, content="never"),)), "done"]
    )
    root, _, _, identity, app = open_app(tmp_path, provider)

    def check(index, messages):
        if index == 1:
            raise asyncio.CancelledError

    provider.check = check
    try:
        await app.orchestrator.dispatch("Make the requested change.")
        assert not (root / target).exists()
        runs, _ = requests(app, identity)
        (write,) = app.persistence.journal.list_executions(
            identity.workspace_id, agent_run_id=runs[-1].agent_run_id
        )
        assert write.disposition == ToolExecutionDisposition.DENIED
        assert write.handler_completed_at is None
        app.session.log.snapshot().public_turns(require_closed=True)
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_request_manifest_is_metadata_only_and_lineage_forgery_is_rejected(tmp_path):
    provider = CheckedProvider(["done"])
    _, _, _, identity, app = open_app(tmp_path, provider)
    try:
        await app.orchestrator.dispatch("Review `gui/src/Card/view.tsx`.")
        runs, rows = requests(app, identity)
        original = rows[0]
        wire = original.context_manifest.model_dump_json()
        assert "Use pnpm" not in wire and "Respect user changes" not in wire
        assert all(
            "content_sha256" not in source.model_dump()
            for source in original.context_manifest.sources
            if source.kind == "project_instruction"
        )
        assert "project_instruction_sources" not in wire
        assert ContextManifest.model_validate_json(wire) == original.context_manifest
        revision = original.context_manifest.revision
        bad = ContextRevision.create(
            **{
                **revision.model_dump(mode="python", exclude={"digest"}),
                "number": 3,
                "previous_digest": "a" * 64,
            }
        )
        forged = original.context_manifest.model_copy(
            update={"revision": bad, "model_request_id": None}
        )
        with pytest.raises(StorageError, match="lineage"):
            app.persistence.admit_model_request(
                agent_run_id=runs[-1].agent_run_id,
                attempt_ordinal=len(rows) + 1,
                estimated_request_chars=original.estimated_request_chars,
                request_char_budget=original.request_char_budget,
                prompt_evidence=original.prompt_evidence,
                context_manifest=forged,
            )
        assert len(
            app.persistence.journal.list_model_requests(
                identity.workspace_id, runs[-1].agent_run_id
            )
        ) == len(rows)
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_restore_uses_latest_dynamic_scopes_and_new_refs_without_mutating_snapshot(tmp_path):
    provider = CheckedProvider(
        [AssistantMessage(tool_calls=(call("read", "read", path="gui/src/Card/view.tsx"),)), "done"]
    )
    root, _, application, identity, app = open_app(tmp_path, provider)
    try:
        await app.orchestrator.dispatch("Inspect the implementation.")
        runs, rows = requests(app, identity)
        snapshot_before = runs[-1].snapshot.model_dump_json()
        last = rows[-1].context_manifest
        old_wire = rows[-1].model_dump_json()
        (root / "gui/AGENTS.md").write_text("current rules after restart\n")
        restored = load_run_context_projection(
            app.persistence.journal,
            identity.workspace_id,
            runs[-1].agent_run_id,
            prompt_assembler=app.context_builder.prompt_assembler,
        )
        app.context_builder.prompt_assembler.verify_projection(restored.prompt_projection)
        assert "current rules after restart" in "\n".join(
            source.text for source in restored.prompt_projection.project_instructions
        )
        assert restored.context_manifest == last
        assert restored.snapshot.model_dump_json() == snapshot_before
        assert (
            app.persistence.journal.get_model_request(
                identity.workspace_id, rows[-1].model_request_id
            ).model_dump_json()
            == old_wire
        )
        app.session.run_context_projection = restored
        app.session.project_context = None
        app.context_builder.refresh_project_context(app.session, runs[-1].agent_run_id)
        new = app.session.project_context.revision
        assert new.number == last.revision.number + 1
        assert new.previous_digest == last.revision.digest
        assert new.reason == "resume"
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_unavailable_rules_prevent_writes_and_repetition_terminates(tmp_path):
    target = "gui/src/Card/new.ts"
    provider = CheckedProvider(
        [
            AssistantMessage(
                tool_calls=(call(f"write{index}", "write", path=target, content="never"),)
            )
            for index in range(5)
        ]
    )
    root, _, _, identity, app = open_app(tmp_path, provider)
    (root / "gui/AGENTS.md").write_bytes(b"\xff")
    (root / "gui/CLAUDE.md").unlink()
    try:
        with pytest.warns(RuntimeWarning):
            result = await app.orchestrator.dispatch("Update `gui/src/Card/new.ts`.")
        assert result.events[-1].payload["finish_reason"] == "error"
        assert len(provider.stream_calls) == 3
        assert not (root / target).exists()
        runs, rows = requests(app, identity)
        executions = app.persistence.journal.list_executions(
            identity.workspace_id, agent_run_id=runs[-1].agent_run_id
        )
        assert all(
            item.handler_completed_at is None
            and item.disposition == ToolExecutionDisposition.DENIED
            for item in executions
        )
        assert all(row.context_manifest.revision.coverage == "partial" for row in rows)
        tool_messages = [
            message
            for message in app.session.log.snapshot().messages()
            if isinstance(message, ToolMessage)
        ]
        assert all(
            json.loads(message.content)["error"]["executed"] is False for message in tool_messages
        )
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_scopes_reset_for_a_new_run_in_the_same_session(tmp_path):
    provider = CheckedProvider(["done", "done"])
    _, _, _, identity, app = open_app(tmp_path, provider)
    try:
        await app.orchestrator.dispatch("Review `gui/src/Card/view.tsx`.")
        assert "Use pnpm" in system(provider.stream_calls[0])
        await app.orchestrator.dispatch("Describe the project.")
        assert "Use pnpm" not in system(provider.stream_calls[1])
        runs = app.persistence.journal.list_session_agent_runs(
            identity.workspace_id, app.session.session_id
        )
        assert len(runs) == 2
        rows = [
            app.persistence.journal.list_model_requests(identity.workspace_id, run.agent_run_id)[0]
            for run in runs
        ]
        assert all(row.context_manifest.revision.number == 1 for row in rows)
        assert rows[0].context_manifest.agent_run_id != rows[1].context_manifest.agent_run_id
    finally:
        app.persistence.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "spelling", ["gui/src/Card/view.tsx", "./gui/src/Card/view.tsx", "absolute"]
)
async def test_explicit_user_paths_are_validated_and_normalized_before_initial_admission(
    tmp_path, spelling
):
    provider = CheckedProvider(["done"])
    root, _, _, identity, app = open_app(tmp_path, provider)
    path = str(root / "gui/src/Card/view.tsx") if spelling == "absolute" else spelling
    try:
        await app.orchestrator.dispatch(f"Review `{path}`.")
        _, rows = requests(app, identity)
        assert "Use pnpm" in system(provider.stream_calls[0])
        assert "gui/src/Card/view.tsx" in {
            target.path for target in rows[0].context_manifest.revision.targets
        }
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_same_batch_read_write_is_closed_without_old_write_and_new_proposal_executes(
    tmp_path,
):
    target = "gui/src/Card/new.ts"
    provider = CheckedProvider(
        [
            AssistantMessage(
                tool_calls=(
                    call("read1", "read", path="gui/src/Card/view.tsx"),
                    call("write1", "write", path=target, content="export const value = 1;\n"),
                )
            ),
            AssistantMessage(
                tool_calls=(
                    call("write2", "write", path=target, content="export const value = 2;\n"),
                )
            ),
            "done",
        ]
    )
    root, _, _, identity, session_app = open_app(tmp_path, provider)

    def check(index, messages):
        if index == 0:
            assert "Use pnpm" not in system(messages)
        elif index == 1:
            assert not (root / target).exists()
            assert "Use pnpm" in system(messages)
            outcomes = {
                message.tool_call_id: json.loads(message.content)
                for message in messages
                if isinstance(message, ToolMessage)
            }
            assert outcomes["read1"]["ok"] is True
            assert outcomes["write1"]["error"]["code"] == "context_refresh_required"
        else:
            assert (root / target).read_text() == "export const value = 2;\n"

    provider.check = check
    try:
        result = await session_app.orchestrator.dispatch("Make the requested small change.")
        assert result.events[-1].payload["finish_reason"] == "stop"
        runs, rows = requests(session_app, identity)
        assert [ref.path for ref in runs[-1].snapshot.project_instruction_sources] == ["AGENTS.md"]
        assert rows[0].context_manifest.revision.number == 1
        assert rows[1].context_manifest.revision.number == 2
        assert (
            rows[1].context_manifest.revision.previous_digest
            == rows[0].context_manifest.revision.digest
        )
        assert (
            rows[0].prompt_evidence.project_instruction_sources
            != rows[1].prompt_evidence.project_instruction_sources
        )
        executions = session_app.persistence.journal.list_executions(
            identity.workspace_id, agent_run_id=runs[-1].agent_run_id
        )
        writes = [execution for execution in executions if execution.tool_name == "write"]
        denied = next(
            item for item in writes if item.disposition == ToolExecutionDisposition.DENIED
        )
        succeeded = next(
            item for item in writes if item.disposition == ToolExecutionDisposition.SUCCEEDED
        )
        assert denied.handler_completed_at is None
        assert succeeded.handler_completed_at is not None
        session_app.session.log.snapshot().public_turns(require_closed=True)
    finally:
        session_app.persistence.close()


@pytest.mark.asyncio
async def test_json_keys_and_quoted_prose_do_not_expand_scope(tmp_path):
    provider = CheckedProvider(["done"])
    _, _, _, _, app = open_app(tmp_path, provider)
    try:
        text = json.dumps({f"ordinary_field_{i}": f"ordinary value {i}" for i in range(160)})
        await app.orchestrator.dispatch("Explain this JSON: " + text)
        assert len(provider.stream_calls) == 1
        assert [t.path for t in app.session.project_context.revision.targets] == ["."]
    finally:
        app.persistence.close()


def test_prose_path_filter_preserves_real_paths_and_budget(tmp_path):
    from morrow.application.project_instructions import (
        ProjectInstructionResolver,
    )
    from morrow.application.project_scope import explicit_targets

    (tmp_path / "Makefile").touch()
    resolver = ProjectInstructionResolver(tmp_path)
    text = '"Makefile" `new file.py` \'gui/new file.ts\' "ordinary words" "../../outside.py"'
    assert [t.path for t in explicit_targets(resolver, text)] == [
        "Makefile",
        "gui/new file.ts",
        "new file.py",
    ]
    assert explicit_targets(resolver, " ".join(f'"file{i}.py"' for i in range(129))) == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("container", ["json", "fenced", "prose"])
async def test_path_shaped_data_does_not_block_initial_or_followup_input(tmp_path, container):
    from datetime import date, timedelta

    dates = [(date(2026, 1, 1) + timedelta(days=i)).strftime("%Y/%m/%d") for i in range(130)]
    data = {f"field_{i}": value for i, value in enumerate(dates)}
    if container == "json":
        # Include file-looking strings as data too, not just numeric dates.
        data.update({f"source_{i}": f"examples/file{i}.py" for i in range(130)})
        text = json.dumps(data)
    elif container == "fenced":
        text = "```log\n" + "\n".join(f"examples/file{i}.py" for i in range(130)) + "\n```"
    else:
        text = "\n".join(dates + [f"orders/{i}" for i in range(130)] + ["application/json"])
    provider = CheckedProvider(["explained"])
    _, _, _, identity, app = open_app(tmp_path, provider)
    try:
        await app.orchestrator.dispatch("Explain this data without editing files: " + text)
        assert len(provider.stream_calls) == 1
        assert [t.path for t in app.session.project_context.revision.targets] == ["."]
        runs, _ = requests(app, identity)
        app.context_builder.refresh_project_context(
            app.session, runs[-1].agent_run_id, extra_input=text
        )
        assert not app.session.project_context.scope_error
        assert [t.path for t in app.session.project_context.revision.targets] == ["."]
        provider.responses = ["followup"]
        await app.orchestrator.dispatch("Explain this additional data: " + text)
        assert len(provider.stream_calls) == 2
        assert [t.path for t in app.session.project_context.revision.targets] == ["."]
    finally:
        app.persistence.close()


def test_data_literals_preserve_explicit_paths_around_them(tmp_path):
    from morrow.application.project_instructions import ProjectInstructionResolver
    from morrow.application.project_scope import explicit_targets

    (tmp_path / "Makefile").touch()
    text = """Update `gui/new file.ts`, "Makefile", and `src/[id]/page.tsx`.
Data: {"path": "unrelated/a.py", "nested": ["unrelated/b.py", {"x": "]"}]}
~~~python
filename = "unrelated/c.py"
~~~
Also create `src/NOTICE` and ./config/NOTICE.
"""
    assert [t.path for t in explicit_targets(ProjectInstructionResolver(tmp_path), text)] == [
        "Makefile",
        "config/NOTICE",
        "gui/new file.ts",
        "src/NOTICE",
        "src/[id]/page.tsx",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["请解释这个JSON", "Explain JSON: ", "请解释："])
@pytest.mark.parametrize("spacing", [0, 40, 1024])
async def test_json_format_never_promotes_quoted_paths_to_scope(tmp_path, prefix, spacing):
    body = json.dumps(
        {
            "files": [f"sample/file{i}.py" for i in range(130)],
            "nested": {"escaped": '"} path/also.py \\ ["'},
        }
    )
    text = prefix + body[:1] + " " * spacing + body[1:]
    provider = CheckedProvider(["explained"])
    _, _, _, identity, app = open_app(tmp_path, provider)
    try:
        await app.orchestrator.dispatch(text)
        assert len(provider.stream_calls) == 1
        assert [target.path for target in app.session.project_context.revision.targets] == ["."]
        runs, _ = requests(app, identity)
        app.context_builder.refresh_project_context(
            app.session, runs[-1].agent_run_id, extra_input=text
        )
        assert not app.session.project_context.scope_error
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_many_prose_paths_do_not_refuse_chat_or_followup(tmp_path):
    provider = CheckedProvider(["explained"])
    _, _, _, identity, app = open_app(tmp_path, provider)
    try:
        paths = " ".join(f"file{i}.py" for i in range(130))
        await app.orchestrator.dispatch("Explain these names: " + paths)
        assert len(provider.stream_calls) == 1
        assert [target.path for target in app.session.project_context.revision.targets] == ["."]
        runs, _ = requests(app, identity)
        # An exactly bounded hint set may rotate out the old root hint.
        app.context_builder.refresh_project_context(
            app.session,
            runs[-1].agent_run_id,
            extra_input=" ".join(f"file{i}.py" for i in range(128)),
        )
        assert not app.session.project_context.scope_error
        assert len(app.session.project_context.revision.targets) == 128
        provider.responses = ["followup"]
        await app.orchestrator.dispatch("More names: " + paths)
        assert len(provider.stream_calls) == 2
    finally:
        app.persistence.close()


def test_structured_mask_preserves_markdown_and_dynamic_routes(tmp_path):
    from morrow.application.project_instructions import ProjectInstructionResolver
    from morrow.application.project_scope import explicit_targets

    text = "请解释JSON" + '{   "paths": ["data/hidden.py", {"escaped": "\\"} data/more.py"}]}'
    text += " and [source](src/real.py), `src/[123]/page.tsx`, `[[...slug]]/page.tsx`, `src/[id]/page.tsx`."
    assert [
        target.path for target in explicit_targets(ProjectInstructionResolver(tmp_path), text)
    ] == [
        "[[...slug]]/page.tsx",
        "src/[123]/page.tsx",
        "src/[id]/page.tsx",
        "src/real.py",
    ]


@pytest.mark.parametrize(
    "text,expected",
    [
        ("请查看 ```src/app.py``` 中的实现\n再看 src/later.py", ["src/app.py", "src/later.py"]),
        ("```src/app.py``` and src/later.py", ["src/app.py", "src/later.py"]),
        ("第 [1 条参见 src/foo.py\n\n下一段处理 src/later.py", ["src/foo.py", "src/later.py"]),
        ('Data: {"path": "src/data.py"\n\nNext src/later.py', ["src/data.py", "src/later.py"]),
        ('Data: [1, "src/data.py"]\nNext src/later.py', ["src/later.py"]),
        ('```python\n"src/data.py"\n```\nNext src/later.py', ["src/later.py"]),
    ],
)
def test_path_mask_does_not_treat_inline_fences_or_prose_brackets_as_whole_tail(
    tmp_path, text, expected
):
    from morrow.application.project_instructions import ProjectInstructionResolver
    from morrow.application.project_scope import explicit_targets

    assert [
        t.path for t in explicit_targets(ProjectInstructionResolver(tmp_path), text)
    ] == expected


@pytest.mark.asyncio
async def test_exploration_rotates_active_scope_and_reactivates_write_rules(tmp_path):
    provider = CheckedProvider(
        [
            AssistantMessage(
                tool_calls=(
                    call(f"query_{i}", "code_symbols", query="probe", path=f"part_{i}", limit=100),
                )
            )
            for i in range(10)
        ]
        + ["explored"]
    )
    root, _, application, identity, app = open_app(tmp_path, provider)
    for i in range(10):
        (root / f"part_{i}").mkdir()
        for j in range(30):
            (root / f"part_{i}/f{j}.py").write_text(f"def probe_{j}(): pass\n")
    try:
        result = await app.orchestrator.dispatch("Explore using code tools.")
        assert result.events[-1].payload["finish_reason"] == "stop"
        assert len(provider.stream_calls) == 11
        assert len(app.session.project_context.revision.targets) <= 128
        assert not app.session.project_context.scope_error
        assert not any(
            t.path == "part_0/f0.py" for t in app.session.project_context.revision.targets
        )

        sid = app.session.session_id
        app.persistence.close()
        app = build_session_application(
            application,
            identity,
            resume_session_id=sid,
            provider=provider,
            model=ModelRef(provider_id="p", model_id="m"),
        )
        (root / "part_0/AGENTS.md").write_text("Fresh explicit task rule.\n")
        provider.responses = ["followup"]
        result = await app.orchestrator.dispatch("Explain `part_0/f0.py` briefly.")
        assert "Fresh explicit task rule" in system(provider.stream_calls[-1])
        assert len(app.session.project_context.revision.targets) <= 128
        assert result.events[-1].payload["finish_reason"] == "stop"
        assert len(provider.stream_calls) == 12

        (root / "part_0/AGENTS.md").write_text("Retired directory rule must be refreshed.\n")
        provider.responses = [
            AssistantMessage(
                tool_calls=(call("cold", "write", path="part_0/f0.py", content="new"),)
            ),
            AssistantMessage(
                tool_calls=(call("retry", "write", path="part_0/f0.py", content="new"),)
            ),
            "written",
        ]
        provider._index = 0
        result = await app.orchestrator.dispatch("Make the edit using the tool.")
        assert result.events[-1].payload["finish_reason"] == "stop"
        runs, rows = requests(app, identity)
        executions = app.persistence.journal.list_executions(
            identity.workspace_id, agent_run_id=runs[-1].agent_run_id
        )
        assert not executions[0].handler_completed_at
        assert any(
            isinstance(message, ToolMessage) and "context_refresh_required" in message.content
            for message in provider.stream_calls[-2]
        )
        assert executions[1].disposition is ToolExecutionDisposition.SUCCEEDED
        assert "Retired directory rule" in system(provider.stream_calls[-2])
        assert (root / "part_0/f0.py").read_text() == "new"
        verify_context_request_chain(runs[-1].snapshot, rows)
    finally:
        app.persistence.close()

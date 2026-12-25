"""Actual request source evidence, historical boundaries and read-only entry points."""

from __future__ import annotations

import json

import pytest

from morrow.application.context_provenance import ContextProvenanceQueries
from morrow.application.learning.memory_run_projection import load_run_context_projection
from morrow.core.compaction import CompactionSummary
from morrow.core.context_manifest import ContextManifest
from morrow.core.domain import canonical_json_bytes, sha256_digest
from morrow.core.models import AssistantMessage, UserMessage
from morrow.runtime.durable_log import restore_conversation_log
from morrow.runtime.session import Session
from test_runtime_scoped_context import CheckedProvider, call, open_app, requests


def sources(request, kind):
    return [source for source in request.context_manifest.sources if source.kind == kind]


@pytest.mark.asyncio
async def test_actual_read_ranges_grep_excerpts_and_changed_disk_are_distinct(tmp_path):
    provider = CheckedProvider(
        [
            AssistantMessage(
                tool_calls=(call("read", "read", path="gui/src/Card/api.ts", offset=2, limit=1),)
            ),
            AssistantMessage(
                tool_calls=(
                    call(
                        "grep",
                        "grep",
                        pattern="calculate",
                        glob="src/engine/service.py",
                        literal=True,
                    ),
                )
            ),
            "done",
        ]
    )
    root, _, _, identity, app = open_app(tmp_path, provider)
    try:
        await app.orchestrator.dispatch("Locate the implementation.")
        runs, rows = requests(app, identity)
        assert all(row.context_manifest.schema_version == 2 for row in rows)
        assert not sources(rows[0], "file_read")
        (read,) = sources(rows[1], "file_read")
        assert (read.path, read.start_line, read.end_line) == ("gui/src/Card/api.ts", 2, 2)
        assert read.extent == "line_range"
        assert read.content_sha256 == sha256_digest((root / read.path).read_bytes())
        assert read.hash_domain == "raw_file"
        (grep,) = sources(rows[2], "grep_snippet")
        actual = next(
            json.loads(message.content)["result"]
            for message in provider.stream_calls[2]
            if message.role == "tool" and "matches" in message.content
        )
        assert grep.content_sha256 == sha256_digest(canonical_json_bytes(actual["matches"][0]))
        assert grep.hash_domain == "excerpt" and grep.extent == "line_prefix"
        assert any(
            source.state == "omitted" for source in sources(rows[2], "instruction_candidate")
        )
        wire = rows[2].model_dump_json()
        assert "return value" not in wire and "Use pnpm" not in wire
        query = ContextProvenanceQueries(root)
        view = query.inspect(rows[2])
        files = next(group["sources"] for group in view["groups"] if group["key"] == "files")
        assert (
            next(source for source in files if source["kind"] == "file_read")["current_status"]
            == "matches"
        )
        assert (
            next(source for source in files if source["kind"] == "grep_snippet")["current_status"]
            == "not_recorded"
        )
        (root / read.path).write_text("changed after the request\n")
        changed = query.inspect(rows[2])
        historical = next(
            source
            for group in changed["groups"]
            for source in group["sources"]
            if source["kind"] == "file_read"
        )
        assert historical["state"] == "included" and historical["current_status"] == "stale"
        assert historical["body_status"] == "historical_body_unavailable"
        assert (
            app.persistence.journal.get_model_request(
                identity.workspace_id, rows[2].model_request_id
            ).model_dump_json()
            == wire
        )
        app.persistence.journal.verify_context_history(identity.workspace_id, runs[-1].agent_run_id)
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_reject_old_manifest_and_do_not_reconstruct_missing_requests(tmp_path):
    provider = CheckedProvider(["done"])
    root, _, _, identity, app = open_app(tmp_path, provider)
    try:
        await app.orchestrator.dispatch("Review `gui/src/Card/view.tsx`.")
        _, rows = requests(app, identity)
        original = rows[0]
        with pytest.raises(ValueError):
            ContextManifest.model_validate(
                {**original.context_manifest.model_dump(), "schema_version": 1}
            )
        query = ContextProvenanceQueries(root)
        missing = query.inspect(original.model_copy(update={"context_manifest": None}))
        assert missing["status"] == "not_recorded" and missing["groups"] == []
        assert query.explain(("gui/src/Card/view.tsx",))["status"] == "preview"
        assert len(requests(app, identity)[1]) == 1
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_compaction_and_recovered_redaction_never_claim_file_original_inclusion(tmp_path):
    provider = CheckedProvider(
        [AssistantMessage(tool_calls=(call("read", "read", path="gui/src/Card/view.tsx"),)), "done"]
    )
    _, _, _, identity, app = open_app(tmp_path, provider)
    try:
        await app.orchestrator.dispatch("Inspect the implementation.")
        runs, _ = requests(app, identity)
        checkpoint = app.checkpoints.create(app.session.session_id, retain_recent_turns=0)
        app.session.context_checkpoint = checkpoint
        app.session.compaction_boundary_sequence = (
            app.session.log.snapshot().public_turns()[0].terminal.sequence + 1
        )
        app.session.compaction_summary = CompactionSummary(
            goal="continue", files_read=("gui/src/Card/view.tsx",)
        )
        app.session.log.begin_turn(UserMessage(content="Continue."))
        pack = app.context_builder.build(app.session)
        manifest = app.context_builder.project_context_manifest(
            app.session, list(pack.messages), pack
        )
        (file,) = [source for source in manifest.sources if source.kind == "file_read"]
        assert file.state == "summarized" and file.reason == "summary_reference_only_unverified"
        assert any(
            source.kind == "compaction_summary" and source.state == "included"
            for source in manifest.sources
        )
        assert any(
            source.kind == "checkpoint"
            and source.source_id == checkpoint.checkpoint_id
            and source.state == "included"
            for source in manifest.sources
        )
        assert not any(message.role == "tool" for message in pack.messages)
        projection = load_run_context_projection(
            app.persistence.journal,
            identity.workspace_id,
            runs[-1].agent_run_id,
            prompt_assembler=app.context_builder.prompt_assembler,
        )
        recovered = Session(
            session_id=app.session.session_id,
            run_context_projection=projection,
            log=restore_conversation_log(
                app.persistence.journal, identity.workspace_id, app.session.session_id
            ),
        )
        recovered.log.begin_turn(UserMessage(content="Continue."))
        app.context_builder.refresh_project_context(recovered, runs[-1].agent_run_id)
        pack = app.context_builder.build(recovered)
        restored_manifest = app.context_builder.project_context_manifest(
            recovered, list(pack.messages), pack
        )
        assert all(
            source.state == "unavailable"
            for source in restored_manifest.sources
            if source.kind == "file_read"
        )
        assert any(
            source.kind == "tool_output" and source.state == "unavailable"
            for source in restored_manifest.sources
        )
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_many_grep_sources_omit_bounded_metadata_with_a_count(tmp_path):
    provider = CheckedProvider(
        [
            AssistantMessage(
                tool_calls=(
                    call(
                        "grep",
                        "grep",
                        pattern="CONTEXT_TEST_MARKER",
                        glob="samples/*.py",
                        literal=True,
                    ),
                )
            ),
            "done",
        ]
    )
    root, _, _, identity, app = open_app(tmp_path, provider)
    folder = root / "samples"
    folder.mkdir()
    for index in range(50):
        (folder / f"file_{index:02d}.py").write_text("CONTEXT_TEST_MARKER = True\n")
    try:
        await app.orchestrator.dispatch("Locate the requested declarations.")
        _, rows = requests(app, identity)
        metadata = app.session.tool_context_records[-1]
        assert metadata.omitted_count > 0
        assert rows[-1].context_manifest.omitted_count >= metadata.omitted_count
        assert len(rows[-1].context_manifest.sources) <= 256
        assert len(rows[-1].context_manifest.model_dump_json().encode()) <= 64 * 1024
        assert sources(rows[-1], "grep_snippet")
        assert all(source.state == "included" for source in sources(rows[-1], "grep_snippet"))
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_api_request_selection_ownership_and_cli_parity(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from morrow.interfaces import cli
    from test_stage8_chat_submission import drain, new_session
    from test_stage8_core_api import ServerFixture

    fixture = ServerFixture(
        tmp_path,
        scripts=[
            [AssistantMessage(tool_calls=(call("read", "read", path="gui/view.py"),)), ["done"]]
        ],
    )
    folder = fixture.workspace_dir / "gui"
    folder.mkdir()
    (folder / "AGENTS.md").write_text("frontend guidance\n")
    (folder / "view.py").write_text("first\nsecond\n")
    fixture.bank.on_create = lambda _: setattr(
        fixture.bank.providers[-1],
        "responses",
        [
            AssistantMessage(tool_calls=(call("read", "read", path="gui/view.py"),)),
            "done",
        ],
    )
    try:
        sid, path = await new_session(fixture)
        await fixture.client.post(
            path + "/interactions",
            {"client_message_id": "context-source-test", "text": "Inspect the implementation."},
        )
        await drain(fixture, sid)
        latest = (await fixture.client.get(f"/v1/management/context?session_id={sid}")).json()
        assert latest["request_inspection"]["status"] == "recorded"
        assert len(latest["available_requests"]) == 2
        request_id = latest["available_requests"][0]["model_request_id"]
        selected = await fixture.client.get(
            f"/v1/management/context?session_id={sid}&model_request_id={request_id}"
        )
        assert selected.status == 200
        assert selected.json()["request_inspection"]["model_request_id"] == request_id
        assert not next(
            group["sources"]
            for group in selected.json()["request_inspection"]["groups"]
            if group["key"] == "files"
        )
        other_sid, _ = await new_session(fixture, key="cmd_other_session")
        foreign = await fixture.client.get(
            f"/v1/management/context?session_id={other_sid}&model_request_id={request_id}"
        )
        assert foreign.status == 404
        run_id = latest["agent_run_id"]
        service = fixture.host.context.context_management

        class Borrowed:
            def close(self):
                pass

        monkeypatch.setattr(
            cli, "_state_services", lambda **_: (fixture.app, Borrowed(), service.api, None, None)
        )
        result = await fixture.on_core(
            lambda: CliRunner().invoke(
                cli.app,
                ["context", "inspect", "--session", sid, "--run", run_id, "--request", request_id],
            )
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == selected.json()
        preview = (
            await fixture.client.get("/v1/management/context-explain?path=gui/view.py")
        ).json()
        explained = CliRunner().invoke(
            cli.app,
            ["context", "explain", "--dir", str(fixture.workspace_dir), "--path", "gui/view.py"],
        )
        assert explained.exit_code == 0, explained.output
        assert json.loads(explained.stdout) == preview
        after = (await fixture.client.get(f"/v1/management/context?session_id={sid}")).json()
        assert after["available_requests"] == latest["available_requests"]
    finally:
        fixture.close()


@pytest.mark.asyncio
async def test_artifact_byte_range_matches_actual_provider_content(tmp_path):
    from morrow.core.artifacts import ArtifactKind

    provider = CheckedProvider(["placeholder"])
    _, _, _, identity, app = open_app(tmp_path, provider)
    payload = b"artifact-context-test-contents"
    published = []

    def prepare(index, _messages):
        if index == 0:
            artifact = app.artifacts.publish_bytes(
                payload,
                kind=ArtifactKind.COMMAND_OUTPUT,
                session_id=app.session.session_id,
                task_run_id=app.persistence.current_task_run_id,
            )
            published.append(artifact)
            provider.responses = [
                AssistantMessage(
                    tool_calls=(
                        call(
                            "artifact",
                            "read_artifact",
                            artifact_id=artifact.artifact_id,
                            start_byte=2,
                            max_bytes=8,
                        ),
                    )
                ),
                "done",
            ]

    provider.check = prepare
    try:
        await app.orchestrator.dispatch("Read the attached result.")
        _, rows = requests(app, identity)
        (source,) = sources(rows[-1], "artifact")
        assert source.source_id == published[0].artifact_id
        assert source.content_sha256 == sha256_digest(payload)
        assert (source.start_byte, source.end_byte) == (2, 10)
        tool = next(
            json.loads(message.content)["result"]
            for message in provider.stream_calls[-1]
            if message.role == "tool"
        )
        assert tool["content"].encode() == payload[2:10]
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_frozen_skill_preferences_and_profile_survive_live_configuration_changes(tmp_path):
    from fixtures.credentials import MemoryCredentialStore
    from fixtures.repository_context import materialize
    from morrow.application.management import ManagementService
    from morrow.application.management_requests import PreferenceWriteRequest
    from morrow.bootstrap import build_application, build_session_application, build_skill_services
    from morrow.core.models import ModelRef
    from morrow.core.skills.bindings import SkillSelectionMode
    from test_skill_selection import _source

    root, _ = materialize(tmp_path)
    application = build_application(
        state_root=tmp_path / "state", credentials=MemoryCredentialStore()
    )
    identity = application.workspace_service.confirm(application.workspace_service.resolve(root))
    application.workspace_state_service.onboard(
        identity.workspace_id, display_name="Source Test", summary="frozen profile"
    )
    skills = build_skill_services(application, workspace_id=identity.workspace_id)
    installed = skills.lifecycle.install(
        _source(tmp_path), scope_id=identity.workspace_id, confirmed=True
    )
    skills.lifecycle.enable(
        "writer-skill", scope_id=identity.workspace_id, selection_mode=SkillSelectionMode.EXPLICIT
    )
    provider = CheckedProvider(
        [AssistantMessage(tool_calls=(call("read", "read", path="gui/src/Card/api.ts"),)), "done"]
    )
    app = build_session_application(
        application, identity, provider=provider, model=ModelRef(provider_id="p", model_id="m")
    )
    management = ManagementService(
        app.api, app.preference_service, app.commands.config_service, skills, workspace_root=root
    )

    def add_preference(command, revision, statement):
        management.execute(
            "preferences",
            PreferenceWriteRequest.model_validate(
                {
                    "command_id": command,
                    "arguments": {
                        "scope": "workspace",
                        "expected_revision": revision,
                        "operations": [{"operation": "add", "statement": statement}],
                    },
                }
            ),
        )

    add_preference("cmd_original", 0, "Keep the frozen source test preference.")

    def changed(index, _messages):
        if index == 0:
            add_preference("cmd_changed", 1, "This newer preference must wait for another run.")
            skills.lifecycle.disable("writer-skill", scope_id=identity.workspace_id)

    provider.check = changed
    try:
        result = await app.orchestrator.dispatch("@skill:writer-skill inspect the implementation.")
        assert result.events[-1].payload["finish_reason"] == "stop"
        runs, rows = requests(app, identity)
        assert len(rows) == 2
        for row, messages in zip(rows, provider.stream_calls, strict=True):
            (skill,) = sources(row, "skill")
            assert skill.version == installed.version_id
            frozen = app.persistence.journal.get_skill_context(
                identity.workspace_id, runs[-1].snapshot.skill_context_ids[0]
            )
            assert skill.content_sha256 == sha256_digest(frozen.content.encode())
            assert any(frozen.content in (message.content or "") for message in messages)
            assert len(sources(row, "preference")) == 1
            assert any("Keep the frozen" in (message.content or "") for message in messages)
            assert not any(
                "This newer preference" in (message.content or "") for message in messages
            )
            assert len(sources(row, "profile")) == 1
    finally:
        app.persistence.close()


def test_verified_frozen_knowledge_metadata_matches_rendered_provider_block(tmp_path):
    from fixtures.testing import FixedIdSource, make_run_policy
    from morrow.adapters.models.openai_compatible import estimate_request_chars
    from morrow.adapters.state.journal import SqliteOperationalJournal
    from morrow.adapters.state.operational import OperationalStore
    from morrow.application.context import ContextBuilder
    from morrow.application.learning.memory_run_projection import build_run_context_projection
    from morrow.application.learning.memory_selector import MemorySelector
    from morrow.application.prompt import DirectCodingPromptAssembler
    from morrow.core.domain import AgentRunSnapshot
    from morrow.core.memory_selection import MemoryQuery
    from morrow.core.models import ModelRef
    from test_stage5_memory_selection import NOW, _knowledge_subject

    root = tmp_path / "workspace"
    root.mkdir()
    assembler = DirectCodingPromptAssembler(root)
    fresh = assembler.prepare_for_task()
    with OperationalStore(tmp_path / "state").initialize() as handle:
        journal = SqliteOperationalJournal(handle)
        head, revision = _knowledge_subject(journal)
        selection = MemorySelector(id_source=FixedIdSource()).select(
            journal,
            MemoryQuery(
                workspace_id="ws_1",
                task_goal="Review persistence",
                explicit_semantic_keys=("architecture.persistence",),
            ),
            now=NOW,
        )
        journal.put_memory_selection("ws_1", selection)
        snapshot = AgentRunSnapshot(
            model=ModelRef(provider_id="p", model_id="m"),
            provider_id="p",
            run_policy_digest="a" * 64,
            tool_schema_digest="b" * 64,
            permission_profile_digest="c" * 64,
            runtime_instance_id="test",
            memory_selection_id=selection.selection_id,
            memory_selection_digest=selection.selection_digest,
            memory_snapshot_revision=selection.source_memory_revision,
            **{
                key.replace("profile_id", "prompt_profile_id")
                .replace("profile_version", "prompt_profile_version")
                .replace("profile_digest", "prompt_profile_digest"): value
                for key, value in fresh.evidence.model_dump().items()
            },
        )
        baseline = build_run_context_projection(
            journal, "ws_1", snapshot, prompt_assembler=assembler, prompt_projection=fresh
        )
        session = Session(session_id="ses_knowledge", run_context_projection=baseline)
        session.log.begin_turn(UserMessage(content="Review persistence."))
        builder = ContextBuilder(
            run_policy=make_run_policy(),
            estimate_request_chars=estimate_request_chars,
            prompt_assembler=assembler,
        )
        builder.refresh_project_context(session, "arun_knowledge")
        pack = builder.build(session)
        manifest = builder.project_context_manifest(session, list(pack.messages), pack)
        (source,) = [item for item in manifest.sources if item.kind == "knowledge"]
        message = next(
            item.content
            for item in pack.messages
            if item.role == "system" and "Project Knowledge" in item.content
        )
        actual = json.loads(message.split("\n", 1)[1])["records"][0]
        assert (
            source.source_id == head.knowledge_id
            and source.version == revision.knowledge_revision_id
        )
        assert source.content_sha256 == sha256_digest(canonical_json_bytes(actual))
        assert selection.selection_id in source.evidence_refs


@pytest.mark.parametrize("start_byte", [0, 6])
def test_utf8_byte_windows_do_not_claim_absolute_lines_or_full_file(tmp_path, start_byte):
    from morrow.application.tool_context_sources import read_sources
    from morrow.services.files import WorkspaceFileService, WorkspacePathResolver

    raw = b"\xef\xbb\xbf" + ("第一行\n第二行内容\n" * 20).encode()
    (tmp_path / "text.txt").write_bytes(raw)
    result = WorkspaceFileService(WorkspacePathResolver(tmp_path)).read_file(
        "text.txt", start_byte=start_byte, max_bytes=12
    )
    (source,) = read_sources(json.dumps({"ok": True, "result": result.model_dump(mode="json")}))
    assert source.content_sha256 == sha256_digest(raw)
    assert source.start_line is None and source.end_line is None
    assert source.extent == "line_prefix" and source.byte_domain == "decoded_utf8"
    assert (source.start_byte, source.end_byte) == (
        start_byte,
        start_byte + len(result.text.encode()),
    )
    assert raw[3:][source.start_byte : source.end_byte] == result.text.encode()


@pytest.mark.asyncio
async def test_repeated_success_hint_preserves_actual_read_sources(tmp_path):
    provider = CheckedProvider(
        [
            AssistantMessage(
                tool_calls=(call(f"read_{index}", "read", path="gui/src/Card/api.ts"),)
            )
            for index in range(3)
        ]
        + ["done"]
    )
    _, _, _, identity, app = open_app(tmp_path, provider)
    try:
        await app.orchestrator.dispatch("Inspect the implementation.")
        _, rows = requests(app, identity)
        tools = [json.loads(m.content) for m in provider.stream_calls[-1] if m.role == "tool"]
        assert "hint" in tools[-1]
        (source,) = sources(rows[-1], "file_read")
        assert source.state == "included" and len(source.evidence_refs) == 3
    finally:
        app.persistence.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason_length", [1, 512], ids=["entry_limit", "byte_limit"])
async def test_optional_manifest_limits_keep_mandatory_rule_refs(
    tmp_path, monkeypatch, reason_length
):
    from morrow.core.context_sources import ContextSource

    provider = CheckedProvider(["done"])
    _, _, _, identity, app = open_app(tmp_path, provider)
    try:
        await app.orchestrator.dispatch("Review `gui/src/Card/view.tsx`.")
        _, rows = requests(app, identity)
        candidates = tuple(
            ContextSource(
                kind="tool_output",
                source_id=f"candidate_{index}",
                state="included",
                reason="x" * reason_length,
            )
            for index in range(400)
        )
        monkeypatch.setattr(
            "morrow.application.request_provenance.request_sources", lambda *_: (candidates, 0)
        )
        pack = app.context_builder.build(app.session)
        manifest = app.context_builder.project_context_manifest(
            app.session, list(pack.messages), pack
        )
        assert sources(rows[0], "project_instruction") == [
            source for source in manifest.sources if source.kind == "project_instruction"
        ]
        kept = sum(source.kind == "tool_output" for source in manifest.sources)
        assert 0 < kept < 400 and manifest.omitted_count == 400 - kept
        assert len(manifest.sources) <= 256
        assert len(manifest.model_dump_json().encode()) <= 64 * 1024
        manifest.verify_evidence(rows[0].prompt_evidence)
    finally:
        app.persistence.close()


def test_current_hash_checks_are_bounded_normalized_and_workspace_confined(tmp_path, monkeypatch):
    from morrow.adapters.local.filesystem import FileSystemAdapter

    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("private outside workspace")
    (root / "escape.txt").symlink_to(outside)
    (root / "AGENTS.md").write_text("cafe\u0301\n")
    calls = []
    original = FileSystemAdapter.read_bytes

    def counted(self, path, *, max_bytes):
        calls.append(path)
        return original(self, path, max_bytes=max_bytes)

    monkeypatch.setattr(FileSystemAdapter, "read_bytes", counted)

    def value(path, digest, domain="raw_file"):
        return dict(
            kind="file_read",
            source_id=path,
            path=path,
            hash_domain=domain,
            content_sha256=digest,
            state="included",
            reason="structured_read",
        )

    values = [
        value("escape.txt", "a" * 64),
        value("AGENTS.md", sha256_digest("café\n".encode()), "nfc_utf8"),
    ]
    for index in range(33):
        path = f"file_{index}.txt"
        (root / path).write_bytes(b"content")
        values.append(value(path, sha256_digest(b"content")))
    groups = ContextProvenanceQueries(root)._views(values)
    files = next(group["sources"] for group in groups if group["key"] == "files")
    assert files[0]["current_status"] == "unavailable"
    assert files[1]["current_status"] == "matches"
    assert files[-1]["current_status"] == "not_checked_budget"
    assert len(calls) <= 32 and outside not in calls
    # The byte budget is independent from the entry budget.
    calls.clear()
    payload = b"x" * (5 * 1024 * 1024)
    (root / "large.txt").write_bytes(payload)
    (root / "other.txt").write_bytes(payload)
    groups = ContextProvenanceQueries(root)._views(
        [value(path, sha256_digest(payload)) for path in ("large.txt", "other.txt")]
    )
    files = next(group["sources"] for group in groups if group["key"] == "files")
    assert [item["current_status"] for item in files] == ["matches", "not_checked_budget"]
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["knowledge", "skill", "preference", "prompt_profile"])
async def test_request_audit_rejects_sources_outside_frozen_admission(tmp_path, kind):
    from morrow.core.context_manifest import verify_context_request_chain
    from morrow.core.context_sources import ContextSource

    provider = CheckedProvider(["done"])
    _, _, _, identity, app = open_app(tmp_path, provider)
    try:
        await app.orchestrator.dispatch("Inspect the implementation.")
        runs, rows = requests(app, identity)
        original = rows[0]
        extra = ContextSource(
            kind=kind,
            source_id="unfrozen",
            version="unfrozen",
            state="included",
            reason="forged",
            evidence_refs=("unfrozen",),
        )
        manifest = ContextManifest.model_validate(
            {
                **original.context_manifest.model_dump(),
                "sources": (*original.context_manifest.sources, extra),
            }
        )
        tampered = original.model_copy(update={"context_manifest": manifest})
        with pytest.raises(ValueError, match="not frozen"):
            verify_context_request_chain(runs[-1].snapshot, [tampered])
    finally:
        app.persistence.close()

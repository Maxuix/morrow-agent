"""Program evidence survives compaction without promoting summary prose to fact."""

from __future__ import annotations

import base64
import json
import zlib

import pytest

from fixtures.testing import make_run_policy
from morrow.adapters.local.process import ProcessOutput
from morrow.application.compaction_evidence import evidence_view, validate_saved_evidence
from morrow.application.compaction_persistence import (
    checkpoint_for_compaction,
    entry_from_compaction_checkpoint,
)
from morrow.application.context import ContextBudgetError
from morrow.core.compaction import CompactionSummary
from morrow.core.compaction_evidence import CompactionEvidence, EvidenceCompactionEntry, UserGoalRef
from morrow.core.domain import canonical_json_bytes, sha256_digest
from morrow.core.local_tools import CommandStatus
from morrow.core.models import AssistantMessage
from test_runtime_scoped_context import CheckedProvider, call, open_app, requests


class SuccessfulProcess:
    """Only the OS process port is scripted; classifier, scans and journal are real."""

    def __init__(self, exit_code=0):
        self.exit_code = exit_code

    async def run(self, *args, **kwargs):
        return ProcessOutput(
            status=CommandStatus.EXITED,
            returncode=self.exit_code,
            stdout_tail=b"1 passed\n",
            stderr_tail=b"",
            stdout_original_bytes=9,
            stdout_original_lines=1,
            stderr_original_bytes=0,
            stderr_original_lines=0,
            stdout_truncated=False,
            stderr_truncated=False,
            duration_ms=1,
        )


async def compact(app, provider, goal="model inference", **fields):
    app.context_builder.run_policy = make_run_policy(
        context_window_tokens=200_000, keep_recent_tokens=1
    )
    provider.responses = [json.dumps({"goal": goal, **fields})]
    before = app.session.log.snapshot()
    assert await app.orchestrator.runtime.compact_idle(app.session)
    assert app.session.log.snapshot() == before
    return app.session.compaction_entries[-1]


async def populated(tmp_path):
    path = "src/engine/service.py"
    provider = CheckedProvider(
        [
            AssistantMessage(tool_calls=(call("read", "read", path=path),)),
            AssistantMessage(
                tool_calls=(call("exit", "bash", command="printf done", observe_paths=[path]),)
            ),
            AssistantMessage(
                tool_calls=(
                    call(
                        "tests",
                        "bash",
                        command="pytest -q tests/test_engine_service.py",
                        observe_paths=[path],
                    ),
                )
            ),
            AssistantMessage(
                tool_calls=(
                    call("unversioned", "bash", command="pytest -q tests/test_engine_service.py"),
                )
            ),
            "done",
        ]
    )
    root, outside, application, identity, app = open_app(tmp_path, provider)
    app.process.adapter = SuccessfulProcess()
    await app.orchestrator.dispatch(f"Fix `{path}`; preserve the public interface.")
    provider.responses = ["recent tail"]
    await app.orchestrator.dispatch("Keep the implementation scoped to the original requirement.")
    return root, outside, application, identity, app, provider


@pytest.mark.asyncio
async def test_three_compactions_keep_original_user_rules_versions_and_results(tmp_path):
    root, _, application, identity, app, provider = await populated(tmp_path)
    session_id = app.session.session_id
    try:
        first = await compact(
            app,
            provider,
            "incorrect model goal",
            progress_done=["Every test passed across the whole repository"],
            evidence=[{"kind": "test_result", "status": "passed"}],
        )
        assert isinstance(first, EvidenceCompactionEntry)
        assert len(first.evidence.facts) == 3
        assert [fact.kind for fact in first.evidence.facts] == [
            "command_result",
            "test_result",
            "validation_result",
        ]
        test = first.evidence.facts[1]
        assert test.coverage == "observed_files_only" and test.artifact_ids
        assert test.files[0].sha256 == sha256_digest((root / test.files[0].path).read_bytes())
        assert first.evidence.constraints and first.evidence.pending
        assert all(goal.record_id for goal in first.evidence.goals)
        assert "Every test" not in first.evidence.model_dump_json()
        first_wire = first.model_dump_json()
        for index in range(2):
            provider.responses = ["continue"]
            await app.orchestrator.dispatch(
                f"Correction {index}: keep the public interface and finish only the requested change."
            )
            latest = await compact(app, provider, f"model inference {index}")
            assert set(first.evidence.goals) <= set(latest.evidence.goals)
            assert latest.evidence.facts == first.evidence.facts
            assert set(first.evidence.constraints) <= set(latest.evidence.constraints)
        assert len(app.session.compaction_entries) == 3
        checkpoints = app.persistence.journal.list_context_checkpoints(
            identity.workspace_id, session_id
        )
        assert all(checkpoint.method_version == "v3" for checkpoint in checkpoints)
        assert entry_from_compaction_checkpoint(checkpoints[0]).model_dump_json() == first_wire
        (root / test.files[0].path).write_text("changed after tests\n")
        (root / "AGENTS.md").write_text("Current rule: inspect before editing.\n")
        assert evidence_view(latest.evidence, root)["facts"][1]["current_status"] == "stale"
        assert latest.evidence.facts[1].status == "passed"
        provider.responses = ["continued"]
        await app.orchestrator.dispatch("New goal: inspect only, do not make further edits.")
        actual = provider.stream_calls[-1]
        assert any(
            message.role == "system" and "Current rule: inspect before editing." in message.content
            for message in actual
        )
        block = next(
            message.content
            for message in actual
            if message.role == "user" and message.content.startswith("程序保留的压缩证据：")
        )
        payload = json.loads(block.split("\n", 1)[1])
        assert payload["facts"][1]["current_status"] == "stale"
        assert any(
            "preserve the public interface" in anchor["content"] for anchor in payload["goals"]
        )
        assert any("Correction 0" in anchor["content"] for anchor in payload["goals"])
        assert actual[-1].content == "New goal: inspect only, do not make further edits."
        _, rows = requests(app, identity)
        (source,) = [
            item for item in rows[-1].context_manifest.sources if item.kind == "compaction_evidence"
        ]
        assert source.content_sha256 == sha256_digest(block.encode())
        assert source.version == latest.evidence_digest
        validate_saved_evidence(latest.evidence, app.persistence.journal, identity.workspace_id)
    finally:
        app.persistence.close()
    from morrow.bootstrap import build_session_application
    from morrow.core.models import ModelRef

    resumed_provider = CheckedProvider(["after restart"])
    restored = build_session_application(
        application,
        identity,
        provider=resumed_provider,
        model=ModelRef(provider_id="p", model_id="m"),
        resume_session_id=session_id,
    )
    try:
        assert len(restored.session.compaction_entries) == 3
        assert restored.session.compaction_entries[0].model_dump_json() == first_wire
        await restored.orchestrator.dispatch("Continue inspecting without edits.")
        assert any(
            '"current_status":"stale"' in (message.content or "")
            for message in resumed_provider.stream_calls[-1]
        )
        assert restored.session.compaction_entries[-1].evidence.facts == first.evidence.facts
    finally:
        restored.persistence.close()


@pytest.mark.asyncio
async def test_saved_evidence_rejects_forged_or_missing_execution_sources(tmp_path):
    _, _, _, identity, app, provider = await populated(tmp_path)
    try:
        entry = await compact(app, provider)
        fact = entry.evidence.facts[1]
        changed = fact.model_copy(update={"result_digest": "a" * 64})
        tampered = entry.evidence.model_copy(update={"facts": (changed,)})
        with pytest.raises(ValueError, match="execution evidence"):
            validate_saved_evidence(tampered, app.persistence.journal, identity.workspace_id)
        for field in ("goals", "facts"):
            with pytest.raises(ValueError, match="incomplete"):
                validate_saved_evidence(
                    entry.evidence.model_copy(update={field: ()}),
                    app.persistence.journal,
                    identity.workspace_id,
                )
    finally:
        app.persistence.close()


@pytest.mark.parametrize("damage", ["digest", "scope", "downgrade", "truncated", "bomb"])
def test_compaction_codec_rejects_corruption_and_missing_evidence(damage):
    from morrow.core.compaction import TokenAccounting, TokenAccountingBasis
    from morrow.core.domain import DurableConversationRecord
    from test_s7p06_pi_parity import _entry

    base = _entry(
        CompactionSummary(goal="old"),
        TokenAccounting(
            basis=TokenAccountingBasis.PI_ESTIMATOR,
            context_tokens=50,
            reserve_tokens=10,
            keep_recent_tokens=1,
        ),
    )
    records = (
        DurableConversationRecord(
            record_id="rec_1",
            session_id="ses_1",
            conversation_position=1,
            kind="message",
            payload={"role": "user", "content": "old"},
        ),
        DurableConversationRecord(
            record_id="rec_3",
            session_id="ses_1",
            conversation_position=3,
            kind="terminal",
            payload={"finish_reason": "stop", "interrupted_call_ids": []},
        ),
    )
    with pytest.raises(ValueError, match="requires evidence"):
        checkpoint_for_compaction("ws_1", base, records)
    evidence = CompactionEvidence(
        session_id="ses_1",
        through_sequence=3,
        goals=(UserGoalRef(record_id="rec_1", position=1, content_sha256=sha256_digest(b"old")),),
    )
    entry = EvidenceCompactionEntry(
        **base.model_dump(), evidence=evidence, evidence_digest=evidence.digest
    )
    checkpoint = checkpoint_for_compaction("ws_1", entry, records)
    assert entry_from_compaction_checkpoint(checkpoint) == entry
    if damage == "scope":
        checkpoint = checkpoint.model_copy(update={"source_agent_run_id": "arun_wrong"})
    elif damage == "downgrade":
        checkpoint = checkpoint.model_copy(update={"method_version": "v2"})
    else:
        raw = entry.model_dump(mode="json")
        if damage == "digest":
            raw["evidence_digest"] = "f" * 64
        compressed = zlib.compress(
            canonical_json_bytes(raw) if damage != "bomb" else b"x" * (33 * 1024)
        )
        if damage == "truncated":
            compressed = compressed[:-2]
        encoded = "zlib-base64-v1:" + base64.b64encode(compressed).decode()
        checkpoint = checkpoint.model_copy(
            update={"sections": (checkpoint.sections[0].model_copy(update={"content": encoded}),)}
        )
    with pytest.raises(ValueError):
        entry_from_compaction_checkpoint(checkpoint)


def test_critical_user_anchors_over_budget_fail_without_advancing_boundary():
    from fixtures.testing import seed_user_turn
    from morrow.runtime.session import Session
    from test_h6_context_semantics import _builder

    session = Session(session_id="ses_budget")
    for index in range(66):
        seed_user_turn(session, f"User correction {index}", assistant="answer")
    before = session.log.snapshot()
    with pytest.raises(ContextBudgetError, match="关键压缩证据"):
        _builder().prepare_compaction(session)
    assert session.log.snapshot() == before and session.compaction_boundary_sequence == 0


@pytest.mark.asyncio
async def test_long_durable_conversation_pages_all_evidence_and_detects_archived_damage(tmp_path):
    from morrow.application.compaction_evidence import evidence_history_page
    from morrow.application.management import ManagementService
    from morrow.bootstrap import build_session_application, build_skill_services
    from morrow.core.models import ModelRef

    provider = CheckedProvider([])
    root, _, application, identity, app = open_app(tmp_path, provider)
    app.process.adapter = SuccessfulProcess()
    sid = app.session.session_id
    try:
        for index in range(70):
            provider.responses = [
                AssistantMessage(tool_calls=(call(f"cmd_{index}", "bash", command="printf done"),)),
                "done",
            ]
            provider._index = 0
            result = await app.orchestrator.dispatch(f"User correction {index}: preserve the API.")
            assert result.events[-1].payload["finish_reason"] == "stop"
            if index in (35, 69):
                entry = await compact(app, provider)
                assert entry.evidence.schema_version == 2
                validate_saved_evidence(
                    entry.evidence, app.persistence.journal, identity.workspace_id
                )
        history = entry.evidence.history
        assert (
            history.goals_count > 64 and history.constraints_count > 32 and history.facts_count > 64
        )
        pages, page = [], 0
        while True:
            value = evidence_history_page(
                entry.evidence, app.persistence.journal, identity.workspace_id, page
            )
            pages.extend(value["items"])
            if not value["has_more"]:
                break
            page += 1
        assert len(pages) == history.goals_count + history.constraints_count + history.facts_count
        assert pages[0]["content"] == "User correction 0: preserve the API."
        assert sum(item["kind"] == "facts" for item in pages) == history.facts_count
        app.persistence.close()

        app = build_session_application(
            application,
            identity,
            resume_session_id=sid,
            provider=provider,
            model=ModelRef(provider_id="p", model_id="m"),
        )
        provider.responses = ["continued"]
        result = await app.orchestrator.dispatch("Continue safely after restart.")
        assert result.events[-1].payload["finish_reason"] == "stop"
        block = next(
            m.content
            for m in provider.stream_calls[-1]
            if m.role == "user" and m.content.startswith("程序保留的压缩证据：")
        )
        assert '"history"' in block and "--page N" in block
        assert len(block.encode()) < 25 * 1024
        management = ManagementService(
            app.api,
            app.preference_service,
            app.commands.config_service,
            build_skill_services(application, workspace_id=identity.workspace_id),
            workspace_root=root,
        )
        inspected = management.query("context", session_id=sid, page=1)
        bundle = inspected["request_inspection"]["evidence_bundles"][0]
        assert bundle["history_page"]["page"] == 1
        assert bundle["history_page"]["items"] == pages[8:16]
        oldest = next(item["reference"] for item in pages if item["kind"] == "goals")
        assert oldest["position"] not in {goal.position for goal in entry.evidence.goals}
        app.persistence.store_session.run_write(
            lambda conn: conn.execute(
                "UPDATE conversation_records SET payload_json=json_set(payload_json,'$.content','altered') "
                "WHERE record_id=?",
                (oldest["record_id"],),
            )
        )
        with pytest.raises(ValueError, match="history"):
            validate_saved_evidence(entry.evidence, app.persistence.journal, identity.workspace_id)
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_long_user_anchor_is_referenced_without_oversized_reprojection(tmp_path):
    from morrow.application.compaction_evidence import evidence_history_page, render_evidence

    provider = CheckedProvider(["done"])
    _, _, _, identity, app = open_app(tmp_path, provider)
    try:
        await app.orchestrator.dispatch("Preserve this full original requirement: " + "x" * 20000)
        await app.orchestrator.dispatch("Recent tail.")
        entry = await compact(app, provider)
        assert entry.evidence.history is not None
        assert entry.evidence.history.goals_count >= 1
        assert len(render_evidence(app.session, entry.evidence).encode()) < 24 * 1024
        page = evidence_history_page(entry.evidence, app.persistence.journal, identity.workspace_id)
        assert page["items"][0]["content_truncated"]
        assert page["items"][0]["reference"]["content_sha256"] == sha256_digest(
            ("Preserve this full original requirement: " + "x" * 20000).encode()
        )
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_inspection_and_cli_use_saved_evidence_and_current_status(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from morrow.application.management import ManagementService
    from morrow.bootstrap import build_skill_services
    from morrow.interfaces import cli

    root, _, application, identity, app, provider = await populated(tmp_path)
    try:
        entry = await compact(app, provider)
        provider.responses = ["continued"]
        await app.orchestrator.dispatch("Inspect only.")
        path = entry.evidence.facts[1].files[0].path
        (root / path).write_text("changed\n")
        management = ManagementService(
            app.api,
            app.preference_service,
            app.commands.config_service,
            build_skill_services(application, workspace_id=identity.workspace_id),
            workspace_root=root,
        )
        saved = management.query("context", session_id=app.session.session_id)
        (bundle,) = saved["request_inspection"]["evidence_bundles"]
        assert bundle["status"] == "recorded"
        assert bundle["value"]["facts"][1]["current_status"] == "stale"

        class Borrowed:
            def close(self):
                pass

        monkeypatch.setattr(
            cli, "_state_services", lambda **_: (application, Borrowed(), app.api, None, None)
        )
        result = CliRunner().invoke(
            cli.app, ["context", "inspect", "--session", app.session.session_id]
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == saved
        original = app.persistence.journal.get_context_checkpoint
        monkeypatch.setattr(app.persistence.journal, "get_context_checkpoint", lambda *_: None)
        missing = management.query("context", session_id=app.session.session_id)
        assert missing["request_inspection"]["evidence_bundles"][0]["status"] == "unavailable"
        monkeypatch.setattr(app.persistence.journal, "get_context_checkpoint", original)
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_interruption_restart_continue_keeps_original_evidence(tmp_path, monkeypatch):
    from morrow.bootstrap import build_session_application
    from morrow.core.execution_pause import LocalTurnPauseControl
    from morrow.core.models import (
        ModelErrorCode,
        ModelEvent,
        ModelFailure,
        ModelFailureOrigin,
        ModelRef,
    )

    _, _, application, identity, app, provider = await populated(tmp_path)
    sid = app.session.session_id
    try:
        entry = await compact(app, provider)
        app.orchestrator.runtime.loop.pause_control = LocalTurnPauseControl()
        provider.responses = [
            ModelEvent(
                kind="error",
                failure=ModelFailure(
                    code=ModelErrorCode.AUTH,
                    origin=ModelFailureOrigin.PROVIDER,
                    retryable=False,
                    message="scripted interruption",
                ),
            )
        ]
        result = await app.orchestrator.dispatch("Continue the current task.")
        assert result.events[-1].payload["finish_reason"] == "interrupted"
        original = entry.model_dump_json()
    finally:
        app.persistence.close()
    resumed_provider = CheckedProvider(["continued after restart"])
    restored = build_session_application(
        application,
        identity,
        provider=resumed_provider,
        model=ModelRef(provider_id="p", model_id="m"),
        resume_session_id=sid,
    )
    try:
        restored.orchestrator.runtime.loop.pause_control = LocalTurnPauseControl()
        assert restored.session.compaction_entries[-1].model_dump_json() == original
        assert not resumed_provider.stream_calls
        prep = restored.orchestrator.preparation
        monkeypatch.setattr(
            prep, "frozen_credential_resolver", lambda *_args, **_kwargs: "unit-test-credential"
        )
        monkeypatch.setattr(prep.registry, "create", lambda *_args, **_kwargs: resumed_provider)
        result = await restored.orchestrator.dispatch("继续，保持原有范围。")
        assert result.events[-1].payload["finish_reason"] == "stop"
        assert any(
            entry.evidence_digest in (message.content or "")
            for message in resumed_provider.stream_calls[-1]
        )
        assert restored.session.compaction_entries[-1].evidence.facts == entry.evidence.facts
    finally:
        restored.persistence.close()


@pytest.mark.asyncio
async def test_corrupt_v3_checkpoint_is_reported_read_only_and_quarantined(tmp_path):
    from morrow.bootstrap import build_session_application
    from morrow.core.models import ModelRef

    _, _, application, identity, app, provider = await populated(tmp_path)
    sid = app.session.session_id
    try:
        await compact(app, provider)
        (checkpoint,) = app.persistence.journal.list_context_checkpoints(identity.workspace_id, sid)
        sections = [section.model_dump(mode="json") for section in checkpoint.sections]
        sections[0]["content"] = "zlib-base64-v1:invalid"
        broken = json.dumps(sections)
        app.persistence.store_session.run_write(
            lambda db: db.execute(
                "UPDATE context_checkpoints SET sections_json=? WHERE checkpoint_id=?",
                (broken, checkpoint.checkpoint_id),
            )
        )
        report = app.doctor.inspect(identity.workspace_id)
        assert any(issue.code == "compaction_evidence_invalid" for issue in report.issues)
        assert (
            app.persistence.journal.get_context_checkpoint(
                identity.workspace_id, checkpoint.checkpoint_id
            )
            .sections[0]
            .content
            == sections[0]["content"]
        )
    finally:
        app.persistence.close()
    restored = build_session_application(
        application,
        identity,
        provider=CheckedProvider(["must not run"]),
        model=ModelRef(provider_id="p", model_id="m"),
        resume_session_id=sid,
    )
    try:
        assert restored.session.health.value == "quarantined"
        assert not restored.session.compaction_entries
        assert restored.session.log.snapshot().records
    finally:
        restored.persistence.close()


@pytest.mark.asyncio
async def test_optional_file_activity_degrades_with_a_count(tmp_path):
    provider = CheckedProvider([])
    root, _, _, _, app = open_app(tmp_path, provider)
    folder = root / "observed"
    folder.mkdir()
    paths = [f"observed/file_{index:02d}.txt" for index in range(80)]
    for path in paths:
        (root / path).write_text("bounded read\n")
    provider.responses = [
        AssistantMessage(
            tool_calls=tuple(
                call(f"read_{index}", "read", path=path) for index, path in enumerate(paths)
            )
        ),
        "done",
    ]
    try:
        await app.orchestrator.dispatch("Inspect the requested files.")
        provider.responses = ["tail"]
        await app.orchestrator.dispatch("Keep recent context.")
        entry = await compact(
            app, provider, progress_done=[f"{index:02d}:" + "x" * 397 for index in range(50)]
        )
        assert entry.evidence.omitted_file_count > 0
        assert entry.evidence.files == ()  # Entry-wide budget yields optional activity first.
        assert len(entry.evidence.files) + entry.evidence.omitted_file_count == 80
        assert len(canonical_json_bytes(entry.evidence.model_dump(mode="json"))) <= 16 * 1024
        assert entry.evidence.goals and entry.evidence.constraints
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_failed_recognized_test_is_evidence_and_remains_pending(tmp_path):
    provider = CheckedProvider(
        [
            AssistantMessage(
                tool_calls=(
                    call(
                        "failed",
                        "bash",
                        command="pytest -q tests/test_engine_service.py",
                        observe_paths=["src/engine/service.py"],
                    ),
                )
            ),
            "report failure",
        ]
    )
    _, _, _, _, app = open_app(tmp_path, provider)
    app.process.adapter = SuccessfulProcess(exit_code=1)
    try:
        await app.orchestrator.dispatch("Verify the current implementation.")
        provider.responses = ["tail"]
        await app.orchestrator.dispatch("Keep a recent turn.")
        entry = await compact(app, provider, progress_done=["All tests passed"])
        (fact,) = entry.evidence.facts
        assert fact.kind == "test_result" and fact.status == "failed" and fact.exit_code == 1
        assert any(
            item.reference_id == fact.execution_id and item.status == "failed"
            for item in entry.evidence.pending
        )
    finally:
        app.persistence.close()


def test_large_original_goal_fails_projection_instead_of_truncating_it():
    from fixtures.testing import seed_user_turn
    from morrow.runtime.session import Session
    from test_h6_context_semantics import _builder

    session = Session(session_id="ses_large_goal")
    seed_user_turn(session, "Important original constraint " * 1000, assistant="answer")
    seed_user_turn(session, "recent", assistant="recent answer")
    with pytest.raises(ContextBudgetError, match="关键压缩证据"):
        _builder().prepare_compaction(session)
    assert session.compaction_boundary_sequence == 0 and not session.compaction_entries


@pytest.mark.asyncio
async def test_later_pass_closes_pending_but_keeps_failure_and_cold_checkpoint(tmp_path):
    from morrow.application.compaction_evidence import collect_evidence

    path = "src/engine/service.py"
    command = "pytest -q tests/test_engine_service.py"
    provider = CheckedProvider(
        [
            AssistantMessage(
                tool_calls=(call("failed", "bash", command=command, observe_paths=[path]),)
            ),
            AssistantMessage(
                tool_calls=(call("passed", "bash", command=command, observe_paths=[path]),)
            ),
            "done",
        ]
    )
    _, _, _, identity, app = open_app(tmp_path, provider)

    class RetryProcess:
        count = 0

        async def run(self, *args, **kwargs):
            self.count += 1
            return await SuccessfulProcess(1 if self.count == 1 else 0).run(*args, **kwargs)

    app.process.adapter = RetryProcess()
    try:
        await app.orchestrator.dispatch("Validate twice.")
        through = app.session.log.snapshot().records[-1].sequence
        evidence = collect_evidence(
            app.session,
            through,
            journal=app.persistence.journal,
            workspace_id=identity.workspace_id,
        )
        assert [f.status for f in evidence.facts] == ["failed", "passed"]
        assert not [p for p in evidence.pending if p.kind == "validation"]
        assert any(p.kind == "task" for p in evidence.pending)
        first_tool = next(
            r
            for r in app.session.log.snapshot().records
            if getattr(getattr(r, "message", None), "role", None) == "tool"
        )
        earlier = collect_evidence(
            app.session,
            first_tool.sequence,
            journal=app.persistence.journal,
            workspace_id=identity.workspace_id,
        )
        assert [p.status for p in earlier.pending if p.kind == "validation"] == ["failed"]
        provider.responses = ["recent tail"]
        await app.orchestrator.dispatch("Keep the original validation scope.")
        first = await compact(app, provider)
        validate_saved_evidence(first.evidence, app.persistence.journal, identity.workspace_id)
        checkpoint = app.persistence.journal.list_context_checkpoints(
            identity.workspace_id, app.session.session_id
        )[-1]
        restored = entry_from_compaction_checkpoint(checkpoint)
        assert restored.evidence == first.evidence
        provider.responses = ["recent tail"]
        await app.orchestrator.dispatch("Continue checking the recorded evidence.")
        second = await compact(app, provider)
        assert second.evidence.facts == first.evidence.facts
        assert not [p for p in second.evidence.pending if p.kind == "validation"]
    finally:
        app.persistence.close()


@pytest.mark.parametrize("initial_status", ["failed", "timeout", "cancelled", "inconclusive"])
@pytest.mark.parametrize(
    "difference",
    ["none", "command", "cwd", "task", "coverage", "historical", "changed_version", "invalid_pass"],
)
def test_validation_pending_identity_and_version_supersession(difference, initial_status):
    from types import SimpleNamespace as NS

    from morrow.application.compaction_evidence import _pending_validations
    from morrow.core.command_observation import CommandObservation
    from morrow.core.execution import CommandValidation, DurableCommandFacts

    def execution(
        identifier,
        status,
        *,
        digest="a" * 64,
        cwd=".",
        task="task_1",
        paths=("source.py",),
        version="b" * 64,
        historical=False,
    ):
        observation = (
            CommandObservation.model_validate(
                {
                    "started_at": "2026-11-16T00:00:00Z",
                    "finished_at": "2026-11-16T00:00:01Z",
                    "files": [
                        {
                            "path": p,
                            "before": {
                                "kind": "file",
                                "sha256": version,
                                "byte_size": 1,
                                "mode": 420,
                            },
                            "after": {
                                "kind": "file",
                                "sha256": version,
                                "byte_size": 1,
                                "mode": 420,
                            },
                        }
                        for p in paths
                    ],
                }
            )
            if paths
            else None
        )
        return NS(
            tool_execution_id=identifier,
            assistant_record_id=identifier,
            call_id=identifier,
            ordinal=1,
            task_run_id=task,
            tool_name="bash",
            intent=NS(arguments_digest=digest),
            artifact_refs=(),
            facts=NS(
                commands=(
                    DurableCommandFacts(
                        command_class="validation",
                        status="exited",
                        exit_code=0 if status == "passed" else 1,
                        cwd=cwd,
                        duration_ms=1,
                        observation=observation,
                        validation=CommandValidation(
                            kind="pytest", scope="tests", status=status, historical=historical
                        ),
                    ),
                )
            ),
        )

    failed = execution("first", initial_status)
    fields = {
        "none": {},
        "command": {"digest": "c" * 64},
        "cwd": {"cwd": "src"},
        "task": {"task": "task_2"},
        "coverage": {"paths": ()},
        "historical": {"historical": True},
        "changed_version": {"version": "d" * 64},
        "invalid_pass": {},
    }[difference]
    passed = execution("second", "passed", **fields)
    if difference == "invalid_pass":
        passed.facts.commands = (passed.facts.commands[0].model_copy(update={"exit_code": 1}),)
    records = [
        NS(
            record_id="first",
            conversation_position=1,
            kind="message",
            payload={"role": "assistant"},
        ),
        NS(
            record_id="result_first",
            conversation_position=2,
            kind="message",
            payload={"role": "tool", "tool_call_id": "first"},
        ),
        NS(
            record_id="second",
            conversation_position=3,
            kind="message",
            payload={"role": "assistant"},
        ),
        NS(
            record_id="result_second",
            conversation_position=4,
            kind="message",
            payload={"role": "tool", "tool_call_id": "second"},
        ),
    ]
    # Deliberately supply reverse journal order: conversation order is authoritative.
    pending = _pending_validations([passed, failed], records)
    assert bool(pending) == (difference not in {"none", "changed_version"})
    latest_failure = execution("third", "failed")
    records.extend(
        [
            NS(
                record_id="third",
                conversation_position=5,
                kind="message",
                payload={"role": "assistant"},
            ),
            NS(
                record_id="result_third",
                conversation_position=6,
                kind="message",
                payload={"role": "tool", "tool_call_id": "third"},
            ),
        ]
    )
    assert any(
        p.reference_id == "third"
        for p in _pending_validations([passed, failed, latest_failure], records)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("manager", ["npm", "pnpm", "yarn"])
@pytest.mark.parametrize("mode", ["--help", "--listTests", "--dry-run"])
async def test_non_test_mode_cannot_become_passed_compaction_fact(tmp_path, manager, mode):
    from morrow.application.compaction_evidence import collect_evidence

    path = "src/engine/service.py"
    provider = CheckedProvider(
        [
            AssistantMessage(
                tool_calls=(call("tests", "bash", command=f"{manager} test", observe_paths=[path]),)
            ),
            AssistantMessage(
                tool_calls=(
                    call("help", "bash", command=f"{manager} test -- {mode}", observe_paths=[path]),
                )
            ),
            "done",
        ]
    )
    _, _, _, identity, app = open_app(tmp_path, provider)

    class FailedTestThenNonTest(SuccessfulProcess):
        calls = 0

        async def run(self, *args, **kwargs):
            from dataclasses import replace

            self.calls += 1
            self.exit_code = 1 if self.calls == 1 else 0
            output = await super().run(*args, **kwargs)
            # Even an arbitrary 'passed' string cannot create test evidence.
            return replace(output, stdout_tail=b"Usage: runner --help; passed\n")

    app.process.adapter = FailedTestThenNonTest()
    try:
        await app.orchestrator.dispatch(
            "Run tests, then inspect the runner without executing tests."
        )
        end = app.session.log.snapshot().records[-1].sequence
        evidence = collect_evidence(
            app.session, end, journal=app.persistence.journal, workspace_id=identity.workspace_id
        )
        assert [(f.kind, f.status) for f in evidence.facts] == [
            ("test_result", "failed"),
            ("command_result", "exited"),
        ]
        assert [p.status for p in evidence.pending if p.kind == "validation"] == ["failed"]
        validate_saved_evidence(evidence, app.persistence.journal, identity.workspace_id)
    finally:
        app.persistence.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command",
    [
        "npm_config_usage=true npm test",
        "PYTEST_ADDOPTS=--collect-only python -m pytest",
        "PYTEST_ADDOPTS=--help pytest",
        "UNKNOWN_MODE=skip pnpm test",
    ],
)
async def test_environment_only_command_stays_command_through_compaction_and_replay(
    tmp_path, command
):
    provider = CheckedProvider(
        [
            AssistantMessage(tool_calls=(call("env-mode", "bash", command=command),)),
            "done",
        ]
    )
    _, _, _, identity, app = open_app(tmp_path, provider)
    app.process.adapter = SuccessfulProcess()
    try:
        await app.orchestrator.dispatch("Inspect the runner mode.")
        provider.responses = ["tail"]
        await app.orchestrator.dispatch("Keep a recent turn.")
        entry = await compact(app, provider, goal="Review the command output")
        assert [(fact.kind, fact.status) for fact in entry.evidence.facts] == [
            ("command_result", "exited")
        ]
        validate_saved_evidence(entry.evidence, app.persistence.journal, identity.workspace_id)
        (checkpoint,) = app.persistence.journal.list_context_checkpoints(
            identity.workspace_id, app.session.session_id
        )
        restored = entry_from_compaction_checkpoint(checkpoint)
        assert restored.evidence == entry.evidence
        assert not any(fact.kind == "test_result" for fact in restored.evidence.facts)
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_many_read_failures_are_paged_and_survive_cold_restart(tmp_path):
    from morrow.application.compaction_evidence import evidence_history_page
    from morrow.bootstrap import build_session_application
    from morrow.core.models import ModelRef

    provider = CheckedProvider([])
    _, _, application, identity, app = open_app(tmp_path, provider)
    sid = app.session.session_id
    try:
        for index in range(66):
            provider.responses = [
                AssistantMessage(
                    tool_calls=(
                        call(f"missing_{index}", "read", path="missing.txt"),
                        call(f"existing_{index}", "read", path="AGENTS.md"),
                    )
                ),
                "finished",
            ]
            provider._index = 0
            result = await app.orchestrator.dispatch(f"Read files {index}.")
            assert result.events[-1].payload["finish_reason"] == "stop"
        provider.responses = ["done"]
        provider._index = 0
        await app.orchestrator.dispatch("Recent tail.")
        entry = await compact(app, provider)
        assert entry.evidence.history.executions_count == 66
        assert all(item.kind != "execution" for item in entry.evidence.pending)
        app.persistence.close()
        app = build_session_application(
            application,
            identity,
            resume_session_id=sid,
            provider=provider,
            model=ModelRef(provider_id="p", model_id="m"),
        )
        evidence = app.session.compaction_entries[-1].evidence
        history = evidence.history
        index = (history.goals_count + history.constraints_count + history.facts_count + 7) // 8
        page = evidence_history_page(
            evidence, app.persistence.journal, identity.workspace_id, index
        )
        assert all(
            item["kind"] == "executions" and item["reference"]["status"] == "failed"
            for item in page["items"]
        )
        provider.responses = ["continued"]
        provider._index = 0
        result = await app.orchestrator.dispatch("Continue safely.")
        assert result.events[-1].payload["finish_reason"] == "stop"
    finally:
        app.persistence.close()

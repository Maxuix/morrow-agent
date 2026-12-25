"""Production tool permissions, actual returned-source evidence, and frozen recovery."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import pytest

from morrow.application.agent_runs.preparation import AgentRunPreparationError
from morrow.application.code_tools import SymbolsArguments, make_code_tools
from morrow.application.compaction_evidence import validate_saved_evidence
from morrow.application.context_provenance import ContextProvenanceQueries
from morrow.bootstrap import build_session_application
from morrow.core.agent_runs import ProviderCapabilities
from morrow.core.code_intelligence import CODE_TOOL_NAMES
from morrow.core.domain import AgentRunSnapshot, sha256_digest
from morrow.core.execution import EffectClass, MissingCompletionPolicy, tool_declaration
from morrow.core.models import AssistantMessage, ModelRef
from morrow.runtime.tools import ToolExecutor, ToolRegistry
from test_agent_run_preparation import _app, _configure_active, _preparation, _register_fake_adapter
from test_compaction_evidence import compact
from test_runtime_scoped_context import CheckedProvider, call, open_app, requests


@pytest.mark.asyncio
async def test_cancelled_tool_signals_its_worker_without_wall_clock_sleep():
    started, release, finished = Event(), Event(), Event()
    observed = []

    def query(*_, cancelled, **kwargs):
        started.set()
        release.wait(timeout=5)
        observed.append(cancelled.is_set())
        finished.set()

    tool = make_code_tools(SimpleNamespace(query=query))[0]
    task = asyncio.create_task(
        tool.context_handler(
            SymbolsArguments(query="x"),
            SimpleNamespace(result_limit=16000, truncation_max_bytes=16000),
        )
    )
    try:
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    assert await asyncio.to_thread(finished.wait, 5)
    assert observed == [True]


@pytest.mark.asyncio
async def test_scanned_files_are_not_sources_and_map_is_only_explicit(tmp_path):
    provider = CheckedProvider(
        [
            AssistantMessage(
                tool_calls=(call("symbols", "code_symbols", query="calculate", limit=1),)
            ),
            "done",
        ]
    )
    root, _, _, identity, app = open_app(tmp_path, provider)
    try:
        assert not app.code.cache.path.exists()  # Construction never builds the index.
        await app.orchestrator.dispatch("Locate calculate.")
        _, rows = requests(app, identity)
        assert not any(s.kind.startswith("code_") for s in rows[0].context_manifest.sources)
        tool = next(m for m in provider.stream_calls[1] if m.role == "tool")
        returned = json.loads(tool.content)["result"]
        assert returned["scanned_files"] > 1 and len(returned["items"]) == 1
        assert returned["repo_map"] == []
        sources = [
            s
            for s in rows[1].context_manifest.sources
            if s.kind in {"code_symbol", "code_reference", "repo_map"}
        ]
        assert len(sources) == 1
        (source,) = sources
        (item,) = returned["items"]
        assert source.path == item["path"]
        assert source.extent == "signature"
        assert source.end_line == item["snippet_end_line"]
        assert source.content_sha256 == sha256_digest((root / source.path).read_bytes())
        (query,) = [s for s in rows[1].context_manifest.sources if s.kind == "code_query"]
        assert query.content_sha256 == returned["query_digest"]
        assert query.hash_domain == "metadata" and "python-0.25.0" in query.version
        assert len({s.path for s in sources}) < returned["scanned_files"]
        inspection = ContextProvenanceQueries(root).inspect(rows[1])
        viewed = next(
            s
            for group in inspection["groups"]
            for s in group["sources"]
            if s["kind"] == "code_symbol"
        )
        assert viewed["current_status"] == "matches"
        (root / source.path).write_text("def changed(): pass\n")
        stale = ContextProvenanceQueries(root).inspect(rows[1])
        assert (
            next(
                s
                for group in stale["groups"]
                for s in group["sources"]
                if s["kind"] == "code_symbol"
            )["current_status"]
            == "stale"
        )
    finally:
        app.persistence.close()


@pytest.mark.asyncio
async def test_map_references_related_tests_and_compaction_keep_returned_evidence(tmp_path):
    provider = CheckedProvider(
        [
            AssistantMessage(
                tool_calls=(
                    call(
                        "symbols",
                        "code_symbols",
                        query="calculate",
                        path="gui/src/Card/api.ts",
                        include_map=True,
                    ),
                )
            ),
            AssistantMessage(
                tool_calls=(
                    call(
                        "refs",
                        "code_references",
                        path="src/mixed/service.py",
                        symbol="calculate",
                        limit=1,
                    ),
                )
            ),
            AssistantMessage(
                tool_calls=(
                    call(
                        "tests",
                        "code_related_tests",
                        path="src/mixed/service.py",
                        symbol="calculate",
                        limit=1,
                    ),
                )
            ),
            "done",
        ]
    )
    root, _, application, identity, app = open_app(tmp_path, provider)
    try:
        await app.orchestrator.dispatch("Inspect the implementation and test candidates.")
        _, rows = requests(app, identity)
        kinds = {s.kind for s in rows[-1].context_manifest.sources}
        assert {"code_query", "code_symbol", "code_reference", "related_test", "repo_map"} <= kinds
        source_paths = {
            s.path
            for s in rows[-1].context_manifest.sources
            if s.kind in {"code_symbol", "code_reference", "related_test", "repo_map"}
        }
        assert "src/mixed/other.py" not in source_paths
        provider.responses = ["recent"]
        await app.orchestrator.dispatch("Keep only the verified source locations.")
        entry = await compact(app, provider)
        assert source_paths <= {item.path for item in entry.evidence.files}
        assert entry.evidence.facts == ()  # Related tests are never a test-pass fact.
        validate_saved_evidence(entry.evidence, app.persistence.journal, identity.workspace_id)
        wire = entry.model_dump_json()
        session_id = app.session.session_id
    finally:
        app.persistence.close()
    restored = build_session_application(
        application,
        identity,
        provider=CheckedProvider(["resumed"]),
        model=ModelRef(provider_id="p", model_id="m"),
        resume_session_id=session_id,
    )
    try:
        assert restored.session.compaction_entries[-1].model_dump_json() == wire
        await restored.orchestrator.dispatch("Continue with the saved evidence.")
    finally:
        restored.persistence.close()


@pytest.mark.asyncio
async def test_no_matches_records_query_only_and_normal_chat_does_not_index(tmp_path, monkeypatch):
    provider = CheckedProvider(["hello"])
    _, _, _, identity, app = open_app(tmp_path, provider)
    try:

        def unexpected(*args, **kwargs):
            raise AssertionError("normal chat must not index")

        with monkeypatch.context() as patch:
            patch.setattr(app.code, "query", unexpected)
            await app.orchestrator.dispatch("Hello.")
        assert not app.code.cache.path.exists()
        provider.responses = [
            AssistantMessage(
                tool_calls=(
                    call("none", "code_symbols", query="no_such_name", path="src/mixed/service.py"),
                )
            ),
            "done",
        ]
        provider._index = 0
        await app.orchestrator.dispatch("Locate this name.")
        _, rows = requests(app, identity)
        assert any(s.kind == "code_query" for s in rows[-1].context_manifest.sources)
        assert not any(
            s.kind in {"code_symbol", "code_reference", "repo_map"}
            for s in rows[-1].context_manifest.sources
        )
    finally:
        app.persistence.close()


@pytest.mark.parametrize("name", sorted(CODE_TOOL_NAMES))
def test_code_tools_are_bounded_reads_safe_to_retry(name):
    declaration = tool_declaration(name)
    assert declaration.effect_class is EffectClass.BOUNDED_READ
    assert declaration.missing_handler_completed is MissingCompletionPolicy.SAFE_TO_RETRY


@pytest.mark.parametrize("line_only", [True, False])
def test_old_frozen_toolset_is_rejected(tmp_path, line_only):
    application = _app(tmp_path)
    _register_fake_adapter(
        application,
        constructions=[],
        capabilities=ProviderCapabilities(
            tool_protocol="openai_function", multiple_tool_calls=True
        ),
    )
    _configure_active(application)
    root = tmp_path / "project"
    root.mkdir()
    identity = application.workspace_service.confirm(application.workspace_service.resolve(root))
    app = build_session_application(
        application,
        identity,
        provider=CheckedProvider(["done"]),
        model=ModelRef(provider_id="fake-provider", model_id="m1"),
    )
    try:
        executor = app.orchestrator.runtime.loop.tool_executor

        def factory(policy, *, old=False):
            registry = ToolRegistry()
            for name, registered in executor.tool_set.tools.items():
                if old and not line_only and name in CODE_TOOL_NAMES:
                    continue
                if line_only and old and name == "read":
                    definition = registered.definition.model_copy(deep=True)
                    definition.function.parameters["properties"].pop("start_byte")
                    registered = replace(
                        registered,
                        definition=definition,
                        arguments_validator=replace(
                            registered.arguments_validator,
                            provider_schema=definition.function.parameters,
                        ),
                    )
                registry.register(registered)
            return ToolExecutor(
                registry.snapshot(),
                policy,
                capability_policy=executor.capability_policy,
                approval_port=executor.approval_port,
                expected_process_isolation=executor.expected_process_isolation,
            )

        prepared = _preparation(
            application, tool_factory=lambda p: factory(p, old=True)
        ).prepare_new()
        snapshot = AgentRunSnapshot(
            profile=None,
            model=prepared.model,
            provider_id=prepared.model.provider_id,
            source_revisions=(),
            run_policy_digest=prepared.spec.run_policy_digest,
            tool_schema_digest=prepared.spec.tool_schema_digest,
            permission_profile_digest=prepared.spec.tool_schema_digest,
            runtime_instance_id="old-runtime",
            provider_runtime=prepared.spec.provider_runtime,
            run_policy=prepared.spec.run_policy,
        )
        wire = snapshot.model_dump_json()
        service = _preparation(application, tool_factory=factory)
        with pytest.raises(AgentRunPreparationError, match="tool schema drifted"):
            service.rehydrate(snapshot)
        assert snapshot.model_dump_json() == wire
    finally:
        app.persistence.close()

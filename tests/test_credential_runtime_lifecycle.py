"""Credentials retain their source and process ownership across runtime replacement."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from fixtures.credentials import MemoryCredentialStore
from fixtures.testing import ScriptedModelProvider
from morrow.adapters.local.process import HostProcessAdapter, _CursorBuffer
from morrow.adapters.models.openai_compatible import (
    OpenAICompatibleProvider,
    estimate_request_chars,
)
from morrow.application.agent_runs.preparation import (
    AgentRunPreparationService,
    ProviderUnavailableError,
    prepare_owned,
)
from morrow.bootstrap import CREDENTIAL_STORE_ENV, build_application, build_session_application
from morrow.core.agent_runs import ProviderCapabilities, ProviderRuntimeSnapshot
from morrow.core.credentials import CredentialAccessError
from morrow.core.domain import AgentRunSnapshot
from morrow.core.local_tools import CommandRequest, TrackedLifecycle
from morrow.runtime.policy import load_runtime_policy
from morrow.services.bash_execution import _read, _start, _stop
from morrow.services.files import WorkspaceFileService, WorkspacePathResolver
from morrow.services.process import PreparedBash, ProcessExecutionService
from morrow.services.tracked_process import TrackedProcessError, TrackedProcessRegistry


def _application(tmp_path, monkeypatch, *, source="file"):
    monkeypatch.delenv("MORROW_DEMO_API_KEY", raising=False)
    app = build_application(
        state_root=tmp_path / "state", credentials=MemoryCredentialStore(source=source)
    )
    constructions = []

    def create(config, credential):
        constructions.append((config, credential))
        return ScriptedModelProvider([["prepared answer"]])

    app.registry.register("fake-adapter", create, capabilities=ProviderCapabilities())
    service = app.provider_service
    service.add_provider(
        "demo", adapter_id="fake-adapter", base_url="https://example.test", secret="keyring-value"
    )
    service.add_model("demo", "model")
    service.use_model("demo", "model")
    return app, constructions


def _preparation(app):
    service = app.provider_service
    return AgentRunPreparationService(
        global_store=app.global_store,
        registry=app.registry,
        agent_policy=load_runtime_policy().agent_run,
        credential_source_resolver=service.resolve_run_credential,
        offload_credentials=app.credential_backend == "keyring",
        frozen_credential_resolver=service.resolve_frozen_credential,
        estimate_request_chars=estimate_request_chars,
        tool_factory=lambda policy: None,
    )


def _snapshot(prepared):
    return AgentRunSnapshot(
        profile=None,
        model=prepared.model,
        provider_id=prepared.model.provider_id,
        source_revisions=(),
        run_policy_digest=prepared.spec.run_policy_digest,
        tool_schema_digest=prepared.spec.tool_schema_digest,
        permission_profile_digest=prepared.spec.tool_schema_digest,
        runtime_instance_id="instance-fixture",
        provider_runtime=prepared.spec.provider_runtime,
        run_policy=prepared.run_policy,
    )


@pytest.mark.parametrize("env_only", [False, True])
def test_environment_source_survives_snapshot_roundtrip_and_fails_closed(
    tmp_path, monkeypatch, env_only
):
    app, constructions = _application(tmp_path, monkeypatch)
    service = app.provider_service
    if env_only:
        service._commit(
            service.list(),
            lambda config: config.model_copy(
                update={
                    "providers": {
                        "demo": config.providers["demo"].model_copy(update={"credential_ref": None})
                    }
                }
            ),
        )
    monkeypatch.setenv("MORROW_DEMO_API_KEY", "environment-value")
    preparation = _preparation(app)
    snapshot = _snapshot(preparation.prepare_new())
    assert constructions[-1][1] == "environment-value"
    assert snapshot.provider_runtime.credential_source == "environment"
    assert snapshot.provider_runtime.credential_ref is None

    serialized = snapshot.model_dump_json()
    for value in ("keyring-value", "environment-value"):
        assert value not in serialized
        assert hashlib.sha256(value.encode()).hexdigest() not in serialized
    restored = AgentRunSnapshot.model_validate_json(serialized)
    assert preparation.rehydrate(restored).owns_provider is True
    assert constructions[-1][1] == "environment-value"

    # The named source may rotate its value, but never silently changes to Keyring.
    monkeypatch.setenv("MORROW_DEMO_API_KEY", "rotated-environment-value")
    preparation.rehydrate(restored)
    assert constructions[-1][1] == "rotated-environment-value"
    monkeypatch.delenv("MORROW_DEMO_API_KEY")
    with pytest.raises(ProviderUnavailableError):
        preparation.rehydrate(restored)


@pytest.mark.parametrize("source", ["file", "keyring"])
def test_persistent_snapshots_ignore_later_environment_and_reject_missing_source(
    tmp_path, monkeypatch, source
):
    app, constructions = _application(tmp_path, monkeypatch, source=source)
    preparation = _preparation(app)
    prepared = preparation.prepare_new()
    assert prepared.owns_provider is True
    snapshot = _snapshot(prepared)
    assert snapshot.provider_runtime.credential_source == source
    assert snapshot.provider_runtime.credential_ref is not None
    monkeypatch.setenv("MORROW_DEMO_API_KEY", "later-environment-value")
    preparation.rehydrate(snapshot)
    assert constructions[-1][1] == "keyring-value"

    # Missing credential_source is rejected outright (zero backend access).
    missing_source = snapshot.model_dump(mode="json")
    missing_source["provider_runtime"].pop("credential_source")
    with pytest.raises(ValidationError):
        AgentRunSnapshot.model_validate(missing_source)

    # Contradictory combinations are rejected at model validation time.
    env_with_ref = snapshot.model_dump(mode="json")
    env_with_ref["provider_runtime"]["credential_source"] = "environment"
    with pytest.raises(ValidationError):
        AgentRunSnapshot.model_validate(env_with_ref)

    persistent_without_ref = snapshot.model_dump(mode="json")
    persistent_without_ref["provider_runtime"]["credential_ref"] = None
    with pytest.raises(ValidationError):
        AgentRunSnapshot.model_validate(persistent_without_ref)


def test_frozen_credential_source_requires_valid_non_sensitive_identity(tmp_path, monkeypatch):
    app, _ = _application(tmp_path, monkeypatch)
    frozen = _preparation(app).prepare_new().spec.provider_runtime.model_dump(mode="json")
    for invalid in (None, "", "secret-value"):
        with pytest.raises(ValidationError):
            ProviderRuntimeSnapshot.model_validate({**frozen, "credential_source": invalid})
    with pytest.raises(ValidationError):
        ProviderRuntimeSnapshot.model_validate({**frozen, "credential_ref": None})


@pytest.mark.parametrize(
    ("run_source", "restart_source"), [("keyring", "file"), ("file", "keyring")]
)
def test_backend_mismatch_on_rehydrate_performs_zero_reads_on_both_backends(
    tmp_path, monkeypatch, run_source, restart_source
):
    calls: list[tuple[str, str]] = []

    class RecordingStore(MemoryCredentialStore):
        def get(self, ref: str) -> str | None:
            calls.append((self.source, ref))
            return super().get(ref)

    orig_store = RecordingStore(source=run_source)
    monkeypatch.delenv("MORROW_DEMO_API_KEY", raising=False)
    app = build_application(state_root=tmp_path / "state", credentials=orig_store)
    app.registry.register(
        "fake-adapter",
        lambda _cfg, _cred: ScriptedModelProvider([["ok"]]),
        capabilities=ProviderCapabilities(),
    )
    app.provider_service.add_provider(
        "demo", adapter_id="fake-adapter", base_url="https://example.test", secret="stored-secret"
    )
    app.provider_service.add_model("demo", "model")
    app.provider_service.use_model("demo", "model")
    snapshot = _snapshot(_preparation(app).prepare_new())
    assert snapshot.provider_runtime.credential_source == run_source
    calls.clear()

    other_store = RecordingStore(source=restart_source)
    restarted = build_application(state_root=tmp_path / "state", credentials=other_store)
    restarted.registry.register(
        "fake-adapter",
        lambda _cfg, _cred: ScriptedModelProvider([["ok"]]),
        capabilities=ProviderCapabilities(),
    )
    # Later environment value must NOT rescue a mismatched persistent snapshot.
    monkeypatch.setenv("MORROW_DEMO_API_KEY", "later-env-secret")
    with pytest.raises(ProviderUnavailableError, match=run_source):
        _preparation(restarted).rehydrate(snapshot)
    assert calls == []


def test_backend_selection_priority_invalid_values_and_corrupt_config(tmp_path, monkeypatch):
    import sys

    state_root = tmp_path / "state"

    # 1. Explicit falsy injected object wins over MORROW_CREDENTIAL_STORE.
    class FalsyStore(MemoryCredentialStore):
        def __bool__(self) -> bool:
            return False

    falsy = FalsyStore(source="file")
    monkeypatch.setenv(CREDENTIAL_STORE_ENV, "invalid-must-be-ignored")
    app_injected = build_application(state_root=state_root, credentials=falsy)
    assert app_injected.credentials is falsy
    assert app_injected.credential_backend == "file"
    assert app_injected.credential_env_override is False

    # 2. Invalid or empty MORROW_CREDENTIAL_STORE fails without echoing raw input.
    for bad in ("", "sqlite", "FILE", "secret-input-marker"):
        monkeypatch.setenv(CREDENTIAL_STORE_ENV, bad)
        with pytest.raises(CredentialAccessError) as caught:
            build_application(state_root=state_root)
        assert caught.value.code == "invalid_configuration"
        assert "secret-input-marker" not in caught.value.message

    # 3. Valid MORROW_CREDENTIAL_STORE overrides GlobalConfig.credential_store.
    monkeypatch.delenv(CREDENTIAL_STORE_ENV, raising=False)
    state_root.mkdir(parents=True, exist_ok=True)
    (state_root / "config.yaml").write_text(
        "schema_version: 2\nrevision: 1\ncredential_store: keyring\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(CREDENTIAL_STORE_ENV, "file")
    monkeypatch.delitem(sys.modules, "keyring", raising=False)
    overridden = build_application(state_root=state_root)
    assert overridden.credentials.source == "file"
    assert overridden.credential_backend == "file"
    assert overridden.credential_env_override is True
    assert "keyring" not in sys.modules

    # 4. GlobalConfig.credential_store: file is used when env var is absent.
    monkeypatch.delenv(CREDENTIAL_STORE_ENV, raising=False)
    (state_root / "config.yaml").write_text(
        "schema_version: 2\nrevision: 1\ncredential_store: file\n",
        encoding="utf-8",
    )
    from_config = build_application(state_root=state_root)
    assert from_config.credentials.source == "file"
    assert from_config.credential_env_override is False

    # 5. Explicit null or invalid credential_store in config.yaml makes config CORRUPT
    #    and attaches fail-closed placeholder instead of writing to default file.
    for bad_yaml in (
        "schema_version: 2\nrevision: 1\ncredential_store: null\n",
        "schema_version: 2\nrevision: 1\ncredential_store: invalid\n",
    ):
        (state_root / "config.yaml").write_text(bad_yaml, encoding="utf-8")
        broken = build_application(state_root=state_root)
        assert broken.credential_backend is None
        with pytest.raises(CredentialAccessError) as err:
            broken.credentials.get("provider:demo:1")
        assert err.value.code == "unavailable"
        with pytest.raises(CredentialAccessError):
            broken.credentials.set("provider:demo:1", "secret")
        assert not (state_root / "credentials.json").exists()

    # 6. Env override on corrupt config selects backend for reads but does not bypass write lock.
    monkeypatch.setenv(CREDENTIAL_STORE_ENV, "file")
    env_on_corrupt = build_application(state_root=state_root)
    assert env_on_corrupt.credentials.source == "file"
    assert env_on_corrupt.credential_env_override is True
    with pytest.raises(ValueError, match="全局配置不可用"):
        env_on_corrupt.provider_service.add_provider(
            "demo", adapter_id="openai-compatible", base_url="https://example.test", secret="x"
        )
    assert not (state_root / "credentials.json").exists()


async def test_provider_removal_preserves_durable_snapshot_credential(tmp_path, monkeypatch):
    app, constructions = _application(tmp_path, monkeypatch)
    project = tmp_path / "project"
    project.mkdir()
    identity = app.workspace_service.confirm(app.workspace_service.resolve(project))
    session_app = build_session_application(app, identity)
    try:
        await session_app.orchestrator.dispatch("freeze this run")
        snapshot = session_app.persistence.get_open_run_snapshot()
        assert snapshot is not None
        assert snapshot.provider_runtime.credential_source == "file"
        frozen_ref = snapshot.provider_runtime.credential_ref
        app.provider_service.add_provider(
            "next", adapter_id="fake-adapter", base_url="https://example.test", secret="next-value"
        )
        app.provider_service.add_model("next", "model")
        app.provider_service.use_model("next", "model")
        app.provider_service.remove_provider("demo")
        assert "demo" not in app.provider_service.list().providers
        assert app.credentials.get(frozen_ref.ref) == "keyring-value"
        _preparation(app).rehydrate(snapshot)
        assert constructions[-1][1] == "keyring-value"
    finally:
        session_app.persistence.store_session.close()


class _CapturedAdapter(HostProcessAdapter):
    """No OS process: exercise startup binding, ownership and both output channels."""

    async def spawn(self, **kwargs):
        stdout = _CursorBuffer(kwargs["output_limit"])
        stderr = _CursorBuffer(kwargs["output_limit"])
        stdout.add(b"old-environment-secret new-keyring-secret\n")
        stderr.add(b"old-environment-secret new-keyring-secret\n")
        return SimpleNamespace(
            stdout=stdout,
            stderr=stderr,
            process=SimpleNamespace(pid=12345, returncode=0),
        )


@pytest.mark.parametrize(
    ("lifecycle", "poll_task"),
    [(TrackedLifecycle.ACCEPTANCE, "next-task"), (TrackedLifecycle.TASK, "original-task")],
)
@pytest.mark.parametrize("operation", ["poll", "stop"])
async def test_tracked_output_retains_startup_secret_when_runtime_redactor_changes(
    tmp_path, monkeypatch, lifecycle, poll_task, operation
):
    monkeypatch.setattr("morrow.services.tracked_process._group_alive", lambda pid: False)
    files = WorkspaceFileService(WorkspacePathResolver(tmp_path))
    registry = TrackedProcessRegistry()
    original = ProcessExecutionService(
        files,
        adapter=_CapturedAdapter(),
        tracked=registry,
        secrets=("old-environment-secret",),
    )
    prepared = PreparedBash(
        action="start",
        plan=original.preflight(CommandRequest(shell="printf fixture")),
        lifecycle=lifecycle,
    )
    execution_id = await _start(
        original, prepared, session_id="session", task_id="original-task", run_id="original-run"
    )
    replacement = ProcessExecutionService(files, tracked=registry, secrets=("new-keyring-secret",))
    arguments = dict(session_id="session", task_id=poll_task, offset=0, stderr_offset=0, limit=4096)
    if operation == "poll":
        view = _read(replacement, execution_id, **arguments)
    else:
        view = await _stop(replacement, execution_id, **arguments)
    for output in (view.stdout, view.stderr):
        assert output == "<redacted> <redacted>\n"
    assert view.output_offset == len(b"old-environment-secret new-keyring-secret\n")
    assert view.stderr_offset == view.output_offset
    execution = registry._items[execution_id]
    assert "old-environment-secret" not in repr(execution)
    # A raw cursor inside the original secret remains safe after replacement,
    # even when the requested page is too short to contain the whole value.
    tiny = _read(
        replacement,
        execution_id,
        session_id="session",
        task_id=poll_task,
        offset=7,
        stderr_offset=7,
        limit=1,
    )
    assert tiny.stdout == tiny.stderr == "<redacted>"
    assert tiny.output_offset == tiny.stderr_offset == len(b"old-environment-secret")
    with pytest.raises(TrackedProcessError, match="其他任务或会话"):
        registry.read(
            execution_id,
            session_id="other-session",
            task_id=poll_task,
            offset=0,
            stderr_offset=0,
            limit=4096,
            redactor=replacement.redactor,
        )
    if lifecycle is TrackedLifecycle.TASK:
        with pytest.raises(TrackedProcessError, match="其他任务或会话"):
            registry.read(
                execution_id,
                session_id="session",
                task_id="other-task",
                offset=0,
                stderr_offset=0,
                limit=4096,
                redactor=replacement.redactor,
            )


async def test_owned_provider_closes_client_while_injected_runtime_keeps_it(tmp_path, monkeypatch):
    app, _ = _application(tmp_path, monkeypatch)
    preparation = _preparation(app)

    class Client:
        closed = 0

        async def close(self):
            self.closed += 1

    client = Client()
    provider = OpenAICompatibleProvider("https://example.test", "fixture-value")
    provider._client = client
    owned = replace(preparation.prepare_new(), provider=provider)
    shared = replace(owned, owns_provider=False)
    preparation.injected = shared
    monkeypatch.setattr(preparation.global_store, "load", lambda: SimpleNamespace(value=None))
    borrowed = preparation.prepare_new()
    assert borrowed is shared
    await borrowed.aclose()
    assert client.closed == 0
    await owned.aclose()
    await owned.aclose()
    assert client.closed == 1
    assert provider._client is None


@pytest.mark.parametrize("failure", ["mcp", "computer"])
async def test_owned_provider_closes_even_when_other_run_resource_cleanup_fails(
    tmp_path, monkeypatch, failure
):
    app, _ = _application(tmp_path, monkeypatch)
    cleaned = []

    async def close_mcp():
        cleaned.append("mcp")
        if failure == "mcp":
            raise RuntimeError("mcp cleanup failed")

    async def close_computer():
        cleaned.append("computer")
        if failure == "computer":
            raise RuntimeError("computer cleanup failed")

    async def close_provider():
        cleaned.append("provider")

    owned = replace(
        _preparation(app).prepare_new(),
        provider=SimpleNamespace(aclose=close_provider),
        mcp_run=SimpleNamespace(pool=SimpleNamespace(close=close_mcp)),
        computer_run=SimpleNamespace(aclose=close_computer),
    )
    with pytest.raises(RuntimeError, match="cleanup failed"):
        await owned.aclose()
    assert cleaned == ["mcp", "computer", "provider"]


async def test_keyring_preparation_rechecks_revision_and_recovers_exact_reference(
    tmp_path, monkeypatch
):
    import asyncio
    import threading

    app, constructions = _application(tmp_path, monkeypatch, source="keyring")
    prep = _preparation(app)
    original = prep.prepare_new()
    snapshot = _snapshot(original)
    await original.aclose()
    entered, release = threading.Event(), threading.Event()
    owner = threading.get_ident()
    reads = []
    get = app.credentials.get

    def blocked(ref):
        reads.append((ref, threading.get_ident()))
        entered.set()
        assert release.wait(timeout=5)
        return get(ref)

    monkeypatch.setattr(app.credentials, "get", blocked)
    pending = asyncio.create_task(prepare_owned(prep.prepare_new, preparation=prep))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        app.provider_service.configure_saved("demo", secret="replacement")
    finally:
        release.set()
    with pytest.raises(ProviderUnavailableError, match="configuration changed"):
        await pending
    assert len(constructions) == 1
    restored = await prepare_owned(prep.rehydrate, snapshot, preparation=prep)
    try:
        assert len(reads) == 2
        assert all(
            ref == snapshot.provider_runtime.credential_ref.ref and tid != owner
            for ref, tid in reads
        )
        assert constructions[-1][1] == "keyring-value"
    finally:
        await restored.aclose()

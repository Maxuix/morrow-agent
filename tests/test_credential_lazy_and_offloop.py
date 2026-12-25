"""Step 4 regressions: lazy startup, single read, file/keyring isolation, off-loop I/O."""

from __future__ import annotations

import asyncio
import sys
import threading

import pytest
from typer.testing import CliRunner

from fixtures.core_api_client import CoreApiVerificationClient
from fixtures.credentials import MemoryCredentialStore
from fixtures.testing import ScriptedModelProvider
from morrow.adapters.credentials.file import FileCredentialStore
from morrow.bootstrap import build_application, build_session_application
from morrow.core.agent_runs import AgentDefinitionRef, ProviderCapabilities
from morrow.core.models import (
    CredentialRef,
    ModelRef,
    ProviderConfig,
    ProviderModelConfig,
)
from morrow.core.workflows.definitions import WorkflowBudget
from morrow.interfaces.cli import app as cli_app
from morrow.server.app import create_asgi_app
from morrow.server.composition import build_server_context, make_context_builder
from morrow.server.host import CoreHost
from test_mcp_control import _definition as _mcp_definition
from test_stage7_serial_scheduler import (
    MODEL,
    ScriptBank,
    agent_source,
    pair_source,
)
from test_stage8_core_api import wait_for_run


class _FailOnReadStore(MemoryCredentialStore):
    def get(self, ref: str) -> str | None:
        raise AssertionError(f"unexpected credential read for {ref}")


class _CountingStore(MemoryCredentialStore):
    def __init__(self, *, source="file") -> None:
        super().__init__(source=source)
        self.reads: list[str] = []

    def get(self, ref: str) -> str | None:
        self.reads.append(ref)
        return super().get(ref)


class _BlockingKeyringStore(MemoryCredentialStore):
    """Event-gated keyring double that blocks until the test releases it."""

    def __init__(self, entered: threading.Event, release: threading.Event) -> None:
        super().__init__(source="keyring")
        self.entered = entered
        self.release = release
        self.read_threads = []
        self.reads: list[str] = []

    def get(self, ref: str) -> str | None:
        self.reads.append(ref)
        self.read_threads.append(threading.get_ident())
        self.entered.set()
        if not self.release.wait(timeout=5.0):
            raise AssertionError("blocking keyring fixture was not released")
        return super().get(ref)


def _seed_provider(app, *, provider_id="demo", model_id="m1", secret="fixture-secret-val"):
    ref = CredentialRef(ref=f"provider:{provider_id}:1")
    app.credentials.set(ref.ref, secret)
    app.global_store.update(
        lambda value: value.model_copy(
            update={
                "providers": {
                    **value.providers,
                    provider_id: ProviderConfig(
                        adapter="fake-adapter",
                        base_url="https://api.example.test/v1",
                        credential_ref=ref,
                        models={model_id: ProviderModelConfig(api_model_id=model_id)},
                    ),
                },
                "active_model": ModelRef(provider_id=provider_id, model_id=model_id),
            }
        )
    )
    return ref


async def test_startup_catalog_help_and_model_list_perform_zero_credential_reads(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("MORROW_DEMO_API_KEY", raising=False)
    monkeypatch.delenv("MORROW_OTHER_API_KEY", raising=False)
    store = _FailOnReadStore(source="file")
    state_root = tmp_path / "state"
    ws = tmp_path / "ws"
    ws.mkdir()

    app = build_application(state_root=state_root, credentials=store)
    app.registry.register(
        "fake-adapter",
        lambda _cfg, _cred: ScriptedModelProvider([["ok"]]),
        capabilities=ProviderCapabilities(),
    )
    _seed_provider(app, provider_id="demo", model_id="m1")
    other_ref = CredentialRef(ref="provider:other:1")
    app.global_store.update(
        lambda value: value.model_copy(
            update={
                "providers": {
                    **value.providers,
                    "other": ProviderConfig(
                        adapter="fake-adapter",
                        base_url="https://other.example.test/v1",
                        credential_ref=other_ref,
                        models={"m2": ProviderModelConfig(api_model_id="m2")},
                    ),
                }
            }
        )
    )

    # 1. Direct build_server_context performs zero backend reads.
    identity = app.workspace_service.confirm(app.workspace_service.resolve(ws))
    ctx = build_server_context(app, identity)
    ctx.close()

    # 2. Idle Core startup + lightweight catalog queries + credential write perform zero reads.
    host = CoreHost(make_context_builder(app, identity))
    try:
        host.start()
        client = CoreApiVerificationClient(create_asgi_app(host, auth_token="tok"), token="tok")
        meta = await client.get("/v1/meta")
        assert meta.status == 200
        settings = await client.get("/v1/providers")
        assert settings.status == 200, settings.body
        data = settings.json()
        assert data["credential_store"] == {"backend": "file", "env_override": False}
        by_id = {row["provider_id"]: row for row in data["providers"]}
        assert by_id["demo"]["credential_status"] == "unchecked"
        assert by_id["other"]["credential_status"] == "unchecked"

        monkeypatch.setenv("MORROW_DEMO_API_KEY", "env-fixture-key")
        cat = await client.get("/v1/catalog/providers")
        assert cat.status == 200
        cat_by_id = {row["provider_id"]: row for row in cat.json()["providers"]}
        assert cat_by_id["demo"]["credential_status"] == "available"
        assert cat_by_id["other"]["credential_status"] == "unchecked"

        monkeypatch.delenv("MORROW_DEMO_API_KEY")
        # Saving a credential does not trigger a discarded full catalog read.
        saved = await client.post(
            "/v1/providers/other/credentials",
            {"expected_revision": data["revision"], "secret": "new-other-secret"},
        )
        assert saved.status == 200, saved.body
        assert saved.json() == {"saved": True}
    finally:
        host.stop()

    # 3. CLI --help and model list perform zero backend reads.
    runner = CliRunner()
    assert runner.invoke(cli_app, ["--help"]).exit_code == 0
    monkeypatch.setenv("MORROW_STATE_ROOT", str(state_root))
    listed = runner.invoke(cli_app, ["model", "list"])
    assert listed.exit_code == 0


async def test_session_construction_reads_credential_once_and_load_skips_unrelated_candidates(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("MORROW_DEMO_API_KEY", raising=False)
    monkeypatch.delenv("MORROW_OTHER_API_KEY", raising=False)
    store = _CountingStore(source="file")
    ws = tmp_path / "ws"
    ws.mkdir()
    app = build_application(state_root=tmp_path / "state", credentials=store)
    app.registry.register(
        "fake-adapter",
        lambda _cfg, _cred: ScriptedModelProvider([["ok"]]),
        capabilities=ProviderCapabilities(),
    )
    demo_ref = _seed_provider(app, provider_id="demo", model_id="m1", secret="single-read-secret")
    other_ref = CredentialRef(ref="provider:other:1")
    app.global_store.update(
        lambda value: value.model_copy(
            update={
                "providers": {
                    **value.providers,
                    "other": ProviderConfig(
                        adapter="fake-adapter",
                        base_url="https://other.example.test/v1",
                        credential_ref=other_ref,
                        models={"m2": ProviderModelConfig(api_model_id="m2")},
                    ),
                }
            }
        )
    )
    identity = app.workspace_service.confirm(app.workspace_service.resolve(ws))
    session_app = build_session_application(app, identity)
    try:
        assert store.reads == [demo_ref.ref]
        redacted, _names, _count = session_app.process.redactor.redact(b"echo single-read-secret")
        assert redacted == "echo <redacted>"
    finally:
        session_app.persistence.store_session.close()

    # In lazy server composition, load() resolves ONLY effective.model (no candidate fallback loop).
    store.reads.clear()
    store.delete(demo_ref.ref)
    host = CoreHost(make_context_builder(app, identity))
    try:
        host.start()

        def try_load():
            with pytest.raises(Exception, match="Configure an available Provider model"):
                host.context.products._load()

        await host.execute_query(try_load)
        assert store.reads == [demo_ref.ref]
        assert other_ref.ref not in store.reads
    finally:
        host.stop()


async def test_file_mode_with_interrupted_keyring_workflow_never_imports_keyring(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("MORROW_FAKE_PROVIDER_API_KEY", raising=False)
    monkeypatch.delitem(sys.modules, "keyring", raising=False)
    ws = tmp_path / "workspace"
    ws.mkdir()
    state_root = tmp_path / "state-root"

    # Seed an unfinished run frozen on keyring source.
    keyring_store = MemoryCredentialStore(source="keyring")
    app1 = build_application(state_root=state_root, credentials=keyring_store)
    bank = ScriptBank([["session composition"], ["node answer"]])
    app1.registry.register("fake-adapter", bank, capabilities=ProviderCapabilities())
    ref = CredentialRef(ref="provider:fake-provider:test", version=1)
    keyring_store.set(ref.ref, "keyring-secret")
    app1.global_store.update(
        lambda value: value.model_copy(
            update={
                "providers": {
                    "fake-provider": ProviderConfig(
                        adapter="fake-adapter",
                        base_url="https://api.example.test/v1",
                        credential_ref=ref,
                        models={"m1": ProviderModelConfig(api_model_id="m1")},
                    )
                },
                "active_model": MODEL,
            }
        )
    )
    identity = app1.workspace_service.confirm(app1.workspace_service.resolve(ws))
    host1 = CoreHost(make_context_builder(app1, identity))
    try:
        host1.start()

        def publish():
            ctx = host1.context
            ctx.management.create_agent_source(
                agent_source(definition_id="a1"), expected_source_revision=0
            )
            version = ctx.management.publish_agent(
                "a1", expected_head_revision=0, command_id="cmd_pa"
            )
            agent_ref = AgentDefinitionRef(
                definition_id=version.source.definition_id,
                version_id=version.version_id,
                content_hash=version.content_hash,
            )
            ctx.management.create_workflow_source(
                pair_source(
                    agent_ref,
                    budget=WorkflowBudget(
                        max_agent_generation_requests=2,
                        default_node_max_agent_generation_requests=2,
                        admission_timeout_seconds=300,
                        max_concurrency=1,
                    ),
                ),
                expected_source_revision=0,
            )
            pub = ctx.management.publish_workflow(
                "pipeline", expected_head_revision=0, command_id="cmd_pw"
            )
            return pub.revision.workflow_revision_id

        rev_id = await host1.execute_command(publish)
        client1 = CoreApiVerificationClient(create_asgi_app(host1, auth_token="tok"), token="tok")
        await host1.execute_query(
            lambda: setattr(host1.context.workflow_drivers, "reconcile", lambda *_: False)
        )
        ses = (await client1.post("/v1/sessions", {})).json()["result"]["session"]
        task = (await client1.post("/v1/tasks", {"session_id": ses["session_id"]})).json()[
            "result"
        ]["task"]
        started = await client1.post(
            "/v1/workflow-runs",
            {
                "workflow_definition_id": "pipeline",
                "workflow_revision_id": rev_id,
                "session_id": ses["session_id"],
                "root_task_run_id": task["task_run_id"],
                "expected_root_row_version": task["row_version"],
                "objective": "interrupted keyring task",
                "command_id": "cmd_start",
            },
        )
        assert started.status == 200, started.body
        run_id = started.json()["result"]["run"]["workflow_run_id"]
    finally:
        host1.stop()

    # Restart in pure FileCredentialStore mode; no keyring import or file read on mismatch.
    file_app = build_application(
        state_root=state_root,
        credentials=FileCredentialStore(state_root),
    )
    file_app.registry.register(
        "fake-adapter",
        lambda _cfg, _cred: ScriptedModelProvider([["never"]]),
        capabilities=ProviderCapabilities(),
    )
    host2 = CoreHost(make_context_builder(file_app, identity))
    try:
        host2.start()
        client = CoreApiVerificationClient(create_asgi_app(host2, auth_token="tok"), token="tok")
        assert (await client.get("/v1/meta")).status == 200
        assert "keyring" not in sys.modules
        assert not (state_root / "credentials.json").exists()
        assert run_id
    finally:
        host2.stop()


async def test_blocking_keyring_stays_off_core_loop_for_probe_mcp_and_reconcile(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("MORROW_FAKE_PROVIDER_API_KEY", raising=False)
    entered = threading.Event()
    release = threading.Event()
    blocking_store = _BlockingKeyringStore(entered, release)
    ws = tmp_path / "workspace"
    ws.mkdir()
    state_root = tmp_path / "state-root"
    app = build_application(state_root=state_root, credentials=blocking_store)
    app.registry.register(
        "fake-adapter",
        lambda _cfg, _cred: ScriptedModelProvider([["probe ok"]]),
        capabilities=ProviderCapabilities(),
    )
    ref = CredentialRef(ref="provider:fake-provider:test", version=1)
    blocking_store.set(ref.ref, "keyring-probe-secret")
    app.global_store.update(
        lambda value: value.model_copy(
            update={
                "providers": {
                    "fake-provider": ProviderConfig(
                        adapter="fake-adapter",
                        base_url="https://api.example.test/v1",
                        credential_ref=ref,
                        models={"m1": ProviderModelConfig(api_model_id="m1")},
                    )
                },
                "active_model": MODEL,
            }
        )
    )
    identity = app.workspace_service.confirm(app.workspace_service.resolve(ws))
    host = CoreHost(make_context_builder(app, identity))
    try:
        host.start()
        client = CoreApiVerificationClient(create_asgi_app(host, auth_token="tok"), token="tok")

        # 1. Explicit Provider probe blocks keyring read off-loop while /v1/meta responds.
        probe_task = asyncio.create_task(
            client.post("/v1/providers/fake-provider/test", {"expected_revision": 1})
        )
        assert await asyncio.to_thread(entered.wait, 5.0)
        assert (await client.get("/v1/meta")).status == 200
        release.set()
        probe_reply = await probe_task
        assert probe_reply.status == 200, probe_reply.body

        async def save_off_loop(path, body):
            entered.clear()
            release.clear()
            original = blocking_store.set

            def save(ref, secret):
                entered.set()
                if not release.wait(timeout=5.0):
                    raise AssertionError("Core loop did not respond while saving")
                original(ref, secret)

            with monkeypatch.context() as patch:
                patch.setattr(blocking_store, "set", save)
                task = asyncio.create_task(client.post(path, body))
                try:
                    assert await asyncio.to_thread(entered.wait, 5.0)
                    assert (await client.get("/v1/meta")).status == 200
                finally:
                    release.set()
                return await task

        catalog = (await client.get("/v1/providers")).json()
        reply = await save_off_loop(
            "/v1/providers/fake-provider/credentials",
            {"expected_revision": catalog["revision"], "secret": "replacement-fixture"},
        )
        assert reply.status == 200

        # 2. MCP detail query blocks keyring read off-loop while /v1/meta responds.
        mcp_def = _mcp_definition().model_dump(mode="json")
        current = (await client.get("/v1/mcp-management?scope=workspace")).json()
        added = await client.post(
            "/v1/mcp-actions",
            {
                "action": "add",
                "scope": "workspace",
                "server_id": "mcp_fake",
                "command_id": "cmd_mcp_add",
                "expected_revision": current["revision"],
                "expected_digest": current["digest"],
                "confirmed": True,
                "definition": mcp_def,
                "environment_names": ["SERVICE_TOKEN"],
            },
        )
        assert added.status == 200, added.body
        saved = await save_off_loop(
            "/v1/mcp-credentials",
            {
                "scope": "workspace",
                "server_id": "mcp_fake",
                "environment_name": "SERVICE_TOKEN",
                "expected_server_revision": 1,
                "secret": "mcp-secret",
            },
        )
        assert saved.status == 200, saved.body

        entered.clear()
        release.clear()
        detail_task = asyncio.create_task(client.get("/v1/mcp-management?identity=mcp_fake"))
        assert await asyncio.to_thread(entered.wait, 5.0)
        assert (await client.get("/v1/meta")).status == 200
        release.set()
        detail = await detail_task
        assert detail.status == 200, detail.body
        assert detail.json()["credentials"] == [{"name": "SERVICE_TOKEN", "available": True}]

        # 2b. MCP refresh resolves credentials off-loop while /v1/meta responds.
        entered.clear()
        release.clear()
        latest_mcp = (await client.get("/v1/mcp-management?scope=workspace")).json()
        refreshed = await client.post(
            "/v1/mcp-actions",
            {
                "action": "refresh",
                "scope": "workspace",
                "server_id": "mcp_fake",
                "command_id": "cmd_mcp_refresh_offloop",
                "expected_revision": latest_mcp["revision"],
                "expected_digest": latest_mcp["digest"],
                "confirmed": True,
            },
        )
        assert refreshed.status == 200, refreshed.body
        assert await asyncio.to_thread(entered.wait, 5.0)
        assert (await client.get("/v1/meta")).status == 200
        release.set()
        await host.execute_preparation(
            lambda: host.context.supervisor.wait_driver("mcp_cmd_mcp_refresh_offloop")
        )

        # 3. WorkflowDrivers.reconcile() blocks keyring read off-loop while /v1/meta responds.
        entered.clear()
        release.clear()

        def publish_for_reconcile():
            ctx = host.context
            ctx.management.create_agent_source(
                agent_source(definition_id="a1"), expected_source_revision=0
            )
            version = ctx.management.publish_agent(
                "a1", expected_head_revision=0, command_id="cmd_pa"
            )
            agent_ref = AgentDefinitionRef(
                definition_id=version.source.definition_id,
                version_id=version.version_id,
                content_hash=version.content_hash,
            )
            ctx.management.create_workflow_source(
                pair_source(
                    agent_ref,
                    budget=WorkflowBudget(
                        max_agent_generation_requests=2,
                        default_node_max_agent_generation_requests=2,
                        admission_timeout_seconds=300,
                        max_concurrency=1,
                    ),
                ),
                expected_source_revision=0,
            )
            pub = ctx.management.publish_workflow(
                "pipeline", expected_head_revision=0, command_id="cmd_pw"
            )
            return pub.revision.workflow_revision_id

        rev_id = await host.execute_command(publish_for_reconcile)
        ses = (await client.post("/v1/sessions", {})).json()["result"]["session"]
        task = (await client.post("/v1/tasks", {"session_id": ses["session_id"]})).json()["result"][
            "task"
        ]
        # Suppress automatic reconcile during start so we invoke reconcile explicitly below.
        orig_reconcile = await host.execute_query(lambda: host.context.workflow_drivers.reconcile)
        await host.execute_query(
            lambda: setattr(host.context.workflow_drivers, "reconcile", lambda *_: False)
        )
        started = await client.post(
            "/v1/workflow-runs",
            {
                "workflow_definition_id": "pipeline",
                "workflow_revision_id": rev_id,
                "session_id": ses["session_id"],
                "root_task_run_id": task["task_run_id"],
                "expected_root_row_version": task["row_version"],
                "objective": "off-loop keyring reconcile",
                "command_id": "cmd_start_kr",
            },
        )
        assert started.status == 200, started.body
        run_id = started.json()["result"]["run"]["workflow_run_id"]
        await host.execute_query(
            lambda: setattr(host.context.workflow_drivers, "reconcile", orig_reconcile)
        )
        scheduled = await host.execute_query(
            lambda: host.context.workflow_drivers.reconcile(run_id)
        )
        assert scheduled is True
        assert await asyncio.to_thread(entered.wait, 5.0)
        assert (await client.get("/v1/meta")).status == 200
        release.set()
        await wait_for_run(client, run_id, "completed")
        core_thread = await host.execute_query(threading.get_ident)
        assert core_thread not in blocking_store.read_threads
    finally:
        release.set()
        host.stop()


async def test_keyring_session_and_turn_reads_do_not_block_core(tmp_path, monkeypatch):
    import test_stage8_core_api
    from fixtures.workflow_chat import send
    from test_stage8_chat_submission import new_session

    monkeypatch.delenv("MORROW_FAKE_PROVIDER_API_KEY", raising=False)
    entered, release = threading.Event(), threading.Event()
    store = _BlockingKeyringStore(entered, release)
    monkeypatch.setattr(test_stage8_core_api, "MemoryCredentialStore", lambda: store)
    fixture = test_stage8_core_api.ServerFixture(tmp_path)
    try:
        owner = await fixture.on_core(threading.get_ident)
        sid, path = await new_session(fixture)
        task = asyncio.create_task(send(fixture, sid, path, "first", "hello"))
        assert await asyncio.to_thread(entered.wait, 5)
        assert (await fixture.client.get("/v1/meta")).status == 200
        release.set()
        await task
        await send(fixture, sid, path, "next", "hello again")
        assert len(store.read_threads) == 3  # one session construction plus two AgentRuns
        assert owner not in store.read_threads
    finally:
        release.set()
        fixture.close()


async def test_keyring_unavailable_provider_waits_for_revision_change():
    from types import SimpleNamespace
    from unittest.mock import Mock

    from morrow.application.workflows.drivers import WorkflowDrivers
    from morrow.core.workflows.runs import WorkflowStatus
    from morrow.server.host import RunSupervisor

    run = SimpleNamespace(workflow_run_id="run", status=WorkflowStatus.RUNNING)
    revision = SimpleNamespace(revision=1)
    attempts = []

    async def stalled(*args, **kwargs):
        # Scheduler leaves the run open when a provider cannot be constructed.
        attempts.append(revision.revision)
        return run

    repo = SimpleNamespace(get_run=lambda *_: run, list_nodes=lambda *_: ())
    ctx = SimpleNamespace(
        workspace_id="ws",
        application=SimpleNamespace(
            credentials=MemoryCredentialStore(source="keyring"),
            global_store=SimpleNamespace(load=lambda: revision),
        ),
        supervisor=RunSupervisor(),
        chat=SimpleNamespace(streams=SimpleNamespace(changed=Mock())),
        journal=SimpleNamespace(workflows=repo),
        runtime=SimpleNamespace(scheduler=SimpleNamespace(recover=stalled)),
    )
    drivers = WorkflowDrivers(ctx)
    drivers.reconcile = Mock()

    def start():
        return drivers._finish_ensure_driver(
            run,
            origin="session",
            pristine=False,
            draining=False,
            finishing=False,
            pending_replan=False,
            can_settle_boundary=False,
            config_revision=revision.revision,
            ready=True,
            recovery_nodes=frozenset(),
            durable_nodes=frozenset(),
        )

    assert start()
    await ctx.supervisor.wait_driver("run")
    drivers.reconcile.assert_not_called()
    assert "run" in drivers.waiting_for_provider
    assert not start()
    revision.revision += 1
    assert start()
    await ctx.supervisor.wait_driver("run")
    assert attempts == [1, 2]

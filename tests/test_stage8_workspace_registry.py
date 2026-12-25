"""Real Core, one SQLite/journal owner across bounded workspace runtimes."""

import asyncio

import pytest

from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.interactions import InteractionRequest
from morrow.core.workflows.planning import PlanWorkflowRequest
from morrow.server.workspaces import MAX_WORKSPACE_RUNTIMES
from morrow.services.workspace import WorkspaceError, WorkspaceWriterLock
from test_stage8_core_api import ServerFixture
from test_workflow_task_planning import request


async def test_session_directory_leaves_other_workspace_lock_queue_and_plan_untouched(tmp_path):
    fixture = ServerFixture(tmp_path)
    try:

        def prepare():
            folder = tmp_path / "other"
            folder.mkdir()
            service = fixture.app.workspace_service
            identity = service.confirm(service.resolve(folder))
            registry = fixture.host.context.workspaces
            context = registry.get(identity.workspace_id)
            session_id = context.api.create_session(command_id="cmd_directory").value.session_id
            queued = InteractionRequest(client_message_id="queued", text="queued text")
            context.journal.interactions.insert(
                identity.workspace_id,
                session_id,
                queued,
                {},
                identity="int_queue",
                request_digest="request",
                binding_digest="binding",
            )
            operation = context.chat.planning.begin(
                PlanWorkflowRequest.model_validate(request(session_id))
            ).operation
            registry.unload(identity.workspace_id)
            return identity.workspace_id, session_id, operation

        workspace_id, session_id, operation = await fixture.on_core(prepare)
        journal = fixture.host.context.journal

        def facts():
            assert workspace_id not in fixture.host.context.workspaces.contexts
            return (
                journal.interactions.control(session_id),
                journal.workflows.planning.operation(
                    workspace_id, session_id, operation.planning_operation_id
                ),
            )

        before = await fixture.on_core(facts)
        path = f"/v1/workspaces/{workspace_id}/sessions"
        with WorkspaceWriterLock(fixture.app.data_root, workspace_id):
            for suffix in ("", "?archived=false", "?search=" + session_id):
                response = await fixture.client.get(path + suffix)
                assert response.status == 200, response.body
                assert response.json()["sessions"][0]["session_id"] == session_id
            with (
                pytest.raises(WorkspaceError),
                WorkspaceWriterLock(fixture.app.data_root, workspace_id),
            ):
                pytest.fail("directory read disturbed the other writer")
        assert (await fixture.client.get(path)).status == 200
        assert await fixture.on_core(facts) == before
        with WorkspaceWriterLock(fixture.app.data_root, workspace_id):
            pass
    finally:
        fixture.close()


async def test_registry_shared_owner_eviction_reload_and_writer_lock(tmp_path):
    fixture = ServerFixture(tmp_path)
    try:

        def exercise():
            registry = fixture.host.context.workspaces
            identities = []
            for i in range(MAX_WORKSPACE_RUNTIMES + 2):
                folder = tmp_path / f"project-{i}"
                folder.mkdir()
                service = fixture.app.workspace_service
                identity = service.confirm(service.resolve(folder))
                identities.append(identity)
                context = registry.get(identity.workspace_id)
                assert context.journal is registry.default.journal
                assert context.store_handle is registry.default.store_handle
                assert context.chat is not registry.default.chat
                context.api.create_session(session_id=f"ses_{i}", command_id=f"cmd_{i}")
                assert len(registry.contexts) <= MAX_WORKSPACE_RUNTIMES
            first = identities[0]
            assert first.workspace_id not in registry.contexts
            with WorkspaceWriterLock(fixture.app.data_root, first.workspace_id):
                with pytest.raises(ApplicationError, match="another writer"):
                    registry.get(first.workspace_id)
            restored = registry.get(first.workspace_id)
            assert restored.api.get_session("ses_0") is not None
            assert restored.api.get_session("ses_1") is None
            with pytest.raises(WorkspaceError):
                with WorkspaceWriterLock(fixture.app.data_root, first.workspace_id):
                    pass
            return identities

        identities = await fixture.on_core(exercise)
    finally:
        fixture.close()
    for identity in identities:
        with WorkspaceWriterLock(fixture.app.data_root, identity.workspace_id):
            pass


async def test_registry_active_subscription_prevents_unload(tmp_path):
    import asyncio

    fixture = ServerFixture(tmp_path)
    try:

        def load():
            folder = tmp_path / "second"
            folder.mkdir()
            service = fixture.app.workspace_service
            identity = service.confirm(service.resolve(folder))
            registry = fixture.host.context.workspaces
            context = registry.get(identity.workspace_id)
            context.api.create_session(session_id="ses_sub", command_id="cmd_sub")
            token, _ = context.chat.streams.subscribe("ses_sub", asyncio.get_running_loop())
            with pytest.raises(ApplicationError, match="in use"):
                registry.unload(identity.workspace_id)
            context.chat.streams.unsubscribe("ses_sub", token)
            registry.unload(identity.workspace_id)
            assert registry.get(identity.workspace_id).api.get_session("ses_sub") is not None

        await fixture.on_core(load)
    finally:
        fixture.close()


async def test_registry_refuses_to_unload_while_background_work_is_owned(tmp_path):
    import asyncio

    fixture = ServerFixture(tmp_path)
    try:

        async def exercise():
            folder = tmp_path / "in-use"
            folder.mkdir()
            service = fixture.app.workspace_service
            identity = service.confirm(service.resolve(folder))
            registry = fixture.host.context.workspaces
            context = registry.get(identity.workspace_id)
            job = asyncio.create_task(asyncio.Event().wait())
            context.chat.planning.jobs["test"] = job
            with pytest.raises(ApplicationError, match="in use"):
                registry.unload(identity.workspace_id)
            await context.chat.shutdown()
            assert job.cancelled()
            del context.chat.planning.jobs["test"]

            runs = []
            entered = asyncio.Event()
            stopped = asyncio.Event()

            async def wake():
                runs.append("wrun_test")
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    stopped.set()

            assert context.supervisor.schedule("wake", "wrun_test", wake)
            await entered.wait()
            assert context.supervisor.schedule("wake", "wrun_test", wake)
            with pytest.raises(ApplicationError, match="in use"):
                registry.unload(identity.workspace_id)
            await context.supervisor.shutdown()
            assert stopped.is_set() and runs == ["wrun_test"]
            registry.unload(identity.workspace_id)

        await fixture.host.execute_preparation(exercise)
    finally:
        fixture.close()


async def test_two_workspaces_have_scoped_history_and_default_compatibility(tmp_path):
    fixture = ServerFixture(tmp_path, scripts=(["reply A"], ["reply B"]))
    try:

        def register():
            folder = tmp_path / "second"
            folder.mkdir()
            service = fixture.app.workspace_service
            return service.confirm(service.resolve(folder)).workspace_id

        other = await fixture.on_core(register)
        paths = []
        for wid, label in ((fixture.workspace_id, "a"), (other, "b")):
            root = f"/v1/workspaces/{wid}/sessions"
            response = await fixture.client.post(root, {"command_id": f"cmd_{label}"})
            assert response.status == 200, response.body
            sid = response.json()["result"]["session"]["session_id"]
            path = f"{root}/{sid}"
            paths.append(path)
            result = await fixture.client.post(
                path + "/interactions", {"client_message_id": "same-key", "text": label}
            )
            assert result.status == 202, result.body

        async def drain_workspaces():
            contexts = fixture.host.context.workspaces.contexts.values()
            await asyncio.gather(*(task for c in contexts for task in c.chat.drivers.values()))

        await fixture.host.execute_preparation(drain_workspaces)
        for path in paths:
            response = await fixture.client.get(path + "/snapshot")
            assert response.status == 200, response.body
            response = await fixture.client.get(path + "/interactions/same-key")
            assert response.json()["receipt"]["status"] == "settled"
            assert response.json()["receipt"]["workspace_id"] in path
        foreign = paths[0].replace(fixture.workspace_id, other)
        assert (await fixture.client.get(foreign + "/snapshot")).status == 404
        default = (await fixture.client.get("/v1/sessions")).json()
        assert paths[0].rsplit("/", 1)[1] in {s["session_id"] for s in default["sessions"]}
        assert paths[1].rsplit("/", 1)[1] not in {s["session_id"] for s in default["sessions"]}
        caps = (await fixture.client.get(f"/v1/workspaces/{other}/capabilities")).json()
        assert caps["workspace_id"] == other
    finally:
        fixture.close()


def planning_payload(label):
    return {"operation_id": f"plop_{label}", "stage": "awaiting_model", "attempt": 1}


def commit_planning_event(journal, workspace_id, session_id, label):
    return journal.transact(
        lambda _: journal.workflows.planning.event(
            workspace_id, session_id, planning_payload(label)
        )
    )


async def test_shared_planning_activity_follows_live_workspace_lifetime(tmp_path, monkeypatch):
    fixture = ServerFixture(tmp_path)
    try:
        default = fixture.host.context
        registry = default.workspaces
        journal = default.journal
        wa = fixture.workspace_id

        def exercise():
            folder = tmp_path / "other"
            folder.mkdir()
            service = fixture.app.workspace_service
            wb = service.confirm(service.resolve(folder)).workspace_id
            sa = default.api.create_session(command_id="cmd_plan_a").value.session_id
            stream_a = default.chat.streams.state(sa)
            planner = journal.workflows.planning
            cursors = [stream_a.activities.sequence]
            counts = []

            def send_a(label):
                commit_planning_event(journal, wa, sa, label)
                cursors.append(stream_a.activities.sequence)
                counts.append(len(planner.events(wa, sa)))

            send_a("a1")
            other = registry.get(wb)
            sb = other.api.create_session(command_id="cmd_plan_b").value.session_id
            stream_b = other.chat.streams.state(sb)
            b_start = stream_b.activities.sequence
            send_a("a2")
            assert stream_b.activities.sequence == b_start
            commit_planning_event(journal, wb, sb, "b1")
            assert stream_b.activities.sequence == b_start + 1
            assert stream_a.activities.sequence == cursors[-1]
            assert sa not in other.chat.streams.states
            assert sb not in default.chat.streams.states

            registry.unload(wb)
            send_a("a3")
            assert [b - a for a, b in zip(cursors, cursors[1:], strict=False)] == [1, 1, 1]
            assert counts == [1, 2, 3]

            commit_planning_event(journal, wb, sb, "b_unloaded")
            assert wb not in registry.contexts
            assert other.chat.streams.states == {}
            assert stream_a.activities.sequence == cursors[-1]

            def rollback(_):
                planner.event(wa, sa, planning_payload("rollback"))
                assert stream_a.activities.sequence == cursors[-1]
                raise RuntimeError("abort planning write")

            with pytest.raises(RuntimeError, match="abort planning write"):
                journal.transact(rollback)
            assert stream_a.activities.sequence == cursors[-1]
            assert len(planner.events(wa, sa)) == 3

            def projection_failed(*_):
                raise RuntimeError("projection sink unavailable")

            with monkeypatch.context() as patch:
                patch.setattr(default.chat.streams, "activity_upsert", projection_failed)
                commit_planning_event(journal, wa, sa, "failed_notification")
            assert stream_a.activities.sequence == cursors[-1]
            assert len(planner.events(wa, sa)) == 4

            restored_b = registry.get(wb)
            restored_stream = restored_b.chat.streams.state(sb)
            assert "act_model_plop_plop_b_unloaded_1" in restored_stream.activities.entries
            before = restored_stream.activities.sequence
            commit_planning_event(journal, wb, sb, "b_reloaded")
            assert restored_stream.activities.sequence == before + 1
            assert stream_a.activities.sequence == cursors[-1]
            return sa

        sa = await fixture.on_core(exercise)
        fixture.host.stop()
        assert journal.workflows.planning.activity_listener is None
        fixture.host.start()
        recovered = await fixture.on_core(
            lambda: set(fixture.host.context.chat.streams.state(sa).activities.entries)
        )
        assert recovered == {
            f"act_model_plop_plop_{label}_1" for label in ("a1", "a2", "a3", "failed_notification")
        }
    finally:
        fixture.close()


@pytest.mark.parametrize("action", ["relink", "git-init", "failed-build", "failed-bind"])
async def test_default_planning_activity_uses_current_context_after_replacement(
    tmp_path, monkeypatch, action
):
    from morrow.server import composition

    fixture = ServerFixture(tmp_path)
    try:
        default = fixture.host.context
        registry = default.workspaces
        wid = fixture.workspace_id

        def seed():
            sid = default.api.create_session(command_id="cmd_plan").value.session_id
            return sid, default.chat.streams.state(sid)

        sid, old_stream = await fixture.on_core(seed)
        before = await fixture.on_core(lambda: old_stream.activities.sequence)
        revision = (await fixture.client.get("/v1/workspaces")).json()["revision"]
        body = {"command_id": "cmd_replace", "expected_revision": revision}
        if action == "relink":
            new_root = tmp_path / "replacement"
            new_root.mkdir()
            body["path"] = str(new_root)

        if action == "failed-build":
            original = composition._build_management_context

            def abandoned(*args, **kwargs):
                original(*args, **kwargs)
                raise ApplicationError(
                    ApplicationErrorCode.UNAVAILABLE, "replacement assembly failed"
                )

            monkeypatch.setattr(composition, "_build_management_context", abandoned)
        if action == "failed-bind":

            def bind_failed(*_):
                raise ApplicationError(ApplicationErrorCode.UNAVAILABLE, "replacement bind failed")

            monkeypatch.setattr(registry, "bind", bind_failed)
        failed = action in {"failed-build", "failed-bind"}
        route = "git-init" if failed else action
        reply = await fixture.client.post(f"/v1/workspaces/{wid}/{route}", body)
        assert reply.status == (503 if failed else 200), reply.body

        def observe():
            current = fixture.host.context
            assert registry.default is registry.contexts[wid] is current
            assert (current is default) == failed
            stream = current.chat.streams.state(sid)
            expected = stream.activities.sequence + 1
            commit_planning_event(current.journal, wid, sid, "after_replace")
            assert stream.activities.sequence == expected
            if failed:
                assert stream is old_stream
            else:
                assert stream is not old_stream
                assert old_stream.activities.sequence == before

        await fixture.on_core(observe)
    finally:
        fixture.close()


class PreparationBarrier:
    """Pause Core preparation until the caller changes the workspace binding."""

    def __init__(self, fixture):
        self.fixture = fixture
        self.caller = asyncio.get_running_loop()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def pause(self):
        self.caller.call_soon_threadsafe(self.entered.set)
        await self.release.wait()

    async def run(self, request, change):
        pending = asyncio.create_task(request)
        try:
            await asyncio.wait_for(self.entered.wait(), 5)
            await change()
        finally:
            await self.fixture.on_core(self.release.set)
            (result,) = await asyncio.gather(pending, return_exceptions=True)
        if isinstance(result, BaseException):
            raise result
        return result


async def register_workspace(fixture, folder):
    folder.mkdir()
    service = fixture.app.workspace_service
    return await fixture.on_core(lambda: service.confirm(service.resolve(folder)).workspace_id)


async def change_workspace_binding(fixture, wid, change, new_root):
    registry = fixture.host.context.workspaces
    if change in {"unload", "reload"}:
        await fixture.on_core(lambda: registry.unload(wid))
        if change == "reload":
            await fixture.on_core(lambda: registry.get(wid))
        return
    revision = (await fixture.client.get("/v1/workspaces")).json()["revision"]
    body = {"command_id": "cmd_replace_binding", "expected_revision": revision}
    if change == "relink":
        new_root.mkdir()
        body["path"] = str(new_root)
    response = await fixture.client.post(f"/v1/workspaces/{wid}/{change}", body)
    assert response.status == 200, response.body


@pytest.mark.parametrize("action", ["git-init", "relink", "failed-build", "failed-bind"])
async def test_default_replacement_owns_execution_and_closes_providers(
    tmp_path, monkeypatch, action
):
    from morrow.server import composition

    closed = []

    def watch_provider(index):
        async def close():
            closed.append(index)

        fixture.bank.providers[-1].aclose = close

    fixture = ServerFixture(tmp_path)
    fixture.bank.on_create = watch_provider
    try:
        old = fixture.host.context
        registry = old.workspaces
        wid = old.workspace_id
        # Trigger lazy load on the initial context so old_provider is owned and watched.
        await fixture.on_core(lambda: old.products.process)
        old_provider = old.execution_provider
        listener = old.journal.workflows.planning.activity_listener
        old_root = registry.roots[wid]
        failed = action.startswith("failed")

        if action == "failed-build":

            def fail(*args, **kwargs):
                raise ApplicationError(ApplicationErrorCode.UNAVAILABLE, "replacement build failed")

            monkeypatch.setattr(composition, "_build_management_context", fail)
        if action == "failed-bind":

            def fail(*args, **kwargs):
                raise ApplicationError(ApplicationErrorCode.UNAVAILABLE, "replacement bind failed")

            monkeypatch.setattr(registry, "bind", fail)

        revision = (await fixture.client.get("/v1/workspaces")).json()["revision"]
        body = {"command_id": "cmd_own_replacement", "expected_revision": revision}
        route = "git-init" if action == "git-init" else "relink"
        if route == "relink":
            new_root = tmp_path / "replacement"
            new_root.mkdir()
            body["path"] = str(new_root)
        reply = await fixture.client.post(f"/v1/workspaces/{wid}/{route}", body)
        assert reply.status == (503 if failed else 200), reply.body

        def inspect_current():
            current = fixture.host.context
            assert registry.default is registry.contexts[wid] is current
            assert current.journal.workflows.planning.activity_listener is listener
            if failed:
                assert current is old
                assert current.execution_provider is old_provider
                assert closed == []
                assert registry.roots[wid] == old_root
                assert registry.get(wid) is old
                return
            assert current.execution_provider is None
            assert not current.has_running_processes()
            process = current.products.process
            monkeypatch.setattr(process.tracked, "has_running", lambda: True)
            assert (current.execution_provider, current.has_running_processes()) == (
                fixture.bank.providers[-1],
                True,
            )
            assert registry.roots[wid] == (old_root if route == "git-init" else new_root.resolve())

        await fixture.on_core(inspect_current)
    finally:
        fixture.close()
    assert sorted(closed) == ([1] if failed else [1, 2])


@pytest.mark.parametrize(
    "path",
    [
        "workflow-planner",
        "workflow-runs/run_cold/replans/process",
        "skill-actions",
        "tasks",
        "management/profile",
    ],
)
@pytest.mark.parametrize("raw", ["{", "[]"])
async def test_malformed_preparation_alias_keeps_full_workspace_cache(tmp_path, path, raw):
    fixture = ServerFixture(tmp_path)
    try:
        cold = await register_workspace(fixture, tmp_path / "cold")
        loaded = [
            await register_workspace(fixture, tmp_path / f"loaded-{i}")
            for i in range(MAX_WORKSPACE_RUNTIMES - 1)
        ]
        registry = fixture.host.context.workspaces

        def prime():
            for wid in loaded:
                registry.get(wid)
            return tuple(registry.contexts), tuple(registry.locks)

        before = await fixture.on_core(prime)
        response = await fixture.client.request_raw_json(f"/v1/workspaces/{cold}/{path}", raw)
        assert response.status == 400, response.body
        assert (
            await fixture.on_core(lambda: (tuple(registry.contexts), tuple(registry.locks)))
            == before
        )
    finally:
        fixture.close()


async def test_remove_startup_workspace_releases_writer_and_reopens_cleanly(tmp_path):
    fixture = ServerFixture(tmp_path)
    try:
        old = fixture.host.context
        wid = old.workspace_id
        registry = old.workspaces
        root = registry.roots[wid]
        revision = (await fixture.client.get("/v1/workspaces")).json()["revision"]
        result = await fixture.client.post(
            f"/v1/workspaces/{wid}/remove",
            {"command_id": "cmd_remove_default", "expected_revision": revision},
        )
        assert result.status == 200, result.body
        assert wid not in registry.contexts and wid not in registry.locks
        with WorkspaceWriterLock(fixture.app.data_root, wid, timeout=0):
            for path in (
                "/v1/snapshot",
                f"/v1/workspaces/{wid}/snapshot",
                f"/v1/workspaces/{wid}/sessions",
            ):
                assert (await fixture.client.get(path)).status in {403, 404}
        assert (await fixture.client.get("/v1/workspaces")).status == 200
        result = await fixture.client.post(
            "/v1/workspaces",
            {
                "action": "open",
                "path": str(root),
                "command_id": "cmd_reopen_default",
            },
        )
        assert result.status == 200, result.body
        assert (await fixture.client.get("/v1/snapshot")).status == 200
        assert fixture.host.context is registry.contexts[wid] is not old
    finally:
        fixture.close()


async def test_default_removal_closes_session_and_execution_providers(tmp_path):
    fixture = ServerFixture(tmp_path)
    closed = []
    try:
        wid = fixture.workspace_id
        response = await fixture.client.post(
            f"/v1/workspaces/{wid}/sessions", {"command_id": "cmd_new_for_retire"}
        )
        sid = response.json()["result"]["session"]["session_id"]

        def prepare():
            _ = fixture.host.context.products.process
            fixture.host.context.chat.runtime(sid)

            def watch(index):
                async def close():
                    closed.append(index)

                return close

            for idx, provider in enumerate(fixture.bank.providers):
                provider.aclose = watch(idx)

        await fixture.on_core(prepare)
        await change_workspace_binding(fixture, wid, "remove", None)
        await fixture.on_core(lambda: None)
        assert sorted(closed) == [0, 1]
    finally:
        fixture.close()
    assert sorted(closed) == [0, 1]


@pytest.mark.parametrize("prefix", ["default", "alias"])
async def test_provider_settings_recheck_binding_after_async_probe(tmp_path, monkeypatch, prefix):
    from morrow.server import provider_routes

    fixture = ServerFixture(tmp_path)
    try:
        wid = fixture.workspace_id
        entered, resume = asyncio.Event(), asyncio.Event()

        async def probe(_):
            entered.set()
            await resume.wait()
            return {}

        from types import SimpleNamespace

        stub_spec = SimpleNamespace(
            provider_id="fake-provider",
            operation="test",
            current=SimpleNamespace(revision=1),
            registry=None,
        )
        monkeypatch.setattr(provider_routes, "prepare_probe_input", lambda *_: stub_spec)
        monkeypatch.setattr(provider_routes, "read_probe_credential", lambda *_: "fixture-key")
        monkeypatch.setattr(provider_routes, "require_revision", lambda *_: stub_spec.current)
        monkeypatch.setattr(provider_routes, "execute_probe", probe)
        monkeypatch.setattr(provider_routes, "finish_probe", lambda *_: pytest.fail("stale result"))
        root = "/v1" if prefix == "default" else f"/v1/workspaces/{wid}"
        request = asyncio.create_task(
            fixture.client.post(root + "/providers/fake-provider/test", {"expected_revision": 1})
        )
        try:
            await asyncio.wait_for(entered.wait(), 5)
            await change_workspace_binding(fixture, wid, "relink", tmp_path / "moved")
        finally:
            resume.set()
            response = await request
        assert response.status == 409
        assert response.json()["error"]["code"] == "stale"
    finally:
        fixture.close()


@pytest.mark.parametrize("with_other", [False, True])
async def test_global_routes_survive_startup_removal(tmp_path, with_other):
    from test_stage8_state_management import finish

    fx = ServerFixture(tmp_path)
    try:
        wid = fx.workspace_id
        other = await register_workspace(fx, tmp_path / "other") if with_other else None
        before = (await fx.client.get("/v1/meta")).json()
        await change_workspace_binding(fx, wid, "remove", None)
        registry = fx.host.context.workspaces
        meta = await fx.client.get("/v1/meta")
        assert meta.status == 200, meta.body
        assert meta.json()["instance_id"] == before["instance_id"]
        assert meta.json()["core_workspace_id"] == wid
        assert meta.json()["workspace_id"] == ""
        assert meta.json()["latest_cursor"] == 0
        assert (await fx.client.get("/v1/providers")).status == 200
        assert (await fx.client.get("/v1/state/status")).json()["scope"] == "data-root"
        assert (await fx.client.get("/v1/state/events")).json()["events"] == []
        result = await finish(
            fx,
            await fx.client.post(
                "/v1/state-actions",
                {"command_id": "cmd_root_backup", "action": "backup", "confirmed": True},
            ),
        )
        assert (await fx.client.get("/v1/state-downloads/" + result["download"])).status == 200
        for suffix in ("meta", "providers", "state/status", "snapshot"):
            assert (await fx.client.get(f"/v1/workspaces/{wid}/{suffix}")).status == 403
        assert (await fx.client.get("/v1/snapshot")).status == 403
        assert not registry.contexts and not registry.locks
        if other:
            assert (await fx.client.get(f"/v1/workspaces/{other}/snapshot")).status == 200
            assert (await fx.client.get(f"/v1/workspaces/{other}/providers")).status == 200
    finally:
        fx.close()


@pytest.mark.parametrize("action", ["relink", "git-init"])
async def test_manage_reopened_startup_before_first_load(tmp_path, action):
    fx = ServerFixture(tmp_path)
    try:
        wid = fx.workspace_id
        registry = fx.host.context.workspaces
        await change_workspace_binding(fx, wid, "remove", None)
        opened = await fx.client.post(
            "/v1/workspaces",
            {"action": "open", "path": str(fx.workspace_dir), "command_id": "cmd_reopen"},
        )
        assert opened.json()["workspace"]["workspace_id"] == wid
        assert wid not in registry.contexts
        body = {"expected_revision": opened.json()["revision"], "command_id": "cmd_manage"}
        root = fx.workspace_dir
        if action == "relink":
            root = tmp_path / "moved"
            root.mkdir()
            body["path"] = str(root)
        url = f"/v1/workspaces/{wid}/{action}"
        result = await fx.client.post(url, body)
        assert result.status == 200, result.body
        assert result.json()["disposition"] == "accepted"
        assert result.json()["workspace"]["path"] == str(root.resolve())
        if action == "git-init":
            assert (root / ".git").is_dir()
        replay = await fx.client.post(url, body)
        assert replay.json() == {**result.json(), "disposition": "replay"}
        assert wid not in registry.contexts and wid not in registry.locks
        assert (await fx.client.get("/v1/snapshot")).status == 200
        assert registry.roots[wid] == root.resolve()
    finally:
        fx.close()


@pytest.mark.parametrize("change", ["other", "relink", "roundtrip", "remove-reopen"])
@pytest.mark.parametrize("preview", [False, True])
async def test_cold_file_read_only_invalidated_by_target_binding(
    tmp_path, monkeypatch, change, preview
):
    from test_stage9_html_preview import PreviewFixture

    fx = PreviewFixture(tmp_path) if preview else ServerFixture(tmp_path)
    try:
        folder = tmp_path / "cold"
        wid = await register_workspace(fx, folder)
        (folder / "index.html").write_text("<p>saved</p>")
        query = fx.host.execute_query

        async def interleave(fn, **kwargs):
            value = await query(fn, **kwargs)
            if kwargs.get("blocking"):
                if change == "other":
                    await register_workspace(fx, tmp_path / "unrelated")
                elif change == "remove-reopen":
                    await change_workspace_binding(fx, wid, "remove", None)
                    result = await fx.client.post(
                        "/v1/workspaces",
                        {"action": "open", "path": str(folder), "command_id": "cmd_reopen"},
                    )
                    assert result.status == 200
                else:
                    await change_workspace_binding(fx, wid, "relink", tmp_path / "moved")
                    if change == "roundtrip":
                        revision = (await fx.client.get("/v1/workspaces")).json()["revision"]
                        result = await fx.client.post(
                            f"/v1/workspaces/{wid}/relink",
                            {
                                "path": str(folder),
                                "command_id": "cmd_back",
                                "expected_revision": revision,
                            },
                        )
                        assert result.status == 200
            return value

        monkeypatch.setattr(fx.host, "execute_query", interleave)
        root = f"/v1/workspaces/{wid}"
        if preview:
            result = await fx.client.post(root + "/previews", {"path": "index.html"})
        else:
            result = await fx.client.get(root + "/files/content?path=index.html")
        assert result.status == (200 if change == "other" else 409), result.body
        assert wid not in fx.host.context.workspaces.contexts
    finally:
        fx.close()


async def test_application_error_details_redaction_and_budget(tmp_path):
    err_plain = ApplicationError(ApplicationErrorCode.BUSY, "busy")
    assert err_plain.details is None

    err_safe = ApplicationError(
        ApplicationErrorCode.BUSY,
        "busy",
        details={"reasons": [{"code": "queued_inputs", "count": 2}]},
    )
    assert err_safe.details == {"reasons": [{"code": "queued_inputs", "count": 2}]}

    err_secret = ApplicationError(
        ApplicationErrorCode.BUSY,
        "busy",
        details={"reasons": [{"code": "queued_inputs"}], "secret": "sk-1234567890abcdefghij1234"},
    )
    assert err_secret.details is not None
    assert "sk-1234567890abcdefghij1234" not in str(err_secret.details)
    assert err_secret.details.get("details_omitted") is True

    err_huge = ApplicationError(
        ApplicationErrorCode.BUSY,
        "busy",
        details={"reasons": [{"code": "maintenance"}], "blob": "x" * 20000},
    )
    assert err_huge.details is not None
    assert "blob" not in err_huge.details
    assert err_huge.details.get("details_omitted") is True


async def test_busy_reasons_o1_pending_sql_cold_attachments_and_binding_epoch(tmp_path):
    from morrow.core.attachments import AttachmentReservation
    from morrow.core.domain import DurableSession

    fx = ServerFixture(tmp_path)
    try:
        folder = tmp_path / "cold-proj"
        wid = await register_workspace(fx, folder)
        registry = fx.host.context.workspaces

        def check_1000_sessions():
            # Seed 1,000 sessions and verify busy(pending=True) does not do N+1 list_sessions+pending.
            def seed(txn):
                for idx in range(1000):
                    txn.create_session(DurableSession(workspace_id=wid, session_id=f"ses_b_{idx}"))

            fx.host.context.journal.transact(seed)
            statements = []
            from morrow.adapters.state.operational import SqliteExecutor

            orig_cls_execute = SqliteExecutor.execute

            def spy_execute(self, sql, parameters=()):
                if sql.lstrip().upper().startswith(("SELECT", "WITH")):
                    statements.append(sql)
                return orig_cls_execute(self, sql, parameters)

            SqliteExecutor.execute = spy_execute
            try:
                reasons = registry.busy_reasons(wid, pending=True, subscriptions=True)
            finally:
                SqliteExecutor.execute = orig_cls_execute
            assert reasons == []
            assert len(statements) <= 3, f"expected O(1) SQL, saw {len(statements)}: {statements}"
            return registry.binding_epoch(wid)

        epoch_initial = await fx.on_core(check_1000_sessions)
        assert isinstance(epoch_initial, int)

        # Unload/reload keeps binding_epoch unchanged; relink increments binding_epoch.
        await fx.on_core(lambda: registry.get(wid))
        assert await fx.on_core(lambda: registry.binding_epoch(wid)) == epoch_initial
        await fx.on_core(lambda: registry.unload(wid))
        assert await fx.on_core(lambda: registry.binding_epoch(wid)) == epoch_initial

        def seed_cold_interrupted_upload():
            # Cold interrupted attachment row must appear in busy_reasons without loading context.
            fx.host.context.journal.attachments.reserve(
                wid,
                AttachmentReservation(
                    command_id="cmd_att_cold",
                    session_id="ses_b_0",
                    name="x.txt",
                    media_type="text/plain",
                    byte_size=4,
                ),
                "att_cold_1",
            )
            fx.host.context.journal.transact(
                lambda txn: txn._backend.executor().execute(
                    "UPDATE chat_attachments SET state='uploading' WHERE attachment_id='att_cold_1'"
                )
            )
            cold_reasons = registry.busy_reasons(wid, pending=True, subscriptions=True)
            assert any(r["code"] == "attachment_job" for r in cold_reasons)

        await fx.on_core(seed_cold_interrupted_upload)

        # While another writer holds WorkspaceWriterLock on cold wid, manage relink returns 503 BUSY + another_writer
        # and MUST NOT recover/modify the cold interrupted attachment.
        rev = (await fx.client.get("/v1/workspaces")).json()["revision"]
        moved = tmp_path / "cold-moved"
        moved.mkdir()
        with WorkspaceWriterLock(fx.app.data_root, wid):
            contended = await fx.client.post(
                f"/v1/workspaces/{wid}/relink",
                {
                    "command_id": "cmd_relink_contended",
                    "expected_revision": rev,
                    "path": str(moved),
                },
            )
            assert contended.status == 503, contended.body
            assert contended.json()["error"]["code"] == "busy"
            assert any(
                r["code"] == "another_writer"
                for r in contended.json()["error"]["details"]["reasons"]
            )
        att_row = await fx.on_core(
            lambda: fx.host.context.journal.attachments.get(wid, "att_cold_1")
        )
        assert att_row["state"] == "uploading"

        # Once writer lock is free and no active attachment job exists, cold relink recovers interrupted upload and succeeds.
        relinked = await fx.client.post(
            f"/v1/workspaces/{wid}/relink",
            {"command_id": "cmd_relink_ok", "expected_revision": rev, "path": str(moved)},
        )
        assert relinked.status == 200, relinked.body
        assert relinked.json()["workspace"]["binding_epoch"] > epoch_initial
        att_after = await fx.on_core(
            lambda: fx.host.context.journal.attachments.get(wid, "att_cold_1")
        )
        assert att_after["state"] == "failed"
    finally:
        fx.close()


async def test_registry_get_rejects_identity_drift_between_lookup_and_lock(tmp_path, monkeypatch):
    fx = ServerFixture(tmp_path)
    try:
        folder = tmp_path / "race-proj"
        moved = tmp_path / "race-moved"
        moved.mkdir()
        wid = await register_workspace(fx, folder)
        registry = fx.host.context.workspaces

        orig_enter = WorkspaceWriterLock.__enter__
        done = {"swapped": False}

        def swap_before_lock(self):
            if not done["swapped"] and self.path.name == f"{wid}.lock":
                done["swapped"] = True
                fx.app.workspace_service.relink(wid, moved)
            return orig_enter(self)

        monkeypatch.setattr(WorkspaceWriterLock, "__enter__", swap_before_lock)
        with pytest.raises(ApplicationError) as exc_info:
            await fx.on_core(lambda: registry.get(wid))
        assert exc_info.value.code == ApplicationErrorCode.STALE
        assert wid not in registry.contexts
        assert wid not in registry.locks
        monkeypatch.undo()
        with WorkspaceWriterLock(fx.app.data_root, wid):
            pass
    finally:
        fx.close()


async def test_registry_build_rejects_identity_drift_and_hot_attachment_blocks_manage(
    tmp_path, monkeypatch
):
    from morrow.bootstrap import build_application
    from morrow.core.attachments import AttachmentReservation
    from morrow.core.capabilities import PermissionProfile
    from morrow.core.domain import DurableSession
    from morrow.server.workspaces import WorkspaceRuntimeRegistry

    state_root = tmp_path / "state_build"
    dir_a = tmp_path / "build-a"
    dir_b = tmp_path / "build-b"
    dir_a.mkdir()
    dir_b.mkdir()
    app_obj = build_application(state_root=state_root)
    identity = app_obj.workspace_service.confirm(app_obj.workspace_service.resolve(dir_a))

    orig_enter = WorkspaceWriterLock.__enter__
    swapped = {"done": False}

    def drift_on_build(self):
        if not swapped["done"] and self.path.name == f"{identity.workspace_id}.lock":
            swapped["done"] = True
            app_obj.workspace_service.relink(identity.workspace_id, dir_b)
        return orig_enter(self)

    monkeypatch.setattr(WorkspaceWriterLock, "__enter__", drift_on_build)
    with pytest.raises(ApplicationError) as exc_info:
        WorkspaceRuntimeRegistry.build(app_obj, identity, PermissionProfile())
    assert exc_info.value.code == ApplicationErrorCode.STALE
    monkeypatch.undo()
    with WorkspaceWriterLock(app_obj.data_root, identity.workspace_id):
        pass

    # Hot workspace with SQLite uploading attachment must reject manage relink without touching DB.
    hot_root = tmp_path / "hot"
    hot_root.mkdir()
    fx = ServerFixture(hot_root)
    try:
        hot_dir = tmp_path / "hot-proj"
        hot_moved = tmp_path / "hot-moved"
        hot_moved.mkdir()
        wid = await register_workspace(fx, hot_dir)

        def setup_hot_att():
            ctx = fx.host.context.workspaces.get(wid)
            ctx.journal.transact(
                lambda txn: txn.create_session(
                    DurableSession(workspace_id=wid, session_id="ses_hot")
                )
            )
            ctx.journal.attachments.reserve(
                wid,
                AttachmentReservation(
                    command_id="cmd_hot_att",
                    session_id="ses_hot",
                    name="h.txt",
                    media_type="text/plain",
                    byte_size=4,
                ),
                "att_hot_1",
            )
            ctx.journal.transact(
                lambda txn: txn._backend.executor().execute(
                    "UPDATE chat_attachments SET state='uploading' WHERE attachment_id='att_hot_1'"
                )
            )

        await fx.on_core(setup_hot_att)
        rev = (await fx.client.get("/v1/workspaces")).json()["revision"]
        res = await fx.client.post(
            f"/v1/workspaces/{wid}/relink",
            {"command_id": "cmd_hot_relink", "expected_revision": rev, "path": str(hot_moved)},
        )
        assert res.status == 503
        assert any(r["code"] == "attachment_job" for r in res.json()["error"]["details"]["reasons"])
        row = await fx.on_core(lambda: fx.host.context.journal.attachments.get(wid, "att_hot_1"))
        assert row["state"] == "uploading"

        # replace_default failure in persist_binding must retire replacement and keep default intact.
        default_ctx = fx.host.context
        retired = []
        orig_retire = fx.host.context.workspaces._retire

        def spy_retire(c):
            retired.append(c)
            return orig_retire(c)

        monkeypatch.setattr(fx.host.context.workspaces, "_retire", spy_retire)

        def fail_persist():
            raise WorkspaceError("persist failed", code="stale")

        def run_fail_replace():
            with pytest.raises(WorkspaceError):
                fx.host.context.workspaces.replace_default(
                    default_ctx.application.workspace_service.get(fx.workspace_id),
                    fail_persist,
                )
            assert fx.host.context.workspaces.default is default_ctx
            assert len(retired) == 1 and retired[0] is not default_ctx

        await fx.on_core(run_fail_replace)
    finally:
        fx.close()

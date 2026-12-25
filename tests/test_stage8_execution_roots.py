"""Conflict ordering uses barriers; distinct IDs never prove confinement."""

import asyncio

import pytest

from morrow.application.execution_gate import ExecutionCoordinator
from morrow.core.application import ApplicationError
from morrow.core.interactions import InteractionRequest
from test_stage8_chat_submission import drain
from test_stage8_core_api import ServerFixture, wait_for_run
from test_workflow_controls import _started_direct_run


@pytest.mark.parametrize(
    "confined,other,expected",
    [
        (True, "disjoint", False),
        (True, "same", True),
        (True, "nested", True),
        (False, "disjoint", True),
    ],
)
async def test_source_writes_use_actual_root_conflicts(tmp_path, confined, other, expected):
    from morrow.server.workspaces import WorkspaceRuntimeRegistry

    registry = object.__new__(WorkspaceRuntimeRegistry)
    registry.coordinator = ExecutionCoordinator()
    a = tmp_path / "a"
    b = a if other == "same" else a / "nested" if other == "nested" else tmp_path / "b"
    registry.roots = {"b": b}
    registry.contexts = {}
    registry.busy = lambda *_args, **_kwargs: False
    async with registry.coordinator.gate(a, confined=lambda: confined):
        assert registry.source_write_busy("b") is expected
        assert registry.source_write_busy("unknown")
    # A queued global writer retains its fairness protection.
    from morrow.application.execution_gate import Admission

    registry.coordinator.waiting.append(Admission(a, confined=False))
    assert registry.source_write_busy("b")


async def test_direct_run_pause_is_versioned_and_continues_same_run(tmp_path):
    fx, sid, root, run_id, release = await _started_direct_run(tmp_path)
    try:
        current = (await fx.client.get(root + "/task-plan")).json()["run"]
        body = {
            "command_id": "cmd_direct_pause",
            "session_id": sid,
            "workflow_run_id": run_id,
            "expected_row_version": current["row_version"],
        }
        path = root + "/task-plan/pause"
        stale = await fx.client.post(
            path,
            {
                **body,
                "expected_row_version": current["row_version"] + 1,
            },
        )
        assert stale.status == 409
        paused = await fx.client.post(path, body)
        assert paused.status == 200, paused.body
        assert paused.json()["run"]["pause_requested"] is True
        replay = await fx.client.post(path, body)
        assert replay.status == 200, replay.body
        assert replay.json()["receipt"]["disposition"] == "replay"
        release()
        await wait_for_run(fx.client, run_id, "paused")
        settled = (await fx.client.get(root + "/task-plan")).json()["run"]
        resumed = await fx.client.post(
            root + "/task-plan/resume",
            {
                **body,
                "command_id": "cmd_direct_continue",
                "expected_row_version": settled["row_version"],
            },
        )
        assert resumed.status == 200, resumed.body
        await wait_for_run(fx.client, run_id, "completed")
        await drain(fx, sid)
        runs = await fx.on_core(
            lambda: fx.host.context.journal.workflows.list_runs(fx.workspace_id)
        )
        assert [run.workflow_run_id for run in runs] == [run_id]
    finally:
        release()
        fx.close()


@pytest.mark.parametrize("kind", ["same", "nested", "host", "full-access"])
async def test_conflicting_roots_queue_and_cancel_without_leaking(kind, tmp_path):
    coordinator = ExecutionCoordinator()
    root = tmp_path / "a"
    other = root if kind == "same" else root / "nested" if kind == "nested" else tmp_path / "b"
    gate_a = coordinator.gate(root, confined=lambda: kind != "full-access")
    gate_b = coordinator.gate(other, confined=lambda: kind != "host")
    entered = asyncio.Event()
    attempted = asyncio.Event()
    release = asyncio.Event()

    async def second():
        attempted.set()
        async with gate_b:
            entered.set()
            await release.wait()

    async with gate_a:
        task = asyncio.create_task(second())
        await attempted.wait()
        assert not entered.is_set()
        assert len(coordinator.waiting) == 1
    await entered.wait()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert not coordinator.active and not coordinator.waiting


async def test_disjoint_confined_roots_parallel_and_host_waiter_fairness(tmp_path):
    coordinator = ExecutionCoordinator()
    a = coordinator.gate(tmp_path / "a", confined=lambda: True)
    b = coordinator.gate(tmp_path / "b", confined=lambda: True)
    host = coordinator.gate(tmp_path / "elsewhere")
    attempted = asyncio.Event()
    entered = asyncio.Event()

    async def host_run():
        attempted.set()
        async with host:
            entered.set()

    async with a:
        async with b:
            assert len(coordinator.active) == 2
        task = asyncio.create_task(host_run())
        await attempted.wait()
        assert not entered.is_set()
    await task
    assert entered.is_set()


async def test_cancelled_waiter_unblocks_and_confinement_rechecked(tmp_path):
    coordinator = ExecutionCoordinator()
    a = coordinator.gate(tmp_path / "a", confined=lambda: True)
    host = coordinator.gate(tmp_path / "b")
    attempted = asyncio.Event()

    async def wait():
        attempted.set()
        async with host:
            pytest.fail("cancelled waiter entered")

    async with a:
        task = asyncio.create_task(wait())
        await attempted.wait()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert coordinator.waiting == []
    assert coordinator.active == []


async def test_maintenance_blocks_admission_across_workspaces(tmp_path):
    fixture = ServerFixture(tmp_path)
    try:

        def exercise():
            registry = fixture.host.context.workspaces
            api = registry.default.api
            session = api.create_session(command_id="cmd_maintenance_session").value
            with registry.maintenance():
                with pytest.raises(ApplicationError, match="maintenance"):
                    registry.default.chat.interactions.submit(
                        session.session_id,
                        InteractionRequest(client_message_id="maintenance", text="x"),
                    )
            assert not registry.maintaining
            registry.default.chat.interactions.submit(
                session.session_id, InteractionRequest(client_message_id="accepted", text="x")
            )
            with pytest.raises(ApplicationError, match="Data root"):
                registry.require_maintenance_idle()
            with pytest.raises(ApplicationError, match="Data root"):
                api.cleanup_orphans(dry_run=False)

        await fixture.on_core(exercise)
    finally:
        fixture.close()


async def test_production_confined_runtimes_overlap_with_isolated_files_cwd_and_environment(
    tmp_path,
):
    import os

    from morrow.core.capabilities import PermissionPreset, PermissionProfile
    from morrow.core.local_tools import CommandRequest
    from morrow.services.files import LocalFileError

    fixture = ServerFixture(tmp_path)
    initial_cwd = os.getcwd()
    initial_env = dict(os.environ)
    try:

        async def journey():
            registry = fixture.host.context.workspaces
            registry.permission_profile = PermissionProfile.from_preset(
                PermissionPreset.AUTO_SANDBOXED
            )
            contexts = []
            for name in ("isolated-a", "isolated-b"):
                folder = tmp_path / name
                folder.mkdir()
                (folder / "identity.txt").write_text(name)
                service = fixture.app.workspace_service
                identity = service.confirm(service.resolve(folder))
                context = registry.get(identity.workspace_id)
                sid = context.api.create_session(command_id="cmd_" + name).value.session_id
                contexts.append((context, sid, folder, name))
            entered = [asyncio.Event(), asyncio.Event()]
            release = asyncio.Event()
            products = []

            async def drive(index):
                context, sid, folder, name = contexts[index]
                runtime = context.chat.runtime(sid)
                products.append(runtime)
                assert runtime.files.read_file("identity.txt").text.strip() == name
                with pytest.raises(LocalFileError):
                    runtime.files.read_file("../" + contexts[1 - index][3] + "/identity.txt")
                assert runtime.process.preflight(CommandRequest(argv=("pwd",))).cwd == folder
                assert runtime.process.requires_sandbox and not runtime.process.requires_host
                assert runtime.session.workspace_capability.root == folder
                runtime.process.environment["LANG"] = name
                entered[index].set()
                await release.wait()

            for i, (context, sid, _, _) in enumerate(contexts):
                context.chat.ensure_driver(sid, lambda i=i: drive(i))
            tasks = [c.chat.drivers[sid] for c, sid, _, _ in contexts]
            try:
                await asyncio.wait_for(asyncio.gather(*(e.wait() for e in entered)), timeout=30)
                assert len(registry.coordinator.active) == 2
                assert (
                    products[0].process._minimal_environment()["LANG"]
                    != products[1].process._minimal_environment()["LANG"]
                )
                assert products[0].session.log is not products[1].session.log
            finally:
                release.set()
                await asyncio.gather(*tasks)

        await fixture.host.execute_preparation(journey)
        assert os.getcwd() == initial_cwd and dict(os.environ) == initial_env
    finally:
        fixture.close()

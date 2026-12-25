"""Real offline data-root maintenance, observable waits and exact cleanup previews."""

import asyncio
import io
import zipfile

from morrow.core.artifacts import ArtifactKind
from morrow.core.store import SUPPORTED_SCHEMA_VERSION
from test_stage8_core_api import ServerFixture, create_session_and_task


async def finish(fx, response):
    assert response.status == 202, response.body
    cid = response.json()["command_id"]

    async def wait():
        task = fx.host.context.workspaces.maintenance_task
        if task:
            await asyncio.shield(task)

    await fx.host.execute_preparation(wait)
    job = (await fx.client.get("/v1/state-jobs/" + cid)).json()
    assert job["status"] == "completed", job
    return job["result"]


async def test_backup_download_verify_doctor_events_and_cleanup_preview(tmp_path):
    fx = ServerFixture(tmp_path)
    ws = None
    try:
        sid, tid, _ = await create_session_and_task(fx.client)

        def seed():
            a = fx.host.context.api.artifacts
            value = a.publish_bytes(
                b"must survive maintenance",
                kind=ArtifactKind.TASK_SUMMARY,
                session_id=sid,
                task_run_id=tid,
            )
            orphan = a.filesystem.artifacts_dir / "art_orphan_gui.artifact"
            orphan.write_bytes(b"unreferenced")
            orphan.chmod(0o600)
            return value, orphan

        artifact, orphan = await fx.on_core(seed)
        ws = fx.client.websocket()
        await ws.accept()
        body = {
            "command_id": "cmd_backup",
            "action": "backup",
            "name": "gui-offline",
            "confirmed": True,
        }
        result = await finish(fx, await fx.client.post("/v1/state-actions", body))
        assert result["integrity_ok"] and result["artifact_count"] == 1
        assert (await fx.client.post("/v1/state-actions", body)).json()["disposition"] == "replay"
        downloaded = await fx.client.get("/v1/state-downloads/" + result["download"])
        assert downloaded.status == 200
        with zipfile.ZipFile(io.BytesIO(downloaded.body)) as archive:
            assert "gui-offline.bundle/manifest.json" in archive.namelist()
            assert any(
                name.endswith(artifact.artifact_id + ".artifact") for name in archive.namelist()
            )
            assert all("credentials" not in name for name in archive.namelist())
        verified = await finish(
            fx,
            await fx.client.post(
                "/v1/state-actions",
                {"command_id": "cmd_verify", "action": "verify", "bundle": result["bundle_name"]},
            ),
        )
        assert verified["ok"]
        doctor = await finish(
            fx,
            await fx.client.post(
                "/v1/state-actions", {"command_id": "cmd_doctor", "action": "doctor"}
            ),
        )
        assert doctor["schema_version"] == SUPPORTED_SCHEMA_VERSION
        events = (await fx.client.get("/v1/state/events?limit=1")).json()
        assert len(events["events"]) == 1 and events["next_cursor"]
        assert "payload" not in events["events"][0]
        preview = await finish(
            fx,
            await fx.client.post(
                "/v1/state-actions", {"command_id": "cmd_preview", "action": "cleanup_preview"}
            ),
        )
        assert preview["eligible"] == 1 and orphan.exists()
        cleaned = await finish(
            fx,
            await fx.client.post(
                "/v1/state-actions",
                {
                    "command_id": "cmd_cleanup",
                    "action": "cleanup",
                    "preview_digest": preview["preview_digest"],
                    "confirmed": True,
                },
            ),
        )
        assert cleaned["quarantined"] == 1 and not orphan.exists()
        assert (await fx.client.get("/v1/artifacts/" + artifact.artifact_id)).status == 200
    finally:
        if ws:
            await ws.close()
        fx.close()


async def test_changed_cleanup_preview_is_rejected_and_new_writes_block_during_worker(
    tmp_path, monkeypatch
):
    import threading

    import morrow.server.state_routes as routes

    fx = ServerFixture(tmp_path)
    release = threading.Event()
    try:
        preview = await finish(
            fx,
            await fx.client.post(
                "/v1/state-actions", {"command_id": "cmd_preview", "action": "cleanup_preview"}
            ),
        )
        orphan = fx.state_root / "artifacts" / "art_later.artifact"
        orphan.write_bytes(b"late candidate")
        orphan.chmod(0o600)
        started = await fx.client.post(
            "/v1/state-actions",
            {
                "command_id": "cmd_changed",
                "action": "cleanup",
                "confirmed": True,
                "preview_digest": preview["preview_digest"],
            },
        )
        assert started.status == 202

        async def wait():
            task = fx.host.context.workspaces.maintenance_task
            if task:
                await asyncio.shield(task)

        await fx.host.execute_preparation(wait)
        job = (await fx.client.get("/v1/state-jobs/cmd_changed")).json()
        assert job["error"] == "preview_changed" and orphan.exists()
        entered = asyncio.Event()
        loop = asyncio.get_running_loop()
        original = routes.OperationalDoctor.inspect

        def held(self, wid):
            loop.call_soon_threadsafe(entered.set)
            release.wait(10)
            return original(self, wid)

        monkeypatch.setattr(routes.OperationalDoctor, "inspect", held)
        started = await fx.client.post(
            "/v1/state-actions", {"command_id": "cmd_held", "action": "doctor"}
        )
        await asyncio.wait_for(entered.wait(), 5)
        assert (await fx.client.get("/v1/state/status")).json()["maintaining"]
        assert (await fx.client.get("/v1/meta")).status == 200
        assert (await fx.client.post("/v1/sessions", {})).status == 503
        release.set()
        await finish(fx, started)
        assert not (await fx.client.get("/v1/state/status")).json()["maintaining"]
        assert (await fx.client.post("/v1/sessions", {})).status == 200
    finally:
        release.set()
        fx.close()


async def test_maintenance_from_b_refuses_a_driver_and_pending_input(tmp_path):
    from morrow.core.interactions import InteractionRequest
    from test_stage8_chat_runtime_control import held_fixture

    fx, sid, _path, cell, _run = await held_fixture(tmp_path)
    try:
        folder = tmp_path / "other-workspace"
        folder.mkdir()

        def register():
            service = fx.app.workspace_service
            identity = service.confirm(service.resolve(folder))
            fx.host.context.workspaces.get(identity.workspace_id)
            return identity.workspace_id

        other = await fx.on_core(register)
        route = "/v1/workspaces/" + other + "/state-actions"
        body = {"command_id": "cmd_from_b", "action": "backup", "confirmed": True}
        assert (await fx.client.post(route, body)).status == 503
        assert not (await fx.client.get("/v1/state/status")).json()["maintaining"]

        async def queue_and_finish():
            manager = fx.host.context.chat
            # Keep a durable paused input after the active driver finishes.
            manager.interactions.records.pause(sid)
            manager.interactions.submit(
                sid,
                InteractionRequest(
                    client_message_id="queued-maintenance",
                    text="later",
                    intent="follow_up",
                    target_agent_run_id=_run,
                ),
            )
            cell["gate"].set()
            await asyncio.gather(*manager.drivers.values(), return_exceptions=True)

        await fx.host.execute_preparation(queue_and_finish)
        assert (await fx.client.post(route, body)).status == 503
        assert (
            fx.workspace_id
            in (await fx.client.get("/v1/workspaces/" + other + "/state/status")).json()["blockers"]
        )
    finally:
        await fx.on_core(cell["gate"].set)
        fx.close()


async def test_downloaded_backup_zip_verifies_restores_and_handles_archive_failure(
    tmp_path, monkeypatch
):
    import os
    import shutil
    import stat

    import morrow.server.state_routes as routes
    from morrow.adapters.state.operational import OperationalStore
    from morrow.application.backup import OperationalBackupService
    from morrow.application.doctor import OperationalDoctor
    from morrow.bootstrap import build_skill_services

    fx = ServerFixture(tmp_path)
    try:
        sid, tid, _ = await create_session_and_task(fx.client)

        def seed():
            a = fx.host.context.api.artifacts
            art = a.publish_bytes(
                b"download roundtrip bytes",
                kind=ArtifactKind.TASK_SUMMARY,
                session_id=sid,
                task_run_id=tid,
            )
            skills = build_skill_services(
                fx.app, journal=fx.host.context.journal, workspace_id=fx.workspace_id
            )
            src = tmp_path / "exec-skill"
            src.mkdir()
            (src / "SKILL.md").write_text(
                "---\nname: Zip Skill\nversion: 1.0.0\n---\n# zip\n", encoding="utf-8"
            )
            scripts = src / "scripts"
            scripts.mkdir()
            script = scripts / "run.sh"
            script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
            script.chmod(0o755)
            installed = skills.lifecycle.install(src, confirmed=True)
            skills.lifecycle.enable("zip-skill")
            return art, installed

        artifact, installed = await fx.on_core(seed)
        result = await finish(
            fx,
            await fx.client.post(
                "/v1/state-actions",
                {
                    "command_id": "cmd_dl_backup",
                    "action": "backup",
                    "name": "dl-roundtrip",
                    "confirmed": True,
                },
            ),
        )
        assert result["download_status"] == "ready"
        downloaded = await fx.client.get("/v1/state-downloads/" + result["download"])
        assert downloaded.status == 200
        assert dict(downloaded.headers).get("cache-control") == "no-store"

        # Extract into an isolated state root with the original bundle moved away.
        isolated_state = (tmp_path / "isolated-state").resolve()
        isolated_store = OperationalStore(isolated_state, maintenance_timeout=0)
        isolated_store.ensure_layout()
        origin_bundle = OperationalStore(fx.state_root).layout.backups_dir / result["bundle_name"]
        moved_origin = tmp_path / "moved-origin.bundle"
        shutil.move(origin_bundle, moved_origin)

        with zipfile.ZipFile(io.BytesIO(downloaded.body)) as archive:
            names = archive.namelist()
            assert "dl-roundtrip.bundle/manifest.json" in names
            assert "dl-roundtrip.bundle/manifest.sha256" in names
            script_member = (
                f"dl-roundtrip.bundle/skills/imported/zip-skill/{installed.version_id}"
                "/package/scripts/run.sh"
            )
            assert script_member in names
            assert (archive.getinfo(script_member).external_attr >> 16) & stat.S_IXUSR
            for info in archive.infolist():
                dest = isolated_store.layout.backups_dir / info.filename
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(archive.read(info.filename))
                mode = (info.external_attr >> 16) & 0o777
                dest.chmod(mode or 0o600)

        extracted = isolated_store.layout.backups_dir / "dl-roundtrip.bundle"
        isolated_backup = OperationalBackupService(isolated_store)
        verified = isolated_backup.verify(extracted)
        assert verified.ok, verified.issues

        restored_root = (tmp_path / "isolated-restored").resolve()
        restored = isolated_backup.restore(extracted, restored_root)
        assert restored.ok, restored.issues
        assert (restored_root / "artifacts" / artifact.filename).read_bytes() == (
            b"download roundtrip bytes"
        )
        restored_script = (
            restored_root
            / "skills"
            / "imported"
            / "zip-skill"
            / installed.version_id
            / "package"
            / "scripts"
            / "run.sh"
        )
        assert restored_script.stat().st_mode & stat.S_IXUSR
        doctor = OperationalDoctor(OperationalStore(restored_root)).inspect(fx.workspace_id)
        assert doctor.health.value == "ok", doctor.issues

        # Removing manifest.sha256 from extracted copy must fail verify & restore.
        no_sha = isolated_store.layout.backups_dir / "no-sha.bundle"
        shutil.copytree(extracted, no_sha)
        (no_sha / "manifest.sha256").unlink()
        assert not isolated_backup.verify(no_sha).ok
        assert not isolated_backup.restore(no_sha, tmp_path / "no-sha-out").ok

        # Injecting archive failure after backup.create succeeds must keep bundle metadata
        # and report download_status=failed without publishing a partial ZIP.
        def boom(_backup, _root):
            raise OSError("disk full during zip")

        monkeypatch.setattr(routes, "_archive_bundle", boom)
        failed_dl = await finish(
            fx,
            await fx.client.post(
                "/v1/state-actions",
                {
                    "command_id": "cmd_dl_fail",
                    "action": "backup",
                    "name": "bundle-ok-zip-fail",
                    "confirmed": True,
                },
            ),
        )
        assert failed_dl["bundle_name"] == "bundle-ok-zip-fail.bundle"
        assert failed_dl["integrity_ok"]
        assert failed_dl["download"] is None

        # Post-replace archive parent directory sync failure marks download_status=unconfirmed
        # while preserving the ZIP file and bundle metadata.
        def unconfirmed_sync(_backup, root):
            zip_path = root.with_suffix(".zip")
            zip_path.write_bytes(b"PK")
            raise routes._ArchiveDurabilityError(zip_path.name)

        monkeypatch.setattr(routes, "_archive_bundle", unconfirmed_sync)
        unconf_resp = await fx.client.post(
            "/v1/state-actions",
            {
                "command_id": "cmd_dl_unconf",
                "action": "backup",
                "name": "bundle-ok-zip-unconf",
                "confirmed": True,
            },
        )
        unconf_dl = await finish(fx, unconf_resp)
        assert unconf_dl["bundle_name"] == "bundle-ok-zip-unconf.bundle"
        assert unconf_dl["download"] == "bundle-ok-zip-unconf.zip"
        assert unconf_dl["download_status"] == "unconfirmed"
        assert unconf_dl["download_error"] == "durability_unconfirmed"
        assert failed_dl["download_status"] == "failed"
        assert failed_dl["download_error"] == "archive_failed"
        backups_dir = OperationalStore(fx.state_root).layout.backups_dir
        assert (backups_dir / "bundle-ok-zip-fail.bundle").is_dir()
        assert not os.path.lexists(backups_dir / "bundle-ok-zip-fail.zip")
    finally:
        fx.close()


async def test_evicted_maintenance_job_reports_unavailable_without_replaying(tmp_path):
    fx = ServerFixture(tmp_path)
    try:
        for i in range(1, 130):
            resp = await fx.client.post(
                "/v1/state-actions",
                {"command_id": f"cmd_ev_{i}", "action": "cleanup_preview"},
            )
            await finish(fx, resp)
        evicted = (await fx.client.get("/v1/state-jobs/cmd_ev_1")).json()
        assert evicted["status"] == "interrupted"
        assert evicted["reason"] == "job_result_unavailable"
        assert "Core 已重启" not in evicted["message"]
        assert (await fx.client.get("/v1/state-jobs/cmd_ev_2")).json()["status"] == "completed"
        assert (await fx.client.get("/v1/state-jobs/cmd_ev_129")).json()["status"] == "completed"

        replay = await fx.client.post(
            "/v1/state-actions",
            {"command_id": "cmd_ev_1", "action": "cleanup_preview"},
        )
        assert replay.status == 202
        assert replay.json()["disposition"] == "replay"
        still_evicted = (await fx.client.get("/v1/state-jobs/cmd_ev_1")).json()
        assert still_evicted["reason"] == "job_result_unavailable"
    finally:
        fx.close()

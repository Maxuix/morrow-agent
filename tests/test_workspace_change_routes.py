import hashlib

import pytest

from morrow.adapters.local.restore import identity
from morrow.core.workspace_changes import FileManifest, WorkspaceChange
from test_stage8_core_api import ServerFixture, create_session_and_task


async def seed(fx, sid, task, *, path="a.txt", before=b"user\n", after=b"agent\n"):
    def work():
        c = fx.host.context
        snapshots = [
            c.api.artifacts.publish_workspace_snapshot(raw, session_id=sid, task_run_id=task)
            for raw in (before, after)
        ]
        manifests = [
            FileManifest(
                exists=True,
                sha256=hashlib.sha256(raw).hexdigest(),
                byte_size=len(raw),
                mode=0o644,
                snapshot_id=snapshot.artifact_id,
            )
            for raw, snapshot in zip((before, after), snapshots, strict=True)
        ]
        (fx.workspace_dir / path).write_bytes(after)
        (fx.workspace_dir / path).chmod(0o644)
        return c.journal.workspace_changes.insert(
            WorkspaceChange(
                change_id="chg_one",
                workspace_id=fx.workspace_id,
                root_identity=identity(fx.workspace_dir),
                session_id=sid,
                task_run_id=task,
                mutation_key="tex_one:1",
                path=path,
                operation="replace",
                before=manifests[0],
                after=manifests[1],
                effect_state="applied",
            )
        )

    return await fx.on_core(work)


@pytest.mark.asyncio
async def test_review_preview_apply_replay_and_scope(tmp_path):
    fx = ServerFixture(tmp_path)
    try:
        sid, task, _ = await create_session_and_task(fx.client)
        row = await seed(fx, sid, task)
        root = f"/v1/workspaces/{fx.workspace_id}/sessions/{sid}"
        response = await fx.client.get(root + "/changes?task_run_id=" + task)
        assert response.status == 200, response.body
        assert response.json()["items"][0]["restore_support"] == "ready"
        detail_alias = await fx.client.get(root + "/changes/chg_one?task_run_id=" + task)
        assert detail_alias.status == 404, detail_alias.body
        detail = await fx.client.get(root + "/changes/chg_one/diff?task_run_id=" + task)
        assert detail.status == 200, detail.body
        assert "-user" in detail.json()["diff"]
        body = {
            "command_id": "cmd_review",
            "change_ids": [row.change_id],
            "versions": {row.change_id: row.row_version},
            "task_run_id": task,
        }
        reviewed = await fx.client.request("POST", root + "/changes/review", body=body)
        assert reviewed.status == 200, reviewed.body
        assert (await fx.client.request("POST", root + "/changes/review", body=body)).status == 200
        body = {"command_id": "cmd_preview", "change_ids": [row.change_id], "task_run_id": task}
        response = await fx.client.request("POST", root + "/restores/preview", body=body)
        assert response.status == 200, response.body
        preview = response.json()
        body = {
            "command_id": "cmd_apply",
            "preview_id": preview["operation_id"],
            "preview_digest": preview["preview_digest"],
        }
        response = await fx.client.request("POST", root + "/restores", body=body)
        assert response.status == 200, response.body
        result = response.json()
        assert result["state"] == "completed"
        assert (fx.workspace_dir / "a.txt").read_bytes() == b"user\n"
        assert (await fx.client.request("POST", root + "/restores", body=body)).json() == result
        status = await fx.client.get(root + "/restores/" + result["operation_id"])
        assert status.json() == result
        other, _, _ = await create_session_and_task(fx.client)
        assert (
            await fx.client.get(root.replace(sid, other) + "/changes/chg_one/diff")
        ).status == 404
        assert (
            await fx.client.get(root.replace(sid, other) + "/restores/" + result["operation_id"])
        ).status == 404
    finally:
        fx.close()


@pytest.mark.asyncio
async def test_hunk_preview_is_scoped_and_persists_only_digests(tmp_path):
    fx = ServerFixture(tmp_path)
    try:
        sid, task, _ = await create_session_and_task(fx.client)
        row = await seed(fx, sid, task)
        root = f"/v1/workspaces/{fx.workspace_id}/sessions/{sid}"
        detail_alias = await fx.client.get(root + "/changes/chg_one?task_run_id=" + task)
        assert detail_alias.status == 404, detail_alias.body
        detail = await fx.client.get(root + "/changes/chg_one/diff?task_run_id=" + task)
        hunk_id = detail.json()["hunks"][0]["hunk_id"]
        body = {
            "command_id": "cmd_hunk",
            "change_ids": [row.change_id],
            "hunk_ids": [hunk_id],
            "task_run_id": task,
        }
        response = await fx.client.request("POST", root + "/restores/preview", body=body)
        assert response.status == 200, response.body
        op = response.json()
        assert "+user" in op["items"][0]["preview_diff"]
        url = root + "/restores/" + op["operation_id"]
        assert "preview_diff" not in (await fx.client.get(url)).json()["items"][0]
        assert (await fx.client.get(url + "?preview_diff=1")).json() == op
        other, _, _ = await create_session_and_task(fx.client)
        assert (await fx.client.get(url.replace(sid, other) + "?preview_diff=1")).status == 404
        body["hunk_ids"] = ["0" * 64]
        assert (
            await fx.client.request("POST", root + "/restores/preview", body=body)
        ).status == 409
        assert (fx.workspace_dir / "a.txt").read_bytes() == b"agent\n"
    finally:
        fx.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,key", [("review", "reviewed"), ("pin", "pinned"), ("reconcile", "reconciled")]
)
async def test_change_command_replay_preserves_response_selection_key(tmp_path, kind, key):
    fx = ServerFixture(tmp_path)
    try:
        sid, task, _ = await create_session_and_task(fx.client)
        row = await seed(fx, sid, task)
        url = f"/v1/workspaces/{fx.workspace_id}/sessions/{sid}/changes/{kind}"
        body = {"command_id": "cmd_same", "change_ids": [row.change_id], "task_run_id": task}
        if kind == "review":
            body["versions"] = {row.change_id: row.row_version}
        first = await fx.client.request("POST", url, body=body)
        replay = await fx.client.request("POST", url, body=body)
        assert first.status == replay.status == 200
        versions = {"versions": {row.change_id: row.row_version + 1}} if kind == "review" else {}
        assert first.json() == {"disposition": "accepted", key: [row.change_id], **versions}
        assert replay.json() == {"disposition": "replay", key: [row.change_id], **versions}
    finally:
        fx.close()


async def test_frozen_process_blocks_unload_and_source_restore_after_lazy_provider_load(
    tmp_path, monkeypatch
):
    from morrow.core.application import ApplicationError, ApplicationErrorCode

    fx = ServerFixture(tmp_path)
    try:
        other_dir = tmp_path / "other-workspace"
        other_dir.mkdir()

        def verify():
            registry = fx.host.context.workspaces
            service = fx.app.workspace_service
            identity = service.confirm(service.resolve(other_dir))
            workspace = identity.workspace_id
            context = registry.get(workspace)
            (control,) = context.execution_processes
            monkeypatch.setattr(control.tracked, "has_running", lambda: True)

            for load in (False, True):
                if load:
                    # The execution products have a different process service.
                    assert context.products.process is not control
                    assert len(context.execution_processes) == 2
                assert registry.busy(workspace)
                assert registry.source_write_busy(workspace)
                assert registry.source_write_busy(fx.workspace_id)
                with pytest.raises(ApplicationError) as err:
                    registry.unload(workspace)
                assert err.value.code is ApplicationErrorCode.BUSY

            monkeypatch.setattr(control.tracked, "has_running", lambda: False)
            assert not registry.busy(workspace)
            registry.unload(workspace)

        await fx.on_core(verify)
    finally:
        fx.close()


async def test_reconcile_receipt_binds_operation_path(tmp_path):
    fx = ServerFixture(tmp_path)
    try:
        sid, tid, _ = await create_session_and_task(fx.client)
        row = await seed(fx, sid, tid)
        path = f"/v1/workspaces/{fx.workspace_id}/sessions/{sid}/restores"

        async def preview(key):
            result = await fx.client.post(
                path + "/preview", dict(command_id=key, task_run_id=tid, change_ids=[row.change_id])
            )
            return result.json()["operation_id"]

        a, b = await preview("cmd_first"), await preview("cmd_second")

        async def check(op):
            return await fx.client.post(f"{path}/{op}/reconcile", {"command_id": "cmd_check"})

        assert (await check(a)).json()["operation_id"] == a
        assert (await check(a)).json()["operation_id"] == a
        assert (await check(b)).status == 409
    finally:
        fx.close()

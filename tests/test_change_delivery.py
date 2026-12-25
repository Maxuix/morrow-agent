"""Export is fixed historical material, and never modifies Git index or HEAD."""

import subprocess

import pytest

from morrow.application.change_delivery import ChangeDeliveryService, render_patch
from morrow.core.application import ApplicationError
from test_workspace_restore import fx as restore_fixture
from test_workspace_restore import record

fx = restore_fixture


def git(root, *args, input=None):
    return subprocess.run(
        ["git", "-C", str(root), *args], input=input, capture_output=True, check=True
    )


def export(fx, rows):
    rows = fx.restore.review(
        "ses_root", [r.change_id for r in rows], {r.change_id: r.row_version for r in rows}
    )
    data = ChangeDeliveryService(fx.restore).patch_material(
        "ses_root",
        [r.change_id for r in rows],
        {r.change_id: r.row_version for r in rows},
        selectors={},
    )
    return render_patch(*data)


@pytest.mark.parametrize(
    "before,after",
    [
        (b"user\r\nlast", b"agent\r\nlast"),
        (b"\xef\xbb\xbfbefore\n", b"\xef\xbb\xbfafter\n"),
        (None, b""),
        (None, b"new"),
        (b"deleted", None),
        (b"", None),
        (b"a\xc2\x85b\n", b"a\xc2\x85changed\n"),
    ],
)
def test_export_applies_exact_bytes_and_mode_without_current_edits(fx, tmp_path, before, after):
    row = record(fx, path="你好 name.txt", before=before, after=after)
    # Later user edits cannot enter a historical export.
    (fx.root / row.path).write_bytes(b"later private user edit")
    result = export(fx, [row])
    assert "later private user edit" not in result["patch"]
    assert result["complete"] and result["historical"]
    target = tmp_path / "apply"
    target.mkdir()
    git(target, "init", "-q")
    if before is not None:
        (target / row.path).write_bytes(before)
        (target / row.path).chmod(0o755)
    patch = result["patch"].encode()
    git(target, "apply", "--check", "-", input=patch)
    git(target, "apply", "-", input=patch)
    if after is None:
        assert not (target / row.path).exists()
    else:
        assert (target / row.path).read_bytes() == after
        assert (target / row.path).stat().st_mode & 0o777 == 0o755


def test_unreviewed_stale_and_gapped_selection_refuse(fx):
    delivery = ChangeDeliveryService(fx.restore)
    one = record(fx, before=b"one", after=b"two")
    with pytest.raises(ApplicationError, match="已审阅"):
        delivery.patch_material(
            "ses_root", [one.change_id], {one.change_id: one.row_version}, selectors={}
        )
    reviewed = fx.restore.review("ses_root", [one.change_id], {one.change_id: one.row_version})[0]
    with pytest.raises(ApplicationError, match="已审阅"):
        delivery.patch_material(
            "ses_root", [one.change_id], {one.change_id: one.row_version}, selectors={}
        )
    record(fx, before=b"two", after=b"three")
    three = record(fx, before=b"three", after=b"four")
    with pytest.raises(ApplicationError, match="间隙"):
        export(fx, [reviewed, three])


def test_continuous_reviewed_chain_exports_only_net_change(fx):
    one = record(fx, before=b"one", after=b"two")
    two = record(fx, before=b"two", after=b"three")
    patch = export(fx, [one, two])["patch"]
    assert "-one" in patch and "+three" in patch and "two" not in patch


def test_truncation_and_missing_snapshot_never_produce_partial_patch(fx, monkeypatch):
    import morrow.application.change_delivery as module

    row = record(fx, before=b"a", after=b"b")
    monkeypatch.setattr(module, "PATCH_BUDGET", 1)
    with pytest.raises(ApplicationError, match="截断"):
        export(fx, [row])


@pytest.mark.asyncio
async def test_delivery_routes_scope_review_and_git_index_preservation(tmp_path):
    from test_stage8_core_api import ServerFixture, create_session_and_task
    from test_workspace_change_routes import seed

    fx = ServerFixture(tmp_path)
    try:
        sid, task, _ = await create_session_and_task(fx.client)
        row = await seed(fx, sid, task)
        root = f"/v1/workspaces/{fx.workspace_id}/sessions/{sid}/changes"
        git(fx.workspace_dir, "init", "-q")
        git(fx.workspace_dir, "add", "a.txt")
        index = (fx.workspace_dir / ".git/index").read_bytes()
        response = await fx.client.get(root + "/git?task_run_id=" + task + "&staged=1")
        assert response.status == 200, response.body
        assert "+agent" in response.json()["diff"]["diff"]
        assert response.json()["diff"]["staged"] is True
        assert (fx.workspace_dir / ".git/index").read_bytes() == index
        body = dict(change_ids=[row.change_id], versions={row.change_id: 1}, task_run_id=task)
        assert (await fx.client.request("POST", root + "/export", body=body)).status == 409
        await fx.client.request("POST", root + "/review", body={**body, "command_id": "cmd_review"})
        body["versions"][row.change_id] = 2
        response = await fx.client.request("POST", root + "/export", body=body)
        assert response.status == 200, response.body
        assert "-user" in response.json()["patch"]
        assert (fx.workspace_dir / ".git/index").read_bytes() == index
        other, _, _ = await create_session_and_task(fx.client)
        assert (
            await fx.client.request("POST", root.replace(sid, other) + "/export", body=body)
        ).status == 404
        assert (
            await fx.client.get(root.replace(sid, other) + "/git?task_run_id=" + task)
        ).status == 404
        assert (
            await fx.client.get(root.replace(sid, other) + "/commands?task_run_id=" + task)
        ).status == 404
    finally:
        fx.close()


def test_move_patch_recreates_destination_and_removes_original(fx, tmp_path):
    row = record(fx, path="old.txt", before=b"bytes\n", after=b"bytes\n")
    row = fx.journal.workspace_changes.save(
        row.model_copy(update={"operation": "move", "destination_path": "new name.txt"})
    )
    patch = export(fx, [row])["patch"].encode()
    target = tmp_path / "apply"
    target.mkdir()
    git(target, "init", "-q")
    (target / "old.txt").write_bytes(b"bytes\n")
    (target / "old.txt").chmod(0o755)
    git(target, "apply", "-", input=patch)
    assert not (target / "old.txt").exists()
    assert (target / "new name.txt").read_bytes() == b"bytes\n"


def test_command_pages_bind_scope_execution_versions_and_workspace_sequence(fx, monkeypatch):
    from test_stage7_multi_agent_pipeline import _execution, _intent

    executions = [
        _execution(
            tool_execution_id=f"tex_page{i}",
            tool_name="bash",
            intent=_intent(tool_name="bash"),
            task_run_id="task_root",
            session_id="ses_root",
        )
        for i in range(11)
    ]
    monkeypatch.setattr(fx.journal, "list_task_executions", lambda *a: executions)
    delivery = ChangeDeliveryService(fx.restore)
    first = delivery.commands("ses_root", selectors={})
    assert first["total"] == 11 and len(first["items"]) == 10
    assert all(
        not item["commands"] and "未知" in item["coverage_message"] for item in first["items"]
    )
    second = delivery.commands("ses_root", selectors={}, cursor=first["next_cursor"])
    assert len(second["items"]) == 1 and second["next_cursor"] is None
    assert not {i["tool_execution_id"] for i in first["items"]} & {
        i["tool_execution_id"] for i in second["items"]
    }
    record(fx)
    with pytest.raises(ApplicationError, match="视图已更新"):
        delivery.commands("ses_root", selectors={}, cursor=first["next_cursor"])
    with pytest.raises(ApplicationError, match="游标无效"):
        delivery.commands("ses_root", selectors={}, cursor="malformed")

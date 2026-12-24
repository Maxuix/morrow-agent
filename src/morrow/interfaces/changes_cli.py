"""Review/restore through the existing Core owner, never a second filesystem writer."""

import json
from pathlib import Path
from urllib.parse import quote, urlencode
from uuid import uuid4

import typer

from morrow.interfaces.core_client import CoreClient, CoreConnectionError

changes_app = typer.Typer(help="查看任务文件变更，预览并撤销受控修改。")


def _client(state_root, workspace_id, session_id):
    client = CoreClient.discover(state_root, workspace_id)
    wid = workspace_id or client.workspace_id
    return client, f"/v1/workspaces/{quote(wid, safe='')}/sessions/{quote(session_id, safe='')}"


def _run(call):
    try:
        typer.echo(json.dumps(call(), ensure_ascii=False))
    except (CoreConnectionError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from None


@changes_app.command("list", help="列出指定任务的文件修改、覆盖范围及记录版本。")
def listing(
    session: str = typer.Option(..., "--session"),
    task: str = typer.Option(..., "--task"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    state_root: Path = typer.Option(Path.home() / ".morrow", "--state-root"),
    cursor: str | None = typer.Option(None, "--cursor"),
):
    def run():
        client, root = _client(state_root, workspace_id, session)
        return client.request(
            "GET",
            root
            + "/changes?"
            + urlencode({"task_run_id": task, **({"cursor": cursor} if cursor else {})}),
        )

    _run(run)


@changes_app.command("diff", help="查看历史文本差异及可选修改块 ID。")
def diff(
    session: str = typer.Option(..., "--session"),
    task: str = typer.Option(..., "--task"),
    change: str = typer.Option(..., "--change"),
    offset: int = typer.Option(0, "--offset"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    state_root: Path = typer.Option(Path.home() / ".morrow", "--state-root"),
):
    def run():
        client, root = _client(state_root, workspace_id, session)
        return client.request(
            "GET",
            root
            + "/changes/"
            + quote(change, safe="")
            + "/diff?"
            + urlencode({"task_run_id": task, "offset": offset}),
        )

    _run(run)


@changes_app.command("restore-preview", help="生成绑定所选修改和版本的恢复预览。")
def preview(
    session: str = typer.Option(..., "--session"),
    task: str = typer.Option(..., "--task"),
    change: list[str] = typer.Option(..., "--change"),
    hunk: list[str] | None = typer.Option(
        None, "--hunk", help="使用 changes diff 返回的修改块 ID。可重复，需属于同一次修改。"
    ),
    version: list[int] | None = typer.Option(
        None, "--version", help="按 --change 顺序提供 changes list 返回的 row_version。"
    ),
    command_id: str | None = typer.Option(None, "--command-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    state_root: Path = typer.Option(Path.home() / ".morrow", "--state-root"),
):
    cid = command_id or "cmd_" + uuid4().hex
    typer.echo("command_id: " + cid, err=True)

    def run():
        versions = _versions(change, version) if version else None
        client, root = _client(state_root, workspace_id, session)
        return client.request(
            "POST",
            root + "/restores/preview",
            {
                "command_id": cid,
                "change_ids": change,
                "task_run_id": task,
                **({"hunk_ids": hunk} if hunk else {}),
                **({"versions": versions} if versions is not None else {}),
            },
        )

    _run(run)


@changes_app.command("restore", help="核对预览摘要并明确确认写入。")
def restore(
    session: str = typer.Option(..., "--session"),
    preview: str = typer.Option(..., "--preview"),
    preview_digest: str = typer.Option(..., "--preview-digest"),
    command_id: str = typer.Option(..., "--command-id"),
    yes: bool = typer.Option(False, "--yes"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    state_root: Path = typer.Option(Path.home() / ".morrow", "--state-root"),
):
    def run():
        client, root = _client(state_root, workspace_id, session)
        url = root + "/restores/" + quote(preview, safe="")
        plan = client.request("GET", url if yes else url + "?preview_diff=1")
        if plan["preview_digest"] != preview_digest:
            raise ValueError("预览摘要不一致，请重新预览")
        if not yes:
            if plan["state"] == "previewed" and any(
                item.get("preview_unavailable") for item in plan["items"]
            ):
                raise ValueError("修改块预览已失效，请重新预览")
            typer.echo(json.dumps(plan, ensure_ascii=False, indent=2))
            typer.confirm("确认按此预览恢复这些文件？", abort=True)
        typer.echo("command_id: " + command_id, err=True)
        return client.request(
            "POST",
            root + "/restores",
            {"command_id": command_id, "preview_id": preview, "preview_digest": preview_digest},
        )

    _run(run)


@changes_app.command("restore-status", help="查询原预览或恢复结果及其操作版本。")
def status(
    session: str = typer.Option(..., "--session"),
    operation: str = typer.Option(..., "--operation"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    state_root: Path = typer.Option(Path.home() / ".morrow", "--state-root"),
):
    def run():
        client, root = _client(state_root, workspace_id, session)
        return client.request("GET", root + "/restores/" + quote(operation, safe=""))

    _run(run)


@changes_app.command("commands")
def commands(
    session: str = typer.Option(..., "--session"),
    task: str = typer.Option(..., "--task"),
    cursor: str | None = typer.Option(None, "--cursor"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    state_root: Path = typer.Option(Path.home() / ".morrow", "--state-root"),
):
    """查看声明范围、命令证据和输出引用。"""

    def run():
        client, root = _client(state_root, workspace_id, session)
        return client.request(
            "GET",
            root
            + "/changes/commands?"
            + urlencode(
                {
                    "task_run_id": task,
                    **({"cursor": cursor} if cursor else {}),
                }
            ),
        )

    _run(run)


@changes_app.command("git")
def git(
    session: str = typer.Option(..., "--session"),
    task: str = typer.Option(..., "--task"),
    staged: bool = typer.Option(False, "--staged"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    state_root: Path = typer.Option(Path.home() / ".morrow", "--state-root"),
):
    """只读 Git 状态和暂存/未暂存差异；不是任务修改归属。"""

    def run():
        client, root = _client(state_root, workspace_id, session)
        return client.request(
            "GET",
            root
            + "/changes/git?"
            + urlencode(
                {
                    "task_run_id": task,
                    "staged": "1" if staged else "0",
                }
            ),
        )

    _run(run)


def _versions(changes, versions):
    if (
        len(changes) != len(versions)
        or len(set(changes)) != len(changes)
        or any(v < 1 for v in versions)
    ):
        raise ValueError("每个 --change 必须按相同顺序提供一个正整数 --version")
    return dict(zip(changes, versions, strict=True))


@changes_app.command("review")
def review(
    session: str = typer.Option(..., "--session"),
    task: str = typer.Option(..., "--task"),
    change: list[str] = typer.Option(..., "--change"),
    version: list[int] = typer.Option(..., "--version"),
    command_id: str = typer.Option(..., "--command-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    state_root: Path = typer.Option(Path.home() / ".morrow", "--state-root"),
):
    """标记指定 row_version 的历史修改已审阅，不修改源码。"""

    def run():
        versions = _versions(change, version)
        client, root = _client(state_root, workspace_id, session)
        return client.request(
            "POST",
            root + "/changes/review",
            {
                "task_run_id": task,
                "change_ids": change,
                "versions": versions,
                "command_id": command_id,
            },
        )

    _run(run)


@changes_app.command("pin")
@changes_app.command("reconcile")
def maintain_changes(
    ctx: typer.Context,
    session: str = typer.Option(..., "--session"),
    task: str = typer.Option(..., "--task"),
    change: list[str] = typer.Option(..., "--change"),
    version: list[int] = typer.Option(
        ..., "--version", help="使用 changes list 返回的 row_version。"
    ),
    command_id: str = typer.Option(..., "--command-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    state_root: Path = typer.Option(Path.home() / ".morrow", "--state-root"),
):
    """使用指定记录版本固定快照或核对受控修改。"""

    def run():
        versions = _versions(change, version)
        client, root = _client(state_root, workspace_id, session)
        return client.request(
            "POST",
            root + "/changes/" + ctx.info_name,
            {
                "task_run_id": task,
                "change_ids": change,
                "versions": versions,
                "command_id": command_id,
            },
        )

    _run(run)


@changes_app.command("restore-reconcile")
def reconcile_restore(
    session: str = typer.Option(..., "--session"),
    operation: str = typer.Option(..., "--operation"),
    version: int = typer.Option(
        ..., "--version", min=1, help="使用 restore-status 返回的 row_version。"
    ),
    command_id: str = typer.Option(..., "--command-id"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    state_root: Path = typer.Option(Path.home() / ".morrow", "--state-root"),
):
    """依据磁盘证据核对中断的恢复。"""

    def run():
        client, root = _client(state_root, workspace_id, session)
        return client.request(
            "POST",
            root + "/restores/" + quote(operation, safe="") + "/reconcile",
            {"command_id": command_id, "row_version": version},
        )

    _run(run)


@changes_app.command("export-patch")
def export_patch(
    session: str = typer.Option(..., "--session"),
    task: str = typer.Option(..., "--task"),
    change: list[str] = typer.Option(..., "--change"),
    version: list[int] = typer.Option(..., "--version"),
    raw: bool = typer.Option(False, "--raw", help="只向 stdout 输出完整补丁，可重定向到文件。"),
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    state_root: Path = typer.Option(Path.home() / ".morrow", "--state-root"),
):
    """导出所选已审阅历史版本；不修改 Git 或工作区。"""

    def run():
        versions = _versions(change, version)
        client, root = _client(state_root, workspace_id, session)
        return client.request(
            "POST",
            root + "/changes/export",
            {
                "task_run_id": task,
                "change_ids": change,
                "versions": versions,
            },
        )

    if not raw:
        _run(run)
        return
    try:
        value = run()
        typer.echo(value["patch"], nl=False)
        typer.echo("历史补丁摘要：" + value["patch_digest"], err=True)
    except (CoreConnectionError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from None

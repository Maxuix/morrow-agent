"""CLI connection to an existing foreground Core, without another writer."""

import json
import math
import shlex
import time
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import quote
from uuid import uuid4

import typer
from pydantic import ValidationError

from morrow.application.command_catalog import (
    classify_runtime_slash_input,
    format_attach_help,
    resolve_attach_command,
    short_id,
)
from morrow.core.execution import _bounded_preview
from morrow.core.interactions import InteractionRequest, WorkflowRevisionReference
from morrow.interfaces.core_client import (
    CoreClient,
    CoreConnectionError,
    CoreRequestUncertainError,
)

_ATTACH_READONLY_ACTIONS = frozenset(
    {"history", "workflow-operations", "workflow-details", "receipt", "reply"}
)
_ATTACH_MUTATING_ACTIONS = frozenset(
    {
        "rename",
        "pin",
        "unpin",
        "archive",
        "unarchive",
        "fork",
        "new-task",
        "stop",
        "workflow-stop",
        "workflow-confirm",
        "workflow-reject",
    }
)
_ATTACH_ACTIONS = _ATTACH_READONLY_ACTIONS | _ATTACH_MUTATING_ACTIONS
_ATTACH_COMMAND_ARITIES: dict[str, tuple[int, ...]] = {
    "/exit": (1,),
    "/help": (1, 2),
    "/workflow-operations": (1,),
    "/workflow-details": (2,),
    "/workflow-confirm": (3,),
    "/workflow-reject": (3,),
    "/stop": (1, 3),
    "/receipt": (2,),
    "/reply": (2,),
}


@dataclass(frozen=True)
class _AttachIntent:
    mode: Literal["open_gui", "list", "message", "action", "interactive"]
    workspace_id: str | None
    session_id: str | None
    core_workspace_id: str | None
    message: str | None
    client_message_id: str | None
    wait_seconds: float
    workflow_reference: dict[str, object]
    workflow_run_id: str | None
    action: str | None
    operation_id: str | None
    expected_revision: int | None
    title: str | None
    checkpoint_id: str | None
    command_id: str | None
    create_command_id: str | None
    new_session: bool
    json_output: bool


@dataclass(frozen=True)
class _StopOutcome:
    stop_outcome: Literal["requested", "confirmed", "selection_required", "none"]
    target_kind: Literal["chat", "workflow", "none"]
    result: dict | None = None
    target_id: str | None = None
    expected_revision: int | None = None
    candidates: tuple[tuple[str, int], ...] = ()


def _require_non_empty(value: str | None, option: str) -> str | None:
    if value is not None and not value.strip():
        raise CoreConnectionError(f"{option} must not be empty")
    return value


def _attach_command_tokens(
    *,
    core_workspace_id: str | None,
    workspace_id: str | None = None,
    session_id: str | None = None,
    state_root: Path,
    extra: list[str] | tuple[str, ...] = (),
) -> list[str]:
    tokens = ["morrow", "attach"]
    if core_workspace_id:
        tokens.extend(["--core-workspace-id", core_workspace_id])
    if workspace_id:
        tokens.extend(["--workspace-id", workspace_id])
    if session_id:
        tokens.extend(["--session-id", session_id])
    tokens.extend(extra)
    if state_root != Path.home() / ".morrow":
        tokens.extend(["--state-root", str(state_root)])
    return tokens


def _plan_attach_intent(
    *,
    workspace_id: str | None,
    session_id: str | None,
    core_workspace_id: str | None,
    message: str | None,
    client_message_id: str | None,
    wait_seconds: float,
    workflow_reference: str | None,
    workflow_run_id: str | None,
    action: str | None,
    operation_id: str | None,
    expected_revision: int | None,
    title: str | None,
    checkpoint_id: str | None,
    command_id: str | None,
    create_command_id: str | None,
    new_session: bool,
    open_gui: bool,
    list_sessions: bool,
    json_output: bool,
) -> _AttachIntent:
    if not math.isfinite(wait_seconds) or wait_seconds < 0:
        raise CoreConnectionError("--wait-seconds must be finite")
    _require_non_empty(workspace_id, "--workspace-id")
    _require_non_empty(session_id, "--session-id")
    _require_non_empty(core_workspace_id, "--core-workspace-id")
    _require_non_empty(client_message_id, "--client-message-id")
    _require_non_empty(workflow_run_id, "--workflow-run-id")
    _require_non_empty(operation_id, "--operation-id")
    _require_non_empty(checkpoint_id, "--checkpoint-id")
    _require_non_empty(command_id, "--command-id")
    _require_non_empty(create_command_id, "--create-command-id")
    if expected_revision is not None and expected_revision < 1:
        raise CoreConnectionError("--expected-revision must be >= 1")
    reference = _workflow_reference(workflow_reference)

    if session_id is not None and new_session:
        raise CoreConnectionError("Choose either --session-id or --new-session, not both")
    if create_command_id is not None and not new_session:
        raise CoreConnectionError("--create-command-id requires --new-session")
    if message is not None and action is not None:
        raise CoreConnectionError("Cannot combine --message and --action")

    if open_gui:
        if (
            list_sessions
            or session_id is not None
            or new_session
            or message is not None
            or action is not None
            or workspace_id is not None
            or client_message_id is not None
            or workflow_reference is not None
            or workflow_run_id is not None
            or operation_id is not None
            or expected_revision is not None
            or title is not None
            or checkpoint_id is not None
            or command_id is not None
            or create_command_id is not None
        ):
            raise CoreConnectionError(
                "--open-gui cannot be combined with session, list, message, or action options"
            )
        mode: Literal["open_gui", "list", "message", "action", "interactive"] = "open_gui"
    elif list_sessions or (session_id is None and not new_session):
        if (
            session_id is not None
            or new_session
            or message is not None
            or action is not None
            or client_message_id is not None
            or workflow_reference is not None
            or workflow_run_id is not None
            or operation_id is not None
            or expected_revision is not None
            or title is not None
            or checkpoint_id is not None
            or command_id is not None
            or create_command_id is not None
        ):
            raise CoreConnectionError(
                "--message or --action requires --session-id or --new-session; list with --list"
            )
        mode = "list"
    elif message is not None:
        if not message.strip():
            raise CoreConnectionError("--message must not be empty")
        if (
            workflow_run_id is not None
            or operation_id is not None
            or expected_revision is not None
            or title is not None
            or checkpoint_id is not None
            or command_id is not None
        ):
            raise CoreConnectionError(
                "--message cannot be combined with action options or --command-id "
                "(use --client-message-id)"
            )
        try:
            InteractionRequest(
                client_message_id=client_message_id or ("cli." + uuid4().hex),
                text=message,
                workflow_reference=reference.get("workflow_reference"),
            )
        except ValidationError:
            raise CoreConnectionError("Invalid attach message or --client-message-id") from None
        mode = "message"
    elif action is not None:
        if action not in _ATTACH_ACTIONS:
            raise CoreConnectionError(f"Unsupported attach action: {action}")
        if workflow_reference is not None:
            raise CoreConnectionError("--workflow-reference cannot be combined with --action")
        if action == "rename":
            if title is None or not title.strip():
                raise CoreConnectionError("rename requires --title")
        elif title is not None:
            raise CoreConnectionError("--title is only valid with --action rename")
        if checkpoint_id is not None and action != "fork":
            raise CoreConnectionError("--checkpoint-id is only valid with --action fork")
        if action in {"receipt", "reply"}:
            if new_session:
                raise CoreConnectionError(f"--action {action} requires an existing --session-id")
            if client_message_id is None:
                raise CoreConnectionError(f"--action {action} requires --client-message-id")
        elif client_message_id is not None:
            raise CoreConnectionError(
                "--client-message-id is only valid with --message or --action receipt/reply"
            )
        if action in {"workflow-details", "workflow-confirm", "workflow-reject"}:
            if operation_id is None:
                raise CoreConnectionError(f"{action} requires --operation-id")
        elif operation_id is not None and action != "workflow-operations":
            raise CoreConnectionError(
                "--operation-id is only valid with workflow operation actions"
            )
        if action == "workflow-stop":
            if workflow_run_id is None or expected_revision is None:
                raise CoreConnectionError(
                    "Workflow stop requires a run ID and its shown row version"
                )
        elif action == "stop":
            if workflow_run_id is None and expected_revision is not None:
                raise CoreConnectionError("Specify a workflow run ID with its row version")
            if workflow_run_id is not None and expected_revision is None:
                raise CoreConnectionError(
                    "Workflow stop requires a run ID and its shown row version"
                )
        elif workflow_run_id is not None:
            raise CoreConnectionError("--workflow-run-id is only valid with stop or workflow-stop")
        if action in {"workflow-confirm", "workflow-reject"}:
            if expected_revision is None:
                raise CoreConnectionError(
                    "Workflow decision requires an operation ID and its shown revision"
                )
        elif expected_revision is not None and action not in {"stop", "workflow-stop"}:
            raise CoreConnectionError(
                "--expected-revision is only valid with workflow decisions/stop"
            )
        if command_id is not None and action in _ATTACH_READONLY_ACTIONS:
            raise CoreConnectionError(f"--command-id is not used by read-only action {action}")
        mode = "action"
    else:
        if (
            client_message_id is not None
            or workflow_run_id is not None
            or operation_id is not None
            or expected_revision is not None
            or title is not None
            or checkpoint_id is not None
            or command_id is not None
        ):
            raise CoreConnectionError(
                "Interactive attach does not accept action options or --command-id "
                "(use --create-command-id for --new-session)"
            )
        if json_output:
            raise CoreConnectionError("--json cannot be used in interactive attach mode")
        mode = "interactive"

    return _AttachIntent(
        mode=mode,
        workspace_id=workspace_id,
        session_id=session_id,
        core_workspace_id=core_workspace_id,
        message=message,
        client_message_id=client_message_id,
        wait_seconds=wait_seconds,
        workflow_reference=reference,
        workflow_run_id=workflow_run_id,
        action=action,
        operation_id=operation_id,
        expected_revision=expected_revision,
        title=title,
        checkpoint_id=checkpoint_id,
        command_id=command_id,
        create_command_id=create_command_id,
        new_session=new_session,
        json_output=json_output,
    )


def _workflow_endpoint(path, operation_id=None):
    root = path + "/workflow-operations"
    return root if operation_id is None else root + "/" + quote(operation_id, safe="")


def _show_workflow_proposals(client, path, operation_id=None):
    payload = client.request("GET", _workflow_endpoint(path, operation_id))
    items = payload.get("operations", [payload.get("operation")])
    for item in items:
        if item is None:
            continue
        target = item["target_id"]
        if item.get("target_row_version") is not None:
            target += " v" + str(item["target_row_version"])
        header = [
            f"{item['command_id']} v{item['revision']} · {item['state']}",
            f"{item['action']} · {target}",
        ]
        if item.get("draft_version"):
            header.append("Draft version: " + str(item["draft_version"]))
        if item.get("parent_run_id"):
            header.append("Parent run: " + item["parent_run_id"])
        if item.get("access_mode"):
            header.append("Access: " + item["access_mode"])
        if item.get("result_run_id"):
            header.append("Run: " + item["result_run_id"])
        if item.get("message"):
            header.append(item["message"])
        if item.get("node_run_id"):
            header.append("Node: " + item["node_run_id"])
        if item.get("segment_id"):
            header.append("Segment: " + item["segment_id"])
        if item.get("input_delivery"):
            header.append("Delivery: " + item["input_delivery"])
        task = item.get("task", {})
        impact = item.get("plan_impact", {}) if item["state"] == "pending" else {}
        plan_lines = [
            f"{label}: "
            + ", ".join(value if isinstance(value, str) else " → ".join(value) for value in values)
            for key, label in (
                ("writing_nodes", "Writable nodes"),
                ("added_node_ids", "Added nodes"),
                ("removed_node_ids", "Removed nodes"),
                ("changed_node_ids", "Changed nodes"),
                ("added_edges", "Added dependencies"),
                ("removed_edges", "Removed dependencies"),
            )
            if (values := impact.get(key))
        ]
        lines = [
            *plan_lines,
            task.get("objective", ""),
            *task.get("scope", ()),
            *task.get("constraints", ()),
            item.get("input_preview", ""),
        ]
        confirm = (
            [
                f"/workflow-confirm {item['command_id']} {item['revision']}",
                f"/workflow-reject {item['command_id']} {item['revision']}",
            ]
            if item["state"] == "pending"
            else []
        )
        teaser = [line for text in lines for line in text.splitlines() if line.strip()]
        budget = 40 - len(header) - len(confirm)
        if len(teaser) > budget or any(len(line) > 240 for line in teaser):
            budget -= 1
            confirm.insert(0, f"Full preview: /workflow-details {item['command_id']}")
        typer.echo("\n".join(_bounded_preview(tuple(header + teaser[:budget] + confirm))))


def _workflow_decision(client, path, operation_id, version, choice):
    if not operation_id or version is None or version < 1:
        raise CoreConnectionError(
            "Workflow decision requires an operation ID and its shown revision"
        )
    return client.request(
        "POST",
        _workflow_endpoint(path, operation_id),
        {
            "expected_revision": version,
            "choice": choice,
        },
    )


def _workflow_reference(value):
    if value is None:
        return {}
    definition, _, revision = value.partition("@")
    try:
        reference = WorkflowRevisionReference(
            workflow_definition_id=definition, workflow_revision_id=revision
        )
    except ValidationError:
        raise CoreConnectionError("--workflow-reference requires DEFINITION@REVISION") from None
    return {"workflow_reference": reference.model_dump(mode="json")}


def _stop_workflow(client, path, run_id, version, command_id):
    if not run_id or version is None or version < 1:
        raise CoreConnectionError("Workflow stop requires a run ID and its shown row version")
    return client.request(
        "POST",
        _workflow_endpoint(path),
        {
            "command_id": command_id,
            "action": "cancel",
            "workflow_run_id": run_id,
            "expected_row_version": version,
        },
    )


def _classify_stop_result(
    result: object, *, target_kind: Literal["chat", "workflow"], target_id: str | None = None
) -> Literal["requested", "confirmed"]:
    if not isinstance(result, dict):
        return "requested"
    if target_kind == "chat":
        inner = result.get("result") if isinstance(result.get("result"), dict) else result
        disposition = inner.get("disposition")
        status = inner.get("status")
        if (
            disposition == "already_terminal"
            or inner.get("confirmed") is True
            or status in {"stopped", "cancelled", "completed", "settled"}
        ):
            return "confirmed"
        if (
            disposition == "requested"
            or inner.get("outcome") in {"requested", "accepted", "queued"}
            or status in {"requested", "stopping", "pending", "queued"}
        ):
            return "requested"
        if disposition == "replay":
            active = inner.get("active_agent_run_id")
            if active in (None, "") or (target_id is not None and active != target_id):
                return "confirmed"
            return "requested"
        if inner.get("stopped") is True:
            return "confirmed"
        return "requested"
    op = result.get("operation") if isinstance(result.get("operation"), dict) else result
    if (
        op.get("confirmed") is True
        or op.get("state") in {"cancelled", "completed", "settled", "stopped"}
        or op.get("status") in {"cancelled", "completed", "settled", "stopped"}
    ):
        return "confirmed"
    return "requested"


def _stop_target(
    client,
    path,
    command_id,
    *,
    run_id=None,
    version=None,
    explicit=False,
) -> _StopOutcome:
    if explicit or run_id is not None:
        result = _stop_workflow(client, path, run_id, version, command_id)
        return _StopOutcome(
            stop_outcome=_classify_stop_result(result, target_kind="workflow", target_id=run_id),
            target_kind="workflow",
            result=result,
            target_id=run_id,
            expected_revision=version,
        )
    if version is not None:
        raise CoreConnectionError("Specify a workflow run ID with its row version")
    queue = client.request("GET", path + "/queue")
    if agent_run_id := queue["active_agent_run_id"]:
        result = client.request(
            "POST",
            path + "/control",
            {
                "command_id": command_id,
                "action": "stop",
                "target_agent_run_id": agent_run_id,
                "expected_revision": queue["revision"],
            },
        )
        return _StopOutcome(
            stop_outcome=_classify_stop_result(result, target_kind="chat", target_id=agent_run_id),
            target_kind="chat",
            result=result,
            target_id=agent_run_id,
            expected_revision=queue["revision"],
        )

    snapshot = client.request("GET", path + "/snapshot")
    execution = snapshot.get("execution") or {}
    targets = tuple(
        (item["workflow_run_id"], item["row_version"])
        for item in execution.get("executions", ())
        if item.get("owner") == "workflow"
        and item.get("control_channel") in {"workflow_operation", "workflow_run"}
        and "stop" in item.get("allowed_actions", ())
        and item.get("workflow_run_id")
        and isinstance(item.get("row_version"), int)
        and item["row_version"] > 0
    )
    if targets:
        return _StopOutcome(
            stop_outcome="selection_required",
            target_kind="workflow",
            candidates=targets,
        )
    return _StopOutcome(stop_outcome="none", target_kind="none")


def _emit_stop_outcome(
    outcome: _StopOutcome, *, workspace_id: str, session_id: str, json_output: bool = False
) -> None:
    if json_output:
        payload: dict[str, object] = {
            "stop_outcome": outcome.stop_outcome,
            "target_kind": outcome.target_kind,
            "workspace_id": workspace_id,
            "session_id": session_id,
        }
        if outcome.target_id is not None:
            key_name = (
                "workflow_run_id" if outcome.target_kind == "workflow" else "target_agent_run_id"
            )
            payload[key_name] = outcome.target_id
        if outcome.expected_revision is not None:
            rev_name = (
                "expected_row_version" if outcome.target_kind == "workflow" else "expected_revision"
            )
            payload[rev_name] = outcome.expected_revision
        if outcome.candidates:
            payload["candidates"] = [
                {"workflow_run_id": target, "row_version": row_version}
                for target, row_version in outcome.candidates
            ]
        elif outcome.stop_outcome == "none":
            payload["candidates"] = []
        if outcome.result is not None:
            payload["result"] = outcome.result
        typer.echo(json.dumps(payload, ensure_ascii=False))
        return

    if outcome.stop_outcome == "selection_required":
        typer.echo("Choose a workflow to stop by ID and row version.")
        for target, row_version in outcome.candidates:
            typer.echo(f"/stop {target} {row_version}")
            typer.echo(
                f"  --action stop --workflow-run-id {target} --expected-revision {row_version}"
            )
        return
    if outcome.stop_outcome == "none":
        typer.echo("No stoppable run in this session.")
        return

    if outcome.target_kind == "chat":
        if outcome.stop_outcome == "confirmed":
            typer.echo(
                f"Stop confirmed for agent run {outcome.target_id} "
                f"(queue revision {outcome.expected_revision}).",
                err=True,
            )
        else:
            typer.echo(
                f"Stop requested for agent run {outcome.target_id} "
                f"(queue revision {outcome.expected_revision}); "
                "check session/queue status to confirm termination.",
                err=True,
            )
    else:
        if outcome.stop_outcome == "confirmed":
            typer.echo(
                f"Workflow stop confirmed for {outcome.target_id} "
                f"(row version {outcome.expected_revision}).",
                err=True,
            )
        else:
            typer.echo(
                f"Workflow stop requested for {outcome.target_id} "
                f"(row version {outcome.expected_revision}); "
                "check workflow status to confirm settled state.",
                err=True,
            )
    typer.echo(json.dumps(outcome.result, ensure_ascii=False))


def _receipt_path(path, key):
    return path + "/interactions/" + quote(key, safe="")


def _fetch_receipt_payload(
    client, path, key, *, workspace_id: str | None = None, session_id: str | None = None
) -> dict:
    payload = client.request("GET", _receipt_path(path, key))
    enriched = dict(payload)
    if workspace_id is not None:
        enriched.setdefault("workspace_id", workspace_id)
    if session_id is not None:
        enriched.setdefault("session_id", session_id)
    enriched.setdefault("client_message_id", key)
    receipt = enriched.get("receipt")
    if isinstance(receipt, dict) and receipt.get("status") in {"queued", "consumed"}:
        scope = f" in {workspace_id} / {session_id}" if workspace_id and session_id else ""
        typer.echo(
            f"Input {key}{scope} has status {receipt['status']} (not completed yet).",
            err=True,
        )
    return enriched


def _wait_for_receipt(
    client,
    path,
    key,
    *,
    window=30.0,
    monotonic=None,
    sleep=None,
    workspace_id: str | None = None,
    session_id: str | None = None,
    stop_command: str | None = None,
):
    now = monotonic or time.monotonic
    wait = sleep or time.sleep
    deadline = now() + window
    delay = 0.1
    last_status = None
    wait_notice_shown = False
    scope = f"（工作区 {workspace_id} / 会话 {session_id}）" if workspace_id and session_id else ""

    def query(endpoint):
        remaining = deadline - now()
        if remaining <= 0:
            raise TimeoutError
        return client.request("GET", endpoint, timeout=min(remaining, 5.0))

    try:
        while now() < deadline:
            receipt = query(_receipt_path(path, key))["receipt"]
            last_status = receipt["status"]
            if last_status in {"settled", "blocked", "withdrawn"}:
                return receipt
            if last_status == "queued" and query(path + "/queue")["paused"]:
                typer.echo(
                    f"消息 {key}{scope} 处于暂停队列中，请先在 Core 恢复队列，切勿重发；"
                    f"可用 /receipt {key} 核对回执状态，或用 /reply {key} 获取回复正文。"
                )
                return None
            remaining = deadline - now()
            if remaining > 0:
                if not wait_notice_shown:
                    wait_notice_shown = True
                    typer.echo(
                        f"正在等待 Core 回复（最多 {window:g}s）；等待期间本终端输入暂不受理，"
                        "请勿在此输入 /help 或 /stop。",
                        err=True,
                    )
                    if stop_command:
                        typer.echo(
                            "按 Ctrl+C 仅断开本客户端（Core 继续运行）；"
                            f"如需在阻塞期间停止当前运行，请在另一终端执行：\n  {stop_command}",
                            err=True,
                        )
                    else:
                        typer.echo("按 Ctrl+C 仅断开本客户端（Core 继续运行）。", err=True)
                wait(min(delay, remaining))
                delay = min(delay * 2, 1.0)
    except CoreConnectionError:
        typer.echo(
            f"回执查询中断：消息 {key}{scope}。请勿重发；"
            f"可用 /receipt {key} 核对回执状态，或用 /reply {key} 获取回复正文。",
            err=True,
        )
        return None
    except TimeoutError:
        pass
    status_message = f"最后状态：{last_status}。" if last_status else ""
    typer.echo(
        f"等待回执超时：消息 {key}{scope}。{status_message}"
        f"请勿重发；可用 /receipt {key} 核对回执状态，或用 /reply {key} 获取回复正文。"
    )
    return None


def _resolve_reply_details(client, path, key, receipt) -> dict[str, object]:
    status = receipt["status"]
    reason = receipt.get("reason")
    turn_id = receipt.get("turn_id")
    if status != "settled":
        return {
            "client_message_id": key,
            "status": status,
            "turn_id": turn_id,
            "reply": None,
            "reason": reason,
            "finish_reason": None,
            "content_expired": False,
        }
    if not turn_id:
        return {
            "client_message_id": key,
            "status": status,
            "turn_id": None,
            "reply": None,
            "reason": reason,
            "finish_reason": None,
            "content_expired": False,
        }

    before = None
    visited = set()
    finish_reason = None
    content_expired = False
    while True:
        suffix = "?before=" + quote(before, safe="") if before else ""
        page = client.request("GET", path + "/timeline" + suffix)
        for item in reversed(page["items"]):
            source = item["source"]
            if source.get("turn_id") != turn_id:
                continue
            if item["kind"] in {"turn_status", "interruption"}:
                status_payload = item.get("content")
                if isinstance(status_payload, dict):
                    finish_reason = status_payload.get("finish_reason")
            if item["kind"] != "assistant_message":
                continue
            body = item.get("content")
            if body is None and item.get("content_ref") and source.get("record_id"):
                try:
                    content_payload = client.request(
                        "GET", path + "/content/" + quote(source["record_id"], safe="")
                    )
                except CoreConnectionError:
                    content_expired = True
                    body = None
                else:
                    body = content_payload.get("content")
                    if body is None or content_payload.get("expired") is True:
                        content_expired = True
                        body = None
            if body is not None:
                return {
                    "client_message_id": key,
                    "status": status,
                    "turn_id": turn_id,
                    "reply": body,
                    "reason": reason,
                    "finish_reason": finish_reason,
                    "content_expired": False,
                }
        before = page.get("next_cursor")
        if not before or before in visited:
            break
        visited.add(before)
    return {
        "client_message_id": key,
        "status": status,
        "turn_id": turn_id,
        "reply": None,
        "reason": reason,
        "finish_reason": finish_reason,
        "content_expired": content_expired,
    }


def _show_reply(
    client,
    path,
    key,
    receipt,
    *,
    workspace_id: str | None = None,
    session_id: str | None = None,
    json_output: bool = False,
):
    details = _resolve_reply_details(client, path, key, receipt)
    if json_output:
        payload = {
            **({"workspace_id": workspace_id} if workspace_id is not None else {}),
            **({"session_id": session_id} if session_id is not None else {}),
            **details,
        }
        typer.echo(json.dumps(payload, ensure_ascii=False))
        return
    if details["reply"] is not None:
        typer.echo(details["reply"])
        return
    status = details["status"]
    reason = details["reason"]
    scope = f" in {workspace_id} / {session_id}" if workspace_id and session_id else ""
    if status != "settled":
        pending_note = " (not completed yet)" if status in {"queued", "consumed"} else ""
        reason_note = f" Reason: {reason}." if reason else ""
        check_note = f" Check with /receipt {key}." if status in {"queued", "consumed"} else ""
        typer.echo(f"Input {key}{scope} is {status}{pending_note}.{reason_note}{check_note}")
        return
    turn_id = details["turn_id"]
    if not turn_id:
        typer.echo(
            f"Input {key}{scope} settled without a chat turn; has no chat reply. Check with /receipt {key}."
        )
        return
    if details["content_expired"]:
        typer.echo(
            f"Reply content for input {key}{scope} (turn {turn_id}) has expired or is no longer available."
        )
        return
    finish_reason = details["finish_reason"]
    detail = f" ({finish_reason})" if finish_reason else ""
    typer.echo(f"No final reply found for input {key}{scope}{detail}.")


def _parse_attach_slash_command(text: str) -> tuple[str, tuple[str, ...]] | None:
    parts = text.strip().split()
    if not parts:
        return None
    head = parts[0].casefold()
    spec = resolve_attach_command(head)
    if spec is None:
        return None
    if spec.name == "/exit":
        if len(parts) != 1:
            raise CoreConnectionError("用法：/exit（不接受额外参数）")
        return "/exit", tuple(parts)
    allowed = _ATTACH_COMMAND_ARITIES.get(spec.name, (1,))
    if len(parts) not in allowed:
        syntax = spec.attach_syntax or spec.syntax
        raise CoreConnectionError(f"Check the command arguments and try again (usage: {syntax})")
    if spec.name in {"/workflow-confirm", "/workflow-reject"} or (
        spec.name == "/stop" and len(parts) == 3
    ):
        version = int(parts[2])
        if version < 1:
            raise CoreConnectionError("Invalid command version")
    return spec.name, tuple(parts)


def attach(
    workspace_id: str | None = typer.Option(None, "--workspace-id"),
    session_id: str | None = typer.Option(None, "--session-id"),
    core_workspace_id: str | None = typer.Option(None, "--core-workspace-id"),
    message: str | None = typer.Option(None, "--message", "-m"),
    client_message_id: str | None = typer.Option(None, "--client-message-id"),
    wait_seconds: float = typer.Option(
        30.0,
        "--wait-seconds",
        min=0.0,
        help="Seconds to wait for a reply in the interactive prompt only (--message returns an immediate receipt).",
    ),
    workflow_reference: str | None = typer.Option(
        None, "--workflow-reference", help="Exact published DEFINITION@REVISION for chat."
    ),
    workflow_run_id: str | None = typer.Option(None, "--workflow-run-id"),
    action: str | None = typer.Option(
        None,
        "--action",
        help="history/rename/pin/unpin/archive/unarchive/fork/new-task/stop/receipt/reply/"
        "workflow-operations/workflow-details/workflow-confirm/workflow-reject/workflow-stop. "
        "Stop targets active chat unless --workflow-run-id and --expected-revision are provided.",
    ),
    operation_id: str | None = typer.Option(None, "--operation-id"),
    expected_revision: int | None = typer.Option(None, "--expected-revision"),
    title: str | None = typer.Option(None, "--title"),
    checkpoint_id: str | None = typer.Option(None, "--checkpoint-id"),
    command_id: str | None = typer.Option(None, "--command-id"),
    create_command_id: str | None = typer.Option(
        None,
        "--create-command-id",
        help="Replayable command ID used solely to create or reconcile a --new-session request.",
    ),
    new_session: bool = typer.Option(False, "--new-session"),
    open_gui: bool = typer.Option(False, "--open-gui"),
    list_sessions: bool = typer.Option(False, "--list"),
    json_output: bool = typer.Option(
        False, "--json", help="Emit structured JSON output for non-interactive commands."
    ),
    state_root: Path = typer.Option(Path.home() / ".morrow", "--state-root", hidden=True),
):
    """连接已有 Core。/stop 停止普通运行，工作流须提供运行 ID 和行版本。"""
    in_flight_write: str | None = None
    unreconciled_write: str | None = None
    try:
        intent = _plan_attach_intent(
            workspace_id=workspace_id,
            session_id=session_id,
            core_workspace_id=core_workspace_id,
            message=message,
            client_message_id=client_message_id,
            wait_seconds=wait_seconds,
            workflow_reference=workflow_reference,
            workflow_run_id=workflow_run_id,
            action=action,
            operation_id=operation_id,
            expected_revision=expected_revision,
            title=title,
            checkpoint_id=checkpoint_id,
            command_id=command_id,
            create_command_id=create_command_id,
            new_session=new_session,
            open_gui=open_gui,
            list_sessions=list_sessions,
            json_output=json_output,
        )
        client = CoreClient.discover(state_root, intent.core_workspace_id)
        if intent.mode == "open_gui":
            gui_url = client.base_url.rstrip("/") + "/"
            webbrowser.open(gui_url)
            if intent.json_output:
                typer.echo(
                    json.dumps(
                        {"opened": True, "url": gui_url, "core_workspace_id": client.workspace_id},
                        ensure_ascii=False,
                    )
                )
            return
        workspace_id = intent.workspace_id or client.workspace_id
        root = "/v1/workspaces/" + quote(workspace_id, safe="") + "/sessions"
        if intent.mode == "list":
            typer.echo(
                json.dumps(client.request("GET", root + "?archived=false"), ensure_ascii=False)
            )
            return
        if intent.new_session:
            create_cid = intent.create_command_id or ("cmd_" + uuid4().hex)
            list_cmd = _attach_command_tokens(
                core_workspace_id=client.workspace_id,
                workspace_id=workspace_id,
                state_root=state_root,
                extra=["--list"],
            )
            typer.echo(
                f"workspace_id: {workspace_id} create_command_id: {create_cid} "
                f"(if creation response is lost, inspect with {shlex.join(list_cmd)} or retry "
                f"with --new-session --create-command-id {create_cid}; do not blindly retry --new-session)",
                err=True,
            )
            try:
                created = client.request("POST", root, {"command_id": create_cid})
                session_id = created["result"]["session"]["session_id"]
            except CoreConnectionError as exc:
                raise CoreConnectionError(
                    f"{exc} (session creation status is unconfirmed in {workspace_id}; "
                    f"inspect with {shlex.join(list_cmd)} or replay with "
                    f"--new-session --create-command-id {create_cid}, do not blind-retry --new-session)"
                ) from None
            except (KeyError, TypeError):
                raise CoreConnectionError(
                    f"Unable to confirm created session in {workspace_id}; "
                    f"inspect with {shlex.join(list_cmd)} before retrying"
                ) from None
        else:
            session_id = intent.session_id
        path = root + "/" + quote(session_id, safe="")
        session = client.request("GET", path)["session"]
        if intent.mode == "action":
            act = intent.action
            cid = intent.command_id or ("cmd_" + uuid4().hex)
            if act == "history":
                result = client.request("GET", path + "/timeline")
            elif act == "receipt":
                result = _fetch_receipt_payload(
                    client,
                    path,
                    intent.client_message_id,
                    workspace_id=workspace_id,
                    session_id=session_id,
                )
            elif act == "reply":
                receipt = client.request("GET", _receipt_path(path, intent.client_message_id))[
                    "receipt"
                ]
                _show_reply(
                    client,
                    path,
                    intent.client_message_id,
                    receipt,
                    workspace_id=workspace_id,
                    session_id=session_id,
                    json_output=intent.json_output,
                )
                return
            elif act == "workflow-operations":
                if intent.json_output:
                    result = client.request("GET", _workflow_endpoint(path, intent.operation_id))
                else:
                    _show_workflow_proposals(client, path, intent.operation_id)
                    return
            elif act == "workflow-details":
                result = client.request("GET", _workflow_endpoint(path, intent.operation_id))
            elif act in {"workflow-confirm", "workflow-reject"}:
                result = _workflow_decision(
                    client,
                    path,
                    intent.operation_id,
                    intent.expected_revision,
                    act.removeprefix("workflow-"),
                )
            elif act in {"rename", "pin", "unpin"}:
                metadata = client.request("GET", path + "/metadata")
                result = client.request(
                    "PATCH",
                    path + "/metadata",
                    {
                        "command_id": cid,
                        "expected_revision": metadata["revision"],
                        **(
                            {"title": intent.title} if act == "rename" else {"pinned": act == "pin"}
                        ),
                    },
                )
            elif act in {"archive", "unarchive"}:
                result = client.request(
                    "POST",
                    path + "/" + act,
                    {"command_id": cid, "expected_updated_at": session["updated_at"]},
                )
            elif act == "fork":
                result = client.request(
                    "POST",
                    path + "/fork",
                    {
                        "command_id": cid,
                        **({"checkpoint_id": intent.checkpoint_id} if intent.checkpoint_id else {}),
                    },
                )
            elif act == "new-task":
                result = client.request(
                    "POST", path + "/commands", {"command_id": cid, "action": "task"}
                )
            elif act in {"stop", "workflow-stop"}:
                outcome = _stop_target(
                    client,
                    path,
                    cid,
                    run_id=intent.workflow_run_id,
                    version=intent.expected_revision,
                    explicit=act == "workflow-stop",
                )
                _emit_stop_outcome(
                    outcome,
                    workspace_id=workspace_id,
                    session_id=session_id,
                    json_output=intent.json_output,
                )
                return
            else:
                raise CoreConnectionError("Unsupported attach action")
            typer.echo(json.dumps(result, ensure_ascii=False))
            return
        if intent.mode == "message":
            key = intent.client_message_id or ("cli." + uuid4().hex)
            reconcile_cmd = _attach_command_tokens(
                core_workspace_id=client.workspace_id,
                workspace_id=workspace_id,
                session_id=session_id,
                state_root=state_root,
                extra=["--action", "receipt", "--client-message-id", key],
            )
            # Print the non-secret session and message identity before sending, so an
            # uncertain connection can be reconciled read-only or retried identically.
            typer.echo(
                f"workspace_id: {workspace_id} session_id: {session_id} client_message_id: {key} "
                f"(reconcile: {shlex.join(reconcile_cmd)}; retry with same --session-id, "
                f"--client-message-id, text and workflow reference; do not blind-retry --new-session)",
                err=True,
            )
            try:
                response = client.request(
                    "POST",
                    path + "/interactions",
                    {
                        "client_message_id": key,
                        "text": intent.message,
                        **intent.workflow_reference,
                    },
                )
            except CoreConnectionError as exc:
                raise CoreConnectionError(
                    f"{exc} (workspace: {workspace_id}, session: {session_id}, "
                    f"client_message_id: {key}; reconcile read-only with "
                    f"{shlex.join(reconcile_cmd)})"
                ) from None
            if intent.json_output:
                payload = dict(response)
                payload.setdefault("workspace_id", workspace_id)
                payload.setdefault("session_id", session_id)
                payload.setdefault("client_message_id", key)
                typer.echo(json.dumps(payload, ensure_ascii=False))
            else:
                typer.echo(json.dumps(response, ensure_ascii=False))
            return
        stop_command = _attach_command_tokens(
            core_workspace_id=client.workspace_id,
            workspace_id=workspace_id,
            session_id=session_id,
            state_root=state_root,
            extra=["--action", "stop"],
        )
        stop_command_text = shlex.join(stop_command)
        typer.echo(f"已连接目标：工作区 {short_id(workspace_id)} / 会话 {short_id(session_id)}")
        typer.echo("/exit 或 Ctrl+C 仅断开连接（不停止 Core）；/stop 停止当前会话活动运行。")
        typer.echo("输入 /help 看可用命令（含 /receipt 查回执、/reply 取回复、工作流控制）。")
        while True:
            text = typer.prompt("你（attach）", prompt_suffix="> ")
            if not text.strip():
                continue
            try:
                parsed = _parse_attach_slash_command(text)
                if parsed is not None:
                    cmd_name, parts = parsed
                    if cmd_name == "/exit":
                        typer.echo("已断开 attach 连接；Core 继续运行。")
                        break
                    if cmd_name == "/help":
                        topic = parts[1] if len(parts) == 2 else None
                        for line in format_attach_help(topic):
                            typer.echo(line)
                        continue
                    if cmd_name == "/workflow-operations":
                        _show_workflow_proposals(client, path)
                        continue
                    if cmd_name == "/workflow-details":
                        typer.echo(
                            json.dumps(
                                client.request("GET", _workflow_endpoint(path, parts[1])),
                                ensure_ascii=False,
                            )
                        )
                        continue
                    if cmd_name in {"/workflow-confirm", "/workflow-reject"}:
                        in_flight_write = f"{cmd_name} {parts[1]}"
                        result = _workflow_decision(
                            client,
                            path,
                            parts[1],
                            int(parts[2]),
                            cmd_name.removeprefix("/workflow-"),
                        )
                        in_flight_write = None
                        unreconciled_write = None
                        typer.echo(json.dumps(result, ensure_ascii=False))
                        continue
                    if cmd_name == "/stop":
                        in_flight_write = "/stop"
                        outcome = _stop_target(
                            client,
                            path,
                            "cmd_" + uuid4().hex,
                            **(
                                {"run_id": parts[1], "version": int(parts[2])}
                                if len(parts) == 3
                                else {}
                            ),
                        )
                        in_flight_write = None
                        unreconciled_write = None
                        _emit_stop_outcome(
                            outcome, workspace_id=workspace_id, session_id=session_id
                        )
                        continue
                    if cmd_name == "/receipt":
                        payload = _fetch_receipt_payload(
                            client,
                            path,
                            parts[1],
                            workspace_id=workspace_id,
                            session_id=session_id,
                        )
                        if unreconciled_write == parts[1]:
                            unreconciled_write = None
                        typer.echo(json.dumps(payload, ensure_ascii=False))
                        continue
                    if cmd_name == "/reply":
                        receipt = client.request("GET", _receipt_path(path, parts[1]))["receipt"]
                        if unreconciled_write == parts[1]:
                            unreconciled_write = None
                        _show_reply(
                            client,
                            path,
                            parts[1],
                            receipt,
                            workspace_id=workspace_id,
                            session_id=session_id,
                        )
                        continue
                first_token = text.strip().split(None, 1)[0]
                if first_token.startswith("/"):
                    kind, token = classify_runtime_slash_input(text)
                    if kind == "control_command":
                        typer.echo(
                            f"当前处于 attach 模式：不支持本地命令 {token}；"
                            "输入 /help 查看可用命令，或用 /receipt 核对回执状态、/reply 获取回复正文。",
                            err=True,
                        )
                        continue
                    if kind == "ambiguous_slash":
                        typer.echo(
                            "当前处于 attach 模式：以 '/' 开头的单段输入未发送给模型；"
                            "请改写为说明句或使用完整路径，输入 /help 查看可用命令。",
                            err=True,
                        )
                        continue
                key = "cli." + uuid4().hex
                typer.echo(
                    f"workspace_id: {workspace_id} session_id: {session_id} "
                    f"client_message_id: {key} (核对回执: /receipt {key} · 获取回复: /reply {key})",
                    err=True,
                )
                in_flight_write = key
                client.request(
                    "POST",
                    path + "/interactions",
                    {"client_message_id": key, "text": text, **intent.workflow_reference},
                )
                in_flight_write = None
                unreconciled_write = None
                receipt = _wait_for_receipt(
                    client,
                    path,
                    key,
                    window=intent.wait_seconds,
                    workspace_id=workspace_id,
                    session_id=session_id,
                    stop_command=stop_command_text,
                )
                if receipt is None:
                    continue
                _show_reply(
                    client,
                    path,
                    key,
                    receipt,
                    workspace_id=workspace_id,
                    session_id=session_id,
                )
                if receipt["status"] != "settled":
                    continue
                _show_workflow_proposals(client, path)
            except CoreRequestUncertainError as exc:
                if in_flight_write is not None:
                    unreconciled_write = in_flight_write
                in_flight_write = None
                typer.echo(str(exc), err=True)
            except (CoreConnectionError, ValueError) as exc:
                in_flight_write = None
                typer.echo(
                    str(exc) if isinstance(exc, CoreConnectionError) else "Invalid command version",
                    err=True,
                )
    except (CoreConnectionError, ValueError) as exc:
        typer.echo(
            str(exc)
            if isinstance(exc, CoreConnectionError)
            else "Invalid Core connection arguments",
            err=True,
        )
        raise typer.Exit(2) from None
    except (KeyboardInterrupt, EOFError, typer.Abort):
        if in_flight_write is not None or unreconciled_write is not None:
            pending = in_flight_write or unreconciled_write
            typer.echo(
                f"Disconnected with unconfirmed write ({pending}); "
                "do not assume success—reconcile read-only before retrying.",
                err=True,
            )
            raise typer.Exit(2) from None
        typer.echo("Disconnected; Core work continues.")


def register(app):
    app.command("attach")(attach)

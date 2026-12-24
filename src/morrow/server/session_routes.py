"""Session display/lifecycle commands delegate to the existing application owners."""

from datetime import datetime

from pydantic import Field
from starlette.responses import JSONResponse
from starlette.routing import Route

from morrow.application.checkpoints import (
    ContextBoundaryError,
    _preview_fork_boundaries_in_txn,
    preview_fork_boundaries,
)
from morrow.application.workflows.session_ownership import SessionWorkflowOwnership
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.domain import (
    LEGAL_TASK_TRANSITIONS,
    SessionHealth,
    SessionLifecycle,
    TaskRunPurpose,
    TaskRunStatus,
)
from morrow.runtime.conversation import ConversationSnapshot
from morrow.runtime.durable_log import conversation_record_from_durable
from morrow.server.projections import session_wire, task_wire
from morrow.server.protocol import CommandRequest
from morrow.server.workspaces import request_workspace

_HEALTH_WARNINGS = {
    SessionHealth.NEEDS_RECOVERY: "Session requires recovery before managing",
    SessionHealth.QUARANTINED: "Session is quarantined and must be inspected before managing",
    SessionHealth.READ_ONLY: "Session is read-only",
}

_ALLOWED_COMMAND_RECEIPT_OPERATIONS = frozenset(
    {
        "chat_fork",
        "session_fork",
        "session_archive",
        "session_unarchive",
        "session_metadata",
        "session_create",
        "task_new",
        "task_accept",
        "task_cancel",
        "task_resume",
        "task_abandon",
        "attachment_clone",
        "attachment_release",
        "checkpoint_create",
        "turn_submit",
        "chat_compact",
        "chat_withdraw",
        "chat_control",
    }
)


class MetadataRequest(CommandRequest):
    command_id: str
    expected_revision: int = Field(ge=0)
    title: str | None = Field(default=None, min_length=1, max_length=120)
    pinned: bool | None = None


class LifecycleRequest(CommandRequest):
    command_id: str
    expected_updated_at: datetime


class ForkRequest(CommandRequest):
    command_id: str
    checkpoint_id: str | None = Field(default=None, max_length=128)
    edit_record_id: str | None = Field(default=None, max_length=128)
    expected_end_record_id: str | None = Field(default=None, max_length=128)


def session_routes(host, parse):
    def context(request):
        return request_workspace(host, request)

    def require_workspace_scope(workspace_id: str):
        registry = host.context.workspaces
        if registry is not None:
            registry.require_identity(workspace_id)
        elif workspace_id != host.context.workspace_id:
            raise ApplicationError(ApplicationErrorCode.CROSS_WORKSPACE, "Unknown workspace scope")
        return registry

    def idle(manager, sid):
        manager.require_session(sid)
        if sid in manager.drivers or manager.interactions.records.pending(
            manager.workspace_id, sid
        ):
            raise ApplicationError(
                ApplicationErrorCode.BUSY,
                "Stop and withdraw queued work before managing this Session",
            )

    async def metadata(request):
        sid = request.path_params["session_id"]
        if request.method == "GET":
            return JSONResponse(
                await host.execute_query(lambda: context(request).api.get_session_metadata(sid))
            )
        body = await parse(request, MetadataRequest)

        def apply():
            c = context(request)
            result = c.api.update_session_metadata(sid, **body.model_dump())
            c.chat.streams.changed(sid)
            return {"metadata": result.value, "receipt": result.receipt.model_dump(mode="json")}

        return JSONResponse(await host.execute_command(apply))

    async def lifecycle(request):
        sid = request.path_params["session_id"]
        body = await parse(request, LifecycleRequest)

        def apply():
            c = context(request)
            c.chat.require_session(sid)
            is_archive = request.url.path.endswith("/archive")
            operation = "session_archive" if is_archive else "session_unarchive"
            payload = {
                "session_id": sid,
                "expected_updated_at": (
                    body.expected_updated_at.isoformat() if body.expected_updated_at else None
                ),
            }
            _, _, replay = c.api._prepare(operation, payload, body.command_id)
            if replay is not None:
                return {
                    "session": session_wire(c.api._require_session(replay.result_id or sid)),
                    "receipt": replay.model_dump(mode="json"),
                }
            idle(c.chat, sid)
            action = c.api.archive_session if is_archive else c.api.unarchive_session
            result = action(sid, **body.model_dump())
            c.chat.discard_runtime(sid)
            c.chat.streams.changed(sid)
            return {
                "session": session_wire(result.value),
                "receipt": result.receipt.model_dump(mode="json"),
            }

        return JSONResponse(await host.execute_command(apply))

    async def actions(request):
        def query():
            workspace_id = request.path_params["workspace_id"]
            sid = request.path_params["session_id"]
            registry = require_workspace_scope(workspace_id)
            runtime_ctx = host.context if registry is None else registry.contexts.get(workspace_id)
            driving = bool(runtime_ctx is not None and sid in runtime_ctx.chat.drivers)

            def read(txn):
                session = txn.get_session(workspace_id, sid)
                if session is None or session.lifecycle is SessionLifecycle.DELETED:
                    raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Session is missing")
                metadata_value = txn.session_metadata.get(workspace_id, sid)
                current_task_obj = (
                    txn.get_task_run(workspace_id, session.current_task_run_id)
                    if session.current_task_run_id is not None
                    else None
                )
                task_cancellable = bool(
                    current_task_obj is not None
                    and current_task_obj.purpose is TaskRunPurpose.USER
                    and (current_task_obj.status, TaskRunStatus.CANCELLED) in LEGAL_TASK_TRANSITIONS
                )
                current_task = (
                    {**task_wire(current_task_obj), "cancellable": task_cancellable}
                    if current_task_obj is not None
                    else None
                )
                queued_input_count = len(txn.interactions.pending(workspace_id, sid))
                ownership = SessionWorkflowOwnership(txn, workspace_id)
                is_user_session = txn.is_user_session(workspace_id, sid)
                active_runs = [
                    {"workflow_run_id": run.workflow_run_id, "status": run.status.value}
                    for run in ownership.runs_for_session(sid)
                    if not run.status.terminal
                ]
                boundary_error = ownership.session_boundary_error(sid)
                fork_preview = _preview_fork_boundaries_in_txn(txn, workspace_id, sid)

                health_warning = (
                    _HEALTH_WARNINGS.get(
                        session.health, f"Session health is {session.health.value}"
                    )
                    if session.health is not SessionHealth.OK
                    else None
                )

                if session.health is not SessionHealth.OK:
                    health_reason = [{"code": f"health_{session.health.value}"}]
                    archive_action = {
                        "allowed": False,
                        "mode": "blocked",
                        "reasons": health_reason,
                        "health_warning": health_warning,
                    }
                    unarchive_action = {
                        "allowed": False,
                        "mode": "blocked",
                        "reasons": list(health_reason),
                        "health_warning": health_warning,
                    }
                    fork_action = {
                        "allowed": False,
                        "mode": "blocked",
                        "reasons": list(health_reason),
                        "health_warning": health_warning,
                    }
                else:
                    busy_reasons: list[dict[str, object]] = []
                    if driving:
                        busy_reasons.append({"code": "driving"})
                    if queued_input_count > 0:
                        busy_reasons.append({"code": "queued_inputs", "count": queued_input_count})

                    archive_reasons = list(busy_reasons)
                    if boundary_error:
                        if not is_user_session:
                            archive_reasons.append({"code": "execution_session"})
                        else:
                            archive_reasons.append(
                                {"code": "active_workflow", "count": len(active_runs)}
                            )
                    if session.lifecycle is SessionLifecycle.ARCHIVED:
                        archive_action = {
                            "allowed": False,
                            "mode": "blocked",
                            "reasons": [{"code": "already_archived"}],
                            "health_warning": None,
                        }
                    elif archive_reasons:
                        archive_action = {
                            "allowed": False,
                            "mode": "blocked",
                            "reasons": archive_reasons,
                            "health_warning": None,
                        }
                    elif current_task_obj is not None:
                        if task_cancellable:
                            archive_action = {
                                "allowed": True,
                                "mode": "cancel_task_first",
                                "reasons": [],
                                "health_warning": None,
                            }
                        else:
                            archive_action = {
                                "allowed": False,
                                "mode": "blocked",
                                "reasons": [
                                    {
                                        "code": "task_not_cancellable",
                                        "status": current_task_obj.status.value,
                                    }
                                ],
                                "health_warning": None,
                            }
                    else:
                        archive_action = {
                            "allowed": True,
                            "mode": "direct",
                            "reasons": [],
                            "health_warning": None,
                        }

                    if session.lifecycle is not SessionLifecycle.ARCHIVED:
                        unarchive_action = {
                            "allowed": False,
                            "mode": "blocked",
                            "reasons": [{"code": "not_archived"}],
                            "health_warning": None,
                        }
                    elif busy_reasons:
                        unarchive_action = {
                            "allowed": False,
                            "mode": "blocked",
                            "reasons": list(busy_reasons),
                            "health_warning": None,
                        }
                    else:
                        unarchive_action = {
                            "allowed": True,
                            "mode": "direct",
                            "reasons": [],
                            "health_warning": None,
                        }

                    fork_reasons = list(busy_reasons)
                    if not fork_preview["forkable"]:
                        if not is_user_session:
                            fork_reasons.append({"code": "execution_session"})
                        elif boundary_error:
                            fork_reasons.append(
                                {"code": "active_workflow", "count": len(active_runs)}
                            )
                        elif fork_preview["blocked_reason"] == "no_closed_turn":
                            fork_reasons.append({"code": "no_closed_turn"})
                        elif fork_preview["blocked_reason"]:
                            fork_reasons.append(
                                {
                                    "code": "fork_blocked",
                                    "message": fork_preview["blocked_reason"],
                                }
                            )
                    if fork_reasons:
                        fork_action = {
                            "allowed": False,
                            "mode": "blocked",
                            "reasons": fork_reasons,
                            "health_warning": None,
                        }
                    else:
                        fork_action = {
                            "allowed": True,
                            "mode": "direct",
                            "reasons": [],
                            "health_warning": None,
                        }

                session_payload = session_wire(session)
                session_payload["metadata"] = metadata_value
                # Sidebar callers have no chat snapshot. Bind their confirmation to
                # the same read snapshot as the task and session versions.
                end = fork_preview["current_end"]
                session_payload["last_record_id"] = end["record_id"] if end else None
                return {
                    "session": session_payload,
                    "metadata": metadata_value,
                    "current_task": current_task,
                    "driving": driving,
                    "queued_input_count": queued_input_count,
                    "is_user_session": is_user_session,
                    "active_workflow_runs": active_runs,
                    "actions": {
                        "archive": archive_action,
                        "unarchive": unarchive_action,
                        "fork": fork_action,
                    },
                }

            return host.context.journal.read_snapshot(read)

        return JSONResponse(await host.execute_query(query))

    async def command_receipt(request):
        def query():
            workspace_id = request.path_params["workspace_id"]
            command_id = request.path_params["command_id"]
            require_workspace_scope(workspace_id)
            receipt = host.context.journal.read_snapshot(
                lambda txn: txn.get_application_command_receipt(workspace_id, command_id)
            )
            if receipt is None or receipt.operation not in _ALLOWED_COMMAND_RECEIPT_OPERATIONS:
                return {"found": False, "receipt": None}
            return {
                "found": True,
                "receipt": {
                    "command_id": receipt.command_id,
                    "operation": receipt.operation,
                    "result_kind": receipt.result_kind,
                    "result_id": receipt.result_id,
                    "session_id": receipt.session_id,
                    "row_version": receipt.row_version,
                    "created_at": receipt.created_at.isoformat(),
                },
            }

        return JSONResponse(await host.execute_query(query))

    async def checkpoints(request):
        def query():
            workspace_id = request.path_params["workspace_id"]
            sid = request.path_params["session_id"]
            registry = require_workspace_scope(workspace_id)
            preview = host.context.journal.read_snapshot(
                lambda txn: preview_fork_boundaries(txn, workspace_id, sid)
            )
            current = host.context if registry is None else registry.contexts.get(workspace_id)
            if current is not None and preview["forkable"]:
                if sid in current.chat.drivers or current.chat.interactions.records.pending(
                    workspace_id, sid
                ):
                    preview["forkable"] = False
                    preview["blocked_reason"] = "Session has active or queued work"
            return preview

        return JSONResponse(await host.execute_query(query))

    async def fork(request):
        sid = request.path_params["session_id"]
        body = await parse(request, ForkRequest)
        if (
            sum(
                x is not None
                for x in (body.checkpoint_id, body.edit_record_id, body.expected_end_record_id)
            )
            > 1
        ):
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "Choose at most one of checkpoint_id, edit_record_id, or expected_end_record_id",
            )

        def apply():
            c = context(request)
            c.chat.require_session(sid)
            api = c.api
            dumped = body.model_dump()
            if body.expected_end_record_id is None:
                dumped.pop("expected_end_record_id", None)
            cid, digest, replay = api._prepare(
                "chat_fork", {"session_id": sid, **dumped}, body.command_id
            )
            if replay is not None:
                child = api._require_session(replay.result_id or "")
                return {
                    "session": session_wire(child),
                    "disposition": "replay",
                    "empty_prefix": bool(body.edit_record_id and child.parent_session_id is None),
                }
            idle(c.chat, sid)

            def work(txn):
                existing = api._replay_in_txn(txn, cid, digest)
                if existing is not None:
                    child = api._require_session(existing.result_id or "")
                    return {
                        "session": session_wire(child),
                        "disposition": "replay",
                        "empty_prefix": bool(
                            body.edit_record_id and child.parent_session_id is None
                        ),
                    }

                parent = txn.get_session(c.workspace_id, sid)
                if parent is None:
                    raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Session is missing")
                if (
                    parent.lifecycle is SessionLifecycle.DELETED
                    or parent.health is not SessionHealth.OK
                ):
                    raise ApplicationError(
                        ApplicationErrorCode.INVALID, "fork parent Session is not healthy"
                    )

                def validate_history():
                    records = txn.load_effective_records(c.workspace_id, sid)
                    try:
                        parent_turns = ConversationSnapshot(
                            records=tuple(
                                conversation_record_from_durable(record) for record in records
                            )
                        ).public_turns(require_closed=False)
                    except Exception as exc:
                        raise ContextBoundaryError("fork parent conversation is invalid") from exc
                    if parent_turns and not parent_turns[-1].is_closed:
                        raise ContextBoundaryError("an open Turn must be recovered before forking")
                    return records

                def require_forkable():
                    boundary = SessionWorkflowOwnership(txn, c.workspace_id)
                    if error := boundary.session_boundary_error(sid):
                        raise ApplicationError(ApplicationErrorCode.INVALID, error)

                checkpoint = body.checkpoint_id
                empty = False
                if body.edit_record_id is not None:
                    # Validate ancestry/cutoff before inspecting the immutable source.
                    c.chat.timeline.repository.content(c.workspace_id, sid, body.edit_record_id)
                    require_forkable()
                    records = validate_history()
                    source = next(
                        (
                            r
                            for r in records
                            if r.record_id == body.edit_record_id
                            and r.kind == "message"
                            and r.payload.get("role") == "user"
                        ),
                        None,
                    )
                    if source is None:
                        raise ApplicationError(
                            ApplicationErrorCode.INVALID, "Edit source must be a user message"
                        )
                    cut = max(
                        (
                            r.conversation_position
                            for r in records
                            if r.kind == "terminal"
                            and r.conversation_position < source.conversation_position
                        ),
                        default=0,
                    )
                    if cut:
                        checkpoint = api.checkpoints.create(
                            sid, source_end_position=cut + 1
                        ).checkpoint_id
                    else:
                        empty = True
                elif checkpoint is not None:
                    require_forkable()
                    records = validate_history()
                    cp = txn.get_context_checkpoint(c.workspace_id, checkpoint)
                    if cp is None or cp.session_id != sid:
                        raise ContextBoundaryError("fork checkpoint is invalid")
                    cut_pos = cp.source_end_position - 1
                    if cut_pos < 1 or cut_pos > len(records):
                        raise ContextBoundaryError("fork cut is outside the parent history")
                    cut_rec = records[cut_pos - 1]
                    if cut_rec.conversation_position != cut_pos or cut_rec.kind != "terminal":
                        raise ContextBoundaryError("fork cut must end at a closed Turn")
                    if cp.source_end_record_id and cut_rec.record_id != cp.source_end_record_id:
                        raise ContextBoundaryError(
                            "fork checkpoint record ID does not match parent history"
                        )
                else:
                    require_forkable()
                    records = validate_history()
                    terminal_records = [r for r in records if r.kind == "terminal"]
                    if not terminal_records:
                        raise ContextBoundaryError("fork requires a closed Turn")
                    last_terminal = terminal_records[-1]
                    if (
                        records[-1].kind != "terminal"
                        or records[-1].record_id != last_terminal.record_id
                    ):
                        raise ContextBoundaryError("fork cut must end at a closed Turn")
                    if (
                        body.expected_end_record_id is not None
                        and last_terminal.record_id != body.expected_end_record_id
                    ):
                        raise ApplicationError(
                            ApplicationErrorCode.STALE,
                            "Session history changed; refresh fork preview and confirm again",
                            details={"reason": "history_changed"},
                        )
                    checkpoint = api.checkpoints.create(sid).checkpoint_id

                # The first message has no closed prefix and cannot form a valid
                # checkpoint. Explicitly start an empty Session in that case.
                child = (
                    api.create_session().value
                    if empty
                    else api.fork_session(sid, checkpoint_id=checkpoint).value
                )
                api._receipt(
                    txn,
                    command_id=cid,
                    operation="chat_fork",
                    digest=digest,
                    session_id=sid,
                    result_kind="session",
                    result_id=child.session_id,
                    event_cursor=None,
                )
                return {
                    "session": session_wire(child),
                    "disposition": "accepted",
                    "empty_prefix": empty,
                }

            return api._translate(lambda: c.journal.transact(work))

        return JSONResponse(await host.execute_command(apply))

    root = "/v1/workspaces/{workspace_id}/sessions/{session_id}"
    return [
        Route(root + "/metadata", metadata, methods=["GET", "PATCH"]),
        Route(root + "/actions", actions, methods=["GET"]),
        Route(root + "/archive", lifecycle, methods=["POST"]),
        Route(root + "/unarchive", lifecycle, methods=["POST"]),
        Route(root + "/checkpoints", checkpoints),
        Route(root + "/fork", fork, methods=["POST"]),
        Route(
            "/v1/workspaces/{workspace_id}/commands/{command_id}",
            command_receipt,
            methods=["GET"],
        ),
    ]

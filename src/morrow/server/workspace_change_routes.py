"""Session/task scoped review and restore commands on the Core owner."""

from pathlib import Path
from typing import Annotated

from pydantic import Field
from starlette.responses import JSONResponse
from starlette.routing import Route

from morrow.application.change_delivery import ChangeDeliveryService, git_view, render_patch
from morrow.application.workspace_restore import WorkspaceRestoreService
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.models import ProtocolModel
from morrow.server.protocol import CommandRequest
from morrow.server.workspaces import request_workspace


class ChangeSelectionRequest(CommandRequest):
    command_id: str
    change_ids: tuple[str, ...] = Field(min_length=1, max_length=1000)
    task_run_id: str | None = None
    workflow_run_id: str | None = None
    node_run_id: str | None = None


class ChangeMaintenanceRequest(ChangeSelectionRequest):
    versions: dict[str, int] | None = Field(default=None, max_length=1000)


class RestorePreviewRequest(ChangeMaintenanceRequest):
    hunk_ids: tuple[Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")], ...] = Field(
        default=(), max_length=200
    )


class ChangeReviewRequest(ChangeSelectionRequest):
    versions: dict[str, int] = Field(max_length=1000)


class PatchExportRequest(ProtocolModel):
    change_ids: tuple[str, ...] = Field(min_length=1, max_length=50)
    versions: dict[str, int] = Field(max_length=50)
    task_run_id: str | None = None
    workflow_run_id: str | None = None
    node_run_id: str | None = None


class RestoreApplyRequest(CommandRequest):
    command_id: str
    preview_id: str = Field(min_length=1, max_length=128)
    preview_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class RestoreReconcileRequest(CommandRequest):
    command_id: str
    row_version: int | None = Field(default=None, ge=1)


def workspace_change_routes(host, parse):
    def context(request):
        return request_workspace(host, request)

    def service(c):
        identity = c.application.workspace_service.get(c.workspace_id)

        def busy():
            registry = c.workspaces
            if registry is not None:
                return registry.source_write_busy(c.workspace_id)
            return c.has_running_processes()

        def writable():
            return not c.application.workspace_state_service.inspect(c.workspace_id).read_only

        return WorkspaceRestoreService(
            c.journal,
            c.api.artifacts,
            Path(identity.path),
            c.workspace_id,
            excluded_roots=(c.application.data_root.root,),
            workflow_queries=getattr(c.runtime, "queries", None),
            busy=busy,
            writable=writable,
        )

    def selectors(request):
        return {
            key: request.query_params[key]
            for key in ("task_run_id", "workflow_run_id", "node_run_id")
            if request.query_params.get(key)
        }

    def selection(body):
        return {
            key: getattr(body, key)
            for key in ("task_run_id", "workflow_run_id", "node_run_id")
            if getattr(body, key)
        }

    async def listing(request):
        def query():
            try:
                limit = int(request.query_params.get("limit", "50"))
            except ValueError:
                raise ApplicationError(ApplicationErrorCode.INVALID, "分页大小无效") from None
            c = context(request)
            return service(c).listing(
                request.path_params["session_id"],
                selectors=selectors(request),
                limit=limit,
                cursor=request.query_params.get("cursor"),
            )

        return JSONResponse(await host.execute_query(query))

    async def command_evidence(request):
        return JSONResponse(
            await host.execute_query(
                lambda: ChangeDeliveryService(service(context(request))).commands(
                    request.path_params["session_id"],
                    selectors=selectors(request),
                    cursor=request.query_params.get("cursor"),
                )
            )
        )

    async def export_patch(request):
        body = await parse(request, PatchExportRequest)
        material, versions = await host.execute_query(
            lambda: ChangeDeliveryService(service(context(request))).patch_material(
                request.path_params["session_id"],
                body.change_ids,
                body.versions,
                selectors=selection(body),
            )
        )
        result = await host.execute_query(lambda: render_patch(material, versions), blocking=True)
        await host.execute_query(lambda: context(request))
        return JSONResponse(result)

    async def git(request):
        def authorize():
            app = service(context(request))
            app.scope(request.path_params["session_id"], selectors(request))
            return app.reader.mutation.files

        files = await host.execute_query(authorize)
        result = await host.execute_query(
            lambda: git_view(files, staged=request.query_params.get("staged") == "1"), blocking=True
        )
        await host.execute_query(lambda: context(request))
        return JSONResponse(result)

    async def detail(request):
        def query():
            try:
                offset = int(request.query_params.get("offset", "0"))
            except ValueError:
                raise ApplicationError(ApplicationErrorCode.INVALID, "Diff 位置无效") from None
            c = context(request)
            return service(c).detail(
                request.path_params["session_id"],
                request.path_params["change_id"],
                selectors=selectors(request),
                offset=offset,
                chain_ids=request.query_params.get("chain", "").split(",")
                if request.query_params.get("chain")
                else None,
            )

        return JSONResponse(await host.execute_query(query))

    def operation_view(request):
        app = service(context(request))
        op = app.get_operation(
            request.path_params["session_id"], request.path_params["operation_id"]
        )
        return (
            app.operation_view(op)
            if request.query_params.get("preview_diff") == "1"
            else op.model_dump(mode="json")
        )

    async def operation(request):
        return JSONResponse(await host.execute_query(lambda: operation_view(request)))

    async def command(request, kind, model):
        body = await parse(request, model)

        def mutate():
            c = context(request)
            sid = request.path_params["session_id"]
            api = c.api
            name = "workspace_" + kind
            payload = {"session_id": sid, **body.model_dump(mode="json")}
            if kind == "restore_reconcile":
                payload["operation_id"] = request.path_params["operation_id"]
            cid, request_digest, replay = api._prepare(name, payload, body.command_id)
            app = service(c)
            if replay is not None:
                if kind in {"change_review", "change_pin", "change_reconcile"}:
                    key = {
                        "change_review": "reviewed",
                        "change_pin": "pinned",
                        "change_reconcile": "reconciled",
                    }[kind]
                    result = {"disposition": "replay", key: list(body.change_ids)}
                    if kind == "change_review":
                        result["versions"] = {
                            cid: body.versions[cid] + 1 for cid in body.change_ids
                        }
                    return result
                op = app.get_operation(sid, replay.result_id)
                return (
                    app.operation_view(op)
                    if kind == "restore_preview"
                    else op.model_dump(mode="json")
                )

            def receipt(result_id, row_version=None):
                event = c.emitter.emit(
                    "workspace_change_reviewed"
                    if kind == "change_review"
                    else "workspace_change_updated"
                    if kind.startswith("change_")
                    else "workspace_restore_updated",
                    "workspace_change" if kind.startswith("change_") else "workspace_restore",
                    result_id,
                    {"session_id": sid, "row_version": row_version},
                )
                api._receipt(
                    c.journal,
                    command_id=cid,
                    operation=name,
                    digest=request_digest,
                    session_id=sid,
                    result_kind="workspace_change"
                    if kind.startswith("change_")
                    else "workspace_restore",
                    result_id=result_id,
                    event_cursor=event.cursor,
                    row_version=row_version,
                )

            if kind in {"change_review", "change_pin", "change_reconcile"}:

                def review(_):
                    if kind in {"change_pin", "change_reconcile"} and body.versions is not None:
                        rows = app.selected(sid, body.change_ids, selection(body))
                        if body.versions != {row.change_id: row.row_version for row in rows}:
                            raise ApplicationError(ApplicationErrorCode.STALE, "修改记录版本已变化")
                    if kind == "change_reconcile":
                        rows = app.reconcile_changes(
                            sid, body.change_ids, selectors=selection(body)
                        )
                        receipt(rows[0].change_id, rows[0].row_version)
                        return {"disposition": "accepted", "reconciled": list(body.change_ids)}
                    if kind == "change_pin":
                        rows = app.pin(sid, body.change_ids, selectors=selection(body))
                        receipt(rows[0].change_id, rows[0].row_version)
                        return {"disposition": "accepted", "pinned": list(body.change_ids)}
                    rows = app.review(
                        sid, body.change_ids, body.versions, selectors=selection(body)
                    )
                    receipt(rows[0].change_id, rows[0].row_version)
                    return {
                        "disposition": "accepted",
                        "reviewed": [r.change_id for r in rows],
                        "versions": {r.change_id: r.row_version for r in rows},
                    }

                return c.journal.transact(review)
            if kind == "restore_preview":
                op = app.preview(
                    sid,
                    body.change_ids,
                    command_id=cid,
                    selectors=selection(body),
                    hunk_ids=body.hunk_ids,
                    versions=body.versions,
                )
            elif kind == "restore_apply":
                op = app.apply(
                    sid, body.preview_id, preview_digest=body.preview_digest, command_id=cid
                )
            else:
                operation_id = request.path_params["operation_id"]
                if body.row_version is not None and (
                    app.get_operation(sid, operation_id).row_version != body.row_version
                ):
                    raise ApplicationError(ApplicationErrorCode.STALE, "恢复操作版本已变化")
                op = app.reconcile(sid, operation_id)
            c.journal.transact(lambda _: receipt(op.operation_id, op.row_version))
            return (
                app.operation_view(op) if kind == "restore_preview" else op.model_dump(mode="json")
            )

        return JSONResponse(await host.execute_command(mutate))

    async def review(request):
        return await command(request, "change_review", ChangeReviewRequest)

    async def reconcile_changes(request):
        return await command(request, "change_reconcile", ChangeMaintenanceRequest)

    async def pin(request):
        return await command(request, "change_pin", ChangeMaintenanceRequest)

    async def preview(request):
        return await command(request, "restore_preview", RestorePreviewRequest)

    async def apply(request):
        return await command(request, "restore_apply", RestoreApplyRequest)

    async def reconcile(request):
        return await command(request, "restore_reconcile", RestoreReconcileRequest)

    root = "/v1/workspaces/{workspace_id}/sessions/{session_id}"
    return [
        Route(root + "/changes", listing),
        Route(root + "/changes/review", review, methods=["POST"]),
        Route(root + "/changes/pin", pin, methods=["POST"]),
        Route(root + "/changes/reconcile", reconcile_changes, methods=["POST"]),
        Route(root + "/changes/commands", command_evidence),
        Route(root + "/changes/git", git),
        Route(root + "/changes/export", export_patch, methods=["POST"]),
        Route(root + "/changes/{change_id}/diff", detail),
        Route(root + "/restores/preview", preview, methods=["POST"]),
        Route(root + "/restores", apply, methods=["POST"]),
        Route(root + "/restores/{operation_id}", operation),
        Route(root + "/restores/{operation_id}/reconcile", reconcile, methods=["POST"]),
    ]

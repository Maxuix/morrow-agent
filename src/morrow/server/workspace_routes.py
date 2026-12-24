"""Human workspace management; never registered as model tools."""

from contextlib import nullcontext
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, ValidationError
from starlette.responses import JSONResponse
from starlette.routing import Route

from morrow.application.api_context import request_digest
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.models import ProtocolModel
from morrow.server.protocol import CommandRequest
from morrow.services.workspace import WorkspaceError, WorkspaceWriterLock, capture_directory_entity

_REGISTER_EXPECTED_OUTCOMES = frozenset(
    {"create_new", "reuse_existing", "revive_removed", "already_exists"}
)


class ResolveWorkspaceRequest(ProtocolModel):
    action: Literal["open", "create", "relink"]
    path: str = Field(min_length=1, max_length=4096)
    name: str | None = Field(default=None, max_length=255)
    workspace_id: str | None = Field(default=None, max_length=128)


class RegisterWorkspace(CommandRequest):
    command_id: str
    action: Literal["open", "create"]
    path: str = Field(min_length=1, max_length=4096)
    name: str | None = Field(default=None, max_length=255)
    display_name: str | None = Field(default=None, min_length=1, max_length=120)
    expected_revision: int | None = Field(default=None, ge=0)
    expected_root: str | None = Field(default=None, max_length=4096)
    expected_workspace_id: str | None = Field(default=None, max_length=128)
    expected_outcome: str | None = Field(default=None, max_length=64)
    expected_directory_token: str | None = Field(default=None, max_length=256)


class ManageWorkspace(CommandRequest):
    command_id: str
    expected_revision: int = Field(ge=0)
    path: str | None = Field(default=None, max_length=4096)
    display_name: str | None = Field(default=None, min_length=1, max_length=120)
    expected_old_path: str | None = Field(default=None, max_length=4096)
    expected_root: str | None = Field(default=None, max_length=4096)
    expected_directory_token: str | None = Field(default=None, max_length=256)


WorkspaceCommandOperation = Literal[
    "workspace_register",
    "workspace_open",
    "workspace_rename",
    "workspace_relink",
    "workspace_remove",
    "workspace_git-init",
]


class WorkspaceCommandReceiptRequest(ProtocolModel):
    receipt_owner_id: str = Field(min_length=1, max_length=128)
    command_id: str = Field(min_length=1, max_length=128)
    operation: WorkspaceCommandOperation
    workspace_id: str | None = Field(default=None, max_length=128)
    payload: dict[str, Any] = Field(default_factory=dict)


def _validate_register_request(body: RegisterWorkspace) -> bool:
    if (body.action == "create") != (body.name is not None):
        raise ApplicationError(
            ApplicationErrorCode.INVALID,
            "Create requires a folder name; Open accepts an existing path",
        )
    expectations = (
        body.expected_revision,
        body.expected_root,
        body.expected_workspace_id,
        body.expected_outcome,
        body.expected_directory_token,
    )
    if not any(value is not None for value in expectations):
        return False
    if (
        body.expected_revision is None
        or body.expected_root is None
        or body.expected_outcome is None
        or body.expected_directory_token is None
    ):
        raise ApplicationError(
            ApplicationErrorCode.INVALID,
            "Incomplete workspace registration expectations",
        )
    if body.expected_outcome not in _REGISTER_EXPECTED_OUTCOMES:
        raise ApplicationError(
            ApplicationErrorCode.INVALID,
            "Unsupported expected_outcome for workspace registration",
        )
    if body.expected_outcome in ("reuse_existing", "revive_removed", "already_exists"):
        if body.expected_workspace_id is None:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "Expected workspace_id is required for existing workspace outcome",
            )
    elif body.expected_workspace_id is not None:
        raise ApplicationError(
            ApplicationErrorCode.INVALID,
            "Expected workspace_id must be omitted for create_new outcome",
        )
    return True


def _validate_manage_request(action: str, body: ManageWorkspace) -> bool:
    if (action == "rename") != (body.display_name is not None) or (action == "relink") != (
        body.path is not None
    ):
        raise ApplicationError(ApplicationErrorCode.INVALID, "Workspace action fields do not match")
    expectations = (
        body.expected_old_path,
        body.expected_root,
        body.expected_directory_token,
    )
    has_any = any(value is not None for value in expectations)
    if action != "relink":
        if has_any:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "Relink expectations are only valid for relink",
            )
        return False
    if has_any and any(value is None for value in expectations):
        raise ApplicationError(
            ApplicationErrorCode.INVALID,
            "Incomplete workspace relink expectations",
        )
    return has_any


def _command_digest_payload(
    body: RegisterWorkspace | ManageWorkspace, workspace_id: str | None = None
) -> dict[str, Any]:
    return {"workspace_id": workspace_id, **body.model_dump(mode="json")}


_WORKSPACE_ERROR_CODES = {
    "stale": ApplicationErrorCode.STALE,
    "busy": ApplicationErrorCode.BUSY,
    "invalid": ApplicationErrorCode.INVALID,
    "not_found": ApplicationErrorCode.NOT_FOUND,
    "unavailable": ApplicationErrorCode.UNAVAILABLE,
    "conflict": ApplicationErrorCode.CONFLICT,
}


def workspace_routes(host, parse):
    def registry():
        return host.context.workspaces

    def safe(call):
        try:
            return call()
        except WorkspaceError as exc:
            # Errors from this human management service contain only path/state
            # facts; never subprocess output, credentials or model payloads.
            code = _WORKSPACE_ERROR_CODES.get(exc.code, ApplicationErrorCode.CONFLICT)
            raise ApplicationError(code, str(exc), details=exc.details) from None

    def receipt(operation, body, apply, workspace_id=None):
        reg = registry()
        api = reg.default.api
        cid, digest, replay = api._prepare(
            operation,
            _command_digest_payload(body, workspace_id),
            body.command_id,
        )
        if replay is None:
            wid = safe(apply)
            api.journal.transact(
                lambda txn: api._receipt(
                    txn,
                    command_id=cid,
                    operation=operation,
                    digest=digest,
                    session_id=None,
                    result_kind="workspace",
                    result_id=wid,
                    event_cursor=None,
                )
            )
        else:
            wid = replay.result_id
        service = reg.application.workspace_service
        identity = service.get(wid)
        epoch = reg.binding_epoch(wid)
        return {
            "workspace": (
                {**identity.model_dump(mode="json"), "binding_epoch": epoch} if identity else None
            ),
            "binding_epoch": epoch,
            "revision": service._entries().revision,
            "disposition": "replay" if replay else "accepted",
        }

    def _verify_relink_preview(body: ManageWorkspace, preview: dict[str, Any]) -> None:
        outcome = preview.get("outcome")
        if outcome == "blocked_owned_by_other":
            owner_id = (preview.get("owner_workspace") or {}).get("workspace_id")
            raise ApplicationError(
                ApplicationErrorCode.CONFLICT,
                "目标路径已经属于另一个工作空间",
                details={"reason": "owned_by_other", "owner_workspace_id": owner_id},
            )
        if outcome == "missing_target":
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Workspace is missing")
        old_path = (preview.get("target_workspace") or {}).get("old_path")
        if (
            outcome != "relink_ready"
            or preview.get("revision") != body.expected_revision
            or preview.get("directory_token") != body.expected_directory_token
            or preview.get("resolved_root") != body.expected_root
            or old_path != body.expected_old_path
        ):
            raise ApplicationError(
                ApplicationErrorCode.STALE,
                "Workspace relink preview changed; refresh and retry",
                details={"reason": "preview_stale", "refresh_required": True},
            )

    async def directories(request):
        value = await host.execute_query(
            lambda: safe(lambda: registry().directories.browse(request.query_params.get("path")))
        )
        return JSONResponse(value)

    async def workspaces(request):
        if request.method == "GET":

            def list_payload():
                reg = registry()
                listing = reg.application.workspace_service.listing()
                return {
                    "revision": listing["revision"],
                    "receipt_owner_id": reg.default.workspace_id,
                    "items": [
                        {**item, "binding_epoch": reg.binding_epoch(item["workspace_id"])}
                        for item in listing["items"]
                    ],
                }

            return JSONResponse(await host.execute_query(list_payload))
        body = await parse(request, RegisterWorkspace)
        has_expectations = _validate_register_request(body)

        def apply():
            reg = registry()
            service = reg.application.workspace_service
            reg.check_admission()
            if not has_expectations:
                path = (
                    reg.directories.create(body.path, body.name)
                    if body.action == "create"
                    else body.path
                )
                identity = service.confirm(
                    reg.directories.resolve_workspace(service, str(path), include_removed=True),
                    display_name=body.display_name,
                    validate_path=reg.directories.validate,
                    input_path=Path(path),
                    touch=True,
                )
                reg.binding_epoch(identity.workspace_id)
                return identity.workspace_id

            preview = reg.directories.preview_workspace(
                service,
                action=body.action,
                path=body.path,
                name=body.name,
            )
            matched_id = (preview.get("matched_workspace") or {}).get("workspace_id")
            if (
                preview.get("revision") != body.expected_revision
                or preview.get("directory_token") != body.expected_directory_token
                or preview.get("resolved_root") != body.expected_root
                or preview.get("outcome") != body.expected_outcome
                or matched_id != body.expected_workspace_id
            ):
                raise ApplicationError(
                    ApplicationErrorCode.STALE,
                    "Workspace preview changed; refresh and retry",
                    details={"reason": "preview_stale", "refresh_required": True},
                )
            if body.action == "create" and preview.get("outcome") == "already_exists":
                raise ApplicationError(
                    ApplicationErrorCode.CONFLICT,
                    "Folder already exists; use Open existing folder",
                    details={"reason": "already_exists", "refresh_required": True},
                )

            if body.action == "create":
                expected_parent_entity = capture_directory_entity(Path(body.path))
                created_path, _, created_entity = reg.directories.create_verified(
                    body.path,
                    body.name,
                    expected_parent_entity=expected_parent_entity,
                )
                post_preview = reg.directories.preview_workspace(
                    service, action="open", path=str(created_path)
                )
                post_matched_id = (post_preview.get("matched_workspace") or {}).get("workspace_id")
                if (
                    post_preview.get("outcome") != body.expected_outcome
                    or post_preview.get("resolved_root") != body.expected_root
                    or post_matched_id != body.expected_workspace_id
                ):
                    raise ApplicationError(
                        ApplicationErrorCode.STALE,
                        "Created folder resolved to a different project root; preview again",
                        details={"reason": "create_resolution_changed", "refresh_required": True},
                    )
                expected_root_entity = (
                    created_entity
                    if post_preview["resolved_root"] == str(created_path)
                    else capture_directory_entity(Path(post_preview["resolved_root"]))
                )

                def _verify_create_entity(candidate_root: Path) -> bool:
                    return (
                        capture_directory_entity(candidate_root) == expected_root_entity
                        and capture_directory_entity(created_path) == created_entity
                    )

                identity = service.confirm(
                    reg.directories.resolve_workspace(
                        service, str(created_path), include_removed=True
                    ),
                    display_name=body.display_name,
                    validate_path=reg.directories.validate,
                    input_path=created_path,
                    expected_revision=body.expected_revision,
                    expected_root=body.expected_root,
                    expected_workspace_id=body.expected_workspace_id,
                    expected_outcome=body.expected_outcome,
                    verify_entity=_verify_create_entity,
                    touch=True,
                )
            else:
                input_path = Path(body.path)
                expected_input_entity = capture_directory_entity(input_path)
                expected_root_entity = (
                    expected_input_entity
                    if preview["resolved_root"] == preview["canonical_path"]
                    else capture_directory_entity(Path(preview["resolved_root"]))
                )

                def _verify_open_entity(candidate_root: Path) -> bool:
                    return (
                        capture_directory_entity(candidate_root) == expected_root_entity
                        and capture_directory_entity(input_path) == expected_input_entity
                    )

                identity = service.confirm(
                    reg.directories.resolve_workspace(service, body.path, include_removed=True),
                    display_name=body.display_name,
                    validate_path=reg.directories.validate,
                    input_path=input_path,
                    expected_revision=body.expected_revision,
                    expected_root=body.expected_root,
                    expected_workspace_id=body.expected_workspace_id,
                    expected_outcome=body.expected_outcome,
                    verify_entity=_verify_open_entity,
                    touch=True,
                )

            reg.binding_epoch(identity.workspace_id)
            return identity.workspace_id

        return JSONResponse(
            await host.execute_command(lambda: receipt("workspace_register", body, apply))
        )

    async def resolve_workspace(request):
        body = await parse(request, ResolveWorkspaceRequest)
        if (body.action == "create") != (body.name is not None):
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "Create requires a folder name; Open and Relink do not accept name",
            )
        if (body.action == "relink") != (body.workspace_id is not None):
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "Relink requires a workspace_id; Open and Create do not accept workspace_id",
            )

        def query():
            reg = registry()
            service = reg.application.workspace_service
            return safe(
                lambda: reg.directories.preview_workspace(
                    service,
                    action=body.action,
                    path=body.path,
                    name=body.name,
                    workspace_id=body.workspace_id,
                )
            )

        return JSONResponse(await host.execute_query(query))

    async def command_receipt(request):
        body = await parse(request, WorkspaceCommandReceiptRequest)
        try:
            if body.operation == "workspace_register":
                parsed_body: RegisterWorkspace | ManageWorkspace = RegisterWorkspace.model_validate(
                    body.payload
                )
                _validate_register_request(parsed_body)
                digest_workspace_id = None
            else:
                action = body.operation.removeprefix("workspace_")
                parsed_body = ManageWorkspace.model_validate(body.payload)
                _validate_manage_request(action, parsed_body)
                digest_workspace_id = body.workspace_id
        except ValidationError:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "Workspace command receipt payload does not match the supported schema",
            ) from None

        recomputed_digest = request_digest(
            body.operation, _command_digest_payload(parsed_body, digest_workspace_id)
        )

        def query():
            reg = registry()
            found = reg.default.api._query(
                lambda: reg.default.journal.get_application_command_receipt(
                    body.receipt_owner_id, body.command_id
                )
            )
            if found is None:
                return {"found": False, "matched": False, "receipt": None}
            matched = (
                found.operation == body.operation
                and found.request_digest == recomputed_digest
                and found.result_kind == "workspace"
                and parsed_body.command_id == body.command_id
                and (body.workspace_id is None or found.result_id == body.workspace_id)
            )
            if not matched:
                return {"found": True, "matched": False, "receipt": None}
            return {
                "found": True,
                "matched": True,
                "receipt": {
                    "command_id": found.command_id,
                    "operation": found.operation,
                    "result_kind": found.result_kind,
                    "result_id": found.result_id,
                    "created_at": found.created_at.isoformat(),
                },
            }

        return JSONResponse(await host.execute_query(query))

    async def workspace(request):
        wid = request.path_params["workspace_id"]

        def query():
            reg = registry()
            service = reg.application.workspace_service
            identity = service.get(wid)
            if identity is None:
                raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Workspace is missing")
            return {
                "workspace": {
                    **identity.model_dump(mode="json"),
                    "binding_epoch": reg.binding_epoch(wid),
                },
                "revision": service._entries().revision,
            }

        return JSONResponse(await host.execute_query(query))

    async def manage(request):
        wid = request.path_params["workspace_id"]
        action = request.path_params["action"]
        if action not in {"rename", "relink", "remove", "open", "git-init"}:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Unknown workspace action")
        body = await parse(request, ManageWorkspace)
        has_expectations = _validate_manage_request(action, body)

        def apply():
            reg = registry()
            service = reg.application.workspace_service
            reg.check_admission()
            identity = service.get(wid)
            if identity is None:
                raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Workspace is missing")
            if body.expected_revision != service._entries().revision:
                raise ApplicationError(
                    ApplicationErrorCode.STALE, "Workspace list changed; refresh and retry"
                )
            if action == "open":
                reg.get(wid)
                service.update_entry(wid, touch=True, expected_revision=body.expected_revision)
                return wid
            if action == "rename":
                service.update_entry(
                    wid, display_name=body.display_name, expected_revision=body.expected_revision
                )
                return wid
            if action == "relink" and has_expectations:
                if identity.path != body.expected_old_path:
                    raise ApplicationError(
                        ApplicationErrorCode.STALE,
                        "Workspace binding changed; refresh and retry",
                        details={"reason": "old_path_changed", "refresh_required": True},
                    )
                pre_preview = reg.directories.preview_workspace(
                    service, action="relink", path=body.path, workspace_id=wid
                )
                _verify_relink_preview(body, pre_preview)

            loaded = wid in reg.contexts
            if loaded:
                reg.require_idle(wid)
                lock = nullcontext()
            else:
                lock = WorkspaceWriterLock(reg.application.data_root, wid, timeout=0)
            try:
                lock.__enter__()
            except WorkspaceError:
                raise ApplicationError(
                    ApplicationErrorCode.BUSY,
                    "Workspace has another writer; attach to its Core or close it",
                    details={"reasons": [{"code": "another_writer"}]},
                ) from None
            try:
                reg.check_admission()
                current_identity = service.get(wid)
                if current_identity is None:
                    raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Workspace is missing")
                if body.expected_revision != service._entries().revision:
                    raise ApplicationError(
                        ApplicationErrorCode.STALE, "Workspace list changed; refresh and retry"
                    )
                if current_identity.path != identity.path or (
                    action == "relink"
                    and has_expectations
                    and current_identity.path != body.expected_old_path
                ):
                    raise ApplicationError(
                        ApplicationErrorCode.STALE,
                        "Workspace binding changed; refresh and retry",
                        details={"reason": "old_path_changed"},
                    )

                if not loaded:
                    reasons = reg.busy_reasons(wid, pending=True, subscriptions=True)
                    non_attachment = [r for r in reasons if r.get("code") != "attachment_job"]
                    if non_attachment:
                        raise ApplicationError(
                            ApplicationErrorCode.BUSY,
                            "Workspace is in use; stop or withdraw queued work and close subscriptions",
                            details={"reasons": reasons},
                        )
                    if reasons:
                        # Cold workspace with exclusive writer lock and no loaded runtime:
                        # SQLite uploading/processing rows are provably interrupted remnants.
                        reg.default.journal.attachments.restart(wid)
                        remaining = reg.busy_reasons(wid, pending=True, subscriptions=True)
                        if remaining:
                            raise ApplicationError(
                                ApplicationErrorCode.BUSY,
                                "Workspace is in use; stop or withdraw queued work and close subscriptions",
                                details={"reasons": remaining},
                            )

                expected_input_entity = None
                expected_root_entity = None
                if action == "relink":
                    if has_expectations:
                        locked_preview = reg.directories.preview_workspace(
                            service, action="relink", path=body.path, workspace_id=wid
                        )
                        _verify_relink_preview(body, locked_preview)
                        expected_input_entity = capture_directory_entity(Path(body.path))
                        target_root = Path(locked_preview["resolved_root"])
                        expected_root_entity = (
                            expected_input_entity
                            if str(target_root) == locked_preview["canonical_path"]
                            else capture_directory_entity(target_root)
                        )
                    else:
                        reg.directories.resolve_workspace(service, body.path)
                        norm_target = service.normalize_path(Path(body.path))
                        expected_input_entity = capture_directory_entity(norm_target)
                        target_root = service.git_root(norm_target) or norm_target
                        expected_root_entity = (
                            expected_input_entity
                            if target_root == norm_target
                            else capture_directory_entity(target_root)
                        )

                def _verify_relink_entity(candidate_root: Path) -> bool:
                    return (
                        capture_directory_entity(candidate_root) == expected_root_entity
                        and capture_directory_entity(Path(body.path)) == expected_input_entity
                    )

                if action == "remove":
                    service.update_entry(
                        wid, removed=True, expected_revision=body.expected_revision
                    )
                    reg.remove_context(wid)
                    reg.binding_epoch(wid)
                else:
                    if action == "git-init":
                        reg.directories.initialize_git(current_identity.path)
                    path = Path(current_identity.path if action == "git-init" else body.path)

                    if wid == reg.default.workspace_id and wid in reg.contexts:
                        normalized = service.normalize_path(path)
                        git_root = service.git_root(normalized)
                        root = git_root or normalized
                        if (
                            action == "relink"
                            and has_expectations
                            and str(root) != body.expected_root
                        ):
                            raise ApplicationError(
                                ApplicationErrorCode.STALE,
                                "Workspace root changed; refresh and retry",
                                details={"reason": "target_root_changed", "refresh_required": True},
                            )
                        replacement = current_identity.model_copy(
                            update={
                                "path": str(root),
                                "git_root": str(git_root) if git_root else None,
                            }
                        )

                        def validate(candidate):
                            if candidate != root:
                                raise WorkspaceError(
                                    "Workspace root changed; refresh and retry", code="stale"
                                )
                            if action == "relink":
                                reg.directories.validate(candidate)

                        # Build and bind before persisting a new root. A failed
                        # replacement leaves the old context addressable.
                        reg.replace_default(
                            replacement,
                            lambda: service.relink(
                                wid,
                                path,
                                expected_revision=body.expected_revision,
                                expected_old_path=current_identity.path,
                                expected_root=str(root),
                                validate_path=validate,
                                verify_entity=(
                                    _verify_relink_entity
                                    if expected_root_entity is not None
                                    else None
                                ),
                            ),
                        )
                    else:
                        service.relink(
                            wid,
                            path,
                            expected_revision=body.expected_revision,
                            expected_old_path=current_identity.path,
                            expected_root=body.expected_root if has_expectations else None,
                            validate_path=reg.directories.validate if action == "relink" else None,
                            verify_entity=(
                                _verify_relink_entity if expected_root_entity is not None else None
                            ),
                        )
                        # The writer lock and idle check above already cover loaded
                        # runtimes. Cold identities have no runtime to unload.
                        reg.remove_context(wid)
                        reg.binding_epoch(wid)
                return wid
            finally:
                lock.__exit__(None, None, None)

        return JSONResponse(
            await host.execute_command(lambda: receipt("workspace_" + action, body, apply, wid))
        )

    return [
        Route("/v1/directories", directories),
        Route("/v1/workspaces", workspaces, methods=["GET", "POST"]),
        Route("/v1/workspaces/resolve", resolve_workspace, methods=["POST"]),
        Route("/v1/workspaces/command-receipt", command_receipt, methods=["POST"]),
        Route("/v1/workspaces/{workspace_id}", workspace),
        Route("/v1/workspaces/{workspace_id}/{action}", manage, methods=["POST"]),
    ]

"""Session-scoped, suggestion-only planning protocol."""

from pydantic import Field
from starlette.responses import JSONResponse
from starlette.routing import Route

from morrow.application.node_steer import NodeSteerService
from morrow.core.application import (
    ApplicationCommandDisposition,
    ApplicationError,
    ApplicationErrorCode,
)
from morrow.core.workflows.definitions import WorkflowDefinitionSource
from morrow.core.workflows.planning import (
    ApplyWorkflowChangeRequest,
    CommandId,
    NodePlanningMetadata,
    PlanningValue,
    PlanNodeEdit,
    PlanWorkflowRequest,
    PrepareWorkflowChangeRequest,
    PrepareWorkflowRepairRequest,
    StartWorkflowPlanRequest,
    WorkflowPlanRunRequest,
)
from morrow.server.protocol import CommandRequest


class EditPlanRequest(PlanningValue):
    command_id: CommandId
    binding_id: str
    expected_version: int = Field(ge=1, strict=True)
    source: WorkflowDefinitionSource
    confirm_impact: bool = False
    confirm_write_access: bool = False
    metadata: dict[str, NodePlanningMetadata] = Field(default_factory=dict, max_length=16)


class WorkflowNodeSteerRequest(CommandRequest):
    """Targeted node steering: exact binding, root-session authorization (P6.2)."""

    session_id: str = Field(min_length=1, max_length=128)
    workflow_run_id: str = Field(min_length=1, max_length=128)
    node_run_id: str = Field(min_length=1, max_length=128)
    text: str = Field(min_length=1, max_length=4096)
    expected_revision: str | None = Field(default=None, max_length=128)


def wire(value):
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, dict):
        return {k: wire(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [wire(v) for v in value]
    return value


def operation_wire(value):
    # Stale/expired candidates stay internal evidence; clients read the current draft
    # or the explicit history endpoint instead of a full second source per operation.
    return wire(value.model_dump(mode="json", exclude={"candidate_source", "observation_start"}))


def planning_routes(host, parse_body, context):
    def service(request):
        return context(request).chat.planning

    def admission(request):
        return context(request).chat.admission

    root = "/v1/workspaces/{workspace_id}/sessions/{session_id}/task-plan"
    return [
        *_plan_authoring_routes(host, parse_body, service, admission, root),
        *_plan_history_routes(host, parse_body, service, context, root),
        *_plan_execution_routes(host, parse_body, context, admission, root),
        *_plan_control_routes(host, parse_body, context, root),
    ]


def _plan_authoring_routes(host, parse_body, service, admission, root):
    async def plan(request):
        sid = request.path_params["session_id"]
        if request.method == "GET":
            workbench = request.query_params.get("view") == "workbench"

            def query():
                plans = admission(request)
                view = plans.view(sid, include_history=not workbench, include_usage=not workbench)
                if workbench:
                    view["summary_revision"] = plans.summary(sid)["revision"]
                return view

            return JSONResponse(wire(await host.execute_query(query)))
        try:
            body = await parse_body(request, PlanWorkflowRequest)
        except ApplicationError:
            request.state.admission_rejected = True
            raise
        if body.session_id != sid:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Planning Session mismatch")

        def begin():
            svc = service(request)
            try:
                return svc.begin(body)
            except ApplicationError:
                request.state.admission_rejected = (
                    svc.repo.command(svc.workspace_id, body.command_id) is None
                )
                raise

        prepared = await host.execute_command(begin)
        result = await host.execute_preparation(
            lambda: service(request).dispatch(prepared, command=host.execute_command)
        )
        return JSONResponse(operation_wire(result))

    async def plan_summary(request):
        sid = request.path_params["session_id"]
        value = await host.execute_query(lambda: admission(request).summary(sid))
        return JSONResponse(wire(value))

    async def plan_command(request):
        sid, key = request.path_params["session_id"], request.path_params["command_id"]

        def lookup():
            svc = service(request)
            prepared = svc.repo.command(svc.workspace_id, key)
            if prepared is not None and prepared.session_id == sid:
                return prepared
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Planning command not found")

        return JSONResponse(operation_wire(await host.execute_query(lookup)))

    async def discard_plan_command(request):
        sid, key = request.path_params["session_id"], request.path_params["command_id"]
        operation = await host.execute_command(
            lambda: service(request).discard_unadmitted(sid, key)
        )
        return JSONResponse(
            {"operation": operation_wire(operation) if operation is not None else None}
        )

    async def edit(request):
        body = await parse_body(request, EditPlanRequest)
        result = await host.execute_command(
            lambda: service(request).edit(
                request.path_params["session_id"],
                body.binding_id,
                source=body.source,
                metadata=body.metadata,
                expected_version=body.expected_version,
                command_id=body.command_id,
                confirm_impact=body.confirm_impact,
                confirm_write_access=body.confirm_write_access,
            )
        )
        return JSONResponse(operation_wire(result))

    async def edit_node(request):
        body = await parse_body(request, PlanNodeEdit)
        result = await host.execute_command(
            lambda: service(request).edit_node(request.path_params["session_id"], body)
        )
        return JSONResponse(operation_wire(result))

    return [
        Route(root, plan, methods=["GET", "POST"]),
        Route(root + "/summary", plan_summary, methods=["GET"]),
        Route(root + "/edit", edit, methods=["POST"]),
        Route(root + "/nodes", edit_node, methods=["POST"]),
        Route(root + "/commands/{command_id}", plan_command),
        Route(root + "/commands/{command_id}/discard", discard_plan_command, methods=["POST"]),
    ]


def _plan_history_routes(host, parse_body, service, context, root):
    async def operation(request):
        sid, identity = request.path_params["session_id"], request.path_params["operation_id"]

        def read(svc):
            if request.method == "POST":
                result = svc.cancel(sid, identity)
            else:
                result = svc.get_operation(sid, identity)
            return {**operation_wire(result), "usage": svc.request_usage(identity)}

        if request.method == "POST":
            return JSONResponse(wire(await host.execute_command(lambda: read(service(request)))))
        return JSONResponse(wire(await host.execute_query(lambda: read(service(request)))))

    async def operation_history(request):
        sid = request.path_params["session_id"]

        def query():
            svc = service(request)
            svc.require_active_session(sid)
            raw_before = request.query_params.get("before")
            try:
                operations, cursor = svc.repo.operation_page(
                    svc.workspace_id,
                    sid,
                    before=int(raw_before) if raw_before is not None else None,
                    limit=int(request.query_params.get("limit", "50")),
                )
            except ValueError as exc:
                raise ApplicationError(
                    ApplicationErrorCode.INVALID, "Invalid planning history page"
                ) from exc
            return {"operations": [operation_wire(op) for op in operations], "next_cursor": cursor}

        return JSONResponse(await host.execute_query(query))

    def owned_draft(request):
        chat = context(request).chat
        svc = chat.planning
        sid = request.path_params["session_id"]
        draft_id = request.path_params["draft_id"]
        chat.require_session(sid)
        if svc.repo.binding_for_draft(svc.workspace_id, sid, draft_id) is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Planning draft is missing")
        return svc, draft_id

    async def draft_detail(request):
        def query():
            svc, draft_id = owned_draft(request)
            draft = svc.drafts.get(draft_id)
            if draft is None:
                raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Planning draft is missing")
            version = svc.repo.version(svc.workspace_id, draft_id, draft.draft.row_version)
            return {
                "draft": draft,
                "version": version.model_dump(mode="json", exclude={"source"}) if version else None,
            }

        return JSONResponse(wire(await host.execute_query(query)))

    async def history(request):
        def query():
            svc, draft_id = owned_draft(request)
            return svc.repo.history(
                svc.workspace_id,
                draft_id,
                after=int(request.query_params.get("after", "0")),
                limit=int(request.query_params.get("limit", "50")),
            )

        return JSONResponse(wire(await host.execute_query(query)))

    async def events(request):
        def query():
            svc = service(request)
            sid = request.path_params["session_id"]
            svc.require_active_session(sid)
            return svc.repo.events(
                svc.workspace_id, sid, after=int(request.query_params.get("after", "0"))
            )

        return JSONResponse(wire(await host.execute_query(query)))

    return [
        Route(root + "/operations", operation_history, methods=["GET"]),
        Route(root + "/operations/{operation_id}", operation, methods=["GET", "POST"]),
        Route(root + "/drafts/{draft_id}", draft_detail),
        Route(root + "/drafts/{draft_id}/history", history),
        Route(root + "/events", events),
    ]


def _plan_execution_routes(host, parse_body, context, admission, root):
    async def run_control(request, action):
        sid = request.path_params["session_id"]
        body = await parse_body(request, WorkflowPlanRunRequest)
        if body.session_id != sid:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Planning Session mismatch")

        def command():
            run, receipt = context(request).chat.plan_run_controls.execute(action, body)
            return {
                "run": admission(request).run_projection(run),
                "replayed": receipt.disposition is ApplicationCommandDisposition.REPLAY,
                "receipt": receipt,
            }

        return JSONResponse(wire(await host.execute_command(command)))

    async def pause(request):
        return await run_control(request, "pause")

    async def change(request):
        sid = request.path_params["session_id"]
        body = await parse_body(request, PrepareWorkflowChangeRequest)
        if body.session_id != sid:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Planning Session mismatch")

        def command():
            result = context(request).chat.changes.prepare(body)
            return {
                "run": admission(request).run_projection(result.run),
                "binding": result.binding,
                "replayed": result.replayed,
                "receipt": result.receipt,
            }

        return JSONResponse(wire(await host.execute_command(command)))

    async def apply_change(request):
        sid = request.path_params["session_id"]
        body = await parse_body(request, ApplyWorkflowChangeRequest)
        if body.session_id != sid:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Planning Session mismatch")

        def command():
            result = context(request).chat.changes.apply(body)
            return {
                "run": admission(request).run_projection(result.run),
                "child": admission(request).run_projection(result.child) if result.child else None,
                "binding": result.binding,
                "decision": result.decision,
                "replayed": result.replayed,
                "receipt": result.receipt,
            }

        return JSONResponse(wire(await host.execute_command(command)))

    async def resume(request):
        return await run_control(request, "resume")

    async def repair(request):
        sid = request.path_params["session_id"]
        body = await parse_body(request, PrepareWorkflowRepairRequest)
        if body.session_id != sid:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Planning Session mismatch")

        def command():
            result = context(request).chat.changes.prepare_repair(body)
            return {
                "run": admission(request).run_projection(result.run),
                "binding": result.binding,
                "replayed": result.replayed,
                "receipt": result.receipt,
            }

        return JSONResponse(wire(await host.execute_command(command)))

    async def start(request):
        sid = request.path_params["session_id"]
        body = await parse_body(request, StartWorkflowPlanRequest)
        if body.session_id != sid:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Planning Session mismatch")

        def command():
            started = admission(request).start(body)
            if not started.replayed:
                context(request).workflow_drivers.emit_created(started.run, relation="start")
            return {
                "run": started.run,
                "receipt": started.receipt,
                "replayed": started.replayed,
            }

        return JSONResponse(wire(await host.execute_command(command)))

    return [
        Route(root + "/start", start, methods=["POST"]),
        Route(root + "/pause", pause, methods=["POST"]),
        Route(root + "/change", change, methods=["POST"]),
        Route(root + "/apply-change", apply_change, methods=["POST"]),
        Route(root + "/resume", resume, methods=["POST"]),
        Route(root + "/repair", repair, methods=["POST"]),
    ]


def _plan_control_routes(host, parse_body, context, root):
    async def node_steer(request):
        sid = request.path_params["session_id"]
        body = await parse_body(request, WorkflowNodeSteerRequest)
        if body.session_id != sid:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Planning Session mismatch")

        def run():
            current = context(request)
            return NodeSteerService(
                current.journal,
                workspace_id=current.workspace_id,
                id_source=current.application.id_source,
                clock=current.journal.now,
            ).node_steer(
                sid,
                workflow_run_id=body.workflow_run_id,
                node_run_id=body.node_run_id,
                text=body.text,
                command_id=body.command_id,
                expected_revision=body.expected_revision,
            )

        return JSONResponse(wire(await host.execute_command(run)))

    return [
        Route(root + "/node-steer", node_steer, methods=["POST"]),
    ]

"""Bind frozen main-chat Workflow declarations to the existing ToolExecutor."""

from morrow.application.workflows.planning_features import ReadOnlyNodeConflict
from morrow.application.workflows.tool_feedback import READ_ONLY_GUIDANCE, WorkflowConflictGuard
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.capabilities import OperationIntent, OperationKind
from morrow.core.execution import StaleRowVersionError, tool_declaration
from morrow.core.workflow_operations import (
    WORKFLOW_TOOL_DECLARATIONS,
    WorkflowDraftTargetArguments,
    WorkflowTargetedControlArguments,
)
from morrow.runtime.policy import ToolApproval, ToolExecutionPolicy
from morrow.runtime.tool_arguments import PydanticArgumentsValidator
from morrow.runtime.tools import (
    ToolErrorCode,
    ToolExecutionError,
    ToolRegistry,
    make_tool,
)


def extend_workflow_tools(executor, service_factory):
    declarations = WORKFLOW_TOOL_DECLARATIONS["workflow-c"]
    registry = ToolRegistry()
    for tool in executor.tool_set.tools.values():
        registry.register(tool)

    def bind(name):
        async def handler(arguments, context):
            session_id = context.run.session_id
            try:
                service = service_factory()
                if name == "workflow_inspect":
                    return service.inspect(session_id, arguments)
                entry = service.journal.interactions.by_agent_run(
                    service.workspace_id, session_id, context.run.run_id
                )
                if entry is None:
                    raise ApplicationError(
                        ApplicationErrorCode.INVALID, "Workflow operation needs a chat interaction"
                    )
                if name == "workflow_draft":
                    return service.drafts.propose(session_id, entry, arguments)
                key = entry["client_message_id"]
                selection = arguments.selection
                if name == "workflow_start":
                    draft_start = isinstance(selection, WorkflowDraftTargetArguments)
                    propose = service.propose_draft_start if draft_start else service.propose_start
                    try:
                        proposal = propose(session_id, key, selection)
                    except ReadOnlyNodeConflict as exc:
                        check = (
                            service.check_draft_start
                            if draft_start
                            else service.check_published_start
                        )

                        def check_start(target):
                            return check(session_id, key, target)

                        guard = context.run.tool_guard
                        if isinstance(guard, WorkflowConflictGuard):
                            guard.record_conflict(selection, check_start)
                        else:
                            context.run.tool_guard = WorkflowConflictGuard(
                                selection, check_start, bound.tools
                            )
                        raise ToolExecutionError(
                            ToolErrorCode.INVALID_ARGUMENTS,
                            f"{exc.message}. {READ_ONLY_GUIDANCE}",
                            reason="workflow_read_only_conflict",
                        ) from None
                    preview = service.preview(proposal, include_input=False)
                    guard = context.run.tool_guard
                    if isinstance(guard, WorkflowConflictGuard) and preview["state"] == "pending":
                        guard.admitted(selection)
                    return preview
                if isinstance(selection, WorkflowTargetedControlArguments):
                    propose = service.propose_targeted_control
                else:
                    propose = service.propose_control
                return service.preview(propose(session_id, key, selection), include_input=False)
            except StaleRowVersionError:
                raise ToolExecutionError(
                    ToolErrorCode.INVALID_ARGUMENTS,
                    "Workflow version has changed",
                    reason="workflow_stale",
                ) from None
            except ApplicationError as exc:
                if exc.code not in {
                    ApplicationErrorCode.INVALID,
                    ApplicationErrorCode.NOT_FOUND,
                    ApplicationErrorCode.CONFLICT,
                    ApplicationErrorCode.STALE,
                }:
                    raise
                raise ToolExecutionError(
                    ToolErrorCode.INVALID_ARGUMENTS,
                    exc.message,
                    reason=f"workflow_{exc.code.value}",
                ) from None

        return handler

    for name, model, description in declarations:
        handler = bind(name)
        registry.register(
            make_tool(
                name=name,
                description=description,
                arguments_validator=PydanticArgumentsValidator(
                    model, redact_unknown_keys=name == "workflow_draft"
                ),
                handler=handler,
                context_handler=handler,
                intent_resolver=lambda _args, _call: OperationIntent(
                    kind=OperationKind.INTERNAL_READ
                ),
                execution_policy=ToolExecutionPolicy(approval=ToolApproval.NEVER),
                recovery_declaration=tool_declaration(name),
            )
        )
    bound = registry.snapshot()
    return executor.with_tool_set(bound)

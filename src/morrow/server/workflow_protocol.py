"""Translate the server's routing mode into advertised and frozen protocols."""

from dataclasses import dataclass

from morrow.core.agent_runs import MainChatWorkflowToolsetVersion


@dataclass(frozen=True)
class WorkflowProtocol:
    toolset: MainChatWorkflowToolsetVersion | None
    task_planning: bool = False
    chat_routing: bool = False


_DISABLED = WorkflowProtocol(None)
_CURRENT = WorkflowProtocol("workflow-c", task_planning=True, chat_routing=True)


def workflow_protocol(mode: str) -> WorkflowProtocol:
    return _DISABLED if mode == "0" else _CURRENT

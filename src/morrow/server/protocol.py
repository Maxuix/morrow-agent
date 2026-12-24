"""Versioned wire protocol for the local Core API.

Request bodies are strict ``ProtocolModel`` objects (extras rejected), so
clients cannot smuggle unexpected fields — including permission-elevation
attempts — past the transport. Response projections are assembled field by
field in ``projections``; this module carries shapes, not business rules.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from pydantic import Field, field_validator

from morrow.core.agent_definitions import AgentDefinitionSource
from morrow.core.domain import COMMAND_ID_PREFIX, validate_prefixed_id
from morrow.core.execution import ApprovalDecision
from morrow.core.models import ProtocolModel
from morrow.core.orchestration import GraphPlanningRequest, OrchestrationPolicy
from morrow.core.workflows.definitions import WorkflowDefinitionSource
from morrow.core.workflows.patches import FutureGraphPatch
from morrow.core.workflows.runs import WorkflowCorrection

PROTOCOL_VERSION = 1
API_PREFIX = "/v1"

CommandId = Annotated[str, Field(min_length=1, max_length=128)]


def _optional_command_id(value: str | None) -> str | None:
    if value is None:
        return None
    return validate_prefixed_id(value, COMMAND_ID_PREFIX)


class CommandRequest(ProtocolModel):
    """Base for every mutation body: a client-supplied idempotent Command ID."""

    command_id: str | None = None

    @field_validator("command_id")
    @classmethod
    def _valid_command_id(cls, value: str | None) -> str | None:
        return _optional_command_id(value)


class SessionCreateRequest(CommandRequest):
    session_id: str | None = None


class TaskCreateRequest(CommandRequest):
    session_id: str = Field(min_length=1, max_length=128)


class ArchiveGuardRequest(ProtocolModel):
    session_id: str = Field(min_length=1, max_length=128)
    expected_updated_at: datetime
    expected_end_record_id: str | None = Field(default=None, max_length=128)


class TaskTransitionRequest(CommandRequest):
    expected_row_version: int | None = Field(default=None, ge=1)
    archive_guard: ArchiveGuardRequest | None = None


class WorkflowStartRequest(CommandRequest):
    workflow_definition_id: str = Field(min_length=1, max_length=128)
    workflow_revision_id: str = Field(min_length=1, max_length=128)
    session_id: str = Field(min_length=1, max_length=128)
    root_task_run_id: str = Field(min_length=1, max_length=128)
    expected_root_row_version: int = Field(ge=1)
    objective: str = Field(min_length=1, max_length=4096)
    client_message_id: str | None = Field(default=None, max_length=128)


class WorkflowControlRequest(CommandRequest):
    expected_row_version: int | None = Field(default=None, ge=1, strict=True)


class WorkflowResumeRequest(WorkflowControlRequest):
    discard_blocked_steering: bool = Field(default=False, strict=True)
    drive: bool = True


class WorkflowRerunRequest(CommandRequest):
    correction: WorkflowCorrection | None = None
    full: bool = False


class WorkflowAbandonRequest(CommandRequest):
    expected_row_version: int = Field(ge=1)


class PatchCommandRequest(CommandRequest):
    patch: FutureGraphPatch
    include_details: bool = False


class WorkflowDraftCreateRequest(CommandRequest):
    draft_id: str | None = Field(default=None, pattern=r"^wdraft_[A-Za-z0-9_-]+$")
    source: WorkflowDefinitionSource
    expected_source_revision: int = Field(ge=0)


class WorkflowDraftUpdateRequest(CommandRequest):
    source: WorkflowDefinitionSource
    expected_row_version: int = Field(ge=1)


class WorkflowDraftRowRequest(CommandRequest):
    expected_row_version: int = Field(ge=1)


class GraphPlanRequest(CommandRequest):
    planning: GraphPlanningRequest


class OrchestrationPolicyRequest(CommandRequest):
    policy: OrchestrationPolicy
    expected_revision: int = Field(ge=0, strict=True)


class AgentDefinitionWriteRequest(CommandRequest):
    source: AgentDefinitionSource
    expected_source_revision: int = Field(ge=0)


class AgentDefinitionPublishRequest(CommandRequest):
    expected_head_revision: int = Field(ge=0)
    enabled: bool = True


class ApprovalResolveRequest(CommandRequest):
    decision: ApprovalDecision


class EventWire(ProtocolModel):
    cursor: int = Field(ge=1)
    event_id: str
    event_type: str
    aggregate_kind: str
    aggregate_id: str
    payload: dict[str, Any]
    created_at: str


class EventsPageWire(ProtocolModel):
    events: tuple[EventWire, ...]
    latest_cursor: int = Field(ge=0)
    has_more: bool


class MetaWire(ProtocolModel):
    protocol_version: int
    workspace_id: str
    latest_cursor: int = Field(ge=0)
    instance_id: str | None = None


class ReplanDecisionRequest(CommandRequest):
    approved: bool
    expected_row_version: int = Field(ge=1)

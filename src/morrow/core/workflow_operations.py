"""Versioned business proposals made by the main chat Agent."""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field, RootModel, model_validator

from morrow.core.models import ProtocolModel
from morrow.core.tool_validation import CuratedArgumentError
from morrow.core.workflows.planning import PlanSpec

WORKFLOW_INDEX_PREFIX = "Workflow index and user message references:\n"

OperationId = Annotated[str, Field(pattern=r"^cmd_wop_[a-f0-9]{40}$")]
RecordId = Annotated[str, Field(pattern=r"^rec_[A-Za-z0-9_-]+$", max_length=128)]
RunAction = Literal["pause", "resume", "cancel"]
WorkflowAction = Literal[
    "start",
    "start_draft",
    "apply_change",
    "pause",
    "resume",
    "cancel",
    "resume_with_input",
    "steer",
]


class PublishedWorkflowArguments(ProtocolModel):
    workflow_revision_id: str = Field(pattern=r"^wrev_[A-Za-z0-9_-]+$", max_length=128)
    source_record_ids: tuple[RecordId, ...] = Field(min_length=1, max_length=8)


class WorkflowDraftArguments(ProtocolModel):
    action: Literal["create", "revise", "save", "discard"]
    spec: PlanSpec | None = None
    mode: Literal["initial", "change", "repair"] = "initial"
    source_record_ids: tuple[RecordId, ...] = Field(default=(), max_length=8)
    draft_id: str | None = Field(default=None, pattern=r"^wdraft_[A-Za-z0-9_-]+$")
    expected_version: int | None = Field(default=None, ge=1, strict=True)
    parent_run_id: str | None = Field(default=None, pattern=r"^wrun_[A-Za-z0-9_-]+$")
    parent_row_version: int | None = Field(default=None, ge=1, strict=True)

    @model_validator(mode="after")
    def operation_target(self):
        if self.parent_run_id is not None and self.parent_row_version is None:
            raise CuratedArgumentError(
                "missing_parent_version",
                "Supply the selected parent run's current row version.",
                path=("parent_row_version",),
            )
        if self.parent_run_id is None and self.parent_row_version is not None:
            raise CuratedArgumentError(
                "missing_parent_run",
                "Supply parent_run_id together with parent_row_version.",
                path=("parent_run_id",),
            )
        if self.action == "create":
            if not self.source_record_ids:
                raise CuratedArgumentError(
                    "missing_sources",
                    "Creating a draft requires source_record_ids for the original user task.",
                    path=("source_record_ids",),
                )
            if self.draft_id:
                raise CuratedArgumentError(
                    "unexpected_draft_id",
                    "Omit draft_id when creating a draft.",
                    path=("draft_id",),
                )
            if self.expected_version:
                raise CuratedArgumentError(
                    "unexpected_version",
                    "Omit expected_version when creating a draft.",
                    path=("expected_version",),
                )
            if self.mode != "initial" and self.parent_run_id is None:
                raise CuratedArgumentError(
                    "missing_parent_run",
                    "Creating a change or repair requires the parent run and its row version.",
                    path=("parent_run_id",),
                )
            if self.mode == "initial" and self.parent_run_id is not None:
                raise CuratedArgumentError(
                    "unexpected_parent_run",
                    "Omit parent_run_id and parent_row_version for an initial draft.",
                    path=("parent_run_id",),
                )
        else:
            if not self.draft_id:
                raise CuratedArgumentError(
                    "missing_draft_id",
                    "Revising, saving or discarding a draft requires its draft_id.",
                    path=("draft_id",),
                )
            if not self.expected_version:
                raise CuratedArgumentError(
                    "missing_version",
                    "Revising, saving or discarding a draft requires its current expected_version.",
                    path=("expected_version",),
                )
            if self.source_record_ids:
                raise CuratedArgumentError(
                    "unexpected_sources",
                    "Omit source_record_ids. Keep draft_id and expected_version, and include "
                    "the updated spec when revising.",
                    path=("source_record_ids",),
                )
        if self.action in {"create", "revise"} and self.spec is None:
            raise CuratedArgumentError(
                "missing_spec", "Supply a structured spec for create or revise.", path=("spec",)
            )
        if self.action in {"save", "discard"} and self.spec is not None:
            raise CuratedArgumentError(
                "unexpected_spec", "Omit spec when saving or discarding.", path=("spec",)
            )
        return self


class WorkflowDraftTargetArguments(ProtocolModel):
    """The exact visible target. Workflow computes its own admission evidence."""

    draft_id: str = Field(pattern=r"^wdraft_[A-Za-z0-9_-]+$")
    expected_draft_version: int = Field(ge=1, strict=True)
    parent_run_id: str | None = Field(default=None, pattern=r"^wrun_[A-Za-z0-9_-]+$")
    parent_row_version: int | None = Field(default=None, ge=1, strict=True)

    @model_validator(mode="after")
    def exact_parent(self):
        if (self.parent_run_id is None) != (self.parent_row_version is None):
            raise ValueError("Specify the selected parent run and row version together")
        return self


class WorkflowStartArgumentsV3(ProtocolModel):
    selection: PublishedWorkflowArguments | WorkflowDraftTargetArguments


class WorkflowControlArguments(ProtocolModel):
    action: RunAction
    workflow_run_id: str = Field(pattern=r"^wrun_[A-Za-z0-9_-]+$", max_length=128)
    expected_row_version: int = Field(ge=1, strict=True)


class WorkflowTargetedControlArguments(ProtocolModel):
    action: Literal["resume_with_input", "steer"]
    workflow_run_id: str = Field(pattern=r"^wrun_[A-Za-z0-9_-]+$", max_length=128)
    expected_row_version: int = Field(ge=1, strict=True)
    node_run_id: str = Field(pattern=r"^nrun_[A-Za-z0-9_-]+$", max_length=128)
    segment_id: str = Field(min_length=1, max_length=128)
    source_record_id: RecordId


class WorkflowPanelRunControl(WorkflowControlArguments):
    discard_blocked_steering: bool = Field(default=False, strict=True)
    command_id: str | None = Field(default=None, pattern=r"^cmd_[A-Za-z0-9_-]+$", max_length=128)


class WorkflowPanelControl(RootModel[WorkflowPanelRunControl | WorkflowTargetedControlArguments]):
    """Exact operation shown and selected by a user's control click."""


class WorkflowInspectArgumentsV2(ProtocolModel):
    kind: Literal["published", "run", "node", "operation", "messages", "draft"]
    target_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]+$", max_length=128)


class WorkflowControlArgumentsV2(ProtocolModel):
    selection: WorkflowControlArguments | WorkflowTargetedControlArguments


_DRAFT_TOOL = (
    "workflow_draft",
    WorkflowDraftArguments,
    "Create, revise, save, or discard an exact structured workflow draft. "
    "Changes and repairs require an explicit parent run and version.",
)
_TARGETED_CONTROL_TOOL = (
    "workflow_control",
    WorkflowControlArgumentsV2,
    "Propose an exact workflow action. For targeted input, bind the segment "
    "and a user message record. A user must confirm.",
)

# These inputs determine the provider-facing schema and the frozen tool digest.
WORKFLOW_TOOL_DECLARATIONS = {
    "workflow-c": (
        (
            "workflow_inspect",
            WorkflowInspectArgumentsV2,
            "Inspect published versions, visible runs, target segments, drafts, and operations. "
            "Without a draft target this lists summaries. Inspect the exact draft ID for "
            "admission details or change impact.",
        ),
        _DRAFT_TOOL,
        (
            "workflow_start",
            WorkflowStartArgumentsV3,
            "Propose starting a published isolated revision or an exact draft. "
            "For a draft, use the inspected draft ID and version, plus the parent run "
            "and row version for a change or repair. The server binds admission evidence. "
            "A user must confirm.",
        ),
        _TARGETED_CONTROL_TOOL,
    ),
}


class WorkflowOperationDecision(ProtocolModel):
    expected_revision: int = Field(ge=1, strict=True)
    choice: Literal["confirm", "reject"]


class WorkflowPlanImpact(ProtocolModel):
    writing_nodes: tuple[str, ...] = ()
    added_node_ids: tuple[str, ...] = ()
    removed_node_ids: tuple[str, ...] = ()
    changed_node_ids: tuple[str, ...] = ()
    added_edges: tuple[tuple[str, str], ...] = ()
    removed_edges: tuple[tuple[str, str], ...] = ()


class WorkflowOperation(ProtocolModel):
    command_id: OperationId
    workspace_id: str
    session_id: str
    client_message_id: str
    action: WorkflowAction
    target_id: str
    target_row_version: int | None = Field(default=None, ge=1)
    node_run_id: str | None = None
    segment_id: str | None = None
    control_generation: int | None = Field(default=None, ge=1)
    draft_version: int | None = Field(default=None, ge=1)
    admission_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    parent_run_id: str | None = None
    definition_id: str | None = None
    source_record_ids: tuple[RecordId, ...] = Field(default=(), max_length=8)
    input_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    access_mode: Literal["read", "write"] | None = None
    plan_impact: WorkflowPlanImpact | None = None
    revision: int = Field(default=1, ge=1)
    state: Literal["pending", "applied", "rejected", "stale"] = "pending"
    decision: WorkflowOperationDecision | None = None
    result_run_id: str | None = None
    result_row_version: int | None = None
    result_status: str | None = None
    message: str | None = Field(default=None, max_length=512)
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def check_operation(self):
        if self.action == "start":
            if (
                not (
                    self.definition_id
                    and self.source_record_ids
                    and self.input_digest
                    and self.access_mode
                )
                or self.target_row_version is not None
            ):
                raise ValueError("Workflow start requires a revision and frozen task evidence")
        elif self.action in {"start_draft", "apply_change"}:
            if (
                not self.draft_version
                or not self.admission_digest
                or (self.parent_run_id is None) != (self.target_row_version is None)
                or (self.action == "apply_change" and self.parent_run_id is None)
            ):
                raise ValueError("A draft operation requires its frozen admission evidence")
        elif self.action in {"steer", "resume_with_input"}:
            if (
                self.target_row_version is None
                or self.node_run_id is None
                or self.segment_id is None
                or len(self.source_record_ids) != 1
                or self.input_digest is None
                or self.definition_id is not None
                or self.access_mode is not None
                or (self.action == "resume_with_input") != (self.control_generation is not None)
            ):
                raise ValueError(
                    "Targeted Workflow control requires exact run, node and input evidence"
                )
        elif self.target_row_version is None or any(
            (
                self.definition_id,
                self.source_record_ids,
                self.input_digest,
                self.access_mode,
                self.node_run_id,
                self.segment_id,
                self.control_generation,
            )
        ):
            raise ValueError("Workflow control requires a run row version")
        if (self.state == "pending") != (self.decision is None):
            raise ValueError("Only a resolved operation carries a decision")
        result = (self.result_run_id, self.result_row_version, self.result_status)
        if not (all(result) if self.state == "applied" else not any(result)):
            raise ValueError("Only an applied operation carries a complete run receipt")
        return self

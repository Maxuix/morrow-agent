"""Frozen task authority and current workspace limits for Workflow continuations."""

from dataclasses import dataclass

from morrow.application.workflows import planning_features
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.artifacts import ArtifactError
from morrow.core.workflows.contracts import TaskContract
from morrow.core.workflows.runs import WorkflowRun


@dataclass(frozen=True)
class RunAuthority:
    task: TaskContract
    constraints: tuple[str, ...]
    access_mode: str


class WorkflowRunAuthority:
    def __init__(self, application, journal, artifacts, workspace_id):
        self.application = application
        self.journal = journal
        self.artifacts = artifacts
        self.workspace_id = workspace_id

    def merged_constraints(self, frozen):
        inspection = self.application.workspace_state_service.inspect(self.workspace_id)
        current = (
            ()
            if inspection.read_only
            else planning_features.workspace_task_constraints(self.application, self.workspace_id)
        )
        return tuple(dict.fromkeys((*current, *frozen)))

    def check_start_access(self, contract, nodes):
        """An explicit template grants its declared access up to the current ceiling."""
        if any(node.access_mode == "write" for node in nodes):
            planning_features.require_confirmable_write_access(
                self, contract, constraints=self.merged_constraints(())
            )

    def check_patch_access(self, run, future_nodes):
        """A published graph has explicit node access, subject to read-only limits."""
        writers = tuple(node for node in future_nodes if node.access_mode == "write")
        if writers:
            authority = self.resolve(run, published_patch=True)
            planning_features.require_node_access(
                writers, authority.access_mode, code=ApplicationErrorCode.STALE
            )

    def resolve(self, run, *, frozen_constraints=(), published_patch=False) -> RunAuthority:
        try:
            artifact_id = run.input_artifacts[0].artifact_id
            metadata = self.artifacts.get(artifact_id)
            if metadata is None:
                raise ValueError("missing task")
            contract = TaskContract.model_validate_json(
                self.artifacts.read(artifact_id, max_bytes=metadata.byte_size).content
            )
        except (ArtifactError, IndexError, ValueError):
            raise ApplicationError(
                ApplicationErrorCode.STALE, "The original Workflow task is unavailable"
            ) from None

        lineage_constraints, confirmed_write, planned = self._lineage(run)
        constraints = self.merged_constraints((*lineage_constraints, *frozen_constraints))
        if confirmed_write or (published_patch and not planned):
            try:
                planning_features.require_confirmable_write_access(
                    self, contract, constraints=constraints
                )
            except ApplicationError:
                access = "read"
            else:
                access = "write"
        else:
            access = planning_features.current_task_access(self, contract, constraints=constraints)
        return RunAuthority(contract, constraints, access)

    def _lineage(self, run: WorkflowRun) -> tuple[tuple[str, ...], bool, bool]:
        ws = self.workspace_id
        workflows = self.journal.workflows
        repo = workflows.planning
        constraints: list[str] = []
        confirmed_write = planned = False
        seen = set()
        while run.workflow_run_id not in seen:
            seen.add(run.workflow_run_id)
            parent_id = run.parent_run_id
            decision = (
                repo.accepted_change(ws, run.workflow_run_id)
                if run.run_relation == "continuation"
                else None
            )
            if decision is not None:
                binding = repo.binding_for_draft(ws, decision.session_id, decision.draft_id)
                if (
                    binding is None
                    or binding.status != "closed"
                    or binding.mode != "change"
                    or decision.parent_run_id != parent_id
                    or binding.parent_run_id != parent_id
                ):
                    raise ApplicationError(
                        ApplicationErrorCode.STALE, "Accepted Workflow change is missing"
                    )
                constraints.extend(binding.context_ref.constraints)
            provenance = workflows.get_task_plan_provenance(ws, run.workflow_revision_id)
            if provenance is not None:
                planned = True
                origin = repo.get_binding(ws, provenance.planning_binding_id)
                version = repo.version(ws, provenance.draft_id, provenance.draft_version)
                if origin is None or version is None:
                    raise ApplicationError(
                        ApplicationErrorCode.STALE, "Original Workflow plan is missing"
                    )
                constraints.extend(origin.context_ref.constraints)
                confirmed_write |= version.write_access_confirmed
                parent_id = parent_id or provenance.repair_of_run_id
            if parent_id is None:
                return tuple(constraints), confirmed_write, planned
            parent = workflows.get_run(ws, parent_id)
            if parent is None:
                break
            run = parent
        raise ApplicationError(ApplicationErrorCode.STALE, "Workflow run lineage is incomplete")

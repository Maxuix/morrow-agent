"""The single typed Command/Query boundary for completed Stage 4 domains."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from morrow.adapters.state.journal import SqliteOperationalJournal
from morrow.application.api_context import ApplicationCommandContext
from morrow.application.api_permissions import PermissionApplicationService
from morrow.application.api_recovery import RecoveryApplicationService
from morrow.application.artifacts import ArtifactService
from morrow.application.checkpoints import ContextCheckpointService, SessionForkService
from morrow.application.cleanup import ArtifactCleanupService
from morrow.application.learning.inbox import LearningApplicationService
from morrow.application.learning.memory import MemoryApplicationService
from morrow.application.learning.policy import LearningPolicyService, LearningPolicyStatus
from morrow.application.learning.requests import LearningReviewRequestService
from morrow.application.learning.runner import LearningReviewRunner, LearningReviewRunResult
from morrow.application.preferences.inbox import PreferenceInbox
from morrow.application.preferences.jobs import (
    PreferenceReviewJobView,
    PreferenceReviewStatusView,
)
from morrow.application.preferences.queries import PreferenceQueries
from morrow.application.preferences.reviewer import PreferenceReviewRunner
from morrow.application.recovery import RecoveryService
from morrow.application.tasks import TaskService
from morrow.application.turns import TurnSubmitResult
from morrow.application.workflows.session_ownership import SessionWorkflowOwnership
from morrow.core.application import (
    ApplicationCommandResult,
    ApplicationError,
    ApplicationErrorCode,
    ApplicationEvent,
    QueryPage,
)
from morrow.core.artifacts import ArtifactKind, ArtifactMetadata
from morrow.core.computer_use import SelectedWindowScope
from morrow.core.domain import (
    WORKSPACE_ID_PREFIX,
    DurableSession,
    DurableTaskRun,
    SessionHealth,
    SessionLifecycle,
    TaskOutcome,
    TaskRunPurpose,
    sha256_digest,
    validate_prefixed_id,
)
from morrow.core.execution import DurableApproval, DurableToolExecution
from morrow.core.learning import (
    LearningCandidate,
    LearningCandidateStatus,
    LearningEvidence,
    LearningReview,
    LearningReviewStatus,
)
from morrow.core.learning_ports import LEARNING_CONTEXT_MAX_RENDERED_CHARS, LearningReviewerPort
from morrow.core.permissions import (
    CapabilityGrant,
    CapabilityName,
    PermissionSnapshot,
)
from morrow.core.ports import IdSource
from morrow.core.preference_persistence_models import PreferenceReviewJobStatus
from morrow.core.recovery import RecoveryReport, RecoveryResolution
from morrow.core.runtime_policy import REVIEW_MAX_TIMEOUT_SECONDS
from morrow.runtime.ids import RandomIdSource


def _now(clock: Callable[[], datetime] | None) -> datetime:
    value = clock() if clock is not None else datetime.now(UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class OperationalApplicationService:
    """Compose existing domain services without introducing a second lifecycle."""

    def __init__(
        self,
        *,
        journal: SqliteOperationalJournal,
        workspace_id: str,
        id_source: IdSource | None = None,
        tasks: TaskService | None = None,
        artifacts: ArtifactService | None = None,
        recovery: RecoveryService | None = None,
        checkpoints: ContextCheckpointService | None = None,
        forks: SessionForkService | None = None,
        persistence=None,
        clock: Callable[[], datetime] | None = None,
        learning_reviewer: LearningReviewerPort | None = None,
        learning_model=None,
        learning_review_timeout_seconds: float = REVIEW_MAX_TIMEOUT_SECONDS,
        learning_review_lease_seconds: int = int(REVIEW_MAX_TIMEOUT_SECONDS) + 60,
        learning_review_context_chars: int = LEARNING_CONTEXT_MAX_RENDERED_CHARS,
        config_service=None,
        preference_inbox: PreferenceInbox | None = None,
        preference_queries: PreferenceQueries | None = None,
        preference_review_runner: PreferenceReviewRunner | None = None,
        review_worker=None,
    ) -> None:
        self.journal = journal
        try:
            self.workspace_id = validate_prefixed_id(workspace_id, WORKSPACE_ID_PREFIX)
        except ValueError as exc:
            raise ApplicationError(ApplicationErrorCode.INVALID, "workspace ID is invalid") from exc
        self.id_source = id_source or RandomIdSource()
        self.clock = clock or journal.now
        self.tasks = tasks or TaskService(
            journal=journal,
            workspace_id=workspace_id,
            id_source=self.id_source,
            clock=self.clock,
        )
        self.artifacts = artifacts
        self.recovery = recovery
        self.checkpoints = checkpoints
        self.forks = forks
        self.persistence = persistence
        self.command_context = ApplicationCommandContext(
            journal=self.journal,
            workspace_id=self.workspace_id,
            id_source=self.id_source,
            clock=self.clock,
            tasks=self.tasks,
            recovery=self.recovery,
            persistence=self.persistence,
        )
        self._recovery_commands = RecoveryApplicationService(self.command_context)
        self._permission_commands = PermissionApplicationService(self.command_context)
        self.learning_policy = LearningPolicyService(self.command_context)
        self.learning = LearningApplicationService(
            self.command_context,
            policy=self.learning_policy,
            config_service=config_service,
        )
        self.memory = MemoryApplicationService(self.command_context)
        self.learning_reviews = LearningReviewRequestService(
            journal=self.journal,
            workspace_id=self.workspace_id,
            id_source=self.id_source,
            clock=self.clock,
        )
        self.learning_review_runner = LearningReviewRunner(
            journal=self.journal,
            workspace_id=self.workspace_id,
            id_source=self.id_source,
            clock=self.clock,
            timeout_seconds=learning_review_timeout_seconds,
            lease_seconds=learning_review_lease_seconds,
            context_char_limit=learning_review_context_chars,
            reviewer=learning_reviewer,
            model=learning_model,
        )
        self.preference_inbox = preference_inbox
        self.preference_queries = preference_queries
        self.preference_review_runner = preference_review_runner
        self.review_worker = review_worker

    # Queries -----------------------------------------------------------------

    def get_session(self, session_id: str) -> DurableSession | None:
        return self._query(lambda: self.journal.get_session(self.workspace_id, session_id))

    def list_sessions(
        self, *, cursor: str | None = None, limit: int = 50, include_execution: bool = False
    ) -> QueryPage[DurableSession]:
        offset = self._offset(cursor, limit)
        items, next_cursor = self._query(
            lambda: self.journal.list_session_page(
                self.workspace_id, offset=offset, limit=limit, include_execution=include_execution
            )
        )
        return QueryPage(items, next_cursor)

    def get_task(self, task_run_id: str) -> DurableTaskRun | None:
        return self._query(lambda: self.journal.get_task_run(self.workspace_id, task_run_id))

    def get_agent_run_observation(self, agent_run_id: str):
        """Return only the bounded, message-free AgentRun inspection projection."""

        return self._query(
            lambda: self.journal.get_agent_run_observation(self.workspace_id, agent_run_id)
        )

    def get_agent_run_fingerprint(self, agent_run_id: str) -> dict[str, str | None] | None:
        """Return frozen digest evidence without exposing prompt or credentials."""
        run = self._query(lambda: self.journal.get_agent_run(self.workspace_id, agent_run_id))
        if run is None:
            return None
        snapshot = run.snapshot
        return {
            "tool_schema_digest": snapshot.tool_schema_digest,
            "run_policy_digest": snapshot.run_policy_digest,
            "provider_config_digest": snapshot.provider_runtime.config_digest,
            "generation_digest": snapshot.provider_runtime.generation_digest,
            "prompt_profile_digest": snapshot.prompt_profile_digest,
            "role_prompt_digest": snapshot.role_prompt_digest,
            "project_instruction_selection_digest": snapshot.project_instruction_selection_digest,
        }

    def list_tasks(
        self, session_id: str, *, cursor: str | None = None, limit: int = 50
    ) -> QueryPage[DurableTaskRun]:
        self._require_session(session_id)
        offset = self._offset(cursor, limit)
        items = self._query(lambda: self.tasks.list(session_id))
        page = items[offset : offset + limit]
        return QueryPage(page, str(offset + len(page)) if offset + len(page) < len(items) else None)

    def list_outcomes(self, task_run_id: str) -> tuple[TaskOutcome, ...]:
        task = self._require_task(task_run_id)
        return self._query(
            lambda: self.journal.list_task_outcomes(self.workspace_id, task.task_run_id)
        )

    def get_artifact(self, artifact_id: str) -> ArtifactMetadata | None:
        if self.artifacts is None:
            return None
        return self._query(lambda: self.artifacts.get(artifact_id))

    def get_grant(self, grant_id: str) -> CapabilityGrant | None:
        return self._query(lambda: self.journal.get_capability_grant(self.workspace_id, grant_id))

    def list_grants(
        self,
        *,
        agent_run_id: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> QueryPage[CapabilityGrant]:
        offset = self._offset(cursor, limit)
        grants = self._query(
            lambda: self.journal.list_capability_grants(
                self.workspace_id, agent_run_id=agent_run_id
            )
        )
        page = grants[offset : offset + limit]
        return QueryPage(
            page, str(offset + len(page)) if offset + len(page) < len(grants) else None
        )

    def get_permission_snapshot(self, permission_snapshot_id: str) -> PermissionSnapshot | None:
        return self._query(
            lambda: self.journal.get_permission_snapshot(self.workspace_id, permission_snapshot_id)
        )

    def list_permission_snapshots(
        self,
        *,
        agent_run_id: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> QueryPage[PermissionSnapshot]:
        offset = self._offset(cursor, limit)
        snapshots = self._query(
            lambda: self.journal.list_permission_snapshots(
                self.workspace_id, agent_run_id=agent_run_id
            )
        )
        page = snapshots[offset : offset + limit]
        return QueryPage(
            page, str(offset + len(page)) if offset + len(page) < len(snapshots) else None
        )

    def list_artifacts(
        self,
        *,
        session_id: str | None = None,
        task_run_id: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> QueryPage[ArtifactMetadata]:
        if session_id is not None:
            self._require_session(session_id)
        if task_run_id is not None:
            task = self._require_task(task_run_id)
            if session_id is not None and task.session_id != session_id:
                raise ApplicationError(
                    ApplicationErrorCode.CROSS_WORKSPACE,
                    "TaskRun does not belong to the requested Session",
                )
        if self.artifacts is None:
            return QueryPage(())
        offset = self._offset(cursor, limit)
        items = self._query(
            lambda: self.journal.list_artifacts(
                self.workspace_id, session_id=session_id, task_run_id=task_run_id
            )
        )
        items = tuple(item for item in items if item.kind is not ArtifactKind.WORKSPACE_SNAPSHOT)
        page = items[offset : offset + limit]
        return QueryPage(page, str(offset + len(page)) if offset + len(page) < len(items) else None)

    def get_recovery(self, report_id: str) -> RecoveryReport | None:
        if self.recovery is None:
            return None
        return self._query(lambda: self.journal.get_report(self.workspace_id, report_id))

    def list_recovery(self, session_id: str) -> tuple[RecoveryReport, ...]:
        self._require_session(session_id)
        return self._query(
            lambda: self.journal.list_recovery_reports(self.workspace_id, session_id)
        )

    def list_checkpoints(self, session_id: str):
        self._require_session(session_id)
        return self._query(
            lambda: self.journal.list_context_checkpoints(self.workspace_id, session_id)
        )

    def list_events(
        self, *, after_cursor: int = 0, limit: int = 100
    ) -> QueryPage[ApplicationEvent]:
        if not isinstance(after_cursor, int) or isinstance(after_cursor, bool) or after_cursor < 0:
            raise ApplicationError(
                ApplicationErrorCode.INVALID, "application event cursor is invalid"
            )
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise ApplicationError(
                ApplicationErrorCode.INVALID, "application event page size is invalid"
            )
        events = self._query(
            lambda: self.journal.list_application_events(
                self.workspace_id, after_cursor=after_cursor, limit=limit
            )
        )
        next_cursor = events[-1].cursor if len(events) == limit else None
        return QueryPage(events, str(next_cursor) if next_cursor is not None else None)

    def learning_policy_status(self) -> LearningPolicyStatus:
        return self.learning_policy.get_status()

    def learning_status(self):
        return self.learning.status()

    def get_learning_candidate_view(self, candidate_id: str):
        return self.learning.get_candidate(candidate_id)

    def list_learning_candidate_views(self, **kwargs):
        return self.learning.list_candidates(**kwargs)

    def get_learning_review_view(self, review_id: str):
        return self.learning.get_review(review_id)

    def list_learning_review_views(self, **kwargs):
        return self.learning.list_reviews(**kwargs)

    def preview_learning_candidate_decision(self, candidate_id: str, **kwargs):
        return self.learning.preview_candidate_decision(candidate_id, **kwargs)

    def accept_learning_candidate(self, command):
        return self.learning.accept_candidate(command)

    def edit_and_accept_learning_candidate(self, command):
        return self.learning.edit_and_accept_candidate(command)

    def list_learning_promotions(self, *, state=None):
        return self.learning.list_promotion_operations(state=state)

    def get_learning_promotion(self, operation_id: str):
        return self.learning.get_promotion_operation(operation_id)

    def recover_learning_promotion(self, operation_id: str, *, action: str):
        return self.learning.recover_promotion_operation(operation_id, action=action)

    def preview_learning_undo(self, activation_id: str):
        return self.learning.preview_learning_undo(activation_id)

    def undo_learning_activation(self, activation_id: str, *, command_id: str):
        return self.learning.undo_learning_activation(
            activation_id,
            command_id=command_id,
        )

    def get_learning_activation(self, activation_id: str):
        return self.learning.get_learning_activation(activation_id)

    def list_learning_activations(self, *, target: str | None = None, path: str | None = None):
        return self.learning.list_learning_activations(target=target, path=path)

    def list_preference_proposal_views(self, **kwargs):
        return self._preference_inbox().list(**kwargs)

    def list_preference_review_jobs(
        self,
        *,
        status: PreferenceReviewJobStatus | str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> QueryPage[PreferenceReviewJobView]:
        selected_status = self._preference_review_status(status)
        offset = self._offset(cursor, limit)
        items = self._query(
            lambda: self.journal.list_preference_review_jobs(
                self.workspace_id,
                status=selected_status,
                limit=limit,
                offset=offset,
            )
        )
        page = tuple(self._preference_review_job_view(item) for item in items)
        return QueryPage(page, str(offset + len(page)) if len(page) == limit else None)

    list_preference_review_job_views = list_preference_review_jobs

    def get_preference_review_job_view(self, job_id: str) -> PreferenceReviewJobView | None:
        job = self._query(lambda: self.journal.get_preference_review_job(self.workspace_id, job_id))
        if job is None:
            return None
        evidence = self._query(
            lambda: self.journal.get_preference_evidence_for_job(self.workspace_id, job_id)
        )
        return self._preference_review_job_view(
            job, evidence_id=evidence.evidence_id if evidence is not None else None
        )

    get_preference_review_job = get_preference_review_job_view

    def preference_review_status(self) -> PreferenceReviewStatusView:
        counts = {
            status: self._query(
                lambda status=status: self.journal.count_preference_review_jobs(
                    self.workspace_id,
                    status=status,
                )
            )
            for status in PreferenceReviewJobStatus
        }
        return PreferenceReviewStatusView(
            pending=counts[PreferenceReviewJobStatus.PENDING],
            running=counts[PreferenceReviewJobStatus.RUNNING],
            completed=counts[PreferenceReviewJobStatus.COMPLETED],
            failed=counts[PreferenceReviewJobStatus.FAILED],
            exhausted=counts[PreferenceReviewJobStatus.EXHAUSTED],
            cancelled=counts[PreferenceReviewJobStatus.CANCELLED],
            superseded=counts[PreferenceReviewJobStatus.SUPERSEDED],
        )

    def preference_context_status(self, *, session_id: str | None = None):
        queries = self.preference_queries
        if queries is None:
            raise ApplicationError(
                ApplicationErrorCode.UNAVAILABLE, "Preference queries are unavailable"
            )
        snapshot = None
        selection = None
        persistence = self.persistence
        agent_run_id = getattr(persistence, "current_agent_run_id", None)
        if agent_run_id is None and session_id is not None:
            self._require_session(session_id)
            runs = self._query(
                lambda: self.journal.list_session_agent_runs(self.workspace_id, session_id)
            )
            agent_run_id = runs[-1].agent_run_id if runs else None
        if agent_run_id is not None:
            run = self._query(lambda: self.journal.get_agent_run(self.workspace_id, agent_run_id))
            if run is not None:
                snapshot = run.snapshot
                if snapshot.memory_selection_id is not None:
                    selection = self._query(
                        lambda: self.journal.get_memory_selection(
                            self.workspace_id, snapshot.memory_selection_id
                        )
                    )
        return self._query(
            lambda: queries.context_status(snapshot=snapshot, memory_selection=selection)
        )

    def retry_preference_review_job(self, job_id: str) -> PreferenceReviewJobView:
        worker = self.review_worker
        if worker is None or not hasattr(worker, "retry"):
            raise ApplicationError(
                ApplicationErrorCode.UNAVAILABLE, "Preference Review worker is unavailable"
            )
        updated = self._translate(lambda: worker.retry(job_id))
        try:
            worker.wake()
        except Exception:
            pass
        return PreferenceReviewJobView.from_job(updated)

    async def run_pending_preference_reviews(self, *, limit: int = 100):
        worker = self.review_worker
        if worker is None or not hasattr(worker, "run_pending"):
            raise ApplicationError(
                ApplicationErrorCode.UNAVAILABLE, "Preference Review worker is unavailable"
            )
        try:
            return await worker.run_pending(limit=limit)
        except ApplicationError:
            raise
        except Exception as exc:
            raise self.command_context._translate_exception(exc) from exc

    def get_preference_proposal_view(self, proposal_id: str):
        return self._preference_inbox().get(proposal_id)

    def preview_preference_proposal(self, proposal_id: str, **kwargs):
        return self._preference_inbox().preview(proposal_id, **kwargs)

    def accept_preference_proposal(self, proposal_id: str, **kwargs):
        return self._preference_inbox().accept(proposal_id, **kwargs)

    def accept_preference_proposals(self, proposal_ids, **kwargs):
        return self._preference_inbox().accept_many(proposal_ids, **kwargs)

    def reject_preference_proposal(self, proposal_id: str, **kwargs):
        return self._preference_inbox().reject(proposal_id, **kwargs)

    async def run_preference_review(self, job_id: str):
        worker = self.review_worker
        if worker is None or not hasattr(worker, "run_job"):
            raise ApplicationError(
                ApplicationErrorCode.UNAVAILABLE, "Preference Review worker is unavailable"
            )
        try:
            return await worker.run_job(job_id)
        except ApplicationError:
            raise
        except Exception as exc:
            raise self.command_context._translate_exception(exc) from exc

    def _preference_review_job_view(
        self, job, *, evidence_id: str | None = None
    ) -> PreferenceReviewJobView:
        proposals = self._query(
            lambda: self.journal.list_preference_proposals(
                self.workspace_id, job_id=job.job_id, limit=100
            )
        )
        return PreferenceReviewJobView.from_job(
            job,
            evidence_id=evidence_id,
            proposal_count=len(proposals),
        )

    def list_project_knowledge(self, **kwargs):
        return self.memory.list_knowledge(**kwargs)

    def get_project_knowledge(
        self, knowledge_id: str, *, revision: int | None = None, cursor: str | None = None
    ):
        return self.memory.get_knowledge(knowledge_id, revision=revision, cursor=cursor)

    def list_memory_selections(self, **kwargs):
        return self.memory.list_selections(**kwargs)

    def get_memory_selection(self, selection_id: str):
        return self.memory.get_selection(selection_id)

    def rebuild_memory_index(self, *, page_size: int = 500) -> int:
        return self.memory.rebuild_index(page_size=page_size)

    def disable_project_knowledge(self, command):
        return self.memory.disable_knowledge(command)

    def enable_project_knowledge(self, command):
        return self.memory.enable_knowledge(command)

    def dispute_project_knowledge(self, command):
        return self.memory.mark_disputed(command)

    def delete_project_knowledge(self, command):
        return self.memory.delete_knowledge(command)

    def set_learning_mode(
        self,
        mode,
        *,
        command_id: str | None = None,
        expected_row_version: int | None = None,
    ):
        return self.learning_policy.set_mode(
            mode,
            command_id=command_id,
            expected_row_version=expected_row_version,
        )

    def get_learning_review(self, review_id: str) -> LearningReview | None:
        return self._query(lambda: self.journal.get_learning_review(self.workspace_id, review_id))

    def list_learning_reviews(
        self,
        *,
        status: LearningReviewStatus | str | None = None,
        task_outcome_id: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> QueryPage[LearningReview]:
        selected_status = None
        if status is not None:
            try:
                selected_status = (
                    status
                    if isinstance(status, LearningReviewStatus)
                    else LearningReviewStatus(status)
                )
            except (TypeError, ValueError) as exc:
                raise ApplicationError(
                    ApplicationErrorCode.INVALID, "Review status is invalid"
                ) from exc
        offset = self._offset(cursor, limit)
        items = self._query(
            lambda: self.journal.list_learning_reviews(
                self.workspace_id,
                status=selected_status,
                task_outcome_id=task_outcome_id,
                limit=limit,
                offset=offset,
            )
        )
        page = items
        return QueryPage(page, str(offset + len(page)) if len(page) == limit else None)

    def get_learning_evidence(self, evidence_id: str) -> LearningEvidence | None:
        return self._query(
            lambda: self.journal.get_learning_evidence(self.workspace_id, evidence_id)
        )

    def list_learning_evidence(
        self,
        *,
        review_id: str | None = None,
        task_run_id: str | None = None,
        limit: int = 100,
    ) -> tuple[LearningEvidence, ...]:
        return self._query(
            lambda: self.journal.list_learning_evidence(
                self.workspace_id,
                review_id=review_id,
                task_run_id=task_run_id,
                limit=limit,
            )
        )

    def get_learning_candidate(self, candidate_id: str) -> LearningCandidate | None:
        return self._query(
            lambda: self.journal.get_learning_candidate(self.workspace_id, candidate_id)
        )

    def list_learning_candidates(
        self,
        *,
        status: LearningCandidateStatus | str | None = None,
        fingerprint: str | None = None,
        semantic_key: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> QueryPage[LearningCandidate]:
        selected_status = None
        if status is not None:
            try:
                selected_status = (
                    status
                    if isinstance(status, LearningCandidateStatus)
                    else LearningCandidateStatus(status)
                )
            except (TypeError, ValueError) as exc:
                raise ApplicationError(
                    ApplicationErrorCode.INVALID, "Candidate status is invalid"
                ) from exc
        offset = self._offset(cursor, limit)
        items = self._query(
            lambda: self.journal.list_learning_candidates(
                self.workspace_id,
                status=selected_status,
                fingerprint=fingerprint,
                semantic_key=semantic_key,
                limit=min(500, offset + limit),
            )
        )
        page = items[offset : offset + limit]
        return QueryPage(page, str(offset + len(page)) if offset + len(page) < len(items) else None)

    def request_learning_review(
        self,
        outcome_id: str,
        *,
        expected_latest_version: int | None = None,
        command_id: str | None = None,
    ) -> ApplicationCommandResult[LearningReview]:
        operation = "learning_review_request"
        payload = {
            "outcome_id": outcome_id,
            "expected_latest_version": expected_latest_version,
        }
        command_id, digest, replay = self._prepare(operation, payload, command_id)
        if replay is not None:
            value = self._query(
                lambda: self.journal.get_learning_review(self.workspace_id, replay.result_id or "")
            )
            if value is None:
                raise ApplicationError(
                    ApplicationErrorCode.NEEDS_RECOVERY,
                    "Learning Review command result is missing",
                )
            return ApplicationCommandResult(value, replay)

        def work(txn):
            existing = self._replay_in_txn(txn, command_id, digest)
            if existing is not None:
                value = txn.get_learning_review(self.workspace_id, existing.result_id or "")
                if value is None:
                    raise ApplicationError(
                        ApplicationErrorCode.NEEDS_RECOVERY,
                        "Learning Review command result is missing",
                    )
                return ApplicationCommandResult(value, existing)
            review = self.learning_reviews.request_explicit(
                txn,
                outcome_id=outcome_id,
                expected_latest_version=expected_latest_version,
            )
            task = txn.get_task_run(self.workspace_id, review.task_run_id)
            if task is None:
                raise ApplicationError(
                    ApplicationErrorCode.NEEDS_RECOVERY, "Review TaskRun is missing"
                )
            event = self._event(
                txn,
                event_type="learning.review_requested",
                aggregate_kind="learning_review",
                aggregate_id=review.review_id,
                payload={
                    "review_version": review.review_version,
                    "trigger": review.trigger.value,
                    "status": review.status.value,
                    "supersedes_review_id": review.supersedes_review_id,
                },
            )
            receipt = self._receipt(
                txn,
                command_id=command_id,
                operation=operation,
                digest=digest,
                session_id=task.session_id,
                result_kind="learning_review",
                result_id=review.review_id,
                row_version=review.row_version,
                event_cursor=event.cursor,
            )
            return ApplicationCommandResult(review, receipt)

        return self._translate(lambda: self.journal.transact(work))

    async def run_learning_review(
        self,
        review_id: str,
        *,
        expected_row_version: int | None = None,
    ) -> LearningReviewRunResult:
        return await self.learning_review_runner.run(
            review_id,
            expected_row_version=expected_row_version,
        )

    async def retry_learning_review(
        self,
        review_id: str,
        *,
        expected_row_version: int | None = None,
    ) -> LearningReviewRunResult:
        """Retry one identified Review through the same foreground runner."""

        current = self.get_learning_review(review_id)
        if current is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Learning Review is missing")
        if current.status is not LearningReviewStatus.FAILED:
            raise ApplicationError(
                ApplicationErrorCode.INVALID,
                "only a failed Learning Review can be retried",
            )
        return await self.learning_review_runner.run(
            review_id,
            expected_row_version=expected_row_version,
        )

    def cancel_learning_review(
        self,
        review_id: str,
        *,
        expected_row_version: int | None = None,
    ) -> LearningReviewRunResult:
        return self.learning_review_runner.cancel(
            review_id,
            expected_row_version=expected_row_version,
        )

    def cleanup_orphans(self, *, dry_run: bool = True, expected_digest: str | None = None):
        if not dry_run:
            getattr(self, "maintenance_check", lambda: None)()
        if self.artifacts is None:
            raise ApplicationError(
                ApplicationErrorCode.UNAVAILABLE, "Artifact service is unavailable"
            )
        return ArtifactCleanupService(self.artifacts).run(
            dry_run=dry_run, expected_digest=expected_digest
        )

    def create_checkpoint(
        self,
        session_id: str,
        *,
        command_id: str | None = None,
        task_run_id: str | None = None,
        source_agent_run_id: str | None = None,
        retain_recent_turns: int = 1,
        checkpoint_id: str | None = None,
    ):
        if self.checkpoints is None:
            raise ApplicationError(
                ApplicationErrorCode.UNAVAILABLE, "Context checkpoint service is unavailable"
            )
        operation = "checkpoint_create"
        payload = {
            "session_id": session_id,
            "task_run_id": task_run_id,
            "source_agent_run_id": source_agent_run_id,
            "retain_recent_turns": retain_recent_turns,
            "checkpoint_id": checkpoint_id,
        }
        command_id, digest, replay = self._prepare(operation, payload, command_id)
        if replay is not None:
            value = self._query(
                lambda: self.journal.get_context_checkpoint(
                    self.workspace_id, replay.result_id or ""
                )
            )
            if value is None:
                raise ApplicationError(
                    ApplicationErrorCode.NEEDS_RECOVERY, "checkpoint result is missing"
                )
            return ApplicationCommandResult(value, replay)

        def work(txn):
            existing = self._replay_in_txn(txn, command_id, digest)
            if existing is not None:
                value = txn.get_context_checkpoint(self.workspace_id, existing.result_id or "")
                if value is None:
                    raise ApplicationError(
                        ApplicationErrorCode.NEEDS_RECOVERY, "checkpoint result is missing"
                    )
                return ApplicationCommandResult(value, existing)
            value = self.checkpoints.create(
                session_id,
                task_run_id=task_run_id,
                source_agent_run_id=source_agent_run_id,
                retain_recent_turns=retain_recent_turns,
                checkpoint_id=checkpoint_id,
            )
            event = self._event(
                txn,
                event_type="checkpoint.created",
                aggregate_kind="checkpoint",
                aggregate_id=value.checkpoint_id,
                payload={
                    "session_id": value.session_id,
                    "source_end_position": value.source_end_position,
                },
            )
            receipt = self._receipt(
                txn,
                command_id=command_id,
                operation=operation,
                digest=digest,
                session_id=value.session_id,
                result_kind="checkpoint",
                result_id=value.checkpoint_id,
                event_cursor=event.cursor,
            )
            return ApplicationCommandResult(value, receipt)

        return self._translate(lambda: self.journal.transact(work))

    def submit_turn(
        self,
        session,
        *,
        user_input: str,
        client_message_id: str,
        turn_id: str,
        agent_run_id: str = "",
        tools: tuple = (),
        command_id: str | None = None,
        persistence=None,
    ):
        persistence = persistence or self.persistence
        if persistence is None:
            raise ApplicationError(
                ApplicationErrorCode.UNAVAILABLE, "Session persistence is unavailable"
            )
        operation = "turn_submit"
        payload = {
            "client_message_id": client_message_id,
            "content_digest": sha256_digest(user_input),
        }
        command_id, digest, replay = self._prepare(operation, payload, command_id)
        if replay is not None:
            return ApplicationCommandResult(
                TurnSubmitResult("accepted", replay.result_id),
                replay,
            )

        def work(txn):
            existing = self._replay_in_txn(txn, command_id, digest)
            if existing is not None:
                return ApplicationCommandResult(
                    TurnSubmitResult("accepted", existing.result_id),
                    existing,
                )
            result = persistence.submit_user(
                session,
                user_input,
                client_message_id,
                turn_id=turn_id,
                agent_run_id=agent_run_id,
                tools=tools,
            )
            if result.kind == "conflict":
                raise ApplicationError(
                    ApplicationErrorCode.CONFLICT,
                    "client message conflicts with an existing request",
                )
            if result.kind != "accepted":
                return ApplicationCommandResult(result, None)
            event = self._event(
                txn,
                event_type="turn.submitted",
                aggregate_kind="turn",
                aggregate_id=result.turn_id or turn_id,
                payload={"session_id": session.session_id, "client_message_id": client_message_id},
            )
            receipt = self._receipt(
                txn,
                command_id=command_id,
                operation=operation,
                digest=digest,
                session_id=session.session_id,
                result_kind="turn",
                result_id=result.turn_id or turn_id,
                event_cursor=event.cursor,
            )
            return ApplicationCommandResult(result, receipt)

        try:
            result = self._translate(lambda: self.journal.transact_once(work))
        except ApplicationError:
            self._restore_session_projection(session, persistence)
            raise
        if result.value.kind == "recovery":
            self._restore_session_projection(session, persistence)
            raise ApplicationError(
                ApplicationErrorCode.NEEDS_RECOVERY,
                "Session requires recovery before this Turn",
            )
        return result

    def create_approval(
        self, execution: DurableToolExecution, *, persistence=None, command_id=None
    ):
        return self._permission_commands.create_approval(
            execution, persistence=persistence, command_id=command_id
        )

    def create_grant(
        self,
        *,
        task_run_id: str,
        agent_run_id: str,
        capabilities: tuple[CapabilityName, ...],
        reason: str,
        preview_digest: str,
        expires_at: datetime | None = None,
        grant_id: str | None = None,
        command_id: str | None = None,
        computer_use_enabled: bool = False,
        computer_use_scope: SelectedWindowScope | None = None,
    ) -> ApplicationCommandResult[CapabilityGrant]:
        return self._permission_commands.create_grant(
            task_run_id=task_run_id,
            agent_run_id=agent_run_id,
            capabilities=capabilities,
            reason=reason,
            preview_digest=preview_digest,
            expires_at=expires_at,
            grant_id=grant_id,
            command_id=command_id,
            computer_use_enabled=computer_use_enabled,
            computer_use_scope=computer_use_scope,
        )

    def revoke_grant(
        self,
        grant_id: str,
        *,
        reason: str,
        expected_row_version: int | None = None,
        command_id: str | None = None,
    ) -> ApplicationCommandResult[CapabilityGrant]:
        return self._permission_commands.revoke_grant(
            grant_id,
            reason=reason,
            expected_row_version=expected_row_version,
            command_id=command_id,
        )

    def resolve_approval(
        self,
        execution: DurableToolExecution,
        approval: DurableApproval,
        *,
        approved: bool,
        command_id: str | None = None,
        granted_scope: str | None = None,
        persistence=None,
    ):
        return self._permission_commands.resolve_approval(
            execution,
            approval,
            approved=approved,
            command_id=command_id,
            granted_scope=granted_scope,
            persistence=persistence,
        )

    # Commands ----------------------------------------------------------------

    def create_session(
        self, *, session_id: str | None = None, command_id: str | None = None
    ) -> ApplicationCommandResult[DurableSession]:
        operation = "session_create"
        payload = {"session_id": session_id}
        command_id, digest, replay = self._prepare(operation, payload, command_id)
        if replay is not None:
            value = self._query(
                lambda: self.journal.get_session(self.workspace_id, replay.result_id or "")
            )
            if value is None:
                raise ApplicationError(
                    ApplicationErrorCode.NEEDS_RECOVERY, "command result is missing"
                )
            return ApplicationCommandResult(value, replay)

        def work(txn: SqliteOperationalJournal):
            existing = self._replay_in_txn(txn, command_id, digest)
            if existing is not None:
                value = txn.get_session(self.workspace_id, existing.result_id or "")
                if value is None:
                    raise ApplicationError(
                        ApplicationErrorCode.NEEDS_RECOVERY, "command result is missing"
                    )
                return ApplicationCommandResult(value, existing)
            stamp = _now(self.clock)
            created = DurableSession(
                session_id=session_id or self.id_source.new_id("ses"),
                workspace_id=self.workspace_id,
                created_at=stamp,
                updated_at=stamp,
            )
            value = txn.create_session(created)
            event = self._event(
                txn,
                event_type="session.created",
                aggregate_kind="session",
                aggregate_id=value.session_id,
                payload={"lifecycle": value.lifecycle.value, "health": value.health.value},
            )
            receipt = self._receipt(
                txn,
                command_id=command_id,
                operation=operation,
                digest=digest,
                session_id=value.session_id,
                result_kind="session",
                result_id=value.session_id,
                event_cursor=event.cursor,
            )
            return ApplicationCommandResult(value, receipt)

        return self._translate(lambda: self.journal.transact(work))

    def get_session_metadata(self, session_id):
        return self.journal.session_metadata.get(self.workspace_id, session_id)

    def update_session_metadata(
        self, session_id, *, expected_revision, title=None, pinned=None, command_id=None
    ):
        operation = "session_metadata"
        payload = {
            "session_id": session_id,
            "expected_revision": expected_revision,
            "title": title,
            "pinned": pinned,
        }
        cid, digest, replay = self._prepare(operation, payload, command_id)
        if replay is not None:
            return ApplicationCommandResult(self.get_session_metadata(session_id), replay)

        def work(txn):
            value = txn.session_metadata.update(
                self.workspace_id,
                session_id,
                expected_revision=expected_revision,
                title=title,
                pinned=pinned,
            )
            receipt = self._receipt(
                txn,
                command_id=cid,
                operation=operation,
                digest=digest,
                session_id=session_id,
                result_kind="session",
                result_id=session_id,
                event_cursor=None,
            )
            return ApplicationCommandResult(value, receipt)

        return self._translate(lambda: self.journal.transact(work))

    def unarchive_session(self, session_id, *, command_id=None, expected_updated_at=None):
        operation = "session_unarchive"
        payload = {
            "session_id": session_id,
            "expected_updated_at": expected_updated_at.isoformat() if expected_updated_at else None,
        }
        cid, digest, replay = self._prepare(operation, payload, command_id)
        if replay is not None:
            return ApplicationCommandResult(self._require_session(session_id), replay)

        def work(txn):
            current = self._require_session(session_id)
            if expected_updated_at is not None and current.updated_at != expected_updated_at:
                raise ApplicationError(ApplicationErrorCode.STALE, "Session row is stale")
            if current.lifecycle is not SessionLifecycle.ARCHIVED:
                raise ApplicationError(ApplicationErrorCode.CONFLICT, "Session must be archived")
            value = txn.save_session(
                self.workspace_id,
                current.model_copy(
                    update={"lifecycle": SessionLifecycle.ACTIVE, "updated_at": _now(self.clock)}
                ),
            )
            receipt = self._receipt(
                txn,
                command_id=cid,
                operation=operation,
                digest=digest,
                session_id=session_id,
                result_kind="session",
                result_id=session_id,
                event_cursor=None,
            )
            return ApplicationCommandResult(value, receipt)

        return self._translate(lambda: self.journal.transact(work))

    def archive_session(
        self,
        session_id: str,
        *,
        command_id: str | None = None,
        expected_updated_at: datetime | None = None,
    ) -> ApplicationCommandResult[DurableSession]:
        operation = "session_archive"
        payload = {
            "session_id": session_id,
            "expected_updated_at": expected_updated_at.isoformat() if expected_updated_at else None,
        }
        command_id, digest, replay = self._prepare(operation, payload, command_id)
        if replay is not None:
            value = self._require_session(replay.result_id or "")
            return ApplicationCommandResult(value, replay)

        def work(txn: SqliteOperationalJournal):
            existing = self._replay_in_txn(txn, command_id, digest)
            if existing is not None:
                return ApplicationCommandResult(
                    self._require_session(existing.result_id or ""), existing
                )
            current = txn.get_session(self.workspace_id, session_id)
            if current is None:
                raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Session is missing")
            if expected_updated_at is not None and current.updated_at != expected_updated_at:
                raise ApplicationError(ApplicationErrorCode.STALE, "Session row is stale")
            if current.lifecycle is SessionLifecycle.DELETED:
                raise ApplicationError(
                    ApplicationErrorCode.INVALID, "deleted Session cannot be archived"
                )
            boundary = SessionWorkflowOwnership(txn, self.workspace_id)
            if error := boundary.session_boundary_error(session_id):
                raise ApplicationError(ApplicationErrorCode.INVALID, error)
            if current.current_task_run_id is not None:
                raise ApplicationError(
                    ApplicationErrorCode.INVALID,
                    "Session must close its current TaskRun before archive",
                )
            updated = current.model_copy(
                update={"lifecycle": SessionLifecycle.ARCHIVED, "updated_at": _now(self.clock)}
            )
            value = txn.save_session(self.workspace_id, updated)
            event = self._event(
                txn,
                event_type="session.archived",
                aggregate_kind="session",
                aggregate_id=value.session_id,
                payload={"lifecycle": value.lifecycle.value},
            )
            receipt = self._receipt(
                txn,
                command_id=command_id,
                operation=operation,
                digest=digest,
                session_id=value.session_id,
                result_kind="session",
                result_id=value.session_id,
                event_cursor=event.cursor,
            )
            return ApplicationCommandResult(value, receipt)

        return self._translate(lambda: self.journal.transact(work))

    def fork_session(
        self,
        parent_session_id: str,
        *,
        checkpoint_id: str | None = None,
        cut_position: int | None = None,
        reason: str = "context fork",
        child_session_id: str | None = None,
        command_id: str | None = None,
    ) -> ApplicationCommandResult[DurableSession]:
        operation = "session_fork"
        payload = {
            "parent_session_id": parent_session_id,
            "checkpoint_id": checkpoint_id,
            "cut_position": cut_position,
            "reason": reason,
            "child_session_id": child_session_id,
        }
        command_id, digest, replay = self._prepare(operation, payload, command_id)
        if replay is not None:
            return ApplicationCommandResult(self._require_session(replay.result_id or ""), replay)
        forks = self.forks
        if forks is None:
            raise ApplicationError(
                ApplicationErrorCode.UNAVAILABLE, "Session fork service is unavailable"
            )

        def work(txn: SqliteOperationalJournal):
            existing = self._replay_in_txn(txn, command_id, digest)
            if existing is not None:
                return ApplicationCommandResult(
                    self._require_session(existing.result_id or ""), existing
                )
            value = forks.fork(
                parent_session_id,
                checkpoint_id=checkpoint_id,
                cut_position=cut_position,
                reason=reason,
                child_session_id=child_session_id,
            )
            event = self._event(
                txn,
                event_type="session.forked",
                aggregate_kind="session",
                aggregate_id=value.session_id,
                payload={
                    "parent_session_id": parent_session_id,
                    "cut_position": value.parent_cut_position,
                    "checkpoint_id": value.parent_checkpoint_id,
                },
            )
            receipt = self._receipt(
                txn,
                command_id=command_id,
                operation=operation,
                digest=digest,
                session_id=value.session_id,
                result_kind="session",
                result_id=value.session_id,
                event_cursor=event.cursor,
            )
            return ApplicationCommandResult(value, receipt)

        return self._translate(lambda: self.journal.transact(work))

    def task_new(
        self,
        session_id: str,
        *,
        command_id: str | None = None,
        expected_row_version: int | None = None,
    ) -> ApplicationCommandResult[DurableTaskRun]:
        return self._task_command(
            "task_new",
            {"session_id": session_id, "expected_row_version": expected_row_version},
            command_id,
            lambda cid: self.tasks.new_task(
                session_id, command_id=cid, expected_row_version=expected_row_version
            ),
            event_type="task.created",
        )

    def task_accept(
        self,
        task_run_id: str,
        *,
        command_id: str | None = None,
        expected_row_version: int | None = None,
    ) -> ApplicationCommandResult[DurableTaskRun]:
        return self._task_command(
            "task_accept",
            {"task_run_id": task_run_id, "expected_row_version": expected_row_version},
            command_id,
            lambda cid: self.tasks.accept(
                task_run_id, command_id=cid, expected_row_version=expected_row_version
            ),
            event_type="task.accepted",
        )

    def task_cancel(
        self,
        task_run_id: str,
        *,
        command_id: str | None = None,
        expected_row_version: int | None = None,
        archive_guard: Mapping[str, Any] | Any | None = None,
        archive_session_driving: bool = False,
    ) -> ApplicationCommandResult[DurableTaskRun]:
        if archive_guard is None:
            return self._task_command(
                "task_cancel",
                {"task_run_id": task_run_id, "expected_row_version": expected_row_version},
                command_id,
                lambda cid: self.tasks.cancel(
                    task_run_id, command_id=cid, expected_row_version=expected_row_version
                ),
                event_type="task.cancelled",
            )

        if isinstance(archive_guard, Mapping):
            guard_session_id = str(archive_guard["session_id"])
            raw_updated_at = archive_guard["expected_updated_at"]
            guard_expected_updated_at = (
                raw_updated_at
                if isinstance(raw_updated_at, datetime)
                else datetime.fromisoformat(str(raw_updated_at))
            )
            guard_expected_end_record_id = archive_guard.get("expected_end_record_id")
        else:
            guard_session_id = str(archive_guard.session_id)
            guard_expected_updated_at = archive_guard.expected_updated_at
            guard_expected_end_record_id = archive_guard.expected_end_record_id
        if guard_expected_updated_at.tzinfo is None:
            guard_expected_updated_at = guard_expected_updated_at.replace(tzinfo=UTC)
        else:
            guard_expected_updated_at = guard_expected_updated_at.astimezone(UTC)

        operation = "task_cancel"
        payload = {
            "task_run_id": task_run_id,
            "expected_row_version": expected_row_version,
            "archive_guard": {
                "session_id": guard_session_id,
                "expected_updated_at": guard_expected_updated_at.isoformat(),
                "expected_end_record_id": guard_expected_end_record_id,
            },
        }
        command_id, digest, replay = self._prepare(operation, payload, command_id)
        if replay is not None:
            value = self._require_task(replay.result_id or "")
            return ApplicationCommandResult(value, replay)

        def work(txn: SqliteOperationalJournal):
            existing = self._replay_in_txn(txn, command_id, digest)
            if existing is not None:
                return ApplicationCommandResult(
                    self._require_task(existing.result_id or ""), existing
                )
            session = txn.get_session(self.workspace_id, guard_session_id)
            if session is None or session.lifecycle is SessionLifecycle.DELETED:
                raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Session is missing")
            if session.lifecycle is not SessionLifecycle.ACTIVE:
                raise ApplicationError(
                    ApplicationErrorCode.STALE,
                    "Session is no longer active; refresh and retry",
                    details={"reason": "session_not_active"},
                )
            task = txn.get_task_run(self.workspace_id, task_run_id)
            if task is None:
                raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "TaskRun is missing")
            if task.session_id != guard_session_id or session.current_task_run_id != task_run_id:
                raise ApplicationError(
                    ApplicationErrorCode.STALE,
                    "Session current task changed; refresh and retry",
                    details={"reason": "current_task_changed"},
                )
            if expected_row_version is None:
                raise ApplicationError(
                    ApplicationErrorCode.INVALID, "Archive guard requires a task row version"
                )
            if task.row_version != expected_row_version:
                raise ApplicationError(
                    ApplicationErrorCode.STALE,
                    "TaskRun row version is stale; refresh and retry",
                    details={"reason": "task_row_version_stale"},
                )
            if session.updated_at != guard_expected_updated_at:
                raise ApplicationError(
                    ApplicationErrorCode.STALE,
                    "Session state changed; refresh and retry",
                    details={"reason": "session_updated_at_stale"},
                )
            if session.health is not SessionHealth.OK or task.purpose is not TaskRunPurpose.USER:
                raise ApplicationError(
                    ApplicationErrorCode.STALE, "Session or task no longer allows archive"
                )
            if archive_session_driving or txn.interactions.pending(
                self.workspace_id, guard_session_id
            ):
                raise ApplicationError(
                    ApplicationErrorCode.STALE,
                    "Session activity changed; refresh and retry",
                    details={"reason": "session_busy"},
                )
            ownership = SessionWorkflowOwnership(txn, self.workspace_id)
            if error := ownership.session_boundary_error(guard_session_id):
                raise ApplicationError(ApplicationErrorCode.STALE, error)
            records = txn.load_effective_records(self.workspace_id, guard_session_id)
            actual_end_id = records[-1].record_id if records else None
            if actual_end_id != guard_expected_end_record_id:
                raise ApplicationError(
                    ApplicationErrorCode.STALE,
                    "Session history changed; refresh and retry",
                    details={"reason": "history_changed"},
                )

            result = self.tasks.cancel(
                task_run_id, command_id=command_id, expected_row_version=expected_row_version
            )
            if result.kind == "replay" and result.task is not None:
                return ApplicationCommandResult(result.task, result.receipt)
            if result.task is None:
                raise ApplicationError(
                    ApplicationErrorCode.NEEDS_RECOVERY, "Task command result is missing"
                )
            event = self._event(
                txn,
                event_type="task.cancelled",
                aggregate_kind="task",
                aggregate_id=result.task.task_run_id,
                payload={
                    "status": result.task.status.value,
                    "row_version": result.task.row_version,
                },
            )
            receipt = self._receipt(
                txn,
                command_id=command_id,
                operation=operation,
                digest=digest,
                session_id=result.task.session_id,
                result_kind="task",
                result_id=result.task.task_run_id,
                row_version=result.task.row_version,
                event_cursor=event.cursor,
            )
            post_session = txn.get_session(self.workspace_id, guard_session_id)
            post_records = txn.load_effective_records(self.workspace_id, guard_session_id)
            archive_precondition = (
                {
                    "session_id": post_session.session_id,
                    # Match the version spelling in the JSON session projection.
                    "updated_at": post_session.model_dump(mode="json", include={"updated_at"})[
                        "updated_at"
                    ],
                    "end_record_id": post_records[-1].record_id if post_records else None,
                }
                if post_session is not None
                else None
            )
            return ApplicationCommandResult(
                result.task,
                receipt,
                meta={"archive_precondition": archive_precondition}
                if archive_precondition is not None
                else None,
            )

        return self._translate(lambda: self.journal.transact(work))

    def task_resume(
        self,
        task_run_id: str,
        *,
        command_id: str | None = None,
        expected_row_version: int | None = None,
    ) -> ApplicationCommandResult[DurableTaskRun]:
        return self._task_command(
            "task_resume",
            {"task_run_id": task_run_id, "expected_row_version": expected_row_version},
            command_id,
            lambda cid: self.tasks.resume(
                task_run_id, command_id=cid, expected_row_version=expected_row_version
            ),
            event_type="task.resumed",
        )

    def task_abandon(
        self,
        task_run_id: str,
        *,
        command_id: str | None = None,
        expected_row_version: int | None = None,
    ) -> ApplicationCommandResult[DurableTaskRun]:
        return self._task_command(
            "task_abandon",
            {"task_run_id": task_run_id, "expected_row_version": expected_row_version},
            command_id,
            lambda cid: self.tasks.abandon(
                task_run_id, command_id=cid, expected_row_version=expected_row_version
            ),
            event_type="task.abandoned",
        )

    def pin_artifact(
        self,
        artifact_id: str,
        *,
        command_id: str | None = None,
        expected_row_version: int | None = None,
    ) -> ApplicationCommandResult[ArtifactMetadata]:
        return self._artifact_retention(
            artifact_id,
            retention="pinned",
            command_id=command_id,
            expected_row_version=expected_row_version,
        )

    def release_artifact(
        self,
        artifact_id: str,
        *,
        command_id: str | None = None,
        expected_row_version: int | None = None,
    ) -> ApplicationCommandResult[ArtifactMetadata]:
        return self._artifact_retention(
            artifact_id,
            retention="standard",
            command_id=command_id,
            expected_row_version=expected_row_version,
        )

    def resolve_recovery(
        self,
        report: RecoveryReport,
        *,
        command_id: str | None = None,
        resolution: RecoveryResolution,
        item_id: str | None = None,
        log=None,
        writer=None,
        close_all: bool = False,
    ) -> ApplicationCommandResult[RecoveryReport]:
        return self._recovery_commands.resolve(
            report,
            command_id=command_id,
            resolution=resolution,
            item_id=item_id,
            log=log,
            writer=writer,
            close_all=close_all,
        )

    def resolve_recovery_by_id(
        self,
        report_id: str,
        *,
        command_id: str | None = None,
        resolution: RecoveryResolution,
        item_id: str | None = None,
    ) -> ApplicationCommandResult[RecoveryReport]:
        return self._recovery_commands.resolve_by_id(
            report_id,
            command_id=command_id,
            resolution=resolution,
            item_id=item_id,
        )

    # Internal composition helpers -------------------------------------------

    def _task_command(self, operation, payload, command_id, call, *, event_type):
        command_id, digest, replay = self._prepare(operation, payload, command_id)
        if replay is not None:
            value = self._require_task(replay.result_id or "")
            return ApplicationCommandResult(value, replay)

        def work(txn: SqliteOperationalJournal):
            existing = self._replay_in_txn(txn, command_id, digest)
            if existing is not None:
                return ApplicationCommandResult(
                    self._require_task(existing.result_id or ""), existing
                )
            result = call(command_id)
            if result.kind == "replay" and result.task is not None:
                return ApplicationCommandResult(result.task, result.receipt)
            if result.task is None:
                raise ApplicationError(
                    ApplicationErrorCode.NEEDS_RECOVERY, "Task command result is missing"
                )
            event = self._event(
                txn,
                event_type=event_type,
                aggregate_kind="task",
                aggregate_id=result.task.task_run_id,
                payload={
                    "status": result.task.status.value,
                    "row_version": result.task.row_version,
                },
            )
            if operation == "task_accept" and result.outcome is not None:
                decision = self.learning_reviews.ensure_for_accepted_outcome(txn, result.outcome)
                if decision.review is not None:
                    self._event(
                        txn,
                        event_type="learning.review_requested",
                        aggregate_kind="learning_review",
                        aggregate_id=decision.review.review_id,
                        payload={
                            "review_version": decision.review.review_version,
                            "trigger": decision.review.trigger.value,
                            "status": decision.review.status.value,
                            "supersedes_review_id": decision.review.supersedes_review_id,
                        },
                    )
                elif decision.reason is not None:
                    self._event(
                        txn,
                        event_type="learning.review_not_requested",
                        aggregate_kind="task_outcome",
                        aggregate_id=result.outcome.outcome_id,
                        payload={"reason": decision.reason},
                    )
            receipt = self._receipt(
                txn,
                command_id=command_id,
                operation=operation,
                digest=digest,
                session_id=result.task.session_id,
                result_kind="task",
                result_id=result.task.task_run_id,
                row_version=result.task.row_version,
                event_cursor=event.cursor,
            )
            return ApplicationCommandResult(result.task, receipt)

        result = self._translate(lambda: self.journal.transact(work))
        if operation == "task_accept" and self.review_worker is not None:
            try:
                self.review_worker.wake()
            except Exception:
                pass
        return result

    def _artifact_retention(self, artifact_id, *, retention, command_id, expected_row_version):
        if self.artifacts is None:
            raise ApplicationError(
                ApplicationErrorCode.UNAVAILABLE, "Artifact service is unavailable"
            )
        operation = "artifact_pin" if retention == "pinned" else "artifact_release"
        payload = {
            "artifact_id": artifact_id,
            "expected_row_version": expected_row_version,
        }
        command_id, digest, replay = self._prepare(operation, payload, command_id)
        if replay is not None:
            value = self.artifacts.get(replay.result_id or "")
            if value is None:
                raise ApplicationError(
                    ApplicationErrorCode.NEEDS_RECOVERY, "Artifact result is missing"
                )
            return ApplicationCommandResult(value, replay)

        def work(txn: SqliteOperationalJournal):
            existing = self._replay_in_txn(txn, command_id, digest)
            if existing is not None:
                value = self.artifacts.get(existing.result_id or "")
                if value is None:
                    raise ApplicationError(
                        ApplicationErrorCode.NEEDS_RECOVERY, "Artifact result is missing"
                    )
                return ApplicationCommandResult(value, existing)
            current = txn.get_artifact(self.workspace_id, artifact_id)
            if current is None:
                raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Artifact is missing")
            if expected_row_version is not None and current.row_version != expected_row_version:
                raise ApplicationError(ApplicationErrorCode.STALE, "Artifact row is stale")
            updated = (
                self.artifacts.pin(artifact_id)
                if retention == "pinned"
                else self.artifacts.unpin(artifact_id)
            )
            event = self._event(
                txn,
                event_type="artifact.pinned" if retention == "pinned" else "artifact.released",
                aggregate_kind="artifact",
                aggregate_id=updated.artifact_id,
                payload={"retention": updated.retention.value, "row_version": updated.row_version},
            )
            receipt = self._receipt(
                txn,
                command_id=command_id,
                operation=operation,
                digest=digest,
                session_id=updated.session_id,
                result_kind="artifact",
                result_id=updated.artifact_id,
                row_version=updated.row_version,
                event_cursor=event.cursor,
            )
            return ApplicationCommandResult(updated, receipt)

        return self._translate(lambda: self.journal.transact(work))

    def _prepare(self, operation, payload, command_id):
        return self.command_context._prepare(operation, payload, command_id)

    def _replay_in_txn(self, txn, command_id, digest):
        return self.command_context._replay_in_txn(txn, command_id, digest)

    def _receipt(
        self,
        txn,
        *,
        command_id,
        operation,
        digest,
        session_id,
        result_kind,
        result_id,
        event_cursor,
        row_version=None,
    ):
        return self.command_context._receipt(
            txn,
            command_id=command_id,
            operation=operation,
            digest=digest,
            session_id=session_id,
            result_kind=result_kind,
            result_id=result_id,
            event_cursor=event_cursor,
            row_version=row_version,
        )

    def _event(self, txn, *, event_type, aggregate_kind, aggregate_id, payload):
        return self.command_context._event(
            txn,
            event_type=event_type,
            aggregate_kind=aggregate_kind,
            aggregate_id=aggregate_id,
            payload=payload,
        )

    def _require_session(self, session_id: str) -> DurableSession:
        value = self._query(lambda: self.journal.get_session(self.workspace_id, session_id))
        if value is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Session is missing")
        if value.workspace_id != self.workspace_id:
            raise ApplicationError(
                ApplicationErrorCode.CROSS_WORKSPACE, "Session is outside the workspace"
            )
        return value

    def _require_task(self, task_run_id: str) -> DurableTaskRun:
        value = self._query(lambda: self.journal.get_task_run(self.workspace_id, task_run_id))
        if value is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "TaskRun is missing")
        return value

    @staticmethod
    def _offset(cursor: str | None, limit: int) -> int:
        if limit < 1 or limit > 100:
            raise ApplicationError(ApplicationErrorCode.INVALID, "query page size is invalid")
        if cursor is None:
            return 0
        try:
            value = int(cursor)
        except ValueError as exc:
            raise ApplicationError(ApplicationErrorCode.INVALID, "query cursor is invalid") from exc
        if value < 0:
            raise ApplicationError(ApplicationErrorCode.INVALID, "query cursor is invalid")
        return value

    def _preference_inbox(self) -> PreferenceInbox:
        if self.preference_inbox is None:
            raise ApplicationError(
                ApplicationErrorCode.UNAVAILABLE, "Preference Inbox is unavailable"
            )
        return self.preference_inbox

    @staticmethod
    def _preference_review_status(
        status: PreferenceReviewJobStatus | str | None,
    ) -> PreferenceReviewJobStatus | None:
        if status is None:
            return None
        try:
            return (
                status
                if isinstance(status, PreferenceReviewJobStatus)
                else PreferenceReviewJobStatus(status)
            )
        except (TypeError, ValueError) as exc:
            raise ApplicationError(
                ApplicationErrorCode.INVALID, "Review job status is invalid"
            ) from exc

    def _translate(self, call):
        return self.command_context._translate(call)

    def _query(self, call):
        return self.command_context._query(call)

    def _restore_session_projection(self, session, persistence) -> None:
        try:
            persistence.synchronize_projection(session)
        except Exception:
            return

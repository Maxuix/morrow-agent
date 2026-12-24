"""Read-only diagnosis of the SQLite and managed Artifact halves."""

from __future__ import annotations

import os
import stat
from collections import Counter
from pathlib import Path

from morrow.adapters.computer_use.images import prepare_capture
from morrow.adapters.state.artifacts import FilesystemArtifactStore
from morrow.adapters.state.definition_yaml import (
    AgentDefinitionYamlStore,
    WorkflowDefinitionYamlStore,
)
from morrow.adapters.state.extension_yaml import ExtensionYamlError
from morrow.adapters.state.journal import SqliteOperationalJournal
from morrow.adapters.state.operational import OperationalStore
from morrow.adapters.state.preference_yaml import PreferenceYamlStore
from morrow.adapters.state.preference_yaml_types import PreferenceYamlLoadStatus
from morrow.adapters.state.preset_preference_yaml import AgentPresetPreferenceYamlStore
from morrow.adapters.state.schema_reconcile import index_drift
from morrow.application.agent_definitions.integrity import verify_definition_rows
from morrow.application.computer_visuals import validate_visual_source
from morrow.application.learning.learning_doctor import inspect_learning
from morrow.application.learning.memory_doctor import inspect_memory
from morrow.application.preferences.backup import verify_preference_references
from morrow.application.preferences.run_projection import render_frozen_run_preferences
from morrow.application.preferences.writer import PreferenceWriter
from morrow.application.skills.doctor import inspect_skills
from morrow.application.workflows.integrity import (
    diagnose_workflow_rows,
    inspect_workflow_controls,
)
from morrow.core.artifacts import (
    ARTIFACT_FILE_SUFFIX,
    ARTIFACT_TEMP_SUFFIX,
    ArtifactError,
    ArtifactIntegrityError,
    ArtifactState,
)
from morrow.core.computer_use import TransientCapture
from morrow.core.doctor import DoctorHealth, DoctorIssue, DoctorReport, DoctorSeverity
from morrow.core.domain import (
    WORKSPACE_ID_PREFIX,
    SessionLifecycle,
    canonical_json_bytes,
    sha256_digest,
    validate_prefixed_id,
)
from morrow.core.execution import ToolExecutionState
from morrow.core.models import ToolVisualRef
from morrow.core.permissions import capability_grant_digest
from morrow.core.preference_models import PreferenceScope, PreferenceStatus
from morrow.core.preference_persistence_models import (
    PreferenceProposalStatus,
    PreferenceReviewJobStatus,
    PreferenceWriteBatchStatus,
)
from morrow.core.store import DIRECTORY_MODE, FILE_MODE, StorageError, StoreHealth, StoreOpenMode
from morrow.runtime.conversation import ConversationSnapshot
from morrow.runtime.durable_log import conversation_record_from_durable


class OperationalDoctor:
    """Inspect without mutating the store, YAML, credentials, or Artifact metadata."""

    def __init__(self, store: OperationalStore, *, data_root: Path | None = None) -> None:
        self.store = store
        self.data_root = data_root or store.layout.data_root

    def inspect(self, workspace_id: str) -> DoctorReport:
        workspace_id = validate_prefixed_id(workspace_id, WORKSPACE_ID_PREFIX)
        issues: list[DoctorIssue] = []
        counts: Counter[str] = Counter()
        checks = ["store_header", "sqlite_integrity", "foreign_keys"]
        try:
            classification = self.store.classify()
        except StorageError as exc:
            return self._report(
                workspace_id,
                DoctorHealth.NEEDS_REPAIR,
                None,
                checks,
                counts,
                [
                    self._issue(
                        f"store_{exc.code.value}",
                        DoctorSeverity.ERROR,
                        "operational store is unavailable",
                    )
                ],
            )
        if not classification.present:
            return self._report(
                workspace_id,
                DoctorHealth.NEEDS_REPAIR,
                None,
                checks,
                counts,
                [
                    self._issue(
                        "store_missing", DoctorSeverity.ERROR, "operational store is missing"
                    )
                ],
            )
        if classification.health is StoreHealth.FUTURE_SCHEMA:
            return self._report(
                workspace_id,
                DoctorHealth.FUTURE_SCHEMA,
                classification.schema_version,
                checks,
                counts,
                [
                    self._issue(
                        "future_schema",
                        DoctorSeverity.ERROR,
                        "operational schema is newer than this client; restore a "
                        "a backup created by this Morrow version or a matching data root",
                    )
                ],
            )
        if classification.health is StoreHealth.UNSUPPORTED_SCHEMA:
            return self._report(
                workspace_id,
                DoctorHealth.NEEDS_REPAIR,
                classification.schema_version,
                checks,
                counts,
                [
                    self._issue(
                        "unsupported_schema",
                        DoctorSeverity.ERROR,
                        "Unsupported operational schema. Use a new data root or a matching backup.",
                    )
                ],
            )

        handle = None
        try:
            handle = self.store.open(StoreOpenMode.DIAGNOSE)
            journal = SqliteOperationalJournal(handle)
            integrity, foreign_keys = handle.run_read(self._sqlite_checks)
            checks.append("turn_receipts")
            missing = handle.run_read(
                lambda db: db.execute(
                    "SELECT count(*) FROM turns t JOIN sessions s USING(session_id) "
                    "LEFT JOIN command_receipts c ON c.receipt_kind='turn_submit' "
                    "AND c.receipt_key=t.session_id || ':' || t.client_message_id "
                    "AND c.workspace_id=s.workspace_id AND c.session_id=t.session_id "
                    "AND c.client_message_id=t.client_message_id "
                    "AND json_extract(c.payload_json,'$.turn_id')=t.turn_id "
                    "WHERE s.workspace_id=? AND c.receipt_key IS NULL",
                    (workspace_id,),
                )[0][0]
            )
            if missing:
                issues.append(
                    self._issue(
                        "turn_receipt_missing",
                        DoctorSeverity.ERROR,
                        "Committed turns lack matching submission receipts",
                        count=missing,
                    )
                )
            checks.append("index_definition")
            for name in handle.run_read(index_drift):
                issues.append(
                    self._issue(
                        "index_definition",
                        DoctorSeverity.ERROR,
                        f"Missing or incompatible operational index {name}",
                    )
                )
            if integrity != "ok":
                issues.append(
                    self._issue(
                        "sqlite_integrity", DoctorSeverity.ERROR, "SQLite integrity check failed"
                    )
                )
            if foreign_keys:
                issues.append(
                    self._issue(
                        "foreign_key_violation",
                        DoctorSeverity.ERROR,
                        "SQLite foreign-key check found inconsistent rows",
                        count=len(foreign_keys),
                    )
                )
            # SQL audits can still report individual Workflow corruptions when
            # a typed journal read of the same store cannot decode a record.
            checks.append("workflow_controls")
            invalid_controls = handle.run_read(inspect_workflow_controls)
            issues.extend(
                self._issue(
                    f"{table}_invalid",
                    DoctorSeverity.ERROR,
                    f"Invalid Workflow control records in {table}",
                    count=count,
                )
                for table, count in invalid_controls.items()
            )
            checks.append("workflow_contracts")
            workflow_ok, workflow_diagnostics = handle.run_read(diagnose_workflow_rows)
            if not workflow_ok:
                issues.append(
                    self._issue(
                        "workflow_integrity",
                        DoctorSeverity.ERROR,
                        workflow_diagnostics[0].summary
                        if workflow_diagnostics
                        else "Workflow integrity failed",
                    )
                )
                issues.extend(
                    self._issue(item.code, DoctorSeverity.ERROR, item.summary, count=item.count)
                    for item in workflow_diagnostics
                    if item.code != "workflow_integrity"
                )
            checks.extend(
                (
                    "conversation_history",
                    "tasks_and_executions",
                    "checkpoints_and_forks",
                    "grants_and_permission_snapshots",
                )
            )
            self._inspect_domains(journal, workspace_id, counts, issues)
            checks.extend(("preference_yaml", "preference_run_projections"))
            self._inspect_preferences(journal, workspace_id, counts, issues)
            checks.append("preset_preferences")
            self._inspect_preset_preferences(workspace_id, counts, issues)
            checks.append("preference_links_and_lifecycle")
            self._inspect_preference_records(journal, workspace_id, counts, issues)
            preference_ok, preference_codes = handle.run_read(self._preference_checks)
            if not preference_ok:
                issues.extend(
                    self._issue(
                        code,
                        DoctorSeverity.ERROR,
                        "Preference integrity check failed",
                    )
                    for code in preference_codes
                )
            self._inspect_permissions(journal, workspace_id, counts, issues)
            checks.extend(
                ("skill_catalog_and_bindings", "skill_run_evidence", "skill_package_drift")
            )
            try:
                inspect_skills(
                    journal,
                    self.data_root,
                    workspace_id,
                    counts,
                    issues,
                    issue_factory=self._issue,
                )
            except StorageError:
                raise
            except Exception:
                issues.append(
                    self._issue(
                        "skill_integrity",
                        DoctorSeverity.ERROR,
                        "Skill integrity checks could not read the bounded evidence",
                    )
                )
            checks.append("mcp_snapshots_and_reviews")
            self._inspect_mcp(journal, workspace_id, counts, issues)
            checks.append("agent_run_observations")
            self._inspect_agent_run_observations(journal, workspace_id, counts, issues)
            checks.append("agent_definitions")
            definitions_ok, codes = handle.run_read(verify_definition_rows)
            if not definitions_ok:
                issues.extend(
                    self._issue(
                        code,
                        DoctorSeverity.ERROR,
                        "Published Agent definition integrity failed",
                    )
                    for code in codes
                )
            try:
                AgentDefinitionYamlStore(self.data_root).load(workspace_id)
            except (ValueError, OSError, ExtensionYamlError):
                issues.append(
                    self._issue(
                        "agent_definition_source_invalid",
                        DoctorSeverity.WARNING,
                        "Desired Agent source is invalid; published versions remain usable",
                    )
                )
            try:
                desired = WorkflowDefinitionYamlStore(self.data_root).load(workspace_id)
                for source in desired.definitions:
                    head = journal.workflows.get_head(workspace_id, source.workflow_definition_id)
                    if head is not None and head.source_hash != source.content_hash:
                        issues.append(
                            self._issue(
                                "workflow_desired_ahead",
                                DoctorSeverity.WARNING,
                                "Desired Workflow source differs from its published revision",
                            )
                        )
            except (ValueError, OSError, ExtensionYamlError):
                issues.append(
                    self._issue(
                        "workflow_definition_source_invalid",
                        DoctorSeverity.WARNING,
                        "Desired Workflow source is invalid; published revisions remain usable",
                    )
                )
            checks.extend(("learning_reviews_and_candidates", "learning_promotions"))
            inspect_learning(
                journal,
                workspace_id,
                counts,
                issues,
                issue_factory=self._issue,
            )
            checks.extend(
                ("memory_selections_and_terms", "artifacts_and_references", "application_events")
            )
            inspect_memory(
                journal,
                workspace_id,
                counts,
                issues,
                issue_factory=self._issue,
            )
            from morrow.application.workspace_change_doctor import inspect_workspace_changes

            inspect_workspace_changes(
                journal, workspace_id, counts, issues, issue_factory=self._issue
            )
            checks.append("workspace_changes_and_restores")
            self._inspect_artifacts(journal, workspace_id, counts, issues)
            self._inspect_events(journal, workspace_id, counts, issues)
        except StorageError as exc:
            issues.append(
                self._issue(
                    f"diagnostic_{exc.code.value}",
                    DoctorSeverity.ERROR,
                    "operational diagnosis could not read the store",
                )
            )
        finally:
            if handle is not None:
                handle.close()

        if classification.health is StoreHealth.READ_ONLY:
            health = DoctorHealth.READ_ONLY
        elif any(issue.severity is DoctorSeverity.ERROR for issue in issues):
            health = DoctorHealth.NEEDS_REPAIR
        elif any(
            issue.code
            in {"open_turn", "interrupted_execution", "artifact_staging", "open_model_request"}
            or issue.code in {"learning_review_lease_expired", "learning_promotion_recovery"}
            for issue in issues
        ):
            health = DoctorHealth.NEEDS_RECOVERY
        else:
            health = DoctorHealth.OK
        return self._report(
            workspace_id,
            health,
            classification.schema_version,
            checks,
            counts,
            issues,
        )

    @staticmethod
    def _sqlite_checks(executor):
        integrity_rows = executor.execute("PRAGMA integrity_check")
        foreign_rows = executor.execute("PRAGMA foreign_key_check")
        integrity = str(integrity_rows[0][0]) if integrity_rows else "missing"
        return integrity, foreign_rows

    @staticmethod
    def _preference_checks(executor):
        class Cursor:
            def __init__(self, rows):
                self.rows = rows

            def fetchall(self):
                return self.rows

            def fetchone(self):
                return self.rows[0] if self.rows else None

        class Connection:
            def execute(self, sql, parameters=()):
                return Cursor(executor.execute(sql, parameters))

        return verify_preference_references(Connection())

    def _inspect_domains(self, journal, workspace_id, counts, issues) -> None:
        sessions = journal.list_sessions(workspace_id)
        counts["sessions"] = len(sessions)
        for session in sessions:
            if session.health.value != "ok":
                issues.append(
                    self._issue(
                        "session_health",
                        DoctorSeverity.WARNING,
                        f"Session health is {session.health.value}",
                    )
                )
            try:
                records = journal.load_effective_records(workspace_id, session.session_id)
                counts["conversation_records"] += len(records)
                if len(records) != session.conversation_position:
                    issues.append(
                        self._issue(
                            "conversation_position",
                            DoctorSeverity.ERROR,
                            "conversation position does not match durable records",
                        )
                    )
                snapshot = ConversationSnapshot(
                    records=tuple(conversation_record_from_durable(record) for record in records)
                )
                turns = snapshot.public_turns(require_closed=False)
                if turns and not turns[-1].is_closed:
                    issues.append(
                        self._issue("open_turn", DoctorSeverity.WARNING, "Session has an open Turn")
                    )
            except StorageError:
                raise
            except Exception:
                issues.append(
                    self._issue(
                        "conversation_history",
                        DoctorSeverity.ERROR,
                        "conversation history is not a valid message grammar",
                    )
                )
            tasks = journal.list_task_runs(workspace_id, session.session_id)
            counts["task_runs"] += len(tasks)
            current_task = next(
                (task for task in tasks if task.task_run_id == session.current_task_run_id),
                None,
            )
            if session.current_task_run_id is not None and current_task is None:
                issues.append(
                    self._issue(
                        "task_pointer",
                        DoctorSeverity.ERROR,
                        "Session points at a missing TaskRun",
                    )
                )
            elif (
                session.lifecycle is SessionLifecycle.ARCHIVED
                and current_task is not None
                and not current_task.status.is_terminal
            ):
                issues.append(
                    self._issue(
                        "archived_active_task",
                        DoctorSeverity.ERROR,
                        "archived Session points at an active TaskRun",
                    )
                )
            for task in tasks:
                transitions = journal.list_task_transitions(workspace_id, task.task_run_id)
                counts["task_transitions"] += len(transitions)
                if task.status.is_terminal and session.current_task_run_id == task.task_run_id:
                    issues.append(
                        self._issue(
                            "task_pointer",
                            DoctorSeverity.ERROR,
                            "Session points at a terminal TaskRun",
                        )
                    )
                for execution in journal.list_task_executions(workspace_id, task.task_run_id):
                    counts["tool_executions"] += 1
                    if execution.state is not ToolExecutionState.CLOSED:
                        issues.append(
                            self._issue(
                                "interrupted_execution",
                                DoctorSeverity.WARNING,
                                "ToolExecution requires recovery classification",
                            )
                        )
            for checkpoint in journal.list_context_checkpoints(workspace_id, session.session_id):
                counts["checkpoints"] += 1
                if checkpoint.codec == "pi_compaction":
                    from morrow.application.compaction_evidence import validate_saved_evidence
                    from morrow.application.compaction_persistence import (
                        entry_from_compaction_checkpoint,
                    )

                    try:
                        entry = entry_from_compaction_checkpoint(checkpoint)
                        if hasattr(entry, "evidence"):
                            validate_saved_evidence(entry.evidence, journal, workspace_id)
                    except (ValueError, StorageError):
                        issues.append(
                            self._issue(
                                "compaction_evidence_invalid",
                                DoctorSeverity.ERROR,
                                "compaction checkpoint/evidence is inconsistent",
                            )
                        )
                if checkpoint.session_id != session.session_id:
                    issues.append(
                        self._issue(
                            "checkpoint_scope",
                            DoctorSeverity.ERROR,
                            "checkpoint is outside its Session",
                        )
                    )

    def _inspect_preferences(self, journal, workspace_id, counts, issues) -> None:
        store = PreferenceYamlStore(self.data_root, create=False)
        loads = (
            (PreferenceScope.GLOBAL, store.load_global()),
            (PreferenceScope.WORKSPACE, store.load_workspace(workspace_id)),
        )
        for scope, load in loads:
            label = f"preference_{scope.value}"
            counts[f"{label}_revision"] = load.revision
            if load.status is not PreferenceYamlLoadStatus.OK or load.value is None:
                issues.append(
                    self._issue(
                        f"{label}_{load.status.value}",
                        DoctorSeverity.ERROR,
                        f"{scope.value} Preference YAML is unavailable",
                    )
                )
                continue
            document = PreferenceWriter._document_from_value(scope, load.value)
            for status in PreferenceStatus:
                counts[f"{label}_{status.value}"] = sum(
                    entry.status is status for entry in document.entries
                )

        for session in journal.list_sessions(workspace_id):
            for run in journal.list_session_agent_runs(workspace_id, session.session_id):
                snapshot = run.snapshot
                frozen = snapshot.provider_runtime
                if frozen is not None and frozen.generation_digest is not None:
                    counts["agent_run_generation_evidence"] += 1
                    if frozen.generation_digest != sha256_digest(
                        canonical_json_bytes(frozen.generation.model_dump(mode="json"))
                    ):
                        issues.append(
                            self._issue(
                                "agent_run_generation_digest",
                                DoctorSeverity.ERROR,
                                "AgentRun frozen generation evidence is inconsistent",
                            )
                        )
                if snapshot.preference_projection_digest is None:
                    continue
                counts["preference_run_projections"] += 1
                counts["preference_injected"] += len(snapshot.frozen_preferences)
                counts["preference_omitted"] += snapshot.preference_omitted_count
                block = render_frozen_run_preferences(snapshot.frozen_preferences)
                if sha256_digest(block) != snapshot.preference_projection_digest:
                    issues.append(
                        self._issue(
                            "preference_projection_digest",
                            DoctorSeverity.ERROR,
                            "AgentRun frozen Preference projection digest is invalid",
                        )
                    )

    def _inspect_preset_preferences(self, workspace_id, counts, issues) -> None:
        try:
            document = AgentPresetPreferenceYamlStore(self.data_root).load(workspace_id)
        except (ValueError, OSError, ExtensionYamlError):
            issues.append(
                self._issue(
                    "preset_preferences_invalid",
                    DoctorSeverity.ERROR,
                    "Agent preset preference YAML is invalid",
                )
            )
            return
        counts["preset_preference_revision"] = document.revision
        counts["preset_preferences"] = len(document.presets)

    def _inspect_preference_records(self, journal, workspace_id, counts, issues) -> None:
        jobs = journal.list_preference_review_jobs(workspace_id, limit=500)
        evidence = journal.list_preference_evidence(workspace_id, limit=500)
        proposals = journal.list_preference_proposals(workspace_id, limit=500)
        batches = journal.list_preference_write_batches(workspace_id, limit=500)
        counts["preference_review_jobs"] = len(jobs)
        counts["preference_evidence"] = len(evidence)
        counts["preference_proposals"] = len(proposals)
        counts["preference_write_batches"] = len(batches)

        evidence_by_job = {item.job_id: item for item in evidence}
        for job in jobs:
            linked = evidence_by_job.get(job.job_id)
            if linked is None or linked.turn_id != job.turn_id:
                issues.append(
                    self._issue(
                        "preference_job_evidence",
                        DoctorSeverity.ERROR,
                        "Preference Review job lacks its current-user Evidence",
                    )
                )
            if job.status is PreferenceReviewJobStatus.RUNNING:
                counts["preference_review_jobs_running"] += 1
            if job.status in {
                PreferenceReviewJobStatus.FAILED,
                PreferenceReviewJobStatus.EXHAUSTED,
            }:
                counts["preference_review_jobs_failed"] += 1

        for proposal in proposals:
            linked_job = journal.get_preference_review_job(workspace_id, proposal.job_id)
            linked_evidence = journal.get_preference_evidence(workspace_id, proposal.evidence_id)
            if (
                linked_job is None
                or linked_evidence is None
                or linked_evidence.job_id != proposal.job_id
            ):
                issues.append(
                    self._issue(
                        "preference_proposal_links",
                        DoctorSeverity.ERROR,
                        "Preference proposal links are inconsistent",
                    )
                )
            if proposal.status is PreferenceProposalStatus.PROPOSED:
                counts["preference_proposals_open"] += 1

        for batch in batches:
            for proposal_id in batch.proposal_ids:
                proposal = journal.get_preference_proposal(workspace_id, proposal_id)
                if proposal is None or proposal.operation.scope is not batch.scope:
                    issues.append(
                        self._issue(
                            "preference_batch_proposal_links",
                            DoctorSeverity.ERROR,
                            "Preference write batch proposal links are inconsistent",
                        )
                    )
            if batch.status in {
                PreferenceWriteBatchStatus.PREPARED,
                PreferenceWriteBatchStatus.YAML_APPLIED,
                PreferenceWriteBatchStatus.NEEDS_RESOLUTION,
            }:
                counts["preference_write_batches_recovery"] += 1

    def _inspect_artifacts(self, journal, workspace_id, counts, issues) -> None:
        metadata = journal.list_artifacts(workspace_id)
        counts["artifacts"] = len(metadata)
        references = journal.list_artifact_references(workspace_id)
        counts["artifact_references"] = len(references)
        for artifact_id, _owner_kind, _owner_id, _role in references:
            if journal.get_artifact(workspace_id, artifact_id) is None:
                issues.append(
                    self._issue(
                        "artifact_reference",
                        DoctorSeverity.ERROR,
                        "Artifact reference points to missing metadata",
                    )
                )
        filesystem = FilesystemArtifactStore(self.store.layout)
        self._inspect_tool_visuals(journal, filesystem, workspace_id, counts, issues)
        for item in metadata:
            if item.state is ArtifactState.STAGING:
                issues.append(
                    self._issue(
                        "artifact_staging", DoctorSeverity.WARNING, "Artifact remains in staging"
                    )
                )
        unsafe_layout = self._unsafe_artifact_layout_count(filesystem)
        if unsafe_layout:
            counts["orphan_candidates"] = unsafe_layout
            counts["artifact_managed_unreferenced"] = 0
            counts["artifact_unmanaged_removable"] = 0
            counts["artifact_unsafe_refused"] = unsafe_layout
            issues.append(
                self._issue(
                    "artifact_unsafe_refused",
                    DoctorSeverity.ERROR,
                    "unsafe Artifact layout was refused before candidate inspection",
                    count=unsafe_layout,
                )
            )
            return
        for item in metadata:
            if item.state is not ArtifactState.AVAILABLE:
                continue
            try:
                filesystem.verify(item)
            except ArtifactIntegrityError as exc:
                code = (
                    "artifact_missing" if exc.code.value.endswith("missing") else "artifact_corrupt"
                )
                issues.append(
                    self._issue(code, DoctorSeverity.ERROR, "Artifact bytes do not match metadata")
                )
        try:
            global_metadata, global_references = self._global_artifact_authority(journal)
            orphan = filesystem.orphan_report(
                global_metadata,
                referenced_ids=global_references,
            )
            known_ids = {item.artifact_id for item in global_metadata}
            managed_unreferenced = 0
            unmanaged_removable = 0
            unsafe_refused = 0
            classified_paths: set[tuple[str | None, Path]] = set()
            for candidate in orphan.candidates:
                key = (candidate.artifact_id, candidate.path.absolute())
                if key in classified_paths:
                    continue
                classified_paths.add(key)
                if candidate.artifact_id in known_ids:
                    managed_unreferenced += 1
                elif (
                    candidate.artifact_id not in global_references
                    and self._is_removable_unmanaged(filesystem, candidate)
                ):
                    unmanaged_removable += 1
                else:
                    unsafe_refused += 1
            counts["orphan_candidates"] = (
                managed_unreferenced + unmanaged_removable + unsafe_refused
            )
            counts["artifact_managed_unreferenced"] = managed_unreferenced
            counts["artifact_unmanaged_removable"] = unmanaged_removable
            counts["artifact_unsafe_refused"] = unsafe_refused
            if managed_unreferenced:
                issues.append(
                    self._issue(
                        "artifact_managed_unreferenced",
                        DoctorSeverity.WARNING,
                        "managed Artifact metadata is currently unreferenced",
                        count=managed_unreferenced,
                    )
                )
            if unmanaged_removable:
                issues.append(
                    self._issue(
                        "artifact_unmanaged_removable",
                        DoctorSeverity.WARNING,
                        "private unmanaged Artifact files are eligible for cleanup",
                        count=unmanaged_removable,
                    )
                )
            if unsafe_refused:
                issues.append(
                    self._issue(
                        "artifact_unsafe_refused",
                        DoctorSeverity.WARNING,
                        "unsafe Artifact paths were refused as cleanup targets",
                        count=unsafe_refused,
                    )
                )
        except StorageError:
            raise

    def _inspect_tool_visuals(self, journal, filesystem, workspace_id, counts, issues):
        """Audit durable image refs without hydration, native calls or journal writes."""
        seen = set()
        for session in journal.list_sessions(workspace_id):
            for execution in journal.list_session_executions(workspace_id, session.session_id):
                if execution.result_envelope is None:
                    continue
                for reference in execution.result_envelope.visual_refs:
                    self._audit_tool_visual(
                        journal, filesystem, workspace_id, reference, seen, counts, issues
                    )
            for record in journal.load_records(workspace_id, session.session_id):
                raw_refs = record.payload.get("visual_refs", [])
                if not isinstance(raw_refs, list) or len(raw_refs) > 1:
                    issues.append(
                        self._issue(
                            "tool_visual_source",
                            DoctorSeverity.ERROR,
                            "Tool image reference is invalid",
                        )
                    )
                    continue
                for payload in raw_refs:
                    try:
                        reference = ToolVisualRef.model_validate(payload)
                    except ValueError:
                        issues.append(
                            self._issue(
                                "tool_visual_source",
                                DoctorSeverity.ERROR,
                                "Tool image reference is invalid",
                            )
                        )
                        continue
                    self._audit_tool_visual(
                        journal, filesystem, workspace_id, reference, seen, counts, issues
                    )

    def _audit_tool_visual(
        self, journal, filesystem, workspace_id, reference, seen, counts, issues
    ):
        if reference in seen:
            return
        seen.add(reference)
        counts["tool_visual_references"] += 1
        try:
            metadata = validate_visual_source(journal, workspace_id, reference)
            content = filesystem.read(metadata, max_bytes=reference.byte_size)
            prepare_capture(
                TransientCapture(content, reference.mime, reference.width, reference.height)
            )
        except (ValueError, ArtifactError, StorageError):
            issues.append(
                self._issue(
                    "tool_visual_source",
                    DoctorSeverity.ERROR,
                    "Tool image source or content is inconsistent",
                )
            )

    @staticmethod
    def _global_artifact_authority(journal):
        metadata = []
        referenced: set[str] = set()
        for workspace_id in journal.list_workspace_ids():
            metadata.extend(journal.list_artifacts(workspace_id))
            referenced.update(item[0] for item in journal.list_artifact_references(workspace_id))
        return tuple(metadata), frozenset(referenced)

    @staticmethod
    def _is_removable_unmanaged(filesystem, candidate) -> bool:
        if candidate.artifact_id is None:
            return False
        path = candidate.path.absolute()
        allowed = {
            filesystem.artifacts_dir.absolute(): ARTIFACT_FILE_SUFFIX,
            filesystem.artifacts_tmp.absolute(): ARTIFACT_TEMP_SUFFIX,
        }
        suffix = allowed.get(path.parent)
        if suffix is None or path.name != f"{candidate.artifact_id}{suffix}":
            return False
        if not OperationalDoctor._is_safe_managed_directory(filesystem.root, path.parent):
            return False
        try:
            info = path.stat(follow_symlinks=False)
        except OSError:
            return False
        return (
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) == FILE_MODE
        )

    @staticmethod
    def _is_safe_managed_directory(root: Path, directory: Path) -> bool:
        root = root.absolute()
        try:
            relative = directory.absolute().relative_to(root)
        except ValueError:
            return False
        if not OperationalDoctor._is_safe_directory(root, root=True):
            return False
        current = root
        for part in relative.parts:
            current /= part
            if not OperationalDoctor._is_safe_directory(current, root=False):
                return False
        return True

    @staticmethod
    def _unsafe_artifact_layout_count(filesystem: FilesystemArtifactStore) -> int:
        """Validate the managed chain before any filesystem candidate traversal."""

        root = filesystem.root.absolute()
        if not OperationalDoctor._is_safe_directory(root, root=True):
            return 1
        if not OperationalDoctor._is_safe_managed_directory(root, filesystem.artifacts_dir):
            return 1
        if not OperationalDoctor._is_safe_managed_directory(root, filesystem.artifacts_tmp):
            return 1
        return 0

    @staticmethod
    def _is_safe_directory(path: Path, *, root: bool) -> bool:
        """Reject links and unsafe modes, confirming the lstat target with O_NOFOLLOW."""

        try:
            info = path.stat(follow_symlinks=False)
        except OSError:
            return False
        mode = stat.S_IMODE(info.st_mode)
        if not stat.S_ISDIR(info.st_mode):
            return False
        if root and mode & 0o022:
            return False
        if not root and mode != DIRECTORY_MODE:
            return False

        flags = os.O_RDONLY
        if hasattr(os, "O_DIRECTORY"):
            flags |= os.O_DIRECTORY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor: int | None = None
        try:
            descriptor = os.open(path, flags)
            opened = os.fstat(descriptor)
            return stat.S_ISDIR(opened.st_mode) and (opened.st_dev, opened.st_ino) == (
                info.st_dev,
                info.st_ino,
            )
        except OSError:
            return False
        finally:
            if descriptor is not None:
                os.close(descriptor)

    def _inspect_permissions(self, journal, workspace_id, counts, issues) -> None:
        grants = journal.list_capability_grants(workspace_id)
        snapshots = journal.list_permission_snapshots(workspace_id)
        counts["capability_grants"] = len(grants)
        counts["permission_snapshots"] = len(snapshots)
        for grant in grants:
            task = journal.get_task_run(workspace_id, grant.task_run_id)
            run = journal.get_agent_run(workspace_id, grant.agent_run_id)
            if task is None or run is None or task.session_id != run.session_id:
                issues.append(
                    self._issue(
                        "grant_scope",
                        DoctorSeverity.ERROR,
                        "CapabilityGrant subject or frozen link is invalid",
                    )
                )
            if grant.revoked_at is not None:
                counts["revoked_grants"] += 1
            elif not grant.is_active(self.store.clock.now()):
                counts["expired_grants"] += 1
        for snapshot in snapshots:
            counts["permission_evidence"] += 1
            run = journal.get_agent_run(workspace_id, snapshot.agent_run_id)
            task = journal.get_task_run(workspace_id, snapshot.task_run_id)
            turn = journal.get_turn(workspace_id, snapshot.turn_id)
            if (
                run is None
                or task is None
                or turn is None
                or run.permission_snapshot_id != snapshot.permission_snapshot_id
                or task.session_id != snapshot.session_id
                or turn.session_id != snapshot.session_id
                or turn.task_run_id != snapshot.task_run_id
                or run.session_id != snapshot.session_id
                or run.turn_id != snapshot.turn_id
            ):
                issues.append(
                    self._issue(
                        "permission_snapshot_link",
                        DoctorSeverity.ERROR,
                        "PermissionSnapshot is not linked to its AgentRun",
                    )
                )
            if snapshot.grant_id is not None:
                grant = journal.get_capability_grant(workspace_id, snapshot.grant_id)
                if (
                    grant is None
                    or snapshot.grant_digest != capability_grant_digest(grant)
                    or snapshot.computer_use_scope != grant.computer_use_scope
                    or snapshot.task_run_id != grant.task_run_id
                    or snapshot.agent_run_id != grant.agent_run_id
                ):
                    issues.append(
                        self._issue(
                            "permission_grant_evidence",
                            DoctorSeverity.ERROR,
                            "PermissionSnapshot grant evidence is inconsistent",
                        )
                    )

        for grant in grants:
            for approval in journal.list_approvals_for_grant(workspace_id, grant.grant_id):
                if grant.revoked_at is not None and approval.resolution.value == "pending":
                    issues.append(
                        self._issue(
                            "revoked_pending_approval",
                            DoctorSeverity.ERROR,
                            "revoked CapabilityGrant still has a pending Approval",
                        )
                    )
            for execution in journal.list_executions_for_grant(workspace_id, grant.grant_id):
                if grant.revoked_at is None or execution.state is ToolExecutionState.CLOSED:
                    continue
                if (
                    execution.state is ToolExecutionState.EXECUTING
                    and execution.cancel_requested_at is not None
                ):
                    continue
                issues.append(
                    self._issue(
                        "revoked_active_execution",
                        DoctorSeverity.ERROR,
                        "revoked CapabilityGrant execution remains non-terminal",
                    )
                )

    def _inspect_mcp(self, journal, workspace_id, counts, issues) -> None:
        definitions = [
            *journal.list_mcp_servers("global"),
            *journal.list_mcp_servers("workspace", scope_id=workspace_id),
        ]
        counts["mcp_servers"] = len(definitions)
        counts["mcp_enabled_servers"] = sum(item.enabled for item in definitions)
        counts["mcp_catalogs"] = 0
        for definition in definitions:
            catalog = journal.get_mcp_catalog(
                definition.scope,
                definition.server_id,
                scope_id=definition.scope_id,
            )
            if catalog is not None:
                counts["mcp_catalogs"] += 1
            if definition.enabled and (catalog is None or catalog.status.value != "ready"):
                issues.append(
                    self._issue(
                        "mcp_enabled_catalog",
                        DoctorSeverity.ERROR,
                        "enabled MCP Server has no ready Catalog",
                    )
                )
        counts["mcp_launch_snapshots"] = 0
        counts["mcp_tool_snapshots"] = 0
        counts["mcp_review_evidence"] = 0
        for session in journal.list_sessions(workspace_id):
            for run in journal.list_session_agent_runs(workspace_id, session.session_id):
                launches = journal.list_mcp_launch_snapshots(workspace_id, run.agent_run_id)
                tools = journal.list_mcp_tool_snapshots(workspace_id, run.agent_run_id)
                counts["mcp_launch_snapshots"] += len(launches)
                counts["mcp_tool_snapshots"] += len(tools)
                launch_ids = {item.launch_snapshot_id for item in launches}
                if set(run.snapshot.mcp_run_snapshot_ids) != launch_ids:
                    issues.append(
                        self._issue(
                            "mcp_run_snapshot_link",
                            DoctorSeverity.ERROR,
                            "AgentRun MCP snapshot references are inconsistent",
                        )
                    )
                if any(item.launch_snapshot_id not in launch_ids for item in tools):
                    issues.append(
                        self._issue(
                            "mcp_tool_snapshot_link",
                            DoctorSeverity.ERROR,
                            "MCP tool snapshot references a missing launch snapshot",
                        )
                    )
                permission = journal.get_permission_snapshot_for_run(workspace_id, run.agent_run_id)
                if permission is not None:
                    counts["mcp_review_evidence"] += len(permission.mcp_review_evidence)

    def _inspect_agent_run_observations(self, journal, workspace_id, counts, issues) -> None:
        """Check only safe request/terminal projections; never inspect chat payloads."""

        counts["agent_run_observations"] = 0
        counts["agent_run_model_requests"] = 0
        counts["agent_run_terminal_metrics"] = 0
        counts["agent_run_open_model_requests"] = 0
        for session in journal.list_sessions(workspace_id):
            for run in journal.list_session_agent_runs(workspace_id, session.session_id):
                observation = journal.get_agent_run_observation(workspace_id, run.agent_run_id)
                if observation is None:
                    # Runs without observation rows are valid when no
                    # observation was emitted for that run.
                    continue
                counts["agent_run_observations"] += 1
                counts["agent_run_model_requests"] += len(observation.requests)
                if any(request.context_manifest is not None for request in observation.requests):
                    try:
                        journal.verify_context_history(workspace_id, run.agent_run_id)
                    except (ValueError, StorageError):
                        issues.append(
                            self._issue(
                                "context_revision_lineage",
                                DoctorSeverity.ERROR,
                                "Request context revision lineage does not match admission",
                            )
                        )
                if observation.terminal_metrics is not None:
                    counts["agent_run_terminal_metrics"] += 1
                    metrics = observation.terminal_metrics
                    # A refusal may increment the attempt counter before admission.
                    # Successful turns must retain the complete admitted sequence.
                    if metrics.finish_reason == "stop" and metrics.model_attempts != len(
                        observation.requests
                    ):
                        issues.append(
                            self._issue(
                                "model_request_count",
                                DoctorSeverity.ERROR,
                                "Completed AgentRun request count differs from its ledger",
                            )
                        )
                open_requests = sum(item.state.value == "admitted" for item in observation.requests)
                counts["agent_run_open_model_requests"] += open_requests
                if open_requests:
                    issues.append(
                        self._issue(
                            "open_model_request",
                            DoctorSeverity.WARNING,
                            "AgentRun has an admitted model request requiring recovery",
                            count=open_requests,
                        )
                    )

    def _inspect_events(self, journal, workspace_id, counts, issues) -> None:
        after = 0
        expected = 1
        while True:
            page = journal.list_application_events(workspace_id, after_cursor=after, limit=100)
            if not page:
                break
            for event in page:
                counts["application_events"] += 1
                if event.cursor != expected:
                    issues.append(
                        self._issue(
                            "application_event_cursor",
                            DoctorSeverity.ERROR,
                            "application event cursor is not contiguous",
                        )
                    )
                expected = event.cursor + 1
                after = event.cursor

    @staticmethod
    def _issue(code, severity, summary, *, count=1):
        return DoctorIssue(code=code, severity=severity, summary=summary, count=count)

    @staticmethod
    def _report(workspace_id, health, schema_version, checks, counts, issues):
        aggregated: dict[tuple[str, DoctorSeverity, str], DoctorIssue] = {}
        ordered: list[DoctorIssue] = []
        for issue in issues:
            key = (issue.code, issue.severity, issue.summary)
            previous = aggregated.get(key)
            if previous is None:
                aggregated[key] = issue
                ordered.append(issue)
            else:
                replacement = previous.model_copy(update={"count": previous.count + issue.count})
                aggregated[key] = replacement
                ordered[ordered.index(previous)] = replacement
        normalized_counts = dict(counts)
        if len(ordered) > 63:
            omitted = sum(issue.count for issue in ordered[63:])
            ordered = [
                *ordered[:63],
                DoctorIssue(
                    code="issues_truncated",
                    severity=DoctorSeverity.WARNING,
                    summary="additional diagnosis issues were omitted",
                    count=omitted,
                ),
            ]
            normalized_counts["issues_truncated"] = omitted
        return DoctorReport(
            workspace_id=workspace_id,
            health=health,
            schema_version=schema_version,
            checks=tuple(dict.fromkeys(checks)),
            counts=normalized_counts,
            issues=tuple(ordered),
        )

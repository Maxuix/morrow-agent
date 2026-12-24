"""Application service for durable Artifact publication and inspection."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime

from morrow.adapters.state.artifacts import FilesystemArtifactStore
from morrow.core.artifacts import (
    ARTIFACT_EXCERPT_MAX_BYTES,
    ARTIFACT_MAX_BYTES,
    TASK_ARTIFACT_MAX_BYTES,
    ArtifactBudgetError,
    ArtifactError,
    ArtifactErrorCode,
    ArtifactIntegrityError,
    ArtifactKind,
    ArtifactMetadata,
    ArtifactOrphanCandidate,
    ArtifactOrphanReport,
    ArtifactProvenanceKind,
    ArtifactProvenanceRef,
    ArtifactRead,
    ArtifactRetention,
    ArtifactRetentionReport,
    ArtifactSensitivity,
    ArtifactState,
)
from morrow.core.domain import (
    ARTIFACT_ID_PREFIX,
    TextSafetyProfile,
    canonical_json_bytes,
    refuse_secret_material,
    sha256_digest,
    utc_now,
)
from morrow.core.journal import ArtifactJournalPort
from morrow.core.ports import IdSource
from morrow.core.store import StorageError
from morrow.core.workflows.contracts import (
    NODE_OUTPUT_PAYLOAD_TYPES,
    ContractRef,
    TaskContract,
    WorkflowPayload,
    node_output_artifact_id,
    workflow_payload_excerpt,
)

logger = logging.getLogger(__name__)

_REDACTED_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(?:api[_-]?key|authorization|credential|password|passwd|secret|token)\b"
    r'["\']?\s*[:=]\s*(?:"(?:Bearer\s+)?<redacted>"?|'
    r"'(?:Bearer\s+)?<redacted>'?|(?:Bearer\s+)?<redacted>)(?=$|[\s,;}\]])"
)
_REDACTED_SECRET_TOKEN = re.compile(r'(?i)\bsk-"?<redacted>"?(?=$|[\s,;}\]])')


def bounded_utf8_excerpt(content: bytes, *, limit: int = ARTIFACT_EXCERPT_MAX_BYTES) -> str:
    """Return a text excerpt whose encoded UTF-8 bytes never exceed ``limit``."""

    if limit < 0 or limit > ARTIFACT_EXCERPT_MAX_BYTES:
        raise ArtifactError(ArtifactErrorCode.BUDGET, "artifact excerpt limit is invalid")
    if not content or limit == 0:
        return ""
    return content[:limit].decode("utf-8", errors="ignore")


class ArtifactService:
    """Coordinate SQLite metadata with the managed Artifact filesystem."""

    def __init__(
        self,
        *,
        journal: ArtifactJournalPort,
        filesystem: FilesystemArtifactStore,
        workspace_id: str,
        id_source: IdSource,
        clock: Callable[[], datetime] = utc_now,
        faults=None,
    ) -> None:
        self.journal = journal
        self.filesystem = filesystem
        self.workspace_id = workspace_id
        self.id_source = id_source
        self.clock = clock
        self.faults = faults

    def publish_bytes(
        self,
        content: bytes,
        *,
        kind: ArtifactKind,
        session_id: str | None = None,
        task_run_id: str | None = None,
        sensitivity: ArtifactSensitivity = ArtifactSensitivity.REDACTED,
        retention: ArtifactRetention = ArtifactRetention.STANDARD,
        provenance_refs: tuple[ArtifactProvenanceRef, ...] = (),
        excerpt: str | None = None,
        artifact_id: str | None = None,
        already_redacted: bool = False,
    ) -> ArtifactMetadata:
        if kind is ArtifactKind.WORKSPACE_SNAPSHOT:
            raise ArtifactError(
                ArtifactErrorCode.INVALID, "internal snapshot requires dedicated publication"
            )
        return self._publish_bytes(
            content,
            kind=kind,
            session_id=session_id,
            task_run_id=task_run_id,
            sensitivity=sensitivity,
            retention=retention,
            provenance_refs=provenance_refs,
            excerpt=excerpt,
            artifact_id=artifact_id,
            already_redacted=already_redacted,
            text_safety_profile=TextSafetyProfile.COMPUTER_USE_TRANSPARENT
            if kind is ArtifactKind.COMPUTER_OBSERVATION
            else TextSafetyProfile.LEGACY_STRICT,
        )

    def publish_workspace_snapshot(self, content: bytes, *, session_id: str, task_run_id: str):
        return self.publish_workspace_snapshots(
            (content,), session_id=session_id, task_run_id=task_run_id
        )[0]

    def publish_workspace_snapshots(
        self, contents, *, session_id: str, task_run_id: str, commit=None
    ):
        from morrow.core.workspace_changes import MAX_SNAPSHOT_BYTES, WORKSPACE_SNAPSHOT_BYTES

        if not 1 <= len(contents) <= 2 or any(
            len(content) > MAX_SNAPSHOT_BYTES for content in contents
        ):
            raise ArtifactBudgetError("snapshot file budget exceeded")
        required = sum(map(len, contents))
        used = self.journal.workspace_snapshot_bytes(self.workspace_id)
        task_used = self.journal.artifact_bytes_for_task(self.workspace_id, task_run_id)
        if (
            used + required > WORKSPACE_SNAPSHOT_BYTES
            or task_used + required > TASK_ARTIFACT_MAX_BYTES
        ):
            self.expire_workspace_snapshots()
            used = self.journal.workspace_snapshot_bytes(self.workspace_id)
            task_used = self.journal.artifact_bytes_for_task(self.workspace_id, task_run_id)
        if (
            used + required > WORKSPACE_SNAPSHOT_BYTES
            or task_used + required > TASK_ARTIFACT_MAX_BYTES
        ):
            raise ArtifactBudgetError("workspace snapshot budget exceeded")

        def publish(artifact_ids):
            captures = tuple(
                self._publish_bytes(
                    content,
                    kind=ArtifactKind.WORKSPACE_SNAPSHOT,
                    session_id=session_id,
                    task_run_id=task_run_id,
                    excerpt="Internal file snapshot",
                    text_safety_profile=TextSafetyProfile.WORKFLOW_VALUE_SENSITIVE,
                    artifact_id=artifact_id,
                )
                for content, artifact_id in zip(contents, artifact_ids, strict=True)
            )
            return commit(captures) if commit is not None else captures

        if commit is None:
            return publish((None,) * len(contents))

        # Reserve, publish, and bind all snapshots under one non-replayable
        # transaction. Unregistered bytes after a sudden exit are doctor orphans.
        artifact_ids = tuple(self.id_source.new_id(ARTIFACT_ID_PREFIX) for _ in contents)
        try:
            return self.journal.transact_once(lambda _: publish(artifact_ids))
        except Exception:
            # A commit acknowledgement can fail after the database committed.
            # Preserve any payload whose metadata is present.
            self._discard_unregistered_payloads(artifact_ids)
            raise

    def transact_workflow_publication(self, artifact_ids, work):
        """Commit one set of Workflow facts and their deterministic Artifacts."""
        identities = tuple(dict.fromkeys(artifact_ids))

        def discard_orphans(_):
            # A crash can leave bytes without metadata. Hold the writer lock so a
            # second publisher cannot reserve the same ID during cleanup.
            self._discard_unregistered_payloads(
                artifact_id
                for artifact_id in identities
                if self.filesystem.has_managed_payload(artifact_id)
            )

        def publish(txn):
            discard_orphans(txn)
            return work(txn)

        try:
            return self.journal.transact_once(publish)
        except Exception:
            # Preserve registered bytes if the commit succeeded but its response failed.
            try:
                self.journal.transact_once(discard_orphans)
            except (ArtifactError, StorageError):
                logger.warning("Artifact rollback cleanup incomplete")
            raise

    def _discard_unregistered_payloads(self, artifact_ids):
        from morrow.application.cleanup_fs import TrustedArtifactLayout, UnsafeArtifactLayout

        try:
            absent = {
                artifact_id
                for artifact_id in artifact_ids
                if not self.journal.artifact_is_registered(artifact_id)
            }
            if not absent:
                return
            with TrustedArtifactLayout.open(self.filesystem) as layout:
                for candidate in layout.scan((), frozenset()):
                    if candidate.artifact_id not in absent:
                        continue
                    attempt = layout.quarantine(candidate, on_moved=lambda _: None)
                    if attempt.status == "quarantined" and attempt.quarantine is not None:
                        if not layout.discard_retired_payload(attempt.quarantine):
                            layout.restore_quarantine(attempt.quarantine)
        except (UnsafeArtifactLayout, StorageError, OSError):
            # The stream of orphan candidates remains available to doctor.
            logger.warning("Artifact rollback cleanup incomplete")

    def expire_workspace_snapshots(self):
        """Retire expired standard snapshots; preserve all metadata and live guarantees."""

        def retire(txn):
            retired = []
            for metadata in txn.expired_workspace_snapshots(self.workspace_id, self.clock()):
                if not txn.workspace_snapshot_can_expire(
                    self.workspace_id, metadata.artifact_id, self.clock()
                ):
                    continue
                if metadata.state is not ArtifactState.EXPIRED:
                    metadata = txn.save_artifact(
                        self.workspace_id,
                        metadata.model_copy(
                            update={
                                "state": ArtifactState.EXPIRED,
                                "row_version": metadata.row_version + 1,
                                "updated_at": self.clock(),
                            }
                        ),
                        expected_row_version=metadata.row_version,
                    )
                retired.append(metadata.artifact_id)
            # Disk retirement is never performed before the metadata commits.
            # A transaction rollback leaves the original bytes untouched.
            txn.after_commit(lambda: self._discard_expired_snapshots(frozenset(retired)))
            return tuple(retired)

        return self.journal.transact(retire)

    def _discard_expired_snapshots(self, retired):
        if not retired:
            return
        from morrow.application.cleanup_fs import (
            FINAL_PARENT,
            TrustedArtifactLayout,
            UnsafeArtifactLayout,
        )

        try:
            with TrustedArtifactLayout.open(self.filesystem) as layout:
                originals = {
                    candidate.artifact_id: candidate
                    for candidate in layout.scan((), frozenset())
                    if candidate.parent == FINAL_PARENT and candidate.artifact_id in retired
                }
                for artifact_id in sorted(retired):
                    metadata = self.get(artifact_id)
                    if (
                        metadata is None
                        or metadata.state is not ArtifactState.EXPIRED
                        or metadata.retention is ArtifactRetention.PINNED
                        or not self.journal.workspace_snapshot_can_expire(
                            self.workspace_id, artifact_id, self.clock()
                        )
                    ):
                        continue
                    try:
                        discarded = layout.retry_retired_payload(metadata)
                        if discarded and (candidate := originals.get(artifact_id)) is not None:
                            attempt = layout.quarantine(
                                candidate,
                                on_moved=lambda _: None,
                                retirement_name=layout.retirement_name(artifact_id),
                            )
                            discarded = (
                                attempt.status == "quarantined"
                                and attempt.quarantine is not None
                                and layout.discard_retired_payload(attempt.quarantine)
                            )
                    except (UnsafeArtifactLayout, OSError, ValueError):
                        discarded = False
                    if not discarded:
                        logger.warning("Snapshot payload cleanup pending for %s", artifact_id)
        except (UnsafeArtifactLayout, OSError, StorageError):
            logger.warning("Expired snapshot cleanup pending")

    def read_workspace_snapshot(self, artifact_id: str) -> bytes:
        with self._read_scope(artifact_id, 0, internal_snapshot=True) as metadata:
            if metadata.kind is not ArtifactKind.WORKSPACE_SNAPSHOT:
                raise ArtifactError(ArtifactErrorCode.INVALID, "not a workspace snapshot")
            return self.filesystem.read(metadata, max_bytes=metadata.byte_size)

    def publish_attachment_bytes(
        self, content: bytes, *, session_id: str, artifact_id: str, role: str
    ):
        """User-input bytes have value-sensitive refusal; metadata keeps strict redaction.

        This seam is owned by AttachmentService. It cannot select a Workflow contract or
        expose the input in an Artifact excerpt, event, or command receipt.
        """
        refuse_secret_material(
            content.decode("utf-8", errors="replace"),
            label="attachment",
            profile="workflow_value_sensitive",
        )
        return self._publish_bytes(
            content,
            kind=ArtifactKind.CONTEXT_SUMMARY,
            session_id=session_id,
            artifact_id=artifact_id,
            excerpt="Attachment " + role,
            attachment_input=True,
        )

    def publish_workflow_payload(
        self,
        payload: WorkflowPayload,
        *,
        session_id: str,
        task_run_id: str,
        artifact_id: str | None = None,
        producer_node_run_id: str | None = None,
        output_slot: str | None = None,
    ) -> ArtifactMetadata:
        if type(payload) is not TaskContract and type(payload) not in NODE_OUTPUT_PAYLOAD_TYPES:
            raise ValueError("Workflow publication requires a typed payload")
        if isinstance(payload, TaskContract) and producer_node_run_id is not None:
            raise ValueError("TaskContract is Workflow input, not node output")
        if type(payload) in NODE_OUTPUT_PAYLOAD_TYPES and producer_node_run_id is None:
            raise ValueError(f"{type(payload).__name__} requires a NodeRun producer")
        content = canonical_json_bytes(payload.model_dump(mode="json"))
        if type(payload) in NODE_OUTPUT_PAYLOAD_TYPES:
            if output_slot is None:
                raise ValueError(f"{type(payload).__name__} requires a declared output slot")
            deterministic_id = node_output_artifact_id(producer_node_run_id, output_slot)
            if artifact_id not in {None, deterministic_id}:
                raise ValueError("Workflow output identity is fixed by NodeRun and slot")
            artifact_id = deterministic_id
        if artifact_id is not None:
            prior = self.journal.get_artifact(self.workspace_id, artifact_id)
            if prior is not None:
                if (
                    prior.sha256,
                    prior.session_id,
                    prior.task_run_id,
                    prior.producer_node_run_id,
                    prior.output_slot,
                    prior.text_safety_profile,
                    prior.contract,
                ) != (
                    sha256_digest(content),
                    session_id,
                    task_run_id,
                    producer_node_run_id,
                    output_slot,
                    TextSafetyProfile.WORKFLOW_VALUE_SENSITIVE,
                    ContractRef(kind=type(payload).__name__),
                ):
                    raise ArtifactError(
                        ArtifactErrorCode.CONFLICT, "Workflow output already has different content"
                    )
                if prior.state == ArtifactState.AVAILABLE:
                    self.filesystem.read(prior, max_bytes=prior.byte_size)
                    return prior
                raise ArtifactError(
                    ArtifactErrorCode.UNAVAILABLE, "Workflow Artifact requires staging recovery"
                )
        return self._publish_bytes(
            content,
            kind=ArtifactKind.TASK_SUMMARY,
            session_id=session_id,
            task_run_id=task_run_id,
            artifact_id=artifact_id,
            excerpt=workflow_payload_excerpt(payload),
            text_safety_profile=TextSafetyProfile.WORKFLOW_VALUE_SENSITIVE,
            contract=ContractRef(kind=type(payload).__name__),
            producer_node_run_id=producer_node_run_id,
            output_slot=output_slot,
        )

    def prepare_workflow_task_input(
        self, contract: TaskContract, *, session_id, task_run_id, artifact_id
    ):
        """Prepare recoverable bytes before the new execution Session exists."""
        contract = TaskContract.model_validate(contract.model_dump())
        content = canonical_json_bytes(contract.model_dump(mode="json"))
        metadata = ArtifactMetadata(
            artifact_id=artifact_id,
            workspace_id=self.workspace_id,
            session_id=session_id,
            task_run_id=task_run_id,
            kind=ArtifactKind.TASK_SUMMARY,
            sensitivity=ArtifactSensitivity.REDACTED,
            state=ArtifactState.STAGING,
            retention=ArtifactRetention.STANDARD,
            sha256=sha256_digest(content),
            byte_size=len(content),
            excerpt=workflow_payload_excerpt(contract),
            text_safety_profile=TextSafetyProfile.WORKFLOW_VALUE_SENSITIVE,
            contract=ContractRef(kind="TaskContract"),
            created_at=self.clock(),
            updated_at=self.clock(),
        )
        self.filesystem.republish_staging(metadata, content, faults=self.faults)
        return metadata

    def discard_unregistered_input(self, metadata):
        if metadata is not None:
            self._discard_unregistered_payloads((metadata.artifact_id,))

    def register_workflow_task_input(self, txn, metadata):
        reserved = txn.reserve_artifact(self.workspace_id, metadata)
        available = reserved.model_copy(
            update={"state": ArtifactState.AVAILABLE, "row_version": reserved.row_version + 1}
        )
        return txn.save_artifact(
            self.workspace_id, available, expected_row_version=reserved.row_version
        )

    def publish_workflow_capture(
        self,
        content: bytes,
        *,
        kind: ArtifactKind,
        session_id: str,
        task_run_id: str,
        artifact_id: str,
        excerpt: str,
        contract: ContractRef,
        provenance_refs: tuple[ArtifactProvenanceRef, ...] = (),
    ) -> ArtifactMetadata:
        """Typed Workflow capture seam; public publish_bytes cannot select this profile."""

        return self._publish_bytes(
            content,
            kind=kind,
            session_id=session_id,
            task_run_id=task_run_id,
            artifact_id=artifact_id,
            excerpt=excerpt,
            provenance_refs=provenance_refs,
            text_safety_profile=TextSafetyProfile.WORKFLOW_VALUE_SENSITIVE,
            contract=contract,
        )

    def _publish_bytes(
        self,
        content: bytes,
        *,
        kind: ArtifactKind,
        session_id: str | None = None,
        task_run_id: str | None = None,
        sensitivity: ArtifactSensitivity = ArtifactSensitivity.REDACTED,
        retention: ArtifactRetention = ArtifactRetention.STANDARD,
        provenance_refs: tuple[ArtifactProvenanceRef, ...] = (),
        excerpt: str | None = None,
        artifact_id: str | None = None,
        already_redacted: bool = False,
        text_safety_profile: TextSafetyProfile = TextSafetyProfile.LEGACY_STRICT,
        contract: ContractRef | None = None,
        producer_node_run_id: str | None = None,
        output_slot: str | None = None,
        attachment_input: bool = False,
    ) -> ArtifactMetadata:
        if not isinstance(content, bytes):
            raise ArtifactError(ArtifactErrorCode.INVALID, "artifact content must be bytes")
        if len(content) > ARTIFACT_MAX_BYTES:
            raise ArtifactBudgetError()
        if task_run_id is not None:
            current = self.journal.artifact_bytes_for_task(self.workspace_id, task_run_id)
            if current + len(content) > TASK_ARTIFACT_MAX_BYTES:
                raise ArtifactBudgetError("TaskRun artifact byte budget exceeded")
        selected_excerpt = bounded_utf8_excerpt(content) if excerpt is None else excerpt
        if already_redacted:
            selected_excerpt = self._remove_redacted_secret_assignments(selected_excerpt)
        if len(selected_excerpt.encode("utf-8")) > ARTIFACT_EXCERPT_MAX_BYTES:
            raise ArtifactBudgetError("artifact excerpt budget exceeded")
        try:
            if (
                kind is ArtifactKind.COMPUTER_OBSERVATION
                and text_safety_profile is TextSafetyProfile.COMPUTER_USE_TRANSPARENT
            ):
                pass
            elif attachment_input:
                refuse_secret_material(
                    content.decode("utf-8", errors="replace"),
                    label="attachment",
                    profile="workflow_value_sensitive",
                )
            elif text_safety_profile == TextSafetyProfile.WORKFLOW_VALUE_SENSITIVE:
                refuse_secret_material(content, label="Artifact", profile=text_safety_profile)
            elif already_redacted:
                self._refuse_unredacted_secrets(content)
            else:
                self._refuse_secrets(content)
        except ValueError as exc:
            raise ArtifactError(
                ArtifactErrorCode.INVALID, "artifact content is not redacted"
            ) from exc
        try:
            metadata = ArtifactMetadata(
                artifact_id=artifact_id or self.id_source.new_id(ARTIFACT_ID_PREFIX),
                text_safety_profile=text_safety_profile,
                contract=contract,
                producer_node_run_id=producer_node_run_id,
                output_slot=output_slot,
                workspace_id=self.workspace_id,
                session_id=session_id,
                task_run_id=task_run_id,
                kind=kind,
                sensitivity=sensitivity,
                state=ArtifactState.STAGING,
                retention=retention,
                sha256=sha256_digest(content),
                byte_size=len(content),
                excerpt=selected_excerpt,
                provenance_refs=provenance_refs,
                created_at=self.clock(),
                updated_at=self.clock(),
            )
        except ValueError as exc:
            raise ArtifactError(ArtifactErrorCode.INVALID, "artifact metadata is invalid") from exc

        reserved = self.journal.reserve_artifact(self.workspace_id, metadata)
        self._check_fault("artifact.after_reserve")
        try:
            self.filesystem.publish(reserved, content, faults=self.faults)
        except ArtifactIntegrityError:
            self._try_mark(reserved, ArtifactState.CORRUPT)
            raise
        self._check_fault("artifact.before_mark_available")
        available = reserved.model_copy(
            update={
                "state": ArtifactState.AVAILABLE,
                "row_version": reserved.row_version + 1,
                "updated_at": self.clock(),
            }
        )
        published = self.journal.save_artifact(
            self.workspace_id,
            available,
            expected_row_version=reserved.row_version,
        )
        self._check_fault("artifact.after_mark_available")
        return published

    def publish_command_output(
        self,
        content: str | bytes,
        *,
        session_id: str,
        task_run_id: str,
        tool_execution_id: str,
    ) -> ArtifactMetadata:
        payload = content.encode("utf-8") if isinstance(content, str) else content
        return self.publish_bytes(
            payload,
            kind=ArtifactKind.COMMAND_OUTPUT,
            session_id=session_id,
            task_run_id=task_run_id,
            provenance_refs=(
                ArtifactProvenanceRef(
                    kind=ArtifactProvenanceKind.TOOL_EXECUTION,
                    reference_id=tool_execution_id,
                    role="command_output",
                ),
            ),
            excerpt=bounded_utf8_excerpt(payload),
            already_redacted=True,
        )

    def get(self, artifact_id: str) -> ArtifactMetadata | None:
        return self.journal.get_artifact(self.workspace_id, artifact_id)

    async def for_session(self, session_id: str, artifact_id: str) -> ArtifactMetadata | None:
        """Ordinary session access plus the initiating session's bound workflow artifacts."""
        from morrow.application.workflows.deliveries import (
            delivery_matches_node,
            read_submission_marker_async,
        )
        from morrow.application.workflows.session_ownership import SessionWorkflowOwnership

        item = self.get(artifact_id)
        if item is None or item.kind is ArtifactKind.WORKSPACE_SNAPSHOT:
            return None
        if item.session_id == session_id:
            return item
        if item.session_id is None or item.task_run_id is None:
            return None
        ownership = SessionWorkflowOwnership(self.journal, self.workspace_id)
        workflows = self.journal.workflows
        if item.producer_node_run_id is not None:
            producer = workflows.get_node(self.workspace_id, item.producer_node_run_id)
            nodes = (producer,) if producer is not None else ()
        else:
            nodes = workflows.nodes_for_conversation_session(self.workspace_id, item.session_id)
        for node in nodes:
            if (node.conversation_session_id, node.leaf_task_run_id) != (
                item.session_id,
                item.task_run_id,
            ):
                continue
            task = self.journal.get_task_run(self.workspace_id, node.leaf_task_run_id)
            if task is None or task.session_id != node.conversation_session_id:
                continue
            if ownership.for_run(node.workflow_run_id)["origin_session_id"] != session_id:
                continue
            if item.producer_node_run_id == node.node_run_id and any(
                source == node.node_run_id
                and direction == "output"
                and binding.artifact_id == artifact_id
                for source, direction, binding in workflows.list_bindings(
                    self.workspace_id, node.workflow_run_id
                )
            ):
                return item
            if item.kind is ArtifactKind.DELIVERABLE:
                marker = await read_submission_marker_async(self, node_run_id=node.node_run_id)
                if (
                    marker is not None
                    and delivery_matches_node(item, node, marker)
                    and any(
                        artifact_id == delivery.artifact_id
                        or any(
                            artifact_id == resource.artifact_id for resource in delivery.resources
                        )
                        for delivery in marker.deliverables
                    )
                ):
                    return item
        for run in workflows.runs_for_root_session(self.workspace_id, item.session_id):
            if (
                run.origin_session_id == session_id
                and run.root_task_run_id == item.task_run_id
                and any(binding.artifact_id == artifact_id for binding in run.input_artifacts)
            ):
                return item
        return None

    def read(
        self, artifact_id: str, *, max_bytes: int, start_byte: int = 0, mark_integrity: bool = True
    ) -> ArtifactRead:
        with self._read_scope(artifact_id, start_byte, mark_integrity=mark_integrity) as metadata:
            content = self.filesystem.read(metadata, max_bytes=max_bytes, start_byte=start_byte)
        return ArtifactRead(metadata=metadata, content=content)

    async def read_async(
        self, artifact_id: str, *, max_bytes: int, start_byte: int = 0, mark_integrity: bool = True
    ) -> ArtifactRead:
        """Verify on a worker and optionally record integrity on the journal owner."""
        with self._read_scope(artifact_id, start_byte, mark_integrity=mark_integrity) as metadata:
            content = await asyncio.to_thread(
                self.filesystem.read, metadata, max_bytes=max_bytes, start_byte=start_byte
            )
        return ArtifactRead(metadata=metadata, content=content)

    @contextmanager
    def _read_scope(
        self,
        artifact_id: str,
        start_byte: int,
        *,
        internal_snapshot: bool = False,
        mark_integrity: bool = True,
    ):
        metadata = self.journal.get_artifact(self.workspace_id, artifact_id)
        if metadata is None:
            raise ArtifactError(ArtifactErrorCode.MISSING, "artifact metadata is missing")
        if metadata.kind is ArtifactKind.WORKSPACE_SNAPSHOT and not internal_snapshot:
            raise ArtifactError(
                ArtifactErrorCode.INVALID, "internal snapshot is not a public artifact"
            )
        if metadata.state is not ArtifactState.AVAILABLE:
            code = (
                ArtifactErrorCode.MISSING
                if metadata.state is ArtifactState.MISSING
                else ArtifactErrorCode.INTEGRITY
            )
            raise ArtifactError(code, "artifact is not available")
        if start_byte < 0 or start_byte > metadata.byte_size:
            raise ArtifactError(ArtifactErrorCode.INVALID, "artifact read offset is invalid")
        try:
            yield metadata
        except ArtifactIntegrityError as exc:
            target = (
                ArtifactState.MISSING
                if exc.code is ArtifactErrorCode.MISSING
                else ArtifactState.CORRUPT
            )
            if mark_integrity:
                self._try_mark(metadata, target)
            raise

    def finalize_staging(self, artifact_id: str) -> ArtifactMetadata:
        """Finish only a staging row whose already-published final bytes verify."""

        metadata = self.journal.get_artifact(self.workspace_id, artifact_id)
        if metadata is None:
            raise ArtifactError(ArtifactErrorCode.MISSING, "artifact metadata is missing")
        if metadata.state is not ArtifactState.STAGING:
            return metadata
        try:
            self.filesystem.verify(metadata)
        except ArtifactIntegrityError as exc:
            if exc.code is not ArtifactErrorCode.MISSING:
                self._try_mark(metadata, ArtifactState.CORRUPT)
            return self.journal.get_artifact(self.workspace_id, artifact_id) or metadata
        updated = metadata.model_copy(
            update={
                "state": ArtifactState.AVAILABLE,
                "row_version": metadata.row_version + 1,
                "updated_at": self.clock(),
            }
        )
        return self.journal.save_artifact(
            self.workspace_id, updated, expected_row_version=metadata.row_version
        )

    def restore_staging_bytes(self, content: bytes, *, artifact_id: str) -> ArtifactMetadata:
        """Republish the already-known expected bytes for a staging row, then finalize.

        Only the deterministic Workflow replay path knows the expected bytes for a
        reserved identity; conflicting bytes or metadata are reported, never overwritten.
        """

        metadata = self.journal.get_artifact(self.workspace_id, artifact_id)
        if metadata is None:
            raise ArtifactError(ArtifactErrorCode.MISSING, "artifact metadata is missing")
        if metadata.state is not ArtifactState.STAGING:
            return metadata
        if (
            not isinstance(content, bytes)
            or len(content) != metadata.byte_size
            or sha256_digest(content) != metadata.sha256
        ):
            raise ArtifactError(
                ArtifactErrorCode.CONFLICT, "staging recovery bytes do not match the reservation"
            )
        try:
            self.filesystem.republish_staging(metadata, content)
        except ArtifactIntegrityError:
            self._try_mark(metadata, ArtifactState.CORRUPT)
            raise
        return self.finalize_staging(artifact_id)

    recover_staging = finalize_staging

    def pin(self, artifact_id: str) -> ArtifactMetadata:
        return self._change_retention(artifact_id, ArtifactRetention.PINNED)

    def unpin(self, artifact_id: str) -> ArtifactMetadata:
        return self._change_retention(artifact_id, ArtifactRetention.STANDARD)

    def orphan_report(self) -> ArtifactOrphanReport:
        metadata = self.journal.list_artifacts(self.workspace_id)
        references = frozenset(
            item[0] for item in self.journal.list_artifact_references(self.workspace_id)
        )
        report = self.filesystem.orphan_report(metadata, referenced_ids=references)
        missing_or_corrupt = []
        for item in metadata:
            if item.state is not ArtifactState.AVAILABLE:
                continue
            try:
                self.filesystem.verify(item)
            except ArtifactIntegrityError as exc:
                missing_or_corrupt.append(
                    ArtifactOrphanCandidate(
                        item.artifact_id,
                        self.filesystem.existing_final_path(item.artifact_id),
                        exc.code.value,
                    )
                )
        if not missing_or_corrupt:
            return report
        return ArtifactOrphanReport((*report.candidates, *missing_or_corrupt))

    def retention_report(self) -> ArtifactRetentionReport:
        metadata = self.journal.list_artifacts(self.workspace_id)
        referenced = frozenset(
            item[0] for item in self.journal.list_artifact_references(self.workspace_id)
        )
        pinned = tuple(
            sorted(
                item.artifact_id for item in metadata if item.retention is ArtifactRetention.PINNED
            )
        )
        candidates = tuple(
            sorted(
                item.artifact_id
                for item in metadata
                if item.artifact_id not in referenced
                and item.retention is ArtifactRetention.STANDARD
            )
        )
        return ArtifactRetentionReport(
            referenced=tuple(sorted(referenced)), pinned=pinned, candidates=candidates
        )

    def _change_retention(self, artifact_id: str, retention: ArtifactRetention) -> ArtifactMetadata:
        current = self.journal.get_artifact(self.workspace_id, artifact_id)
        if current is None:
            raise ArtifactError(ArtifactErrorCode.MISSING, "artifact metadata is missing")
        if current.state is ArtifactState.EXPIRED:
            raise ArtifactError(
                ArtifactErrorCode.MISSING, "snapshot_expired: retired bytes cannot be pinned"
            )
        if current.retention is retention:
            return current
        updated = current.model_copy(
            update={
                "retention": retention,
                "row_version": current.row_version + 1,
                "updated_at": self.clock(),
            }
        )
        return self.journal.save_artifact(
            self.workspace_id, updated, expected_row_version=current.row_version
        )

    def _try_mark(self, metadata: ArtifactMetadata, state: ArtifactState) -> None:
        current = self.journal.get_artifact(self.workspace_id, metadata.artifact_id)
        if (
            current is None
            or current.state is not ArtifactState.AVAILABLE
            and state is not ArtifactState.CORRUPT
        ):
            return
        if current.state is state:
            return
        try:
            updated = current.model_copy(
                update={
                    "state": state,
                    "row_version": current.row_version + 1,
                    "updated_at": self.clock(),
                }
            )
            self.journal.save_artifact(
                self.workspace_id, updated, expected_row_version=current.row_version
            )
        except (StorageError, ArtifactError):
            return

    def _check_fault(self, point: str) -> None:
        if self.faults is not None:
            self.faults.check(point)

    @staticmethod
    def _refuse_secrets(content: bytes) -> None:
        text = content.decode("utf-8", errors="replace")
        refuse_secret_material(text, label="artifact content")

    @classmethod
    def _refuse_unredacted_secrets(cls, content: bytes) -> None:
        text = content.decode("utf-8", errors="replace")
        text = cls._remove_redacted_secret_assignments(text)
        refuse_secret_material(text, label="artifact content")

    @staticmethod
    def _remove_redacted_secret_assignments(text: str) -> str:
        text = _REDACTED_SECRET_ASSIGNMENT.sub("", text)
        return _REDACTED_SECRET_TOKEN.sub("", text)

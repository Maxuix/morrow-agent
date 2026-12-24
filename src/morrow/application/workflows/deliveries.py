"""Explicit Workflow delivery files: confined read, snapshot, marker.

A registered delivery is read once through the same confined workspace
resolver the node's file tools use, published as an ordinary-file Artifact and
described by a server-derived descriptor. The model only names a
workspace-relative path and an optional label; name, MIME, hash, size and
Artifact identity are produced here. Snapshot identities are keyed by the
verified bytes, so a retry reuses the original snapshot and can never mix one
attempt's descriptor with another attempt's content. The submission marker is
written last, so an interrupted submission never exposes a half delivery.
"""

from __future__ import annotations

from dataclasses import dataclass

from morrow.application.artifacts import ArtifactService
from morrow.application.html_preview import HtmlPreviewBuilder
from morrow.application.workspace_files import media_type_for
from morrow.core.application import ApplicationError
from morrow.core.artifacts import (
    ArtifactError,
    ArtifactErrorCode,
    ArtifactKind,
    ArtifactMetadata,
    ArtifactProvenanceKind,
    ArtifactProvenanceRef,
    ArtifactState,
)
from morrow.core.domain import canonical_json_bytes, sha256_digest
from morrow.core.workflows.contracts import (
    DELIVERY_FILE_MAX_BYTES,
    DELIVERY_MARKER_MAX_BYTES,
    DELIVERY_TOTAL_MAX_BYTES,
    DeliverableRequest,
    DeliveryDescriptor,
    DeliveryResource,
    NodeSubmissionMarker,
    node_submission_artifact_id,
)
from morrow.services.files import LocalFileError, WorkspaceFileService

_HTML_SUFFIXES = frozenset({"html", "htm"})
_MARKER_EXCERPT = "structured node result submission"


class DeliveryError(RuntimeError):
    """Bounded delivery failure; its message is safe for a Tool receipt."""


def delivery_artifact_id(node_run_id: str, slot: str, path: str, sha256: str) -> str:
    """Content-and-slot addressed identity of one delivery snapshot.

    The verified bytes are part of the identity: an identical retry reuses the
    same Artifact, while changed bytes publish a fresh snapshot instead of
    overwriting the previous one.
    """

    identity = [node_run_id, "delivery", slot, path, sha256]
    return "art_" + sha256_digest(canonical_json_bytes(identity))[:32]


def file_name_for(path: str) -> str:
    return path.rsplit("/", 1)[-1] or path


def is_html_path(path: str) -> bool:
    name = file_name_for(path)
    suffix = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return suffix in _HTML_SUFFIXES


@dataclass(frozen=True)
class DeliveryRead:
    """One verified in-memory read, with its captured static dependencies."""

    slot: str
    path: str
    name: str
    #: Optional display label the model registered for this entry.
    label: str | None = None
    mime: str = "application/octet-stream"
    content: bytes = b""
    resources: tuple[DeliveryRead, ...] = ()
    limitations: tuple[str, ...] = ()

    @property
    def all_files(self) -> tuple[DeliveryRead, ...]:
        return (self, *self.resources)


class WorkflowDeliveryReader:
    """Bounded, workspace-confined read of every explicitly registered file."""

    def __init__(
        self, files: WorkspaceFileService, *, workspace_id: str, authorize_read=None
    ) -> None:
        self.workspace_id = workspace_id
        self.authorize_read = authorize_read
        self.files = files

    def read_all(
        self, requests_by_slot: dict[str, tuple[DeliverableRequest, ...]]
    ) -> tuple[DeliveryRead, ...]:
        reads: list[DeliveryRead] = []
        total = 0
        for slot in sorted(requests_by_slot):
            for request in requests_by_slot[slot]:
                read = self._read(slot, request)
                for item in read.all_files:
                    if len(item.content) > DELIVERY_FILE_MAX_BYTES:
                        raise DeliveryError(f"{item.path} 超过单文件 20 MiB 交付上限")
                    total += len(item.content)
                if total > DELIVERY_TOTAL_MAX_BYTES:
                    raise DeliveryError("本次登记的文件总字节超过 20 MiB 上限")
                reads.append(read)
        return tuple(reads)

    def _read(self, slot: str, request: DeliverableRequest) -> DeliveryRead:
        if is_html_path(request.path):
            return self._read_html(slot, request)
        try:
            resolved = self.files.resolver.resolve_file(request.path)
        except LocalFileError as exc:
            raise DeliveryError(f"{request.path} 不可交付：{exc.message}") from None
        if resolved.kind != "file":
            raise DeliveryError(f"{request.path} 不是普通文件，无法交付")
        raw = self._read_bytes(resolved.target, resolved.relative_path)
        return DeliveryRead(
            slot=slot,
            path=resolved.relative_path,
            name=file_name_for(resolved.relative_path),
            label=request.label,
            mime=media_type_for(resolved.relative_path),
            content=raw,
        )

    def _read_html(self, slot: str, request: DeliverableRequest) -> DeliveryRead:
        """The entry plus its bounded static local collection, captured once."""

        path = request.path
        builder = HtmlPreviewBuilder(self.files, workspace_id=self.workspace_id)
        try:
            bundle = builder.build(path, authorize_read=self.authorize_read)
        except ApplicationError as exc:
            raise DeliveryError(f"{path} 的静态依赖集合无法构建：{exc.message}") from None
        entry = bundle.file(bundle.entry_path)
        if entry is None:
            raise DeliveryError(f"{path} 的交付入口不可读取")
        resources = tuple(
            DeliveryRead(
                slot=slot,
                path=item.path,
                name=file_name_for(item.path),
                mime=media_type_for(item.path),
                content=item.content,
            )
            for item in bundle.files
            if item.path != bundle.entry_path
        )
        return DeliveryRead(
            slot=slot,
            path=entry.path,
            name=file_name_for(entry.path),
            label=request.label,
            mime=media_type_for(entry.path),
            content=entry.content,
            resources=resources,
            limitations=bundle.missing[:64],
        )

    def _read_bytes(self, target, path: str) -> bytes:
        if self.authorize_read is not None:
            self.authorize_read(path)
        try:
            return self.files.read_resolved_bytes(target, max_bytes=DELIVERY_FILE_MAX_BYTES)
        except LocalFileError as exc:
            raise DeliveryError(f"{path} 不可交付：{exc.message}") from None


def describe_deliveries(
    reads: tuple[DeliveryRead, ...], *, node_run_id: str
) -> tuple[DeliveryDescriptor, ...]:
    """Derive the marker before publishing any bytes."""

    def resource(item):
        digest = sha256_digest(item.content)
        artifact_id = delivery_artifact_id(node_run_id, item.slot, item.path, digest)
        return DeliveryResource(
            path=item.path,
            artifact_id=artifact_id,
            sha256=digest,
            byte_size=len(item.content),
        )

    return tuple(
        DeliveryDescriptor(
            **resource(read).model_dump(),
            slot=read.slot,
            name=read.name,
            label=read.label,
            mime=read.mime,
            resources=tuple(resource(item) for item in read.resources),
            limitations=read.limitations,
        )
        for read in reads
    )


def publish_delivery_snapshots(
    artifacts: ArtifactService,
    reads: tuple[DeliveryRead, ...],
    descriptors: tuple[DeliveryDescriptor, ...],
    *,
    session_id: str,
    task_run_id: str,
    tool_execution_id: str | None,
) -> None:
    for read, descriptor in zip(reads, descriptors, strict=True):
        for item, snapshot in zip(read.all_files, (descriptor, *descriptor.resources), strict=True):
            _ensure_snapshot(
                artifacts,
                item,
                artifact_id=snapshot.artifact_id,
                session_id=session_id,
                task_run_id=task_run_id,
                tool_execution_id=tool_execution_id,
            )


@dataclass(frozen=True)
class RunDelivery:
    """One delivery a run exports, resolved along its verified source chain."""

    node_id: str
    output_slot: str
    descriptor: DeliveryDescriptor
    producer_node_run_id: str
    inherited: bool


def resolve_run_deliveries(
    view, *, artifacts: ArtifactService, mark_integrity: bool = True
) -> tuple[RunDelivery, ...]:
    """Only the declared, exported slots of one run view, in declared order.

    The chain stays frozen revision -> effective output -> the real producer
    node run -> that node's verified submission marker. A missing or incomplete
    marker contributes nothing, and a registered file under a slot the revision
    does not export never enters this list.
    """

    required = [(ref.node_id, ref.output_slot) for ref in view.revision.required_outputs]
    order = {key: index for index, key in enumerate(required)}
    resolved: list[RunDelivery] = []
    for output in view.effective_outputs:
        key = (output.node_id, output.output_slot)
        if key not in order:
            continue
        artifact = output.artifact
        if artifact is None or artifact.producer_node_run_id is None:
            continue
        try:
            marker = read_submission_marker(
                artifacts, node_run_id=artifact.producer_node_run_id, mark_integrity=mark_integrity
            )
        except ArtifactError:
            continue
        if marker is None:
            continue
        for descriptor in marker.deliverables:
            if descriptor.slot != output.output_slot:
                continue
            resolved.append(
                RunDelivery(
                    node_id=output.node_id,
                    output_slot=output.output_slot,
                    descriptor=descriptor,
                    producer_node_run_id=artifact.producer_node_run_id,
                    inherited=output.inherited,
                )
            )
    resolved.sort(key=lambda item: (order[(item.node_id, item.output_slot)], item.descriptor.path))
    return tuple(resolved)


def _delivery_provenance(tool_execution_id: str) -> ArtifactProvenanceRef:
    return ArtifactProvenanceRef(
        kind=ArtifactProvenanceKind.TOOL_EXECUTION,
        reference_id=tool_execution_id,
        role="delivery_submission",
    )


def _ensure_snapshot(
    artifacts: ArtifactService,
    read: DeliveryRead,
    *,
    artifact_id: str,
    session_id: str,
    task_run_id: str,
    tool_execution_id: str | None,
) -> ArtifactMetadata:
    """Idempotent publish of one immutable byte-exact snapshot."""

    provenance = (_delivery_provenance(tool_execution_id),) if tool_execution_id else ()
    prior = artifacts.get(artifact_id)
    try:
        if prior is None:
            return artifacts.publish_bytes(
                read.content,
                kind=ArtifactKind.DELIVERABLE,
                session_id=session_id,
                task_run_id=task_run_id,
                provenance_refs=provenance,
                excerpt=f"交付文件 {read.name}"[:128],
                artifact_id=artifact_id,
            )
        if (prior.kind, prior.session_id, prior.task_run_id) != (
            ArtifactKind.DELIVERABLE,
            session_id,
            task_run_id,
        ) or any(ref not in prior.provenance_refs for ref in provenance):
            raise DeliveryError(f"{read.path} 的交付快照归属冲突")
        if prior.state is ArtifactState.STAGING:
            recovered = artifacts.finalize_staging(artifact_id)
            if recovered.state is ArtifactState.STAGING:
                recovered = artifacts.restore_staging_bytes(read.content, artifact_id=artifact_id)
            if recovered.state is not ArtifactState.AVAILABLE:
                raise DeliveryError("交付快照未能完成发布，请重试")
            prior = recovered
        if prior.state is not ArtifactState.AVAILABLE:
            raise DeliveryError(f"{read.path} 的交付快照已不可用")
        if prior.sha256 != sha256_digest(read.content) or prior.byte_size != len(read.content):
            raise DeliveryError(f"{read.path} 的交付快照与已发布字节不一致")
        artifacts.read(artifact_id, max_bytes=prior.byte_size)
    except ArtifactError as exc:
        if exc.code is ArtifactErrorCode.CONFLICT:
            raise DeliveryError(f"{read.path} 的交付快照与已发布内容冲突") from None
        raise DeliveryError(exc.message) from None
    return prior


def delivery_matches_node(item, node, marker):
    if (
        item.kind is not ArtifactKind.DELIVERABLE
        or item.producer_node_run_id is not None
        or item.output_slot is not None
        or (item.session_id, item.task_run_id)
        != (node.conversation_session_id, node.leaf_task_run_id)
    ):
        return False
    return marker.tool_execution_id is None or (
        _delivery_provenance(marker.tool_execution_id) in item.provenance_refs
    )


async def read_submission_marker_async(artifacts: ArtifactService, *, node_run_id: str):
    metadata = artifacts.get(node_submission_artifact_id(node_run_id))
    if metadata is None or metadata.state is not ArtifactState.AVAILABLE:
        return None
    try:
        raw = (
            await artifacts.read_async(
                metadata.artifact_id, max_bytes=metadata.byte_size, mark_integrity=False
            )
        ).content
    except ArtifactError:
        return None
    return _parse_submission_marker(raw)


def read_submission_marker(
    artifacts: ArtifactService, *, node_run_id: str, mark_integrity: bool = True
):
    """The one completed submission of a NodeRun, or None while incomplete."""

    metadata = artifacts.get(node_submission_artifact_id(node_run_id))
    if metadata is None or metadata.state is not ArtifactState.AVAILABLE:
        return None
    raw = artifacts.read(
        metadata.artifact_id, max_bytes=metadata.byte_size, mark_integrity=mark_integrity
    ).content
    return _parse_submission_marker(raw)


def _parse_submission_marker(raw):
    try:
        return NodeSubmissionMarker.model_validate_json(raw)
    except ValueError:
        return None


def marker_payload(marker: NodeSubmissionMarker) -> bytes:
    body = marker.model_dump(mode="json")
    payload = canonical_json_bytes(body)
    if len(payload) > DELIVERY_MARKER_MAX_BYTES:
        raise DeliveryError("提交记录超过其大小上限")
    return payload


def write_submission_marker(
    artifacts: ArtifactService,
    payload: bytes,
    *,
    node_run_id: str,
    session_id: str,
    task_run_id: str,
) -> ArtifactMetadata:
    artifact_id = node_submission_artifact_id(node_run_id)
    try:
        prior = artifacts.get(artifact_id)
        if prior is not None and prior.state is ArtifactState.STAGING:
            if (prior.session_id, prior.task_run_id, prior.kind) != (
                session_id,
                task_run_id,
                ArtifactKind.TASK_SUMMARY,
            ):
                raise DeliveryError("提交记录的归属冲突")
            recovered = artifacts.restore_staging_bytes(payload, artifact_id=artifact_id)
            if recovered.state is not ArtifactState.AVAILABLE:
                raise DeliveryError("提交记录未能完成发布，请重试")
            return recovered
        return artifacts.publish_bytes(
            payload,
            kind=ArtifactKind.TASK_SUMMARY,
            session_id=session_id,
            task_run_id=task_run_id,
            artifact_id=artifact_id,
            excerpt=_MARKER_EXCERPT,
        )
    except ArtifactError as exc:
        if exc.code is ArtifactErrorCode.CONFLICT:
            raise DeliveryError("该节点已有冲突的提交记录") from None
        raise DeliveryError(exc.message) from None

"""Bounded request provenance and explicit project-context revision lineage."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import Field, model_validator

from morrow.core.context_sources import ContextSource
from morrow.core.domain import canonical_json_bytes, sha256_digest
from morrow.core.models import ProtocolModel
from morrow.core.project_context import InstructionBinding, InstructionDiagnostic, InstructionTarget
from morrow.core.prompt import PromptProfileEvidence, PromptProjection

CONTEXT_MANIFEST_MAX_BYTES = 64 * 1024
CONTEXT_MANIFEST_MAX_ENTRIES = 256


def snapshot_prompt_evidence(snapshot) -> PromptProfileEvidence:
    return PromptProfileEvidence(
        profile_id=snapshot.prompt_profile_id,
        profile_version=snapshot.prompt_profile_version,
        profile_digest=snapshot.prompt_profile_digest,
        role_prompt_digest=snapshot.role_prompt_digest,
        project_instruction_resolver_version=snapshot.project_instruction_resolver_version,
        project_instruction_sources=snapshot.project_instruction_sources,
        project_instruction_selection_digest=snapshot.project_instruction_selection_digest,
    )


class ScopedTarget(InstructionTarget):
    origin: Literal["explicit", "tool", "snippet", "directory_hint", "recovery"]
    ordinal: int = Field(ge=0)


class ContextRevision(ProtocolModel):
    agent_run_id: str = Field(min_length=1, max_length=128)
    number: int = Field(ge=1)
    previous_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    parent_run_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    admission_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    selection_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    reason: Literal[
        "initial", "path_activation", "source_changed", "source_deleted", "source_added", "resume"
    ]
    targets: tuple[ScopedTarget, ...] = Field(max_length=128)
    bindings: tuple[InstructionBinding, ...] = Field(max_length=32)
    diagnostics: tuple[InstructionDiagnostic, ...] = Field(default=(), max_length=128)
    omitted_diagnostic_count: int = Field(default=0, ge=0)
    coverage: Literal["complete", "partial", "unknown"]
    unknown_access_count: int = Field(default=0, ge=0)
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def consistent(self) -> ContextRevision:
        if (self.number == 1) != (self.previous_digest is None):
            raise ValueError("project context revision predecessor is invalid")
        if len({target.path for target in self.targets}) != len(self.targets):
            raise ValueError("project context targets must be unique")
        partial = any(not diagnostic.scope_complete for diagnostic in self.diagnostics)
        expected = "partial" if partial else "unknown" if self.unknown_access_count else "complete"
        if self.coverage != expected:
            raise ValueError("project context coverage disagrees with diagnostics")
        if self.digest != sha256_digest(
            canonical_json_bytes(self.model_dump(mode="json", exclude={"digest"}))
        ):
            raise ValueError("project context revision digest is invalid")
        return self

    @classmethod
    def create(cls, **values) -> ContextRevision:
        unchecked = cls.model_construct(digest="0" * 64, **values)
        raw = unchecked.model_dump(mode="json", exclude={"digest"}, warnings=False)
        return cls.model_validate({**raw, "digest": sha256_digest(canonical_json_bytes(raw))})


class RuleManifestSource(ProtocolModel):
    kind: Literal["project_instruction"] = "project_instruction"
    reference_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    state: Literal["included"] = "included"


class ContextManifest(ProtocolModel):
    schema_version: Literal[2]
    model_request_id: str | None = None
    agent_run_id: str
    revision: ContextRevision
    sources: tuple[RuleManifestSource | ContextSource, ...] = Field(
        max_length=CONTEXT_MANIFEST_MAX_ENTRIES
    )
    estimated_context_tokens: int = Field(ge=0)
    estimator: str = Field(min_length=1, max_length=64)
    compaction_boundary: int = Field(ge=0)
    omitted_count: int = Field(default=0, ge=0)
    coverage_scope: Literal["request"]

    @model_validator(mode="after")
    def bounded(self) -> ContextManifest:
        if self.agent_run_id != self.revision.agent_run_id:
            raise ValueError("context manifest belongs to another run")
        payload = self.model_dump(mode="json")
        if self.model_request_id is None:
            payload["model_request_id"] = "mreq_" + "0" * 123
        payload["omitted_count"] = max(self.omitted_count, 2**31 - 1)
        if len(canonical_json_bytes(payload)) > CONTEXT_MANIFEST_MAX_BYTES:
            raise ValueError("context manifest exceeds its metadata budget")
        rule_sources = [source for source in self.sources if isinstance(source, RuleManifestSource)]
        if len({source.reference_digest for source in rule_sources}) != len(rule_sources):
            raise ValueError("context manifest sources must be unique")
        return self

    def verify_evidence(self, evidence: PromptProfileEvidence) -> None:
        if self.revision.selection_digest != evidence.project_instruction_selection_digest:
            raise ValueError("manifest selection differs from request evidence")
        refs = evidence.project_instruction_sources
        if tuple(
            source.reference_digest
            for source in self.sources
            if isinstance(source, RuleManifestSource)
        ) != tuple(ref.digest for ref in refs):
            raise ValueError("manifest sources differ from request evidence")
        if tuple(binding.reference_digest for binding in self.revision.bindings) != tuple(
            ref.digest for ref in refs
        ):
            raise ValueError("manifest bindings differ from request evidence")
        if any(
            (binding.path, binding.scope) != (ref.path, ref.scope)
            for binding, ref in zip(self.revision.bindings, refs, strict=True)
        ):
            raise ValueError("manifest binding scope differs from request evidence")
        known = {target.path for target in self.revision.targets}
        if any(set(binding.targets) - known for binding in self.revision.bindings):
            raise ValueError("manifest binding has unknown targets")


def verify_context_request_chain(snapshot, requests, *, previous=None) -> None:
    """Read-only audit shared by admission, recovery and doctor; no disk reconstruction."""
    anchor = snapshot_prompt_evidence(snapshot)
    anchor_digest = sha256_digest(canonical_json_bytes(anchor.model_dump(mode="json")))
    excluded = {"project_instruction_sources", "project_instruction_selection_digest"}
    frozen_policy = anchor.model_dump(mode="json", exclude=excluded)
    for request in requests:
        manifest = request.context_manifest
        if manifest is None:
            continue
        revision = manifest.revision
        if (
            revision.admission_digest != anchor_digest
            or request.prompt_evidence.model_dump(mode="json", exclude=excluded) != frozen_policy
        ):
            raise ValueError("request context admission anchor/policy differs")
        manifest.verify_evidence(request.prompt_evidence)
        preferences = {
            item.preference_id: str(item.revision) for item in snapshot.frozen_preferences
        }
        for source in manifest.sources:
            if not isinstance(source, ContextSource) or source.state != "included":
                continue
            if (
                source.kind == "knowledge"
                and snapshot.memory_selection_id not in source.evidence_refs
            ):
                raise ValueError("request Knowledge source is not frozen")
            if source.kind == "skill" and not (
                set(source.evidence_refs).intersection(snapshot.skill_context_ids)
                and set(source.evidence_refs).intersection(snapshot.skill_selection_ids)
            ):
                raise ValueError("request Skill source is not frozen")
            if source.kind == "preference" and preferences.get(source.source_id) != source.version:
                raise ValueError("request Preference source is not frozen")
            if source.kind == "prompt_profile" and (
                source.source_id,
                source.version,
                source.content_sha256,
            ) != (anchor.profile_id, anchor.profile_version, anchor.profile_digest):
                raise ValueError("request prompt source is not frozen")
            if source.kind == "role" and source.content_sha256 != anchor.role_prompt_digest:
                raise ValueError("request role source is not frozen")
        if previous is None:
            valid = revision.number == 1 and revision.previous_digest is None
        else:
            valid = revision == previous or (
                revision.number == previous.number + 1
                and revision.previous_digest == previous.digest
            )
            valid = valid and revision.parent_run_digest == previous.parent_run_digest
        if not valid:
            raise ValueError("request context revision lineage differs")
        previous = revision


@dataclass
class ScopedContextState:
    """Process-local application projection; never an additional history writer."""

    agent_run_id: str
    admission_evidence: PromptProfileEvidence
    projection: PromptProjection
    revision: ContextRevision
    last_admitted: ContextRevision | None = None
    advertised_evidence: PromptProfileEvidence | None = None
    force_resume: bool = False
    scope_error: bool = False

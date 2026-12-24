"""Deterministic ancestor-chain project instructions over confined workspace paths."""

from __future__ import annotations

import unicodedata
import warnings
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from morrow.adapters.local.filesystem import FileSystemAdapter, FileSystemReadError
from morrow.core.domain import sha256_digest
from morrow.core.project_context import (
    InstructionBinding,
    InstructionDiagnostic,
    InstructionTarget,
    instruction_path,
)
from morrow.core.prompt import (
    PROMPT_MAX_PROJECT_SOURCE_BYTES,
    PROMPT_MAX_PROJECT_SOURCES,
    PROMPT_MAX_PROJECT_TOTAL_BYTES,
    PROMPT_TOKEN_PATTERN,
    ProjectInstructionContent,
    ProjectInstructionSourceRef,
    PromptProfileEvidence,
    project_source_metadata_digest,
    project_source_selection_digest,
)
from morrow.services.files import LocalFileError, WorkspacePathResolver

PROJECT_INSTRUCTION_SOURCE_VERSION = "v1"
PROJECT_INSTRUCTION_RESOLVER_VERSION = "v2"
PROJECT_INSTRUCTION_RESOLVER_VERSIONS = (PROJECT_INSTRUCTION_RESOLVER_VERSION,)
DEFAULT_PROJECT_INSTRUCTION_FILENAMES = ("AGENTS.override.md", "AGENTS.md", "CLAUDE.md")
PROJECT_INSTRUCTION_MAX_TOTAL_BYTES = PROMPT_MAX_PROJECT_TOTAL_BYTES


class ProjectInstructionError(ValueError):
    """Stable selection/recovery error without filesystem exception details."""

    def __init__(self, code: str, *, path: str | None = None, scope: str | None = None) -> None:
        self.code = code
        self.path = path
        self.scope = scope
        super().__init__(code)

    @property
    def diagnostic(self) -> dict[str, str]:
        value = {"code": self.code}
        if self.path is not None:
            value["path"] = self.path
        if self.scope is not None:
            value["scope"] = self.scope
        return value


@dataclass(frozen=True, slots=True)
class ProjectInstructionResolution:
    """Bodies and selection diagnostics for one process-local prompt projection."""

    sources: tuple[ProjectInstructionContent, ...]
    resolver_version: str = PROJECT_INSTRUCTION_RESOLVER_VERSION
    selection_digest: str = field(default_factory=lambda: project_source_selection_digest([]))
    bindings: tuple[InstructionBinding, ...] = ()
    diagnostics: tuple[InstructionDiagnostic, ...] = ()
    targets: tuple[InstructionTarget, ...] = ()

    def __post_init__(self) -> None:
        if self.resolver_version not in PROJECT_INSTRUCTION_RESOLVER_VERSIONS:
            raise ValueError("unsupported project instruction resolver version")
        if self.selection_digest != project_source_selection_digest(list(self.references)):
            raise ValueError("project instruction selection digest is invalid")

    @property
    def references(self) -> tuple[ProjectInstructionSourceRef, ...]:
        return tuple(item.reference for item in self.sources)

    @property
    def complete(self) -> bool:
        return all(item.scope_complete for item in self.diagnostics)

    @property
    def incomplete_targets(self) -> tuple[str, ...]:
        return tuple(
            sorted(
                {
                    target
                    for item in self.diagnostics
                    if not item.scope_complete
                    for target in item.targets
                }
            )
        )

    @property
    def rendered_block(self) -> str:
        return render_project_instruction_block(self.sources, bindings=self.bindings)


class ProjectInstructionResolver:
    """Select only root-to-target chains; never scan descendants or execute project text."""

    def __init__(
        self,
        workspace_root: Path,
        *,
        filenames: Sequence[str] = DEFAULT_PROJECT_INSTRUCTION_FILENAMES,
        max_sources: int = PROMPT_MAX_PROJECT_SOURCES,
        max_file_bytes: int = PROMPT_MAX_PROJECT_SOURCE_BYTES,
        max_total_bytes: int = PROJECT_INSTRUCTION_MAX_TOTAL_BYTES,
        filesystem: FileSystemAdapter | None = None,
    ) -> None:
        try:
            self.paths = WorkspacePathResolver(workspace_root)
        except (LocalFileError, OSError, RuntimeError, ValueError) as exc:
            raise ProjectInstructionError("workspace_unavailable") from exc
        self.root = self.paths.root
        self.filesystem = filesystem or FileSystemAdapter()
        self.filenames = _unique_names(filenames)
        self.max_sources = _limit(max_sources, PROMPT_MAX_PROJECT_SOURCES)
        self.max_file_bytes = _limit(max_file_bytes, PROMPT_MAX_PROJECT_SOURCE_BYTES)
        self.max_total_bytes = _limit(max_total_bytes, PROMPT_MAX_PROJECT_TOTAL_BYTES)
        self.live_allowed = lambda: True
        self.root_snapshot = None

    @property
    def version(self) -> str:
        return PROJECT_INSTRUCTION_RESOLVER_VERSION

    def resolve(self) -> ProjectInstructionResolution:
        return self.resolve_for_paths(())

    def resolve_for_paths(
        self, paths: Sequence[str | InstructionTarget]
    ) -> ProjectInstructionResolution:
        if not self.live_allowed():
            if self.root_snapshot is None:
                raise ProjectInstructionError("workspace_unavailable")
            return self.root_snapshot
        if not paths:
            return self.capture_root()
        return self._resolve_paths(paths)

    def capture_root(self) -> ProjectInstructionResolution:
        self.root_snapshot = self._resolve_paths(())
        return self.root_snapshot

    def _resolve_paths(
        self, paths: Sequence[str | InstructionTarget]
    ) -> ProjectInstructionResolution:
        if isinstance(paths, (str, bytes)):
            raise ValueError("project instruction targets must be a sequence of paths")
        diagnostics: list[InstructionDiagnostic] = []
        targets: dict[str, InstructionTarget] = {}
        scopes: dict[str, set[str]] = {".": set()}
        for index, value in enumerate(paths):
            try:
                target = (
                    value if isinstance(value, InstructionTarget) else InstructionTarget(path=value)
                )
            except ValueError:
                diagnostics.append(
                    InstructionDiagnostic(
                        code="invalid_path", input_index=index, scope_complete=False
                    )
                )
                continue
            scopes["."].add(target.path)
            try:
                directory = self._target_directory(target)
            except LocalFileError as exc:
                diagnostics.append(
                    InstructionDiagnostic(
                        code=_path_code(exc),
                        path=target.path,
                        targets=(target.path,),
                        input_index=index,
                        scope_complete=False,
                    )
                )
                continue
            except RuntimeError:
                diagnostics.append(
                    InstructionDiagnostic(
                        code="invalid_path",
                        path=target.path,
                        targets=(target.path,),
                        input_index=index,
                        scope_complete=False,
                    )
                )
                continue
            targets[target.path] = target
            for scope in _ancestors(directory):
                scopes.setdefault(scope, set()).add(target.path)
        if not paths:
            targets["."] = InstructionTarget(path=".", kind="directory")
            scopes["."].add(".")
        if not scopes["."]:
            scopes["."].add(".")
        sources: list[ProjectInstructionContent] = []
        bindings: list[InstructionBinding] = []
        cache: dict[Path, bytes] = {}
        total_bytes = 0
        for scope in sorted(scopes, key=lambda value: (_depth(value), value)):
            affected = tuple(sorted(scopes[scope]))
            source, canonical, notes = self._load_scope(scope, affected, cache)
            diagnostics.extend(notes)
            if source is None:
                continue
            code = None
            if len(sources) >= self.max_sources:
                code = "source_count_exceeded"
            elif total_bytes + source.reference.byte_count > self.max_total_bytes:
                code = "total_bytes_exceeded"
            if code is not None:
                diagnostics.append(
                    InstructionDiagnostic(
                        code=code,
                        path=source.reference.path,
                        scope=scope,
                        targets=affected,
                        scope_complete=False,
                    )
                )
                continue
            sources.append(source)
            total_bytes += source.reference.byte_count
            bindings.append(
                InstructionBinding(
                    path=source.reference.path,
                    scope=scope,
                    reference_digest=source.reference.digest,
                    canonical_path=canonical,
                    targets=affected,
                    reason="root_rule" if scope == "." else "target_ancestor",
                )
            )
        return ProjectInstructionResolution(
            sources=tuple(sources),
            selection_digest=project_source_selection_digest([item.reference for item in sources]),
            bindings=tuple(bindings),
            diagnostics=tuple(diagnostics),
            targets=tuple(targets[path] for path in sorted(targets)),
        )

    def rehydrate(
        self,
        references: Sequence[ProjectInstructionSourceRef] | PromptProfileEvidence,
        *,
        expected_selection_digest: str | None = None,
        expected_resolver_version: str | None = None,
        paths: Sequence[str | InstructionTarget] | None = None,
    ) -> ProjectInstructionResolution:
        """Read versions explicitly; changed bodies still require M2 revision lineage."""
        if isinstance(references, PromptProfileEvidence):
            expected_resolver_version = references.project_instruction_resolver_version
            expected_selection_digest = references.project_instruction_selection_digest
            references = references.project_instruction_sources
        version = expected_resolver_version or self.version
        if version not in PROJECT_INSTRUCTION_RESOLVER_VERSIONS:
            raise ProjectInstructionError("unsupported_resolver_version")
        if (
            expected_selection_digest is not None
            and expected_selection_digest != project_source_selection_digest(list(references))
        ):
            raise ProjectInstructionError("invalid_selection_evidence")
        if paths is None and any(ref.scope != "." for ref in references):
            # Source scopes cannot reconstruct the original accessed files. M2 owns durable scope.
            raise ProjectInstructionError("scope_restore_required")
        return self.resolve_for_paths(paths or ())

    def _target_directory(self, target: InstructionTarget) -> str:
        try:
            resolved = self.paths.resolve_existing(target.path)
        except LocalFileError as exc:
            if exc.code != "not_found":
                raise
            # Reuse the existing mutation walk to validate every existing parent of a new path.
            self.paths.resolve_mutation(target.path)
            return (
                target.path
                if target.kind == "directory"
                else str(PurePosixPath(target.path).parent)
            )
        if target.kind == "directory":
            self.paths.resolve_directory(target.path)
            return target.path
        if resolved.kind == "directory" and target.kind == "auto":
            return target.path
        self.paths.resolve_file(target.path)
        return str(PurePosixPath(target.path).parent)

    def _load_scope(
        self, scope: str, targets: tuple[str, ...], cache: dict[Path, bytes]
    ) -> tuple[ProjectInstructionContent | None, str | None, list[InstructionDiagnostic]]:
        notes: list[InstructionDiagnostic] = []
        selected: ProjectInstructionContent | None = None
        canonical: str | None = None
        for filename in self.filenames:
            relative = filename if scope == "." else f"{scope}/{filename}"
            try:
                instruction_path(relative)
                resolved = self.paths.resolve_existing(relative)
            except ValueError:
                notes.append(
                    InstructionDiagnostic(
                        code="invalid_path", scope=scope, targets=targets, scope_complete=False
                    )
                )
                continue
            except LocalFileError as exc:
                if exc.code == "not_found":
                    continue
                notes.append(
                    InstructionDiagnostic(
                        code=_path_code(exc),
                        path=relative,
                        scope=scope,
                        targets=targets,
                        scope_complete=False,
                    )
                )
                continue
            except RuntimeError:
                notes.append(
                    InstructionDiagnostic(
                        code="invalid_path",
                        path=relative,
                        scope=scope,
                        targets=targets,
                        scope_complete=False,
                    )
                )
                continue
            if selected is not None:
                notes.append(
                    InstructionDiagnostic(
                        code="candidate_lower_priority",
                        path=relative,
                        scope=scope,
                        targets=targets,
                        scope_complete=True,
                        selected_path=selected.reference.path,
                    )
                )
                continue
            if resolved.kind not in {"file", "symlink_file"}:
                code = "candidate_not_regular"
            else:
                try:
                    canonical = InstructionBinding.valid_canonical_path(
                        resolved.target.relative_to(self.root).as_posix()
                    )
                except ValueError:
                    notes.append(
                        InstructionDiagnostic(
                            code="invalid_path",
                            path=relative,
                            scope=scope,
                            targets=targets,
                            scope_complete=False,
                        )
                    )
                    continue
                try:
                    raw = cache.get(resolved.target)
                    if raw is None:
                        raw = self.filesystem.read_bytes(
                            resolved.target, max_bytes=self.max_file_bytes
                        )
                    text = raw.decode("utf-8", errors="strict")
                    if _has_control_text(text):
                        code = "candidate_control_text"
                    else:
                        text = unicodedata.normalize("NFC", text)
                        code = (
                            "candidate_too_large"
                            if len(text.encode("utf-8")) > self.max_file_bytes
                            else None
                        )
                except UnicodeDecodeError:
                    code = "candidate_invalid_utf8"
                except (FileSystemReadError, LocalFileError) as exc:
                    code = (
                        "candidate_too_large"
                        if exc.code == "file_too_large"
                        else "candidate_unreadable"
                    )
                except OSError:
                    code = "candidate_unreadable"
                if code is None:
                    # Keep request-local alias dedup bounded even for an oversized target set.
                    if len(cache) < self.max_sources:
                        cache[resolved.target] = raw
                    metadata = {
                        "source_id": filename,
                        "version": PROJECT_INSTRUCTION_SOURCE_VERSION,
                        "path": relative,
                        "scope": scope,
                        "content_sha256": sha256_digest(text.encode("utf-8")),
                        "byte_count": len(text.encode("utf-8")),
                    }
                    selected = ProjectInstructionContent(
                        reference=ProjectInstructionSourceRef(
                            **metadata, digest=project_source_metadata_digest(metadata)
                        ),
                        text=text,
                    )
                    continue
            notes.append(
                InstructionDiagnostic(
                    code=code, path=relative, scope=scope, targets=targets, scope_complete=False
                )
            )
            _warn_skip(relative, code)
        if selected is not None:
            notes = [
                note.model_copy(
                    update={"scope_complete": True, "selected_path": selected.reference.path}
                )
                for note in notes
            ]
        return selected, canonical, notes


def _ancestors(directory: str) -> tuple[str, ...]:
    parts = () if directory == "." else PurePosixPath(directory).parts
    return (".", *("/".join(parts[:index]) for index in range(1, len(parts) + 1)))


def _depth(scope: str) -> int:
    return 0 if scope == "." else len(scope.split("/"))


def _path_code(error: LocalFileError) -> str:
    if error.code == "invalid_target":
        return "invalid_path"
    return (
        error.code
        if error.code
        in {"invalid_path", "outside_workspace", "symlink_not_allowed", "protected_resource"}
        else "candidate_unreadable"
    )


def _limit(value: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("project instruction limits must be nonnegative integers")
    return min(value, maximum)


def _has_control_text(text: str) -> bool:
    return any(
        unicodedata.category(char) in {"Cc", "Cf"} and char not in {"\t", "\n", "\r"}
        for char in text
    )


def project_instruction_selection_digest(references: Sequence[ProjectInstructionSourceRef]) -> str:
    return project_source_selection_digest(list(references))


def render_project_instruction_block(
    sources: Sequence[ProjectInstructionContent], *, bindings: Sequence[InstructionBinding] = ()
) -> str:
    by_path = {item.path: item for item in bindings}
    blocks = []
    for item in sources:
        binding = by_path.get(item.reference.path)
        targets = f"; targets={','.join(binding.targets)}" if binding is not None else ""
        blocks.append(
            f"[scope={item.reference.scope}; source={item.reference.path}{targets}]\n{item.text}"
        )
    return "以下是当前工作目录的项目指令：\n" + "\n".join(blocks)


def _unique_names(values: Sequence[str]) -> tuple[str, ...]:
    names: list[str] = []
    for value in values:
        if (
            not isinstance(value, str)
            or len(value) > 64
            or not PROMPT_TOKEN_PATTERN.fullmatch(value)
        ):
            raise ValueError("project instruction filename is invalid")
        if value not in names:
            names.append(value)
    if not names:
        raise ValueError("at least one project instruction filename is required")
    return tuple(names)


def _warn_skip(filename: str, code: str) -> None:
    reasons = {
        "candidate_not_regular": "not a regular file",
        "candidate_unreadable": "could not be read",
        "candidate_too_large": "exceeds the prompt context limit",
        "candidate_invalid_utf8": "is not UTF-8",
        "candidate_control_text": "contains unsupported control text",
    }
    warnings.warn(
        f"Skipping project instruction {filename}: {reasons.get(code, code)}",
        RuntimeWarning,
        stacklevel=3,
    )


__all__ = [
    "DEFAULT_PROJECT_INSTRUCTION_FILENAMES",
    "PROJECT_INSTRUCTION_MAX_TOTAL_BYTES",
    "PROJECT_INSTRUCTION_RESOLVER_VERSION",
    "PROJECT_INSTRUCTION_RESOLVER_VERSIONS",
    "PROJECT_INSTRUCTION_SOURCE_VERSION",
    "ProjectInstructionError",
    "ProjectInstructionResolution",
    "ProjectInstructionResolver",
    "project_instruction_selection_digest",
    "render_project_instruction_block",
]

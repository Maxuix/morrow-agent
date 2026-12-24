"""Metadata-only contracts for explicit, workspace-scoped instruction selection."""

from __future__ import annotations

import unicodedata
from typing import Literal

from pydantic import ConfigDict, Field, field_validator, model_validator

from morrow.core.local_tools import validate_workspace_relative_path
from morrow.core.models import ProtocolModel


def instruction_path(value: str) -> str:
    value = validate_workspace_relative_path(value)
    if unicodedata.normalize("NFC", value) != value or any(
        unicodedata.category(char) in {"Cc", "Cf"} for char in value
    ):
        raise ValueError("instruction paths must be normalized printable relative paths")
    return value


class ProjectContextModel(ProtocolModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class InstructionTarget(ProjectContextModel):
    """An explicit logical path; missing directories require an explicit directory kind."""

    path: str
    kind: Literal["auto", "file", "directory", "new_file"] = "auto"

    _valid_path = field_validator("path")(instruction_path)


class InstructionBinding(ProjectContextModel):
    """One logical source's applicability, retaining aliases independently of body caches."""

    path: str
    scope: str
    reference_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    canonical_path: str
    targets: tuple[str, ...] = Field(min_length=1)
    reason: Literal["root_rule", "target_ancestor"]

    _valid_paths = field_validator("path", "scope")(instruction_path)

    @field_validator("canonical_path")
    @classmethod
    def valid_canonical_path(cls, value: str) -> str:
        # The actual symlink target spelling may be decomposed Unicode on disk.
        value = validate_workspace_relative_path(value)
        if any(unicodedata.category(char) in {"Cc", "Cf"} for char in value):
            raise ValueError("canonical instruction paths must be printable")
        return value

    @field_validator("targets")
    @classmethod
    def valid_targets(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if values != tuple(sorted(set(values))):
            raise ValueError("instruction targets must be unique and ordered")
        return tuple(instruction_path(value) for value in values)

    @model_validator(mode="after")
    def scoped(self) -> InstructionBinding:
        parent = self.path.rpartition("/")[0] or "."
        if parent != self.scope or self.reason != (
            "root_rule" if self.scope == "." else "target_ancestor"
        ):
            raise ValueError("instruction binding source/scope/reason disagree")
        if self.scope != "." and any(
            target != self.scope and not target.startswith(self.scope + "/")
            for target in self.targets
        ):
            raise ValueError("instruction binding crosses target scope")
        return self


class InstructionDiagnostic(ProjectContextModel):
    """A safe diagnostic, with scope completeness separate from candidate readability."""

    code: Literal[
        "invalid_path",
        "outside_workspace",
        "symlink_not_allowed",
        "protected_resource",
        "candidate_unreadable",
        "candidate_not_regular",
        "candidate_invalid_utf8",
        "candidate_control_text",
        "candidate_too_large",
        "candidate_lower_priority",
        "source_count_exceeded",
        "total_bytes_exceeded",
    ]
    path: str | None = None
    scope: str = "."
    targets: tuple[str, ...] = ()
    input_index: int | None = Field(default=None, ge=0)
    scope_complete: bool
    selected_path: str | None = None

    @field_validator("path", "selected_path")
    @classmethod
    def valid_optional_path(cls, value: str | None) -> str | None:
        return None if value is None else instruction_path(value)

    _valid_scope = field_validator("scope")(instruction_path)

    @field_validator("targets")
    @classmethod
    def valid_targets(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(instruction_path(value) for value in values)

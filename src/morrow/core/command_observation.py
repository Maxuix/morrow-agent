"""Bounded metadata for a declared foreground command observation window."""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator

from morrow.core.models import ProtocolModel

ObservationPath = Annotated[str, Field(min_length=1, max_length=256)]
ObservationPaths = Annotated[tuple[ObservationPath, ...], Field(max_length=32)]


def validate_observation_paths(paths):
    if len(set(paths)) != len(paths):
        raise ValueError("observation paths must be unique")
    for path in paths:
        if any(c in path for c in "\\:*?[]\x00\n\r\t") or path.startswith("/"):
            raise ValueError("observation requires literal workspace-relative file paths")
        if any(part in {"", ".", "..", ".git", ".morrow"} for part in path.split("/")):
            raise ValueError("observation requires ordinary workspace-relative file paths")
    return paths


class ObservedFileState(ProtocolModel):
    kind: Literal["file", "absent", "unknown"]
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    byte_size: int | None = Field(default=None, ge=0, le=1024 * 1024)
    mode: int | None = Field(default=None, ge=0, le=0o7777)
    reason: (
        Literal[
            "unsupported_type",
            "file_budget",
            "total_budget",
            "sensitive_content",
            "unreadable_or_changed",
            "sandbox_scope",
        ]
        | None
    ) = None

    @model_validator(mode="after")
    def consistent(self):
        if self.kind == "file":
            if None in (self.sha256, self.byte_size, self.mode) or self.reason is not None:
                raise ValueError("file observation requires complete metadata")
        elif any(v is not None for v in (self.sha256, self.byte_size, self.mode)):
            raise ValueError("unknown or absent observations cannot contain file metadata")
        elif (self.kind == "unknown") != (self.reason is not None):
            raise ValueError("only unknown observations require an omission reason")
        return self


class ObservedFile(ProtocolModel):
    path: ObservationPath
    before: ObservedFileState
    after: ObservedFileState

    @field_validator("path")
    @classmethod
    def relative(cls, value):
        return validate_observation_paths((value,))[0]


class CommandObservation(ProtocolModel):
    schema_version: Literal[1] = 1
    started_at: datetime
    finished_at: datetime
    files: tuple[ObservedFile, ...] = Field(min_length=1, max_length=32)
    attribution: Literal["execution_window_only"] = "execution_window_only"
    outside_scope: Literal["unobserved"] = "unobserved"
    restore_support: Literal["unsupported"] = "unsupported"
    file_budget: Literal[1048576] = 1048576
    scan_budget: Literal[8388608] = 8388608

    @model_validator(mode="after")
    def distinct(self):
        validate_observation_paths(tuple(f.path for f in self.files))
        return self

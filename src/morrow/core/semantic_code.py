"""Optional semantic references, independent of subprocess and LSP wire details."""

from __future__ import annotations

from dataclasses import dataclass
from threading import Event
from typing import Protocol

from morrow.core.code_intelligence import CodeLocation


class SemanticUnavailable(RuntimeError):
    def __init__(self, code: str, *, path: str | None = None):
        from morrow.core.project_context import instruction_path

        self.code = code
        self.path = instruction_path(path) if path is not None else None
        super().__init__(code)


@dataclass(frozen=True)
class SemanticReferences:
    items: tuple[CodeLocation, ...]
    backend_version: str
    snapshot_digest: str
    total: int


class CodeIntelligencePort(Protocol):
    def references(
        self,
        sources: dict[str, bytes],
        configs: dict[str, bytes],
        target: CodeLocation,
        *,
        cancelled: Event | None = None,
    ) -> SemanticReferences: ...

    def close(self) -> None: ...

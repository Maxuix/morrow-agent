"""In-memory CredentialStore test double with explicit backend source."""

from __future__ import annotations

from morrow.core.credentials import VALID_CREDENTIAL_BACKENDS, CredentialBackend


class MemoryCredentialStore:
    def __init__(self, source: CredentialBackend = "file") -> None:
        if source not in VALID_CREDENTIAL_BACKENDS:
            raise ValueError("invalid credential backend")
        self._source: CredentialBackend = source
        self._values: dict[str, str] = {}

    @property
    def source(self) -> CredentialBackend:
        return self._source

    def get(self, ref: str) -> str | None:
        return self._values.get(ref)

    def set(self, ref: str, secret: str) -> None:
        self._values[ref] = secret

    def delete(self, ref: str) -> None:
        self._values.pop(ref, None)


__all__ = ["MemoryCredentialStore"]

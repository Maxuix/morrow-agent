"""Core credential contracts; adapters and concrete stores stay outside core."""

from __future__ import annotations

from typing import Literal, Protocol, get_args, runtime_checkable

CredentialBackend = Literal["file", "keyring"]
CredentialSource = Literal["environment"] | CredentialBackend

VALID_CREDENTIAL_BACKENDS: tuple[CredentialBackend, ...] = get_args(CredentialBackend)
DEFAULT_CREDENTIAL_BACKEND: CredentialBackend = "file"


class CredentialAccessError(RuntimeError):
    """Credential backend failure with a stable code and secret-free message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@runtime_checkable
class CredentialStore(Protocol):
    """Minimal opaque-reference credential store protocol."""

    @property
    def source(self) -> CredentialBackend: ...

    def get(self, ref: str) -> str | None: ...

    def set(self, ref: str, secret: str) -> None: ...

    def delete(self, ref: str) -> None: ...


__all__ = [
    "DEFAULT_CREDENTIAL_BACKEND",
    "VALID_CREDENTIAL_BACKENDS",
    "CredentialAccessError",
    "CredentialBackend",
    "CredentialSource",
    "CredentialStore",
]

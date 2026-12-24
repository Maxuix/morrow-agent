"""Shared environment-variable naming and lookup for Provider credentials."""

from __future__ import annotations

import os


def environment_credential_name(provider_id: str) -> str:
    return f"MORROW_{provider_id.upper().replace('-', '_')}_API_KEY"


def environment_credential(provider_id: str) -> str | None:
    return os.environ.get(environment_credential_name(provider_id)) or None


__all__ = ["environment_credential", "environment_credential_name"]

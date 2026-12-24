"""Shared command-side application and workspace setup."""

from __future__ import annotations

from pathlib import Path

from morrow.core.credentials import CredentialAccessError
from morrow.services.workspace import WorkspaceError


def build_cli_application(*, state_root: Path | None):
    import typer

    from morrow.bootstrap import build_application

    try:
        return build_application(state_root=state_root)
    except CredentialAccessError as exc:
        typer.echo(exc.message, err=True)
        raise typer.Exit(code=2) from None


def resolve_registered_workspace(application, workspace_id, directory):
    if workspace_id is not None:
        identity = application.workspace_service.get(workspace_id)
        if identity is None:
            raise WorkspaceError("workspace is not registered")
        return identity
    resolution = application.workspace_service.resolve(directory)
    if resolution.status == "candidate":
        raise WorkspaceError("workspace is not registered; confirm it first or use --workspace-id")
    return resolution.identity

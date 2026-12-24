"""Human directory selection, separate from model file/tool authorization."""

from __future__ import annotations

import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

from morrow.services.workspace import (
    DirectoryEntityIdentity,
    WorkspaceError,
    WorkspaceService,
    open_directory_no_follow,
)


def _validate_folder_name(name: str) -> None:
    if not name or name in {".", ".."} or any(c in name for c in "/\\\x00"):
        raise WorkspaceError("A single folder name is required", code="invalid")
    if len(name.encode("utf-8")) > 255:
        raise WorkspaceError("Folder name is too long", code="invalid")


class DirectoryService:
    """Bounded browsing inside explicitly configured server selection roots.

    Resolve aliases first, then open every canonical component without following
    links. A replacement symlink between validation and use fails closed.
    """

    def __init__(self, roots: tuple[Path, ...]):
        self.roots = tuple(dict.fromkeys(WorkspaceService.normalize_path(p) for p in roots))

    def validate(self, path: str | Path) -> Path:
        try:
            canonical = WorkspaceService.normalize_path(Path(path))
        except (OSError, ValueError, RuntimeError):
            raise WorkspaceError("Directory is unavailable") from None
        if not any(canonical.is_relative_to(root) for root in self.roots):
            raise WorkspaceError("Directory is outside the server selection roots")
        return canonical

    @contextmanager
    def opened(self, path: str | Path):
        canonical = self.validate(path)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        try:
            fd = os.open(canonical.anchor, flags)
        except OSError:
            raise WorkspaceError("Directory changed or is inaccessible; select it again") from None
        try:
            for part in canonical.parts[1:]:
                child = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = child
        except OSError:
            os.close(fd)
            raise WorkspaceError("Directory changed or is inaccessible; select it again") from None
        try:
            yield canonical, fd
        finally:
            os.close(fd)

    def browse(self, path: str | None = None, *, limit: int = 200) -> dict:
        if not 1 <= limit <= 200:
            raise WorkspaceError("Directory limit must be between 1 and 200")
        if path is None:
            return {"roots": [str(root) for root in self.roots]}
        with self.opened(path) as (canonical, fd):
            children = []
            truncated = False
            with os.scandir(fd) as entries:
                for entry in entries:
                    # Aliases may be entered explicitly and validated, but the
                    # picker never follows an untrusted child link while listing.
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    if len(children) == limit:
                        truncated = True
                        break
                    children.append({"name": entry.name, "path": str(canonical / entry.name)})
            parent = canonical.parent
            return {
                "path": str(canonical),
                "parent": str(parent)
                if any(parent.is_relative_to(root) for root in self.roots)
                else None,
                "items": sorted(children, key=lambda item: item["name"].casefold()),
                "truncated": truncated,
            }

    def create(self, parent: str, name: str) -> Path:
        _validate_folder_name(name)
        with self.opened(parent) as (canonical, fd):
            try:
                os.mkdir(name, mode=0o755, dir_fd=fd)
            except FileExistsError:
                raise WorkspaceError(
                    "Folder already exists; use Open existing folder", code="conflict"
                ) from None
            return canonical / name

    def create_verified(
        self,
        parent: str,
        name: str,
        *,
        expected_parent_entity: DirectoryEntityIdentity | None = None,
    ) -> tuple[Path, DirectoryEntityIdentity, DirectoryEntityIdentity]:
        _validate_folder_name(name)
        self.validate(parent)
        with open_directory_no_follow(Path(parent)) as (canonical_parent, parent_fd, parent_entity):
            self.validate(canonical_parent)
            if expected_parent_entity is not None and parent_entity != expected_parent_entity:
                raise WorkspaceError(
                    "Parent directory changed since preview; refresh and retry",
                    code="stale",
                    details={"reason": "parent_directory_changed"},
                )
            created_path = canonical_parent / name
            try:
                if parent_fd is not None:
                    os.mkdir(name, mode=0o755, dir_fd=parent_fd)
                else:  # pragma: no cover - non-POSIX fallback
                    os.mkdir(created_path, mode=0o755)
            except FileExistsError:
                raise WorkspaceError(
                    "Folder already exists; use Open existing folder", code="conflict"
                ) from None
            except OSError as exc:
                raise WorkspaceError(
                    f"Could not create folder: {type(exc).__name__}", code="invalid"
                ) from None
            with open_directory_no_follow(created_path) as (canonical_created, _, created_entity):
                self.validate(canonical_created)
                return canonical_created, parent_entity, created_entity

    def preview_workspace(
        self,
        service: WorkspaceService,
        *,
        action: Literal["open", "create", "relink"],
        path: str,
        name: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        with self.opened(path):
            if action == "open":
                preview = service.preview_open(Path(path))
            elif action == "create":
                if name is None:
                    raise WorkspaceError("A single folder name is required", code="invalid")
                preview = service.preview_create(Path(path), name, parent_validator=self.validate)
            elif action == "relink":
                if workspace_id is None:
                    raise WorkspaceError("Workspace ID is required", code="invalid")
                preview = service.preview_relink(workspace_id, Path(path))
            else:
                raise WorkspaceError("Unsupported workspace preview action", code="invalid")

            resolved_root = preview.get("resolved_root")
            if resolved_root is not None:
                if (
                    action == "create"
                    and preview.get("predicted")
                    and resolved_root == preview.get("canonical_path")
                ):
                    self.validate(Path(resolved_root).parent)
                else:
                    self.validate(resolved_root)
            return preview

    def resolve_workspace(
        self, service: WorkspaceService, path: str, *, include_removed: bool = False
    ):
        with self.opened(path) as (canonical, _):
            resolution = service.resolve(canonical, include_removed=include_removed)
            target = resolution.identity or resolution.candidate
            self.validate(target.path)
            return resolution

    def initialize_git(self, path: str) -> None:
        """Only a separate human management action may initialize a repository."""
        with self.opened(path) as (_, fd):
            if ".git" in os.listdir(fd):
                raise WorkspaceError("Git metadata already exists")
            try:
                result = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        "import os,sys; os.fchdir(int(sys.argv[1])); "
                        "os.execve('/usr/bin/git', ['git','init','--quiet'], os.environ)",
                        str(fd),
                    ],
                    pass_fds=(fd,),
                    env={
                        "PATH": os.defpath,
                        "GIT_CONFIG_NOSYSTEM": "1",
                        "GIT_CONFIG_GLOBAL": os.devnull,
                    },
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                raise WorkspaceError("Git initialization failed") from None
            if result.returncode:
                raise WorkspaceError("Git initialization failed")

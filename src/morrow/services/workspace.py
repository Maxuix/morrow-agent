"""Workspace identity, candidate discovery, and state-root layout."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout

from morrow.core.models import (
    Profile,
    StateLoadStatus,
    WorkspaceCandidate,
    WorkspaceIdentity,
    WorkspaceIndexEntry,
    WorkspaceResolution,
    utc_now,
)
from morrow.core.ports import IdSource, WorkspaceIndexStore
from morrow.core.store import (
    ARTIFACTS_DIRNAME,
    BACKUPS_DIRNAME,
    CREDENTIALS_FILENAME,
    CREDENTIALS_LOCK_NAME,
    DATABASE_NAME,
    DIRECTORY_MODE,
    LOCKS_DIRNAME,
    MAINTENANCE_LOCK_NAME,
    OPERATIONAL_BACKUPS_DIRNAME,
    STORE_DIRNAME,
)
from morrow.runtime.ids import RandomIdSource


class WorkspaceError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.details = details


class WorkspaceWriterLock(AbstractContextManager):
    """REPL-lifetime single-writer lock stored outside the project."""

    def __init__(self, data_root: DataRoot, workspace_id: str, timeout: float = 0.1) -> None:
        self.path = data_root.locks_path / f"{workspace_id}.lock"
        self.timeout = timeout
        self._lock = FileLock(str(self.path), timeout=timeout)

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._lock.acquire()
        except Timeout as exc:
            raise WorkspaceError(
                f"工作空间正在被另一个 Morrow 会话使用（锁：{self.path}）"
            ) from exc
        return self

    def __exit__(self, exc_type, exc, traceback):
        self._lock.release()
        return False


class DataRoot:
    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or Path.home() / ".morrow").expanduser()

    @property
    def config_path(self) -> Path:
        return self.root / "config.yaml"

    @property
    def index_path(self) -> Path:
        return self.root / "workspace-index.yaml"

    @property
    def locks_path(self) -> Path:
        return self.root / LOCKS_DIRNAME

    @property
    def logs_path(self) -> Path:
        return self.root / "logs"

    @property
    def workspaces_path(self) -> Path:
        return self.root / "workspaces"

    @property
    def store_path(self) -> Path:
        return self.root / STORE_DIRNAME / DATABASE_NAME

    @property
    def artifacts_path(self) -> Path:
        return self.root / ARTIFACTS_DIRNAME

    @property
    def backups_path(self) -> Path:
        return self.root / BACKUPS_DIRNAME / OPERATIONAL_BACKUPS_DIRNAME

    @property
    def operational_lock_path(self) -> Path:
        return self.locks_path / MAINTENANCE_LOCK_NAME

    @property
    def credentials_path(self) -> Path:
        return self.root / CREDENTIALS_FILENAME

    @property
    def credentials_lock_path(self) -> Path:
        return self.locks_path / CREDENTIALS_LOCK_NAME

    def ensure(self) -> None:
        try:
            self.root.mkdir(parents=True, exist_ok=True, mode=DIRECTORY_MODE)
            for path in (self.locks_path, self.logs_path, self.workspaces_path):
                path.mkdir(parents=True, exist_ok=True, mode=DIRECTORY_MODE)
        except OSError as exc:
            raise WorkspaceError(
                f"无法创建 Morrow 数据目录 {self.root}: {type(exc).__name__}"
            ) from exc


@dataclass(frozen=True)
class WorkspaceInspection:
    preferences: object
    profile: object

    @property
    def read_only(self) -> bool:
        return self.profile.status != StateLoadStatus.OK

    @property
    def preferences_read_only(self) -> bool:
        return self.preferences.status != StateLoadStatus.OK


class WorkspaceStateService:
    """Owns workspace startup inspection and first-run state publication."""

    def __init__(self, project_store) -> None:
        self.project_store = project_store

    def inspect(self, workspace_id: str) -> WorkspaceInspection:
        return WorkspaceInspection(
            preferences=self.project_store.load_preferences(workspace_id),
            profile=self.project_store.load_profile(workspace_id),
        )

    def onboard(self, workspace_id: str, *, display_name: str, summary: str) -> int | None:
        inspection = self.inspect(workspace_id)
        if inspection.read_only or inspection.profile.value:
            return None
        profile = self.project_store.write_profile(
            workspace_id,
            Profile(name=display_name, summary=summary or None),
            expected_revision=inspection.profile.revision,
        )
        if profile.error == "published_durability_unconfirmed":
            raise WorkspaceError(
                f"画像第 {profile.revision} 版已可见，但持久化未确认，请重新加载核对。"
            )
        if profile.status.value != "ok":
            raise WorkspaceError("Profile 保存失败，无法安全启动。")
        return profile.revision


def _safe_display_name(path: Path) -> str:
    return path.name or str(path)


def _same_existing_path(left: Path, right: Path) -> bool:
    try:
        return left.samefile(right)
    except (FileNotFoundError, OSError):
        return left == right


@dataclass(frozen=True)
class DirectoryEntityIdentity:
    canonical_path: str
    dev: int
    ino: int


@dataclass(frozen=True)
class WorkspaceIdentityExpectation:
    workspace_id: str
    expected_root: str
    expected_git_root: str | None
    input_path: str
    root_entity: DirectoryEntityIdentity
    input_entity: DirectoryEntityIdentity


@contextmanager
def open_directory_no_follow(path: Path):
    """Safely open each directory component without following symlinks and capture (dev, ino)."""
    canonical = WorkspaceService.normalize_path(path)
    if hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY"):
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        try:
            fd = os.open(canonical.anchor, flags)
        except OSError as exc:
            raise WorkspaceError(
                "Directory changed or is inaccessible; select it again", code="stale"
            ) from exc
        try:
            for part in canonical.parts[1:]:
                child = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = child
            st = os.fstat(fd)
            if not stat.S_ISDIR(st.st_mode):
                raise WorkspaceError(
                    "Directory changed or is inaccessible; select it again", code="stale"
                )
            entity = DirectoryEntityIdentity(str(canonical), int(st.st_dev), int(st.st_ino))
        except OSError as exc:
            os.close(fd)
            raise WorkspaceError(
                "Directory changed or is inaccessible; select it again", code="stale"
            ) from exc
        try:
            yield canonical, fd, entity
        finally:
            os.close(fd)
    else:  # pragma: no cover - non-POSIX fallback
        try:
            st = os.stat(canonical, follow_symlinks=False)
        except OSError as exc:
            raise WorkspaceError(
                "Directory changed or is inaccessible; select it again", code="stale"
            ) from exc
        if not stat.S_ISDIR(st.st_mode) or not (st.st_dev or st.st_ino):
            raise WorkspaceError("Directory entity verification failed", code="stale")
        yield (
            canonical,
            None,
            DirectoryEntityIdentity(str(canonical), int(st.st_dev), int(st.st_ino)),
        )


def capture_directory_entity(path: Path) -> DirectoryEntityIdentity:
    with open_directory_no_follow(path) as (_, _, entity):
        return entity


def compute_directory_token(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return "dirv1_" + hashlib.sha256(raw).hexdigest()


def _invoke_entity_verifier(verify_entity, target_path: Path) -> None:
    if verify_entity is None:
        return
    result = verify_entity(target_path)
    if result is False:
        raise WorkspaceError(
            "Directory changed since preview; refresh and retry",
            code="stale",
            details={"reason": "directory_entity_changed"},
        )


class WorkspaceService:
    def __init__(
        self,
        data_root: DataRoot,
        index_store: WorkspaceIndexStore,
        id_source: IdSource | None = None,
    ) -> None:
        self.data_root = data_root
        self.index_store = index_store
        self.id_source = id_source or RandomIdSource()

    @staticmethod
    def normalize_path(path: Path) -> Path:
        path = path.expanduser().absolute()
        try:
            path = path.resolve(strict=True)
        except FileNotFoundError as exc:
            raise WorkspaceError(f"工作空间目录不存在: {path}") from exc
        if not path.is_dir():
            raise WorkspaceError(f"工作空间路径不是目录: {path}")
        return path

    @staticmethod
    def git_root(path: Path) -> Path | None:
        current = path
        while True:
            marker = current / ".git"
            if marker.is_dir() or marker.is_file():
                return current
            if current.parent == current:
                return None
            current = current.parent

    def _entries(self):
        result = self.index_store.load()
        if result.status != StateLoadStatus.OK:
            raise WorkspaceError(f"工作空间索引不可用: {result.status.value}")
        return result.value

    def _find_entry(
        self,
        path: Path,
        git_root: Path | None,
        entries,
        *,
        exclude_workspace_id: str | None = None,
        include_removed: bool = False,
    ) -> WorkspaceIndexEntry | None:
        def active(entry) -> bool:
            return include_removed or not entry.removed

        for entry in entries.workspaces.values():
            if entry.workspace_id == exclude_workspace_id or not active(entry):
                continue
            registered = Path(entry.path)
            if registered.exists() and _same_existing_path(path, registered):
                return entry
            if (
                git_root
                and entry.git_root
                and Path(entry.git_root).exists()
                and _same_existing_path(git_root, Path(entry.git_root))
            ):
                return entry
        if git_root:
            for entry in entries.workspaces.values():
                if entry.workspace_id == exclude_workspace_id or not active(entry):
                    continue
                registered = Path(entry.path)
                if registered.exists() and _same_existing_path(git_root, registered):
                    return entry
            # A Git repository is an identity boundary.  Do not let a
            # registered non-Git parent capture an unregistered nested repo.
            return None
        current = path
        while current != current.parent:
            for entry in entries.workspaces.values():
                if entry.workspace_id == exclude_workspace_id or not active(entry):
                    continue
                registered = Path(entry.path)
                if registered.exists() and _same_existing_path(current, registered):
                    return entry
            current = current.parent
        return None

    def get(self, workspace_id: str, *, include_removed: bool = False) -> WorkspaceIdentity | None:
        """Look up one registered workspace identity by exact ID."""

        entries = self._entries()
        entry = entries.workspaces.get(workspace_id)
        if entry is None or (entry.removed and not include_removed):
            return None
        return WorkspaceIdentity(
            workspace_id=entry.workspace_id,
            path=entry.path,
            display_name=entry.display_name,
            git_root=entry.git_root,
        )

    def resolve(self, path: Path, *, include_removed: bool = False) -> WorkspaceResolution:
        normalized = self.normalize_path(path)
        git_root = self.git_root(normalized)
        entries = self._entries()
        entry = self._find_entry(normalized, git_root, entries, include_removed=include_removed)
        if entry:
            return WorkspaceResolution(
                status="existing",
                identity=WorkspaceIdentity(
                    workspace_id=entry.workspace_id,
                    path=entry.path,
                    display_name=entry.display_name,
                    git_root=entry.git_root,
                ),
            )
        target_name = _safe_display_name(git_root or normalized).casefold()
        stale_similar = [
            item.workspace_id
            for item in entries.workspaces.values()
            if (include_removed or not item.removed)
            and not Path(item.path).exists()
            and item.display_name.casefold() == target_name
        ]
        return WorkspaceResolution(
            status="candidate",
            candidate=WorkspaceCandidate(
                path=str(git_root or normalized),
                display_name=_safe_display_name(git_root or normalized),
                git_root=str(git_root) if git_root else None,
                similar_workspace_ids=stale_similar,
            ),
        )

    @staticmethod
    def _summary_dict(entry: WorkspaceIndexEntry) -> dict[str, Any]:
        return {
            "workspace_id": entry.workspace_id,
            "display_name": entry.display_name,
            "path": entry.path,
            "removed": entry.removed,
            "available": Path(entry.path).is_dir(),
        }

    def _stale_similar_summaries(
        self, root: Path, entries, *, exclude_workspace_id: str | None = None
    ) -> list[dict[str, Any]]:
        target_name = _safe_display_name(root).casefold()
        return [
            self._summary_dict(item)
            for item in entries.workspaces.values()
            if not item.removed
            and item.workspace_id != exclude_workspace_id
            and not Path(item.path).exists()
            and item.display_name.casefold() == target_name
        ]

    def preview_open(self, path: Path) -> dict[str, Any]:
        index = self._entries()
        raw_input = str(Path(path).expanduser().absolute())
        try:
            with open_directory_no_follow(Path(path)) as (canonical, _, dir_entity):
                git_root = self.git_root(canonical)
                resolved_root = git_root or canonical
                root_entity = (
                    dir_entity
                    if resolved_root == canonical
                    else capture_directory_entity(resolved_root)
                )
        except WorkspaceError:
            return {
                "action": "open",
                "revision": index.revision,
                "input_path": raw_input,
                "canonical_path": None,
                "resolved_root": None,
                "directory_token": None,
                "git_root": None,
                "predicted": False,
                "outcome": "invalid_path",
                "scope_widened": False,
                "requires_confirmation": False,
                "confirmation_reasons": [],
                "matched_workspace": None,
                "target_workspace": None,
                "owner_workspace": None,
                "stale_similar_workspaces": [],
            }

        entry = self._find_entry(canonical, git_root, index, include_removed=True)
        scope_widened = resolved_root != canonical
        reasons: list[str] = []
        if scope_widened:
            reasons.append("scope_widened")
        if entry is not None:
            outcome = "revive_removed" if entry.removed else "reuse_existing"
            if entry.removed:
                reasons.append("revive_removed_workspace")
            elif scope_widened:
                reasons.append("reuse_existing_workspace")
            matched = self._summary_dict(entry)
            stale_similar = self._stale_similar_summaries(
                resolved_root, index, exclude_workspace_id=entry.workspace_id
            )
        else:
            outcome = "create_new"
            matched = None
            stale_similar = self._stale_similar_summaries(resolved_root, index)
        if stale_similar:
            reasons.append("stale_similar_workspaces")

        token = compute_directory_token(
            {
                "action": "open",
                "revision": index.revision,
                "canonical_path": str(canonical),
                "dir_entity": [dir_entity.dev, dir_entity.ino],
                "resolved_root": str(resolved_root),
                "root_entity": [root_entity.dev, root_entity.ino],
                "target_workspace_id": entry.workspace_id if entry else None,
                "outcome": outcome,
            }
        )
        return {
            "action": "open",
            "revision": index.revision,
            "input_path": raw_input,
            "canonical_path": str(canonical),
            "resolved_root": str(resolved_root),
            "directory_token": token,
            "git_root": str(git_root) if git_root else None,
            "predicted": False,
            "outcome": outcome,
            "scope_widened": scope_widened,
            "requires_confirmation": bool(reasons),
            "confirmation_reasons": reasons,
            "matched_workspace": matched,
            "target_workspace": None,
            "owner_workspace": None,
            "stale_similar_workspaces": [
                {
                    "workspace_id": item["workspace_id"],
                    "display_name": item["display_name"],
                    "path": item["path"],
                }
                for item in stale_similar
            ],
        }

    def preview_create(self, parent: Path, name: str, *, parent_validator=None) -> dict[str, Any]:
        index = self._entries()
        raw_input = str(Path(parent).expanduser().absolute() / (name or ""))
        if (
            not name
            or name in {".", ".."}
            or any(c in name for c in "/\\\x00")
            or len(name.encode("utf-8")) > 255
        ):
            return {
                "action": "create",
                "revision": index.revision,
                "input_path": raw_input,
                "canonical_path": None,
                "resolved_root": None,
                "directory_token": None,
                "git_root": None,
                "predicted": False,
                "outcome": "invalid_path",
                "scope_widened": False,
                "requires_confirmation": False,
                "confirmation_reasons": [],
                "matched_workspace": None,
                "target_workspace": None,
                "owner_workspace": None,
                "stale_similar_workspaces": [],
            }
        with open_directory_no_follow(Path(parent)) as (canonical_parent, _, parent_entity):
            if parent_validator is not None:
                parent_validator(canonical_parent)
            target_path = canonical_parent / name
            if target_path.exists() or target_path.is_symlink():
                if target_path.is_dir():
                    opened_existing = self.preview_open(target_path)
                    token = compute_directory_token(
                        {
                            "action": "create",
                            "revision": index.revision,
                            "parent_path": str(canonical_parent),
                            "parent_entity": [parent_entity.dev, parent_entity.ino],
                            "name": name,
                            "outcome": "already_exists",
                            "resolved_root": opened_existing["resolved_root"],
                        }
                    )
                    return {
                        **opened_existing,
                        "action": "create",
                        "directory_token": token,
                        "outcome": "already_exists",
                        "requires_confirmation": True,
                        "confirmation_reasons": sorted(
                            set(["already_exists", *opened_existing["confirmation_reasons"]])
                        ),
                    }
                return {
                    "action": "create",
                    "revision": index.revision,
                    "input_path": str(target_path),
                    "canonical_path": None,
                    "resolved_root": None,
                    "directory_token": None,
                    "git_root": None,
                    "predicted": False,
                    "outcome": "invalid_path",
                    "scope_widened": False,
                    "requires_confirmation": False,
                    "confirmation_reasons": [],
                    "matched_workspace": None,
                    "target_workspace": None,
                    "owner_workspace": None,
                    "stale_similar_workspaces": [],
                }

            git_root = self.git_root(canonical_parent)
            entry = self._find_entry(canonical_parent, git_root, index, include_removed=True)
            if git_root is not None:
                predicted_root = git_root
            elif entry is not None:
                predicted_root = Path(entry.path)
            else:
                predicted_root = target_path
            predicted_root_entity = (
                capture_directory_entity(predicted_root)
                if predicted_root != target_path and predicted_root.exists()
                else None
            )
            scope_widened = predicted_root != target_path
            reasons: list[str] = []
            if scope_widened:
                reasons.append("scope_widened")
                reasons.append("predicted_root")
            if entry is not None:
                outcome = "revive_removed" if entry.removed else "reuse_existing"
                if entry.removed:
                    reasons.append("revive_removed_workspace")
                else:
                    reasons.append("reuse_existing_workspace")
                matched = self._summary_dict(entry)
                stale_similar = self._stale_similar_summaries(
                    predicted_root, index, exclude_workspace_id=entry.workspace_id
                )
            else:
                outcome = "create_new"
                matched = None
                stale_similar = self._stale_similar_summaries(predicted_root, index)
            if stale_similar:
                reasons.append("stale_similar_workspaces")
            token = compute_directory_token(
                {
                    "action": "create",
                    "revision": index.revision,
                    "parent_path": str(canonical_parent),
                    "parent_entity": [parent_entity.dev, parent_entity.ino],
                    "name": name,
                    "expected_absent": True,
                    "resolved_root": str(predicted_root),
                    "predicted_root_entity": (
                        [predicted_root_entity.dev, predicted_root_entity.ino]
                        if predicted_root_entity
                        else None
                    ),
                    "target_workspace_id": entry.workspace_id if entry else None,
                    "outcome": outcome,
                }
            )
            return {
                "action": "create",
                "revision": index.revision,
                "input_path": str(target_path),
                "canonical_path": str(target_path),
                "resolved_root": str(predicted_root),
                "directory_token": token,
                "git_root": str(git_root) if git_root else None,
                "predicted": True,
                "outcome": outcome,
                "scope_widened": scope_widened,
                "requires_confirmation": bool(reasons),
                "confirmation_reasons": reasons,
                "matched_workspace": matched,
                "target_workspace": None,
                "owner_workspace": None,
                "stale_similar_workspaces": [
                    {
                        "workspace_id": item["workspace_id"],
                        "display_name": item["display_name"],
                        "path": item["path"],
                    }
                    for item in stale_similar
                ],
            }

    def preview_relink(self, workspace_id: str, path: Path) -> dict[str, Any]:
        index = self._entries()
        raw_input = str(Path(path).expanduser().absolute())
        target = index.workspaces.get(workspace_id)
        if target is None or target.removed:
            return {
                "action": "relink",
                "revision": index.revision,
                "input_path": raw_input,
                "canonical_path": None,
                "resolved_root": None,
                "directory_token": None,
                "git_root": None,
                "predicted": False,
                "outcome": "missing_target",
                "scope_widened": False,
                "requires_confirmation": False,
                "confirmation_reasons": [],
                "matched_workspace": None,
                "target_workspace": None,
                "owner_workspace": None,
                "stale_similar_workspaces": [],
            }
        target_summary = {**self._summary_dict(target), "old_path": target.path}
        try:
            with open_directory_no_follow(Path(path)) as (canonical, _, dir_entity):
                git_root = self.git_root(canonical)
                resolved_root = git_root or canonical
                root_entity = (
                    dir_entity
                    if resolved_root == canonical
                    else capture_directory_entity(resolved_root)
                )
        except WorkspaceError:
            return {
                "action": "relink",
                "revision": index.revision,
                "input_path": raw_input,
                "canonical_path": None,
                "resolved_root": None,
                "directory_token": None,
                "git_root": None,
                "predicted": False,
                "outcome": "invalid_path",
                "scope_widened": False,
                "requires_confirmation": False,
                "confirmation_reasons": [],
                "matched_workspace": None,
                "target_workspace": target_summary,
                "owner_workspace": None,
                "stale_similar_workspaces": [],
            }
        owner = self._find_entry(
            canonical,
            git_root,
            index,
            exclude_workspace_id=workspace_id,
            include_removed=True,
        )
        scope_widened = resolved_root != canonical
        reasons: list[str] = ["relink_target"]
        if scope_widened:
            reasons.append("scope_widened")
        if owner is not None:
            return {
                "action": "relink",
                "revision": index.revision,
                "input_path": raw_input,
                "canonical_path": str(canonical),
                "resolved_root": str(resolved_root),
                "directory_token": None,
                "git_root": str(git_root) if git_root else None,
                "predicted": False,
                "outcome": "blocked_owned_by_other",
                "scope_widened": scope_widened,
                "requires_confirmation": False,
                "confirmation_reasons": [],
                "matched_workspace": None,
                "target_workspace": target_summary,
                "owner_workspace": self._summary_dict(owner),
                "stale_similar_workspaces": [],
            }
        token = compute_directory_token(
            {
                "action": "relink",
                "revision": index.revision,
                "target_workspace_id": workspace_id,
                "old_path": target.path,
                "old_available": target_summary["available"],
                "canonical_path": str(canonical),
                "dir_entity": [dir_entity.dev, dir_entity.ino],
                "resolved_root": str(resolved_root),
                "root_entity": [root_entity.dev, root_entity.ino],
            }
        )
        return {
            "action": "relink",
            "revision": index.revision,
            "input_path": raw_input,
            "canonical_path": str(canonical),
            "resolved_root": str(resolved_root),
            "directory_token": token,
            "git_root": str(git_root) if git_root else None,
            "predicted": False,
            "outcome": "relink_ready",
            "scope_widened": scope_widened,
            "requires_confirmation": True,
            "confirmation_reasons": reasons,
            "matched_workspace": None,
            "target_workspace": target_summary,
            "owner_workspace": None,
            "stale_similar_workspaces": [],
        }

    def capture_identity_expectation(
        self, identity: WorkspaceIdentity, *, input_path: Path | None = None
    ) -> WorkspaceIdentityExpectation:
        root_path = Path(identity.path)
        source_path = input_path if input_path is not None else root_path
        root_entity = capture_directory_entity(root_path)
        input_entity = (
            root_entity if source_path == root_path else capture_directory_entity(source_path)
        )
        return WorkspaceIdentityExpectation(
            workspace_id=identity.workspace_id,
            expected_root=str(root_path),
            expected_git_root=identity.git_root,
            input_path=str(source_path),
            root_entity=root_entity,
            input_entity=input_entity,
        )

    def verify_locked_identity(
        self, expectation: WorkspaceIdentityExpectation
    ) -> WorkspaceIdentity:
        entries = self._entries()
        entry = entries.workspaces.get(expectation.workspace_id)
        if entry is None or entry.removed:
            raise WorkspaceError(
                "工作空间已被移除或不存在，请重新选择",
                code="stale",
                details={"reason": "workspace_missing_or_removed"},
            )
        if (
            entry.path != expectation.expected_root
            or entry.git_root != expectation.expected_git_root
        ):
            raise WorkspaceError(
                "工作空间绑定已变更，请重新打开",
                code="stale",
                details={"reason": "workspace_binding_changed"},
            )
        current_root_entity = capture_directory_entity(Path(entry.path))
        if current_root_entity != expectation.root_entity:
            raise WorkspaceError(
                "工作空间目录实体已变更，请重新选择",
                code="stale",
                details={"reason": "directory_entity_changed"},
            )
        current_input_entity = capture_directory_entity(Path(expectation.input_path))
        if current_input_entity != expectation.input_entity:
            raise WorkspaceError(
                "输入目录实体已变更，请重新选择",
                code="stale",
                details={"reason": "directory_entity_changed"},
            )
        canonical_input = Path(current_input_entity.canonical_path)
        git_root = self.git_root(canonical_input)
        resolved = self._find_entry(canonical_input, git_root, entries, include_removed=False)
        if (
            resolved is None
            or resolved.workspace_id != expectation.workspace_id
            or (str(git_root) if git_root else None) != expectation.expected_git_root
        ):
            raise WorkspaceError(
                "工作空间解析归属已变更，请重新打开",
                code="stale",
                details={"reason": "workspace_ownership_changed"},
            )
        return WorkspaceIdentity(
            workspace_id=entry.workspace_id,
            path=entry.path,
            display_name=entry.display_name,
            git_root=entry.git_root,
        )

    def confirm(
        self,
        resolution: WorkspaceResolution,
        *,
        display_name: str | None = None,
        validate_path=None,
        input_path: Path | None = None,
        expected_revision: int | None = None,
        expected_root: str | None = None,
        expected_workspace_id: str | None = None,
        expected_outcome: str | None = None,
        verify_entity=None,
        touch: bool = False,
    ) -> WorkspaceIdentity:
        if resolution.status == "existing" and resolution.identity:
            raw_path = input_path or Path(resolution.identity.path)
        elif resolution.candidate:
            raw_path = input_path or Path(resolution.candidate.path)
        else:
            raise WorkspaceError("无可确认的工作空间候选", code="invalid")

        def claim(current):
            if expected_revision is not None and current.revision != expected_revision:
                raise WorkspaceError(
                    "Workspace list changed; refresh and retry",
                    code="stale",
                    details={"reason": "revision_changed"},
                )
            normalized = self.normalize_path(Path(raw_path))
            git_root = self.git_root(normalized)
            canonical_path = git_root or normalized
            _invoke_entity_verifier(verify_entity, canonical_path)
            if validate_path is not None:
                validate_path(canonical_path)
            existing = self._find_entry(normalized, git_root, current, include_removed=True)
            actual_outcome = (
                ("revive_removed" if existing.removed else "reuse_existing")
                if existing is not None
                else "create_new"
            )
            if expected_root is not None and str(canonical_path) != expected_root:
                raise WorkspaceError(
                    "Workspace root changed; refresh and retry",
                    code="stale",
                    details={"reason": "root_changed"},
                )
            if expected_outcome is not None and actual_outcome != expected_outcome:
                raise WorkspaceError(
                    "Workspace resolution changed; refresh and retry",
                    code="stale",
                    details={"reason": "outcome_changed"},
                )
            if expected_workspace_id is not None:
                if existing is None or existing.workspace_id != expected_workspace_id:
                    raise WorkspaceError(
                        "Workspace identity changed; refresh and retry",
                        code="stale",
                        details={"reason": "workspace_changed"},
                    )
            if existing:
                if not existing.removed and not touch:
                    return None, existing
                updates: dict[str, Any] = {}
                if existing.removed:
                    # Reopening a removed workspace revives it in place instead of
                    # registering a duplicate identity for the same path.
                    updates["removed"] = False
                    updates["last_used_at"] = utc_now()
                elif touch:
                    updates["last_used_at"] = utc_now()
                revived = existing.model_copy(update=updates)
                return (
                    current.model_copy(
                        update={
                            "workspaces": {**current.workspaces, existing.workspace_id: revived}
                        }
                    ),
                    revived,
                )
            workspace_id = self.id_source.new_id("ws")
            entry = WorkspaceIndexEntry(
                workspace_id=workspace_id,
                path=str(canonical_path),
                display_name=display_name or _safe_display_name(canonical_path),
                git_root=str(git_root) if git_root else None,
                last_used_at=utc_now() if touch else None,
            )
            updated = current.model_copy(
                update={"workspaces": {**current.workspaces, workspace_id: entry}}
            )
            return updated, entry

        result, entry = self.index_store.transact(claim)
        if result.status.value != "ok":
            raise WorkspaceError(f"无法登记工作空间: {result.error or result.status.value}")
        if entry is None:
            raise WorkspaceError("无法登记工作空间: 未返回权威身份")
        return WorkspaceIdentity(
            workspace_id=entry.workspace_id,
            path=entry.path,
            display_name=entry.display_name,
            git_root=entry.git_root,
        )

    def relink(
        self,
        workspace_id: str,
        path: Path,
        *,
        expected_revision: int | None = None,
        expected_old_path: str | None = None,
        expected_root: str | None = None,
        validate_path=None,
        verify_entity=None,
    ) -> WorkspaceIdentity:
        def move(current):
            if expected_revision is not None and current.revision != expected_revision:
                raise WorkspaceError(
                    "Workspace list changed; refresh and retry",
                    code="stale",
                    details={"reason": "revision_changed"},
                )
            target = current.workspaces.get(workspace_id)
            if not target:
                raise WorkspaceError(f"未知工作空间: {workspace_id}", code="not_found")
            if expected_old_path is not None and target.path != expected_old_path:
                raise WorkspaceError(
                    "Workspace source path changed; refresh and retry",
                    code="stale",
                    details={"reason": "old_path_changed"},
                )
            normalized = self.normalize_path(path)
            git_root = self.git_root(normalized)
            canonical_path = git_root or normalized
            if expected_root is not None and str(canonical_path) != expected_root:
                raise WorkspaceError(
                    "Workspace target root changed; refresh and retry",
                    code="stale",
                    details={"reason": "target_root_changed"},
                )
            _invoke_entity_verifier(verify_entity, canonical_path)
            if validate_path is not None:
                validate_path(canonical_path)
            owner = self._find_entry(
                normalized,
                git_root,
                current,
                exclude_workspace_id=workspace_id,
                include_removed=True,
            )
            if owner:
                raise WorkspaceError(
                    "目标路径已经属于另一个工作空间",
                    code="conflict",
                    details={"reason": "owned_by_other", "owner_workspace_id": owner.workspace_id},
                )
            updated = target.model_copy(
                update={
                    "path": str(canonical_path),
                    "git_root": str(git_root) if git_root else None,
                }
            )
            index = current.model_copy(
                update={"workspaces": {**current.workspaces, workspace_id: updated}}
            )
            return index, updated

        result, updated = self.index_store.transact(move)
        if result.status.value != "ok":
            raise WorkspaceError(f"重连失败: {result.error or result.status.value}")
        if updated is None:
            raise WorkspaceError("重连失败: 未返回工作空间身份")
        return WorkspaceIdentity(
            workspace_id=workspace_id,
            path=updated.path,
            display_name=updated.display_name,
            git_root=updated.git_root,
        )

    def listing(self) -> dict:
        index = self._entries()
        entries = sorted(
            (entry for entry in index.workspaces.values() if not entry.removed),
            key=lambda entry: entry.last_used_at.isoformat() if entry.last_used_at else "",
            reverse=True,
        )
        return {
            "revision": index.revision,
            "items": [
                {**entry.model_dump(mode="json"), "available": Path(entry.path).is_dir()}
                for entry in entries
            ],
        }

    def update_entry(
        self,
        workspace_id: str,
        *,
        expected_revision: int | None = None,
        display_name: str | None = None,
        removed: bool | None = None,
        touch: bool = False,
    ) -> WorkspaceIdentity:
        if display_name is not None:
            display_name = display_name.strip()
            if (
                not display_name
                or len(display_name) > 120
                or any(ord(c) < 32 for c in display_name)
            ):
                raise WorkspaceError("Workspace name must contain 1–120 printable characters")

        def change(current):
            if expected_revision is not None and current.revision != expected_revision:
                raise WorkspaceError("Workspace list changed; refresh and retry")
            entry = current.workspaces.get(workspace_id)
            if entry is None:
                raise WorkspaceError("Unknown workspace")
            changes = {}
            if display_name is not None:
                changes["display_name"] = display_name
            if removed is not None:
                changes["removed"] = removed
            if touch:
                changes["last_used_at"] = utc_now()
            updated = entry.model_copy(update=changes)
            return current.model_copy(
                update={"workspaces": {**current.workspaces, workspace_id: updated}}
            ), updated

        result, entry = self.index_store.transact(change)
        if result.status.value != "ok" or entry is None:
            raise WorkspaceError("Workspace update failed; refresh and retry")
        return WorkspaceIdentity(
            workspace_id=entry.workspace_id,
            path=entry.path,
            display_name=entry.display_name,
            git_root=entry.git_root,
        )

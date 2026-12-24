"""Task-private native-sandbox snapshots, bounded Diff, and promotion bundles."""

from __future__ import annotations

import difflib
import hashlib
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from morrow.core.capabilities import ToolRunContext
from morrow.core.local_tools import validate_workspace_relative_path
from morrow.services.files import WorkspaceFileService

MAX_SNAPSHOT_ENTRIES = 20_000
MAX_SNAPSHOT_DEPTH = 64
MAX_SNAPSHOT_SCAN_SECONDS = 10.0
MAX_SNAPSHOT_FILES = 10_000
MAX_SNAPSHOT_BYTES = 32 * 1024 * 1024
MAX_SNAPSHOT_FILE_BYTES = 8 * 1024 * 1024
MAX_PROMOTION_BYTES = 64 * 1024
MAX_PROMOTION_FILES = 16
MAX_DIFF_BYTES = 4 * 1024
MAX_DIFF_LINES = 40
_EXCLUDED_NAMES = frozenset(
    {
        ".git",
        ".morrow",
        ".venv",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".tox",
        "node_modules",
        "dist",
        "build",
    }
)


class SandboxServiceError(RuntimeError):
    """Stable snapshot, Diff, or promotion failure."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class _SandboxScanLimitExceeded(Exception):
    """Collect-time scan crossed the aggregate snapshot caps; abort the scan."""


@dataclass(frozen=True)
class SnapshotEntry:
    relative_path: str
    kind: str
    sha256: str | None
    size: int
    mode: int
    raw: bytes | None
    real_mtime_ns: int | None


@dataclass(frozen=True)
class SandboxChange:
    relative_path: str
    operation: str
    before_sha256: str | None
    after_sha256: str | None
    diff: str
    diff_truncated: bool
    changed_bytes: int
    eligible: bool
    expected_sha256: str | None
    content: str | None
    source_path: str | None = None
    destination_path: str | None = None
    before_size: int | None = None
    after_size: int | None = None
    mode: int | None = None

    @property
    def relative_paths(self) -> tuple[str, ...]:
        if self.destination_path is None:
            return (self.relative_path,)
        return (self.source_path or self.relative_path, self.destination_path)


@dataclass(frozen=True)
class SandboxChangeSet:
    change_set_id: str
    changes: tuple[SandboxChange, ...]
    truncated: bool = False

    @property
    def eligible_changes(self) -> tuple[SandboxChange, ...]:
        return tuple(change for change in self.changes if change.eligible)

    @property
    def changed_paths(self) -> tuple[str, ...]:
        return tuple(path for change in self.changes for path in change.relative_paths)

    def summary(self) -> dict[str, object]:
        return {
            "change_set_id": self.change_set_id,
            "paths": self.changed_paths,
            "eligible_paths": tuple(
                path for change in self.eligible_changes for path in change.relative_paths
            ),
            "truncated": self.truncated,
        }


@dataclass
class SandboxSession:
    change_set_id: str
    source_root: Path
    temp_root: Path
    snapshot_root: Path
    private_temp: Path
    private_home: Path
    private_cache: Path
    baseline: dict[str, SnapshotEntry]


class SandboxSnapshotService:
    """Create and dispose one isolated snapshot per sandbox command."""

    def __init__(
        self,
        files: WorkspaceFileService,
        *,
        temp_parent: Path | None = None,
        max_files: int = MAX_SNAPSHOT_FILES,
        max_bytes: int = MAX_SNAPSHOT_BYTES,
        max_change_content_bytes: int = MAX_PROMOTION_BYTES,
    ) -> None:
        self.files = files
        if temp_parent is None and sys.platform == "darwin" and Path("/private/tmp").is_dir():
            temp_parent = Path("/private/tmp")
        self.temp_parent = temp_parent
        self.max_files = max_files
        self.max_bytes = max_bytes
        if not 1 <= max_change_content_bytes <= MAX_SNAPSHOT_FILE_BYTES:
            raise ValueError("sandbox change content budget is invalid")
        self.max_change_content_bytes = max_change_content_bytes

    def reserve_temp_root(self) -> Path:
        return Path(tempfile.mkdtemp(prefix="morrow-sandbox-", dir=self.temp_parent)).resolve(
            strict=True
        )

    def prepare(
        self,
        source_root: Path,
        *,
        run_id: str,
        call_id: str,
        temp_root: Path | None = None,
        cancel_event: threading.Event | None = None,
    ) -> SandboxSession:
        source = self._validate_source_root(source_root)
        temp_root = temp_root or self.reserve_temp_root()
        self._validate_reserved_root(temp_root)
        snapshot_root = temp_root / "workspace"
        private_temp = temp_root / "tmp"
        private_home = temp_root / "home"
        private_cache = temp_root / "cache"
        try:
            self._check_cancelled(cancel_event)
            for directory in (snapshot_root, private_temp, private_home, private_cache):
                directory.mkdir()
            baseline = self._copy_tree(source, snapshot_root, cancel_event=cancel_event)
            self._check_cancelled(cancel_event)
            change_set_id = _opaque_id(run_id, call_id, source)
            return SandboxSession(
                change_set_id=change_set_id,
                source_root=source,
                temp_root=temp_root,
                snapshot_root=snapshot_root,
                private_temp=private_temp,
                private_home=private_home,
                private_cache=private_cache,
                baseline=baseline,
            )
        except _SandboxScanLimitExceeded as exc:
            self.cleanup_reserved(temp_root)
            raise SandboxServiceError("sandbox_limit", "沙箱遍历超过目录或时间上限") from exc
        except SandboxServiceError:
            self.cleanup_reserved(temp_root)
            raise
        except OSError as exc:
            self.cleanup_reserved(temp_root)
            raise SandboxServiceError("sandbox_unavailable", "沙箱快照无法创建") from exc

    def collect(
        self, session: SandboxSession, *, cancel_event: threading.Event | None = None
    ) -> SandboxChangeSet:
        self._validate_session_root(session)
        self._check_cancelled(cancel_event)
        try:
            current = self._scan_tree(
                session.snapshot_root, include_raw=True, cancel_event=cancel_event
            )
        except _SandboxScanLimitExceeded:
            # A command-created tree past the snapshot caps cannot be diffed
            # safely (unscanned baseline paths would look deleted), so the
            # change set is empty and only carries the truncated marker.
            return SandboxChangeSet(session.change_set_id, (), True)
        paths = sorted(
            set(session.baseline) | set(current), key=lambda value: (value.casefold(), value)
        )
        changes: list[SandboxChange] = []
        truncated = False
        for relative in paths:
            self._check_cancelled(cancel_event)
            before = session.baseline.get(relative)
            after = current.get(relative)
            if before is not None and after is not None:
                if (
                    before.sha256 == after.sha256
                    and before.mode == after.mode
                    and before.kind == after.kind
                ):
                    continue
                operation = "modified"
            elif before is None and after is not None:
                operation = "created"
            else:
                operation = "deleted"
            if len(changes) >= MAX_PROMOTION_FILES * 4:
                truncated = True
                break
            changes.append(self._change(relative, operation, before, after))
        changes, _ = self._pair_moves(changes)
        truncated = truncated or len(changes) > MAX_PROMOTION_FILES
        return SandboxChangeSet(
            session.change_set_id,
            tuple(changes[:MAX_PROMOTION_FILES]),
            truncated,
        )

    def cleanup(self, session: SandboxSession) -> None:
        self._validate_session_root(session)
        self.cleanup_reserved(session.temp_root)

    def cleanup_reserved(self, temp_root: Path) -> None:
        try:
            metadata = os.lstat(temp_root)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise SandboxServiceError("sandbox_cleanup_failed", "沙箱临时目录清理失败") from exc
        self._validate_reserved_root(temp_root)
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
            raise SandboxServiceError("sandbox_violation", "拒绝清理未验证的沙箱路径")
        self._cleanup_root(temp_root)

    def retain(self, run: ToolRunContext, change_set: SandboxChangeSet) -> None:
        run.retain_change_set(change_set.change_set_id, change_set)

    @staticmethod
    def selected_changes(
        run: ToolRunContext, change_set_id: str, paths: tuple[str, ...]
    ) -> tuple[SandboxChange, ...]:
        value = run.change_set(change_set_id)
        if not isinstance(value, SandboxChangeSet):
            raise SandboxServiceError("sandbox_change_set_not_found", "沙箱变更集合不存在")
        if not paths or len(paths) > MAX_PROMOTION_FILES or len(set(paths)) != len(paths):
            raise SandboxServiceError("sandbox_selection_invalid", "沙箱变更选择无效")
        selected = []
        by_path = {
            path: change for change in value.eligible_changes for path in change.relative_paths
        }
        for path in paths:
            try:
                relative = validate_workspace_relative_path(path, allow_root=False)
            except ValueError:
                raise SandboxServiceError(
                    "sandbox_selection_invalid", "沙箱路径必须是相对路径"
                ) from None
            change = by_path.get(relative)
            if change is None:
                raise SandboxServiceError("sandbox_change_not_eligible", "沙箱变更不可推广")
            if change not in selected:
                selected.append(change)
        return tuple(
            sorted(
                selected,
                key=lambda change: (
                    change.relative_path.casefold(),
                    change.relative_path,
                    (change.destination_path or "").casefold(),
                    change.destination_path or "",
                ),
            )
        )

    def _copy_tree(
        self,
        source: Path,
        destination: Path,
        *,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, SnapshotEntry]:
        baseline: dict[str, SnapshotEntry] = {}
        counters = {
            "files": 0,
            "bytes": 0,
            "entries": 0,
            "deadline": time.monotonic() + MAX_SNAPSHOT_SCAN_SECONDS,
        }
        self._copy_directory(source, destination, "", baseline, counters, cancel_event=cancel_event)
        return baseline

    def _copy_directory(
        self,
        source: Path,
        destination: Path,
        prefix: str,
        baseline: dict[str, SnapshotEntry],
        counters: dict[str, int | float],
        *,
        cancel_event: threading.Event | None = None,
    ) -> None:
        self._check_cancelled(cancel_event)
        try:
            entries = self._directory_entries(source, prefix, counters, cancel_event)
        except OSError as exc:
            raise SandboxServiceError("sandbox_unavailable", "沙箱快照无法读取工作空间") from exc
        for entry in entries:
            if time.monotonic() >= counters["deadline"]:
                raise _SandboxScanLimitExceeded
            self._check_cancelled(cancel_event)
            relative = f"{prefix}/{entry.name}" if prefix else entry.name
            if entry.name in _EXCLUDED_NAMES:
                continue
            source_path = Path(entry.path)
            if self.files.resolver.is_excluded(source_path):
                continue
            destination_path = destination / entry.name
            try:
                mode = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise SandboxServiceError("sandbox_unavailable", "沙箱快照元数据读取失败") from exc
            if stat.S_ISDIR(mode.st_mode):
                destination_path.mkdir()
                self._copy_directory(
                    source_path,
                    destination_path,
                    relative,
                    baseline,
                    counters,
                    cancel_event=cancel_event,
                )
                continue
            if stat.S_ISLNK(mode.st_mode):
                self._copy_symlink(
                    source_path,
                    destination_path,
                    relative,
                    baseline,
                    mode.st_mode,
                    mode.st_mtime_ns,
                )
                continue
            if not stat.S_ISREG(mode.st_mode):
                raise SandboxServiceError("sandbox_limit", "沙箱快照包含不支持的特殊文件")
            if (
                counters["files"] >= self.max_files
                or mode.st_size > self.max_bytes - counters["bytes"]
            ):
                raise SandboxServiceError("sandbox_limit", "沙箱快照超过文件或字节上限")
            raw = self._read_file(source_path, mode.st_size, cancel_event=cancel_event)
            counters["files"] += 1
            counters["bytes"] += len(raw)
            if counters["files"] > self.max_files or counters["bytes"] > self.max_bytes:
                raise SandboxServiceError("sandbox_limit", "沙箱快照超过文件或字节上限")
            destination_path.parent.mkdir(parents=True, exist_ok=True)
            # Copy the bounded bytes used for the baseline, not a second
            # unbounded read of a file which may have changed in between.
            destination_path.write_bytes(raw)
            self._check_cancelled(cancel_event)
            os.chmod(destination_path, stat.S_IMODE(mode.st_mode), follow_symlinks=False)
            baseline[relative] = SnapshotEntry(
                relative_path=relative,
                kind="file",
                sha256=_sha256(raw),
                size=len(raw),
                mode=stat.S_IMODE(mode.st_mode),
                raw=raw if len(raw) <= MAX_PROMOTION_BYTES else None,
                real_mtime_ns=mode.st_mtime_ns,
            )

    def _copy_symlink(
        self,
        source: Path,
        destination: Path,
        relative: str,
        baseline: dict[str, SnapshotEntry],
        mode: int,
        mtime_ns: int,
    ) -> None:
        try:
            target = (source.parent / os.readlink(source)).resolve(strict=False)
            target.relative_to(self.files.resolver.root)
            if self.files.resolver.is_excluded(target):
                return
            link = os.readlink(source)
            destination.symlink_to(link)
        except (OSError, ValueError):
            return
        baseline[relative] = SnapshotEntry(
            relative_path=relative,
            kind="symlink",
            sha256=None,
            size=0,
            mode=stat.S_IMODE(mode),
            raw=None,
            real_mtime_ns=mtime_ns,
        )

    def _directory_entries(self, directory, prefix, counters, cancel_event):
        # Bound enumeration before sorting: wide empty trees must not allocate
        # an unbounded DirEntry list, and depth is checked before recursion.
        if prefix and prefix.count("/") + 1 > MAX_SNAPSHOT_DEPTH:
            raise _SandboxScanLimitExceeded
        entries = []
        with os.scandir(directory) as iterator:
            for entry in iterator:
                self._check_cancelled(cancel_event)
                counters["entries"] += 1
                if (
                    counters["entries"] > MAX_SNAPSHOT_ENTRIES
                    or time.monotonic() >= counters["deadline"]
                ):
                    raise _SandboxScanLimitExceeded
                entries.append(entry)
        return sorted(entries, key=lambda entry: (entry.name.casefold(), entry.name))

    def _scan_tree(
        self,
        root: Path,
        *,
        include_raw: bool,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, SnapshotEntry]:
        result: dict[str, SnapshotEntry] = {}
        counters = {
            "files": 0,
            "bytes": 0,
            "entries": 0,
            "deadline": time.monotonic() + MAX_SNAPSHOT_SCAN_SECONDS,
        }
        self._scan_directory(root, "", result, include_raw, counters, cancel_event=cancel_event)
        return result

    def _scan_directory(
        self,
        directory: Path,
        prefix: str,
        result: dict[str, SnapshotEntry],
        include_raw: bool,
        counters: dict[str, int | float],
        *,
        cancel_event: threading.Event | None = None,
    ) -> None:
        self._check_cancelled(cancel_event)
        try:
            entries = self._directory_entries(directory, prefix, counters, cancel_event)
        except OSError as exc:
            raise SandboxServiceError("sandbox_violation", "沙箱工作目录无法读取") from exc
        for entry in entries:
            if time.monotonic() >= counters["deadline"]:
                raise _SandboxScanLimitExceeded
            self._check_cancelled(cancel_event)
            relative = f"{prefix}/{entry.name}" if prefix else entry.name
            if entry.name in _EXCLUDED_NAMES:
                continue
            path = Path(entry.path)
            if self.files.resolver.is_excluded(path):
                continue
            try:
                mode = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise SandboxServiceError("sandbox_violation", "沙箱变更元数据读取失败") from exc
            if stat.S_ISDIR(mode.st_mode):
                self._scan_directory(
                    path,
                    relative,
                    result,
                    include_raw,
                    counters,
                    cancel_event=cancel_event,
                )
            elif stat.S_ISLNK(mode.st_mode):
                result[relative] = SnapshotEntry(
                    relative, "symlink", None, 0, stat.S_IMODE(mode.st_mode), None, None
                )
            elif stat.S_ISREG(mode.st_mode):
                counters["files"] += 1
                counters["bytes"] += mode.st_size
                if counters["files"] > self.max_files or counters["bytes"] > self.max_bytes:
                    raise _SandboxScanLimitExceeded
                raw = self._read_file(path, mode.st_size, cancel_event=cancel_event)
                result[relative] = SnapshotEntry(
                    relative,
                    "file",
                    _sha256(raw),
                    len(raw),
                    stat.S_IMODE(mode.st_mode),
                    raw if include_raw and len(raw) <= self.max_change_content_bytes else None,
                    mode.st_mtime_ns,
                )
            else:
                raise SandboxServiceError("sandbox_violation", "沙箱生成了不支持的特殊文件")

    def _change(
        self,
        relative: str,
        operation: str,
        before: SnapshotEntry | None,
        after: SnapshotEntry | None,
    ) -> SandboxChange:
        before_raw = before.raw if before is not None else None
        after_raw = after.raw if after is not None else None
        is_text = (before is None or before.kind == "file") and (
            after is None or after.kind == "file"
        )
        diff = ""
        diff_truncated = False
        content: str | None = None
        eligible = False
        if (
            is_text
            and (before is None or before_raw is not None)
            and (after is None or after_raw is not None)
        ):
            try:
                before_text = (before_raw or b"").decode("utf-8")
                after_text = (after_raw or b"").decode("utf-8")
            except UnicodeDecodeError:
                pass
            else:
                mode_changed = (
                    before is not None and after is not None and before.mode != after.mode
                )
                if operation == "deleted":
                    diff, diff_truncated = _structural_diff(
                        f"a/{relative}", "/dev/null", before.size if before else 0
                    )
                else:
                    diff, diff_truncated = _bounded_diff(relative, before_text, after_text)
                eligible = (
                    operation in {"created", "modified", "deleted"}
                    and not mode_changed
                    and (
                        len(after_raw) <= self.max_change_content_bytes
                        if after_raw is not None
                        else len(before_raw or b"") <= self.max_change_content_bytes
                    )
                )
                if eligible and after_raw is not None:
                    content = after_text
        return SandboxChange(
            relative_path=relative,
            operation=operation,
            before_sha256=before.sha256 if before is not None else None,
            after_sha256=after.sha256 if after is not None else None,
            diff=diff,
            diff_truncated=diff_truncated,
            changed_bytes=(before.size if before is not None else 0)
            + (after.size if after is not None else 0),
            eligible=eligible,
            expected_sha256=before.sha256 if before is not None else None,
            content=content,
            before_size=before.size if before is not None else None,
            after_size=after.size if after is not None else None,
            mode=(after.mode if after is not None else before.mode if before is not None else None),
        )

    def _pair_moves(self, changes: list[SandboxChange]) -> tuple[list[SandboxChange], int]:
        deleted: dict[tuple[str, int, int], list[int]] = {}
        created: dict[tuple[str, int, int], list[int]] = {}
        for index, change in enumerate(changes):
            if not change.eligible:
                continue
            if change.operation == "deleted":
                key = (
                    change.before_sha256 or "",
                    change.before_size or 0,
                    change.mode or 0,
                )
                deleted.setdefault(key, []).append(index)
            elif change.operation == "created":
                key = (
                    change.after_sha256 or "",
                    change.after_size or 0,
                    change.mode or 0,
                )
                created.setdefault(key, []).append(index)
        paired_indices: set[int] = set()
        paired: list[SandboxChange] = []
        for key in sorted(set(deleted) & set(created), key=str):
            source_indices = deleted[key]
            destination_indices = created[key]
            if len(source_indices) != 1 or len(destination_indices) != 1:
                continue
            source = changes[source_indices[0]]
            destination = changes[destination_indices[0]]
            if source.before_sha256 is None or destination.after_sha256 is None:
                continue
            source_path = source.relative_path
            destination_path = destination.relative_path
            operation = (
                "renamed" if Path(source_path).parent == Path(destination_path).parent else "moved"
            )
            paired.append(
                SandboxChange(
                    relative_path=source_path,
                    operation=operation,
                    before_sha256=source.before_sha256,
                    after_sha256=destination.after_sha256,
                    diff=_structural_diff(
                        f"a/{source_path}",
                        f"b/{destination_path}",
                        source.before_size or 0,
                    )[0],
                    diff_truncated=False,
                    changed_bytes=0,
                    eligible=True,
                    expected_sha256=source.before_sha256,
                    content=destination.content,
                    source_path=source_path,
                    destination_path=destination_path,
                    before_size=source.before_size,
                    after_size=destination.after_size,
                    mode=source.mode,
                )
            )
            paired_indices.update({source_indices[0], destination_indices[0]})
        remaining = [change for index, change in enumerate(changes) if index not in paired_indices]
        combined = remaining + paired
        combined.sort(
            key=lambda change: (
                change.relative_path.casefold(),
                change.relative_path,
                (change.destination_path or "").casefold(),
                change.destination_path or "",
            )
        )
        return combined, len(paired)

    def _validate_source_root(self, root: Path) -> Path:
        try:
            resolved = root.expanduser().resolve(strict=True)
        except OSError as exc:
            raise SandboxServiceError("sandbox_unavailable", "沙箱工作空间不可用") from exc
        if not resolved.is_dir() or not resolved.is_relative_to(self.files.resolver.root):
            raise SandboxServiceError("sandbox_unavailable", "沙箱工作空间不在冻结根目录内")
        return resolved

    def _validate_reserved_root(self, root: Path) -> None:
        try:
            expected_parent = Path(
                self.temp_parent if self.temp_parent is not None else tempfile.gettempdir()
            ).resolve(strict=True)
            actual_parent = root.parent.resolve(strict=True)
        except OSError as exc:
            raise SandboxServiceError("sandbox_violation", "沙箱临时根目录不可用") from exc
        if (
            not root.is_absolute()
            or actual_parent != expected_parent
            or not root.name.startswith("morrow-sandbox-")
        ):
            raise SandboxServiceError("sandbox_violation", "沙箱临时根目录不受当前服务管理")

    @staticmethod
    def _validate_session_root(session: SandboxSession) -> None:
        if session.temp_root.is_symlink() or not session.temp_root.is_dir():
            raise SandboxServiceError("sandbox_violation", "沙箱临时根目录不可用")
        if not session.snapshot_root.is_relative_to(session.temp_root):
            raise SandboxServiceError("sandbox_violation", "沙箱快照路径无效")

    @staticmethod
    def _check_cancelled(cancel_event: threading.Event | None) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise SandboxServiceError("sandbox_cancelled", "沙箱阶段已取消")

    @classmethod
    def _read_file(
        cls,
        path: Path,
        size: int,
        *,
        cancel_event: threading.Event | None = None,
    ) -> bytes:
        cls._check_cancelled(cancel_event)
        if size > MAX_SNAPSHOT_FILE_BYTES:
            raise SandboxServiceError("sandbox_limit", "沙箱文件超过单文件上限")
        try:
            with path.open("rb") as source:
                raw = source.read(size + 1)
            if len(raw) > size:
                raise SandboxServiceError("sandbox_limit", "沙箱文件在读取期间增长")
        except OSError as exc:
            raise SandboxServiceError("sandbox_unavailable", "沙箱文件读取失败") from exc
        cls._check_cancelled(cancel_event)
        return raw

    @staticmethod
    def _cleanup_root(root: Path) -> None:
        if root.is_symlink() or not root.is_dir() or not root.name.startswith("morrow-sandbox-"):
            raise SandboxServiceError("sandbox_violation", "拒绝清理未验证的沙箱路径")
        try:
            shutil.rmtree(root)
        except OSError as exc:
            raise SandboxServiceError("sandbox_cleanup_failed", "沙箱临时目录清理失败") from exc


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _opaque_id(run_id: str, call_id: str, root: Path) -> str:
    digest = hashlib.sha256(f"{run_id}\0{call_id}\0{root}".encode()).hexdigest()[:24]
    return f"sbx_{digest}"


def _bounded_diff(relative: str, before: str, after: str) -> tuple[str, bool]:
    lines = list(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"a/{relative}",
            tofile=f"b/{relative}",
            lineterm="\n",
        )
    )
    truncated = len(lines) > MAX_DIFF_LINES
    if truncated:
        lines = lines[:MAX_DIFF_LINES]
    text = "".join(lines)
    encoded = text.encode("utf-8")
    if len(encoded) > MAX_DIFF_BYTES:
        text = encoded[:MAX_DIFF_BYTES].decode("utf-8", errors="ignore")
        truncated = True
    return text, truncated


def _structural_diff(source: str, destination: str, size: int) -> tuple[str, bool]:
    return f"--- {source}\n+++ {destination}\n@@ move/delete {size} bytes @@\n", False

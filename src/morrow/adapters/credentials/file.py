"""Plaintext local JSON credential store with POSIX 0600 permissions and atomic replace."""

from __future__ import annotations

import errno
import json
import os
import stat
import tempfile
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout

from morrow.core.credentials import CredentialAccessError, CredentialBackend
from morrow.core.store import DIRECTORY_MODE, FILE_MODE
from morrow.services.workspace import DataRoot

CREDENTIALS_SCHEMA_VERSION = 1
CREDENTIALS_LOCK_TIMEOUT_SECONDS = 5.0
MAX_CREDENTIALS_BYTES = 4 * 1024 * 1024
_READ_CHUNK_BYTES = 64 * 1024
_CORRUPT_MESSAGE = "凭据文件格式损坏或版本不受支持；请修复或重建 credentials.json"
_UNSAFE_MODE_MESSAGE = "凭据文件权限必须为 0600；请收紧 credentials.json 权限后重试（不会自动改权）"
_UNSUPPORTED_FSYNC_ERRNOS = frozenset({errno.EINVAL, errno.ENOTSUP, errno.EBADF})


def _is_posix() -> bool:
    return os.name == "posix"


def _validate_ref(ref: str) -> str:
    if type(ref) is not str or not ref or not ref.strip() or "\x00" in ref:
        raise CredentialAccessError("invalid_ref", "凭据引用无效")
    return ref


def _validate_secret(secret: str) -> str:
    if type(secret) is not str or not secret.strip() or "\x00" in secret:
        raise CredentialAccessError("invalid_secret", "凭据内容无效")
    return secret


def _parse_object_no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _reject_constant(_value: str) -> Any:
    raise ValueError("invalid json constant")


def _parse_document(raw: bytes) -> dict[str, str]:
    try:
        text = raw.decode("utf-8", errors="strict")
        payload = json.loads(
            text,
            object_pairs_hook=_parse_object_no_duplicates,
            parse_constant=_reject_constant,
        )
    except (UnicodeDecodeError, ValueError, TypeError, RecursionError):
        raise CredentialAccessError("corrupt", _CORRUPT_MESSAGE) from None
    if type(payload) is not dict or set(payload.keys()) != {"schema_version", "entries"}:
        raise CredentialAccessError("corrupt", _CORRUPT_MESSAGE)
    version = payload["schema_version"]
    if type(version) is not int or version != CREDENTIALS_SCHEMA_VERSION:
        raise CredentialAccessError("corrupt", _CORRUPT_MESSAGE)
    entries = payload["entries"]
    if type(entries) is not dict:
        raise CredentialAccessError("corrupt", _CORRUPT_MESSAGE)
    parsed: dict[str, str] = {}
    for key, value in entries.items():
        if type(key) is not str or not key or not key.strip() or "\x00" in key:
            raise CredentialAccessError("corrupt", _CORRUPT_MESSAGE)
        if type(value) is not str or not value.strip() or "\x00" in value:
            raise CredentialAccessError("corrupt", _CORRUPT_MESSAGE)
        parsed[key] = value
    return parsed


def _validate_directory(path: Path, *, allow_missing: bool) -> bool:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        if allow_missing:
            return False
        raise CredentialAccessError("denied", "凭据目录不可用；请检查状态目录权限") from None
    except OSError:
        raise CredentialAccessError("denied", "凭据目录不可用；请检查状态目录权限") from None
    if stat.S_ISLNK(info.st_mode):
        raise CredentialAccessError("denied", "凭据目录不能是符号链接；请更换状态目录")
    if not stat.S_ISDIR(info.st_mode):
        raise CredentialAccessError("denied", "凭据目录路径不是目录；请检查状态目录")
    if _is_posix():
        if info.st_uid != os.getuid():
            raise CredentialAccessError("denied", "凭据目录所有者不匹配；请检查状态目录")
        if info.st_mode & 0o022:
            raise CredentialAccessError(
                "denied", "凭据目录权限过宽（组或其他用户可写）；请收紧目录权限后重试"
            )
    return True


def _ensure_private_directory(path: Path) -> None:
    if _validate_directory(path, allow_missing=True):
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=DIRECTORY_MODE)
        try:
            os.mkdir(path, DIRECTORY_MODE)
        except FileExistsError:
            pass
        else:
            if _is_posix():
                os.chmod(path, DIRECTORY_MODE)
    except OSError:
        raise CredentialAccessError("unavailable", "无法创建凭据目录；请检查状态目录权限") from None
    _validate_directory(path, allow_missing=False)


def _validate_lock_file(path: Path) -> None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError:
        raise CredentialAccessError("denied", "凭据锁文件不可用；请检查状态目录权限") from None
    if stat.S_ISLNK(info.st_mode):
        raise CredentialAccessError("denied", "凭据锁文件不能是符号链接；请检查状态目录")
    if not stat.S_ISREG(info.st_mode):
        raise CredentialAccessError("denied", "凭据锁路径必须是普通文件；请检查状态目录")
    if info.st_nlink != 1:
        raise CredentialAccessError("denied", "凭据锁文件存在多个硬链接；请检查状态目录")
    if _is_posix() and info.st_uid != os.getuid():
        raise CredentialAccessError("denied", "凭据锁文件所有者不匹配；请检查状态目录")


def _fsync_directory(path: Path) -> None:
    if not _is_posix():
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    descriptor = os.open(path, flags)
    try:
        try:
            os.fsync(descriptor)
        except OSError as exc:
            if exc.errno not in _UNSUPPORTED_FSYNC_ERRNOS:
                raise
    finally:
        os.close(descriptor)


def _read_fd_bounded(descriptor: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = os.read(descriptor, min(_READ_CHUNK_BYTES, MAX_CREDENTIALS_BYTES - total + 1))
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if total > MAX_CREDENTIALS_BYTES:
            raise CredentialAccessError("corrupt", _CORRUPT_MESSAGE)
        chunks.append(chunk)


class FileCredentialStore:
    """Stores opaque credential refs in ``<state_root>/credentials.json``."""

    def __init__(
        self,
        data_root: DataRoot | Path,
        *,
        lock_timeout: float = CREDENTIALS_LOCK_TIMEOUT_SECONDS,
        failure_injector: Callable[[str], None] | None = None,
    ) -> None:
        self.data_root = data_root if isinstance(data_root, DataRoot) else DataRoot(data_root)
        self.path = self.data_root.credentials_path
        self.lock_path = self.data_root.credentials_lock_path
        self.temp_prefix = f".{self.path.name}."
        self.temp_suffix = ".tmp"
        self.lock_timeout = lock_timeout
        self._failure_injector = failure_injector

    @property
    def source(self) -> CredentialBackend:
        return "file"

    def _fail(self, point: str) -> None:
        if self._failure_injector is not None:
            self._failure_injector(point)

    def _validate_file_stat(self, info: os.stat_result) -> None:
        if not stat.S_ISREG(info.st_mode):
            raise CredentialAccessError("denied", "凭据文件不是普通文件；请检查 credentials.json")
        if info.st_nlink != 1:
            raise CredentialAccessError("denied", "凭据文件存在多个硬链接；请检查 credentials.json")
        if _is_posix():
            if info.st_uid != os.getuid():
                raise CredentialAccessError(
                    "denied", "凭据文件所有者不匹配；请检查 credentials.json"
                )
            if stat.S_IMODE(info.st_mode) != FILE_MODE:
                raise CredentialAccessError("denied", _UNSAFE_MODE_MESSAGE)
        if info.st_size > MAX_CREDENTIALS_BYTES:
            raise CredentialAccessError("corrupt", _CORRUPT_MESSAGE)

    def _read_entries(self) -> tuple[bool, dict[str, str]]:
        root = self.data_root.root
        if not _validate_directory(root, allow_missing=True):
            return False, {}
        use_dir_fd = (
            _is_posix()
            and hasattr(os, "O_DIRECTORY")
            and hasattr(os, "O_NOFOLLOW")
            and os.open in os.supports_dir_fd
        )
        root_fd: int | None = None
        descriptor: int | None = None
        try:
            if use_dir_fd:
                try:
                    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                except FileNotFoundError:
                    return False, {}
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        raise CredentialAccessError(
                            "denied", "凭据目录不能是符号链接；请更换状态目录"
                        ) from None
                    raise CredentialAccessError(
                        "unavailable", "无法访问凭据目录；请检查状态目录权限"
                    ) from None
                root_info = os.fstat(root_fd)
                if not stat.S_ISDIR(root_info.st_mode):
                    raise CredentialAccessError("denied", "凭据目录路径不是目录；请检查状态目录")
                if root_info.st_uid != os.getuid():
                    raise CredentialAccessError("denied", "凭据目录所有者不匹配；请检查状态目录")
                if root_info.st_mode & 0o022:
                    raise CredentialAccessError(
                        "denied", "凭据目录权限过宽（组或其他用户可写）；请收紧目录权限后重试"
                    )
                flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
                try:
                    descriptor = os.open(self.path.name, flags, dir_fd=root_fd)
                except FileNotFoundError:
                    return False, {}
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        raise CredentialAccessError(
                            "denied", "凭据文件不能是符号链接；请检查 credentials.json"
                        ) from None
                    raise CredentialAccessError(
                        "unavailable", "无法读取凭据文件；请检查 credentials.json 与目录权限"
                    ) from None
            else:
                try:
                    link_info = os.lstat(self.path)
                except FileNotFoundError:
                    return False, {}
                except OSError:
                    raise CredentialAccessError(
                        "unavailable", "无法读取凭据文件；请检查 credentials.json 与目录权限"
                    ) from None
                if stat.S_ISLNK(link_info.st_mode):
                    raise CredentialAccessError(
                        "denied", "凭据文件不能是符号链接；请检查 credentials.json"
                    )
                self._validate_file_stat(link_info)
                flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
                try:
                    descriptor = os.open(self.path, flags)
                except FileNotFoundError:
                    return False, {}
                except OSError:
                    raise CredentialAccessError(
                        "unavailable", "无法读取凭据文件；请检查 credentials.json 与目录权限"
                    ) from None
            file_info = os.fstat(descriptor)
            self._validate_file_stat(file_info)
            try:
                raw = _read_fd_bounded(descriptor)
            except CredentialAccessError:
                raise
            except OSError:
                raise CredentialAccessError(
                    "unavailable", "无法读取凭据文件；请检查 credentials.json 与目录权限"
                ) from None
        finally:
            if descriptor is not None:
                os.close(descriptor)
            if root_fd is not None:
                os.close(root_fd)
        return True, _parse_document(raw)

    @contextmanager
    def _locked_modify(self):
        _ensure_private_directory(self.data_root.root)
        _ensure_private_directory(self.data_root.locks_path)
        _validate_lock_file(self.lock_path)
        lock = FileLock(
            str(self.lock_path),
            timeout=self.lock_timeout,
            mode=FILE_MODE,
            fallback_to_soft=False,
            preserve_lock_file=True,
        )
        try:
            lock.acquire()
        except Timeout:
            raise CredentialAccessError("locked", "凭据存储正被其他进程占用；请稍后重试") from None
        except OSError:
            raise CredentialAccessError("unavailable", "凭据锁不可用；请检查状态目录权限") from None
        try:
            _validate_lock_file(self.lock_path)
            yield
        finally:
            lock.release()

    def _atomic_write(self, entries: dict[str, str]) -> None:
        payload = (
            json.dumps(
                {
                    "schema_version": CREDENTIALS_SCHEMA_VERSION,
                    "entries": entries,
                },
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            ).encode("utf-8")
            + b"\n"
        )
        if len(payload) > MAX_CREDENTIALS_BYTES:
            raise CredentialAccessError("capacity_exceeded", "凭据存储容量不足，未保存更改")
        fd: int | None = None
        temp_path: Path | None = None
        try:
            self._fail("temporary_write")
            fd, temp_name = tempfile.mkstemp(
                prefix=self.temp_prefix,
                suffix=self.temp_suffix,
                dir=self.data_root.root,
            )
            temp_path = Path(temp_name)
            if _is_posix():
                os.fchmod(fd, FILE_MODE)
                if stat.S_IMODE(os.fstat(fd).st_mode) != FILE_MODE:
                    raise CredentialAccessError("denied", "无法设置凭据临时文件权限为 0600")
            handle = os.fdopen(fd, "wb")
            fd = None
            with handle:
                handle.write(payload)
                handle.flush()
                self._fail("fsync")
                os.fsync(handle.fileno())
            self._fail("replace")
            os.replace(temp_path, self.path)
            temp_path = None
            try:
                self._fail("directory_fsync")
                _fsync_directory(self.data_root.root)
            except OSError:
                raise CredentialAccessError(
                    "unavailable", "凭据已写入但持久化结果未确认；请重新核对状态"
                ) from None
        except CredentialAccessError:
            raise
        except OSError:
            raise CredentialAccessError(
                "unavailable", "凭据文件写入失败；请检查磁盘空间与目录权限"
            ) from None
        finally:
            if fd is not None:
                os.close(fd)
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    def get(self, ref: str) -> str | None:
        _validate_ref(ref)
        existed, entries = self._read_entries()
        if not existed:
            return None
        return entries.get(ref)

    def set(self, ref: str, secret: str) -> None:
        _validate_ref(ref)
        _validate_secret(secret)
        with self._locked_modify():
            _existed, entries = self._read_entries()
            entries[ref] = secret
            self._atomic_write(entries)

    def delete(self, ref: str) -> None:
        _validate_ref(ref)
        existed, entries = self._read_entries()
        if not existed or ref not in entries:
            return
        with self._locked_modify():
            existed, entries = self._read_entries()
            if not existed or ref not in entries:
                return
            del entries[ref]
            self._atomic_write(entries)


__all__ = [
    "CREDENTIALS_LOCK_TIMEOUT_SECONDS",
    "CREDENTIALS_SCHEMA_VERSION",
    "MAX_CREDENTIALS_BYTES",
    "FileCredentialStore",
]

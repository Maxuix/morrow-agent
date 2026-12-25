"""Contract and security tests for FileCredentialStore."""

from __future__ import annotations

import errno
import json
import multiprocessing
import os
import stat
import sys
from pathlib import Path

import pytest
from filelock import FileLock

from morrow.adapters.credentials.file import (
    CREDENTIALS_SCHEMA_VERSION,
    FileCredentialStore,
)
from morrow.core.credentials import CredentialAccessError
from morrow.core.store import DIRECTORY_MODE, FILE_MODE
from morrow.services.workspace import DataRoot


def _barrier_worker(
    state_root_str: str,
    err_path_str: str,
    ref: str,
    secret: str,
    barrier,
) -> None:
    try:
        store = FileCredentialStore(Path(state_root_str))
        barrier.wait(timeout=10)
        store.set(ref, secret)
    except BaseException as exc:  # pragma: no cover - surfaced by parent assertion
        Path(err_path_str).write_text(f"{ref}: {type(exc).__name__}: {exc}", encoding="utf-8")


def _hold_lock_worker(lock_path_str: str, acquired_evt, release_evt) -> None:
    lock = FileLock(lock_path_str, timeout=5, mode=FILE_MODE, preserve_lock_file=True)
    with lock:
        acquired_evt.set()
        release_evt.wait(timeout=10)


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits test")
def test_new_file_and_directories_use_private_permissions(tmp_path):
    root = tmp_path / "state"
    store = FileCredentialStore(root)
    assert store.source == "file"

    store.set("provider:demo:abcd", "synthetic-secret-value")

    assert stat.S_IMODE(root.lstat().st_mode) == DIRECTORY_MODE
    assert stat.S_IMODE((root / "locks").lstat().st_mode) == DIRECTORY_MODE
    assert stat.S_IMODE(store.path.lstat().st_mode) == FILE_MODE
    assert store.get("provider:demo:abcd") == "synthetic-secret-value"
    payload = json.loads(store.path.read_text(encoding="utf-8"))
    assert payload == {
        "schema_version": CREDENTIALS_SCHEMA_VERSION,
        "entries": {"provider:demo:abcd": "synthetic-secret-value"},
    }
    assert list(root.glob(".credentials.json.*.tmp")) == []


def test_two_state_roots_are_isolated_and_read_does_not_create(tmp_path):
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    first = FileCredentialStore(first_root)
    second = FileCredentialStore(second_root)

    assert first.get("provider:demo:1") is None
    assert not first_root.exists()
    assert not first.path.exists()
    assert not first.lock_path.exists()

    first.delete("provider:demo:1")
    assert not first_root.exists()
    assert not first.path.exists()

    first.set("provider:demo:1", "first-secret")
    assert second.get("provider:demo:1") is None
    assert not second_root.exists()

    second.set("provider:demo:1", "second-secret")
    assert first.get("provider:demo:1") == "first-secret"
    assert second.get("provider:demo:1") == "second-secret"


def test_delete_is_idempotent_and_preserves_empty_valid_document(tmp_path):
    store = FileCredentialStore(tmp_path / "state")
    store.set("provider:demo:1", "secret-1")
    store.set("mcp:abc:TOKEN", "secret-2")
    store.delete("missing:ref")
    assert store.get("provider:demo:1") == "secret-1"

    store.delete("provider:demo:1")
    assert store.get("provider:demo:1") is None
    assert store.get("mcp:abc:TOKEN") == "secret-2"

    store.delete("mcp:abc:TOKEN")
    assert store.path.is_file()
    assert json.loads(store.path.read_text(encoding="utf-8")) == {
        "schema_version": CREDENTIALS_SCHEMA_VERSION,
        "entries": {},
    }


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits test")
@pytest.mark.parametrize("bad_mode", [0o640, 0o644, 0o666])
def test_permissive_file_mode_is_rejected_without_auto_chmod(tmp_path, bad_mode):
    root = tmp_path / "state"
    store = FileCredentialStore(root)
    store.set("provider:demo:1", "secret-1")
    os.chmod(store.path, bad_mode)

    with pytest.raises(CredentialAccessError) as caught:
        store.get("provider:demo:1")
    assert caught.value.code == "denied"
    assert "0600" in caught.value.message
    assert "Keychain" not in caught.value.message
    assert stat.S_IMODE(store.path.lstat().st_mode) == bad_mode

    with pytest.raises(CredentialAccessError) as write_err:
        store.set("provider:demo:2", "secret-2")
    assert write_err.value.code == "denied"
    assert stat.S_IMODE(store.path.lstat().st_mode) == bad_mode


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits test")
@pytest.mark.parametrize("bad_mode", [0o775, 0o777])
def test_writable_directory_is_rejected_without_auto_chmod(tmp_path, bad_mode):
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    os.chmod(root, bad_mode)
    store = FileCredentialStore(root)

    with pytest.raises(CredentialAccessError) as caught:
        store.get("provider:demo:1")
    assert caught.value.code == "denied"
    assert stat.S_IMODE(root.lstat().st_mode) == bad_mode

    with pytest.raises(CredentialAccessError) as write_err:
        store.set("provider:demo:1", "secret-1")
    assert write_err.value.code == "denied"
    assert stat.S_IMODE(root.lstat().st_mode) == bad_mode


@pytest.mark.skipif(os.name != "posix", reason="POSIX symlink/hardlink/FIFO test")
def test_symlinks_hardlinks_and_fifos_are_rejected(tmp_path):
    # 1. Symlinked root (including dangling)
    dangling_root = tmp_path / "dangling-root"
    dangling_root.symlink_to(tmp_path / "nonexistent")
    with pytest.raises(CredentialAccessError) as err:
        FileCredentialStore(dangling_root).get("a")
    assert err.value.code == "denied"
    with pytest.raises(CredentialAccessError) as err:
        FileCredentialStore(dangling_root).set("a", "secret")
    assert err.value.code == "denied"

    # 2. Symlinked locks dir (including dangling)
    root2 = tmp_path / "state-locks-sym"
    root2.mkdir(mode=0o700)
    (root2 / "locks").symlink_to(tmp_path / "missing-locks")
    with pytest.raises(CredentialAccessError) as err:
        FileCredentialStore(root2).set("a", "secret")
    assert err.value.code == "denied"

    # 3. Symlinked target file (including dangling)
    root3 = tmp_path / "state-file-sym"
    root3.mkdir(mode=0o700)
    (root3 / "credentials.json").symlink_to(tmp_path / "missing-creds.json")
    with pytest.raises(CredentialAccessError) as err:
        FileCredentialStore(root3).get("a")
    assert err.value.code == "denied"
    with pytest.raises(CredentialAccessError) as err:
        FileCredentialStore(root3).set("a", "secret")
    assert err.value.code == "denied"

    # 4. Symlinked lock file
    root4 = tmp_path / "state-lock-sym"
    (root4 / "locks").mkdir(parents=True, mode=0o700)
    os.chmod(root4, 0o700)
    os.chmod(root4 / "locks", 0o700)
    (root4 / "locks" / "credentials.lock").symlink_to(tmp_path / "missing.lock")
    with pytest.raises(CredentialAccessError) as err:
        FileCredentialStore(root4).set("a", "secret")
    assert err.value.code == "denied"

    # 5. Hardlinked target file
    root5 = tmp_path / "state-hardlink"
    store5 = FileCredentialStore(root5)
    store5.set("a", "secret")
    os.link(store5.path, tmp_path / "alias.json")
    with pytest.raises(CredentialAccessError) as err:
        store5.get("a")
    assert err.value.code == "denied"
    with pytest.raises(CredentialAccessError) as err:
        store5.set("b", "secret-2")
    assert err.value.code == "denied"

    # 6. Hardlinked lock file
    root6 = tmp_path / "state-lock-hardlink"
    store6 = FileCredentialStore(root6)
    store6.set("a", "secret")
    os.link(store6.lock_path, tmp_path / "alias.lock")
    with pytest.raises(CredentialAccessError) as err:
        store6.set("b", "secret-2")
    assert err.value.code == "denied"

    # 7. FIFO target file (non-blocking)
    root7 = tmp_path / "state-fifo"
    root7.mkdir(mode=0o700)
    os.mkfifo(root7 / "credentials.json", 0o600)
    with pytest.raises(CredentialAccessError) as err:
        FileCredentialStore(root7).get("a")
    assert err.value.code == "denied"

    # 8. FIFO lock file
    root8 = tmp_path / "state-lock-fifo"
    (root8 / "locks").mkdir(parents=True, mode=0o700)
    os.chmod(root8, 0o700)
    os.chmod(root8 / "locks", 0o700)
    os.mkfifo(root8 / "locks" / "credentials.lock", 0o600)
    with pytest.raises(CredentialAccessError) as err:
        FileCredentialStore(root8).set("a", "secret")
    assert err.value.code == "denied"


@pytest.mark.parametrize(
    "raw_payload",
    [
        b"\xff\xfe\x00not-utf8",
        b"{bad json synthetic-secret-marker",
        b'{"schema_version": 2, "entries": {}}',
        b'{"schema_version": true, "entries": {}}',
        b'{"schema_version": "1", "entries": {}}',
        b'{"schema_version": 1, "entries": {}, "extra": 1}',
        b'{"schema_version": 1}',
        b'{"schema_version": 1, "entries": []}',
        b'{"schema_version": 1, "entries": {"a": "1", "a": "2"}}',
        b'{"schema_version": 1, "entries": {"": "secret"}}',
        b'{"schema_version": 1, "entries": {"   ": "secret"}}',
        b'{"schema_version": 1, "entries": {"a": 123}}',
        b'{"schema_version": 1, "entries": {"a": "   "}}',
        b'{"schema_version": NaN, "entries": {}}',
    ],
)
def test_corrupt_documents_fail_closed_without_overwrite_or_leak(tmp_path, raw_payload):
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    store = FileCredentialStore(root)
    store.path.write_bytes(raw_payload)
    if os.name == "posix":
        os.chmod(store.path, FILE_MODE)

    for action in (lambda: store.get("a"), lambda: store.set("b", "new-secret")):
        with pytest.raises(CredentialAccessError) as caught:
            action()
        assert caught.value.code == "corrupt"
        assert "synthetic-secret-marker" not in caught.value.message
        assert "Keychain" not in caught.value.message
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is None or caught.value.__suppress_context__ is True
        assert store.path.read_bytes() == raw_payload


def test_lock_timeout_reports_locked_without_sleep(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    root = tmp_path / "state"
    (root / "locks").mkdir(parents=True, mode=0o700)
    if os.name == "posix":
        os.chmod(root, 0o700)
        os.chmod(root / "locks", 0o700)
    lock_path = DataRoot(root).credentials_lock_path
    acquired = ctx.Event()
    release = ctx.Event()
    holder = ctx.Process(target=_hold_lock_worker, args=(str(lock_path), acquired, release))
    holder.start()
    try:
        assert acquired.wait(timeout=10)
        store = FileCredentialStore(root, lock_timeout=0.05)
        with pytest.raises(CredentialAccessError) as caught:
            store.set("provider:demo:1", "secret")
        assert caught.value.code == "locked"
    finally:
        release.set()
        holder.join(timeout=10)
        assert holder.exitcode == 0


def test_concurrent_process_writes_do_not_lose_entries(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    root = tmp_path / "state"
    workers = 6
    barrier = ctx.Barrier(workers)
    err_paths = [tmp_path / f"worker-{i}.err" for i in range(workers)]
    processes = [
        ctx.Process(
            target=_barrier_worker,
            args=(str(root), str(err_paths[i]), f"provider:w{i}:ref", f"secret-{i}", barrier),
        )
        for i in range(workers)
    ]
    for proc in processes:
        proc.start()
    for proc in processes:
        proc.join(timeout=15)
        assert proc.exitcode == 0
    errors = [p.read_text(encoding="utf-8") for p in err_paths if p.exists()]
    assert errors == []

    store = FileCredentialStore(root)
    for i in range(workers):
        assert store.get(f"provider:w{i}:ref") == f"secret-{i}"


@pytest.mark.parametrize("stage", ["temporary_write", "fsync", "replace"])
def test_pre_replace_faults_preserve_old_file_and_leave_no_temp(tmp_path, stage):
    root = tmp_path / "state"
    seed = FileCredentialStore(root)
    seed.set("provider:demo:old", "old-secret")
    before = seed.path.read_bytes()

    def inject(point: str) -> None:
        if point == stage:
            raise OSError(errno.EIO, "injected failure")

    faulty = FileCredentialStore(root, failure_injector=inject)
    with pytest.raises(CredentialAccessError) as caught:
        faulty.set("provider:demo:new", "new-secret")
    assert caught.value.code == "unavailable"
    assert seed.path.read_bytes() == before
    assert list(root.glob(".credentials.json.*.tmp")) == []
    assert not list(root.glob("*.bak"))


def test_post_replace_directory_fsync_fault_reports_unconfirmed_persistence(tmp_path):
    root = tmp_path / "state"
    seed = FileCredentialStore(root)
    seed.set("provider:demo:old", "old-secret")

    def inject_io(point: str) -> None:
        if point == "directory_fsync":
            raise OSError(errno.EIO, "injected dir fsync error")

    faulty = FileCredentialStore(root, failure_injector=inject_io)
    with pytest.raises(CredentialAccessError) as caught:
        faulty.set("provider:demo:new", "new-secret")
    assert caught.value.code == "unavailable"
    assert "未确认" in caught.value.message
    assert "回滚" not in caught.value.message
    assert seed.get("provider:demo:new") == "new-secret"
    assert list(root.glob(".credentials.json.*.tmp")) == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory fsync test")
@pytest.mark.parametrize("code", [errno.EINVAL, errno.ENOTSUP, errno.EBADF])
def test_unsupported_directory_fsync_errno_degrades_cleanly(tmp_path, monkeypatch, code):
    import morrow.adapters.credentials.file as file_mod

    real_fsync = file_mod.os.fsync

    def fake_fsync(fd: int) -> None:
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            raise OSError(code, "unsupported")
        real_fsync(fd)

    monkeypatch.setattr(file_mod.os, "fsync", fake_fsync)
    store = FileCredentialStore(tmp_path / "state")
    store.set("provider:demo:1", "secret-1")
    assert store.get("provider:demo:1") == "secret-1"


def test_file_store_never_imports_keyring(tmp_path, monkeypatch):
    monkeypatch.delitem(sys.modules, "keyring", raising=False)
    blocked = []

    def fail_import(name, *args, **kwargs):
        if name == "keyring" or name.startswith("keyring."):
            blocked.append(name)
            raise AssertionError("keyring must not be imported in file mode")
        return real_import(name, *args, **kwargs)

    import builtins

    real_import = builtins.__import__
    monkeypatch.setattr(builtins, "__import__", fail_import)
    store = FileCredentialStore(tmp_path / "state")
    store.set("provider:demo:1", "secret-1")
    assert store.get("provider:demo:1") == "secret-1"
    store.delete("provider:demo:1")
    assert blocked == []


def test_write_capacity_checks_encoded_document_before_replace(tmp_path, monkeypatch):
    from morrow.adapters.credentials import file

    store = FileCredentialStore(tmp_path)
    store.set("original", "value")
    before = store.path.read_bytes()
    monkeypatch.setattr(file, "MAX_CREDENTIALS_BYTES", len(before) + 24)
    with pytest.raises(CredentialAccessError) as failure:
        store.set("other", "界" * 10)
    assert failure.value.code == "capacity_exceeded"
    assert store.path.read_bytes() == before
    assert store.get("original") == "value"
    assert not list(tmp_path.glob("*.tmp"))

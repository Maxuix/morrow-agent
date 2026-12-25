"""Operational backup bundle and isolated restore verification."""

from __future__ import annotations

import hashlib
import json
import random
import tracemalloc

import pytest

from fixtures.testing import FixedClock, FixedIdSource
from morrow.adapters.state.artifacts import FilesystemArtifactStore
from morrow.adapters.state.journal import SqliteOperationalJournal
from morrow.adapters.state.operational import BusyRetryPolicy, OperationalStore
from morrow.application.artifacts import ArtifactService
from morrow.application.backup import BackupBundleError, OperationalBackupService
from morrow.application.backup_service import BackupError, _copy_verified_file, _hash_file
from morrow.core.artifacts import ArtifactKind
from morrow.core.domain import DurableSession
from morrow.core.store import OperationalStoreLayout


def test_large_backup_hash_and_verified_copy_use_bounded_memory(tmp_path):
    source, destination = tmp_path / "database", tmp_path / "restored"
    block = b"m" * (1024 * 1024)
    digest = hashlib.sha256()
    for blocks in (4, 24):
        with source.open("ab") as stream:
            for _ in range(blocks):
                stream.write(block)
                digest.update(block)
        tracemalloc.start()
        try:
            signature = _hash_file(source)
            _copy_verified_file(source, destination, expected_digest=signature[0])
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert peak < 4 * len(block)
        assert signature == (digest.hexdigest(), source.stat().st_size)
        assert _hash_file(destination) == signature

    with pytest.raises(BackupError, match="source file changed"):
        _copy_verified_file(source, destination, expected_digest="0" * 64)
    assert _hash_file(destination) == signature
    assert set(tmp_path.iterdir()) == {source, destination}


def test_backup_contains_database_manifest_artifacts_and_detects_changed_restore_bytes(tmp_path):
    store = OperationalStore(
        tmp_path / "state",
        clock=FixedClock(),
        retry_policy=BusyRetryPolicy(
            busy_timeout_ms=0, sleep=lambda _delay: None, rng=random.Random(0)
        ),
        maintenance_timeout=0,
    )
    handle = store.initialize()
    journal = SqliteOperationalJournal(handle)
    journal.create_session(DurableSession(session_id="ses_1", workspace_id="ws_1"))
    artifacts = ArtifactService(
        journal=journal,
        filesystem=FilesystemArtifactStore(OperationalStoreLayout.from_root(tmp_path / "state")),
        workspace_id="ws_1",
        id_source=FixedIdSource(),
    )
    artifact = artifacts.publish_bytes(b"safe output", kind=ArtifactKind.COMMAND_OUTPUT)
    backup = OperationalBackupService(store, journal=journal)
    report = backup.create("fixture")
    bundle = store.layout.backups_dir / report.bundle_name
    assert report.integrity_ok
    assert (bundle / "database.sqlite").is_file()
    assert (bundle / "manifest.json").is_file()
    assert (bundle / "manifest.sha256").is_file()
    assert (bundle / "artifacts" / artifact.filename).read_bytes() == b"safe output"
    assert backup.verify(bundle).ok

    manifest = bundle / "manifest.json"
    manifest_bytes = manifest.read_bytes()
    digest_bytes = (bundle / "manifest.sha256").read_bytes()
    payload = json.loads(manifest_bytes)
    payload["created_at"] = "2026-08-19T00:00:01Z"
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    changed_manifest = backup.verify(bundle)
    assert not changed_manifest.ok
    assert "manifest_invalid" in changed_manifest.issues

    # Restore the signed manifest so the artifact corruption is assessed independently.
    manifest.write_bytes(manifest_bytes)
    (bundle / "manifest.sha256").write_bytes(digest_bytes)

    target = bundle / "artifacts" / artifact.filename
    target.write_bytes(b"changed")
    verified = backup.verify(bundle)
    assert not verified.ok
    assert "artifact_changed" in verified.issues
    handle.close()


def test_backup_creation_fails_closed_when_an_available_artifact_is_missing(tmp_path):
    store = OperationalStore(
        tmp_path / "state",
        clock=FixedClock(),
        retry_policy=BusyRetryPolicy(
            busy_timeout_ms=0, sleep=lambda _delay: None, rng=random.Random(0)
        ),
        maintenance_timeout=0,
    )
    handle = store.initialize()
    journal = SqliteOperationalJournal(handle)
    journal.create_session(DurableSession(session_id="ses_1", workspace_id="ws_1"))
    filesystem = FilesystemArtifactStore(OperationalStoreLayout.from_root(tmp_path / "state"))
    artifacts = ArtifactService(
        journal=journal,
        filesystem=filesystem,
        workspace_id="ws_1",
        id_source=FixedIdSource(),
    )
    artifact = artifacts.publish_bytes(b"missing later", kind=ArtifactKind.COMMAND_OUTPUT)
    filesystem.existing_final_path(artifact.artifact_id).unlink()
    backup = OperationalBackupService(store, journal=journal)
    with pytest.raises(BackupBundleError, match="could not be completed"):
        backup.create("missing-artifact")
    assert not (store.layout.backups_dir / "missing-artifact.bundle").exists()
    handle.close()

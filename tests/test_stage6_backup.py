"""Stage 6 Backup creation, verification and isolated restore."""

from __future__ import annotations

import hashlib
import json
import os
import random
import stat

from typer.testing import CliRunner

from fixtures.credentials import MemoryCredentialStore
from fixtures.testing import FixedClock, FixedIdSource
from morrow.adapters.state.artifacts import FilesystemArtifactStore
from morrow.adapters.state.extension_yaml import ExtensionYamlStore
from morrow.adapters.state.journal import SqliteOperationalJournal
from morrow.adapters.state.operational import BusyRetryPolicy, OperationalStore
from morrow.application.artifacts import ArtifactService
from morrow.application.backup import OperationalBackupService
from morrow.application.doctor import OperationalDoctor
from morrow.bootstrap import build_application, build_skill_services
from morrow.core.artifacts import ArtifactKind
from morrow.core.domain import DurableSession
from morrow.core.skills.bindings import GlobalExtensionDocument
from morrow.interfaces.cli import app as cli_app


def _store(tmp_path):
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
    return store, handle, journal


def test_stage6_current_round_trip_without_secret_authorities(tmp_path):
    store, handle, journal = _store(tmp_path)
    artifact = ArtifactService(
        journal=journal,
        filesystem=FilesystemArtifactStore(store.layout),
        workspace_id="ws_1",
        id_source=FixedIdSource(),
    ).publish_bytes(b"stage6 artifact", kind=ArtifactKind.COMMAND_OUTPUT)
    ExtensionYamlStore(store.layout.data_root).write_global(GlobalExtensionDocument())
    backup = OperationalBackupService(store, journal=journal)

    report = backup.create("stage6-fixture")
    bundle = store.layout.backups_dir / report.bundle_name
    assert report.integrity_ok
    assert (
        json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))["manifest_version"] == 2
    )
    assert backup.verify(bundle).ok

    restored = backup.restore(bundle, tmp_path / "restored")
    assert restored.ok
    assert (tmp_path / "restored" / "store" / "operational.sqlite").is_file()
    assert (tmp_path / "restored" / "extensions.yaml").is_file()
    assert (bundle / "artifacts" / artifact.filename).read_bytes() == b"stage6 artifact"
    assert not (tmp_path / "restored" / "credentials").exists()
    assert OperationalStore(tmp_path / "restored").classify().ok
    handle.close()


def test_stage6_current_rejects_manifest_file_tampering(tmp_path):
    store, handle, journal = _store(tmp_path)
    backup = OperationalBackupService(store, journal=journal)
    report = backup.create("stage6-tamper")
    bundle = store.layout.backups_dir / report.bundle_name
    manifest = bundle / "manifest.json"
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload["workspace_ids"] = ["ws_2"]
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    assert not backup.verify(bundle).ok
    handle.close()


def test_stage6_current_rejects_symlinks_and_unsafe_restore_parents(tmp_path):
    store, handle, journal = _store(tmp_path)
    backup = OperationalBackupService(store, journal=journal)
    report = backup.create("stage6-paths")
    bundle = store.layout.backups_dir / report.bundle_name

    real_parent = tmp_path / "real-parent"
    real_parent.mkdir()
    unsafe_parent = tmp_path / "unsafe-parent"
    unsafe_parent.mkdir()
    os.symlink(real_parent, unsafe_parent / "link")
    restored = backup.restore(bundle, unsafe_parent / "link" / "restored")
    assert not restored.ok
    assert restored.issues == ("restore_target_unavailable",)
    assert not (real_parent / "restored").exists()

    os.symlink(bundle / "database.sqlite", bundle / "unexpected-link")
    verification = backup.verify(bundle)
    assert not verification.ok
    assert "symlink_present" in verification.issues
    handle.close()


def test_stage6_current_copies_only_referenced_managed_skill_and_doctor_detects_drift(tmp_path):
    app = build_application(
        state_root=tmp_path / "state",
        credentials=MemoryCredentialStore(),
        id_source=FixedIdSource(),
    )
    store = OperationalStore(app.data_root.root, maintenance_timeout=0)
    handle = store.initialize()
    journal = SqliteOperationalJournal(handle)
    journal.create_session(DurableSession(session_id="ses_1", workspace_id="ws_1"))
    services = build_skill_services(app, journal=journal, workspace_id="ws_1")
    source = tmp_path / "skill-source"
    source.mkdir()
    (source / "SKILL.md").write_text(
        "---\nname: Backup Skill\nversion: 1.0.0\n---\n# backup\n", encoding="utf-8"
    )
    first = services.lifecycle.install(source, confirmed=True)
    installed = services.lifecycle.install(source, confirmed=True)
    services.lifecycle.enable("backup-skill")

    backup = OperationalBackupService(store, journal=journal)
    report = backup.create("stage6-skill")
    bundle = store.layout.backups_dir / report.bundle_name
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    assert {item["version_id"] for item in manifest["skill_versions"]} == {
        first.version_id,
        installed.version_id,
    }
    assert (bundle / "skills" / "imported" / "backup-skill" / first.version_id).is_dir()
    assert (bundle / "skills" / "imported" / "backup-skill" / installed.version_id).is_dir()
    assert backup.verify(bundle).ok

    doctor = OperationalDoctor(store).inspect("ws_1")
    assert "skill_package_drift" not in {issue.code for issue in doctor.issues}
    package = app.data_root.root / "skills" / "imported" / "backup-skill" / installed.version_id
    (package / "package" / "SKILL.md").write_text("# drift\n", encoding="utf-8")
    drift = OperationalDoctor(store).inspect("ws_1")
    assert any(issue.code == "skill_package_drift" for issue in drift.issues)

    envelope_path = package / "managed-version.json"
    envelope = json.loads(envelope_path.read_text(encoding="utf-8"))
    envelope["effective_trust"] = "builtin"
    envelope["source_kind"] = "builtin"
    envelope["envelope_sha256"] = hashlib.sha256(
        json.dumps(
            {key: value for key, value in envelope.items() if key != "envelope_sha256"},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    envelope_path.write_text(json.dumps(envelope), encoding="utf-8")
    spoofed = OperationalDoctor(store).inspect("ws_1")
    assert any(issue.code == "skill_package_drift" for issue in spoofed.issues)
    handle.close()


def test_stage6_backup_and_restore_preserve_skill_executable_mode(tmp_path):
    app = build_application(
        state_root=tmp_path / "state",
        credentials=MemoryCredentialStore(),
        id_source=FixedIdSource(),
    )
    store = OperationalStore(app.data_root.root, maintenance_timeout=0)
    handle = store.initialize()
    journal = SqliteOperationalJournal(handle)
    journal.create_session(DurableSession(session_id="ses_1", workspace_id="ws_1"))
    services = build_skill_services(app, journal=journal, workspace_id="ws_1")
    source = tmp_path / "executable-skill-source"
    source.mkdir()
    (source / "SKILL.md").write_text(
        "---\nname: Executable Skill\nversion: 1.0.0\n---\n# executable\n", encoding="utf-8"
    )
    scripts = source / "scripts"
    scripts.mkdir()
    script = scripts / "report.sh"
    script.write_text("#!/bin/sh\nprintf 'ok\\n'\n", encoding="utf-8")
    script.chmod(0o755)
    installed = services.lifecycle.install(source, confirmed=True)

    backup = OperationalBackupService(store, journal=journal)
    report = backup.create("executable-skill")
    bundle = store.layout.backups_dir / report.bundle_name
    copied = (
        bundle
        / "skills"
        / "imported"
        / "executable-skill"
        / installed.version_id
        / "package"
        / "scripts"
        / "report.sh"
    )
    assert report.integrity_ok
    assert backup.verify(bundle).ok
    assert copied.is_file()
    assert copied.stat().st_mode & stat.S_IXUSR

    restored_root = tmp_path / "restored"
    restored = backup.restore(bundle, restored_root)
    restored_script = (
        restored_root
        / "skills"
        / "imported"
        / "executable-skill"
        / installed.version_id
        / "package"
        / "scripts"
        / "report.sh"
    )
    assert restored.ok
    assert restored_script.is_file()
    assert restored_script.stat().st_mode & stat.S_IXUSR
    handle.close()


def test_current_backup_is_the_only_state_backup_cli_format(tmp_path):
    root = tmp_path / "state"
    OperationalStore(root, maintenance_timeout=0).initialize().close()
    result = CliRunner().invoke(
        cli_app,
        [
            "state",
            "backup",
            "--name",
            "stage6-cli",
            "--state-root",
            str(root),
        ],
    )
    assert result.exit_code == 0, result.output
    manifest = root / "backups" / "operational" / "stage6-cli.bundle" / "manifest.json"
    assert json.loads(manifest.read_text(encoding="utf-8"))["manifest_version"] == 2


def test_stage6_backup_captures_and_restores_preset_preferences(tmp_path):
    from morrow.adapters.state.preset_preference_yaml import AgentPresetPreferenceYamlStore
    from morrow.core.agent_presets import AgentPresetPreference, AgentPresetPreferenceDocument
    from morrow.core.execution_selections import ExplicitGenerationSelection
    from morrow.core.models import ModelRef

    store, handle, journal = _store(tmp_path)
    preferences = AgentPresetPreferenceYamlStore(store.layout.data_root)
    written = preferences.write(
        "ws_1",
        AgentPresetPreferenceDocument(
            presets=(
                AgentPresetPreference(
                    definition_id="builtin_explore",
                    model=ModelRef(provider_id="fake-provider", model_id="m1"),
                    generation=ExplicitGenerationSelection(mode="explicit", value="low"),
                ),
            )
        ),
        expected_revision=0,
    )
    backup = OperationalBackupService(store, journal=journal)
    report = backup.create("stage6-preset-prefs")
    bundle = store.layout.backups_dir / report.bundle_name
    assert backup.verify(bundle).ok
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    assert any(
        item["path"] == "workspaces/ws_1/agent-preset-preferences.yaml"
        for item in manifest["files"]
    )
    restored = backup.restore(bundle, tmp_path / "restored")
    assert restored.ok
    restored_store = AgentPresetPreferenceYamlStore(tmp_path / "restored")
    assert restored_store.load("ws_1").presets == written.presets
    handle.close()


def _refresh_bundle_file_and_manifest(bundle, *, mutate_manifest=None):
    manifest_path = bundle / "manifest.json"
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    db_bytes = (bundle / "database.sqlite").read_bytes()
    db_sha = hashlib.sha256(db_bytes).hexdigest()
    for entry in payload["files"]:
        if entry["path"] == "database.sqlite":
            entry["sha256"] = db_sha
            entry["byte_size"] = len(db_bytes)
    if mutate_manifest is not None:
        mutate_manifest(payload)
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode(
        "utf-8"
    )
    manifest_path.write_bytes(raw)
    (bundle / "manifest.sha256").write_text(
        hashlib.sha256(raw).hexdigest() + "\n", encoding="ascii"
    )


def test_backup_verify_and_restore_reject_schema_identity_and_missing_table_copies(tmp_path):
    import shutil
    import sqlite3
    from contextlib import closing

    from morrow.core.store import SUPPORTED_SCHEMA_VERSION

    store, handle, journal = _store(tmp_path)
    try:
        backup = OperationalBackupService(store, journal=journal)
        created = backup.create("schema-origin")
        origin = store.layout.backups_dir / created.bundle_name
        assert backup.verify(origin).ok
        assert backup.verify(origin).database_schema_ok

        def clone_bundle(name):
            dest = store.layout.backups_dir / f"{name}.bundle"
            shutil.copytree(origin, dest)
            return dest

        # 1. Manifest schema 57, DB schema 58.
        m55 = clone_bundle("manifest-55")
        _refresh_bundle_file_and_manifest(
            m55,
            mutate_manifest=lambda p: p.__setitem__("schema_version", SUPPORTED_SCHEMA_VERSION - 1),
        )
        r_m55 = backup.verify(m55)
        assert not r_m55.ok
        assert not r_m55.database_schema_ok
        assert r_m55.database_integrity_ok and r_m55.foreign_keys_ok
        assert "database_schema" in r_m55.issues
        target_m55 = tmp_path / "restore-m55"
        assert not backup.restore(m55, target_m55).ok
        assert not target_m55.exists()

        # 2. DB user_version 59 (future schema), manifest refreshed to match file digest.
        db57 = clone_bundle("db-57")
        with closing(sqlite3.connect(db57 / "database.sqlite")) as conn:
            conn.execute(f"PRAGMA user_version = {SUPPORTED_SCHEMA_VERSION + 1}")
            conn.commit()
        _refresh_bundle_file_and_manifest(db57)
        r_db57 = backup.verify(db57)
        assert not r_db57.ok
        assert not r_db57.database_schema_ok
        assert r_db57.database_integrity_ok and r_db57.foreign_keys_ok
        assert "database_schema" in r_db57.issues
        target_db57 = tmp_path / "restore-db57"
        assert not backup.restore(db57, target_db57).ok
        assert not target_db57.exists()
        cli_result = CliRunner().invoke(
            cli_app,
            ["state", "verify-backup", str(db57), "--state-root", str(store.layout.data_root)],
        )
        assert cli_result.exit_code != 0

        # 3. Both manifest and DB at schema 57 (old version).
        both55 = clone_bundle("both-55")
        with closing(sqlite3.connect(both55 / "database.sqlite")) as conn:
            conn.execute(f"PRAGMA user_version = {SUPPORTED_SCHEMA_VERSION - 1}")
            conn.commit()
        _refresh_bundle_file_and_manifest(
            both55,
            mutate_manifest=lambda p: (
                p.__setitem__("schema_version", SUPPORTED_SCHEMA_VERSION - 1),
                p["schema_versions"].__setitem__("operational", SUPPORTED_SCHEMA_VERSION - 1),
            ),
        )
        r_both55 = backup.verify(both55)
        assert not r_both55.ok
        assert "database_schema" in r_both55.issues
        target_both55 = tmp_path / "restore-both55"
        restored_both55 = backup.restore(both55, target_both55)
        assert not restored_both55.ok and not restored_both55.restored
        assert not target_both55.exists()
        assert not list(tmp_path.glob(".*.restore-*"))

        # 4. Wrong application_id.
        bad_id = clone_bundle("bad-app-id")
        with closing(sqlite3.connect(bad_id / "database.sqlite")) as conn:
            conn.execute("PRAGMA application_id = 123456")
            conn.commit()
        _refresh_bundle_file_and_manifest(bad_id)
        r_bad_id = backup.verify(bad_id)
        assert not r_bad_id.ok
        assert "database_identity" in r_bad_id.issues

        # 5. Missing critical table.
        missing_table = clone_bundle("missing-table")
        with closing(sqlite3.connect(missing_table / "database.sqlite")) as conn:
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute("DROP TABLE artifacts")
            conn.commit()
        _refresh_bundle_file_and_manifest(missing_table)
        r_missing_table = backup.verify(missing_table)
        assert not r_missing_table.ok
        assert "database_schema_incomplete" in r_missing_table.issues

        # 6. Broken foreign keys (physical integrity still true).
        bad_fk = clone_bundle("bad-fk")
        with closing(sqlite3.connect(bad_fk / "database.sqlite")) as conn:
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute(
                "INSERT INTO turns(turn_id, session_id, task_run_id, client_message_id, created_at_unix) "
                "VALUES ('turn_orphan', 'ses_missing', 'task_missing', 'cmsg_1', 1)"
            )
            conn.commit()
        _refresh_bundle_file_and_manifest(bad_fk)
        r_bad_fk = backup.verify(bad_fk)
        assert not r_bad_fk.ok
        assert r_bad_fk.database_integrity_ok
        assert not r_bad_fk.foreign_keys_ok
        assert "foreign_keys" in r_bad_fk.issues

        # Original remains completely intact and valid.
        assert backup.verify(origin).ok
    finally:
        handle.close()


def test_backup_verify_is_strictly_read_only_and_creates_no_files(tmp_path):
    import shutil

    store, handle, journal = _store(tmp_path)
    try:
        backup = OperationalBackupService(store, journal=journal)
        created = backup.create("readonly-origin")
        origin = store.layout.backups_dir / created.bundle_name

        # Missing database.sqlite must NOT create a 0-byte placeholder.
        missing_db = store.layout.backups_dir / "missing-db.bundle"
        shutil.copytree(origin, missing_db)
        (missing_db / "database.sqlite").unlink()
        before = sorted(p.relative_to(missing_db).as_posix() for p in missing_db.rglob("*"))
        report = backup.verify(missing_db)
        after = sorted(p.relative_to(missing_db).as_posix() for p in missing_db.rglob("*"))
        assert not report.ok
        assert "file_missing" in report.issues
        assert "database_unverified" in report.issues
        assert not (missing_db / "database.sqlite").exists()
        assert before == after

        # Unexpected WAL sidecar must be rejected without connecting.
        wal_bundle = store.layout.backups_dir / "wal-sidecar.bundle"
        shutil.copytree(origin, wal_bundle)
        (wal_bundle / "database.sqlite-wal").write_bytes(b"pending")
        wal_before = {
            p.relative_to(wal_bundle).as_posix(): p.read_bytes()
            for p in wal_bundle.rglob("*")
            if p.is_file()
        }
        wal_report = backup.verify(wal_bundle)
        wal_after = {
            p.relative_to(wal_bundle).as_posix(): p.read_bytes()
            for p in wal_bundle.rglob("*")
            if p.is_file()
        }
        assert not wal_report.ok
        assert "database_sidecar_present" in wal_report.issues
        assert wal_before == wal_after

        # Read-only valid bundle verifies identically twice with zero sidecars created.
        ro_bundle = store.layout.backups_dir / "ro-valid.bundle"
        shutil.copytree(origin, ro_bundle)
        for path in ro_bundle.rglob("*"):
            if path.is_file():
                path.chmod(0o444)
        for path in sorted((p for p in ro_bundle.rglob("*") if p.is_dir()), reverse=True):
            path.chmod(0o555)
        ro_bundle.chmod(0o555)
        try:
            first = backup.verify(ro_bundle)
            second = backup.verify(ro_bundle)
            assert first.ok
            assert first == second
            assert not (ro_bundle / "database.sqlite-wal").exists()
            assert not (ro_bundle / "database.sqlite-shm").exists()
        finally:
            ro_bundle.chmod(0o700)
            for path in ro_bundle.rglob("*"):
                path.chmod(0o700 if path.is_dir() else 0o600)
    finally:
        handle.close()


def test_restore_initializes_managed_layout_for_immediate_doctor_and_rebackup(tmp_path):
    from morrow.application.cleanup import ArtifactCleanupService
    from morrow.core.artifacts import ArtifactState

    for case in ("empty", "available", "expired"):
        case_root = tmp_path / case
        store, handle, journal = _store(case_root)
        try:
            if case in {"available", "expired"}:
                service = ArtifactService(
                    journal=journal,
                    filesystem=FilesystemArtifactStore(store.layout),
                    workspace_id="ws_1",
                    id_source=FixedIdSource(),
                )
                if case == "expired":
                    from morrow.core.artifacts import ArtifactMetadata, ArtifactSensitivity

                    reserved = journal.reserve_artifact(
                        "ws_1",
                        ArtifactMetadata(
                            artifact_id="art_expired_layout",
                            workspace_id="ws_1",
                            kind=ArtifactKind.WORKSPACE_SNAPSHOT,
                            sensitivity=ArtifactSensitivity.REDACTED,
                            state=ArtifactState.STAGING,
                            sha256=hashlib.sha256(b"expired").hexdigest(),
                            byte_size=7,
                        ),
                    )
                    available = journal.save_artifact(
                        "ws_1",
                        reserved.model_copy(
                            update={
                                "state": ArtifactState.AVAILABLE,
                                "row_version": reserved.row_version + 1,
                            }
                        ),
                        expected_row_version=reserved.row_version,
                    )
                    journal.save_artifact(
                        "ws_1",
                        available.model_copy(
                            update={
                                "state": ArtifactState.EXPIRED,
                                "row_version": available.row_version + 1,
                            }
                        ),
                        expected_row_version=available.row_version,
                    )
                else:
                    service.publish_bytes(b"case payload", kind=ArtifactKind.COMMAND_OUTPUT)
            backup = OperationalBackupService(store, journal=journal)
            created = backup.create(f"layout-{case}")
            bundle = store.layout.backups_dir / created.bundle_name
            restored_root = (case_root / "restored").resolve()
            restored = backup.restore(bundle, restored_root)
            assert restored.ok, restored.issues
            assert (restored_root / "artifacts").is_dir()
            assert (restored_root / "artifacts" / "tmp").is_dir()
            assert (restored_root / "backups" / "operational").is_dir()

            restored_store = OperationalStore(restored_root, maintenance_timeout=0)
            doctor = OperationalDoctor(restored_store).inspect("ws_1")
            assert doctor.health.value == "ok", doctor.issues
            assert not any(issue.code == "artifact_unsafe_refused" for issue in doctor.issues)

            # Open with a fresh handle, read history, run cleanup preview, and backup again.
            with restored_store.open(
                __import__("morrow.core.store", fromlist=["StoreOpenMode"]).StoreOpenMode.READ_WRITE
            ) as reopened:
                reopened_journal = SqliteOperationalJournal(reopened)
                assert reopened_journal.get_session("ws_1", "ses_1") is not None
                cleanup_report = ArtifactCleanupService(
                    ArtifactService(
                        journal=reopened_journal,
                        filesystem=FilesystemArtifactStore(restored_store.layout),
                        workspace_id="ws_1",
                        id_source=FixedIdSource(),
                    )
                ).run(dry_run=True)
                assert cleanup_report.dry_run
                second_backup = OperationalBackupService(restored_store).create(f"rebackup-{case}")
                assert second_backup.integrity_ok

            # Repeat restore to same directory refuses overwrite.
            repeat = backup.restore(bundle, restored_root)
            assert not repeat.ok
            assert repeat.issues == ("restore_target_exists",)
        finally:
            handle.close()


def test_backup_create_and_restore_distinguish_pre_and_post_publish_faults(tmp_path, monkeypatch):
    import pytest

    from morrow.application import backup_service as mod
    from morrow.application.backup import BackupBundleError, BackupDurabilityBundleError

    store, handle, journal = _store(tmp_path.resolve())
    try:
        ArtifactService(
            journal=journal,
            filesystem=FilesystemArtifactStore(store.layout),
            workspace_id="ws_1",
            id_source=FixedIdSource(),
        ).publish_bytes(b"fault-injection", kind=ArtifactKind.COMMAND_OUTPUT)
        backup = OperationalBackupService(store)
        baseline = backup.create("existing-safe")
        existing_bundle = store.layout.backups_dir / baseline.bundle_name

        # Fault 1: file write failure during create leaves no new bundle or staging dir.
        orig_copy = mod._copy_verified_file

        def fail_copy(*args, **kwargs):
            raise OSError("write fault")

        monkeypatch.setattr(mod, "_copy_verified_file", fail_copy)
        with pytest.raises(BackupBundleError):
            backup.create("fault-write")
        monkeypatch.setattr(mod, "_copy_verified_file", orig_copy)
        assert not (store.layout.backups_dir / "fault-write.bundle").exists()
        assert list(store.layout.backups_dir.glob(".fault-write.bundle-*")) == []

        # Fault 2: staging tree fsync failure before rename leaves no new bundle.
        orig_tree = mod._fsync_tree

        def fail_tree(_root):
            raise OSError("staging sync fault")

        monkeypatch.setattr(mod, "_fsync_tree", fail_tree)
        with pytest.raises(BackupBundleError):
            backup.create("fault-tree")
        monkeypatch.setattr(mod, "_fsync_tree", orig_tree)
        assert not (store.layout.backups_dir / "fault-tree.bundle").exists()
        assert list(store.layout.backups_dir.glob(".fault-tree.bundle-*")) == []

        # Fault 3: final os.replace failure leaves no new bundle and preserves existing.
        orig_replace = os.replace

        def fail_final_replace(src, dst):
            if str(dst).endswith("fault-replace.bundle"):
                raise OSError("replace fault")
            return orig_replace(src, dst)

        monkeypatch.setattr(os, "replace", fail_final_replace)
        with pytest.raises(BackupBundleError):
            backup.create("fault-replace")
        monkeypatch.setattr(os, "replace", orig_replace)
        assert not (store.layout.backups_dir / "fault-replace.bundle").exists()
        assert backup.verify(existing_bundle).ok

        # Fault 4: post-publish parent dir fsync failure preserves published bundle.
        orig_fsync_dir = mod._fsync_directory

        def fail_parent_sync(path):
            if (
                path == store.layout.backups_dir
                and (store.layout.backups_dir / "fault-postsync.bundle").exists()
            ):
                raise OSError("parent sync fault")
            return orig_fsync_dir(path)

        monkeypatch.setattr(mod, "_fsync_directory", fail_parent_sync)
        with pytest.raises(BackupDurabilityBundleError) as exc_info:
            backup.create("fault-postsync")
        monkeypatch.setattr(mod, "_fsync_directory", orig_fsync_dir)
        assert exc_info.value.target_name == "fault-postsync.bundle"
        assert exc_info.value.visibility == "published_unconfirmed"
        assert exc_info.value.stage == "post_publish_fsync"
        assert str(tmp_path.resolve()) not in str(exc_info.value)
        published = store.layout.backups_dir / "fault-postsync.bundle"
        assert published.is_dir()
        assert OperationalBackupService(store).verify(published).ok
        with pytest.raises(BackupBundleError):
            backup.create("fault-postsync")

        # Post-publish manifest digest readback failure also keeps the published bundle.
        orig_digest = mod._manifest_digest

        def fail_readback(path):
            if path.parent.name == "fault-readback.bundle":
                raise OSError("readback fault")
            return orig_digest(path)

        monkeypatch.setattr(mod, "_manifest_digest", fail_readback)
        with pytest.raises(BackupDurabilityBundleError) as readback_exc:
            backup.create("fault-readback")
        monkeypatch.setattr(mod, "_manifest_digest", orig_digest)
        assert readback_exc.value.stage == "post_publish_readback"
        assert (store.layout.backups_dir / "fault-readback.bundle").is_dir()

        # Restore fault 4: post-publish parent dir fsync failure reports durability_confirmed=False.
        restore_target = (tmp_path / "restore-postsync").resolve()

        def fail_restore_parent_sync(path):
            if path == restore_target.parent and restore_target.exists():
                raise OSError("restore parent sync fault")
            return orig_fsync_dir(path)

        monkeypatch.setattr(mod, "_fsync_directory", fail_restore_parent_sync)
        restore_report = backup.restore(existing_bundle, restore_target)
        monkeypatch.setattr(mod, "_fsync_directory", orig_fsync_dir)
        assert restore_report.restored is True
        assert restore_report.durability_confirmed is False
        assert restore_report.ok is False
        assert restore_report.issues == ("durability_unconfirmed",)
        assert restore_target.is_dir()
        repeat = backup.restore(existing_bundle, restore_target)
        assert not repeat.ok
        assert repeat.issues == ("restore_target_exists",)
    finally:
        handle.close()


def test_backup_supports_1000_realistic_artifacts_and_enforces_bounded_manifest(
    tmp_path, monkeypatch
):
    import pytest

    from morrow.application import backup_service as mod
    from morrow.application.backup import BackupCapacityBundleError
    from morrow.core.backup import BACKUP_MAX_MANIFEST_BYTES

    class _LongIds:
        def __init__(self):
            self.n = 0

        def new_id(self, prefix):
            self.n += 1
            return f"{prefix}_{self.n:032x}"

        def next_id(self, prefix):
            return self.new_id(prefix)

    root = tmp_path.resolve()
    store, handle, journal = _store(root)
    try:
        arts = ArtifactService(
            journal=journal,
            filesystem=FilesystemArtifactStore(store.layout),
            workspace_id="ws_1",
            id_source=_LongIds(),
        )
        for _ in range(1000):
            arts.publish_bytes(b"x", kind=ArtifactKind.COMMAND_OUTPUT)
        backup = OperationalBackupService(store)
        created = backup.create("many-1000")
        bundle = store.layout.backups_dir / created.bundle_name
        assert created.integrity_ok
        assert len(created.artifacts) == 1000
        assert (bundle / "manifest.json").stat().st_size <= BACKUP_MAX_MANIFEST_BYTES
        verified = backup.verify(bundle)
        assert verified.ok, verified.issues
        restored_root = root / "restored-1000"
        restored = backup.restore(bundle, restored_root)
        assert restored.ok, restored.issues
        assert len(list((restored_root / "artifacts").glob("art_*"))) == 1000

        # Bound check: _read_regular_file reads at most max_bytes + 1 bytes.
        oversize = root / "oversize.bin"
        oversize.write_bytes(b"a" * (BACKUP_MAX_MANIFEST_BYTES + 2048))
        read_counts: list[int] = []
        orig_read = os.read

        def counting_read(fd, size):
            chunk = orig_read(fd, size)
            read_counts.append(len(chunk))
            return chunk

        monkeypatch.setattr(os, "read", counting_read)
        with pytest.raises(ValueError, match="byte budget"):
            mod._read_regular_file(oversize, max_bytes=128)
        monkeypatch.setattr(os, "read", orig_read)
        assert sum(read_counts) <= 129

        # Exact-limit boundary on capacity check: shrinking limit triggers BackupCapacityBundleError
        # without touching the previously created valid bundle or leaving staging dirs behind.
        monkeypatch.setattr(mod, "BACKUP_MAX_MANIFEST_BYTES", 1024)
        with pytest.raises(BackupCapacityBundleError) as cap_exc:
            backup.create("too-big")
        monkeypatch.setattr(mod, "BACKUP_MAX_MANIFEST_BYTES", BACKUP_MAX_MANIFEST_BYTES)
        assert cap_exc.value.used_bytes > 1024
        assert cap_exc.value.max_bytes == 1024
        assert not (store.layout.backups_dir / "too-big.bundle").exists()
        assert list(store.layout.backups_dir.glob(".too-big.bundle-*")) == []
        assert backup.verify(bundle).ok
    finally:
        handle.close()


def _snapshot_tree(root):
    if not os.path.lexists(root):
        return None
    snapshot = {}
    for current, dirs, files in os.walk(root, followlinks=False):
        dirs.sort()
        files.sort()
        base = os.path.relpath(current, root)
        for name in dirs:
            p = os.path.join(current, name)
            rel = name if base == "." else f"{base}/{name}"
            st = os.lstat(p)
            snapshot[rel + "/"] = (
                "symlink" if stat.S_ISLNK(st.st_mode) else "dir",
                stat.S_IMODE(st.st_mode),
                os.readlink(p) if stat.S_ISLNK(st.st_mode) else None,
            )
        for name in files:
            p = os.path.join(current, name)
            rel = name if base == "." else f"{base}/{name}"
            st = os.lstat(p)
            if stat.S_ISLNK(st.st_mode):
                snapshot[rel] = ("symlink", stat.S_IMODE(st.st_mode), os.readlink(p))
            else:
                with open(p, "rb") as fh:
                    snapshot[rel] = (
                        "file",
                        stat.S_IMODE(st.st_mode),
                        hashlib.sha256(fh.read()).hexdigest(),
                    )
    return snapshot


def _parse_emitted_model(stdout):
    import ast

    result = {}
    for line in stdout.strip().splitlines():
        key, sep, raw = line.partition(": ")
        if not sep:
            continue
        if raw in {"True", "False"}:
            result[key] = raw == "True"
        elif raw.startswith(("[", "(")):
            result[key] = list(ast.literal_eval(raw))
        else:
            result[key] = raw
    return result


def _make_subprocess_env(home):
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("MORROW_") and k not in {"HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME"}
    }
    env["HOME"] = str(home)
    return env


def test_verify_backup_cli_matrix_a_independent_of_host_home(tmp_path):
    import shutil
    import sqlite3
    import subprocess
    import sys
    from contextlib import closing

    root_a = tmp_path / "root-a"
    store_a = OperationalStore(root_a, clock=FixedClock(), maintenance_timeout=0)
    handle_a = store_a.initialize()
    try:
        journal_a = SqliteOperationalJournal(handle_a)
        journal_a.create_session(DurableSession(session_id="ses_a", workspace_id="ws_a"))
        created = OperationalBackupService(store_a).create("origin-v56")
        managed_bundle = store_a.layout.backups_dir / created.bundle_name
    finally:
        handle_a.close()

    standalone_bundle = tmp_path / "external" / "copied.bundle"
    shutil.copytree(managed_bundle, standalone_bundle)

    # 1. Empty HOME
    home_empty = tmp_path / "home-empty"
    home_empty.mkdir()
    # 2. Simulated v49 default store
    home_v49 = tmp_path / "home-v49"
    v49_store = OperationalStore(home_v49 / ".morrow", maintenance_timeout=0)
    v49_store.initialize().close()
    v49_db = v49_store.layout.database
    with closing(sqlite3.connect(v49_db)) as conn:
        conn.execute("PRAGMA user_version = 49")
        conn.commit()
    for suffix in ("-wal", "-shm", "-journal"):
        (v49_store.layout.store_dir / f"operational.sqlite{suffix}").unlink(missing_ok=True)
    # 3. Independent v56 default store
    home_v56 = tmp_path / "home-v56"
    v56_store = OperationalStore(home_v56 / ".morrow", maintenance_timeout=0)
    v56_store.initialize().close()
    for suffix in ("-wal", "-shm", "-journal"):
        (v56_store.layout.store_dir / f"operational.sqlite{suffix}").unlink(missing_ok=True)
    # 4. Corrupt default store
    home_corrupt = tmp_path / "home-corrupt"
    corrupt_db = OperationalStore(home_corrupt / ".morrow").layout.database
    corrupt_db.parent.mkdir(parents=True)
    corrupt_db.write_bytes(b"not a valid sqlite database")

    for label, home in (
        ("empty", home_empty),
        ("v49", home_v49),
        ("v56", home_v56),
        ("corrupt", home_corrupt),
    ):
        before_home = _snapshot_tree(home)
        before_bundle = _snapshot_tree(standalone_bundle)
        proc = subprocess.run(
            [sys.executable, "-m", "morrow", "state", "verify-backup", str(standalone_bundle)],
            env=_make_subprocess_env(home),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"{label}: rc={proc.returncode} err={proc.stderr}"
        payload = _parse_emitted_model(proc.stdout)
        assert payload["database_schema_ok"] is True
        assert payload["issues"] == []
        assert _snapshot_tree(home) == before_home, f"{label}: host HOME mutated"
        assert _snapshot_tree(standalone_bundle) == before_bundle, f"{label}: bundle mutated"

        if label == "empty":
            assert not (home / ".morrow").exists()

    # Missing bundle must exit 2 without creating default dirs or target dirs.
    missing_target = tmp_path / "no-such-dir" / "missing.bundle"
    proc_missing = subprocess.run(
        [sys.executable, "-m", "morrow", "state", "verify-backup", str(missing_target)],
        env=_make_subprocess_env(home_empty),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_missing.returncode == 2
    assert "application command failed" not in proc_missing.stderr
    assert "missing" in proc_missing.stderr.lower()
    assert not (home_empty / ".morrow").exists()
    assert not missing_target.parent.exists()


def test_verify_backup_cli_matrix_b_path_admission_and_boundaries(tmp_path):
    import shutil
    import subprocess
    import sys

    import pytest

    from morrow.application.backup_service import BackupError

    root_a = tmp_path / "root-a"
    store_a = OperationalStore(root_a, clock=FixedClock(), maintenance_timeout=0)
    handle_a = store_a.initialize()
    try:
        SqliteOperationalJournal(handle_a).create_session(
            DurableSession(session_id="ses_a", workspace_id="ws_a")
        )
        created = OperationalBackupService(store_a).create("managed-a")
        managed_a = store_a.layout.backups_dir / created.bundle_name
    finally:
        handle_a.close()

    root_b = tmp_path / "root-b"
    unmanaged = tmp_path / "outside" / "unmanaged.bundle"
    shutil.copytree(managed_a, unmanaged)
    home = tmp_path / "home"
    home.mkdir()
    env = _make_subprocess_env(home)

    # Managed with matching --state-root (absolute and relative).
    ok_abs = subprocess.run(
        [
            sys.executable,
            "-m",
            "morrow",
            "state",
            "verify-backup",
            str(managed_a),
            "--state-root",
            str(root_a),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok_abs.returncode == 0, ok_abs.stderr

    # Relative path from parent dir in standalone mode.
    ok_rel = subprocess.run(
        [sys.executable, "-m", "morrow", "state", "verify-backup", "unmanaged.bundle"],
        cwd=str(unmanaged.parent),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok_rel.returncode == 0, ok_rel.stderr

    # Wrong explicit --state-root must reject without falling back or creating dirs.
    wrong_root = subprocess.run(
        [
            sys.executable,
            "-m",
            "morrow",
            "state",
            "verify-backup",
            str(managed_a),
            "--state-root",
            str(root_b),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert wrong_root.returncode == 2
    assert "outside the managed store" in wrong_root.stderr
    assert "application command failed" not in wrong_root.stderr
    assert not root_b.exists()

    # Non-bundle directory, archive file, symlink bundle.
    bad_dir = tmp_path / "plain-dir"
    shutil.copytree(managed_a, bad_dir)
    archive_file = tmp_path / "bundle.zip"
    archive_file.write_bytes(b"PK\x03\x04fake")
    symlink_bundle = tmp_path / "linked.bundle"
    os.symlink(unmanaged, symlink_bundle)
    managed_link = store_a.layout.backups_dir / "linked-in-managed.bundle"
    os.symlink(managed_a, managed_link)

    for label, target, extra in (
        ("bad-suffix", bad_dir, []),
        ("zip-file", archive_file, []),
        ("symlink-standalone", symlink_bundle, []),
        ("symlink-managed", managed_link, ["--state-root", str(root_a)]),
    ):
        proc = subprocess.run(
            [sys.executable, "-m", "morrow", "state", "verify-backup", str(target), *extra],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 2, f"{label}: unexpectedly succeeded"
        assert "application command failed" not in proc.stderr, f"{label}: {proc.stderr}"

    # Symlink intermediate directory inside managed backups_dir must also be rejected.
    real_sub = store_a.layout.backups_dir / "real-sub"
    real_sub.mkdir()
    nested = real_sub / "nested.bundle"
    shutil.copytree(managed_a, nested)
    link_sub = store_a.layout.backups_dir / "link-sub"
    os.symlink(real_sub, link_sub)
    proc_nested = subprocess.run(
        [
            sys.executable,
            "-m",
            "morrow",
            "state",
            "verify-backup",
            str(link_sub / "nested.bundle"),
            "--state-root",
            str(root_a),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_nested.returncode == 2
    assert "application command failed" not in proc_nested.stderr

    # Managed OperationalBackupService must remain scoped to backups_dir.
    with pytest.raises(BackupError, match="outside the managed store"):
        OperationalBackupService(store_a).verify(unmanaged)

    # Help must explain standalone default and optional --state-root, never --allow-staging.
    help_proc = CliRunner().invoke(cli_app, ["state", "verify-backup", "--help"])
    assert help_proc.exit_code == 0
    assert "--state-root" in help_proc.output
    assert "--allow-staging" not in help_proc.output
    assert not (home / ".morrow").exists()


def test_verify_backup_cli_matrix_c_and_d_corruptions_and_parity(tmp_path):
    import shutil
    import sqlite3
    import subprocess
    import sys
    from contextlib import closing

    from morrow.application.backup import verify_backup_bundle
    from morrow.core.backup import BACKUP_MAX_MANIFEST_BYTES
    from morrow.core.store import SUPPORTED_SCHEMA_VERSION

    app = build_application(
        state_root=tmp_path / "state-a",
        credentials=MemoryCredentialStore(),
        id_source=FixedIdSource(),
    )
    store = OperationalStore(app.data_root.root, clock=FixedClock(), maintenance_timeout=0)
    handle = store.initialize()
    try:
        journal = SqliteOperationalJournal(handle)
        journal.create_session(DurableSession(session_id="ses_1", workspace_id="ws_1"))
        arts = ArtifactService(
            journal=journal,
            filesystem=FilesystemArtifactStore(store.layout),
            workspace_id="ws_1",
            id_source=FixedIdSource(),
        )
        art = arts.publish_bytes(b"matrix-c-payload", kind=ArtifactKind.COMMAND_OUTPUT)
        skill_src = tmp_path / "exec-skill"
        skill_src.mkdir()
        (skill_src / "SKILL.md").write_text(
            "---\nname: Matrix Skill\nversion: 1.0.0\n---\n# matrix\n", encoding="utf-8"
        )
        scripts = skill_src / "scripts"
        scripts.mkdir()
        script = scripts / "run.sh"
        script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        script.chmod(0o700)
        installed = build_skill_services(
            app, journal=journal, workspace_id="ws_1"
        ).lifecycle.install(skill_src, confirmed=True)
        created = OperationalBackupService(store).create("matrix-origin")
        managed = store.layout.backups_dir / created.bundle_name
    finally:
        handle.close()

    # Matrix D: standalone, managed facade, OperationalBackupService, and CLI agree identically.
    good_standalone = tmp_path / "ext" / "matrix-origin.bundle"
    shutil.copytree(managed, good_standalone)
    home = tmp_path / "home"
    home.mkdir()
    env = _make_subprocess_env(home)

    r_managed_svc = OperationalBackupService(store).verify(managed)
    r_managed_fn = verify_backup_bundle(managed, state_root=store.layout.data_root)
    r_standalone = verify_backup_bundle(good_standalone)
    assert r_managed_svc.ok and r_managed_svc == r_managed_fn == r_standalone

    def run_cli(bundle):
        return subprocess.run(
            [sys.executable, "-m", "morrow", "state", "verify-backup", str(bundle)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    good_cli = run_cli(good_standalone)
    assert good_cli.returncode == 0, good_cli.stderr
    expected_fields = {
        **r_managed_svc.model_dump(mode="json"),
        "issues": list(r_managed_svc.issues),
    }
    assert _parse_emitted_model(good_cli.stdout) == expected_fields

    def clone(name):
        dst = tmp_path / "corrupt" / f"{name}.bundle"
        shutil.copytree(good_standalone, dst)
        return dst

    # 1. Missing manifest.sha256
    c_digest = clone("no-digest")
    (c_digest / "manifest.sha256").unlink()
    # 2. Tampered artifact
    c_art = clone("bad-art")
    (c_art / "artifacts" / art.filename).write_bytes(b"tampered")
    # 3. Future schema with recomputed manifest
    c_future = clone("future-57")
    with closing(sqlite3.connect(c_future / "database.sqlite")) as conn:
        conn.execute(f"PRAGMA user_version = {SUPPORTED_SCHEMA_VERSION + 1}")
        conn.commit()
    _refresh_bundle_file_and_manifest(c_future)
    # 4. Missing database.sqlite
    c_nodb = clone("no-db")
    (c_nodb / "database.sqlite").unlink()
    # 5. Missing table with recomputed manifest
    c_notable = clone("no-table")
    with closing(sqlite3.connect(c_notable / "database.sqlite")) as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("DROP TABLE artifacts")
        conn.commit()
    _refresh_bundle_file_and_manifest(c_notable)
    # 6. WAL sidecar
    c_wal = clone("wal-sidecar")
    (c_wal / "database.sqlite-wal").write_bytes(b"wal")
    # 7. Oversized manifest (> 4 MiB)
    c_big = clone("big-manifest")
    big_raw = b" " * (BACKUP_MAX_MANIFEST_BYTES + 1)
    (c_big / "manifest.json").write_bytes(big_raw)
    (c_big / "manifest.sha256").write_text(
        hashlib.sha256(big_raw).hexdigest() + "\n", encoding="ascii"
    )
    # 8. Executable bit lost on skill script
    c_exec = clone("lost-exec")
    (
        c_exec
        / "skills"
        / "imported"
        / "matrix-skill"
        / installed.version_id
        / "package"
        / "scripts"
        / "run.sh"
    ).chmod(0o644)

    cases = (
        ("no-digest", c_digest, "manifest_invalid", False),
        ("bad-art", c_art, "artifact_changed", True),
        ("future-57", c_future, "database_schema", False),
        ("no-db", c_nodb, "file_missing", False),
        ("no-table", c_notable, "database_schema_incomplete", False),
        ("wal-sidecar", c_wal, "database_sidecar_present", False),
        ("big-manifest", c_big, "manifest_invalid", False),
        ("lost-exec", c_exec, "skill_package_invalid", True),
    )
    for label, bundle, expected_issue, expected_schema_ok in cases:
        before_bundle = _snapshot_tree(bundle)
        before_home = _snapshot_tree(home)
        proc = run_cli(bundle)
        assert proc.returncode == 2, f"{label}: rc={proc.returncode} out={proc.stdout}"
        report = _parse_emitted_model(proc.stdout)
        assert expected_issue in report["issues"], f"{label}: {report['issues']}"
        assert report["database_schema_ok"] is expected_schema_ok, f"{label}: {report}"
        assert _snapshot_tree(bundle) == before_bundle, f"{label}: bundle mutated"
        assert _snapshot_tree(home) == before_home, f"{label}: home mutated"

    # Good bundle succeeds immediately afterwards.
    after_cli = run_cli(good_standalone)
    assert after_cli.returncode == 0
    assert _parse_emitted_model(after_cli.stdout) == expected_fields


def test_restore_parent_diagnostics_and_report_backwards_compatibility(tmp_path, monkeypatch):
    import shutil
    from pathlib import Path

    from morrow.core.backup import BackupRestoreReport

    # Backwards compatibility: old serialized JSON without diagnostic fields validates cleanly.
    legacy = BackupRestoreReport.model_validate(
        {
            "bundle_name": "old.bundle",
            "target_root": "/example/restored",
            "restored": False,
            "issues": ["restore_target_unavailable"],
        }
    )
    assert legacy.issues == ("restore_target_unavailable",)
    assert legacy.diagnostic_reason is None
    assert legacy.next_step is None
    assert not legacy.ok

    real_tmp = tmp_path.resolve()
    store, handle, journal = _store(real_tmp)
    try:
        backup = OperationalBackupService(store, journal=journal)
        created = backup.create("diag-origin")
        bundle = store.layout.backups_dir / created.bundle_name

        # 1. Real parent succeeds.
        ok_target = real_tmp / "real-parent" / "restored-ok"
        ok_report = backup.restore(bundle, ok_target)
        assert ok_report.ok
        assert ok_report.diagnostic_reason is None

        # 2. Artificial symlink ancestor rejects with specific diagnostic & leaves link target empty.
        link_dest = real_tmp / "link-dest"
        link_dest.mkdir()
        link_parent = real_tmp / "sym-parent"
        os.symlink(link_dest, link_parent)
        sym_report = backup.restore(bundle, link_parent / "restored")
        assert not sym_report.ok
        assert sym_report.issues == ("restore_target_unavailable",)
        assert sym_report.diagnostic_reason == "symlink_ancestor"
        assert sym_report.next_step and "real parent directory" in sym_report.next_step
        assert not (link_dest / "restored").exists()

        # 3. Non-directory ancestor (regular file) rejects with non_directory_ancestor.
        blocker_file = real_tmp / "not-a-dir"
        blocker_file.write_bytes(b"file")
        nondir_report = backup.restore(bundle, blocker_file / "restored")
        assert not nondir_report.ok
        assert nondir_report.issues == ("restore_target_unavailable",)
        assert nondir_report.diagnostic_reason == "non_directory_ancestor"
        assert nondir_report.next_step and "real parent directory" in nondir_report.next_step

        # 4. General I/O permission failure reports io_error (deterministic + real chmod if non-root).
        import tempfile

        orig_mkdtemp = tempfile.mkdtemp

        def fail_perm(*args, **kwargs):
            raise PermissionError("permission denied")

        perm_parent = real_tmp / "perm-parent"
        perm_parent.mkdir()
        monkeypatch.setattr(tempfile, "mkdtemp", fail_perm)
        perm_report = backup.restore(bundle, perm_parent / "restored")
        monkeypatch.setattr(tempfile, "mkdtemp", orig_mkdtemp)
        assert not perm_report.ok
        assert perm_report.issues == ("restore_target_unavailable",)
        assert perm_report.diagnostic_reason == "io_error"
        assert not (perm_parent / "restored").exists()

        if os.geteuid() != 0:
            ro_parent = real_tmp / "ro-parent"
            ro_parent.mkdir()
            ro_parent.chmod(0o555)
            try:
                ro_report = backup.restore(bundle, ro_parent / "restored")
                assert not ro_report.ok
                assert ro_report.issues == ("restore_target_unavailable",)
                assert ro_report.diagnostic_reason == "io_error"
            finally:
                ro_parent.chmod(0o700)

        # 5. TOCTOU race between pre-mkdir and post-mkdir check rejects with symlink_ancestor.
        race_parent = real_tmp / "race-parent"
        race_dest = real_tmp / "race-dest"
        race_dest.mkdir()
        orig_mkdir = Path.mkdir

        def swap_after_mkdir(self, mode=0o777, parents=False, exist_ok=False):
            if self == race_parent:
                os.symlink(race_dest, race_parent)
                return
            return orig_mkdir(self, mode=mode, parents=parents, exist_ok=exist_ok)

        monkeypatch.setattr(Path, "mkdir", swap_after_mkdir)
        race_report = backup.restore(bundle, race_parent / "restored")
        monkeypatch.setattr(Path, "mkdir", orig_mkdir)
        assert not race_report.ok
        assert race_report.issues == ("restore_target_unavailable",)
        assert race_report.diagnostic_reason == "symlink_ancestor"
        assert not (race_dest / "restored").exists()

        # 6. macOS /tmp system symlink alias control (must NOT auto-resolve or exempt /tmp).
        if Path("/tmp").is_symlink():
            alias_target = Path("/tmp") / f"morrow-r2-alias-{os.getpid()}"
            resolved_target = alias_target.resolve()
            shutil.rmtree(resolved_target, ignore_errors=True)
            try:
                alias_report = backup.restore(bundle, alias_target)
                assert not alias_report.ok
                assert alias_report.issues == ("restore_target_unavailable",)
                assert alias_report.diagnostic_reason == "symlink_ancestor"
                assert not resolved_target.exists()

                resolved_report = backup.restore(bundle, resolved_target)
                assert resolved_report.ok
                assert resolved_target.is_dir()
            finally:
                shutil.rmtree(resolved_target, ignore_errors=True)
    finally:
        handle.close()


def _resign_envelope(envelope_path):
    envelope = json.loads(envelope_path.read_text(encoding="utf-8"))
    envelope["envelope_sha256"] = hashlib.sha256(
        json.dumps(
            {key: value for key, value in envelope.items() if key != "envelope_sha256"},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    raw = json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode("utf-8")
    envelope_path.write_bytes(raw)
    return raw


def _rewrite_manifest(bundle, mutate):
    manifest_path = bundle / "manifest.json"
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    mutate(payload)
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode(
        "utf-8"
    )
    manifest_path.write_bytes(raw)
    (bundle / "manifest.sha256").write_text(
        hashlib.sha256(raw).hexdigest() + "\n", encoding="ascii"
    )


def _create_skill_bundle(tmp_path, *, name="trust-skill"):
    import shutil

    app = build_application(
        state_root=tmp_path / "state",
        credentials=MemoryCredentialStore(),
        id_source=FixedIdSource(),
    )
    store = OperationalStore(app.data_root.root, maintenance_timeout=0)
    handle = store.initialize()
    journal = SqliteOperationalJournal(handle)
    journal.create_session(DurableSession(session_id="ses_1", workspace_id="ws_1"))
    services = build_skill_services(app, journal=journal, workspace_id="ws_1")
    source = tmp_path / f"{name}-source"
    source.mkdir()
    (source / "SKILL.md").write_text(
        f"---\nname: {name}\nversion: 1.0.0\n---\n# {name}\n", encoding="utf-8"
    )
    installed = services.lifecycle.install(source, confirmed=True)
    services.lifecycle.enable(name)
    backup = OperationalBackupService(store, journal=journal)
    report = backup.create(name)
    bundle = store.layout.backups_dir / report.bundle_name

    def clone_bundle(label):
        dest = store.layout.backups_dir / f"clone-{label}.bundle"
        shutil.copytree(bundle, dest)
        return dest

    return app, store, handle, journal, backup, installed, bundle, clone_bundle


def test_backup_skill_entry_effective_trust_rejects_missing_and_invalid():
    import pytest
    from pydantic import ValidationError

    from morrow.core.backup import BackupSkillEntry

    base = {
        "skill_id": "demo",
        "version_id": "skv_1",
        "tree_digest": "a" * 64,
        "envelope_sha256": "b" * 64,
        "package_path": "skills/imported/demo/skv_1/package",
        "file_paths": ("skills/imported/demo/skv_1/managed-version.json",),
    }
    assert (
        BackupSkillEntry(**base, source_kind="imported", effective_trust="imported").effective_trust
        == "imported"
    )
    assert (
        BackupSkillEntry(
            **base, source_kind="generated", effective_trust="generated"
        ).effective_trust
        == "generated"
    )
    with pytest.raises(ValidationError):
        BackupSkillEntry(**base, source_kind="imported")
    for bad in (None, "unknown", "builtin", "user", "generated"):
        with pytest.raises(ValidationError):
            BackupSkillEntry(**base, source_kind="imported", effective_trust=bad)
    with pytest.raises(ValidationError):
        BackupSkillEntry(**base, source_kind="generated", effective_trust="imported")


def test_backup_rejects_missing_unknown_and_mismatched_effective_trust(tmp_path):
    import sqlite3
    from contextlib import closing
    from pathlib import Path

    import pytest

    from morrow.application.backup import BackupBundleError, verify_backup_bundle
    from morrow.core.skills.drafts import SkillDraftStatus
    from test_skill_drafts import _accepted_candidate

    app, store, handle, journal, backup, installed, bundle, clone_bundle = _create_skill_bundle(
        tmp_path
    )
    try:
        before_tmp = set(tmp_path.iterdir())
        # 1. Missing effective_trust in manifest.
        missing = clone_bundle("missing")
        _rewrite_manifest(
            missing, lambda payload: payload["skill_versions"][0].pop("effective_trust")
        )
        missing_check = backup.verify(missing)
        assert not missing_check.ok
        assert not missing_check.manifest_ok
        assert "manifest_invalid" in missing_check.issues
        standalone = verify_backup_bundle(missing)
        assert not standalone.ok and "manifest_invalid" in standalone.issues
        cli_result = CliRunner().invoke(cli_app, ["state", "verify-backup", str(missing)])
        assert cli_result.exit_code == 2
        assert "manifest_invalid" in cli_result.output
        assert "manifest_ok: False" in cli_result.output
        missing_target = tmp_path / "restore-missing"
        missing_restore = backup.restore(missing, missing_target)
        assert not missing_restore.ok and not missing_restore.restored
        assert not missing_target.exists()
        assert not list(tmp_path.glob(".*.restore-*"))
        assert set(tmp_path.iterdir()) == before_tmp

        # 2. Manifest tampered to "unknown".
        unknown = clone_bundle("unknown")
        _rewrite_manifest(
            unknown,
            lambda payload: payload["skill_versions"][0].__setitem__("effective_trust", "unknown"),
        )
        unknown_check = backup.verify(unknown)
        assert not unknown_check.ok
        assert not unknown_check.manifest_ok
        assert "manifest_invalid" in unknown_check.issues
        unknown_target = tmp_path / "restore-unknown"
        unknown_restore = backup.restore(unknown, unknown_target)
        assert not unknown_restore.ok and not unknown_restore.restored
        assert not unknown_target.exists()
        assert not list(tmp_path.glob(".*.restore-*"))
        assert set(tmp_path.iterdir()) == before_tmp

        # 3a. Only manifest effective_trust tampered (imported -> generated).
        only_manifest = clone_bundle("only-manifest")
        _rewrite_manifest(
            only_manifest,
            lambda payload: payload["skill_versions"][0].__setitem__(
                "effective_trust", "generated"
            ),
        )
        manifest_check = backup.verify(only_manifest)
        assert not manifest_check.ok
        assert not manifest_check.manifest_ok
        assert "manifest_invalid" in manifest_check.issues
        manifest_target = tmp_path / "restore-only-manifest"
        assert not backup.restore(only_manifest, manifest_target).ok
        assert not manifest_target.exists()
        assert not list(tmp_path.glob(".*.restore-*"))

        # 3b. Only disk envelope tampered (with refreshed envelope_sha256 & manifest files).
        only_envelope = clone_bundle("only-envelope")
        env_rel = f"skills/imported/trust-skill/{installed.version_id}/managed-version.json"
        env_path = only_envelope / env_rel
        env_payload = json.loads(env_path.read_text(encoding="utf-8"))
        env_payload["effective_trust"] = "generated"
        env_path.write_text(json.dumps(env_payload), encoding="utf-8")
        raw_env = _resign_envelope(env_path)
        new_env_sha = hashlib.sha256(raw_env).hexdigest()

        def mutate_envelope_manifest(payload):
            payload["skill_versions"][0]["envelope_sha256"] = new_env_sha
            for entry in payload["files"]:
                if entry["path"] == env_rel:
                    entry["sha256"] = new_env_sha
                    entry["byte_size"] = len(raw_env)

        _rewrite_manifest(only_envelope, mutate_envelope_manifest)
        envelope_check = backup.verify(only_envelope)
        assert not envelope_check.ok
        assert not envelope_check.skills_ok
        assert "skill_package_changed" in envelope_check.issues
        envelope_target = tmp_path / "restore-only-envelope"
        assert not backup.restore(only_envelope, envelope_target).ok
        assert not envelope_target.exists()
        assert not list(tmp_path.glob(".*.restore-*"))

        # 3c. Only SQLite skill_versions.effective_trust tampered.
        only_db = clone_bundle("only-db")
        with closing(sqlite3.connect(only_db / "database.sqlite")) as conn:
            conn.execute(
                "UPDATE skill_versions SET effective_trust='generated' WHERE version_id=?",
                (installed.version_id,),
            )
            conn.commit()
        db_bytes = (only_db / "database.sqlite").read_bytes()
        db_sha = hashlib.sha256(db_bytes).hexdigest()

        def mutate_db_manifest(payload):
            for entry in payload["files"]:
                if entry["path"] == "database.sqlite":
                    entry["sha256"] = db_sha
                    entry["byte_size"] = len(db_bytes)

        _rewrite_manifest(only_db, mutate_db_manifest)
        db_check = backup.verify(only_db)
        assert not db_check.ok
        assert not db_check.references_ok
        assert "skill_reference_missing" in db_check.issues
        db_target = tmp_path / "restore-only-db"
        assert not backup.restore(only_db, db_target).ok
        assert not db_target.exists()
        assert not list(tmp_path.glob(".*.restore-*"))

        # 3d. All three stores agree on impossible pair (source_kind=imported, effective_trust=generated).
        cross_pair = clone_bundle("cross-pair")
        cp_env_path = cross_pair / env_rel
        cp_env = json.loads(cp_env_path.read_text(encoding="utf-8"))
        cp_env["effective_trust"] = "generated"
        cp_env_path.write_text(json.dumps(cp_env), encoding="utf-8")
        cp_raw_env = _resign_envelope(cp_env_path)
        cp_env_sha = hashlib.sha256(cp_raw_env).hexdigest()
        with closing(sqlite3.connect(cross_pair / "database.sqlite")) as conn:
            conn.execute(
                "UPDATE skill_versions SET effective_trust='generated' WHERE version_id=?",
                (installed.version_id,),
            )
            conn.commit()
        cp_db_bytes = (cross_pair / "database.sqlite").read_bytes()
        cp_db_sha = hashlib.sha256(cp_db_bytes).hexdigest()

        def mutate_cross_pair_manifest(payload):
            payload["skill_versions"][0]["effective_trust"] = "generated"
            payload["skill_versions"][0]["envelope_sha256"] = cp_env_sha
            for entry in payload["files"]:
                if entry["path"] == env_rel:
                    entry["sha256"] = cp_env_sha
                    entry["byte_size"] = len(cp_raw_env)
                elif entry["path"] == "database.sqlite":
                    entry["sha256"] = cp_db_sha
                    entry["byte_size"] = len(cp_db_bytes)

        _rewrite_manifest(cross_pair, mutate_cross_pair_manifest)
        cross_check = backup.verify(cross_pair)
        assert not cross_check.ok and not cross_check.manifest_ok
        assert "manifest_invalid" in cross_check.issues
        cross_target = tmp_path / "restore-cross-pair"
        assert not backup.restore(cross_pair, cross_target).ok
        assert not cross_target.exists()
        assert not list(tmp_path.glob(".*.restore-*"))

        # 4. Positive round-trip for imported Skill.
        good_target = tmp_path / "restore-imported"
        good_restore = backup.restore(bundle, good_target)
        assert good_restore.ok and good_restore.restored
        with closing(sqlite3.connect(good_target / "store" / "operational.sqlite")) as conn:
            trust_val = conn.execute(
                "SELECT effective_trust FROM skill_versions WHERE version_id=?",
                (installed.version_id,),
            ).fetchone()[0]
        assert trust_val == "imported"
        restored_imp_env = json.loads((good_target / env_rel).read_text(encoding="utf-8"))
        assert restored_imp_env["effective_trust"] == "imported"

        # 5. Capture rejects unknown and cross-pair effective_trust sources without publishing bundle.
        src_pkg = app.data_root.root / "skills" / "imported" / "trust-skill" / installed.version_id
        for bad_trust in ("unknown", "generated"):
            before_bundles = {p.name for p in store.layout.backups_dir.iterdir()}
            handle.run_write(
                lambda exec_, t=bad_trust: exec_.execute(
                    "UPDATE skill_versions SET effective_trust=? WHERE version_id=?",
                    (t, installed.version_id),
                )
            )
            src_env = json.loads((src_pkg / "managed-version.json").read_text(encoding="utf-8"))
            src_env["effective_trust"] = bad_trust
            (src_pkg / "managed-version.json").write_text(json.dumps(src_env), encoding="utf-8")
            _resign_envelope(src_pkg / "managed-version.json")
            with pytest.raises(BackupBundleError):
                backup.create(f"{bad_trust}-source")
            assert {p.name for p in store.layout.backups_dir.iterdir()} == before_bundles
    finally:
        handle.close()

    # 6. Positive round-trip for a generated Skill published via controlled SkillDraftService.
    gen_app = build_application(
        state_root=tmp_path / "gen-state",
        credentials=MemoryCredentialStore(),
        id_source=FixedIdSource(),
    )
    gen_store = OperationalStore(gen_app.data_root.root, maintenance_timeout=0)
    gen_handle = gen_store.initialize()
    try:
        gen_journal = SqliteOperationalJournal(gen_handle)
        gen_services = build_skill_services(gen_app, workspace_id="ws_1", journal=gen_journal)
        candidate = _accepted_candidate(gen_journal)
        draft = gen_services.drafts.create_from_candidate(candidate.candidate_id)
        accepted = gen_services.drafts.accept(draft.draft_id)
        assert gen_services.drafts.get(draft.draft_id).status is SkillDraftStatus.ACCEPTED
        assert accepted.version_id

        gen_backup = OperationalBackupService(gen_store, journal=gen_journal)
        gen_report = gen_backup.create("gen-round-trip")
        gen_bundle = gen_store.layout.backups_dir / gen_report.bundle_name
        gen_manifest = json.loads((gen_bundle / "manifest.json").read_text(encoding="utf-8"))
        gen_entry = next(
            item
            for item in gen_manifest["skill_versions"]
            if item["version_id"] == accepted.version_id
        )
        assert gen_entry["source_kind"] == "generated"
        assert gen_entry["effective_trust"] == "generated"
        assert gen_backup.verify(gen_bundle).ok

        gen_target = tmp_path / "restore-generated"
        gen_restore = gen_backup.restore(gen_bundle, gen_target)
        assert gen_restore.ok and gen_restore.restored
        with closing(sqlite3.connect(gen_target / "store" / "operational.sqlite")) as conn:
            restored_trust, restored_kind = conn.execute(
                "SELECT effective_trust, source_kind FROM skill_versions WHERE version_id=?",
                (accepted.version_id,),
            ).fetchone()
        assert (restored_kind, restored_trust) == ("generated", "generated")
        gen_env_rel = str(Path(gen_entry["package_path"]).parent / "managed-version.json")
        restored_gen_env = json.loads((gen_target / gen_env_rel).read_text(encoding="utf-8"))
        assert restored_gen_env["source_kind"] == "generated"
        assert restored_gen_env["effective_trust"] == "generated"
        assert restored_gen_env["controlled_approval_ref"] is not None
        restored_doctor = OperationalDoctor(
            OperationalStore(gen_target, maintenance_timeout=0)
        ).inspect("ws_1")
        assert "skill_package_drift" not in {issue.code for issue in restored_doctor.issues}
    finally:
        gen_handle.close()

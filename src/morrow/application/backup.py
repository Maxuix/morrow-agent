"""Current Operational Store backup facade."""

from __future__ import annotations

from pathlib import Path

from morrow.adapters.state.journal import SqliteOperationalJournal
from morrow.adapters.state.operational import OperationalStore
from morrow.application.backup_service import (
    BackupDurabilityError,
    BackupError,
    BackupManifestCapacityError,
    BackupService,
    DefinitionSourceBackupError,
    verify_bundle,
)
from morrow.core.backup import BackupBundleReport, BackupRestoreReport, BackupVerificationReport
from morrow.core.store import OperationalStoreLayout


class BackupBundleError(RuntimeError):
    """A backup target or bundle is invalid without exposing host details."""


class BackupDurabilityBundleError(BackupBundleError):
    """Bundle was published via rename, but post-publish durability/readback failed."""

    def __init__(self, exc: BackupDurabilityError) -> None:
        self.target_name = exc.target_name
        self.operation = exc.operation
        self.stage = exc.stage
        self.visibility = exc.visibility
        self.next_step = exc.next_step
        super().__init__(str(exc))


class BackupCapacityBundleError(BackupBundleError):
    """Backup manifest exceeded bounded byte capacity without truncating entries."""

    def __init__(self, exc: BackupManifestCapacityError) -> None:
        self.used_bytes = exc.used_bytes
        self.max_bytes = exc.max_bytes
        super().__init__(str(exc))


class OperationalBackupService:
    """Create, verify, and restore only the current complete bundle format."""

    def __init__(
        self, store: OperationalStore, *, journal: SqliteOperationalJournal | None = None
    ) -> None:
        del journal
        self.store = store
        self.backend = BackupService(store)

    def create(self, bundle_name: str | None = None) -> BackupBundleReport:
        getattr(self, "maintenance_check", lambda: None)()
        name = bundle_name or f"operational-{int(self.store.clock.now().timestamp())}"
        try:
            bundle, manifest, manifest_digest = self.backend.create(name)
        except DefinitionSourceBackupError as exc:
            raise BackupBundleError(
                f"{exc.filename} contains detected secret material; remove the value before backup"
            ) from None
        except BackupDurabilityError as exc:
            raise BackupDurabilityBundleError(exc) from None
        except BackupManifestCapacityError as exc:
            raise BackupCapacityBundleError(exc) from None
        except BackupError as exc:
            raise BackupBundleError("backup bundle could not be completed") from exc
        return BackupBundleReport(
            bundle_name=bundle.name,
            schema_version=manifest.schema_version,
            integrity_ok=True,
            manifest_sha256=manifest_digest,
            artifacts=manifest.artifacts,
            skill_versions=manifest.skill_versions,
        )

    def verify(self, bundle: Path) -> BackupVerificationReport:
        return self.backend.verify(bundle)

    def restore(self, bundle: Path, target_root: Path) -> BackupRestoreReport:
        return self.backend.restore(bundle, target_root)


def verify_backup_bundle(
    bundle: Path, *, state_root: Path | None = None
) -> BackupVerificationReport:
    """Verify a bundle read-only without opening any host operational database."""
    managed_backups_dir = (
        OperationalStoreLayout.from_root(state_root).backups_dir if state_root is not None else None
    )
    try:
        return verify_bundle(bundle, managed_backups_dir=managed_backups_dir)
    except BackupError as exc:
        raise BackupBundleError(str(exc)) from None


__all__ = [
    "BackupBundleError",
    "BackupCapacityBundleError",
    "BackupDurabilityBundleError",
    "OperationalBackupService",
    "verify_backup_bundle",
]

"""Step 5 regressions: backup credential rules, YAML allowlist, and workspace isolation."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import pytest

from fixtures.testing import ScriptedModelProvider
from morrow.adapters.credentials.file import FileCredentialStore
from morrow.adapters.local.search import LocalSearchAdapter
from morrow.adapters.state.operational import OperationalStore
from morrow.application.backup_service import (
    BackupError,
    BackupService,
    _parse_safe_yaml,
    verify_bundle,
)
from morrow.bootstrap import build_application, build_session_application
from morrow.core.agent_runs import ProviderCapabilities
from morrow.core.local_tools import SearchQuery
from morrow.core.store import StoreOpenMode
from morrow.services.code_intelligence import WorkspaceCodeIntelligenceService
from morrow.services.files import LocalFileError, WorkspaceFileService, WorkspacePathResolver
from morrow.services.sandbox import SandboxSnapshotService
from morrow.services.search import WorkspaceSearchService

SECRET_MARKER = "SYNTHETIC-SECRET-MARKER-719283"


def _seed_store_with_config(state_root: Path, backend: str) -> OperationalStore:
    store = OperationalStore(state_root)
    handle = store.open(StoreOpenMode.CREATE)
    handle.close()
    (state_root / "config.yaml").write_text(
        f"schema_version: 2\nrevision: 1\ncredential_store: {backend}\n",
        encoding="utf-8",
    )
    cred_store = FileCredentialStore(state_root)
    cred_store.set("provider:demo:1", SECRET_MARKER)
    return store


def _assert_no_marker_in_tree(root: Path, marker: str = SECRET_MARKER) -> None:
    encoded = marker.encode("utf-8")
    for path in root.rglob("*"):
        if path.is_file() and not path.is_symlink():
            assert encoded not in path.read_bytes(), f"secret marker leaked in {path}"


def _write_manifest_digest(bundle: Path) -> None:
    raw = (bundle / "manifest.json").read_bytes()
    (bundle / "manifest.sha256").write_text(hashlib.sha256(raw).hexdigest() + "\n")


@pytest.mark.parametrize("backend", ["file", "keyring"])
def test_backup_create_verify_restore_with_global_credential_store_and_existing_cred_file(
    tmp_path, backend
):
    state_root = tmp_path / "state"
    store = _seed_store_with_config(state_root, backend)
    service = BackupService(store)
    bundle, _manifest, _digest = service.create(f"ok-{backend}")
    _assert_no_marker_in_tree(bundle)

    report = verify_bundle(bundle, managed_backups_dir=store.layout.backups_dir)
    assert report.ok, report.issues
    assert report.credentials_excluded is True

    restore_target = tmp_path / f"restored-{backend}"
    restored = service.restore(bundle, restore_target)
    assert restored.restored, restored.issues
    assert f"credential_store: {backend}" in (restore_target / "config.yaml").read_text()
    _assert_no_marker_in_tree(restore_target)


@pytest.mark.parametrize(
    "member_name",
    [
        "credentials.json",
        "CREDENTIALS.JSON",
        ".credentials.json.abc123.tmp",
        "credentials.json.bak",
        "credentials.json.1.bak",
        "credentials.lock",
    ],
)
def test_backup_verify_rejects_forged_credential_members(tmp_path, member_name):
    state_root = tmp_path / "state"
    store = _seed_store_with_config(state_root, "file")
    service = BackupService(store)
    bundle, _manifest, _digest = service.create("base")

    forged = tmp_path / "forged.bundle"
    shutil.copytree(bundle, forged)
    (forged / member_name).write_text("{}", encoding="utf-8")

    report = verify_bundle(forged)
    assert not report.ok
    assert report.credentials_excluded is False
    assert "credentials_present" in report.issues


@pytest.mark.parametrize(
    ("relative_path", "yaml_text"),
    [
        ("config.yaml", "schema_version: 2\nrevision: 1\ncredential_store: null\n"),
        ("config.yaml", "schema_version: 2\nrevision: 1\ncredential_store: sqlite\n"),
        ("config.yaml", "schema_version: 2\nrevision: 1\ncredential_store: FILE\n"),
        ("config.yaml", "schema_version: 2\nrevision: 1\nnested:\n  credential_store: file\n"),
        ("extensions.yaml", "schema_version: 1\nrevision: 1\ncredential_store: file\n"),
        (
            "workspaces/ws_1/preferences.yaml",
            "schema_version: 1\nrevision: 1\ncredential_store: keyring\n",
        ),
    ],
)
def test_parse_safe_yaml_allows_only_top_level_global_credential_store_enum(
    relative_path, yaml_text
):
    with pytest.raises(ValueError):
        _parse_safe_yaml(yaml_text.encode("utf-8"), relative_path=relative_path)


def test_backup_rejects_forged_bundle_with_nested_or_invalid_credential_store(tmp_path):
    state_root = tmp_path / "state"
    store = _seed_store_with_config(state_root, "file")
    service = BackupService(store)
    bundle, _manifest, _digest = service.create("base")

    forged = tmp_path / "forged-yaml.bundle"
    shutil.copytree(bundle, forged)
    bad_cfg = b"schema_version: 2\nrevision: 1\ncredential_store: invalid\n"
    (forged / "config.yaml").write_bytes(bad_cfg)
    manifest = json.loads((forged / "manifest.json").read_text(encoding="utf-8"))
    for entry in manifest["files"]:
        if entry["path"] == "config.yaml":
            entry["sha256"] = hashlib.sha256(bad_cfg).hexdigest()
            entry["byte_size"] = len(bad_cfg)
    (forged / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    _write_manifest_digest(forged)

    report = verify_bundle(forged)
    assert not report.ok
    assert "yaml_invalid" in report.issues

    # Source config with invalid credential_store is rejected at backup creation.
    (state_root / "config.yaml").write_bytes(bad_cfg)
    with pytest.raises(BackupError):
        service.create("bad-source")


@pytest.mark.parametrize("overlap", ["equal", "workspace_inside_state"])
def test_workspace_equal_or_inside_state_root_is_rejected(tmp_path, overlap):
    state_root = tmp_path / "state"
    state_root.mkdir()
    ws = state_root if overlap == "equal" else state_root / "nested-ws"
    ws.mkdir(exist_ok=True)
    with pytest.raises(LocalFileError) as caught:
        WorkspacePathResolver(ws, excluded_roots=(state_root,))
    assert caught.value.code == "state_root_overlap"


def test_custom_state_root_inside_workspace_is_isolated_across_tools_and_sandbox(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    state_root = ws / "custom-state"
    cred_store = FileCredentialStore(state_root)
    cred_store.set("provider:demo:1", SECRET_MARKER)
    # Temp file left behind by an interrupted write.
    temp_file = state_root / ".credentials.json.orphan.tmp"
    temp_file.write_text(SECRET_MARKER, encoding="utf-8")
    temp_file.chmod(0o600)
    # Symlink alias inside the workspace pointing at the custom state dir.
    alias = ws / "state-alias"
    alias.symlink_to(state_root)
    # Ordinary file named credentials.json outside state_root must remain accessible.
    notes = ws / "notes"
    notes.mkdir()
    ordinary = notes / "credentials.json"
    ordinary.write_text('{"note": "ordinary-project-file"}\n', encoding="utf-8")
    sample_py = ws / "sample.py"
    sample_py.write_text("def hello():\n    return 'world'\n", encoding="utf-8")
    (state_root / "leak.py").write_text(f"TOKEN = '{SECRET_MARKER}'\n", encoding="utf-8")

    resolver = WorkspacePathResolver(ws, excluded_roots=(state_root,))
    files = WorkspaceFileService(resolver)

    # Ordinary file elsewhere is readable and listed.
    assert "ordinary-project-file" in files.read_source_text("notes/credentials.json").text

    # Direct reads/mutations inside custom-state, temp file, and alias are blocked.
    for blocked in (
        "custom-state",
        "custom-state/credentials.json",
        "custom-state/.credentials.json.orphan.tmp",
        "state-alias",
        "state-alias/credentials.json",
    ):
        with pytest.raises(LocalFileError):
            resolver.resolve_existing(blocked)
    with pytest.raises(LocalFileError):
        resolver.resolve_mutation("custom-state/new.txt")

    # list_directory and find_files exclude custom-state, temp files, and alias.
    listing = files.list_directory(".", depth=3)
    listed_paths = {e.path for e in listing.entries}
    assert "notes/credentials.json" in listed_paths
    assert not any("custom-state" in p or "state-alias" in p or "orphan" in p for p in listed_paths)

    found = files.find_files(".", pattern="*")
    assert "notes/credentials.json" in found.paths
    assert not any("custom-state" in p or "state-alias" in p or "orphan" in p for p in found.paths)

    # Search excludes custom-state with both rg (if installed) and stdlib Python fallback.
    py_search = WorkspaceSearchService(files, adapter=LocalSearchAdapter(rg_path=None))
    py_scan = py_search.adapter.search(
        workspace_root=ws,
        search_root=ws,
        relative_root=".",
        query=SearchQuery(pattern=SECRET_MARKER, literal=True),
        excluded_roots=resolver.excluded_roots,
    )
    assert py_scan.matches == ()

    default_search = WorkspaceSearchService(files)
    default_res = default_search.search_text(
        ".", query=SearchQuery(pattern=SECRET_MARKER, literal=True)
    )
    assert default_res.matches == ()

    # Code intelligence excludes custom-state Python files.
    code = WorkspaceCodeIntelligenceService(files)
    try:
        paths = code._paths(".", None, [])
        assert "sample.py" in paths
        assert not any("custom-state" in p or "state-alias" in p for p in paths)
    finally:
        code.close()

    # Sandbox snapshots exclude custom-state, temp files, and alias symlinks.
    sandbox = SandboxSnapshotService(files)
    session = sandbox.prepare(ws, run_id="run_iso", call_id="call_iso")
    try:
        _assert_no_marker_in_tree(session.snapshot_root)
        assert (session.snapshot_root / "notes" / "credentials.json").is_file()
        assert not (session.snapshot_root / "custom-state").exists()
        assert not (session.snapshot_root / "state-alias").exists()
    finally:
        sandbox.cleanup(session)


async def test_file_backed_session_redacts_secret_across_logs_events_and_process_output(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("MORROW_DEMO_API_KEY", raising=False)
    ws = tmp_path / "ws"
    ws.mkdir()
    state_root = ws / "custom-state"
    state_root.mkdir(mode=0o700)
    (state_root / "config.yaml").write_text(
        "schema_version: 2\nrevision: 1\ncredential_store: file\n",
        encoding="utf-8",
    )
    app = build_application(state_root=state_root)
    app.registry.register(
        "fake-adapter",
        lambda _cfg, _cred: ScriptedModelProvider([["safe reply"]]),
        capabilities=ProviderCapabilities(),
    )
    app.provider_service.add_provider(
        "demo", adapter_id="fake-adapter", base_url="https://example.test", secret=SECRET_MARKER
    )
    app.provider_service.add_model("demo", "model")
    app.provider_service.use_model("demo", "model")

    identity = app.workspace_service.confirm(app.workspace_service.resolve(ws))
    session_app = build_session_application(app, identity)
    try:
        redacted, _names, _count = session_app.process.redactor.redact(
            f"token={SECRET_MARKER}\n".encode()
        )
        assert SECRET_MARKER not in redacted
        assert "<redacted>" in redacted
        await session_app.orchestrator.dispatch("hello")
        # Scan YAML, SQLite, and artifacts inside state_root (excluding credentials.json).
        for path in state_root.rglob("*"):
            if not path.is_file() or path.is_symlink():
                continue
            if path == state_root / "credentials.json":
                continue
            assert SECRET_MARKER.encode("utf-8") not in path.read_bytes(), (
                f"secret marker leaked into {path}"
            )
    finally:
        session_app.persistence.store_session.close()

from __future__ import annotations

import multiprocessing
import os

import pytest
import yaml

from fixtures.credentials import MemoryCredentialStore
from morrow.adapters.state.yaml import (
    GlobalConfigYamlStore,
    ProjectStateYamlStore,
    WorkspaceIndexYamlStore,
)
from morrow.bootstrap import build_application
from morrow.core.models import Profile, StateLoadStatus, StateWriteStatus
from morrow.services.workspace import (
    DataRoot,
    WorkspaceError,
    WorkspaceService,
    WorkspaceWriterLock,
)

# Spawn imports application modules before reaching the synchronization barriers.
# Give contended hosts setup time without using elapsed time as a correctness assertion.
PROCESS_TIMEOUT = 60


def _cleanup_processes(processes):
    for process in processes:
        if process.is_alive():
            process.terminate()
            process.join(timeout=5)
        process.close()


def _run_competing_processes(processes, ready, start, results):
    for process in processes:
        process.start()
    try:
        for _ in processes:
            assert ready.get(timeout=PROCESS_TIMEOUT) is True
        start.set()
        outcomes = [results.get(timeout=PROCESS_TIMEOUT) for _ in processes]
        for process in processes:
            process.join(timeout=PROCESS_TIMEOUT)
            assert process.exitcode == 0
        return outcomes
    finally:
        _cleanup_processes(processes)
        ready.close()
        results.close()


def _confirm_workspace_in_process(state_root, project, ready, start, results):
    class ProcessIdSource:
        def new_id(self, prefix):
            return f"{prefix}_process_{os.getpid()}"

    service = WorkspaceService(
        DataRoot(state_root),
        WorkspaceIndexYamlStore(state_root),
        id_source=ProcessIdSource(),
    )
    resolution = service.resolve(project)
    ready.put(True)
    assert start.wait(timeout=PROCESS_TIMEOUT)
    try:
        identity = service.confirm(resolution)
        results.put(("ok", identity.workspace_id))
    except Exception as exc:  # pragma: no cover - asserted through the parent process
        results.put(("error", type(exc).__name__))


def _hold_workspace_writer_lock(state_root, workspace_id, acquired, release):
    with WorkspaceWriterLock(DataRoot(state_root), workspace_id):
        acquired.set()
        assert release.wait(timeout=PROCESS_TIMEOUT)


def _mutate_profile_in_process(
    state_root,
    workspace_id,
    action,
    expected_revision,
    ready,
    start,
    results,
):
    store = ProjectStateYamlStore(state_root)
    ready.put(True)
    assert start.wait(timeout=PROCESS_TIMEOUT)
    if action == "write":
        result = store.write_profile(
            workspace_id,
            Profile(name=f"profile-{os.getpid()}"),
            expected_revision=expected_revision,
        )
    else:
        result = store.clear_profile(workspace_id, expected_revision=expected_revision)
    results.put((result.status.value, result.revision))


def test_workspace_confirmation_is_the_only_id_publication(tmp_path):
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    resolution = app.workspace_service.resolve(tmp_path)
    assert resolution.status == "candidate"
    assert not (tmp_path / "state" / "workspace-index.yaml").exists()
    identity = app.workspace_service.confirm(resolution)
    assert identity.workspace_id
    assert app.workspace_service.resolve(tmp_path).identity.workspace_id == identity.workspace_id


def test_repeated_confirmation_of_one_stale_candidate_is_idempotent(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    stale_candidate = app.workspace_service.resolve(project)

    first = app.workspace_service.confirm(stale_candidate)
    repeated = app.workspace_service.confirm(stale_candidate)

    assert repeated.workspace_id == first.workspace_id
    index = app.index_store.load().value
    assert list(index.workspaces) == [first.workspace_id]


def test_concurrent_confirmation_returns_one_authoritative_workspace_id(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    state_root = tmp_path / "state"
    context = multiprocessing.get_context("spawn")
    ready = context.Queue()
    start = context.Event()
    results = context.Queue()
    processes = [
        context.Process(
            target=_confirm_workspace_in_process,
            args=(state_root, project, ready, start, results),
        )
        for _ in range(2)
    ]
    outcomes = _run_competing_processes(processes, ready, start, results)

    assert [status for status, _ in outcomes] == ["ok", "ok"]
    assert len({workspace_id for _, workspace_id in outcomes}) == 1
    index = WorkspaceIndexYamlStore(state_root).load().value
    assert len(index.workspaces) == 1


def test_nested_git_workspace_does_not_reuse_registered_parent(tmp_path):
    parent = tmp_path / "parent"
    nested = parent / "nested-repo"
    nested.mkdir(parents=True)
    (nested / ".git").mkdir()
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    app.workspace_service.confirm(app.workspace_service.resolve(parent))

    resolution = app.workspace_service.resolve(nested)

    assert resolution.status == "candidate"
    assert resolution.candidate.path == str(nested)
    assert resolution.candidate.git_root == str(nested)


def test_git_workspace_candidate_uses_repository_root_when_started_below_root(tmp_path):
    repo = tmp_path / "repo"
    subdir = repo / "src"
    subdir.mkdir(parents=True)
    (repo / ".git").mkdir()
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())

    resolution = app.workspace_service.resolve(subdir)

    assert resolution.status == "candidate"
    assert resolution.candidate.path == str(repo)
    assert resolution.candidate.git_root == str(repo)


def test_registered_exact_path_remains_authoritative_after_git_init(tmp_path):
    project = tmp_path / "project"
    child = project / "src"
    child.mkdir(parents=True)
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    identity = app.workspace_service.confirm(app.workspace_service.resolve(project))
    (project / ".git").mkdir()

    assert app.workspace_service.resolve(child).identity.workspace_id == identity.workspace_id


def test_existing_path_alias_resolves_to_registered_identity(tmp_path):
    project = tmp_path / "project"
    alias = tmp_path / "project-alias"
    project.mkdir()
    alias.symlink_to(project, target_is_directory=True)
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    identity = app.workspace_service.confirm(app.workspace_service.resolve(project))

    assert app.workspace_service.resolve(alias).identity.workspace_id == identity.workspace_id


def test_non_git_child_reuses_nearest_registered_parent(tmp_path):
    project = tmp_path / "project"
    child = project / "src" / "package"
    child.mkdir(parents=True)
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    identity = app.workspace_service.confirm(app.workspace_service.resolve(project))

    assert app.workspace_service.resolve(child).identity.workspace_id == identity.workspace_id


def test_distinct_git_worktree_roots_receive_distinct_identities(tmp_path):
    first = tmp_path / "worktree-a"
    second = tmp_path / "worktree-b"
    first.mkdir()
    second.mkdir()
    (first / ".git").write_text("gitdir: ../repo/.git/worktrees/a\n", encoding="utf-8")
    (second / ".git").write_text("gitdir: ../repo/.git/worktrees/b\n", encoding="utf-8")
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())

    first_identity = app.workspace_service.confirm(app.workspace_service.resolve(first))
    second_identity = app.workspace_service.confirm(app.workspace_service.resolve(second))

    assert first_identity.workspace_id != second_identity.workspace_id


def test_two_workspaces_have_isolated_profile_state(tmp_path):
    project_a = tmp_path / "a"
    project_b = tmp_path / "b"
    project_a.mkdir()
    project_b.mkdir()
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    a = app.workspace_service.confirm(app.workspace_service.resolve(project_a))
    b = app.workspace_service.confirm(app.workspace_service.resolve(project_b))
    app.project_store.write_profile(a.workspace_id, Profile(name="A"))
    assert app.project_store.load_profile(b.workspace_id).value is None
    assert app.project_store.load_preferences(b.workspace_id).value is None


@pytest.mark.parametrize(
    ("document_name", "write_method", "clear_method", "first_value", "second_value"),
    [
        (
            "profile.yaml",
            "write_profile",
            "clear_profile",
            Profile(name="first"),
            Profile(name="second"),
        )
    ],
)
def test_clear_persists_revision_and_rejects_stale_recreation(
    tmp_path,
    document_name,
    write_method,
    clear_method,
    first_value,
    second_value,
):
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    workspace_id = "ws_revision"
    write = getattr(app.project_store, write_method)
    clear = getattr(app.project_store, clear_method)
    path = app.data_root.workspaces_path / workspace_id / document_name

    assert clear(workspace_id, expected_revision=0).revision == 0
    assert not path.exists()
    assert write(workspace_id, first_value, expected_revision=0).revision == 1
    assert write(workspace_id, second_value, expected_revision=1).revision == 2

    cleared = clear(workspace_id, expected_revision=2)
    assert cleared.status == StateWriteStatus.OK
    assert cleared.revision == 3
    assert path.exists()
    primary = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert primary["schema_version"] == 2
    assert primary["state"] == "cleared"
    assert write_method.removeprefix("write_") not in primary
    backup = yaml.safe_load(path.with_suffix(path.suffix + ".bak").read_text(encoding="utf-8"))
    assert backup["revision"] == 2
    assert backup["state"] == "present"
    backup_load = getattr(
        app.project_store,
        f"load_{write_method.removeprefix('write_')}_backup",
    )(workspace_id)
    assert backup_load.status == StateLoadStatus.OK
    assert backup_load.presence.value == "present"
    assert backup_load.revision == 2
    cleared_bytes = path.read_bytes()
    cleared_load = getattr(app.project_store, f"load_{write_method.removeprefix('write_')}")(
        workspace_id
    )
    assert cleared_load.status == StateLoadStatus.OK
    assert cleared_load.presence.value == "cleared"
    assert cleared_load.value is None
    assert cleared_load.revision == 3

    stale = write(workspace_id, first_value, expected_revision=0)
    assert stale.status == StateWriteStatus.REVISION_CONFLICT
    assert stale.revision == 3
    assert path.read_bytes() == cleared_bytes
    idempotent = clear(workspace_id, expected_revision=3)
    assert idempotent.status == StateWriteStatus.OK
    assert idempotent.revision == 3
    assert path.read_bytes() == cleared_bytes

    recreated = write(workspace_id, first_value, expected_revision=3)
    assert recreated.status == StateWriteStatus.OK
    assert recreated.revision == 4


@pytest.mark.parametrize(
    "load_method",
    ["load_preferences", "load_profile"],
)
def test_missing_workspace_document_has_explicit_successful_presence(tmp_path, load_method):
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())

    loaded = getattr(app.project_store, load_method)("ws_missing")

    assert loaded.status == StateLoadStatus.OK
    assert loaded.presence.value == "missing"
    assert loaded.value is None
    assert loaded.revision == 0


def test_missing_workspace_backup_is_distinct_from_missing_primary(tmp_path):
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())

    primary = app.project_store.load_profile("ws_missing")
    backup = app.project_store.load_profile_backup("ws_missing")

    assert primary.status == StateLoadStatus.OK
    assert primary.presence.value == "missing"
    assert backup.status == StateLoadStatus.CORRUPT
    assert backup.error == "backup_missing"


@pytest.mark.parametrize(
    ("document_name", "write_method", "clear_method", "value"),
    [("profile.yaml", "write_profile", "clear_profile", Profile(name="valid"))],
)
@pytest.mark.parametrize(
    "invalid_bytes",
    [b"not: [valid", b"schema_version: 99\nrevision: 5\n"],
)
def test_invalid_workspace_documents_are_never_overwritten_by_write_or_clear(
    tmp_path,
    document_name,
    write_method,
    clear_method,
    value,
    invalid_bytes,
):
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    path = app.data_root.workspaces_path / "ws_invalid" / document_name
    path.parent.mkdir(parents=True)
    path.write_bytes(invalid_bytes)

    written = getattr(app.project_store, write_method)("ws_invalid", value, expected_revision=5)
    cleared = getattr(app.project_store, clear_method)("ws_invalid", expected_revision=5)

    assert written.status == StateWriteStatus.FAILED
    assert cleared.status == StateWriteStatus.FAILED
    assert path.read_bytes() == invalid_bytes


def test_revision_conflict_does_not_overwrite_document(tmp_path):
    store = GlobalConfigYamlStore(tmp_path)
    first = store.update(lambda value: value)
    assert first.status == StateWriteStatus.OK
    before = (tmp_path / "config.yaml").read_bytes()
    conflict = store.update(
        lambda value: value,
        expected_revision=0,
    )
    assert conflict.status == StateWriteStatus.REVISION_CONFLICT
    assert (tmp_path / "config.yaml").read_bytes() == before


def test_failed_atomic_replace_preserves_source_and_valid_backup(tmp_path):
    store = GlobalConfigYamlStore(tmp_path)
    assert store.update(lambda value: value).status == StateWriteStatus.OK
    before = (tmp_path / "config.yaml").read_bytes()

    def inject(point):
        if point == "replace":
            raise OSError("injected replacement failure")

    failing = GlobalConfigYamlStore(tmp_path, failure_injector=inject)
    result = failing.update(lambda value: value)
    assert result.status == StateWriteStatus.FAILED
    assert (tmp_path / "config.yaml").read_bytes() == before
    assert failing.load().status == StateLoadStatus.OK


@pytest.mark.parametrize("action", ["write", "clear"])
@pytest.mark.parametrize(
    "failure_point",
    ["temporary_write", "fsync", "replace", "directory_fsync"],
)
def test_workspace_publication_failures_leave_deterministic_valid_state(
    tmp_path, action, failure_point
):
    state_root = tmp_path / "state"
    workspace_id = "ws_failure"
    baseline = ProjectStateYamlStore(state_root)
    assert (
        baseline.write_profile(workspace_id, Profile(name="before"), expected_revision=0).status
        == StateWriteStatus.OK
    )
    path = state_root / "workspaces" / workspace_id / "profile.yaml"
    before = path.read_bytes()

    def inject(point):
        if point == failure_point:
            raise OSError(f"injected {point}")

    failing = ProjectStateYamlStore(state_root, failure_injector=inject)
    if action == "write":
        result = failing.write_profile(workspace_id, Profile(name="after"), expected_revision=1)
    else:
        result = failing.clear_profile(workspace_id, expected_revision=1)

    assert result.status == StateWriteStatus.FAILED
    loaded = baseline.load_profile(workspace_id)
    assert loaded.status == StateLoadStatus.OK
    if failure_point == "directory_fsync":
        assert result.error == "published_durability_unconfirmed"
        assert result.revision == 2
        assert loaded.revision == 2
        assert loaded.presence.value == ("present" if action == "write" else "cleared")
    else:
        assert path.read_bytes() == before
        assert loaded.revision == 1
        assert loaded.presence.value == "present"
    backup_path = path.with_suffix(path.suffix + ".bak")
    if backup_path.exists():
        backup = yaml.safe_load(backup_path.read_text(encoding="utf-8"))
        assert backup["schema_version"] == 2
        assert backup["revision"] == 1
        assert backup["state"] == "present"


def test_last_valid_backup_can_be_inspected_without_undo_command(tmp_path):
    store = GlobalConfigYamlStore(tmp_path)
    store.update(lambda value: value)
    store.update(lambda value: value)
    backup = store.load_backup()
    assert backup.status == StateLoadStatus.OK
    assert backup.value.revision == 1


def test_corrupt_and_future_documents_are_distinguishable(tmp_path):
    store = GlobalConfigYamlStore(tmp_path)
    path = tmp_path / "config.yaml"
    path.write_text("not: [valid", encoding="utf-8")
    assert store.load().status == StateLoadStatus.CORRUPT
    path.write_text("schema_version: 99\nrevision: 5\n", encoding="utf-8")
    assert store.load().status == StateLoadStatus.UNSUPPORTED_SCHEMA


def test_relink_retains_workspace_id_and_state(tmp_path):
    old = tmp_path / "old"
    new = tmp_path / "new"
    old.mkdir()
    new.mkdir()
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    identity = app.workspace_service.confirm(app.workspace_service.resolve(old))
    app.project_store.write_profile(identity.workspace_id, Profile(name="keep"))
    updated = app.workspace_service.relink(identity.workspace_id, new)
    assert updated.workspace_id == identity.workspace_id
    assert app.project_store.load_profile(identity.workspace_id).value.profile.name == "keep"


def test_relink_rejects_effective_git_root_owned_by_another_workspace(tmp_path):
    repo = tmp_path / "repo"
    subdirectory = repo / "src"
    other = tmp_path / "other"
    subdirectory.mkdir(parents=True)
    other.mkdir()
    (repo / ".git").mkdir()
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    owner = app.workspace_service.confirm(app.workspace_service.resolve(repo))
    second = app.workspace_service.confirm(app.workspace_service.resolve(other))
    before = app.data_root.index_path.read_bytes()

    try:
        app.workspace_service.relink(second.workspace_id, subdirectory)
        raise AssertionError("relink should reject a Git root owned by another workspace")
    except WorkspaceError:
        pass

    assert app.data_root.index_path.read_bytes() == before
    assert app.workspace_service.resolve(repo).identity.workspace_id == owner.workspace_id


def test_workspace_writer_lock_is_outside_project_and_rejects_second_writer(tmp_path):
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    project = tmp_path / "project"
    project.mkdir()
    identity = app.workspace_service.confirm(app.workspace_service.resolve(project))
    with WorkspaceWriterLock(app.data_root, identity.workspace_id):
        try:
            with WorkspaceWriterLock(app.data_root, identity.workspace_id, timeout=0):
                raise AssertionError("second writer should not acquire")
        except WorkspaceError:
            pass
    assert not (project / f"{identity.workspace_id}.lock").exists()


def test_workspace_writer_lock_rejects_a_separate_process_without_project_writes(tmp_path):
    state_root = tmp_path / "state"
    project = tmp_path / "project"
    project.mkdir()
    context = multiprocessing.get_context("spawn")
    acquired = context.Event()
    release = context.Event()
    process = context.Process(
        target=_hold_workspace_writer_lock,
        args=(state_root, "ws_process_lock", acquired, release),
    )
    process.start()
    try:
        assert acquired.wait(timeout=PROCESS_TIMEOUT)
        with pytest.raises(WorkspaceError):
            with WorkspaceWriterLock(DataRoot(state_root), "ws_process_lock", timeout=0):
                pass
        release.set()
        process.join(timeout=PROCESS_TIMEOUT)
        assert process.exitcode == 0
    finally:
        release.set()
        _cleanup_processes([process])

    assert list(project.iterdir()) == []


@pytest.mark.parametrize(
    ("action", "starting_revision", "expected_success_revision", "expected_presence"),
    [
        ("write", 1, 2, "present"),
        ("clear", 2, 3, "cleared"),
    ],
)
def test_competing_workspace_publications_are_serialized_across_processes(
    tmp_path,
    action,
    starting_revision,
    expected_success_revision,
    expected_presence,
):
    state_root = tmp_path / "state"
    workspace_id = "ws_competing"
    store = ProjectStateYamlStore(state_root)
    assert (
        store.write_profile(
            workspace_id, Profile(name="revision one"), expected_revision=0
        ).revision
        == 1
    )
    if starting_revision == 2:
        assert (
            store.write_profile(
                workspace_id, Profile(name="revision two"), expected_revision=1
            ).revision
            == 2
        )
    context = multiprocessing.get_context("spawn")
    ready = context.Queue()
    start = context.Event()
    results = context.Queue()
    processes = [
        context.Process(
            target=_mutate_profile_in_process,
            args=(
                state_root,
                workspace_id,
                action,
                starting_revision,
                ready,
                start,
                results,
            ),
        )
        for _ in range(2)
    ]
    outcomes = _run_competing_processes(processes, ready, start, results)

    assert sorted(status for status, _ in outcomes) == ["ok", "revision_conflict"]
    assert {revision for _, revision in outcomes} == {expected_success_revision}
    loaded = store.load_profile(workspace_id)
    assert loaded.revision == expected_success_revision
    assert loaded.presence.value == expected_presence


def test_removed_workspace_is_hidden_from_get_and_resolve_by_default(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    identity = app.workspace_service.confirm(app.workspace_service.resolve(project))
    app.workspace_service.update_entry(identity.workspace_id, removed=True)

    assert app.workspace_service.get(identity.workspace_id) is None
    revived = app.workspace_service.get(identity.workspace_id, include_removed=True)
    assert revived is not None and revived.workspace_id == identity.workspace_id

    resolution = app.workspace_service.resolve(project)
    assert resolution.status == "candidate"
    assert resolution.identity is None
    including_removed = app.workspace_service.resolve(project, include_removed=True)
    assert including_removed.status == "existing"
    assert including_removed.identity.workspace_id == identity.workspace_id


def test_confirm_revives_removed_workspace_without_duplicate(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    identity = app.workspace_service.confirm(app.workspace_service.resolve(project))
    app.workspace_service.update_entry(identity.workspace_id, removed=True)
    assert app.workspace_service.listing()["items"] == []

    reopened = app.workspace_service.confirm(app.workspace_service.resolve(project))

    assert reopened.workspace_id == identity.workspace_id
    items = app.workspace_service.listing()["items"]
    assert [item["workspace_id"] for item in items] == [identity.workspace_id]
    index = app.index_store.load().value
    assert list(index.workspaces) == [identity.workspace_id]


def test_cli_identity_rejects_removed_workspace_by_id_and_path(tmp_path):
    from morrow.interfaces import approval_cli, workflow_cli

    project = tmp_path / "project"
    project.mkdir()
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    identity = app.workspace_service.confirm(app.workspace_service.resolve(project))
    app.workspace_service.update_entry(identity.workspace_id, removed=True)

    for identity_resolver in (workflow_cli._identity, approval_cli._identity):
        with pytest.raises(WorkspaceError):
            identity_resolver(app, identity.workspace_id, project)
        with pytest.raises(WorkspaceError):
            identity_resolver(app, None, project)


def test_stale_similar_matches_git_root_name_from_subdirectory(tmp_path):
    old_repo = tmp_path / "old_parent" / "moved_repo"
    old_repo.mkdir(parents=True)
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    stale_identity = app.workspace_service.confirm(app.workspace_service.resolve(old_repo))
    old_repo.rmdir()

    new_repo = tmp_path / "new_parent" / "moved_repo"
    (new_repo / ".git").mkdir(parents=True)
    sub = new_repo / "src"
    sub.mkdir()

    resolution = app.workspace_service.resolve(sub)
    assert resolution.status == "candidate"
    assert stale_identity.workspace_id in resolution.candidate.similar_workspace_ids

    preview = app.workspace_service.preview_open(sub)
    assert preview["outcome"] == "create_new"
    assert preview["resolved_root"] == str(new_repo.resolve())
    assert preview["scope_widened"] is True
    assert any(
        item["workspace_id"] == stale_identity.workspace_id
        for item in preview["stale_similar_workspaces"]
    )


def test_confirm_single_txn_revive_and_entity_swap_rejection(tmp_path):
    from morrow.services.workspace import capture_directory_entity

    project = tmp_path / "project"
    project.mkdir()
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    service = app.workspace_service
    identity = service.confirm(service.resolve(project))
    service.update_entry(identity.workspace_id, removed=True)
    rev_before = service._entries().revision

    resolution = service.resolve(project, include_removed=True)
    revived = service.confirm(resolution, touch=True)
    assert revived.workspace_id == identity.workspace_id
    # Single YAML transaction for revive + touch.
    assert service._entries().revision == rev_before + 1
    assert service.listing()["items"][0]["last_used_at"] is not None

    # Same-path directory entity swap with unchanged index revision must fail closed.
    other = tmp_path / "other"
    other.mkdir()
    other_entity = capture_directory_entity(other)
    other_resolution = service.resolve(other)
    expected_rev = service._entries().revision
    other.rmdir()
    other.mkdir()  # New directory at same path, different inode, same revision.
    with pytest.raises(WorkspaceError) as exc_info:
        service.confirm(
            other_resolution,
            expected_revision=expected_rev,
            expected_root=str(other.resolve()),
            expected_outcome="create_new",
            verify_entity=lambda p: capture_directory_entity(p) == other_entity,
        )
    assert getattr(exc_info.value, "code", None) == "stale"
    assert service.get(identity.workspace_id) is not None
    assert len(service.listing()["items"]) == 1


def test_relink_rejects_old_root_or_target_root_drift_as_stale(tmp_path):
    old_dir = tmp_path / "old"
    old_dir.mkdir()
    new_dir = tmp_path / "new"
    new_dir.mkdir()
    app = build_application(state_root=tmp_path / "state", credentials=MemoryCredentialStore())
    service = app.workspace_service
    identity = service.confirm(service.resolve(old_dir))
    rev = service._entries().revision

    with pytest.raises(WorkspaceError) as exc_info:
        service.relink(
            identity.workspace_id,
            new_dir,
            expected_revision=rev,
            expected_old_path=str(tmp_path / "wrong-old"),
            expected_root=str(new_dir.resolve()),
        )
    assert getattr(exc_info.value, "code", None) == "stale"

    other = tmp_path / "owned"
    other.mkdir()
    service.confirm(service.resolve(other))
    with pytest.raises(WorkspaceError) as exc_info:
        service.relink(
            identity.workspace_id,
            other,
            expected_revision=service._entries().revision,
            expected_old_path=identity.path,
            expected_root=str(other.resolve()),
        )
    assert getattr(exc_info.value, "code", None) == "conflict"

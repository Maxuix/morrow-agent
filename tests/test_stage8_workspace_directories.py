import os

import pytest

from morrow.adapters.state.yaml import WorkspaceIndexYamlStore
from morrow.core.models import WorkspaceIndexEntry
from morrow.services.directories import DirectoryService
from morrow.services.workspace import DataRoot, WorkspaceError, WorkspaceService


def test_picker_bounds_creation_aliases_and_identity(tmp_path):
    root = tmp_path / "allowed"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    picker = DirectoryService((root,))
    project = picker.create(str(root), "project")
    (root / "alias").symlink_to(project, target_is_directory=True)
    (root / "escape").symlink_to(outside, target_is_directory=True)
    assert picker.validate(root / "alias") == project
    assert picker.browse(str(root))["items"] == [{"name": "project", "path": str(project)}]
    assert picker.browse(str(root))["parent"] is None
    assert picker.browse()["roots"] == [str(root)]
    for path in (outside, root / "escape", root / ".."):
        with pytest.raises(WorkspaceError):
            picker.validate(path)
    for name in ("", "..", "../escape", "a/b", "a\\b", "\x00"):
        with pytest.raises(WorkspaceError):
            picker.create(str(root), name)
    with pytest.raises(WorkspaceError, match="already exists"):
        picker.create(str(root), "project")
    service = WorkspaceService(
        DataRoot(tmp_path / "data"), WorkspaceIndexYamlStore(tmp_path / "data")
    )
    first = service.confirm(picker.resolve_workspace(service, str(project)))
    assert service.confirm(picker.resolve_workspace(service, str(root / "alias"))) == first
    assert not (project / ".git").exists()


def test_picker_git_boundary_and_bounded_list(tmp_path):
    (tmp_path / ".git").mkdir()
    root = tmp_path / "allowed"
    root.mkdir()
    picker = DirectoryService((root,))
    service = WorkspaceService(
        DataRoot(tmp_path / "data"), WorkspaceIndexYamlStore(tmp_path / "data")
    )
    with pytest.raises(WorkspaceError, match="outside"):
        picker.resolve_workspace(service, str(root))
    for i in range(5):
        (root / str(i)).mkdir()
    result = picker.browse(str(root), limit=2)
    assert len(result["items"]) == 2 and result["truncated"]


def test_picker_rejects_component_replaced_after_validation(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    child = root / "child"
    child.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    picker = DirectoryService((root,))
    original = os.open

    def swapped(path, flags, **kwargs):
        if path == "child":
            child.rmdir()
            child.symlink_to(outside, target_is_directory=True)
        return original(path, flags, **kwargs)

    monkeypatch.setattr(os, "open", swapped)
    with pytest.raises(WorkspaceError, match="changed"):
        picker.create(str(child), "must-not-exist")
    assert not (outside / "must-not-exist").exists()


def test_workspace_metadata_remove_reopen_relink_and_current_index(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    state = tmp_path / "data"
    store = WorkspaceIndexYamlStore(state)
    assert (
        store.update(
            lambda value: value.model_copy(
                update={
                    "workspaces": {
                        "ws_current": WorkspaceIndexEntry(
                            workspace_id="ws_current",
                            path=str(project),
                            display_name="Current",
                        )
                    }
                }
            ),
            expected_revision=0,
        ).status.value
        == "ok"
    )
    original = (state / "workspace-index.yaml").read_text()
    service = WorkspaceService(DataRoot(state), store)
    assert service.listing()["items"][0]["last_used_at"] is None
    assert (state / "workspace-index.yaml").read_text() == original
    service.update_entry("ws_current", expected_revision=1, display_name="Renamed", touch=True)
    assert store.load().value.schema_version == 2
    assert (state / "workspace-index.yaml.bak").read_text() == original
    with pytest.raises(WorkspaceError, match="changed"):
        service.update_entry("ws_current", expected_revision=1, removed=True)
    service.update_entry("ws_current", expected_revision=2, removed=True)
    assert service.listing()["items"] == []
    assert project.is_dir()
    assert service.confirm(service.resolve(project)).workspace_id == "ws_current"
    service.update_entry("ws_current", removed=False, touch=True)
    moved = tmp_path / "moved"
    project.rename(moved)
    assert not service.listing()["items"][0]["available"]
    service.relink("ws_current", moved, expected_revision=5)
    assert service.get("ws_current").path == str(moved)
    assert service.listing()["items"][0]["display_name"] == "Renamed"


def test_git_initialization_is_explicit_independent_action(tmp_path):
    picker = DirectoryService((tmp_path,))
    project = picker.create(str(tmp_path), "project")
    assert not (project / ".git").exists()
    picker.initialize_git(str(project))
    assert (project / ".git").is_dir()
    with pytest.raises(WorkspaceError, match="already exists"):
        picker.initialize_git(str(project))


def test_registration_revalidates_selection_scope_inside_index_transaction(tmp_path):
    root = tmp_path / "allowed"
    root.mkdir()
    project = root / "project"
    project.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    picker = DirectoryService((root,))
    service = WorkspaceService(
        DataRoot(tmp_path / "data"), WorkspaceIndexYamlStore(tmp_path / "data")
    )
    resolution = picker.resolve_workspace(service, str(project))
    project.rmdir()
    project.symlink_to(outside, target_is_directory=True)
    with pytest.raises(WorkspaceError, match="outside"):
        service.confirm(resolution, validate_path=picker.validate)
    assert service.listing()["items"] == []


def test_opened_does_not_swallow_caller_os_error(tmp_path):
    root = tmp_path / "allowed"
    root.mkdir()
    picker = DirectoryService((root,))
    with pytest.raises(PermissionError, match="caller failure"):
        with picker.opened(root):
            raise PermissionError("caller failure")


def test_preview_workspace_open_create_relink_and_boundaries(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / ".git").mkdir()

    root = tmp_path / "allowed"
    root.mkdir()
    ordinary = root / "ordinary"
    ordinary.mkdir()

    repo = root / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    repo_sub = repo / "src"
    repo_sub.mkdir()

    nested = repo / "nested"
    nested.mkdir()
    (nested / ".git").mkdir()
    nested_sub = nested / "pkg"
    nested_sub.mkdir()

    alias = root / "alias"
    alias.symlink_to(ordinary, target_is_directory=True)
    escape = root / "escape"
    escape.symlink_to(outside, target_is_directory=True)

    root_inside_outside_git = outside / "inside-root"
    root_inside_outside_git.mkdir()

    picker = DirectoryService((root, root_inside_outside_git))
    data_root = DataRoot(tmp_path / "data")
    store = WorkspaceIndexYamlStore(tmp_path / "data")
    service = WorkspaceService(data_root, store)

    # Open ordinary directory: read-only, no YAML write.
    p_ord = picker.preview_workspace(service, action="open", path=str(ordinary))
    assert p_ord["outcome"] == "create_new"
    assert p_ord["resolved_root"] == str(ordinary)
    assert p_ord["scope_widened"] is False
    assert p_ord["directory_token"]
    assert service.listing()["items"] == []
    assert not (tmp_path / "data" / "workspace-index.yaml").exists()

    # Open git subdir -> widens to repo root.
    p_sub = picker.preview_workspace(service, action="open", path=str(repo_sub))
    assert p_sub["resolved_root"] == str(repo)
    assert p_sub["scope_widened"] is True
    assert "scope_widened" in p_sub["confirmation_reasons"]

    # Open nested repo subdir -> stops at nested git root.
    p_nested = picker.preview_workspace(service, action="open", path=str(nested_sub))
    assert p_nested["resolved_root"] == str(nested)
    assert p_nested["scope_widened"] is True

    # Symlink alias inside roots resolves canonical_path and preserves input_path.
    p_alias = picker.preview_workspace(service, action="open", path=str(alias))
    assert p_alias["input_path"] == str(alias)
    assert p_alias["canonical_path"] == str(ordinary)
    assert p_alias["resolved_root"] == str(ordinary)

    # Escaping symlink fails closed.
    with pytest.raises(WorkspaceError, match="outside"):
        picker.preview_workspace(service, action="open", path=str(escape))

    # Subdir inside roots whose git_root is outside roots fails closed.
    with pytest.raises(WorkspaceError, match="outside"):
        picker.preview_workspace(service, action="open", path=str(root_inside_outside_git))

    # Create preview: ordinary parent predicts child; git parent predicts git root; existing returns already_exists.
    p_create_new = picker.preview_workspace(
        service, action="create", path=str(root), name="brand-new"
    )
    assert p_create_new["outcome"] == "create_new"
    assert p_create_new["predicted"] is True
    assert p_create_new["resolved_root"] == str(root / "brand-new")
    assert not (root / "brand-new").exists()

    p_create_git = picker.preview_workspace(
        service, action="create", path=str(repo_sub), name="new-mod"
    )
    assert p_create_git["outcome"] == "create_new"
    assert p_create_git["predicted"] is True
    assert p_create_git["scope_widened"] is True
    assert p_create_git["resolved_root"] == str(repo)

    p_create_exists = picker.preview_workspace(
        service, action="create", path=str(root), name="ordinary"
    )
    assert p_create_exists["outcome"] == "already_exists"

    p_create_bad = picker.preview_workspace(service, action="create", path=str(root), name="../bad")
    assert p_create_bad["outcome"] == "invalid_path"

    with pytest.raises(WorkspaceError, match="outside"):
        picker.preview_workspace(
            service, action="create", path=str(root_inside_outside_git), name="child"
        )

    # Relink preview: missing old_path outside roots is allowed; blocked_owned_by_other & missing_target work.
    missing_old = tmp_path / "missing-old"
    missing_old.mkdir()
    ws_old = service.confirm(service.resolve(missing_old))
    ws_other = service.confirm(service.resolve(ordinary))
    missing_old.rmdir()

    p_relink_ready = picker.preview_workspace(
        service, action="relink", path=str(nested_sub), workspace_id=ws_old.workspace_id
    )
    assert p_relink_ready["outcome"] == "relink_ready"
    assert p_relink_ready["resolved_root"] == str(nested)
    assert p_relink_ready["target_workspace"]["old_path"] == str(missing_old)
    assert p_relink_ready["target_workspace"]["available"] is False
    assert p_relink_ready["directory_token"]

    p_relink_owned = picker.preview_workspace(
        service, action="relink", path=str(ordinary), workspace_id=ws_old.workspace_id
    )
    assert p_relink_owned["outcome"] == "blocked_owned_by_other"
    assert p_relink_owned["owner_workspace"]["workspace_id"] == ws_other.workspace_id

    p_relink_missing = picker.preview_workspace(
        service, action="relink", path=str(ordinary), workspace_id="ws_nonexistent"
    )
    assert p_relink_missing["outcome"] == "missing_target"

    with pytest.raises(WorkspaceError, match="outside"):
        picker.preview_workspace(
            service,
            action="relink",
            path=str(root_inside_outside_git),
            workspace_id=ws_old.workspace_id,
        )


def test_create_verified_entity_fd_and_error_cases(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    parent = root / "parent"
    parent.mkdir()
    picker = DirectoryService((root,))

    with pytest.raises(WorkspaceError, match="single folder name") as exc_info:
        picker.create_verified(str(parent), "../bad")
    assert exc_info.value.code == "invalid"

    created, parent_entity, created_entity = picker.create_verified(str(parent), "proj")
    assert created == parent / "proj"
    assert created.is_dir()
    assert parent_entity.canonical_path == str(parent)
    assert created_entity.canonical_path == str(created)

    with pytest.raises(WorkspaceError, match="already exists") as exc_info:
        picker.create_verified(str(parent), "proj", expected_parent_entity=parent_entity)
    assert exc_info.value.code == "conflict"

    # Replace parent with a brand new directory at the same path -> entity mismatch -> STALE.
    import shutil

    shutil.rmtree(parent)
    parent.mkdir()
    with pytest.raises(WorkspaceError) as exc_info:
        picker.create_verified(str(parent), "proj2", expected_parent_entity=parent_entity)
    assert exc_info.value.code == "stale"
    assert exc_info.value.details == {"reason": "parent_directory_changed"}
    assert not (parent / "proj2").exists()

    # Non-FileExists OSError during mkdir surfaces as code="invalid", not swallowed.
    def deny_mkdir(*args, **kwargs):
        raise PermissionError("read-only")

    monkeypatch.setattr(os, "mkdir", deny_mkdir)
    with pytest.raises(WorkspaceError) as exc_info:
        picker.create_verified(str(parent), "proj3")
    assert exc_info.value.code == "invalid"

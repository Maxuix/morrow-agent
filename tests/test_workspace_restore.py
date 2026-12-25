"""Restore bytes, preserve later work, and reconcile durable intent without replay."""

import hashlib

import pytest

from morrow.adapters.local.restore import identity
from morrow.application.workspace_restore import WorkspaceRestoreService
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.workspace_changes import FileManifest, WorkspaceChange
from test_stage7_multi_agent_pipeline import WS, PipelineFixture


@pytest.fixture
def fx(tmp_path):
    value = PipelineFixture(tmp_path / "state")
    value.root = tmp_path / "project"
    value.root.mkdir()
    value.restore = WorkspaceRestoreService(
        value.journal, value.artifacts, value.root, WS, clock=value.clock.now
    )
    yield value
    value.close()


def record(fx, path="a.txt", before=b"user\r\n", after=b"agent\r\n", *, mode=0o755):
    def side(raw):
        if raw is None:
            return FileManifest()
        snap = fx.artifacts.publish_workspace_snapshot(
            raw, session_id="ses_root", task_run_id="task_root"
        )
        return FileManifest(
            exists=True,
            sha256=hashlib.sha256(raw).hexdigest(),
            byte_size=len(raw),
            mode=mode,
            snapshot_id=snap.artifact_id,
        )

    p = fx.root / path
    if after is not None:
        p.write_bytes(after)
        p.chmod(mode)
    row = WorkspaceChange(
        change_id=fx.ids.new_id("chg"),
        workspace_id=WS,
        root_identity=identity(fx.root),
        session_id="ses_root",
        task_run_id="task_root",
        mutation_key=fx.ids.new_id("key"),
        path=path,
        operation="create" if before is None else "replace",
        before=side(before),
        after=side(after),
        effect_state="applied",
        created_at=fx.clock.now(),
    )
    return fx.journal.workspace_changes.insert(row)


def preview(fx, rows, command="cmd_preview"):
    return fx.restore.preview(
        "ses_root",
        [r.change_id for r in rows],
        command_id=command,
        selectors={"task_run_id": "task_root"},
    )


def apply(fx, op, command="cmd_apply"):
    return fx.restore.apply(
        "ses_root", op.operation_id, preview_digest=op.preview_digest, command_id=command
    )


def test_preview_history_does_not_hide_completed_workspace_restore(fx):
    from types import SimpleNamespace

    from morrow.application.turns import SessionPersistence

    row = record(fx)
    completed = apply(fx, preview(fx, [row]))
    context = SimpleNamespace(journal=fx.journal, workspace_id=WS)
    before = SessionPersistence.workspace_restore_context(context)
    for i in range(7):
        preview(fx, [row], f"cmd_extra_{i}")
    after = SessionPersistence.workspace_restore_context(context)
    assert after == before and completed.operation_id in after
    assert all(
        op.state != "previewed" for op in fx.journal.workspace_changes.recent_restore_effects(WS)
    )


def test_large_listing_defers_checks_without_consuming_later_rows_budget(fx):
    large = record(fx, before=b"a" * (6 * 1024 * 1024), after=b"b" * (6 * 1024 * 1024))
    small = record(fx, path="b.txt")
    items = fx.restore.listing("ses_root", selectors={"task_run_id": "task_root"})["items"]
    assert [item["restore_support"] for item in items] == ["deferred", "ready"]
    assert items[0]["change_id"] == large.change_id and items[1]["change_id"] == small.change_id
    op = preview(fx, [large])
    assert op.items[0].state == "pending" and op.items[0].reason is None
    assert apply(fx, op).state == "completed"


@pytest.mark.parametrize(
    "before,after",
    [
        (b"\xef\xbb\xbfuser\r\n", b"\xef\xbb\xbfagent\r\n"),
        (b"", b"new"),
        (b"old", b""),
        (None, b""),
    ],
)
def test_restore_and_redo_roundtrip(fx, before, after):
    row = record(fx, before=before, after=after)
    op = apply(fx, preview(fx, [row]))
    assert op.state == "completed"
    path = fx.root / "a.txt"
    assert path.read_bytes() == before if before is not None else not path.exists()
    assert (fx.root / op.items[0].capture_name).read_bytes() == after
    assert apply(fx, op) == op
    compensation = fx.journal.workspace_changes.get(WS, op.items[0].change_id)
    redo = apply(fx, preview(fx, [compensation], "cmd_redo_preview"), "cmd_redo")
    assert redo.state == "completed"
    assert path.read_bytes() == after
    assert path.stat().st_mode & 0o777 == 0o755


def test_current_user_content_and_chmod_invalidate_preview(fx):
    row = record(fx)
    op = preview(fx, [row])
    path = fx.root / "a.txt"
    path.write_bytes(b"external")
    with pytest.raises(ApplicationError):
        apply(fx, op)
    assert path.read_bytes() == b"external"
    path.write_bytes(b"agent\r\n")
    path.chmod(0o600)
    with pytest.raises(ApplicationError):
        apply(fx, op)
    assert path.stat().st_mode & 0o777 == 0o600


def test_contiguous_chain_and_gap(fx):
    a = record(fx, before=b"A", after=b"B")
    b = record(fx, before=b"B", after=b"C")
    op = apply(fx, preview(fx, [a, b]))
    assert op.state == "completed"
    assert (fx.root / "a.txt").read_bytes() == b"A"
    a = record(fx, before=b"A", after=b"B")
    b = record(fx, before=b"USER", after=b"C")
    op = preview(fx, [a, b], "cmd_gap")
    assert op.items[0].state == "conflict"
    assert apply(fx, op, "cmd_gap_apply").state == "blocked"
    assert (fx.root / "a.txt").read_bytes() == b"C"


def test_expired_preview_and_command_mismatch(fx):
    row = record(fx)
    op = preview(fx, [row])
    fx.clock.advance(301)
    with pytest.raises(ApplicationError):
        apply(fx, op)
    with pytest.raises(ApplicationError):
        fx.restore.preview("ses_root", ["chg_other"], command_id="cmd_preview")


def test_partial_failure_stops_remaining_files(fx, monkeypatch):
    rows = [record(fx, path=f"{i}.txt") for i in range(5)]
    op = preview(fx, rows)
    publish = fx.restore.publisher.publish

    def faulty(root, path, **kw):
        if path == "2.txt":
            raise OSError("injected")
        return publish(root, path, **kw)

    monkeypatch.setattr(fx.restore.publisher, "publish", faulty)
    op = apply(fx, op)
    assert op.state == "partially_applied"
    assert [i.state for i in op.items] == [
        "applied",
        "applied",
        "conflict",
        "not_executed",
        "not_executed",
    ]
    assert (fx.root / "2.txt").read_bytes() == b"agent\r\n"


def test_crash_after_publication_reconciles_without_second_write(fx, monkeypatch):
    row = record(fx)
    op = preview(fx, [row])
    save = fx.restore.records.save

    def crash(row):
        if row.origin == "restore":
            raise RuntimeError("injected crash")
        return save(row)

    monkeypatch.setattr(fx.restore.records, "save", crash)
    with pytest.raises(RuntimeError):
        apply(fx, op)
    assert (fx.root / "a.txt").read_bytes() == b"user\r\n"
    monkeypatch.setattr(fx.restore.records, "save", save)
    monkeypatch.setattr(
        fx.restore.publisher, "publish", lambda *a, **k: pytest.fail("must not replay")
    )
    result = apply(fx, op)
    assert result.state == "completed"
    assert result.items[0].state == "target_reached"


def test_scope_and_review_version_and_pagination(fx):
    a = record(fx)
    record(fx, path="b.txt")
    with pytest.raises(ApplicationError):
        fx.restore.detail("ses_other", a.change_id)
    page = fx.restore.listing("ses_root", selectors={"task_run_id": "task_root"}, limit=1)
    assert page["next_cursor"]
    fx.restore.review(
        "ses_root",
        [a.change_id],
        {a.change_id: a.row_version},
        selectors={"task_run_id": "task_root"},
    )
    with pytest.raises(ApplicationError):
        fx.restore.listing(
            "ses_root", selectors={"task_run_id": "task_root"}, limit=1, cursor=page["next_cursor"]
        )
    with pytest.raises(ApplicationError):
        fx.restore.review("ses_root", [a.change_id], {a.change_id: 1})


def test_target_already_present_does_not_invent_compensation(fx):
    row = record(fx)
    (fx.root / "a.txt").write_bytes(b"user\r\n")
    op = preview(fx, [row])
    assert op.items[0].state == "target_reached"
    result = apply(fx, op)
    assert result.state == "completed"
    assert result.items[0].change_id is None


def test_new_record_after_preview_invalidates_it(fx):
    row = record(fx)
    op = preview(fx, [row])
    record(fx, before=b"agent\r\n", after=b"other")
    (fx.root / "a.txt").write_bytes(b"agent\r\n")
    with pytest.raises(ApplicationError):
        apply(fx, op)
    assert (fx.root / "a.txt").read_bytes() == b"agent\r\n"


def test_independent_restore_switch_keeps_history_readable(fx, monkeypatch):
    row = record(fx)
    monkeypatch.setenv("MORROW_RESTORE_CHANGES", "0")
    listing = fx.restore.listing("ses_root", selectors={"task_run_id": "task_root"})
    assert listing["items"][0]["restore_reason"] == "restore_disabled"
    assert fx.restore.detail("ses_root", row.change_id)["diff"]
    with pytest.raises(ApplicationError):
        preview(fx, [row])


def test_snapshot_corruption_refuses_restore(fx):
    row = record(fx)
    metadata = fx.artifacts.get(row.before.snapshot_id)
    path = fx.artifacts.filesystem.layout.artifacts_dir / (metadata.artifact_id + ".artifact")
    path.write_bytes(b"corrupt")
    with pytest.raises(ApplicationError):
        preview(fx, [row])
    assert (fx.root / "a.txt").read_bytes() == b"agent\r\n"


def test_git_staged_and_user_unstaged_bytes_survive_restore(fx):
    import os
    import subprocess

    def git(*args):
        return subprocess.run(
            ["git", *args],
            cwd=fx.root,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
            check=True,
            capture_output=True,
        ).stdout

    git("init", "-q")
    target = fx.root / "a.txt"
    target.write_bytes(b"staged")
    git("add", "a.txt")
    index_before = (fx.root / ".git/index").read_bytes()
    row = record(fx, before=b"staged plus user unstaged", after=b"agent changes")
    assert apply(fx, preview(fx, [row])).state == "completed"
    assert target.read_bytes() == b"staged plus user unstaged"
    assert (fx.root / ".git/index").read_bytes() == index_before
    assert git("show", ":a.txt") == b"staged"


def test_same_bytes_on_new_inode_invalidates_preview(fx):
    row = record(fx)
    op = preview(fx, [row])
    replacement = fx.root / "replacement"
    replacement.write_bytes(b"agent\r\n")
    replacement.chmod(0o755)
    replacement.replace(fx.root / "a.txt")
    with pytest.raises(ApplicationError):
        apply(fx, op)
    assert (fx.root / "a.txt").read_bytes() == b"agent\r\n"


def test_expired_snapshot_can_be_pinned_and_prepared_change_reconciled(fx):
    row = record(fx)
    fx.clock.advance(31 * 86400)
    with pytest.raises(ApplicationError):
        preview(fx, [row])
    fx.restore.pin("ses_root", [row.change_id])
    assert preview(fx, [row]).items[0].state == "pending"
    latest = fx.journal.workspace_changes.get(WS, row.change_id)
    fx.journal.workspace_changes.save(latest.model_copy(update={"effect_state": "prepared"}))
    result = fx.restore.reconcile_changes("ses_root", [row.change_id])
    assert result[0].effect_state == "applied"
    assert not any(r.origin == "restore" for r in fx.journal.workspace_changes.list(WS))


def test_review_of_prepared_record_cannot_race_capture_settlement(fx):
    row = record(fx)
    row = fx.journal.workspace_changes.save(row.model_copy(update={"effect_state": "prepared"}))
    with pytest.raises(ApplicationError):
        fx.restore.review("ses_root", [row.change_id], {row.change_id: row.row_version})
    assert fx.journal.workspace_changes.get(WS, row.change_id).row_version == row.row_version


def test_metadata_only_change_cannot_claim_pinned_snapshot(fx):
    row = record(fx)
    row = fx.journal.workspace_changes.save(
        row.model_copy(update={"coverage": "metadata_only", "omission_reason": "sensitive_content"})
    )
    with pytest.raises(ApplicationError):
        fx.restore.pin("ses_root", [row.change_id])


def hunk_preview(fx, row, indexes=(0,), *, command="cmd_hunk"):
    view = fx.restore.detail("ses_root", row.change_id, selectors={"task_run_id": "task_root"})
    ids = tuple(view["hunks"][i]["hunk_id"] for i in indexes)
    return fx.restore.preview(
        "ses_root",
        [row.change_id],
        command_id=command,
        selectors={"task_run_id": "task_root"},
        hunk_ids=ids,
    )


def bind_after_identity(fx, row):
    actual = fx.restore.reader.current(row.path)
    return fx.restore.records.save(
        row.model_copy(
            update={"after": row.after.model_copy(update={"file_identity": actual.file_identity})}
        )
    )


@pytest.mark.parametrize("drift", [False, True])
def test_select_hunk_and_preserve_other_changes_byte_for_byte(fx, drift):
    before = b"\xef\xbb\xbfhead\r\nleft\r\nold\r\nright\r\nspace\r\nold final"
    after = before.replace(b"old", b"new")
    row = bind_after_identity(fx, record(fx, before=before, after=after))
    path = fx.root / row.path
    current = b"\xef\xbb\xbfinserted\r\n" + after[3:] if drift else after
    path.write_bytes(current)
    op = hunk_preview(fx, row)
    item = op.items[0]
    assert item.state == "pending"
    assert item.expected.snapshot_id is item.desired.snapshot_id is None
    assert path.read_bytes() == current
    diff = fx.restore.operation_view(op)["items"][0]["preview_diff"]
    assert "-new" in diff and "+old" in diff
    result = apply(fx, op)
    assert result.state == "completed"
    assert path.read_bytes() == current.replace(b"new\r\n", b"old\r\n")
    assert path.stat().st_mode & 0o777 == 0o755
    assert apply(fx, op) == result
    compensation = fx.restore.records.get(WS, result.items[0].change_id)
    assert fx.restore.bytes(compensation.before) == current
    assert apply(fx, preview(fx, [compensation], "cmd_redo"), "cmd_redo_apply").state == "completed"
    assert path.read_bytes() == current


@pytest.mark.parametrize(
    "before,after,current",
    [
        (b"head\nold\ntail\nend", b"head\nnew\ntail\nend", b"head\nuser\ntail\nend"),
        (b"same\nold\nsame\nend", b"same\nnew\nsame\nend", b"same\nnew\nsame\nmore"),
        (b"head\nold\ntail\nend", b"head\ntail\nend", b"head\nuser\ntail\nend"),
    ],
)
def test_hunks_reject_overlap_and_ambiguous_anchors(fx, before, after, current):
    row = bind_after_identity(fx, record(fx, before=before, after=after))
    path = fx.root / row.path
    path.write_bytes(current)
    op = hunk_preview(fx, row)
    assert op.items[0].state == "conflict"
    assert apply(fx, op).state == "blocked"
    assert path.read_bytes() == current


def test_hunk_preview_invalidated_by_drift_or_disabled_merge(fx, monkeypatch):
    row = bind_after_identity(fx, record(fx, before=b"a\nold\nb\nc", after=b"a\nnew\nb\nc"))
    path = fx.root / row.path
    op = hunk_preview(fx, row)
    path.write_bytes(b"extra\na\nnew\nb\nc")
    assert fx.restore.operation_view(op)["items"][0]["preview_unavailable"]
    with pytest.raises(ApplicationError):
        apply(fx, op)
    monkeypatch.setenv("MORROW_RESTORE_MERGE", "0")
    blocked = hunk_preview(fx, row, command="cmd_disabled")
    assert blocked.items[0].state == "conflict"
    assert path.read_bytes() == b"extra\na\nnew\nb\nc"


def test_hunk_ids_bind_revision_and_multiple_selected_hunks(fx):
    before = b"start\nold\nseparator\nold final"
    after = b"start\nnew\nseparator\nnew final"
    first = bind_after_identity(fx, record(fx, before=before, after=after))
    op = hunk_preview(fx, first, (0, 1))
    assert apply(fx, op).state == "completed"
    assert (fx.root / first.path).read_bytes() == before
    second = bind_after_identity(fx, record(fx, before=before, after=after))
    bad = fx.restore.preview(
        "ses_root",
        [second.change_id],
        command_id="cmd_wrong",
        selectors={"task_run_id": "task_root"},
        hunk_ids=op.items[0].hunk_ids,
    )
    assert bad.items[0].state == "conflict"


def structural_record(fx, kind):
    row = record(fx, before=b"\xef\xbb\xbforiginal\r\nno final newline", after=None)
    destination = {"delete": None, "move": "sub/new.txt", "rename": "new.txt"}[kind]
    after = row.after
    if destination:
        path = fx.root / destination
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(fx.restore.bytes(row.before))
        path.chmod(row.before.mode)
        actual = fx.restore.reader.current(destination)
        after = row.before.model_copy(update={"file_identity": actual.file_identity})
    return fx.restore.records.save(
        row.model_copy(
            update={
                "operation": kind,
                "destination_path": destination,
                "source_parent_identity": identity(fx.root),
                "destination_parent_identity": identity(path.parent) if destination else None,
                "after": after,
            }
        )
    )


@pytest.mark.parametrize("kind", ["delete", "move", "rename"])
def test_structural_restore_and_redo(fx, kind):
    row = structural_record(fx, kind)
    op = preview(fx, [row])
    assert op.items[0].state == "pending"
    result = apply(fx, op)
    original = fx.root / row.path
    assert result.state == "completed"
    assert original.read_bytes() == fx.restore.bytes(row.before)
    assert original.stat().st_mode & 0o777 == 0o755
    if row.destination_path:
        assert not (fx.root / row.destination_path).exists()
        assert (fx.root / row.destination_path).with_name(result.items[0].capture_name).exists()
    compensation = fx.restore.records.get(WS, result.items[0].change_id)
    redo = preview(fx, [compensation], "cmd_redo_preview")
    assert apply(fx, redo, "cmd_redo").state == "completed"
    assert not original.exists()
    if row.destination_path:
        assert (fx.root / row.destination_path).read_bytes() == fx.restore.bytes(row.before)


@pytest.mark.parametrize("kind", ["delete", "move", "rename"])
def test_structural_target_claim_between_preview_and_apply(fx, kind):
    row = structural_record(fx, kind)
    op = preview(fx, [row])
    # Even a byte-identical occupant must be preserved.
    original = fx.root / row.path
    original.write_bytes(fx.restore.bytes(row.before))
    original.chmod(row.before.mode)
    with pytest.raises(ApplicationError):
        apply(fx, op)
    assert original.exists()
    assert preview(fx, [row], "cmd_occupied").items[0].state == "conflict"
    if row.destination_path:
        assert (fx.root / row.destination_path).exists()


@pytest.mark.parametrize("kind", ["delete", "move"])
def test_structural_occupied_during_publish_requires_evidence(fx, monkeypatch, kind):
    row = structural_record(fx, kind)
    op = preview(fx, [row])
    rename = fx.restore.publisher._rename_no_replace
    original = fx.root / row.path

    def race(src, source, dst, destination):
        if destination == original.name:
            original.write_bytes(fx.restore.bytes(row.before))
            original.chmod(row.before.mode)
        return rename(src, source, dst, destination)

    monkeypatch.setattr(fx.restore.publisher, "_rename_no_replace", race)
    result = apply(fx, op)
    assert result.state == "needs_reconciliation"
    item = result.items[0]
    assert original.stat().st_ino != item.published_identity[1]
    assert original.with_name(item.temporary_name).read_bytes() == original.read_bytes()
    if row.destination_path:
        capture = (fx.root / row.destination_path).with_name(item.capture_name)
        assert capture.read_bytes() == original.read_bytes()
    retry = apply(fx, op)
    assert retry.state == "needs_reconciliation"
    assert fx.restore.records.get(WS, item.change_id).effect_state == "outcome_unknown"


@pytest.mark.parametrize("kind", ["delete", "move"])
def test_structural_reconciliation_after_publication(fx, monkeypatch, kind):
    row = structural_record(fx, kind)
    op = preview(fx, [row])
    save = fx.restore.records.save

    def crash(row):
        if row.origin == "restore":
            raise RuntimeError("injected")
        return save(row)

    monkeypatch.setattr(fx.restore.records, "save", crash)
    with pytest.raises(RuntimeError, match="injected"):
        apply(fx, op)
    monkeypatch.setattr(fx.restore.records, "save", save)
    monkeypatch.setattr(fx.restore.publisher, "publish", lambda *a, **k: pytest.fail("replay"))
    result = apply(fx, op)
    assert result.state == "completed"
    assert result.items[0].state == "target_reached"
    assert (fx.root / row.path).read_bytes() == fx.restore.bytes(row.before)


def test_move_restore_rejects_later_destination_change_or_feature_disable(fx, monkeypatch):
    row = structural_record(fx, "move")
    op = preview(fx, [row])
    monkeypatch.setenv("MORROW_RESTORE_MOVE", "0")
    with pytest.raises(ApplicationError):
        apply(fx, op)
    monkeypatch.delenv("MORROW_RESTORE_MOVE")
    # The destination is also indexed as a touched path, even for another move.
    later = record(fx, path="other.txt", before=b"old", after=b"new")
    fx.restore.records.save(later.model_copy(update={"destination_path": row.destination_path}))
    with pytest.raises(ApplicationError):
        apply(fx, op)
    assert (fx.root / row.destination_path).exists()


def test_hunk_preserves_later_controlled_edit_and_can_undo_another_hunk(fx):
    before = b"start\nold\nleft\nuser zone\nright\nold final"
    after = b"start\nnew\nleft\nuser zone\nright\nnew final"
    row = bind_after_identity(fx, record(fx, before=before, after=after))
    current = after.replace(b"user zone", b"later zone")
    later = record(fx, before=after, after=current)
    later = bind_after_identity(fx, later)
    fx.restore.records.save(
        later.model_copy(
            update={
                "before": later.before.model_copy(update={"file_identity": row.after.file_identity})
            }
        )
    )
    assert apply(fx, hunk_preview(fx, row)).state == "completed"
    second = hunk_preview(fx, row, (1,), command="cmd_second")
    assert apply(fx, second, "cmd_second_apply").state == "completed"
    assert (fx.root / row.path).read_bytes() == before.replace(b"user zone", b"later zone")


def test_move_refuses_replaced_destination_parent(fx):
    row = structural_record(fx, "move")
    op = preview(fx, [row])
    (fx.root / "sub").rename(fx.root / "old-sub")
    (fx.root / "sub").mkdir()
    (fx.root / row.destination_path).write_bytes(b"external")
    with pytest.raises(ApplicationError):
        apply(fx, op)
    assert (fx.root / row.destination_path).read_bytes() == b"external"
    assert (fx.root / "old-sub/new.txt").read_bytes() == fx.restore.bytes(row.before)
    assert not (fx.root / row.path).exists()


def test_move_staging_record_failure_retains_both_materials(fx, monkeypatch):
    row = structural_record(fx, "move")
    op = preview(fx, [row])
    put_operation = fx.restore.records.put_operation

    def fail_staging(operation, **kwargs):
        if operation.items[0].published_identity:
            raise ApplicationError(
                ApplicationErrorCode.UNAVAILABLE, "injected staging journal failure"
            )
        return put_operation(operation, **kwargs)

    monkeypatch.setattr(fx.restore.records, "put_operation", fail_staging)
    result = apply(fx, op)
    assert result.state == "needs_reconciliation"
    item = result.items[0]
    assert not (fx.root / row.path).exists()
    assert not (fx.root / row.destination_path).exists()
    assert (fx.root / item.path).with_name(item.capture_name).read_bytes() == fx.restore.bytes(
        row.before
    )
    assert (fx.root / item.destination_path).with_name(item.temporary_name).exists()


def test_snapshot_pressure_retires_expired_bytes_but_preserves_history_and_pins(fx, monkeypatch):
    from morrow.core import workspace_changes as contract
    from morrow.core.artifacts import ArtifactError, ArtifactState

    monkeypatch.setattr(contract, "WORKSPACE_SNAPSHOT_BYTES", 48)
    old = record(fx, before=b"a" * 16, after=b"b" * 16)
    fx.artifacts.pin(old.before.snapshot_id)
    fx.clock.advance(31 * 24 * 60 * 60)
    fresh = fx.artifacts.publish_workspace_snapshot(
        b"c" * 17, session_id="ses_root", task_run_id="task_root"
    )
    retired = fx.artifacts.get(old.after.snapshot_id)
    assert retired.state is ArtifactState.EXPIRED
    assert retired.sha256 == old.after.sha256 and retired.byte_size == old.after.byte_size
    assert fx.journal.workspace_changes.get(WS, old.change_id) == old
    assert fx.journal.list_artifact_references(WS, retired.artifact_id)
    assert not fx.artifacts.filesystem.existing_final_path(retired.artifact_id).exists()
    assert fx.artifacts.read_workspace_snapshot(old.before.snapshot_id) == b"a" * 16
    assert fx.artifacts.read_workspace_snapshot(fresh.artifact_id) == b"c" * 17
    assert fx.journal.workspace_snapshot_bytes(WS) == 33
    assert fx.journal.artifact_bytes_for_task(WS, "task_root") == 33
    with pytest.raises(ArtifactError, match="expired"):
        fx.artifacts.pin(retired.artifact_id)


def test_snapshot_retirement_waits_for_transaction_commit_and_preserves_live_restore(fx):
    from morrow.core.artifacts import ArtifactState

    row = record(fx)
    fx.clock.advance(30 * 24 * 60 * 60 - 60)
    op = preview(fx, [row])
    assert (op.expires_at - op.created_at).total_seconds() == 60
    op = fx.journal.workspace_changes.put_operation(op.model_copy(update={"state": "prepared"}))
    fx.clock.advance(120)
    assert fx.artifacts.expire_workspace_snapshots() == ()  # durable recovery intent
    fx.journal.workspace_changes.put_operation(op.model_copy(update={"state": "blocked"}))

    def fail(txn):
        assert txn is fx.journal
        assert fx.artifacts.expire_workspace_snapshots()
        assert fx.artifacts.filesystem.existing_final_path(row.before.snapshot_id).exists()
        raise RuntimeError("rollback retirement")

    with pytest.raises(RuntimeError, match="rollback"):
        fx.journal.transact(fail)
    assert fx.artifacts.get(row.before.snapshot_id).state is ArtifactState.AVAILABLE
    assert fx.artifacts.read_workspace_snapshot(row.before.snapshot_id)
    assert set(fx.artifacts.expire_workspace_snapshots()) == {
        row.before.snapshot_id,
        row.after.snapshot_id,
    }
    assert not fx.artifacts.filesystem.existing_final_path(row.before.snapshot_id).exists()


def test_snapshot_retirement_preserves_non_change_references_and_unsafe_files(fx):
    from morrow.core.domain import ArtifactReference

    row = record(fx)
    fx.journal.transact(
        lambda txn: txn._replace_artifact_references(
            WS,
            owner_kind="context_checkpoint",
            owner_id="chk_protected",
            references=(ArtifactReference(artifact_id=row.before.snapshot_id, role="source"),),
            created_at=fx.clock.now(),
        )
    )
    original = fx.artifacts.filesystem.existing_final_path(row.after.snapshot_id)
    retained = original.with_name("retained-copy")
    original.rename(retained)
    original.symlink_to(retained)
    fx.clock.advance(31 * 24 * 60 * 60)
    retired = fx.artifacts.expire_workspace_snapshots()
    assert row.before.snapshot_id not in retired
    assert fx.artifacts.read_workspace_snapshot(row.before.snapshot_id)
    assert original.is_symlink() and retained.read_bytes() == b"agent\r\n"


def test_backup_preserves_expired_snapshot_metadata_without_claiming_bytes(fx):
    from morrow.application.backup import OperationalBackupService
    from morrow.core.backup import BackupManifest

    row = record(fx)
    fx.clock.advance(31 * 24 * 60 * 60)
    assert fx.artifacts.expire_workspace_snapshots()
    backup = OperationalBackupService(fx.store, journal=fx.journal)
    report = backup.create("expired-snapshots")
    bundle = fx.store.layout.backups_dir / report.bundle_name
    saved = BackupManifest.model_validate_json((bundle / "manifest.json").read_bytes())
    assert backup.verify(bundle).ok
    assert {entry.artifact_id for entry in saved.artifacts} == {
        row.before.snapshot_id,
        row.after.snapshot_id,
    }
    assert all(
        entry.state == "expired" and not entry.copied and not entry.verified
        for entry in saved.artifacts
    )
    assert all(not (bundle / entry.path).exists() for entry in saved.artifacts)


def test_snapshot_pair_uses_one_aggregate_without_hydrating_artifact_history(fx, monkeypatch):
    original = fx.journal.workspace_snapshot_bytes
    reads = []

    def aggregate(workspace_id):
        reads.append(workspace_id)
        return original(workspace_id)

    def no_history_scan(*args, **kwargs):
        raise AssertionError("snapshot publication hydrated full Artifact history")

    monkeypatch.setattr(fx.journal, "workspace_snapshot_bytes", aggregate)
    monkeypatch.setattr(fx.journal, "list_artifacts", no_history_scan)
    snapshots = fx.artifacts.publish_workspace_snapshots(
        (b"before", b"after"), session_id="ses_root", task_run_id="task_root"
    )
    assert len(snapshots) == 2 and reads == [WS]
    assert [fx.artifacts.read_workspace_snapshot(item.artifact_id) for item in snapshots] == [
        b"before",
        b"after",
    ]


@pytest.mark.parametrize("effect_state", ["prepared", "outcome_unknown"])
def test_pressure_preserves_unresolved_changes_until_reconciled(fx, monkeypatch, effect_state):
    from morrow.core import workspace_changes as contract

    unresolved = record(fx)
    unresolved = fx.journal.workspace_changes.save(
        unresolved.model_copy(update={"effect_state": effect_state})
    )
    settled = record(fx, path="settled.txt")
    fx.clock.advance(31 * 86400)
    monkeypatch.setattr(contract, "WORKSPACE_SNAPSHOT_BYTES", 32)
    fx.artifacts.publish_workspace_snapshot(
        b"new data", session_id="ses_root", task_run_id="task_root"
    )
    assert fx.artifacts.get(settled.before.snapshot_id).state.value == "expired"
    assert fx.artifacts.get(unresolved.before.snapshot_id).state.value == "available"
    (result,) = fx.restore.reconcile_changes("ses_root", [unresolved.change_id])
    assert result.effect_state == "applied"
    fx.artifacts.expire_workspace_snapshots()
    assert all(
        fx.artifacts.get(value.snapshot_id).state.value == "expired"
        for value in (unresolved.before, unresolved.after)
    )


@pytest.mark.parametrize("hunks", [False, True])
def test_preview_deadline_is_bounded_by_all_snapshot_expirations(fx, hunks):
    row = record(fx)
    fx.clock.advance(30 * 86400 - 60)
    op = hunk_preview(fx, row) if hunks else preview(fx, [row])
    assert (op.expires_at - op.created_at).total_seconds() == 60
    assert not fx.artifacts.expire_workspace_snapshots()
    fx.clock.advance(61)
    assert set(fx.artifacts.expire_workspace_snapshots()) == {
        row.before.snapshot_id,
        row.after.snapshot_id,
    }
    with pytest.raises(ApplicationError, match="preview_expired"):
        apply(fx, op)
    with pytest.raises(ApplicationError, match="原文已释放"):
        fx.restore.pin("ses_root", [row.change_id])


@pytest.mark.parametrize("failure", ["quota", "second_publish", "persist"])
def test_hunk_prepare_failure_leaves_no_artifacts_or_intent(fx, monkeypatch, failure):
    from morrow.core import workspace_changes as contract
    from morrow.core.artifacts import ArtifactBudgetError

    row = record(fx, before=b"user\n", after=b"agent\n")
    op = hunk_preview(fx, row)
    originals = set(fx.artifacts.filesystem.artifacts_dir.glob("*.artifact"))
    publish = fx.artifacts.filesystem.publish

    def fail_second_capture(metadata, content, **kwargs):
        if content == b"user\n":
            raise ArtifactBudgetError()
        return publish(metadata, content, **kwargs)

    with monkeypatch.context() as patch:
        if failure == "quota":
            patch.setattr(contract, "WORKSPACE_SNAPSHOT_BYTES", 17)
        elif failure == "second_publish":
            patch.setattr(fx.artifacts.filesystem, "publish", fail_second_capture)
        else:

            def fail_persist(*args, **kwargs):
                raise ApplicationError(ApplicationErrorCode.UNAVAILABLE, "injected persist failure")

            patch.setattr(fx.journal.workspace_changes, "put_operation", fail_persist)
        with pytest.raises(ApplicationError):
            apply(fx, op)
    assert fx.journal.workspace_snapshot_bytes(WS) == 11
    assert set(fx.artifacts.filesystem.artifacts_dir.glob("*.artifact")) == originals
    assert fx.restore.get_operation("ses_root", op.operation_id).state == "previewed"
    assert (fx.root / row.path).read_bytes() == b"agent\n"
    assert apply(fx, op).state == "completed"


def test_retired_snapshot_cleanup_retries_quarantined_originals(fx, monkeypatch, caplog):
    from morrow.application.cleanup_fs import TrustedArtifactLayout

    record(fx)
    fx.clock.advance(31 * 86400)
    with monkeypatch.context() as patch:
        patch.setattr(TrustedArtifactLayout, "discard_retired_payload", lambda *_: False)
        assert len(fx.artifacts.expire_workspace_snapshots()) == 2
    folder = fx.artifacts.filesystem.artifacts_dir
    assert len(list(folder.glob(".morrow-cleanup-*/payload"))) == 2
    assert "Snapshot payload cleanup pending" in caplog.text
    fx.artifacts.expire_workspace_snapshots()
    assert not list(folder.glob(".morrow-cleanup-*/payload"))


def test_history_diff_preserves_line_boundaries_and_reports_bom(fx):
    row = record(fx, before=b"old", after=b"new")
    result = fx.restore.detail("ses_root", row.change_id)
    assert result["diff"].splitlines()[-4:] == [
        "-old",
        r"\ No newline at end of file",
        "+new",
        r"\ No newline at end of file",
    ]
    row = record(fx, path="bom.txt", before=b"old", after=b"\xef\xbb\xbfold")
    result = fx.restore.detail("ses_root", row.change_id)
    assert result["text_before"] == {"utf8_bom": False, "ends_with_newline": False}
    assert result["text_after"] == {"utf8_bom": True, "ends_with_newline": False}


def test_write_line_statistics_bound_work_for_repeated_and_unrelated_text():
    from morrow.application.workspace_changes import change_line_counts

    repeated = b"same\n" * 8_000
    assert change_line_counts(repeated + b"old\n", repeated + b"new\n") == (1, 1)
    assert change_line_counts(b"old\n" * 8_000, b"new\n" * 8_000) == (None, None)

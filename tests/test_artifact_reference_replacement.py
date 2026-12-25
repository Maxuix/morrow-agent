"""Compare owner writes against the workspace-wide replacement used before B2."""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import ExitStack

import pytest

from morrow.application.doctor import OperationalDoctor
from morrow.application.workspace_restore import WorkspaceRestoreService
from morrow.core.domain import (
    AgentRunSnapshot,
    ArtifactReference,
    DurableAgentRun,
    DurableTurn,
    TaskOutcome,
    TaskOutcomeTrigger,
    TaskRunStatus,
    canonical_json_bytes,
)
from morrow.core.execution import (
    DurableToolExecution,
    EffectClass,
    PreparedIntent,
    ToolExecutionDisposition,
    ToolExecutionState,
    transition_execution,
)
from morrow.core.models import ModelRef, Profile, ProtocolModel
from morrow.core.store import StorageError, StorageErrorCode
from morrow.core.workspace_changes import FileManifest
from test_stage7_multi_agent_pipeline import WS, PipelineFixture
from test_workspace_restore import apply, preview, record


def _legacy_replace(journal):
    """The original scan, including its full-record deduplication and order."""

    def replace(workspace_id, *, owner_kind, owner_id, references, created_at, **_):
        backend = journal._backend
        grouped = {}
        for ref in references:
            row = backend.read_one(
                "SELECT workspace_id FROM artifacts WHERE artifact_id=?", (ref.artifact_id,)
            )
            if row is None:
                raise StorageError(StorageErrorCode.NOT_FOUND, "referenced Artifact is missing")
            if row[0] != workspace_id:
                raise StorageError(
                    StorageErrorCode.IDENTITY_MISMATCH,
                    "referenced Artifact is outside the workspace",
                )
            grouped.setdefault(ref.artifact_id, []).append(
                dict(
                    owner_kind=owner_kind,
                    owner_id=owner_id,
                    role=ref.role,
                    created_at_unix=int(created_at.timestamp()),
                )
            )
        for identity, raw in backend.read_all(
            "SELECT artifact_id,references_json FROM artifacts WHERE workspace_id=?",
            (workspace_id,),
        ):
            try:
                current = json.loads(raw) if raw else []
            except ValueError as exc:
                raise StorageError(
                    StorageErrorCode.NEEDS_REPAIR, "artifact references is corrupt"
                ) from exc
            if not isinstance(current, list):
                raise StorageError(
                    StorageErrorCode.NEEDS_REPAIR, "artifact references is not a list"
                )
            unique = []
            for item in current:
                if (
                    isinstance(item, dict)
                    and item.get("owner_kind") == owner_kind
                    and item.get("owner_id") == owner_id
                ):
                    continue
                if item not in unique:
                    unique.append(item)
            for item in grouped.get(identity, ()):
                if item not in unique:
                    unique.append(item)
            backend.executor().execute(
                "UPDATE artifacts SET references_json=? WHERE workspace_id=? AND artifact_id=?",
                (canonical_json_bytes(unique).decode(), workspace_id, identity),
            )

    return replace


def _fixture(stack, root):
    fx = PipelineFixture(root)
    stack.callback(fx.close)
    fx.root = root / "project"
    fx.root.mkdir()
    fx.restore = WorkspaceRestoreService(fx.journal, fx.artifacts, fx.root, WS, clock=fx.clock.now)
    return fx


def _seed_tool_run(fx):
    now = fx.clock.now()
    fx.journal.create_turn(
        WS,
        DurableTurn(
            turn_id="turn_1",
            session_id="ses_root",
            task_run_id="task_root",
            client_message_id="msg_1",
            created_at=now,
        ),
    )
    digest = "0" * 64
    fx.journal.create_agent_run(
        WS,
        DurableAgentRun(
            agent_run_id="arun_1",
            turn_id="turn_1",
            session_id="ses_root",
            created_at=now,
            snapshot=AgentRunSnapshot(
                profile=Profile(name="demo"),
                model=ModelRef(provider_id="p", model_id="m"),
                provider_id="p",
                run_policy_digest=digest,
                tool_schema_digest=digest,
                permission_profile_digest=digest,
                runtime_instance_id="host-1",
            ),
        ),
    )


def _execution(fx, ordinal, refs=()):
    digest = "0" * 64
    intent = PreparedIntent(
        tool_name="read_file",
        call_id=f"call_{ordinal}",
        ordinal=ordinal,
        arguments_digest=digest,
        schema_digest=digest,
        permission_context_digest=digest,
        effect_class=EffectClass.BOUNDED_READ,
        requires_approval=False,
    )
    return DurableToolExecution(
        tool_execution_id=f"tex_{ordinal}",
        workspace_id=WS,
        session_id="ses_root",
        task_run_id="task_root",
        turn_id="turn_1",
        agent_run_id="arun_1",
        call_id=intent.call_id,
        ordinal=ordinal,
        tool_name=intent.tool_name,
        intent=intent,
        artifact_refs=refs,
        created_at=fx.clock.now(),
    )


def _raw(fx):
    return dict(
        fx.journal._backend.read_all(
            "SELECT artifact_id,references_json FROM artifacts ORDER BY artifact_id"
        )
    )


def _normalized(fx):
    return {
        identity: sorted(map(canonical_json_bytes, json.loads(raw)))
        for identity, raw in _raw(fx).items()
    }


def _portable_payload(value):
    # Each lane has its own actual project directory and files. Their inode
    # identities, and restore digests that include those identities, differ.
    if isinstance(value, ProtocolModel):
        return _portable_payload(value.model_dump(mode="json"))
    if isinstance(value, list):
        return [_portable_payload(item) for item in value]
    if isinstance(value, dict):
        return {
            key: _portable_payload(item)
            for key, item in value.items()
            if key
            not in {
                "root_identity",
                "parent_identity",
                "source_parent_identity",
                "destination_parent_identity",
                "file_identity",
                "published_identity",
                "preview_digest",
                "selection_digest",
                "apply_digest",
            }
        }
    return value


def _state(fx):
    backend = fx.journal._backend
    payloads = (
        backend.read_all("SELECT * FROM tool_executions ORDER BY tool_execution_id"),
        backend.read_all("SELECT * FROM task_outcomes ORDER BY outcome_id"),
        *(
            tuple(
                (_portable_payload(json.loads(raw)), version)
                for raw, version in backend.read_all(
                    f"SELECT payload_json, row_version FROM {table} ORDER BY {identity}"
                )
            )
            for table, identity in (
                ("workspace_changes", "change_id"),
                ("workspace_restore_operations", "operation_id"),
            )
        ),
    )
    report = OperationalDoctor(fx.store).inspect(WS)
    return (
        payloads,
        _normalized(fx),
        fx.journal.list_artifact_references(WS),
        fx.artifacts.retention_report(),
        report.model_dump(exclude={"generated_at"}),
    )


def test_owner_writes_match_legacy_reference_semantics(tmp_path, monkeypatch):
    with ExitStack() as stack:
        baseline = _fixture(stack, tmp_path / "legacy")
        candidate = _fixture(stack, tmp_path / "candidate")
        monkeypatch.setattr(
            baseline.journal._artifact_journal,
            "replace_references",
            _legacy_replace(baseline.journal),
        )
        # The change journal captures the bound replacement method at construction.
        baseline.journal.workspace_changes.replace_artifact_refs = (
            baseline.journal._artifact_journal.replace_references
        )

        def step(action: Callable):
            expected = action(baseline)
            result = action(candidate)
            assert _portable_payload(result) == _portable_payload(expected)
            assert _state(candidate) == _state(baseline)
            return result

        step(_seed_tool_run)
        change = step(record)
        before = ArtifactReference(artifact_id=change.before.snapshot_id, role="input")
        after = ArtifactReference(artifact_id=change.after.snapshot_id, role="output")
        original = step(lambda fx: fx.journal.put_execution(WS, _execution(fx, 1)))
        linked = step(
            lambda fx: fx.journal.save_execution(
                WS,
                transition_execution(
                    original,
                    ToolExecutionState.EXECUTING,
                    expected_row_version=1,
                    now=fx.clock.now(),
                ).model_copy(update={"artifact_refs": (before, after)}),
                expected_row_version=1,
            )
        )
        step(lambda fx: fx.journal.put_execution(WS, _execution(fx, 2, (before,))))

        # A and B share an Artifact. A's unchanged links move after B in the legacy array.
        before_public = candidate.journal.list_artifact_references(WS)
        legacy_before = _raw(baseline)
        cancelled = step(
            lambda fx: fx.journal.transact(
                lambda txn: txn.request_execution_cancellation_in_txn(
                    WS, linked.tool_execution_id, now=fx.clock.now(), reason="user cancellation"
                )
            )
        )
        assert _raw(baseline) != legacy_before
        assert candidate.journal.list_artifact_references(WS) == before_public
        assert before_public.count((before.artifact_id, "tool_execution", "tex_1", "input")) == 1

        completed = step(
            lambda fx: fx.journal.save_execution(
                WS,
                transition_execution(
                    cancelled,
                    ToolExecutionState.HANDLER_COMPLETED,
                    expected_row_version=cancelled.row_version,
                    disposition=ToolExecutionDisposition.SUCCEEDED,
                    now=fx.clock.now(),
                ).model_copy(
                    update={"artifact_refs": (before, before.model_copy(update={"role": "log"}))}
                ),
                expected_row_version=cancelled.row_version,
            )
        )
        step(
            lambda fx: fx.journal.save_execution(
                WS,
                transition_execution(
                    completed,
                    ToolExecutionState.CLOSED,
                    expected_row_version=completed.row_version,
                    now=fx.clock.now(),
                ).model_copy(update={"artifact_refs": ()}),
                expected_row_version=completed.row_version,
            )
        )
        outcome = TaskOutcome(
            outcome_id="out_1",
            workspace_id=WS,
            session_id="ses_root",
            task_run_id="task_root",
            version=1,
            trigger=TaskOutcomeTrigger.SNAPSHOT,
            task_status=TaskRunStatus.OPEN,
            summary="snapshot",
            artifact_refs=(after,),
            created_at=candidate.clock.now(),
        )
        step(lambda fx: fx.journal.put_task_outcome(WS, outcome))

        def get_change(fx):
            return fx.journal.workspace_changes.get(WS, change.change_id)

        step(lambda fx: fx.journal.workspace_changes.insert(get_change(fx)))
        step(
            lambda fx: fx.journal.workspace_changes.save(
                get_change(fx).model_copy(update={"before": FileManifest()})
            )
        )
        step(
            lambda fx: fx.journal.workspace_changes.save(
                get_change(fx).model_copy(update={"before": change.before})
            )
        )
        operation = step(lambda fx: preview(fx, [get_change(fx)]))

        def replay_preview(fx):
            current = fx.restore.get_operation("ses_root", operation.operation_id)
            assert preview(fx, [get_change(fx)]) == current
            return current

        step(replay_preview)

        def apply_current(fx):
            return apply(fx, fx.restore.get_operation("ses_root", operation.operation_id))

        finished = step(apply_current)
        assert finished.state == "completed"
        step(apply_current)
        assert (baseline.root / "a.txt").read_bytes() == (candidate.root / "a.txt").read_bytes()
        assert (candidate.root / "a.txt").read_bytes() == b"user\r\n"


@pytest.mark.parametrize("failure", ["missing", "foreign", "interrupted"])
def test_invalid_replacement_rolls_back_owner_and_reverse_refs(tmp_path, failure):
    with ExitStack() as stack:
        fx = _fixture(stack, tmp_path)
        change = record(fx)
        snap = change.before.snapshot_id
        current = _raw(fx)
        foreign = "art_foreign"
        if failure == "foreign":
            fx.handle.run_write(
                lambda ex: ex.execute(
                    "INSERT INTO artifacts(artifact_id,workspace_id,kind,sensitivity,state,"
                    "retention,sha256,byte_size,provenance_json,row_version,created_at_unix,updated_at_unix) "
                    "SELECT ?, 'ws_foreign',kind,sensitivity,state,retention,sha256,byte_size,"
                    "provenance_json,row_version,created_at_unix,updated_at_unix FROM artifacts WHERE artifact_id=?",
                    (foreign, snap),
                )
            )
            current = _raw(fx)
        if failure == "interrupted":
            updated = change.model_copy(update={"before": FileManifest(), "after": FileManifest()})

            def fail(txn):
                txn.workspace_changes.save(updated)
                assert _raw(fx) != current
                raise RuntimeError("interrupted")

            with pytest.raises(RuntimeError, match="interrupted"):
                fx.journal.transact(fail)
        else:
            target = foreign if failure == "foreign" else "art_missing"
            updated = change.model_copy(
                update={"before": change.before.model_copy(update={"snapshot_id": target})}
            )
            with pytest.raises(StorageError) as error:
                fx.journal.workspace_changes.save(updated)
            assert error.value.code is (
                StorageErrorCode.IDENTITY_MISMATCH
                if failure == "foreign"
                else StorageErrorCode.NOT_FOUND
            )
        assert fx.journal.workspace_changes.get(WS, change.change_id) == change
        assert _raw(fx) == current


def test_reference_deduplication_retains_complete_other_owner_records(tmp_path):
    with ExitStack() as stack:
        fx = _fixture(stack, tmp_path)
        change = record(fx)
        identity = change.before.snapshot_id
        existing = json.loads(_raw(fx)[identity])
        existing[0]["future_metadata"] = {"version": 2}
        fx.handle.run_write(
            lambda ex: ex.execute(
                "UPDATE artifacts SET references_json=? WHERE artifact_id=?",
                (json.dumps(existing), identity),
            )
        )
        first = ArtifactReference(artifact_id=identity, role="first")
        second = ArtifactReference(artifact_id=identity, role="second")
        fx.journal.transact(
            lambda txn: txn._replace_artifact_references(
                WS,
                owner_kind="context_checkpoint",
                owner_id="chk_reference",
                references=(second, first, second),
                created_at=fx.clock.now(),
            )
        )
        assert _normalized(fx)[identity] == sorted(
            map(
                canonical_json_bytes,
                [
                    *existing,
                    *(
                        dict(
                            owner_kind="context_checkpoint",
                            owner_id="chk_reference",
                            role=role,
                            created_at_unix=int(fx.clock.now().timestamp()),
                        )
                        for role in ("first", "second")
                    ),
                ],
            )
        )
        assert fx.journal.list_artifact_references(WS, identity) == (
            (identity, "context_checkpoint", "chk_reference", "first"),
            (identity, "context_checkpoint", "chk_reference", "second"),
            (identity, "workspace_change", change.change_id, "restore_snapshot"),
        )


def _seed_unrelated(fx, count):
    db = fx.handle._connection
    fx.handle.run_write(
        lambda _: db.executemany(
            "INSERT INTO artifacts(artifact_id,workspace_id,kind,sensitivity,state,retention,"
            "sha256,byte_size,provenance_json,row_version,created_at_unix,updated_at_unix) "
            "VALUES(?,?,'diff','non_sensitive','available','standard',?,0,'[]',1,0,0)",
            ((f"art_unrelated_{i:05}", WS, "0" * 64) for i in range(count)),
        )
    )


def _artifact_statements(statements):
    return [
        sql
        for sql in statements
        if sql.startswith("UPDATE artifacts ")
        or (sql.startswith("SELECT ") and " FROM artifacts " in sql)
    ]


@pytest.mark.parametrize("unrelated", [0, 10, 100, 1_000, 10_000])
@pytest.mark.parametrize("associated", [0, 2])
def test_tool_reference_work_is_bounded(tmp_path, unrelated, associated):
    with ExitStack() as stack:
        fx = _fixture(stack, tmp_path)
        _seed_tool_run(fx)
        _seed_unrelated(fx, unrelated)
        refs = ()
        if associated:
            change = record(fx)
            refs = (
                ArtifactReference(artifact_id=change.before.snapshot_id, role="input"),
                ArtifactReference(artifact_id=change.after.snapshot_id, role="output"),
            )
        db = fx.handle._connection

        def check(action, read_limit, writes):
            statements = []
            db.set_trace_callback(lambda sql: statements.append(sql.strip()))
            try:
                result = action()
            finally:
                db.set_trace_callback(None)
            artifact_sql = _artifact_statements(statements)
            reads = [sql for sql in artifact_sql if sql.startswith("SELECT")]
            assert len(reads) <= read_limit
            assert len(artifact_sql) - len(reads) == writes
            for sql in artifact_sql:
                details = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + sql)]
                assert any(
                    "SEARCH artifacts" in detail and "artifact_id=?" in detail for detail in details
                ), details
            return result

        execution = check(
            lambda: fx.journal.put_execution(WS, _execution(fx, 1, refs)),
            2 * associated,
            associated,
        )
        active = transition_execution(
            execution, ToolExecutionState.EXECUTING, expected_row_version=1, now=fx.clock.now()
        )
        active = check(
            lambda: fx.journal.save_execution(WS, active, expected_row_version=1), 2 * associated, 0
        )
        cancelled = check(
            lambda: fx.journal.transact(
                lambda txn: txn.request_execution_cancellation_in_txn(
                    WS, active.tool_execution_id, now=fx.clock.now(), reason="user cancellation"
                )
            ),
            2 * associated,
            0,
        )
        completed = transition_execution(
            cancelled,
            ToolExecutionState.HANDLER_COMPLETED,
            expected_row_version=cancelled.row_version,
            disposition=ToolExecutionDisposition.CANCELLED,
            now=fx.clock.now(),
        )
        if refs:
            completed = completed.model_copy(
                update={"artifact_refs": (refs[0].model_copy(update={"role": "log"}), refs[1])}
            )
        completed = check(
            lambda: fx.journal.save_execution(
                WS, completed, expected_row_version=cancelled.row_version
            ),
            2 * associated,
            int(bool(associated)),
        )
        closed = transition_execution(
            completed,
            ToolExecutionState.CLOSED,
            expected_row_version=completed.row_version,
            now=fx.clock.now(),
        ).model_copy(update={"artifact_refs": ()})
        check(
            lambda: fx.journal.save_execution(
                WS, closed, expected_row_version=completed.row_version
            ),
            associated,
            associated,
        )


def test_outcome_change_and_restore_touch_only_their_artifacts(tmp_path):
    with ExitStack() as stack:
        fx = _fixture(stack, tmp_path)
        change = record(fx)
        operation = preview(fx, [change])
        _seed_unrelated(fx, 100)
        db = fx.handle._connection

        def check(action, writes, *, empty=False):
            statements = []
            db.set_trace_callback(lambda sql: statements.append(sql.strip()))
            try:
                result = action()
            finally:
                db.set_trace_callback(None)
            artifact_sql = _artifact_statements(statements)
            assert len([sql for sql in artifact_sql if sql.startswith("UPDATE")]) == writes
            if empty:
                assert not artifact_sql
            for sql in artifact_sql:
                details = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + sql)]
                assert any(
                    "SEARCH artifacts" in detail and "artifact_id=?" in detail for detail in details
                ), details
            return result

        def outcome(version, refs=()):
            return TaskOutcome(
                outcome_id=f"out_{version}",
                workspace_id=WS,
                session_id="ses_root",
                task_run_id="task_root",
                version=version,
                trigger=TaskOutcomeTrigger.SNAPSHOT,
                task_status=TaskRunStatus.OPEN,
                summary="snapshot",
                artifact_refs=refs,
                created_at=fx.clock.now(),
            )

        check(lambda: fx.journal.put_task_outcome(WS, outcome(1)), 0, empty=True)
        ref = ArtifactReference(artifact_id=change.before.snapshot_id, role="evidence")
        check(lambda: fx.journal.put_task_outcome(WS, outcome(2, (ref,))), 1)

        new_change = change.model_copy(update={"change_id": "chg_new", "mutation_key": "new_key"})
        stored = check(lambda: fx.journal.workspace_changes.insert(new_change), 2)
        assert (
            check(lambda: fx.journal.workspace_changes.insert(new_change), 0, empty=True) == stored
        )
        stored = check(lambda: fx.journal.workspace_changes.save(stored), 0)
        empty = stored.model_copy(update={"before": FileManifest(), "after": FileManifest()})
        empty = check(lambda: fx.journal.workspace_changes.save(empty), 2)
        check(lambda: fx.journal.workspace_changes.save(empty), 0, empty=True)

        new_operation = operation.model_copy(
            update={"operation_id": "rst_new", "command_id": "cmd_new"}
        )
        stored = check(
            lambda: fx.journal.workspace_changes.put_operation(new_operation, new=True), 2
        )
        stored = check(lambda: fx.journal.workspace_changes.put_operation(stored), 0)
        (item,) = stored.items
        empty_item = item.model_copy(update={"expected": FileManifest(), "desired": FileManifest()})
        empty = stored.model_copy(update={"items": (empty_item,)})
        empty = check(lambda: fx.journal.workspace_changes.put_operation(empty), 2)
        check(lambda: fx.journal.workspace_changes.put_operation(empty), 0, empty=True)


def test_known_empty_preserves_stale_links_until_explicit_owner_replacement(tmp_path):
    with ExitStack() as stack:
        fx = _fixture(stack, tmp_path)
        _seed_tool_run(fx)
        change = record(fx)
        execution = fx.journal.put_execution(WS, _execution(fx, 1))
        identity = change.before.snapshot_id
        existing = json.loads(_raw(fx)[identity])
        stale = dict(
            owner_kind="tool_execution",
            owner_id=execution.tool_execution_id,
            role="obsolete",
            created_at_unix=int(execution.created_at.timestamp()),
        )
        # A duplicate belonging to another owner is independent corruption.
        raw = canonical_json_bytes([*existing, *existing, stale]).decode()
        fx.handle.run_write(
            lambda ex: ex.execute(
                "UPDATE artifacts SET references_json=? WHERE artifact_id=?", (raw, identity)
            )
        )
        before = _raw(fx)
        updated = execution.model_copy(update={"row_version": 2})
        fx.journal.save_execution(WS, updated, expected_row_version=1)
        assert _raw(fx) == before
        OperationalDoctor(fx.store).inspect(WS)
        assert _raw(fx) == before
        assert identity not in fx.artifacts.retention_report().candidates

        # The low-level compatibility path is the explicit replacement for a
        # caller with no old payload. It removes only the chosen owner's links.
        fx.journal.transact(
            lambda txn: txn._replace_artifact_references(
                WS,
                owner_kind="tool_execution",
                owner_id=execution.tool_execution_id,
                references=(),
                created_at=fx.clock.now(),
            )
        )
        assert json.loads(_raw(fx)[identity]) == existing * 2
        assert fx.journal.get_execution(WS, execution.tool_execution_id) == updated


def test_malformed_unrelated_reverse_json_is_untouched_and_touched_error_rolls_back(
    tmp_path, monkeypatch
):
    with ExitStack() as stack:
        fx = _fixture(stack, tmp_path)
        _seed_tool_run(fx)
        change = record(fx)
        first = ArtifactReference(artifact_id=change.before.snapshot_id, role="input")
        second = ArtifactReference(artifact_id=change.after.snapshot_id, role="output")
        fx.handle.run_write(
            lambda ex: ex.execute(
                "UPDATE artifacts SET references_json='invalid' WHERE artifact_id=?",
                (second.artifact_id,),
            )
        )
        initial = _raw(fx)
        new = _execution(fx, 1, (first,))
        with monkeypatch.context() as legacy:
            legacy.setattr(
                fx.journal._artifact_journal, "replace_references", _legacy_replace(fx.journal)
            )
            with pytest.raises(StorageError, match="artifact references is corrupt") as err:
                fx.journal.put_execution(WS, new)
            assert err.value.code is StorageErrorCode.NEEDS_REPAIR
        assert _raw(fx) == initial
        assert fx.journal.get_execution(WS, new.tool_execution_id) is None
        execution = fx.journal.put_execution(WS, new)
        initial = _raw(fx)
        updated = execution.model_copy(
            update={
                "row_version": 2,
                "artifact_refs": (first.model_copy(update={"role": "log"}), second),
            }
        )
        with pytest.raises(StorageError, match="artifact references is corrupt") as err:
            fx.journal.save_execution(WS, updated, expected_row_version=1)
        assert err.value.code is StorageErrorCode.NEEDS_REPAIR
        assert _raw(fx) == initial
        assert fx.journal.get_execution(WS, execution.tool_execution_id) == execution
        report = OperationalDoctor(fx.store).inspect(WS)
        assert report.health.value == "needs_repair"
        assert _raw(fx) == initial

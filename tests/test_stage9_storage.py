import sqlite3
from contextlib import closing
from threading import Event, get_ident
from unittest.mock import patch

import pytest

from fixtures.workflow_chat import send
from morrow.adapters.state.operational import OperationalStore, SqliteExecutor
from morrow.adapters.state.yaml import WorkspaceIndexYamlStore
from morrow.application.doctor import OperationalDoctor
from morrow.core.store import StorageError, StorageErrorCode, StoreOpenMode
from morrow.server.host import ApprovalWaiters, CoreHost, CoreHostShutdownError, RunSupervisor
from test_runtime_scoped_context import CheckedProvider, open_app
from test_stage8_chat_submission import new_session
from test_stage8_core_api import ServerFixture


class Context:
    computer_use = None

    def __init__(self):
        self.supervisor = RunSupervisor()
        self.approval_waiters = ApprovalWaiters()
        self.closes = []
        self.owner = get_ident()

    def close(self):
        self.closes.append(get_ident() == self.owner)


def test_stop_retains_thread_until_owner_cleanup():
    host = CoreHost(Context)
    host.start()
    old, thread = host.context, host._thread
    entry, release = Event(), Event()

    def block():
        entry.set()
        release.wait()

    host._call_soon(block)
    try:
        assert entry.wait(5)
        with pytest.raises(CoreHostShutdownError):
            host.stop(timeout=0.01)
        with pytest.raises(CoreHostShutdownError):
            host.stop(timeout=0.01)
        with pytest.raises(RuntimeError, match="already started"):
            host.start()
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive()
    assert old.closes == [True]
    host.start()
    new = host.context
    try:
        assert not new.closes
    finally:
        host.stop()
    assert new.closes == [True]


async def test_context_choices_have_unique_labels_and_constant_query_count(tmp_path):
    fx = ServerFixture(tmp_path)
    counts = []
    old = SqliteExecutor.execute

    def collect(self, sql, *args, **kwargs):
        if sql.lstrip().lower().startswith("select"):
            counts[-1] += 1
        return old(self, sql, *args, **kwargs)

    try:
        sid, path = await new_session(fx)
        for i in range(1, 6):
            await send(fx, sid, path, f"m{i}", f"Turn number {i}")
            if i in (1, 5):
                counts.append(0)
                with patch.object(SqliteExecutor, "execute", collect):
                    response = await fx.client.get("/v1/management/context?session_id=" + sid)
                assert response.status == 200
                assert len({x["label"] for x in response.json()["available_runs"]}) == i
        assert counts[0] == counts[1] > 0
    finally:
        fx.close()


@pytest.mark.parametrize(
    "definition",
    [
        "CREATE INDEX workflow_active_root ON workflow_runs(root_task_run_id)",
        "CREATE UNIQUE INDEX workflow_active_root ON workflow_runs(workflow_run_id)",
        "CREATE UNIQUE INDEX workflow_active_root ON workflow_runs(root_task_run_id) WHERE status='paused'",
    ],
)
def test_conflicting_catalog_is_diagnosed_and_preserved(tmp_path, definition):
    store = OperationalStore(tmp_path)
    store.initialize().close()
    with closing(sqlite3.connect(store.layout.database)) as db:
        db.execute("DROP INDEX workflow_active_root")
        db.execute(definition)
        db.commit()
    issues = OperationalDoctor(store).inspect("ws_1").issues
    assert any(i.code == "index_definition" for i in issues)
    with pytest.raises(StorageError) as error:
        store.open(StoreOpenMode.READ_WRITE)
    assert error.value.code == StorageErrorCode.NEEDS_REPAIR
    with closing(sqlite3.connect(store.layout.database)) as db:
        assert db.execute(
            "SELECT sql FROM sqlite_master WHERE name='workflow_active_root'"
        ).fetchone() == (definition,)


async def test_missing_history_is_not_recreated(tmp_path):
    _, _, _, _, app = open_app(tmp_path, CheckedProvider(["done"]))
    try:
        await app.orchestrator.dispatch("Question")
    finally:
        app.persistence.close()
    store = OperationalStore(tmp_path / "state")
    with closing(sqlite3.connect(store.layout.database)) as db:
        assert db.execute("SELECT count(*) FROM conversation_records").fetchone() == (3,)
        db.execute("DROP TABLE conversation_records")
        db.commit()
    with pytest.raises(StorageError) as error:
        store.open(StoreOpenMode.READ_WRITE)
    assert error.value.code == StorageErrorCode.NEEDS_REPAIR
    with closing(sqlite3.connect(store.layout.database)) as db:
        assert db.execute("SELECT count(*) FROM turns").fetchone() == (1,)
        assert not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='conversation_records'"
        ).fetchone()


def test_invalid_nested_index_update_preserves_files(tmp_path):
    store = WorkspaceIndexYamlStore(tmp_path)
    for _ in range(2):
        assert store.update(lambda value: value).status == "ok"
    result = store.update(lambda value: value.model_copy(update={"workspaces": {"ws_1": {}}}))
    assert result.status == "failed"
    assert store.load().revision == 2
    assert store.document.load_backup().revision == 1


def test_correct_partial_index_ignores_formatting_and_missing_index_can_be_restored(tmp_path):
    store = OperationalStore(tmp_path)
    store.initialize().close()
    with closing(sqlite3.connect(store.layout.database)) as db:
        original = db.execute(
            "SELECT sql FROM sqlite_master WHERE name='workflow_active_root'"
        ).fetchone()[0]
        db.execute("DROP INDEX workflow_active_root")
        db.execute(original.replace("WHERE", "   where   ((") + "))")
        db.commit()
    store.open(StoreOpenMode.READ_WRITE).close()
    with closing(sqlite3.connect(store.layout.database)) as db:
        db.execute("DROP INDEX workflow_active_root")
        db.commit()
    store.open(StoreOpenMode.READ_WRITE).close()
    with closing(sqlite3.connect(store.layout.database)) as db:
        assert db.execute(
            "SELECT sql FROM sqlite_master WHERE name='workflow_active_root'"
        ).fetchone() == (original,)


@pytest.mark.parametrize(
    ("table", "issue"),
    [
        ("command_receipts", "turn_receipt_missing"),
        ("agent_run_model_requests", "model_request_count"),
    ],
)
async def test_missing_and_previously_emptied_ledgers(tmp_path, table, issue):
    _, _, _, workspace, app = open_app(tmp_path, CheckedProvider(["done"]))
    try:
        await app.orchestrator.dispatch("Question")
    finally:
        app.persistence.close()
    store = OperationalStore(tmp_path / "state")
    doctor = OperationalDoctor(store)
    assert doctor.inspect(workspace.workspace_id).health == "ok"
    with closing(sqlite3.connect(store.layout.database)) as db:
        ddl = db.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name=? AND sql IS NOT NULL ORDER BY type DESC",
            (table,),
        ).fetchall()
        assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (1,)
        db.execute(f"DROP TABLE {table}")
        db.commit()
    before = store.layout.database.read_bytes()
    with pytest.raises(StorageError) as error:
        store.open(StoreOpenMode.READ_WRITE)
    assert error.value.code == StorageErrorCode.NEEDS_REPAIR
    assert store.layout.database.read_bytes() == before
    with closing(sqlite3.connect(store.layout.database)) as db:
        for (sql,) in ddl:
            db.execute(sql)
        db.commit()
    report = doctor.inspect(workspace.workspace_id)
    assert report.health == "needs_repair"
    assert issue in {i.code for i in report.issues}


@pytest.mark.parametrize("clear", [False, True])
async def test_profile_publication_in_doubt_refreshes_session_and_reports_revision(tmp_path, clear):
    from morrow.core.models import Profile
    from morrow.runtime.session import Session
    from test_stage8_context_management import api_for, management_fixture

    app, handle, service = management_fixture(tmp_path)
    session = Session(session_id="ses_revision")
    service.profile.session = session
    client = api_for(service)
    try:
        service.profile.save_profile(
            Profile(name="before"), expected_revision=0, operation_id="first"
        )

        def fail(point):
            if point == "directory_fsync":
                raise OSError("fixture")

        app.project_store.failure_injector = fail
        endpoint = "/v1/management/profile" if clear else "/v1/management/profile-save"
        body = {"command_id": "cmd_sync", "expected_revision": 1}
        if clear:
            body["command"] = {"scope": "workspace", "target": "profile", "operation": "reset"}
        else:
            body["profile"] = {
                "name": "after",
                "summary": None,
                "goals": [],
                "tech_stack": [],
                "constraints": [],
                "conventions": [],
            }
        response = await client.post(endpoint, body)
        assert response.json()["error"]["details"] == {
            "revision": 2,
            "publication": "published_durability_unconfirmed",
        }, response.body
        assert session.profile_revision == 2
        assert session.profile == (None if clear else Profile(name="after"))
        assert (await client.post(endpoint, body)).status == 409
        if not clear:
            session.profile_revision = 1
            result = service.profile.save_profile(
                Profile(name="after"), expected_revision=2, operation_id="same"
            )
            assert result.status == "unchanged" and session.profile_revision == 2
        assert app.project_store.load_profile("ws_1").revision == 2
    finally:
        handle.close()


def test_grouping_that_changes_index_predicate_remains_significant():
    from morrow.adapters.state.schema_reconcile import _index_tokens

    a = "CREATE INDEX i ON t(k) WHERE (a OR b) AND c"
    b = "CREATE INDEX i ON t(k) WHERE a OR (b AND c)"
    assert _index_tokens(a) != _index_tokens(b)
    assert _index_tokens(a) == _index_tokens(a.replace("WHERE ", "WHERE (") + ")")

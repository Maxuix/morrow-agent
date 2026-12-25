"""The simple Session API and the workspace directory have distinct wire contracts."""

import json
import sqlite3
import time
import tracemalloc
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

import pytest

from morrow.adapters.state.operational import SqliteExecutor
from morrow.adapters.state.session_metadata import SessionMetadataJournal
from morrow.core.domain import DurableSession, DurableTaskRun
from morrow.services.workspace import WorkspaceWriterLock
from test_stage8_core_api import ServerFixture

CREATED = datetime(2026, 12, 9, tzinfo=UTC)


@pytest.fixture
def fx(tmp_path):
    fixture = ServerFixture(tmp_path)
    yield fixture
    fixture.close()


def seed_sessions(fx, ids, *, workspace_id=None):
    journal = fx.host.context.journal
    wid = workspace_id or fx.workspace_id

    def write(txn):
        for session_id in ids:
            txn.create_session(
                DurableSession(
                    workspace_id=wid, session_id=session_id, created_at=CREATED, updated_at=CREATED
                )
            )

    journal.transact(write)


def update_rows(fx, sql, values):
    journal = fx.host.context.journal
    journal.transact(lambda txn: txn._backend.executor().execute(sql, values))


async def test_directory_wire_keeps_internal_fields_out_of_the_real_route(fx, monkeypatch):
    wire = json.loads((Path(__file__).parent / "fixtures/session-directory-wire.json").read_text())
    scope = f"/v1/workspaces/{fx.workspace_id}/sessions"
    secret = "fixture-private-value"

    def prepare():
        seed_sessions(fx, ["ses_a", "ses_b"])
        metadata = fx.host.context.journal.session_metadata
        with_title = fx.host.context.api.update_session_metadata(
            "ses_a",
            command_id="cmd_directory_title",
            expected_revision=0,
            title=f"Directory api_key={secret}",
            pinned=True,
        )
        stored = dict(with_title.value, internal_credential=secret)
        assert metadata.get(fx.workspace_id, "ses_a") == wire["first"]["sessions"][0]["metadata"]
        update_rows(
            fx,
            "UPDATE sessions SET metadata_json=?, conversation_position=17 WHERE session_id=?",
            (json.dumps(stored), "ses_a"),
        )

    await fx.on_core(prepare)

    def assert_first_page(response):
        assert response.status == 200, response.body
        assert secret.encode() not in response.body
        assert response.json() == wire["first"]

    path = scope + "?search=Directory&limit=1"
    # Both rows match in the ordinary listing; the first carries a redacted title.
    ordinary = scope + "?limit=1"
    assert_first_page(await fx.client.get(ordinary))
    search = await fx.client.get(path)
    assert search.status == 200
    assert search.json() == dict(wire["first"], next_cursor=None)

    empty = await fx.client.get(scope + "?cursor=2")
    assert empty.status == 200
    assert empty.json() == wire["empty"]
    await fx.on_core(
        lambda: update_rows(
            fx, "UPDATE sessions SET metadata_json=? WHERE session_id='ses_b'", ("{" + secret,)
        )
    )
    unavailable = await fx.client.get(scope + "?cursor=1")
    assert unavailable.status == 503 and secret.encode() not in unavailable.body
    assert unavailable.json() == wire["unavailable"]
    denied = await fx.client.request("GET", ordinary, token="invalid")
    assert denied.status == 401 and secret.encode() not in denied.body
    invalid = await fx.client.get(scope + "?cursor=invalid")
    assert invalid.status == 400
    assert invalid.json() == {"error": {"code": "invalid", "message": "Invalid Session page"}}

    # A future optional display field in the metadata source requires explicit
    # approval in the directory projection before it can appear on this wire.
    decode = SessionMetadataJournal.decode
    monkeypatch.setattr(
        SessionMetadataJournal,
        "decode",
        staticmethod(lambda raw: dict(decode(raw), future_display_label="fixture only")),
    )
    assert_first_page(await fx.client.get(ordinary))


async def test_directory_pages_preserve_visibility_order_and_projection(fx):
    def prepare():
        seed_sessions(fx, ["ses_c", "ses_b", "ses_a", "ses_archived", "ses_deleted", "ses_leaf"])
        seed_sessions(fx, ["ses_other"], workspace_id="ws_other")
        update_rows(
            fx, "UPDATE sessions SET lifecycle=? WHERE session_id=?", ("archived", "ses_archived")
        )
        update_rows(
            fx, "UPDATE sessions SET lifecycle=? WHERE session_id=?", ("deleted", "ses_deleted")
        )
        update_rows(
            fx,
            "UPDATE sessions SET updated_at_unix=updated_at_unix+1 WHERE session_id=?",
            ("ses_c",),
        )
        journal = fx.host.context.journal
        journal.transact(
            lambda txn: txn._insert_task(
                DurableTaskRun(
                    workspace_id=fx.workspace_id,
                    session_id="ses_leaf",
                    task_run_id="task_leaf",
                    purpose="workflow_node",
                )
            )
        )
        meta = {"title": "Pinned match", "pinned": True, "revision": 2}
        update_rows(
            fx,
            "UPDATE sessions SET metadata_json=? WHERE session_id=?",
            (json.dumps(meta), "ses_b"),
        )

    await fx.on_core(prepare)
    base = "/v1/sessions"
    scope = f"/v1/workspaces/{fx.workspace_id}/sessions"
    default_meta = {"title": "新对话", "pinned": False, "revision": 0}
    pinned_meta = {"title": "Pinned match", "pinned": True, "revision": 2}
    simple = {}
    for sid in ["ses_a", "ses_archived", "ses_b", "ses_c", "ses_leaf"]:
        simple[sid] = {
            "session_id": sid,
            "lifecycle": "archived" if sid == "ses_archived" else "active",
            "health": "ok",
            "created_at": "2026-12-09T00:00:00Z",
            "updated_at": "2026-12-09T00:00:01Z" if sid == "ses_c" else "2026-12-09T00:00:00Z",
            "current_task_run_id": None,
            "parent_session_id": None,
        }

    async def assert_page(path, ids, next_cursor):
        response = await fx.client.get(path)
        assert response.status == 200, response.body
        items = [simple[sid] for sid in ids]
        if path.startswith(scope):
            items = [
                dict(
                    item,
                    metadata=pinned_meta if sid == "ses_b" else default_meta,
                    execution_status="idle",
                )
                for sid, item in zip(ids, items, strict=True)
            ]
        assert response.json() == {"sessions": items, "next_cursor": next_cursor}

    applications = [
        (base + "?limit=2&include_execution=false", ["ses_a", "ses_archived"], "2"),
        (base + "?limit=2&after=2", ["ses_b", "ses_c"], "4"),
        (base + "?limit=2&after=4", ["ses_leaf"], None),
        (base + "?after=99", [], None),
        (base + "?after=999999999999999999999", [], None),
        (scope + "?limit=2", ["ses_a", "ses_archived"], "2"),
        (scope + "?limit=2&cursor=2", ["ses_b", "ses_c"], None),
        (scope + "?include_execution=true&cursor=4", ["ses_leaf"], None),
        (scope + "?cursor=999999999999999999999", [], None),
        (scope + "?search=&limit=2", ["ses_b", "ses_c"], "2"),
        (scope + "?search=&cursor=2&limit=2", ["ses_a"], None),
        (scope + "?search=&include_execution=true", ["ses_b", "ses_c", "ses_a", "ses_leaf"], None),
        (scope + "?search=MATCH", ["ses_b"], None),
        (scope + "?search=" + quote("新对话"), ["ses_c", "ses_a"], None),
        (scope + "?search=ses_a", ["ses_a"], None),
        (scope + "?archived=true", ["ses_archived"], None),
        (scope + "?archived=false", ["ses_b", "ses_c", "ses_a"], None),
        (scope + "?search=&cursor=1000000", [], None),
    ]
    for path, ids, cursor in applications:
        await assert_page(path, ids, cursor)

    for path in (
        base + "?limit=101",
        base + "?after=-1",
        base + "?after=bad",
        scope + "?limit=1001",
        scope + "?cursor=-1",
        scope + "?cursor=bad",
        scope + "?search=&cursor=1000001",
    ):
        assert (await fx.client.get(path)).status == 400
    assert (await fx.client.get(scope + "?limit=1000")).status == 200
    assert (await fx.client.get("/v1/workspaces/ws_other/sessions")).status == 403


@pytest.mark.parametrize("entry", ["default", "ordinary", "search"])
async def test_directory_only_fetches_session_rows_for_the_page(fx, monkeypatch, entry):
    await fx.on_core(lambda: seed_sessions(fx, [f"ses_row{i:03}" for i in range(142)]))
    original = SqliteExecutor.execute
    returned = []

    def execute(self, sql, parameters=()):
        rows = original(self, sql, parameters)
        if rows and sql.lstrip().upper().startswith("SELECT") and "FROM sessions" in sql:
            returned.append(len(rows))
        return rows

    monkeypatch.setattr(SqliteExecutor, "execute", execute)
    scope = f"/v1/workspaces/{fx.workspace_id}/sessions"
    paths = {
        "default": "/v1/sessions?limit=5",
        "ordinary": scope + "?limit=5",
        "search": scope + "?search=&limit=5",
    }
    response = await fx.client.get(paths[entry])
    assert response.status == 200, response.body
    assert len(response.json()["sessions"]) == 5
    assert response.json()["next_cursor"] == "5"
    assert returned == [6]


@pytest.mark.parametrize(
    "payload",
    [
        "",
        '{"pinned":1}',
        '{"pinned":0}',
        "{broken-private-value",
        "[]",
        '{"revision":{}}',
        '{"title":[]}',
    ],
)
async def test_invalid_metadata_is_unavailable_only_in_the_relevant_scope(fx, payload):
    def prepare():
        seed_sessions(fx, ["ses_first", "ses_second"])
        update_rows(
            fx, "UPDATE sessions SET metadata_json=? WHERE session_id='ses_second'", (payload,)
        )

    await fx.on_core(prepare)
    scope = f"/v1/workspaces/{fx.workspace_id}/sessions"
    assert (await fx.client.get("/v1/sessions")).status == 200
    assert (await fx.client.get(scope + "?limit=1")).status == 200
    for query in ["?limit=1&cursor=1", "?search=ses_first&limit=1", "?search=never&limit=1"]:
        response = await fx.client.get(scope + query)
        assert response.status == 503, response.body
        assert response.json() == {
            "error": {"code": "unavailable", "message": "Session metadata is invalid"}
        }

    await fx.on_core(
        lambda: update_rows(
            fx, "UPDATE sessions SET lifecycle='archived' WHERE session_id='ses_second'", ()
        )
    )
    assert (await fx.client.get(scope + "?search=&limit=1")).status == 200
    assert (await fx.client.get(scope + "?archived=true")).status == 503


async def test_search_keeps_unset_metadata_and_excludes_unrelated_corruption(fx):
    def prepare():
        seed_sessions(fx, ["ses_empty", "ses_hidden", "ses_deleted"])
        seed_sessions(fx, ["ses_other"], workspace_id="ws_other")
        update_rows(fx, "UPDATE sessions SET metadata_json='{' WHERE session_id!='ses_empty'", ())
        update_rows(fx, "UPDATE sessions SET metadata_json=NULL WHERE session_id='ses_empty'", ())
        update_rows(
            fx, "UPDATE sessions SET lifecycle='deleted' WHERE session_id='ses_deleted'", ()
        )
        journal = fx.host.context.journal
        journal.transact(
            lambda txn: txn._insert_task(
                DurableTaskRun(
                    workspace_id=fx.workspace_id,
                    session_id="ses_hidden",
                    task_run_id="task_hidden",
                    purpose="workflow_node",
                )
            )
        )

    await fx.on_core(prepare)
    scope = f"/v1/workspaces/{fx.workspace_id}/sessions"
    result = await fx.client.get(scope + "?search=" + quote("新对话"))
    assert result.status == 200, result.body
    (item,) = result.json()["sessions"]
    assert item["session_id"] == "ses_empty"
    assert item["metadata"] == {"title": "新对话", "pinned": False, "revision": 0}
    assert (await fx.client.get(scope + "?search=&include_execution=true")).status == 503


async def test_directory_assembles_page_and_statuses_from_one_snapshot(fx, monkeypatch):
    def prepare():
        seed_sessions(fx, ["ses_first"])
        journal = fx.host.context.journal
        task = DurableTaskRun(
            workspace_id=fx.workspace_id, session_id="ses_first", task_run_id="task_first"
        )
        journal.transact(lambda txn: txn._insert_task(task))
        update_rows(
            fx,
            "UPDATE sessions SET current_task_run_id=? WHERE session_id=?",
            ("task_first", "ses_first"),
        )

    await fx.on_core(prepare)
    original = SqliteExecutor.execute
    committed = False

    def execute(self, sql, parameters=()):
        nonlocal committed
        rows = original(self, sql, parameters)
        if not committed and sql.startswith("SELECT") and "FROM sessions" in sql:
            db_path = original(self, "PRAGMA database_list")[0][2]
            with sqlite3.connect(db_path) as writer:
                writer.execute(
                    "UPDATE task_runs SET status='ready_for_acceptance' WHERE task_run_id='task_first'"
                )
            writer.close()
            committed = True
        return rows

    monkeypatch.setattr(SqliteExecutor, "execute", execute)
    path = f"/v1/workspaces/{fx.workspace_id}/sessions?limit=1"
    first = await fx.client.get(path)
    assert committed and first.status == 200
    assert first.json()["sessions"][0]["execution_status"] == "idle"
    second = await fx.client.get(path)
    assert second.json()["sessions"][0]["execution_status"] == "awaiting_acceptance"


@pytest.mark.parametrize("search", [False, True])
async def test_scoped_directory_query_count_is_bounded_at_maximum_page(fx, monkeypatch, search):
    def prepare():
        seed_sessions(fx, [f"ses_{index:04}" for index in range(1001)])
        journal = fx.host.context.journal

        # Exercise the page with a distinct current Task for every Session.
        def work(txn):
            for index in range(1000):
                txn._insert_task(
                    DurableTaskRun(
                        workspace_id=fx.workspace_id,
                        session_id=f"ses_{index:04}",
                        task_run_id=f"task_{index:04}",
                    )
                )
                txn._backend.executor().execute(
                    "UPDATE sessions SET current_task_run_id=? WHERE session_id=?",
                    (f"task_{index:04}", f"ses_{index:04}"),
                )

        journal.transact(work)
        journal._backend.session._connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 16)

    await fx.on_core(prepare)
    original = SqliteExecutor.execute
    statements = []

    def execute(self, sql, parameters=()):
        if sql.lstrip().upper().startswith(("SELECT", "WITH")):
            statements.append(sql)
        return original(self, sql, parameters)

    monkeypatch.setattr(SqliteExecutor, "execute", execute)
    scope = f"/v1/workspaces/{fx.workspace_id}/sessions"
    for limit in (1, 50, 1000):
        statements.clear()
        result = await fx.client.get(scope + f"?limit={limit}" + ("&search=" if search else ""))
        assert result.status == 200, result.body
        assert len(result.json()["sessions"]) == limit
        assert result.json()["next_cursor"] == str(limit)
        assert len(statements) <= 8


@pytest.mark.parametrize(
    ("approval", "agent", "statuses", "driving", "has_provider_wait", "ready", "expected"),
    [
        (True, True, ["running", "blocked"], True, True, True, "awaiting_approval"),
        (False, True, ["blocked"], False, True, True, "running"),
        (False, False, ["draining", "blocked"], True, True, True, "running"),
        (False, False, ["running", "blocked"], False, True, True, "blocked"),
        (False, False, ["queued"], False, True, True, "waiting_for_provider"),
        (False, False, ["running"], False, False, True, "awaiting_acceptance"),
        (False, False, [], False, False, False, "idle"),
    ],
)
def test_directory_status_priority(
    approval, agent, statuses, driving, has_provider_wait, ready, expected
):
    from types import SimpleNamespace

    from morrow.core.domain import TaskRunStatus
    from morrow.server.chat import _directory_status

    runs = [(f"wrun_{index}", status) for index, status in enumerate(statuses)]
    supervisor = SimpleNamespace(is_driving=lambda run_id: driving and run_id == "wrun_0")
    waiting = {run_id for run_id, _ in runs} if has_provider_wait else set()
    task_status = TaskRunStatus.READY_FOR_ACCEPTANCE if ready else None
    assert (
        _directory_status(
            approval=approval,
            active_agent=agent,
            runs=runs,
            supervisor=supervisor,
            waiting=waiting,
            task_status=task_status,
        )
        == expected
    )


async def test_directory_order_digest_opt_in_and_stale_detection(fx, monkeypatch):
    def prepare():
        seed_sessions(fx, ["ses_a", "ses_b", "ses_c"])
        # Default order in search mode: ses_a (pinned or latest), ses_b, ses_c.
        # Put ses_a at t=3, ses_b at t=2, ses_c at t=1.
        update_rows(fx, "UPDATE sessions SET updated_at_unix=1003 WHERE session_id='ses_a'", ())
        update_rows(fx, "UPDATE sessions SET updated_at_unix=1002 WHERE session_id='ses_b'", ())
        update_rows(fx, "UPDATE sessions SET updated_at_unix=1001 WHERE session_id='ses_c'", ())

    await fx.on_core(prepare)
    scope = f"/v1/workspaces/{fx.workspace_id}/sessions"

    # Default GET keeps exact wire shape without order_digest and <= 8 SQL queries.
    original = SqliteExecutor.execute
    statements: list[str] = []

    def spy_execute(self, sql, parameters=()):
        if sql.lstrip().upper().startswith(("SELECT", "WITH")):
            statements.append(sql)
        return original(self, sql, parameters)

    monkeypatch.setattr(SqliteExecutor, "execute", spy_execute)
    default_resp = await fx.client.get(scope + "?search=&limit=2")
    assert default_resp.status == 200
    assert set(default_resp.json().keys()) == {"sessions", "next_cursor"}
    assert len(statements) <= 8
    monkeypatch.setattr(SqliteExecutor, "execute", original)

    # Opt-in include_order_digest=true returns digest alongside page.
    first_page = await fx.client.get(scope + "?search=&limit=2&include_order_digest=true")
    assert first_page.status == 200, first_page.body
    first_data = first_page.json()
    assert [item["session_id"] for item in first_data["sessions"]] == ["ses_a", "ses_b"]
    assert first_data["next_cursor"] == "2"
    digest = first_data["order_digest"]
    assert isinstance(digest, str) and len(digest) == 64

    # Mode/filter framing produces distinct digests.
    list_page = await fx.client.get(scope + "?limit=2&include_order_digest=true")
    assert list_page.status == 200
    assert list_page.json()["order_digest"] != digest

    # Same order + expected_order_digest succeeds on next page.
    second_ok = await fx.client.get(
        scope + f"?search=&limit=2&cursor=2&expected_order_digest={digest}"
    )
    assert second_ok.status == 200
    assert [item["session_id"] for item in second_ok.json()["sessions"]] == ["ses_c"]
    assert second_ok.json()["order_digest"] == digest

    # Pin item C -> order changes (C moves to front); fetching next page with old digest -> 409 STALE.
    await fx.on_core(
        lambda: update_rows(
            fx,
            "UPDATE sessions SET metadata_json=? WHERE session_id='ses_c'",
            (json.dumps({"title": "新对话", "pinned": True, "revision": 1}),),
        )
    )
    stale_after_pin = await fx.client.get(
        scope + f"?search=&limit=2&cursor=2&expected_order_digest={digest}"
    )
    assert stale_after_pin.status == 409, stale_after_pin.body
    assert stale_after_pin.json() == {
        "error": {
            "code": "stale",
            "message": "Session list updated; refresh from first window",
            "details": {"reason": "directory_order_changed"},
        }
    }

    # Re-fetch fresh digest after pin; verify adding or deleting a session also invalidates it.
    refreshed = await fx.client.get(scope + "?search=&limit=2&include_order_digest=true")
    assert refreshed.status == 200
    digest_after_pin = refreshed.json()["order_digest"]
    assert digest_after_pin != digest
    assert [item["session_id"] for item in refreshed.json()["sessions"]] == ["ses_c", "ses_a"]

    await fx.on_core(lambda: seed_sessions(fx, ["ses_d"]))
    stale_after_add = await fx.client.get(
        scope + f"?search=&limit=2&cursor=2&expected_order_digest={digest_after_pin}"
    )
    assert stale_after_add.status == 409

    refreshed_2 = await fx.client.get(scope + "?search=&limit=2&include_order_digest=true")
    digest_after_add = refreshed_2.json()["order_digest"]
    await fx.on_core(
        lambda: update_rows(
            fx, "UPDATE sessions SET lifecycle='deleted' WHERE session_id='ses_d'", ()
        )
    )
    stale_after_delete = await fx.client.get(
        scope + f"?search=&limit=2&cursor=2&expected_order_digest={digest_after_add}"
    )
    assert stale_after_delete.status == 409


async def test_locate_session_filters_conflicts_tie_breaking_and_cross_window(fx):
    def prepare():
        # Seed 1050 active user sessions + archived + execution + deleted sessions.
        ids = [f"ses_{i:04d}" for i in range(1050)]
        seed_sessions(fx, ids)
        seed_sessions(
            fx, ["ses_arch_old", "ses_arch_new", "ses_exec_active", "ses_exec_arch", "ses_del"]
        )
        # Same updated_at_unix tie-breaking across multiple items, plus pinned boolean/int variants.
        update_rows(fx, "UPDATE sessions SET updated_at_unix=5000", ())
        # Pin ses_1040 (JSON true) and ses_1035 (legacy integer 1) with newer/older updated_at.
        update_rows(
            fx,
            "UPDATE sessions SET metadata_json=?, updated_at_unix=4900 WHERE session_id='ses_1040'",
            (json.dumps({"title": "Pinned Beta", "pinned": True, "revision": 1}),),
        )
        update_rows(
            fx,
            "UPDATE sessions SET metadata_json=?, updated_at_unix=4900 WHERE session_id='ses_1035'",
            (json.dumps({"title": "Pinned Alpha", "pinned": True, "revision": 1}),),
        )
        # Give ses_0500 a higher updated_at_unix among unpinned rows so it ranks right after pinned.
        update_rows(
            fx,
            "UPDATE sessions SET metadata_json=?, updated_at_unix=6000 WHERE session_id='ses_0500'",
            (json.dumps({"title": "Latest Unpinned", "pinned": False, "revision": 1}),),
        )
        # Put ses_0999 at tail by lowering updated_at_unix.
        update_rows(
            fx,
            "UPDATE sessions SET updated_at_unix=1000 WHERE session_id='ses_0999'",
            (),
        )
        update_rows(
            fx,
            "UPDATE sessions SET lifecycle='archived', updated_at_unix=7000 WHERE session_id='ses_arch_new'",
            (),
        )
        update_rows(
            fx,
            "UPDATE sessions SET lifecycle='archived', updated_at_unix=6500 WHERE session_id='ses_arch_old'",
            (),
        )
        update_rows(
            fx,
            "UPDATE sessions SET lifecycle='archived', updated_at_unix=8000 WHERE session_id='ses_exec_arch'",
            (),
        )
        update_rows(
            fx,
            "UPDATE sessions SET lifecycle='deleted' WHERE session_id='ses_del'",
            (),
        )
        journal = fx.host.context.journal
        journal.transact(
            lambda txn: [
                txn._insert_task(
                    DurableTaskRun(
                        workspace_id=fx.workspace_id,
                        session_id=sid,
                        task_run_id=f"task_{sid}",
                        purpose="workflow_node",
                    )
                )
                for sid in ("ses_exec_active", "ses_exec_arch")
            ]
        )

    await fx.on_core(prepare)
    scope = f"/v1/workspaces/{fx.workspace_id}/sessions"

    # Fetch full ordered active list across 2 windows to cross-check exact 0-based indices.
    win0 = (await fx.client.get(scope + "?search=&limit=1000&cursor=0")).json()
    win1 = (await fx.client.get(scope + "?search=&limit=1000&cursor=1000")).json()
    ordered_active_ids = [s["session_id"] for s in win0["sessions"]] + [
        s["session_id"] for s in win1["sessions"]
    ]
    assert len(ordered_active_ids) == 1050
    assert ordered_active_ids[:3] == ["ses_1035", "ses_1040", "ses_0500"]
    assert ordered_active_ids[-1] == "ses_0999"

    # 1. Window 0 hit (tie-broken pinned item ses_1040 at index 1).
    loc_first_win = await fx.client.get(scope + "/ses_1040/locate?search=&window_size=1000")
    assert loc_first_win.status == 200, loc_first_win.body
    d0 = loc_first_win.json()
    assert d0["found"] is True
    assert d0["matches_filter"] is True
    assert d0["conflicting_filters"] == []
    assert d0["index"] == 1
    assert d0["window_offset"] == 0
    assert d0["window_index"] == 1
    assert d0["order_digest"] is None
    assert d0["session"]["session_id"] == "ses_1040"
    assert d0["session"]["metadata"]["pinned"] is True

    # 2. Cross-window hit (>1,000 rows, boundary at 1000 and tail at 1049) returns order_digest.
    for target_sid in (ordered_active_ids[1000], "ses_0999"):
        expected_idx = ordered_active_ids.index(target_sid)
        resp = await fx.client.get(scope + f"/{target_sid}/locate?window_size=1000")
        assert resp.status == 200, resp.body
        body = resp.json()
        assert body["matches_filter"] is True
        assert body["conflicting_filters"] == []
        assert body["index"] == expected_idx
        assert body["window_offset"] == 1000
        assert body["window_index"] == expected_idx - 1000
        assert isinstance(body["order_digest"], str) and len(body["order_digest"]) == 64

        # Directly jump to target window using returned window_offset & order_digest.
        jumped = await fx.client.get(
            scope
            + f"?search=&limit=1000&cursor={body['window_offset']}"
            + f"&expected_order_digest={body['order_digest']}"
        )
        assert jumped.status == 200, jumped.body
        assert jumped.json()["sessions"][body["window_index"]]["session_id"] == target_sid

    # Mutate order after locate -> using locate's order_digest fails with 409 STALE.
    tail_digest = (await fx.client.get(scope + "/ses_0999/locate?window_size=1000")).json()[
        "order_digest"
    ]
    await fx.on_core(
        lambda: update_rows(
            fx, "UPDATE sessions SET updated_at_unix=9000 WHERE session_id='ses_0999'", ()
        )
    )
    stale_jump = await fx.client.get(
        scope + f"?search=&limit=1000&cursor=1000&expected_order_digest={tail_digest}"
    )
    assert stale_jump.status == 409

    # 3. Conflicting filters: archived, include_execution, search, and combinations.
    arch_loc = (await fx.client.get(scope + "/ses_arch_old/locate?archived=false")).json()
    assert arch_loc["matches_filter"] is False
    assert arch_loc["conflicting_filters"] == ["archived"]
    assert arch_loc["index"] == 1  # ses_arch_new is 0, ses_arch_old is 1

    active_under_arch = (await fx.client.get(scope + "/ses_1035/locate?archived=true")).json()
    assert active_under_arch["matches_filter"] is False
    assert active_under_arch["conflicting_filters"] == ["archived"]
    assert active_under_arch["index"] == 0

    exec_loc = (
        await fx.client.get(scope + "/ses_exec_active/locate?include_execution=false")
    ).json()
    assert exec_loc["matches_filter"] is False
    assert exec_loc["conflicting_filters"] == ["include_execution"]

    multi_conflict = (
        await fx.client.get(
            scope
            + "/ses_exec_arch/locate?search=no_such_match&archived=false&include_execution=false"
        )
    ).json()
    assert multi_conflict["matches_filter"] is False
    assert multi_conflict["conflicting_filters"] == ["archived", "include_execution", "search"]
    assert multi_conflict["index"] == 0  # updated_at_unix=8000 is first in archived+execution

    # Search match keeps search filter when computing index.
    matched_search = (
        await fx.client.get(scope + "/ses_1040/locate?search=pinned&window_size=1000")
    ).json()
    assert matched_search["matches_filter"] is True
    assert matched_search["conflicting_filters"] == []
    assert matched_search["index"] == 1  # ses_1035 ("Pinned Alpha"), ses_1040 ("Pinned Beta")

    # 4. Missing/deleted/invalid inputs/wrong workspace.
    assert (await fx.client.get(scope + "/ses_del/locate")).status == 404
    assert (await fx.client.get(scope + "/ses_missing/locate")).status == 404
    assert (await fx.client.get("/v1/workspaces/ws_other/sessions/ses_1040/locate")).status == 403
    for bad in ("?window_size=0", "?window_size=1001", "?window_size=abc", f"?search={'x' * 121}"):
        assert (await fx.client.get(scope + "/ses_1040/locate" + bad)).status == 400


async def test_cold_workspace_digest_and_locate_do_not_load_or_lock_and_isolate_corrupt_metadata(
    tmp_path,
):
    fixture = ServerFixture(tmp_path)
    try:

        def prepare():
            folder = tmp_path / "cold-proj"
            folder.mkdir()
            service = fixture.app.workspace_service
            identity = service.confirm(service.resolve(folder))
            registry = fixture.host.context.workspaces
            ctx = registry.get(identity.workspace_id)
            s1 = ctx.api.create_session(
                session_id="ses_cold_1", command_id="cmd_c1"
            ).value.session_id
            s2 = ctx.api.create_session(
                session_id="ses_cold_2", command_id="cmd_c2"
            ).value.session_id
            registry.unload(identity.workspace_id)
            return identity.workspace_id, s1, s2

        cold_wid, s1, s2 = await fixture.on_core(prepare)
        assert cold_wid not in fixture.host.context.workspaces.contexts

        scope = f"/v1/workspaces/{cold_wid}/sessions"
        with WorkspaceWriterLock(fixture.app.data_root, cold_wid):
            list_resp = await fixture.client.get(scope + "?search=&include_order_digest=true")
            assert list_resp.status == 200, list_resp.body
            assert len(list_resp.json()["sessions"]) == 2
            assert isinstance(list_resp.json()["order_digest"], str)

            locate_resp = await fixture.client.get(scope + f"/{s2}/locate?window_size=1")
            assert locate_resp.status == 200, locate_resp.body
            assert locate_resp.json()["found"] is True
            assert locate_resp.json()["session"]["session_id"] == s2
            assert cold_wid not in fixture.host.context.workspaces.contexts

        # Corrupt metadata in cold workspace raises 503 redacted error without degrading to empty.
        secret = "cold-secret-token"
        await fixture.on_core(
            lambda: update_rows(
                fixture,
                "UPDATE sessions SET metadata_json=? WHERE session_id=?",
                ("{" + secret, s1),
            )
        )
        for path in (
            scope + "?search=&include_order_digest=true",
            scope + f"/{s2}/locate",
            scope + f"/{s1}/locate",
        ):
            bad_resp = await fixture.client.get(path)
            assert bad_resp.status == 503, bad_resp.body
            assert secret.encode() not in bad_resp.body
            assert bad_resp.json() == {
                "error": {"code": "unavailable", "message": "Session metadata is invalid"}
            }
    finally:
        fixture.close()


@pytest.mark.parametrize("row_count", [1000, 10000])
async def test_streaming_order_digest_benchmark_bounded_memory(fx, monkeypatch, row_count):
    def seed():
        journal = fx.host.context.journal

        def work(txn):
            ex = txn._backend.executor()
            for idx in range(row_count):
                sid = f"ses_bench_{idx:05d}"
                meta = json.dumps(
                    {
                        "title": f"Benchmark Session {idx} " + ("payload_" * 8),
                        "pinned": idx % 250 == 0,
                        "revision": 1,
                    }
                )
                ex.execute(
                    "INSERT INTO sessions(session_id, workspace_id, lifecycle, health, "
                    "conversation_position, created_at_unix, updated_at_unix, metadata_json) "
                    "VALUES (?, ?, 'active', 'ok', 0, ?, ?, ?)",
                    (sid, fx.workspace_id, 1700000000 + idx, 1700000000 + (idx % 100), meta),
                )

        journal.transact(work)

    await fx.on_core(seed)

    original_consume = SqliteExecutor.consume_batches
    original_execute = SqliteExecutor.execute
    consume_sql_count = 0
    execute_sql_count = 0

    def spy_consume(self, sql, parameters=(), *, batch_size=500, consume):
        nonlocal consume_sql_count
        consume_sql_count += 1
        return original_consume(self, sql, parameters, batch_size=batch_size, consume=consume)

    def spy_execute(self, sql, parameters=()):
        nonlocal execute_sql_count
        if sql.lstrip().upper().startswith(("SELECT", "WITH")):
            execute_sql_count += 1
        return original_execute(self, sql, parameters)

    monkeypatch.setattr(SqliteExecutor, "consume_batches", spy_consume)
    monkeypatch.setattr(SqliteExecutor, "execute", spy_execute)

    def measure():
        journal = fx.host.context.journal
        # Warm up SQLite page cache once before measurement.
        journal.read_snapshot(
            lambda txn: txn.session_directory_order_digest(fx.workspace_id, search="")
        )
        nonlocal consume_sql_count, execute_sql_count
        consume_sql_count = 0
        execute_sql_count = 0
        tracemalloc.start()
        try:
            t0 = time.perf_counter()
            digest = journal.read_snapshot(
                lambda txn: txn.session_directory_order_digest(fx.workspace_id, search="")
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            _current, peak_bytes = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        return digest, elapsed_ms, peak_bytes

    digest, elapsed_ms, peak_bytes = await fx.on_core(measure)
    assert isinstance(digest, str) and len(digest) == 64
    assert consume_sql_count == 1
    assert execute_sql_count == 1  # only the INVALID_SESSION_METADATA_SQL preflight
    # Raw metadata+row payload is ~140+ bytes/row (>1.4 MB for 10k rows); Python heap peak
    # stays O(batch_size=500), well below raw row materialization.
    assert peak_bytes < 256 * 1024
    print(
        f"\n[benchmark rows={row_count}] consume_sql={consume_sql_count} "
        f"preflight_sql={execute_sql_count} latency_ms={elapsed_ms:.2f} "
        f"tracemalloc_peak_bytes={peak_bytes}"
    )

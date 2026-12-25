"""Schema reconciliation must observe the current declarations and every live catalog."""

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from morrow.adapters.state import schema_reconcile
from morrow.adapters.state.operational import OperationalStore
from morrow.core.store import StoreOpenMode

_INDEX = "CREATE INDEX b6_declaration_probe ON turns(session_id)"


def _live_catalog(path):
    with closing(sqlite3.connect(path)) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        indexes = {
            name for (name,) in conn.execute("SELECT name FROM sqlite_schema WHERE type='index'")
        }
        columns = {row[1] for row in conn.execute("PRAGMA table_info(agent_run_model_requests)")}
    return version, indexes, columns


def test_warm_reconciliation_repairs_replaced_current_database(tmp_path):
    store = OperationalStore(tmp_path / "original")
    replacement = OperationalStore(tmp_path / "replacement")
    for candidate in (store, replacement):
        candidate.initialize().close()
    with store.open(StoreOpenMode.READ_WRITE) as original:
        version = original.schema_version
    with closing(sqlite3.connect(replacement.layout.database)) as conn:
        assert (
            next(
                row for row in conn.execute("PRAGMA index_list(turns)") if row[1] == "turns_session"
            )[2]
            == 0
        )
        conn.execute("DROP INDEX turns_session")
        conn.execute("ALTER TABLE agent_run_model_requests DROP COLUMN usage_details_json")
    os.replace(replacement.layout.database, store.layout.database)

    for mode in (StoreOpenMode.READ_ONLY, StoreOpenMode.DIAGNOSE):
        before = store.layout.database.read_bytes()
        store.open(mode).close()
        assert store.layout.database.read_bytes() == before
    old_version, indexes, columns = _live_catalog(store.layout.database)
    assert old_version == version
    assert "turns_session" not in indexes
    assert "usage_details_json" not in columns

    with store.open(StoreOpenMode.READ_WRITE) as reopened:
        assert reopened.schema_version == version
        assert reopened.run_read(lambda db: db.execute("PRAGMA synchronous")) == ((2,),)
    new_version, indexes, columns = _live_catalog(store.layout.database)
    assert new_version == version
    assert "turns_session" in indexes
    assert "usage_details_json" in columns
    assert not list(store.layout.backups_dir.glob("*.sqlite"))


def test_repeated_reconciliation_reuses_only_unchanged_declarations(tmp_path, monkeypatch):
    store = OperationalStore(tmp_path)
    store.initialize().close()
    current = schema_reconcile.CURRENT_SCHEMA_STATEMENTS
    extended = [*current, _INDEX]
    real_connect = sqlite3.connect
    desired_builds = []

    def observe_connect(database, *args, **kwargs):
        if database == ":memory:":
            desired_builds.append(database)
        return real_connect(database, *args, **kwargs)

    # Start with a declaration value distinct from the rest of the test suite.
    monkeypatch.setattr(schema_reconcile, "CURRENT_SCHEMA_STATEMENTS", extended)
    monkeypatch.setattr(sqlite3, "connect", observe_connect)
    with closing(sqlite3.connect(store.layout.database)) as live:
        assert schema_reconcile.reconcile_schema(live, apply=False).pending_changes == (
            "index:b6_declaration_probe",
        )
        assert schema_reconcile.reconcile_schema(live, apply=False).pending_changes == (
            "index:b6_declaration_probe",
        )
        # Mutating the same list and restoring the tuple both change what is expected.
        extended[-1] = "CREATE INDEX b6_declaration_replacement ON turns(session_id)"
        assert schema_reconcile.reconcile_schema(live, apply=False).pending_changes == (
            "index:b6_declaration_replacement",
        )
        monkeypatch.setattr(schema_reconcile, "CURRENT_SCHEMA_STATEMENTS", current)
        assert not schema_reconcile.reconcile_schema(live, apply=False).pending_changes
        extended[-1] = _INDEX
        monkeypatch.setattr(schema_reconcile, "CURRENT_SCHEMA_STATEMENTS", extended)
        assert schema_reconcile.reconcile_schema(live, apply=False).pending_changes == (
            "index:b6_declaration_probe",
        )
    # The original declaration may already be in use elsewhere in the suite.
    assert 2 <= len(desired_builds) <= 3


def test_concurrent_first_write_opens_both_reconcile(tmp_path, monkeypatch):
    stores = [OperationalStore(tmp_path / str(i)) for i in range(2)]
    for store in stores:
        store.initialize().close()
    monkeypatch.setattr(
        schema_reconcile,
        "CURRENT_SCHEMA_STATEMENTS",
        (
            *schema_reconcile.CURRENT_SCHEMA_STATEMENTS,
            "CREATE INDEX b6_concurrent_probe ON turns(session_id)",
        ),
    )
    start = Barrier(len(stores))

    def open_store(store):
        start.wait(timeout=20)
        store.open(StoreOpenMode.READ_WRITE).close()
        return _live_catalog(store.layout.database)[1]

    with ThreadPoolExecutor(max_workers=len(stores)) as executor:
        for indexes in executor.map(open_store, stores, timeout=30):
            assert "b6_concurrent_probe" in indexes


def test_failed_declaration_build_is_retried_for_same_value(tmp_path, monkeypatch):
    store = OperationalStore(tmp_path)
    store.initialize().close()
    added = "CREATE INDEX b6_retry_probe ON turns(session_id)"
    monkeypatch.setattr(
        schema_reconcile,
        "CURRENT_SCHEMA_STATEMENTS",
        (*schema_reconcile.CURRENT_SCHEMA_STATEMENTS, added),
    )
    real_connect = sqlite3.connect
    attempts = []

    class OneBrokenParse(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if sql == added:
                attempts.append(sql)
                if len(attempts) == 1:
                    raise sqlite3.OperationalError("injected declaration parse failure")
            return super().execute(sql, *args, **kwargs)

    def connect(database, *args, **kwargs):
        if database == ":memory:":
            kwargs["factory"] = OneBrokenParse
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect)
    with closing(real_connect(store.layout.database)) as live:
        with pytest.raises(sqlite3.OperationalError, match="injected"):
            schema_reconcile.reconcile_schema(live, apply=False)
        assert schema_reconcile.reconcile_schema(live, apply=False).pending_changes == (
            "index:b6_retry_probe",
        )
    assert len(attempts) == 2

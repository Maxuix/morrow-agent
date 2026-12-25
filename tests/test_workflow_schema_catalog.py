"""Compare executable catalogs against the pre-Phase-6 SQLite definitions."""

import json
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from morrow.adapters.state.schema import CURRENT_SCHEMA_STATEMENTS

_BASELINE = Path(__file__).parent / "fixtures" / "workflow_schema_catalog_3fcd2fcf.json"


def test_current_catalog_matches_ddl():
    statements = CURRENT_SCHEMA_STATEMENTS
    expected = json.loads(_BASELINE.read_text())
    with closing(sqlite3.connect(":memory:")) as db:
        for statement in statements:
            db.execute(statement)
        actual = {
            f"{kind}:{name}": sha256(sql.encode()).hexdigest()
            for kind, name, sql in db.execute(
                "SELECT type, name, sql FROM sqlite_schema WHERE sql IS NOT NULL"
            )
        }
    # CREATE TABLE SQL also covers column order, implicit indexes and foreign keys.
    # CREATE INDEX SQL covers all named indexes, including partial predicates.
    assert actual == expected

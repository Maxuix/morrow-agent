"""Durable targeted node-steering queue (master plan P6.2/P6.4).

The control owner for node steer commands. Entries are idempotent by
``(session_id, client_message_id)``, consumed at-most-once with a single
transactional state flip, and expired — never forwarded — when the target
node completes.
"""

from __future__ import annotations

from datetime import datetime

from morrow.adapters.state.transaction import SqliteJournalBackend
from morrow.core.runtime_control import (
    RUNTIME_CONTROL_MAX_PENDING,
    RUNTIME_CONTROL_TEXT_MAX_CHARS,
    RuntimeControlError,
    RuntimeControlErrorCode,
)

_COLUMNS = (
    "workspace_id, session_id, workflow_run_id, node_run_id, node_id, "
    "graph_revision_id, client_message_id, text, status, created_at_unix, consumed_at_unix"
)


def _unix(value: datetime) -> int:
    return int(value.timestamp())


def _from_unix(value: object) -> datetime | None:
    if value is None:
        return None
    from datetime import UTC

    return datetime.fromtimestamp(int(value), tz=UTC)


def _entry_from_row(row) -> dict:
    keys = (
        "workspace_id",
        "session_id",
        "workflow_run_id",
        "node_run_id",
        "node_id",
        "graph_revision_id",
        "client_message_id",
        "text",
        "status",
        "created_at",
        "consumed_at",
    )
    values = list(row[:9])
    values.append(_from_unix(row[9]))
    values.append(_from_unix(row[10]))
    return dict(zip(keys, values, strict=True))


class SqliteNodeSteerJournal:
    def __init__(self, backend: SqliteJournalBackend) -> None:
        self._backend = backend

    def enqueue(
        self,
        workspace_id: str,
        *,
        session_id: str,
        workflow_run_id: str,
        node_run_id: str,
        node_id: str | None,
        graph_revision_id: str,
        client_message_id: str,
        text: str,
        created_at: datetime,
    ) -> dict:
        if not text.strip() or len(text) > RUNTIME_CONTROL_TEXT_MAX_CHARS:
            raise RuntimeControlError(
                RuntimeControlErrorCode.INVALID,
                "node steer text must contain 1 to 4096 characters",
            )

        def work() -> dict:
            existing = self.get(workspace_id, session_id, client_message_id)
            if existing is not None:
                if (
                    existing["workflow_run_id"] == workflow_run_id
                    and existing["node_run_id"] == node_run_id
                    and existing["graph_revision_id"] == graph_revision_id
                    and existing["text"] == text
                ):
                    return existing
                raise RuntimeControlError(
                    RuntimeControlErrorCode.CONFLICT,
                    "node steer command id conflicts with an existing entry",
                )
            if len(self.pending_batch(workspace_id, session_id)) >= RUNTIME_CONTROL_MAX_PENDING:
                raise RuntimeControlError(
                    RuntimeControlErrorCode.QUEUE_FULL, "node steering queue is full"
                )
            self._backend.executor().execute(
                f"INSERT INTO workflow_node_steers({_COLUMNS}) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, NULL)",
                (
                    workspace_id,
                    session_id,
                    workflow_run_id,
                    node_run_id,
                    node_id,
                    graph_revision_id,
                    client_message_id,
                    text,
                    _unix(created_at),
                ),
            )
            loaded = self.get(workspace_id, session_id, client_message_id)
            if loaded is None:
                raise RuntimeControlError(
                    RuntimeControlErrorCode.NOT_FOUND,
                    "node steer entry could not be read back",
                )
            return loaded

        return self._backend.transact(work)

    def get(self, workspace_id: str, session_id: str, client_message_id: str) -> dict | None:
        row = self._backend.read_one(
            f"SELECT {_COLUMNS} FROM workflow_node_steers "
            "WHERE workspace_id = ? AND session_id = ? AND client_message_id = ?",
            (workspace_id, session_id, client_message_id),
        )
        return _entry_from_row(row) if row is not None else None

    def pending_batch(
        self,
        workspace_id: str,
        session_id: str,
        *,
        workflow_run_id: str | None = None,
        node_run_id: str | None = None,
        graph_revision_id: str | None = None,
        limit: int = RUNTIME_CONTROL_MAX_PENDING,
    ) -> tuple[dict, ...]:
        clauses = ["workspace_id = ?", "session_id = ?", "status = 'pending'"]
        params: list[object] = [workspace_id, session_id]
        if workflow_run_id is not None:
            clauses.append("workflow_run_id = ?")
            params.append(workflow_run_id)
        if node_run_id is not None:
            clauses.append("node_run_id = ?")
            params.append(node_run_id)
        if graph_revision_id is not None:
            clauses.append("graph_revision_id = ?")
            params.append(graph_revision_id)
        # The journal is append-only for a given node. SQLite insertion order
        # breaks ties independently of client-selected opaque command IDs.
        rows = self._backend.read_all(
            f"SELECT {_COLUMNS} FROM workflow_node_steers "
            f"WHERE {' AND '.join(clauses)} "
            "ORDER BY rowid LIMIT ?",
            (*params, limit),
        )
        return tuple(_entry_from_row(row) for row in rows)

    def peek_pending(self, workspace_id, session_id, **scope):
        batch = self.pending_batch(workspace_id, session_id, limit=1, **scope)
        return batch[0] if batch else None

    def consume(
        self,
        workspace_id: str,
        session_id: str,
        client_message_id: str,
        *,
        consumed_at: datetime,
        workflow_run_id: str | None = None,
        node_run_id: str | None = None,
        graph_revision_id: str | None = None,
    ) -> dict | None:
        """At-most-once flip: only a matching pending row moves to consumed."""

        def work() -> dict | None:
            current = self.get(workspace_id, session_id, client_message_id)
            if current is None or current["status"] != "pending":
                return None
            if workflow_run_id is not None and current["workflow_run_id"] != workflow_run_id:
                return None
            if node_run_id is not None and current["node_run_id"] != node_run_id:
                return None
            if graph_revision_id is not None and current["graph_revision_id"] != graph_revision_id:
                return None
            clauses = [
                "workspace_id = ?",
                "session_id = ?",
                "client_message_id = ?",
                "status = 'pending'",
            ]
            params: list[object] = [_unix(consumed_at), workspace_id, session_id, client_message_id]
            if workflow_run_id is not None:
                clauses.append("workflow_run_id = ?")
                params.append(workflow_run_id)
            if node_run_id is not None:
                clauses.append("node_run_id = ?")
                params.append(node_run_id)
            if graph_revision_id is not None:
                clauses.append("graph_revision_id = ?")
                params.append(graph_revision_id)
            rows = self._backend.executor().execute(
                "UPDATE workflow_node_steers SET status = 'consumed', consumed_at_unix = ? "
                f"WHERE {' AND '.join(clauses)} RETURNING client_message_id",
                tuple(params),
            )
            if not rows:
                return None
            return self.get(workspace_id, session_id, client_message_id)

        return self._backend.transact(work)

    def expire_pending(
        self,
        workspace_id: str,
        session_id: str,
        *,
        workflow_run_id: str | None = None,
        node_run_id: str | None = None,
        graph_revision_id: str | None = None,
    ) -> int:
        """Expire leftovers when the target node reaches a terminal state (P6.4)."""

        def work() -> int:
            clauses = ["workspace_id = ?", "session_id = ?", "status = 'pending'"]
            params: list[object] = [workspace_id, session_id]
            if workflow_run_id is not None:
                clauses.append("workflow_run_id = ?")
                params.append(workflow_run_id)
            if node_run_id is not None:
                clauses.append("node_run_id = ?")
                params.append(node_run_id)
            if graph_revision_id is not None:
                clauses.append("graph_revision_id = ?")
                params.append(graph_revision_id)
            rows = self._backend.executor().execute(
                "UPDATE workflow_node_steers SET status = 'expired' "
                f"WHERE {' AND '.join(clauses)} RETURNING client_message_id",
                tuple(params),
            )
            return len(rows)

        return self._backend.transact(work)

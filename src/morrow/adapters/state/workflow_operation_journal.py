"""Durable read/write access to Workflow operation receipts."""

from __future__ import annotations

from morrow.adapters.state.transaction import SqliteJournalBackend
from morrow.core.workflow_operations import WorkflowOperation

_WORKFLOW_OPERATION_KIND = "workflow_operation"


def _row_to_receipt(row):
    try:
        return WorkflowOperation.model_validate_json(str(row[0]))
    except (TypeError, ValueError) as exc:
        raise ValueError("workflow operation receipt is invalid") from exc


class WorkflowOperationJournal:
    def __init__(self, backend: SqliteJournalBackend) -> None:
        self._backend = backend

    def insert(self, receipt) -> None:
        self._backend.executor().execute(
            "INSERT INTO command_receipts(receipt_kind,workspace_id,session_id,receipt_key,"
            "command_id,client_message_id,payload_json,revision,created_at_unix,updated_at_unix) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                _WORKFLOW_OPERATION_KIND,
                receipt.workspace_id,
                receipt.session_id,
                f"{receipt.session_id}:{receipt.command_id}",
                receipt.command_id,
                receipt.client_message_id,
                receipt.model_dump_json(),
                receipt.revision,
                int(receipt.created_at.timestamp()),
                int(receipt.updated_at.timestamp()),
            ),
        )

    def save(self, receipt, *, expected_revision: int) -> None:
        if receipt.revision != expected_revision + 1:
            raise ValueError("workflow operation receipt revision must increment by one")
        rows = self._backend.executor().execute(
            "UPDATE command_receipts SET client_message_id=?, payload_json=?, revision=?, "
            "updated_at_unix=? WHERE receipt_kind=? AND workspace_id=? "
            "AND session_id=? AND receipt_key=? AND revision=? RETURNING revision",
            (
                receipt.client_message_id,
                receipt.model_dump_json(),
                receipt.revision,
                int(receipt.updated_at.timestamp()),
                _WORKFLOW_OPERATION_KIND,
                receipt.workspace_id,
                receipt.session_id,
                f"{receipt.session_id}:{receipt.command_id}",
                expected_revision,
            ),
        )
        if not rows:
            raise ValueError("workflow operation receipt revision changed")

    def get(self, workspace_id: str, session_id: str, command_id: str):
        row = self._backend.read_one(
            "SELECT payload_json FROM command_receipts WHERE receipt_kind=? "
            "AND workspace_id=? AND session_id=? AND receipt_key=?",
            (_WORKFLOW_OPERATION_KIND, workspace_id, session_id, f"{session_id}:{command_id}"),
        )
        return _row_to_receipt(row) if row is not None else None

    def page_position(self, workspace_id, session_id, command_id):
        row = self._backend.read_one(
            "SELECT rowid FROM command_receipts WHERE receipt_kind=? "
            "AND workspace_id=? AND session_id=? AND receipt_key=?",
            (_WORKFLOW_OPERATION_KIND, workspace_id, session_id, f"{session_id}:{command_id}"),
        )
        return row[0] if row is not None else None

    def page(self, workspace_id, session_id, *, before=None, limit):
        cutoff = " AND rowid < ?" if before is not None else ""
        params = (_WORKFLOW_OPERATION_KIND, workspace_id, session_id)
        if before is not None:
            params += (before,)
        rows = self._backend.read_all(
            "SELECT payload_json FROM command_receipts "
            "WHERE receipt_kind=? AND workspace_id=? AND session_id=?"
            f"{cutoff} ORDER BY rowid DESC LIMIT ?",
            (*params, limit + 1),
        )
        items = tuple(_row_to_receipt(row) for row in reversed(rows[:limit]))
        return items, items[0].command_id if len(rows) > limit else None

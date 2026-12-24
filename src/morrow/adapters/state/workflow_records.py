"""Decode a durable Workflow record with the shared storage error contract."""

from morrow.core.store import StorageError, StorageErrorCode


def load_workflow_record(backend, model, sql, parameters):
    row = backend.read_one(sql, parameters)
    if row is None:
        return None
    try:
        return model.model_validate_json(row[0])
    except ValueError:
        raise StorageError(StorageErrorCode.NEEDS_REPAIR, "Workflow record is corrupt") from None

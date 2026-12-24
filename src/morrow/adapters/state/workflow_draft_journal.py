"""Persistence for editable Workflow drafts and their version history."""

import json

from morrow.adapters.state.workflow_records import load_workflow_record
from morrow.core.execution import StaleRowVersionError
from morrow.core.store import StorageError, StorageErrorCode
from morrow.core.workflows.definitions import WorkflowDefinitionHead
from morrow.core.workflows.drafts import WorkflowDraft


class SqliteWorkflowDraftJournal:
    def __init__(self, backend, planning):
        self.backend = backend
        self.planning = planning

    def get_draft(self, workspace_id, draft_id):
        value = load_workflow_record(
            self.backend,
            WorkflowDraft,
            "SELECT body_json FROM workflow_drafts WHERE workspace_id=? AND draft_id=?",
            (workspace_id, draft_id),
        )
        if value is not None and (value.workspace_id, value.draft_id) != (
            workspace_id,
            draft_id,
        ):
            raise StorageError(StorageErrorCode.NEEDS_REPAIR, "Workflow Draft identity mismatch")
        return value

    def list_drafts(self, workspace_id):
        rows = self.backend.read_all(
            "SELECT draft_id FROM workflow_drafts WHERE workspace_id=? "
            "ORDER BY updated_at_unix DESC, draft_id",
            (workspace_id,),
        )
        return tuple(self.get_draft(workspace_id, str(row[0])) for row in rows)

    def is_plan(self, workspace_id, draft_id):
        return (
            self.backend.read_one(
                "SELECT 1 FROM workflow_planning_bindings WHERE workspace_id=? AND current_draft_id=? LIMIT 1",
                (workspace_id, draft_id),
            )
            is not None
        )

    def draft_page(self, workspace_id, *, after=None, limit=100):
        rows = self.backend.read_all(
            "SELECT d.draft_id,d.body_json FROM workflow_drafts d "
            "WHERE d.workspace_id=? AND d.draft_id>? AND NOT EXISTS ("
            "SELECT 1 FROM workflow_planning_bindings b WHERE b.workspace_id=d.workspace_id "
            "AND b.current_draft_id=d.draft_id) ORDER BY d.draft_id LIMIT ?",
            (workspace_id, after or "", limit),
        )
        values = []
        for key, body in rows:
            try:
                draft = WorkflowDraft.model_validate_json(body)
                if (draft.workspace_id, draft.draft_id) != (workspace_id, key):
                    raise ValueError
            except ValueError:
                raise StorageError(
                    StorageErrorCode.NEEDS_REPAIR, "Workflow Draft is corrupt"
                ) from None
            values.append(draft)
        return tuple(values)

    def page_heads(self, workspace_id, drafts):
        definitions = sorted({d.source.workflow_definition_id for d in drafts})
        agents = sorted(
            {n.agent_definition_ref.definition_id for d in drafts for n in d.source.nodes}
        )
        heads = {}
        for key, body in self.backend.read_all(
            "SELECT workflow_definition_id,body_json FROM workflow_definition_heads "
            "WHERE workspace_id=? AND workflow_definition_id IN (SELECT value FROM json_each(?))",
            (workspace_id, json.dumps(definitions)),
        ):
            try:
                head = WorkflowDefinitionHead.model_validate_json(body)
                if (head.workspace_id, head.workflow_definition_id) != (workspace_id, key):
                    raise ValueError
            except ValueError:
                raise StorageError(
                    StorageErrorCode.NEEDS_REPAIR, "Workflow head is corrupt"
                ) from None
            heads[key] = head
        versions = dict(
            self.backend.read_all(
                "SELECT definition_id,version_id FROM agent_definition_heads WHERE workspace_id=? "
                "AND definition_id IN (SELECT value FROM json_each(?))",
                (workspace_id, json.dumps(agents)),
            )
        )
        return heads, versions

    def _draft_history(self, value):
        from morrow.core.domain import canonical_json_bytes, sha256_digest
        from morrow.core.workflows.planning import DraftVersion

        previous = self.planning.version(value.workspace_id, value.draft_id, value.row_version - 1)
        return DraftVersion(
            workspace_id=value.workspace_id,
            draft_id=value.draft_id,
            version=value.row_version,
            source=value.source,
            source_hash=value.source_hash,
            node_metadata=previous.node_metadata if previous else {},
            execution_selections=previous.execution_selections if previous else {},
            created_from="manual_edit",
            command_id=f"cmd_{value.draft_id}_{value.row_version}",
            validation_digest=sha256_digest(
                canonical_json_bytes([(d.severity, d.code, d.node_id) for d in value.diagnostics])
            ),
            created_at=value.updated_at,
        )

    def create_draft(self, value: WorkflowDraft, *, history=None):
        def work():
            if value.row_version != 1 or self.get_draft(value.workspace_id, value.draft_id):
                raise ValueError("Workflow Draft already exists")
            self.backend.executor().execute(
                "INSERT INTO workflow_drafts VALUES(?,?,?,?,?,?,?,?)",
                (
                    value.draft_id,
                    value.workspace_id,
                    value.source.workflow_definition_id,
                    value.status.value,
                    value.row_version,
                    value.model_dump_json(),
                    int(value.created_at.timestamp()),
                    int(value.updated_at.timestamp()),
                ),
            )
            self.planning.append_version(history or self._draft_history(value))
            return value

        return self.backend.transact(work)

    def save_draft(self, value: WorkflowDraft, *, expected_row_version: int, history=None):
        def work():
            current = self.get_draft(value.workspace_id, value.draft_id)
            if current is None:
                raise ValueError("Workflow Draft is missing")
            if current.row_version != expected_row_version:
                raise StaleRowVersionError("stale Workflow Draft row version")
            if value.row_version != expected_row_version + 1:
                raise ValueError("Workflow Draft row version must advance once")
            if (
                value.workspace_id != current.workspace_id
                or value.draft_id != current.draft_id
                or value.created_at != current.created_at
            ):
                raise ValueError("Workflow Draft identity is immutable")
            self.backend.executor().execute(
                "UPDATE workflow_drafts SET workflow_definition_id=?, status=?, row_version=?, "
                "body_json=?, updated_at_unix=? WHERE workspace_id=? AND draft_id=?",
                (
                    value.source.workflow_definition_id,
                    value.status.value,
                    value.row_version,
                    value.model_dump_json(),
                    int(value.updated_at.timestamp()),
                    value.workspace_id,
                    value.draft_id,
                ),
            )
            self.planning.append_version(history or self._draft_history(value))
            return value

        return self.backend.transact(work)

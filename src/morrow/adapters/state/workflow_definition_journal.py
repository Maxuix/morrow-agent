"""Persistence for immutable Workflow revisions and published heads."""

import json

from morrow.adapters.state.workflow_records import load_workflow_record
from morrow.core.domain import TaskRunPurpose
from morrow.core.store import StorageError, StorageErrorCode
from morrow.core.workflows.definitions import (
    WorkflowDefinitionHead,
    WorkflowRevision,
    WorkflowRevisionRevocation,
)


class SqliteWorkflowDefinitionJournal:
    def __init__(self, backend, planning, *, get_agent_version, get_task):
        self.backend = backend
        self.planning = planning
        self.get_agent_version = get_agent_version
        self.get_task = get_task

    def get_revision(self, workspace_id, revision_id):
        value = load_workflow_record(
            self.backend,
            WorkflowRevision,
            "SELECT body_json FROM workflow_revisions WHERE workspace_id=? AND workflow_revision_id=?",
            (workspace_id, revision_id),
        )
        if value is not None and (value.workspace_id, value.workflow_revision_id) != (
            workspace_id,
            revision_id,
        ):
            raise StorageError(StorageErrorCode.NEEDS_REPAIR, "Workflow revision identity mismatch")
        return value

    def get_published_revision(self, workspace_id, revision_id):
        return load_workflow_record(
            self.backend,
            WorkflowRevision,
            "SELECT body_json FROM workflow_revisions WHERE workspace_id=? "
            "AND workflow_revision_id=? AND revision>0",
            (workspace_id, revision_id),
        )

    def list_revisions(self, workspace_id):
        rows = self.backend.read_all(
            "SELECT workflow_revision_id FROM workflow_revisions "
            "WHERE workspace_id=? AND revision > 0 "
            "ORDER BY workflow_definition_id, revision",
            (workspace_id,),
        )
        return tuple(self.get_revision(workspace_id, row[0]) for row in rows)

    def definition_page(self, workspace_id, source_ids, *, after, limit):
        rows = self.backend.read_all(
            "WITH ids AS (SELECT workflow_definition_id AS id FROM workflow_revisions "
            "WHERE workspace_id=? AND revision>0 UNION SELECT value FROM json_each(?)), "
            "page AS (SELECT id FROM ids WHERE id>? ORDER BY id LIMIT ?) "
            "SELECT page.id,h.body_json,v.body_json,r.body_json FROM page "
            "LEFT JOIN workflow_definition_heads h ON h.workspace_id=? AND h.workflow_definition_id=page.id "
            "LEFT JOIN workflow_revisions v ON v.workspace_id=h.workspace_id "
            "AND v.workflow_revision_id=h.workflow_revision_id "
            "LEFT JOIN workflow_revision_revocations r ON r.workflow_revision_id=v.workflow_revision_id "
            "ORDER BY page.id",
            (workspace_id, json.dumps(sorted(source_ids)), after or "", limit, workspace_id),
        )
        return tuple(
            (
                identity,
                WorkflowDefinitionHead.model_validate_json(head) if head is not None else None,
                WorkflowRevision.model_validate_json(revision) if revision is not None else None,
                WorkflowRevisionRevocation.model_validate_json(revoke)
                if revoke is not None
                else None,
            )
            for identity, head, revision, revoke in rows
        )

    def published_revision_page(self, workspace_id, *, definition_id, after, limit):
        scope = " AND v.workflow_definition_id=?" if definition_id is not None else ""
        parameters = (workspace_id, after or "")
        if definition_id is not None:
            parameters += (definition_id,)
        rows = self.backend.read_all(
            "SELECT v.body_json,r.body_json FROM workflow_revisions v "
            "LEFT JOIN workflow_revision_revocations r USING(workflow_revision_id) "
            "WHERE v.workspace_id=? AND v.revision>0 AND v.workflow_revision_id>?"
            + scope
            + " ORDER BY v.workflow_revision_id LIMIT ?",
            (*parameters, limit),
        )
        return tuple(
            (
                WorkflowRevision.model_validate_json(body),
                WorkflowRevisionRevocation.model_validate_json(revoke)
                if revoke is not None
                else None,
            )
            for body, revoke in rows
        )

    def get_head(self, workspace_id, definition_id):
        return load_workflow_record(
            self.backend,
            WorkflowDefinitionHead,
            "SELECT body_json FROM workflow_definition_heads WHERE workspace_id=? AND workflow_definition_id=?",
            (workspace_id, definition_id),
        )

    def store_compiled_revision(
        self, revision: WorkflowRevision, head: WorkflowDefinitionHead, *, expected_row_version
    ):
        """Atomic persistence seam reserved for WorkflowCompilationService (Subplan 3)."""

        def work():
            current = self.get_head(revision.workspace_id, revision.workflow_definition_id)
            if (current.row_version if current else 0) != expected_row_version:
                raise ValueError("Workflow head revision conflict")
            if (
                head.workspace_id,
                head.workflow_definition_id,
                head.workflow_revision_id,
                head.row_version,
            ) != (
                revision.workspace_id,
                revision.workflow_definition_id,
                revision.workflow_revision_id,
                expected_row_version + 1,
            ):
                raise ValueError("Workflow head does not match compiled revision")
            if (head.source_revision, head.source_hash) != (
                revision.source_revision,
                revision.source_hash,
            ):
                raise ValueError("Workflow head source evidence mismatch")
            prior = (
                self.get_revision(revision.workspace_id, current.workflow_revision_id)
                if current
                else None
            )
            if revision.revision != (
                prior.revision + 1 if prior else 1
            ) or revision.parent_workflow_revision_id != (
                prior.workflow_revision_id if prior else None
            ):
                raise ValueError("Workflow revision lineage mismatch")
            if current and head.enabled != current.enabled:
                raise ValueError("publication must preserve the enabled flag")
            for node in revision.nodes:
                ref = node.agent_definition_ref
                agent = self.get_agent_version(revision.workspace_id, ref.version_id)
                if agent is None or (agent.source.definition_id, agent.content_hash) != (
                    ref.definition_id,
                    ref.content_hash,
                ):
                    raise ValueError("Workflow Agent version reference mismatch")
            sql = self.backend.executor()
            sql.execute(
                "INSERT INTO workflow_revisions VALUES(?,?,?,?,?,?)",
                (
                    revision.workflow_revision_id,
                    revision.workspace_id,
                    revision.workflow_definition_id,
                    revision.revision,
                    revision.content_hash,
                    revision.model_dump_json(),
                ),
            )
            for node in revision.nodes:
                sql.execute(
                    "INSERT INTO workflow_revision_nodes VALUES(?,?,?)",
                    (
                        revision.workflow_revision_id,
                        node.node_id,
                        node.agent_definition_ref.version_id,
                    ),
                )
            self._put_head(head)
            return revision

        return self.backend.transact(work)

    def get_task_plan_provenance(self, workspace_id, revision_id):
        return self.planning.provenance(workspace_id, revision_id)

    def store_detached_revision(
        self, revision: WorkflowRevision, *, provenance=None, execution_session_id=None
    ):
        """Store one run-local immutable Revision without moving a Definition head.

        Parentless Revisions are task-plan initials: they require verified
        provenance in the same transaction. Continuations keep the existing
        parent-lineage check and never carry provenance.
        """

        def work():
            candidate = revision
            existing = self.get_revision(candidate.workspace_id, candidate.workflow_revision_id)
            if existing is not None:
                if existing != candidate.model_copy(update={"revision": existing.revision}):
                    raise ValueError("detached Workflow revision identifier conflict")
                stored_origin = self.get_task_plan_provenance(
                    existing.workspace_id, existing.workflow_revision_id
                )
                if provenance is not None:
                    if stored_origin is None or stored_origin != provenance:
                        raise ValueError("detached Workflow revision identifier conflict")
                elif stored_origin is not None or existing.parent_workflow_revision_id is None:
                    raise ValueError("detached Workflow revision lineage mismatch")
                return existing
            parent = (
                self.get_revision(candidate.workspace_id, candidate.parent_workflow_revision_id)
                if candidate.parent_workflow_revision_id
                else None
            )
            if candidate.parent_workflow_revision_id:
                if (
                    provenance is not None
                    or parent is None
                    or parent.workflow_definition_id != candidate.workflow_definition_id
                    or candidate.revision >= 0
                ):
                    raise ValueError("detached Workflow revision lineage mismatch")
            else:
                self._require_task_plan_origin(
                    candidate, provenance, execution_session_id=execution_session_id
                )
            for node in candidate.nodes:
                ref = node.agent_definition_ref
                agent = self.get_agent_version(candidate.workspace_id, ref.version_id)
                if agent is None or (agent.source.definition_id, agent.content_hash) != (
                    ref.definition_id,
                    ref.content_hash,
                ):
                    raise ValueError("Workflow Agent version reference mismatch")
            sql = self.backend.executor()
            row = self.backend.read_one(
                "SELECT MIN(revision) FROM workflow_revisions "
                "WHERE workspace_id=? AND workflow_definition_id=? AND revision < 0",
                (candidate.workspace_id, candidate.workflow_definition_id),
            )
            assigned_revision = int(row[0]) - 1 if row is not None and row[0] is not None else -1
            stored = candidate.model_copy(update={"revision": assigned_revision})
            sql.execute(
                "INSERT INTO workflow_revisions VALUES(?,?,?,?,?,?)",
                (
                    stored.workflow_revision_id,
                    stored.workspace_id,
                    stored.workflow_definition_id,
                    stored.revision,
                    stored.content_hash,
                    stored.model_dump_json(),
                ),
            )
            for node in stored.nodes:
                sql.execute(
                    "INSERT INTO workflow_revision_nodes VALUES(?,?,?)",
                    (
                        stored.workflow_revision_id,
                        node.node_id,
                        node.agent_definition_ref.version_id,
                    ),
                )
            if provenance is not None:
                sql.execute(
                    "INSERT INTO workflow_task_plan_provenance VALUES(?,?,?,?,?,?)",
                    (
                        provenance.workspace_id,
                        provenance.workflow_revision_id,
                        provenance.planning_binding_id,
                        provenance.plan_decision_id,
                        provenance.origin,
                        provenance.model_dump_json(),
                    ),
                )
            return stored

        return self.backend.transact(work)

    def _require_task_plan_origin(self, candidate, provenance, *, execution_session_id):
        from morrow.core.workflows.planning import TASK_PLAN_DEFINITION_PREFIX

        if (
            provenance is None
            or candidate.revision >= 0
            or not candidate.workflow_definition_id.startswith(TASK_PLAN_DEFINITION_PREFIX)
            or provenance.workspace_id != candidate.workspace_id
            or provenance.workflow_revision_id != candidate.workflow_revision_id
        ):
            raise ValueError("detached Workflow revision lineage mismatch")
        if self.get_head(candidate.workspace_id, candidate.workflow_definition_id) is not None:
            raise ValueError("task-plan revision must not occupy a Definition head")
        binding = self.planning.get_binding(candidate.workspace_id, provenance.planning_binding_id)
        decision = self.planning.decision(candidate.workspace_id, provenance.plan_decision_id)
        version = self.planning.version(
            candidate.workspace_id, provenance.draft_id, provenance.draft_version
        )
        root = self.get_task(candidate.workspace_id, provenance.root_task_run_id)
        expected_mode = "repair" if provenance.origin == "repair" else "initial"
        if (
            binding is None
            or binding.status != "active"
            or binding.mode != expected_mode
            or binding.current_draft_id != provenance.draft_id
            or decision is None
            or decision.decision != "start"
            or decision.command_id != provenance.command_id
            or decision.session_id != binding.session_id
            or decision.draft_id != provenance.draft_id
            or decision.draft_version != provenance.draft_version
            or version is None
            or {item.node_id for item in provenance.frozen_selections}
            != {node.node_id for node in candidate.nodes}
            or root is None
            or root.purpose is not TaskRunPurpose.USER
            or root.session_id != (execution_session_id or binding.session_id)
        ):
            raise ValueError("detached Workflow revision lineage mismatch")

    def _put_head(self, head):
        self.backend.executor().execute(
            "INSERT INTO workflow_definition_heads VALUES(?,?,?,?) ON CONFLICT(workspace_id, workflow_definition_id) "
            "DO UPDATE SET workflow_revision_id=excluded.workflow_revision_id, body_json=excluded.body_json",
            (
                head.workspace_id,
                head.workflow_definition_id,
                head.workflow_revision_id,
                head.model_dump_json(),
            ),
        )

    def set_enabled(self, workspace_id, definition_id, *, enabled: bool, expected_row_version):
        def work():
            current = self.get_head(workspace_id, definition_id)
            if (
                current is None
                or current.row_version != expected_row_version
                or type(enabled) is not bool
            ):
                raise ValueError("Workflow head revision conflict")
            value = current.model_copy(
                update={"enabled": enabled, "row_version": current.row_version + 1}
            )
            self._put_head(value)
            return value

        return self.backend.transact(work)

    def get_revocation(self, workspace_id, revision_id):
        return load_workflow_record(
            self.backend,
            WorkflowRevisionRevocation,
            "SELECT r.body_json FROM workflow_revision_revocations r JOIN workflow_revisions v USING(workflow_revision_id) "
            "WHERE v.workspace_id=? AND v.workflow_revision_id=?",
            (workspace_id, revision_id),
        )

    def put_revocation(self, value: WorkflowRevisionRevocation):
        def work():
            if self.get_revision(value.workspace_id, value.workflow_revision_id) is None:
                raise ValueError("Workflow revision missing")
            current = self.get_revocation(value.workspace_id, value.workflow_revision_id)
            if current == value:
                return current
            if current is not None:
                raise ValueError("Workflow revocation is one-way and immutable")
            self.backend.executor().execute(
                "INSERT INTO workflow_revision_revocations VALUES(?,?)",
                (
                    value.workflow_revision_id,
                    value.model_dump_json(),
                ),
            )
            return value

        return self.backend.transact(work)

    def publication(self, workspace_id, command_id):
        return self.backend.read_one(
            "SELECT request_hash, workflow_revision_id, diagnostics_json FROM workflow_publications "
            "WHERE workspace_id=? AND command_id=?",
            (workspace_id, command_id),
        )

    def put_publication(self, workspace_id, command_id, request_hash, revision_id, diagnostics=()):
        if self.get_revision(workspace_id, revision_id) is None:
            raise ValueError("Workflow publication scope mismatch")
        self.backend.executor().execute(
            "INSERT INTO workflow_publications"
            "(workspace_id, command_id, request_hash, workflow_revision_id, diagnostics_json) "
            "VALUES(?,?,?,?,?)",
            (workspace_id, command_id, request_hash, revision_id, json.dumps(diagnostics)),
        )

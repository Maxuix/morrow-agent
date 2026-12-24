"""Compose the Workflow aggregates on the same operational transaction backend."""

from morrow.adapters.state.execution_pause_journal import SqliteExecutionPauseJournal
from morrow.adapters.state.planning_journal import SqlitePlanningJournal
from morrow.adapters.state.workflow_definition_journal import SqliteWorkflowDefinitionJournal
from morrow.adapters.state.workflow_draft_journal import SqliteWorkflowDraftJournal
from morrow.adapters.state.workflow_run_journal import SqliteWorkflowRunJournal


class SqliteWorkflowJournal(SqliteWorkflowRunJournal):
    """Stable entry point for cross-aggregate callers on the shared transaction."""

    def __init__(
        self,
        backend,
        *,
        get_task,
        get_artifact,
        get_agent_version,
        get_agent_run,
        get_permission_snapshot,
    ):
        self.backend = backend
        self.planning = SqlitePlanningJournal(self)
        self.execution_pause = SqliteExecutionPauseJournal(backend)
        self.definitions = SqliteWorkflowDefinitionJournal(
            backend,
            self.planning,
            get_agent_version=get_agent_version,
            get_task=get_task,
        )
        self.drafts = SqliteWorkflowDraftJournal(backend, self.planning)
        super().__init__(
            backend,
            get_task=get_task,
            get_artifact=get_artifact,
            get_revision=self.definitions.get_revision,
            get_agent_run=get_agent_run,
            get_permission_snapshot=get_permission_snapshot,
        )

        # Existing command boundaries cross aggregates within the same transaction.
        self.get_published_revision = self.definitions.get_published_revision
        self.list_revisions = self.definitions.list_revisions
        self.definition_page = self.definitions.definition_page
        self.published_revision_page = self.definitions.published_revision_page
        self.get_head = self.definitions.get_head
        self.store_compiled_revision = self.definitions.store_compiled_revision
        self.get_task_plan_provenance = self.definitions.get_task_plan_provenance
        self.store_detached_revision = self.definitions.store_detached_revision
        self.set_enabled = self.definitions.set_enabled
        self.get_revocation = self.definitions.get_revocation
        self.put_revocation = self.definitions.put_revocation
        self.publication = self.definitions.publication
        self.put_publication = self.definitions.put_publication
        self.get_draft = self.drafts.get_draft
        self.list_drafts = self.drafts.list_drafts
        self.draft_page = self.drafts.draft_page
        self.create_draft = self.drafts.create_draft
        self.save_draft = self.drafts.save_draft

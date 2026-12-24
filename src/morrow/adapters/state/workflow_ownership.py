"""One ordinary-entry guard shared by Task and Turn repositories."""

from morrow.core.domain import TaskRunPurpose
from morrow.core.store import StorageError, StorageErrorCode

# These runs still own their root task and admitted node conversations.
ACTIVE_WORKFLOW_RUN_STATUSES = ("queued", "running", "blocked", "draining", "paused")
ACTIVE_WORKFLOW_RUN_PLACEHOLDERS = "(" + ",".join("?" for _ in ACTIVE_WORKFLOW_RUN_STATUSES) + ")"

VISIBLE_SESSION_SQL = (
    "AND NOT (EXISTS (SELECT 1 FROM task_runs wt WHERE wt.workspace_id={alias}.workspace_id "
    "AND wt.session_id={alias}.session_id AND wt.purpose='workflow_node') "
    "AND NOT EXISTS (SELECT 1 FROM task_runs ut WHERE ut.workspace_id={alias}.workspace_id "
    "AND ut.session_id={alias}.session_id AND ut.purpose='user')) "
    "AND NOT EXISTS (SELECT 1 FROM workflow_runs wr JOIN task_runs rt "
    "ON rt.workspace_id=wr.workspace_id AND rt.task_run_id=wr.root_task_run_id "
    "WHERE wr.workspace_id={alias}.workspace_id AND rt.session_id={alias}.session_id "
    "AND wr.origin_session_id<>rt.session_id) "
)


def require_user_task(backend, task):
    owned = task.purpose == TaskRunPurpose.WORKFLOW_NODE
    if not owned:
        owned = (
            backend.read_one(
                "SELECT 1 FROM workflow_runs WHERE workspace_id=? AND root_task_run_id=? "
                f"AND status IN {ACTIVE_WORKFLOW_RUN_PLACEHOLDERS}",
                (task.workspace_id, task.task_run_id, *ACTIVE_WORKFLOW_RUN_STATUSES),
            )
            is not None
        )
    if owned:
        raise StorageError(StorageErrorCode.UNAVAILABLE, "Task is owned by Workflow lifecycle")

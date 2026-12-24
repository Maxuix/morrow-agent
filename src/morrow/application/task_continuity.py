"""Read the durable chat continuation safe point."""


def chat_continuation_point(journal, workspace_id, session_id):
    point = journal.workflows.execution_pause.latest_pause_point(
        workspace_id, owner="chat_turn", owner_id=session_id
    )
    if (
        point is None
        or point.cancelled_at is not None
        or point.fact.lifecycle != "suspended"
        or point.safety is None
    ):
        return None
    task = journal.get_task_run(workspace_id, point.safety.task_run_id or "")
    if task is None or task.status.value != "open":
        return None
    return point

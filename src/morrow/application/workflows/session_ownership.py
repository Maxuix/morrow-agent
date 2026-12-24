"""Session ownership resolution across the workflow execution chain.

One resolver answers "which workflow, node and root conversation does this
Session belong to" from durable relations only: ``NodeRun.
conversation_session_id`` for isolated node conversations,
``WorkflowRun.root_task_run_id`` joined to ``task_runs`` for root sessions,
and ``workflow_task_plan_provenance`` for the frozen planning context of a
run. Missing relations are reported as explicit issues; the resolver never
substitutes a "nearest" workflow.
"""

from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.domain import TaskRunPurpose

_DIRECT_PLAN = {
    "mode": "direct",
    "origin": None,
    "planning_binding_id": None,
    "draft_id": None,
    "draft_version": None,
}


def run_origin_session(run, root_session_id):
    return (run.origin_session_id or root_session_id) if root_session_id is not None else None


class SessionWorkflowOwnership:
    """Resolves Session -> NodeRun -> WorkflowRun -> root Task -> root Session."""

    def __init__(self, journal, workspace_id):
        self.journal = journal
        self.workspace_id = workspace_id

    def for_run(self, run_id):
        run = self.journal.workflows.get_run(self.workspace_id, run_id)
        if run is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Workflow run is missing")
        root = self.journal.get_task_run(self.workspace_id, run.root_task_run_id)
        if root is None or root.purpose is not TaskRunPurpose.USER:
            raise ApplicationError(ApplicationErrorCode.NEEDS_RECOVERY, "Workflow root is missing")
        return {
            "run": run,
            "origin_session_id": run_origin_session(run, root.session_id),
            "execution_session_id": root.session_id,
            "root_task_run_id": root.task_run_id,
            "root_task": root,
        }

    def root_sessions_for_runs(self, runs):
        return self.journal.workflows.root_sessions_for_tasks(
            self.workspace_id, {run.root_task_run_id for run in runs}
        )

    def origins_for_runs(self, runs):
        roots = self.root_sessions_for_runs(runs)
        return {
            run.workflow_run_id: run_origin_session(run, roots.get(run.root_task_run_id))
            for run in runs
        }

    def acceptance_candidates(self, session_id, *, returned=False):
        return self.journal.acceptance_candidates(self.workspace_id, session_id, returned=returned)

    def runs_for_session(self, session_id):
        """Explicitly owned runs, including roots of legacy invoking sessions."""
        workflows = self.journal.workflows
        runs = (
            *workflows.runs_for_root_session(self.workspace_id, session_id),
            *workflows.runs_for_origin_session(self.workspace_id, session_id),
        )
        return tuple({run.workflow_run_id: run for run in runs}.values())

    def origin_for_task(self, task):
        if task.purpose is TaskRunPurpose.WORKFLOW_NODE:
            for node in self.journal.workflows.nodes_for_conversation_session(
                self.workspace_id, task.session_id
            ):
                if node.leaf_task_run_id == task.task_run_id:
                    return self.for_run(node.workflow_run_id)["origin_session_id"]
        else:
            for run in self.journal.workflows.runs_for_root_session(
                self.workspace_id, task.session_id
            ):
                if run.root_task_run_id == task.task_run_id and run.origin_session_id is not None:
                    return run.origin_session_id
        return task.session_id

    def session_boundary_error(self, session_id):
        """Shared precondition for forking or archiving user conversations."""
        if not self.journal.is_user_session(self.workspace_id, session_id):
            return "Workflow execution Sessions cannot be forked or archived"
        workflows = self.journal.workflows
        if workflows.has_active_origin_run(
            self.workspace_id, session_id
        ) or workflows.has_active_root_run(self.workspace_id, session_id):
            return "Session has an active Workflow run"
        return None

    def resolve(self, session_id) -> dict:
        if self.journal.get_session(self.workspace_id, session_id) is None:
            raise ApplicationError(ApplicationErrorCode.NOT_FOUND, "Session is missing")
        context = {
            "session_id": session_id,
            "role": "plain",
            "issues": [],
            "node_run_id": None,
            "node_id": None,
            "node_status": None,
            "node_attempt": None,
            "workflow_run_id": None,
            "workflow_status": None,
            "root_task_run_id": None,
            "root_session_id": None,
            "origin_session_id": None,
            "plan": None,
        }
        isolated = []
        rooted_here = False
        for node in self.journal.workflows.nodes_for_conversation_session(
            self.workspace_id, session_id
        ):
            run = self.journal.workflows.get_run(self.workspace_id, node.workflow_run_id)
            if run is None:
                context["issues"].append("run_missing:" + node.workflow_run_id)
                isolated.append(node)
                continue
            root = self.journal.get_task_run(self.workspace_id, run.root_task_run_id)
            if root is not None and root.session_id == session_id:
                # An invoking_session node drives on the root Session itself;
                # that is root ownership, not an isolated execution detail.
                rooted_here = True
                continue
            if root is None:
                context["issues"].append("root_task_missing:" + run.root_task_run_id)
            isolated.append(node)
        if isolated:
            return self._node_context(context, isolated[-1])
        if rooted_here or self.journal.workflows.runs_for_root_session(
            self.workspace_id, session_id
        ):
            context["role"] = "root"
            context["origin_session_id"] = (
                self.journal.workflows.execution_origin(self.workspace_id, session_id) or session_id
            )
            if context["origin_session_id"] != session_id:
                context["root_session_id"] = session_id
        return context

    def _node_context(self, context, node) -> dict:
        run = self.journal.workflows.get_run(self.workspace_id, node.workflow_run_id)
        context.update(
            role="node",
            node_run_id=node.node_run_id,
            node_id=node.node_id,
            node_status=node.status.value,
            node_attempt=node.attempt,
        )
        if run is None:
            context["plan"] = None
            return context
        context.update(
            workflow_run_id=run.workflow_run_id,
            workflow_status=run.status.value,
            root_task_run_id=run.root_task_run_id,
        )
        root = self.journal.get_task_run(self.workspace_id, run.root_task_run_id)
        if root is not None:
            context["root_session_id"] = root.session_id
            context["origin_session_id"] = run_origin_session(run, root.session_id)
        context["plan"] = self._plan_context(run.workflow_revision_id)
        return context

    def _plan_context(self, revision_id):
        provenance = self.journal.workflows.get_task_plan_provenance(self.workspace_id, revision_id)
        if provenance is None:
            return dict(_DIRECT_PLAN)
        return {
            "mode": "frozen",
            "origin": provenance.origin,
            "planning_binding_id": provenance.planning_binding_id,
            "draft_id": provenance.draft_id,
            "draft_version": provenance.draft_version,
        }

"""Read immutable execution settings from the decision that owns a revision."""

from morrow.core.application import ApplicationError, ApplicationErrorCode


def revision_selections(journal, revision):
    workflows = journal.workflows
    ws = revision.workspace_id
    # Direct editor patches carry model overrides but no generation settings.
    # Trace only identities preserved at every hop, never a removed/re-added node.
    retained = {n.node_id: (n.agent_definition_ref, n.resolved_model_ref) for n in revision.nodes}
    seen = set()
    while retained:
        identity = revision.workflow_revision_id
        if identity in seen:
            raise ApplicationError(ApplicationErrorCode.NEEDS_RECOVERY, "Cyclic revision history")
        seen.add(identity)
        origin = workflows.get_task_plan_provenance(ws, identity)
        if origin is not None:
            selections = origin.frozen_selections
            break
        parent_id = revision.parent_workflow_revision_id
        if parent_id is None:
            return ()
        decision = workflows.planning.decision_command(ws, revision.created_by)
        if decision and decision.decision == "accept_change":
            selections = _verified_change(workflows, revision, decision)
            break
        revision = workflows.get_revision(ws, parent_id)
        if revision is None:
            raise ApplicationError(ApplicationErrorCode.NEEDS_RECOVERY, "Missing parent revision")
        retained = {
            n.node_id: retained[n.node_id]
            for n in revision.nodes
            if retained.get(n.node_id) == (n.agent_definition_ref, n.resolved_model_ref)
        }
    else:
        return ()
    return tuple(item for item in selections if item.node_id in retained)


def _verified_change(workflows, revision, decision):
    ws = revision.workspace_id
    child = workflows.get_run(ws, decision.result_id)
    if child is None or child.workflow_revision_id != revision.workflow_revision_id:
        raise ApplicationError(
            ApplicationErrorCode.NEEDS_RECOVERY, "Change decision does not own this revision"
        )
    nodes = {n.node_id: n for n in revision.nodes}
    if set(nodes) != {item.node_id for item in decision.frozen_selections}:
        raise ApplicationError(
            ApplicationErrorCode.NEEDS_RECOVERY, "Incomplete change execution settings"
        )
    for item in decision.frozen_selections:
        node = nodes[item.node_id]
        ref = node.agent_definition_ref
        if (ref.version_id, ref.content_hash, node.resolved_model_ref) != (
            item.version_id,
            item.content_hash,
            item.resolved_model,
        ):
            raise ApplicationError(
                ApplicationErrorCode.NEEDS_RECOVERY, "Change execution settings mismatch"
            )
    return decision.frozen_selections

"""Coordinate read-only siblings and join their durable outcomes at the barrier."""

from __future__ import annotations

import asyncio

from morrow.application.agent_runs.preparation import (
    ProviderUnavailableError,
)
from morrow.application.workflows.leaf_input import LeafInputRenderer
from morrow.application.workflows.node_settlement import (
    NodeSettlement,
    classify_terminal_reason,
    pause_reason_for_stop_code,
)
from morrow.application.workflows.parallel import (
    ReadFrontier,
    read_contract_error,
)
from morrow.core.application import ApplicationError, ApplicationErrorCode
from morrow.core.domain import (
    TaskRunStatus,
    canonical_json_bytes,
    sha256_digest,
)
from morrow.core.faults import InjectedFault
from morrow.core.workflows.runs import NodeRun, WorkflowStatus
from morrow.runtime.tools import (
    ToolContractAuditError,
)


class FrontierRunner:
    def __init__(self, settlement: NodeSettlement, inputs: LeafInputRenderer):
        self.settlement = settlement
        self.inputs = inputs
        self.journal = settlement.journal
        self.workspace_id = settlement.workspace_id
        self.transitions = settlement.transitions

    def ready_entries(self, run, revision, order, first, nodes):
        if run.status not in {WorkflowStatus.QUEUED, WorkflowStatus.RUNNING}:
            return ()
        if run.budget_snapshot.max_concurrency < 2:
            return ()
        if any(
            n.status in {WorkflowStatus.RUNNING, WorkflowStatus.BLOCKED} for n in nodes.values()
        ):
            return ()
        definitions = {n.node_id: n for n in revision.nodes}
        frontier = []
        for node_id in order[order.index(first) :]:
            node = nodes[node_id]
            if node.status is WorkflowStatus.COMPLETED:
                continue
            definition = definitions[node_id]
            # Keep the stable serial boundary: never jump past a Writer or a
            # dependency that has not completed at this fixed frontier.
            if (
                node.status is not WorkflowStatus.QUEUED
                or definition.access_mode != "read"
                or definition.conversation_scope != "isolated"
                or any(
                    edge.to_node_id == node_id
                    and edge.from_node_id in nodes
                    and nodes[edge.from_node_id].status is not WorkflowStatus.COMPLETED
                    for edge in revision.edges
                )
            ):
                break
            self.inputs.require_ready(run, revision, definition, nodes)
            frontier.append((definition, node))
            if len(frontier) == run.budget_snapshot.max_concurrency:
                break
        return tuple(frontier)

    async def run(
        self,
        run,
        revision,
        entries,
        *,
        drive_node,
        require_unrevoked,
        cancelled_is_user,
        recover_open_only=False,
    ):
        frontier = ReadFrontier(tuple(definition.node_id for definition, _ in entries))
        if all(node.parallel_read_digest is not None for _, node in entries):
            frontier.proofs = {d.node_id: n.parallel_read_digest for d, n in entries}
            frontier.ready.set()
            frontier.admitted.set()
        outcomes = {}

        async def drive(definition, node):
            try:
                if node.status is WorkflowStatus.QUEUED:
                    require_unrevoked(revision, definition)
                result = await drive_node(
                    run,
                    revision,
                    definition,
                    node,
                    definition.declared_node_max_agent_generation_requests,
                    cancelled_is_user=cancelled_is_user,
                    frontier=frontier,
                    recover_open_only=recover_open_only,
                )
                outcomes[node.node_id] = result.error
                current = self.transitions.get_node(node.node_run_id)
                leaf = self.journal.get_task_run(self.workspace_id, current.leaf_task_run_id)
                return self._leaf_verdict(leaf, current, result, recover_open_only)
            except InjectedFault:
                frontier.crashed = True
                raise
            except ToolContractAuditError:
                raise read_contract_error() from None
            except ApplicationError as exc:
                if exc.code is ApplicationErrorCode.NEEDS_RECOVERY:
                    frontier.crashed = True
                raise
            finally:
                frontier.finished[definition.node_id].set()

        tasks = [asyncio.create_task(drive(d, n)) for d, n in entries]
        cancelled = False
        failure = None
        provider_missing_before_admission = False
        pending = set(tasks)
        cancel_sent = False

        def user_cancel_requested():
            return (
                self.settlement.require_run(run.workflow_run_id).pending_terminal_intent
                == "user_cancel"
            )

        def cancellation_is_user():
            return cancelled_is_user or user_cancel_requested()

        def cancel_pending():
            nonlocal cancel_sent
            if cancel_sent:
                return
            cancel_sent = True
            for task in tasks:
                if not task.done():
                    task.cancel()

        try:
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                if user_cancel_requested():
                    frontier.controlled_cancel = True
                    cancel_pending()
                    break
                if not frontier.ready.is_set() and any(
                    not task.cancelled() and isinstance(task.exception(), ProviderUnavailableError)
                    for task in done
                ):
                    # This sibling can never contribute a proof. No Turn was
                    # admitted, so release prepared siblings and leave them queued.
                    provider_missing_before_admission = True
                    cancel_pending()
                    break
                if any(self._driver_failed(task) for task in done):
                    if self._drain_after_interruption(run, entries):
                        continue
                    frontier.controlled_cancel = True
                    cancel_pending()
                    break
        except asyncio.CancelledError:
            cancelled = True
            if not cancellation_is_user():
                frontier.crashed = True
            cancel_pending()
        except BaseException as exc:
            failure = exc
            cancel_pending()
        results, cancelled_during_join = await self._join_drivers(
            tasks, frontier, cancel_pending, cancellation_is_user
        )
        cancelled = cancelled or cancelled_during_join
        if failure is not None:
            raise failure
        crash = self._collect_outcomes(entries, results, outcomes, recover_open_only)
        if cancelled and not cancellation_is_user():
            raise asyncio.CancelledError
        if crash is not None:
            raise crash
        return self._settle_joined(
            run,
            entries,
            results,
            outcomes,
            cancelled,
            provider_missing_before_admission,
            recover_open_only,
        )

    @staticmethod
    async def _join_drivers(tasks, frontier, cancel_pending, cancellation_is_user):
        joined = asyncio.gather(*tasks, return_exceptions=True)
        cancelled = False
        while True:
            try:
                return await asyncio.shield(joined), cancelled
            except asyncio.CancelledError:
                cancelled = True
                if not cancellation_is_user():
                    frontier.crashed = True
                if not joined.done():
                    cancel_pending()
                # Repeated foreground cancellation cannot interrupt leaf cleanup.

    @staticmethod
    def _driver_failed(task: asyncio.Task) -> bool:
        if task.cancelled():
            return True
        error = task.exception()
        if error is not None:
            return not isinstance(error, ProviderUnavailableError)
        return task.result() is False

    def _leaf_verdict(self, leaf, current, result, recover_open_only):
        if leaf is not None and leaf.status is TaskRunStatus.READY_FOR_ACCEPTANCE:
            return True
        if (
            recover_open_only
            and result.error is None
            and current.conversation_session_id is not None
            and self.journal.has_open_turn_submission(
                self.workspace_id, current.conversation_session_id
            )
        ):
            return None
        return False

    def _drain_after_interruption(self, run, entries):
        current = self.settlement.require_run(run.workflow_run_id)
        if current.pending_terminal_intent == "user_cancel":
            return False
        interrupted = None
        interrupted_node: NodeRun | None = None
        for _, admitted_node in entries:
            current_node = self.transitions.get_node(admitted_node.node_run_id)
            if current_node is None:
                continue
            interrupted = self.settlement.latest_interruption(current_node.conversation_session_id)
            if interrupted is not None:
                interrupted_node = current_node
                break
        if interrupted is not None and not current.pause_requested:
            reason = pause_reason_for_stop_code(interrupted.stop_code)
            self.transitions.request_pause(
                run.workflow_run_id,
                # Key the pause cycle by the interrupted terminal
                # itself: a run-wide constant id would make a second
                # interruption reuse the first (already resumed)
                # pause point and fail the suspend.
                command_id=(
                    f"auto_interrupt_{interrupted_node.node_run_id}_{interrupted.sequence}"
                    if interrupted_node is not None
                    else f"auto_interrupt_{run.workflow_run_id}"
                ),
                reason=reason,
            )
            # The durable pause authority wakes every sibling. Let
            # each leaf close its own Turn and segment so no active
            # continuation is stranded behind the frontier barrier.
            return True
        if current.pause_requested and current.status is WorkflowStatus.DRAINING:
            # Pause drain: a finished sibling parks at its own
            # suspended segment; every remaining sibling observes
            # the same durable pause and settles on its own.
            # Cancelling it here would strand an active segment
            # and block the drain forever (BUG-GUI-002).
            return True
        return False

    def _collect_outcomes(self, entries, results, outcomes, recover_open_only):
        crash = None
        for (definition, _), result in zip(entries, results, strict=True):
            if isinstance(result, InjectedFault):
                crash = result
            elif isinstance(result, ApplicationError):
                if result.code is ApplicationErrorCode.NEEDS_RECOVERY:
                    crash = result
                outcomes[definition.node_id] = result.message
            elif (
                recover_open_only
                and isinstance(result, Exception)
                and not isinstance(result, ProviderUnavailableError)
            ):
                crash = result
        return crash

    def _settle_joined(
        self,
        run,
        entries,
        results,
        outcomes,
        cancelled,
        provider_missing_before_admission,
        recover_open_only,
    ):
        current = self.settlement.require_run(run.workflow_run_id)
        if current.status.terminal:
            return "terminal"
        effective_cancel = cancelled or current.pending_terminal_intent == "user_cancel"
        # Preserve every successfully committed leaf, even if a sibling failed
        # or the user cancelled while this output waited behind the barrier.
        for definition, node in entries:
            self.settlement.publish_completed_leaf(run, definition, node)
        nodes = [self.transitions.get_node(node.node_run_id) for _, node in entries]
        if any(
            (report := self.settlement.leaf_report(node)) is not None
            and any(item.blocking for item in report.items)
            for node in nodes
            if node.conversation_session_id
        ):
            self.settlement.finalizer.mark_blocked(
                run.workflow_run_id, user_cancel=effective_cancel
            )
            return "blocked"
        reason = next(
            (
                classify_terminal_reason(outcomes.get(d.node_id))
                for d, _ in entries
                if classify_terminal_reason(outcomes.get(d.node_id))
            ),
            None,
        )
        if effective_cancel or reason == "policy_revoked":
            self.settlement.finalizer.finalize_cancel(
                run.workflow_run_id,
                reason="user_cancelled" if effective_cancel else "policy_revoked",
            )
            return "terminal"
        for definition, node in entries:
            if classify_terminal_reason(outcomes.get(definition.node_id)) == "read_contract_drift":
                self.transitions.fail_node(node.node_run_id)
        nodes = [self.transitions.get_node(node.node_run_id) for _, node in entries]
        if any(
            node.status is WorkflowStatus.RUNNING
            and not isinstance(result, ProviderUnavailableError)
            and self.settlement.latest_interruption(node.conversation_session_id) is not None
            for result, node in zip(results, nodes, strict=True)
        ):
            self._settle_running(run, entries, outcomes, results)
            current = self.settlement.require_run(run.workflow_run_id)
            if current.status.terminal:
                return "terminal"
            if current.status is WorkflowStatus.BLOCKED:
                return "blocked"
        if current.pause_requested:
            # Pause drain: every interrupted sibling parks at its own
            # suspended segment (or defers a mid-drain error to the resumed
            # continuation, matching the single-node settle path). Completing
            # the drain — never a failure mapping — owns the paused transition.
            # Nodes the outer loop already consumed via this frontier never
            # get their own re-drive iteration, so settle them here: each
            # settle closes its own segment, which is exactly the per-node
            # barrier complete_drain waits on.
            self._settle_running(run, entries, outcomes, results)
            return
        elif all(n.status in {WorkflowStatus.COMPLETED, WorkflowStatus.QUEUED} for n in nodes) and (
            pending_signals := self.journal.workflows.list_replan_signals(
                self.workspace_id, run.workflow_run_id, pending_only=True
            )
        ):
            # A fallback leaf may have closed admission with a signal before
            # the outer Coordinator had a chance to request Pause. Preserve
            # queued siblings until it consumes the settled closure evidence.
            trigger = sha256_digest(
                canonical_json_bytes(
                    {
                        "kind": "replan_signal",
                        "run_id": run.workflow_run_id,
                        "signals": sorted(signal.signal_id for signal in pending_signals),
                    }
                )
            )[:24]
            self.transitions.request_pause(
                run.workflow_run_id,
                command_id=f"auto_pause_sig_{trigger}",
                reason="node_boundary",
            )
            return None
        elif provider_missing_before_admission or (
            any(isinstance(result, ProviderUnavailableError) for result in results)
            and all(
                result is None or result is True or isinstance(result, ProviderUnavailableError)
                for result in results
            )
        ):
            return "provider_unavailable"
        elif recover_open_only and all(
            result is None or result is True or isinstance(result, ProviderUnavailableError)
            for result in results
        ):
            return None
        elif any(n.status is not WorkflowStatus.COMPLETED for n in nodes):
            self.settlement.finalizer.finalize_failure(
                run.workflow_run_id, reason=reason or "node_failed"
            )
            return "terminal"
        return None

    def _settle_running(self, run, entries, outcomes, results=()):
        for idx, (definition, node) in enumerate(entries):
            result = results[idx] if idx < len(results) else None
            if isinstance(result, ProviderUnavailableError):
                continue
            current_node = self.transitions.get_node(node.node_run_id)
            if current_node is not None and current_node.status is WorkflowStatus.RUNNING:
                self.settlement.settle(
                    run.workflow_run_id, current_node, outcomes.get(definition.node_id), False
                )

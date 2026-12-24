"""Narrow persistence and internal lifecycle ports for later Workflow consumers."""

from typing import Protocol

from morrow.core.domain import (
    DurableSession,
    DurableTaskRun,
    DurableTaskRunTransition,
    DurableTurn,
    TaskRunStatus,
)


class WorkflowTaskLifecyclePort(Protocol):
    def create_workflow_leaf(
        self, workspace_id: str, node_run_id: str, session: DurableSession, task: DurableTaskRun
    ) -> DurableTaskRun: ...
    def create_workflow_turn(
        self, workspace_id: str, node_run_id: str, turn: DurableTurn
    ) -> DurableTurn: ...
    def transition_workflow_task(
        self,
        workspace_id: str,
        workflow_run_id: str,
        task_run_id: str,
        *,
        target: TaskRunStatus,
        transition: DurableTaskRunTransition,
        expected_row_version: int,
    ) -> DurableTaskRun: ...

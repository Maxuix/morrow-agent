"""Explicit service bundle owned by the Core Host's runtime thread."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from morrow.core.computer_admission import ComputerUseLifecyclePort
from morrow.services.process import ProcessExecutionService

if TYPE_CHECKING:
    from morrow.server.workflow_stream import WorkflowStreamBridge


@dataclass
class ServerContext:
    """Everything API handlers reach, always on the Core loop."""

    workspace_id: str
    application: Any
    journal: Any
    api: Any
    management: Any
    runtime: Any
    emitter: Any
    hub: Any
    supervisor: Any
    approval_waiters: Any
    chat: Any = None
    skill_queries: Any = None
    tool_catalog: tuple[dict, ...] = ()
    products: Any = None
    context_management: Any = None
    management_jobs: Any = None
    store_handle: Any = None
    workspaces: Any = None
    computer_use: ComputerUseLifecyclePort | None = None
    workflow_drivers: Any = None
    workflow_controls: Any = None
    close: Callable[[], None] = lambda: None
    execution_provider: Any = None

    execution_processes: tuple[ProcessExecutionService, ...] = ()
    planning_activity_bridge: WorkflowStreamBridge | None = None

    def has_running_processes(self) -> bool:
        return any(process.tracked.has_running() for process in self.execution_processes) or any(
            (process := getattr(products, "process", None)) is not None
            and process.tracked.has_running()
            for products in self.chat.runtimes.values()
        )

    async def close_execution_provider(self) -> None:
        provider, self.execution_provider = self.execution_provider, None
        await close_provider(provider)


async def close_provider(provider) -> None:
    close = getattr(provider, "aclose", None)
    if close is None:
        return
    try:
        await close()
    except Exception:
        # Shutdown still owns the workspace lock and SQLite handle.
        return


def close_unpublished_provider(provider) -> None:
    if getattr(provider, "aclose", None) is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(close_provider(provider))
    else:
        loop.create_task(close_provider(provider))

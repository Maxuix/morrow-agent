"""Small root-conflict queue shared by Chat and Workflow supervisors."""

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path


@dataclass(eq=False)
class Admission:
    root: Path
    confined: bool

    def conflicts(self, other):
        return (
            not self.confined
            or not other.confined
            or self.root.is_relative_to(other.root)
            or other.root.is_relative_to(self.root)
        )


class ExecutionCoordinator:
    def __init__(self):
        self.condition = asyncio.Condition()
        self.active = []
        self.waiting = []

    def gate(self, root, *, confined=lambda: False):
        return WorkspaceExecutionGate(self, Path(root).resolve(), confined)


class WorkspaceExecutionGate:
    def __init__(self, coordinator, root, confined):
        self.coordinator = coordinator
        self.root = root
        self.confined = confined
        self.holders = {}
        self.current_lease = ContextVar("workspace_execution_lease", default=None)

    def locked(self):
        admission = Admission(self.root, self.confined())
        return any(admission.conflicts(active) for active in self.coordinator.active)

    def permits_now(self):
        """Synchronous work on the owner loop may proceed while it cannot yield."""
        if self.current_lease.get() in self.coordinator.active:
            return True
        admission = Admission(self.root, self.confined())
        return not any(
            admission.conflicts(other)
            for other in self.coordinator.active + self.coordinator.waiting
        )

    @asynccontextmanager
    async def try_admit(self, *, wait=False, check_interrupt=None, wait_for_interrupt=None):
        task = asyncio.current_task()
        if task in self.holders:
            yield True
            return
        if wait:
            checked = asyncio.Event()
            notifier = (
                asyncio.create_task(self._notify_on_interrupt(wait_for_interrupt, checked))
                if wait_for_interrupt is not None and check_interrupt is not None
                else None
            )
            try:
                await self._acquire(check_interrupt=check_interrupt, checked=checked)
                if notifier is not None:
                    notifier.cancel()
                yield True
            finally:
                if notifier is not None:
                    notifier.cancel()
                try:
                    await self.release_current()
                finally:
                    if notifier is not None:
                        await self._join_notifier(notifier)
            return
        coordinator = self.coordinator
        admission = Admission(self.root, self.confined())
        async with coordinator.condition:
            granted = not any(
                admission.conflicts(other) for other in coordinator.active + coordinator.waiting
            )
            if granted:
                coordinator.active.append(admission)
                self.holders[task] = (admission, self.current_lease.set(admission))
        try:
            yield granted
        finally:
            if granted:
                await self.__aexit__()

    async def __aenter__(self):
        return await self._acquire()

    async def _notify_on_interrupt(self, wait_for_interrupt, checked):
        # Let the owner recheck durable authority before waiting for another
        # signal. Both production pause sources consume stale wake events.
        while True:
            await wait_for_interrupt()
            async with self.coordinator.condition:
                checked.clear()
                self.coordinator.condition.notify_all()
            await checked.wait()

    @staticmethod
    async def _join_notifier(notifier):
        joined = asyncio.gather(notifier, return_exceptions=True)
        cancelled = None
        while not joined.done():
            try:
                await asyncio.shield(joined)
            except asyncio.CancelledError as exc:
                cancelled = exc
        if cancelled is not None:
            raise cancelled

    async def _acquire(self, *, check_interrupt=None, checked=None):
        coordinator = self.coordinator
        admission = Admission(self.root, self.confined())
        async with coordinator.condition:
            coordinator.waiting.append(admission)
            try:
                while True:
                    if check_interrupt is not None:
                        check_interrupt()
                    if checked is not None:
                        checked.set()
                    # Recheck confinement after waiting; new MCP desired state
                    # can only make the admission more conservative.
                    admission.confined = admission.confined and self.confined()
                    earlier = coordinator.waiting[: coordinator.waiting.index(admission)]
                    if not any(admission.conflicts(a) for a in coordinator.active + earlier):
                        coordinator.waiting.remove(admission)
                        coordinator.active.append(admission)
                        self.holders[asyncio.current_task()] = (
                            admission,
                            self.current_lease.set(admission),
                        )
                        return self
                    await coordinator.condition.wait()
            except BaseException:
                coordinator.waiting.remove(admission)
                coordinator.condition.notify_all()
                raise

    async def release_current(self):
        """Drop the enclosing chat lease before a human approval can wait."""
        owner = asyncio.current_task()
        if owner not in self.holders:
            return
        # Shielding the whole release would run it under another task and
        # Context. Defer cancellation until this owner has reset its token.
        condition = self.coordinator.condition
        cancelled = None
        while True:
            try:
                await condition.acquire()
                break
            except asyncio.CancelledError as exc:
                cancelled = exc
        try:
            admission, token = self.holders.pop(owner)
            self.coordinator.active.remove(admission)
            self.current_lease.reset(token)
            condition.notify_all()
        finally:
            condition.release()
        if cancelled is not None:
            raise cancelled

    async def __aexit__(self, *_):
        await self.release_current()

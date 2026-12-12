import asyncio
from collections.abc import Awaitable, Callable

from kontur.application.runs import RunService
from kontur.contracts.ports import Store


class Dispatcher:
    """The database owns the queue. The event only shortens the polling interval."""

    def __init__(self, store: Store, runs: RunService, wake: asyncio.Event,
                 check_lock: Callable[[], Awaitable[None]]):
        self.store = store
        self.runs = runs
        self.wake = wake
        self.check_lock = check_lock
        self.stopping = False

    def stop(self) -> None:
        self.stopping = True
        self.wake.set()

    async def serve(self) -> None:
        active = set()
        await self.store.recover()
        async with asyncio.TaskGroup() as group:
            while not self.stopping:
                self.wake.clear()
                await self.check_lock()
                active = {task for task in active if not task.done()}
                while not self.stopping and len(active) < 2:
                    run = await self.store.claim()
                    if run is None:
                        break
                    task = group.create_task(self.runs.execute(run))
                    task.add_done_callback(lambda _: self.wake.set())
                    active.add(task)
                try:
                    async with asyncio.timeout(0.5):
                        await self.wake.wait()
                except TimeoutError:
                    pass

            if active:
                _, pending = await asyncio.wait(active, timeout=10)
                for task in pending:
                    task.cancel()

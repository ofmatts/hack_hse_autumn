import asyncio
import json
import sys
from collections.abc import Awaitable, Callable

from kontur.contracts.ports import Run

from .runs import RunService


class Dispatcher:
    """The caller holds the database lock until serve() and all its children exit."""

    def __init__(
        self,
        runs: RunService,
        check_lock: Callable[[], Awaitable[None]],
        release_run: Callable[[str], None],
    ):
        self.runs = runs
        self.check_lock = check_lock
        self.release_run = release_run
        self.stopping = False

    def stop(self) -> None:
        self.stopping = True
        self.runs.wakeup.set()

    async def _execute(self, run: Run) -> None:
        try:
            await self.runs.execute(run)
        except Exception:
            # Even a failed event sink must leave a correlation ID for recovery.
            print(
                json.dumps({"error": "RUN_INTERRUPTED", "trace_id": run.trace_id}), file=sys.stderr
            )
            raise
        finally:
            self.release_run(run.id)
            self.runs.wakeup.set()

    async def serve(self) -> None:
        active = set()
        # TaskGroup propagates a storage failure and cancels other providers immediately.
        async with asyncio.TaskGroup() as group:
            while not self.stopping:
                self.runs.wakeup.clear()
                await self.check_lock()
                while not self.stopping and len(active) < 2:
                    run = await self.runs.store.claim()
                    if run is None:
                        break
                    task = group.create_task(self._execute(run), name=run.id)
                    active.add(task)
                    task.add_done_callback(active.discard)
                try:
                    await asyncio.wait_for(self.runs.wakeup.wait(), timeout=0.5)
                except TimeoutError:
                    pass
            if active:
                _, pending = await asyncio.wait(active, timeout=10)
                for task in pending:
                    task.cancel()

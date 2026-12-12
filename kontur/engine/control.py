"""Live admission control; changing capacity never interrupts an admitted worker."""

import asyncio
from contextlib import asynccontextmanager


class ExecutionPaused(Exception):
    """All admitted workers finished; unstarted nodes remain pending."""


class ConcurrencyLimit:
    def __init__(self, limit: int):
        if type(limit) is not int or not 1 <= limit <= 8:
            raise ValueError("Agent limit must be an integer from 1 to 8")
        self.limit = limit
        self.active = 0
        self.changed = asyncio.Condition()

    async def resize(self, limit: int) -> None:
        if type(limit) is not int or not 1 <= limit <= 8:
            raise ValueError("Agent limit must be an integer from 1 to 8")
        async with self.changed:
            self.limit = limit
            self.changed.notify_all()

    async def acquire(self) -> bool:
        async with self.changed:
            await self.changed.wait_for(lambda: self.active < self.limit)
            self.active += 1
            return True

    async def release(self) -> None:
        async with self.changed:
            self.active -= 1
            self.changed.notify_all()


@asynccontextmanager
async def agent_slot(semaphore, pause: asyncio.Event | None):
    """Wake queued admissions on pause, releasing even a concurrently acquired slot."""
    acquired = asyncio.create_task(semaphore.acquire())
    stopped = asyncio.create_task(pause.wait()) if pause is not None else None
    try:
        if stopped is not None:
            await asyncio.wait((acquired, stopped), return_when=asyncio.FIRST_COMPLETED)
        else:
            await acquired
        if pause is not None and pause.is_set():
            yield False
        else:
            await acquired
            yield True
    finally:
        pending = [task for task in (acquired, stopped) if task is not None]
        for task in pending:
            if not task.done():
                task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        if not acquired.cancelled() and acquired.exception() is None and acquired.result():
            released = semaphore.release()
            if released is not None:
                await released

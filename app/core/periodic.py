"""Work that runs when the server starts and then every period while it runs."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager


@asynccontextmanager
async def every(seconds: float, work: Callable[[], None]) -> AsyncIterator[None]:
    """Runs `work` in a thread now, then after each `seconds` while open.
    Leaving waits for a run under way, so none outlives the server. `work`
    must not raise."""
    await asyncio.to_thread(work)
    stop = asyncio.Event()

    async def again() -> None:
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), seconds)
            except TimeoutError:
                await asyncio.to_thread(work)

    task = asyncio.create_task(again())
    try:
        yield
    finally:
        stop.set()
        await task

"""Application-owned, keyed passive reads, shared through their publication."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine, Hashable
from typing import Any

from .async_shutdown import Shutdown

log = logging.getLogger(__name__)


class Shared[K: Hashable, T]:
    """One in-flight operation per key; callers choose policy and publication.

    Cancelling a reader leaves the operation available to the others, including
    future arrivals. Only shutdown cancels it. Completed outcomes are removed,
    so failures can be retried and this is never a second result cache.
    """

    def __init__(self, name: str) -> None:
        self._name = name
        self._tasks: dict[K, asyncio.Task[T]] = {}
        self._stopping = False
        self._shutdown = Shutdown(name)

    async def run(
        self,
        key: K,
        fn: Callable[[], Coroutine[Any, Any, T]],
        *,
        quiet: tuple[type[Exception], ...] = (),
    ) -> T:
        if self._stopping:
            # A late reader has the same shutdown outcome as one already
            # awaiting an owned task; it is not a failed application job.
            raise asyncio.CancelledError
        task = self._tasks.get(key)
        if task is None or task.done():
            task = asyncio.create_task(fn())
            self._tasks[key] = task

            def finished(done: asyncio.Task[T]) -> None:
                if self._tasks.get(key) is done:
                    del self._tasks[key]
                if done.cancelled() or (error := done.exception()) is None:
                    return
                if isinstance(error, quiet):
                    # Expected provider outcomes are reported by each reader.
                    log.debug("%s for %s failed: %s", self._name, key, error)
                else:
                    # Retrieve/report failures even after every reader left.
                    # A callback must not enter the SQLite Activity handler.
                    log.error(
                        "%s failed for %s",
                        self._name,
                        key,
                        exc_info=error,
                        extra={"_activity": True},
                    )

            task.add_done_callback(finished)
        return await asyncio.shield(task)

    def stop(self) -> None:
        if self._stopping:
            return
        self._stopping = True
        for task in self._tasks.values():
            task.cancel()

    async def close(self) -> None:
        self.stop()
        await self._shutdown.wait(self._close)

    async def _close(self) -> None:
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)

"""Application-owned, keyed reads, shared through their publication."""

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
    future arrivals. Stopping cancels passive work; an accepted completion can
    retain a shared operation or start a needed one until close. The enclosing
    owner must drain those completions before closing their resources. Completed
    outcomes are removed, so this is never a second result cache.
    """

    def __init__(self, name: str) -> None:
        self._name = name
        self._tasks: dict[K, asyncio.Task[T]] = {}
        self._running: set[asyncio.Task[T]] = set()
        self._completing: set[asyncio.Task[T]] = set()
        self._stopping = False
        self._closed = False
        self._shutdown = Shutdown(name)

    async def run(
        self,
        key: K,
        fn: Callable[[], Coroutine[Any, Any, T]],
        *,
        quiet: tuple[type[Exception], ...] = (),
        completing: bool = False,
    ) -> T:
        """Retain shared evidence needed by an already accepted completion.

        `completing` protects this owner’s task. Its body must not independently
        enter another owner’s passive cancellation scope.
        """
        if self._closed or (self._stopping and not completing):
            # A late reader has the same shutdown outcome as one already
            # awaiting an owned task; it is not a failed application job.
            raise asyncio.CancelledError
        task = self._tasks.get(key)
        if task is None or task.done() or task.cancelling():
            task = asyncio.create_task(fn())
            self._tasks[key] = task
            # A late completion can replace a passive read already cancelling.
            # Its cleanup still belongs to this owner after its key is replaced.
            self._running.add(task)

            def finished(done: asyncio.Task[T]) -> None:
                self._running.discard(done)
                self._completing.discard(done)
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
        if completing:
            # Promotion happens before yielding, including when a passive reader
            # created the shared task. Stopping must preserve this same fetch.
            self._completing.add(task)
        return await asyncio.shield(task)

    def stop(self) -> None:
        if self._stopping:
            return
        self._stopping = True
        for task in self._running - self._completing:
            task.cancel()

    async def close(self) -> None:
        self._closed = True
        self.stop()
        await self._shutdown.wait(self._close)

    async def _close(self) -> None:
        if self._running:
            await asyncio.gather(*self._running, return_exceptions=True)

"""One owned cleanup task, independent of the callers waiting for shutdown."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from typing import Any

log = logging.getLogger(__name__)


class Shutdown:
    """Retain one drain and its outcome for an owner on a single event loop.

    The owner stops admission before calling wait, and supplies its own teardown
    order. Cancelling a waiter never cancels that teardown or starts another one.
    The loop must remain alive until a later waiter has observed completion.
    """

    def __init__(self, name: str) -> None:
        self._name = name
        self._task: asyncio.Task[None] | None = None

    async def wait(self, close: Callable[[], Coroutine[Any, Any, None]]) -> None:
        if self._task is None:
            self._task = asyncio.create_task(close(), name=f"{self._name}-shutdown")
            self._task.add_done_callback(self._finished)
        if self._task.done():
            # Disposal can be repeated after the original event loop has closed.
            # Retain failures as well as success; never silently retry teardown.
            self._task.result()
            return
        await asyncio.shield(self._task)

    def _finished(self, task: asyncio.Task[None]) -> None:
        # Shutdown may be closing SQLite itself. Report failures even if every
        # waiter left, without mirroring the log back into the Activity store.
        if task.cancelled():
            log.error(
                "%s shutdown was cancelled before completion", self._name, extra={"_activity": True}
            )
        elif (error := task.exception()) is not None:
            log.error("%s shutdown failed", self._name, exc_info=error, extra={"_activity": True})

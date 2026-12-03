"""Owned operations on one aiosqlite connection to the existing activity store.

Admission is bounded and FIFO. Queued reads may be cancelled; accepted writes
and operations already executing own their connection and cursors to completion.
Whole operations serialize, so reconnecting after a demo reset cannot close a
connection under another cursor. Close drains the owned work.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
from collections.abc import Callable, Coroutine
from typing import Any

import aiosqlite

from . import activity_store
from .async_shutdown import Shutdown

log = logging.getLogger(__name__)
_operations: contextvars.ContextVar[frozenset[Connection]] = contextvars.ContextVar(
    "database_operations", default=frozenset()
)


class Connection:
    """One lazy connection, drained and closed by its application owner."""

    def __init__(self) -> None:
        self._connection: aiosqlite.Connection | None = None
        self.generation: int | None = None
        self._serial = asyncio.Lock()
        # One operation executes and at most 16 wait for the connection.
        # Further callers wait before allocating an owned operation task.
        self._admission = asyncio.Semaphore(17)
        self._pending: set[asyncio.Task[Any]] = set()
        self._running: asyncio.Task[Any] | None = None
        self._closed = False
        self._shutdown = Shutdown("database connection")

    async def run[T](
        self, fn: Callable[[aiosqlite.Connection], Coroutine[Any, Any, T]], *, write: bool
    ) -> T:
        """Wait cancellably for admission; accepted writes survive their caller.

        Callers must name whether the whole operation can mutate the store.
        Once it acquires the serial guard, even a read owns connection opening
        and cursor cleanup. An operation must use its supplied connection,
        rather than calling back into this owner and waiting on itself.
        """
        self._check_nested()
        if self._closed:
            raise RuntimeError("database connection is closed")
        await self._admission.acquire()
        if self._closed:
            self._admission.release()
            raise RuntimeError("database connection is closed")
        operation = self._complete(fn)
        try:
            task = asyncio.create_task(operation)
        except BaseException:
            # Scheduling failed before ownership could transfer to the task.
            operation.close()
            self._admission.release()
            raise
        self._pending.add(task)
        task.add_done_callback(self._finished)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if not write and task is not self._running:
                task.cancel()
            # Accepted writes and executing reads still belong to this owner.
            # Report their failures even if the caller no longer receives them.
            task.add_done_callback(_abandoned)
            raise

    def _finished(self, task: asyncio.Task[Any]) -> None:
        self._pending.discard(task)
        self._admission.release()

    def _check_nested(self) -> None:
        if self in _operations.get():
            raise RuntimeError("database operation cannot re-enter its connection owner")

    async def _complete[T](self, fn: Callable[[aiosqlite.Connection], Coroutine[Any, Any, T]]) -> T:
        async with self._serial:
            task = asyncio.current_task()
            assert task is not None
            self._running = task
            token = _operations.set(_operations.get() | {self})
            try:
                generation = activity_store.generation()
                if self._connection is not None and self.generation != generation:
                    stale, self._connection = self._connection, None
                    await stale.close()
                if self._connection is None:
                    self._connection = await aiosqlite.Connection(
                        activity_store.open_async_connection, iter_chunk_size=64
                    )
                    self.generation = generation
                return await fn(self._connection)
            finally:
                _operations.reset(token)
                self._running = None

    def stop(self) -> None:
        """Refuse admissions before an enclosing owner's teardown first awaits."""
        self._check_nested()
        self._closed = True

    async def close(self) -> None:
        """Refuse new operations, then drain accepted work and close once."""
        self.stop()
        await self._shutdown.wait(self._close)

    async def _close(self) -> None:
        if self._pending:
            await asyncio.gather(*self._pending, return_exceptions=True)
        if self._connection is not None:
            await self._connection.close()
            self._connection = None


def _abandoned(task: asyncio.Task[Any]) -> None:
    if not task.cancelled() and (error := task.exception()) is not None:
        # Do not mirror a database failure back into the database that failed.
        log.error("abandoned database operation failed", exc_info=error, extra={"_activity": True})

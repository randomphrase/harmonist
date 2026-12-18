"""Bounded stdout for the process-wide Harmonist logger.

Only the server copy may be dropped. Activity and audit writes have their own
completion guarantees and never pass through this queue.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import sys
import threading
from collections import deque
from copy import copy
from typing import TextIO


class ServerOutput(logging.Handler):
    """One writer, shared by app factories, with no stream lock on producers."""

    def __init__(self, stream: TextIO, *, capacity: int = 256) -> None:
        if capacity < 1:
            raise ValueError("Server output needs at least one pending slot")
        super().__init__()
        self.stream = stream
        self._capacity = capacity
        self._pending: deque[logging.LogRecord] = deque()
        self._dropped = 0
        self._ready = threading.Condition()
        self._thread: threading.Thread | None = None
        self._stopping = False

    def emit(self, record: logging.LogRecord) -> None:
        # Freeze mutable message arguments now. Traceback formatting can read
        # source files, so leave that and all stream operations to the writer.
        snapshot = copy(record)
        try:
            snapshot.msg = record.getMessage()
        except Exception:
            # A malformed format string or a broken __str__ must not abort
            # the caller. Report the formatting failure on the writer too.
            snapshot.msg = "Could not format server log message"
            snapshot.exc_info = sys.exc_info()
        snapshot.args = None
        with self._ready:
            if len(self._pending) >= self._capacity:
                self._dropped += 1
                return
            self._pending.append(snapshot)
            if self._thread is None:
                self._stopping = False
                self._thread = threading.Thread(
                    target=self._write,
                    name="server-output",
                    daemon=True,
                    context=contextvars.Context(),
                )
                self._thread.start()
            self._ready.notify()

    def _next(self) -> logging.LogRecord | None:
        with self._ready:
            self._ready.wait_for(lambda: self._stopping or bool(self._pending))
            if not self._pending:
                self._thread = None
                return None
            record = self._pending.popleft()
            if self._dropped:
                # Put the loss notice in the first free slot, after all lines
                # accepted before overflow. Never log back through the mirror.
                self._pending.append(
                    logging.LogRecord(
                        __name__,
                        logging.WARNING,
                        __file__,
                        0,
                        "Dropped %d server log records while stdout was full",
                        (self._dropped,),
                        None,
                    )
                )
                self._dropped = 0
            return record

    def _write(self) -> None:
        while (record := self._next()) is not None:
            try:
                self.stream.write(self.format(record) + "\n")
                self.stream.flush()
            except Exception:
                # The logging boundary must survive a closed pipe or a broken
                # formatter. Logging's error handler writes to stderr here.
                self.handleError(record)
            finally:
                # Release traceback frames before waiting for more work.
                del record

    def _stop(self) -> None:
        with self._ready:
            self._stopping = True
            self._ready.notify()
            writer = self._thread
        if writer is not None:
            # A wedged pipe must not prevent server exit. The daemon can
            # finish draining if the pipe recovers before the process exits.
            writer.join(timeout=2)

    async def drain(self) -> None:
        await asyncio.to_thread(self._stop)

    def close(self) -> None:
        self._stop()
        super().close()

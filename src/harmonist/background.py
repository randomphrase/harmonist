"""Bounded application-owned jobs, with cooperative album boundaries.

Stopping prevents admissions, not completion. An accepted album operation keeps
its action context through recording and publication; the next album is never
accepted after stop. Synchronous steps retain their worker until return.
See docs/async.md for the ownership and execution-boundary contracts.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import threading
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Iterator
from concurrent.futures import CancelledError as FutureCancelledError
from concurrent.futures import Future
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import activity, album_writes, async_workers, job_store, mb_client
from .async_shutdown import Shutdown
from .models import Album

if TYPE_CHECKING:
    from .caa_async import Archive

log = logging.getLogger(__name__)
_stop: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
    "background_stop", default=None
)
_current: contextvars.ContextVar[Jobs | None] = contextvars.ContextVar(
    "background_jobs", default=None
)


@contextmanager
def using(jobs: Jobs | None) -> Iterator[None]:
    token = _current.set(jobs)
    try:
        yield
    finally:
        _current.reset(token)


def current() -> Jobs | None:
    """The lifespan's owner, absent for standalone synchronous callers."""
    jobs = _current.get()
    return jobs if jobs is not None and jobs._loop is not None else None


class Stopped(Exception):
    """The application stopped admitting work while a job was waiting on it."""


def stopping() -> bool:
    event = _stop.get()
    return event is not None and event.is_set()


def items[T](values: Iterable[T]) -> Iterator[T]:
    """Accept one complete album operation at a time, until shutdown."""
    for value in values:
        if stopping():
            return
        yield value


def reserve(album: Album) -> album_writes.Reservation | None:
    """Busy albums wait for the next maintenance pass, using its new inventory."""
    if stopping():
        return None
    try:
        return album_writes.current().reserve(album.folders, interactive=False)
    except album_writes.Busy:
        # Another operation owns the outcome; maintenance can retry later.
        return None


class Jobs:
    def __init__(self, *, workers: int = 4) -> None:
        self.writes = album_writes.Owner()
        # Basic auth runs before request admission. Limit its CPU work
        # independently so it cannot occupy the workers serving /healthz.
        self.passwords = async_workers.Workers(2, "password-check")
        # Coroutines orchestrate work; these pools perform only blocking steps.
        # Music-filesystem reads use io. Admitted mutations use write_io, whose
        # capacity matches admission so writes cannot queue behind those reads.
        # Configuration and process-local diagnostics have separate local_io
        # capacity, keeping Settings and health checks independent of a slow NAS.
        self.io = async_workers.Workers(workers, "background-files")
        self.write_io = async_workers.Workers(self.writes.capacity, "album-write")
        self.local_io = async_workers.Workers(2, "local-files")
        # A health probe may block in a mount even after the HTTP deadline.
        # Limit that to one thread without borrowing a reader or local slot.
        self.probe_io = async_workers.Workers(1, "music-probe")
        self.musicbrainz: mb_client.Client | None = None
        self.cover_archive: Archive | None = None
        # Workers can start passes or stop admissions. Guard their shared
        # admission records briefly; never hold this thread lock across I/O.
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._active: set[str] = set()
        self._passes_paused = False
        # A marker exists before an off-loop submission reaches the loop, so
        # shutdown also drains accepted passes whose task has not started yet.
        self._running: set[Future[None]] = set()
        self._shutdown = Shutdown("background jobs")
        self.store = job_store.JobStore()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._async_again: dict[str, Callable[[], Coroutine[Any, Any, object]]] = {}
        # Task collections below belong to the loop alone.
        self._tasks: set[asyncio.Task[Any]] = set()
        self._reads: set[asyncio.Task[Any]] = set()

    def attach_loop(self) -> None:
        self._loop = asyncio.get_running_loop()

    def owns_current_job(self) -> bool:
        """This context belongs to a job that close() still has to drain."""
        return _stop.get() is self._stop

    def sync[T](self, fn: Callable[[], Coroutine[Any, Any, T]], *, completing: bool = False) -> T:
        """Join loop-owned storage from a synchronous worker.

        An accepted file write, or a cache-only read completing an owned job,
        may pass `completing`: close() keeps storage alive until those owners
        drain. This does not admit a stopped background job's next HTTP request.
        """
        if self._stop.is_set() and not completing:
            raise Stopped
        if self._loop is None or not self._loop.is_running():
            raise RuntimeError("Provider caches require the application lifespan")
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None  # A synchronous worker has no running event loop.
        if loop is self._loop:
            raise RuntimeError("Use the async cache API on the application event loop")
        try:
            return asyncio.run_coroutine_threadsafe(fn(), self._loop).result()
        except FutureCancelledError:
            if self._stop.is_set():
                raise Stopped from None
            raise

    def _context(self) -> contextvars.Context:
        context = contextvars.Context()
        context.run(_stop.set, self._stop)
        context.run(album_writes._owner.set, self.writes)
        context.run(mb_client._current.set, self.musicbrainz)
        context.run(_current.set, self)
        return context

    @contextmanager
    def pause_passes(self) -> Iterator[bool]:
        """Exclude named passes during demo replacement, or refuse if one owns work.

        The reset itself is an accepted request. Other reads can finish against
        their captured generation. The admission lock never spans filesystem I/O.
        """
        with self._lock:
            ready = not self._passes_paused and all(
                name.startswith("request-action:") for name in self._active
            )
            if ready:
                self._passes_paused = True
        try:
            yield ready
        finally:
            if ready:
                with self._lock:
                    self._passes_paused = False

    def start_async(
        self,
        name: str,
        fn: Callable[[], Coroutine[Any, Any, object]],
        *,
        repeat: bool = False,
        on_unstarted: Callable[[], None] | None = None,
    ) -> bool:
        """Admit on any thread, run and own the pass on the application loop.

        One named pass runs at a time; repeat coalesces requests into one
        follow-up using the latest callback. Passes start without request IDs.
        The completion is registered before scheduling, so shutdown also drains
        work that has not started yet. Graceful stop cancels owned reads only.
        A forced stop before the first instruction leaves cleanup to the
        launcher, including any reservation handed over at admission.
        """
        with self._lock:
            if self._stop.is_set() or self._loop is None or self._passes_paused:
                return False
            if name in self._active:
                if repeat:
                    self._async_again[name] = fn
                    return True
                return False
            if len(self._active) >= 24:
                return False
            future: Future[None] = Future()
            self._active.add(name)
            self._running.add(future)
            try:
                self._loop.call_soon_threadsafe(
                    self._launch_async, name, fn, future, on_unstarted, context=self._context()
                )
            except BaseException:
                self._active.remove(name)
                self._running.remove(future)
                raise
        future.add_done_callback(self._finished)
        return True

    def _launch_async(
        self,
        name: str,
        fn: Callable[[], Coroutine[Any, Any, object]],
        future: Future[None],
        on_unstarted: Callable[[], None] | None,
    ) -> None:
        started = False

        async def run() -> None:
            nonlocal started
            started = True
            await self._run_async(name, fn)

        def abandon() -> None:
            # Once started, _run_async releases its own name. Another pass
            # could already have claimed that name by the time finished runs.
            with self._lock:
                self._active.remove(name)
                self._async_again.pop(name, None)
            if on_unstarted is not None:
                on_unstarted()

        operation = run()
        try:
            task = asyncio.create_task(operation, name=name)
        except BaseException as error:
            operation.close()
            abandon()
            future.set_exception(error)
            if not isinstance(error, Exception):
                raise
            return
        self._tasks.add(task)

        def finished(done: asyncio.Task[None]) -> None:
            self._tasks.discard(done)
            if not started:
                abandon()
            if done.cancelled():
                future.cancel()
            elif (error := done.exception()) is not None:
                future.set_exception(error)
            else:
                future.set_result(None)

        task.add_done_callback(finished)

    async def _run_async(self, name: str, fn: Callable[[], Coroutine[Any, Any, object]]) -> None:
        released = False
        try:
            while True:
                try:
                    await fn()
                except Stopped:
                    # Shutdown refused/cancelled a read. No result was lost.
                    return
                except Exception as error:
                    # Completion owns the Activity mirror as well as the job.
                    await activity.log_async(
                        self.store.events,
                        partial(log.error, "background %s failed", name, exc_info=error),
                    )
                with self._lock:
                    again = self._async_again.pop(name, None)
                    if again is None or self._stop.is_set():
                        self._active.remove(name)
                        released = True
                        return
                    fn = again
        finally:
            if not released:
                with self._lock:
                    self._active.remove(name)
                    self._async_again.pop(name, None)

    async def read[T](self, fn: Callable[[], Coroutine[Any, Any, T]]) -> T:
        """Own a cancellable read or wait, separately from pass completion."""
        if album_writes.executing():
            # The reservation owns this read through its accepted completion.
            # Shutdown cancels obsolete reads, never evidence owed by a write.
            return await fn()
        if self._stop.is_set():
            raise Stopped
        task = asyncio.create_task(fn())
        self._reads.add(task)
        try:
            return await task
        except asyncio.CancelledError:
            if self._stop.is_set():
                raise Stopped from None
            raise
        finally:
            self._reads.discard(task)

    async def complete[T](self, fn: Callable[[], Awaitable[T]]) -> T:
        """Accept one request action, retaining its context through shutdown.

        This shares the job admission bound; it creates no unbounded queue or
        extra executor. Callers serialize conflicting config/purchase mutations.
        """
        return await self._request(fn, protected=True)

    async def respond[T](self, fn: Callable[[], Awaitable[T]]) -> T:
        """Retain a live read response through rendering, but let its caller cancel.

        Closing waits for the response before disposing its storage/file pools.
        Cancellation still abandons queued reads; executing SQL drains in-store.
        """
        return await self._request(fn, protected=False)

    async def _request[T](self, fn: Callable[[], Awaitable[T]], *, protected: bool) -> T:
        waiter = asyncio.current_task()
        assert waiter is not None
        if waiter.cancelling():
            raise asyncio.CancelledError
        future: Future[None] = Future()
        name = f"request-action:{id(future)}"
        with self._lock:
            if self._stop.is_set():
                raise Stopped
            if len(self._active) >= 24:
                raise album_writes.Busy("The job queue is full; try again when a job finishes")
            self._active.add(name)
            self._running.add(future)

        async def finish() -> T:
            token = _stop.set(self._stop)
            try:
                with (
                    using(self),
                    album_writes.using(self.writes),
                    mb_client.using(self.musicbrainz),
                ):
                    try:
                        return await fn()
                    except Exception as error:
                        # Accepted-action boundary: a disconnected requester
                        # must not make an unhandled completion failure silent.
                        if protected:
                            await activity.log_async(
                                self.store.events,
                                partial(log.error, "Accepted action failed", exc_info=error),
                            )
                        raise
            finally:
                _stop.reset(token)

        try:
            task = asyncio.create_task(finish(), name=name)
        except BaseException:
            with self._lock:
                self._active.remove(name)
                self._running.discard(future)
            raise

        def finished(done: asyncio.Task[T]) -> None:
            # The caller may have left. Retrieve failure after the completion's
            # own recording, and release the marker waited on by shutdown.
            # A cancelled response might never have entered finish(), so its
            # admission belongs to this callback rather than that body's finally.
            with self._lock:
                self._active.remove(name)
            self._tasks.discard(done)
            if not done.cancelled():
                done.exception()
            future.set_result(None)
            self._finished(future)

        self._tasks.add(task)
        task.add_done_callback(finished)
        return await asyncio.shield(task) if protected else await task

    def _stop_reads(self) -> None:
        self.store.refreshes.stop()
        for task in self._reads:
            task.cancel()

    async def start_write_async(
        self, folders: Iterable[Path], fn: Callable[[], Awaitable[object]]
    ) -> str | None:
        """Accept an async album completion after resolving paths off-loop."""
        try:
            reservation = await self.writes.reserve_async(folders, self.io, interactive=True)
        except album_writes.Busy as error:
            return str(error)
        accepted = False
        try:
            accepted = self.start_async(
                f"album-write:{id(reservation)}",
                lambda: reservation.run_complete_async(fn, self.write_io),
                on_unstarted=reservation.release,
            )
            return None if accepted else "Harmonist is stopping or its job queue is full"
        finally:
            if not accepted:
                reservation.release()

    def _finished(self, future: Future[None]) -> None:
        with self._lock:
            self._running.discard(future)
        # Normal job errors are reported at the boundary above. Retrieve any
        # BaseException too, so the future never becomes an unobserved failure.
        if not future.cancelled() and (error := future.exception()) is not None:
            # A failed launch cannot run the pass's async Activity handler.
            log.error("background job terminated", exc_info=error, extra={"_activity": True})

    def stop(self) -> None:
        with self._lock:
            if self._stop.is_set():
                return
            self._stop.set()
            self._async_again.clear()
            self.writes.stop()
            if self._loop is not None and not self._loop.is_closed():
                # Repeated disposal after loop teardown has no live reads left.
                self._loop.call_soon_threadsafe(self._stop_reads)

    def running(self, name: str) -> bool:
        with self._lock:
            return name in self._active

    async def close(self) -> None:
        self.stop()
        await self._shutdown.wait(self._close)

    async def _close(self) -> None:
        await self.drain()
        await self.passwords.close()
        await self.write_io.close()
        await self.local_io.close()
        await self.probe_io.close()
        # File workers can still be joining an accepted record after their
        # request went away. Storage must outlive every worker using its bridge.
        await self.io.close()
        await self.store.close()

    async def drain(self) -> None:
        """Finish accepted jobs/writes while retaining their shared resources.

        The scanner can owe a final publication after this drain. Its cache
        preparation must finish before close() disposes of storage.
        """
        self.stop()
        await self.wait_idle()
        # Synchronous routes run on Starlette's workers, outside these pools.
        # Their accepted writes still own audit/history and publication, so
        # application resources must outlive those reservations as well.
        await asyncio.to_thread(self.writes.wait_idle)

    async def wait_idle(self) -> None:
        """Wait for admitted jobs and their coalesced work to finish."""
        while True:
            with self._lock:
                running = tuple(self._running)
            if not running:
                return
            await asyncio.shield(
                asyncio.gather(
                    *(asyncio.wrap_future(future) for future in running), return_exceptions=True
                )
            )

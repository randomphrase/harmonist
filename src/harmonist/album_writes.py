"""Application-owned admission for complete album mutations.

Reservations exclude overlapping folders from acceptance through audit, History
and inventory publication. Execution is separately bounded: queued interactive
writes take the next slot before a background pass starts another item. The
reservation travels with the operation, so nested tag/sidecar helpers share it.
Async passes wait for execution capacity on the loop; complete filesystem
operations still run on bounded workers, through recording and publication.
"""

from __future__ import annotations

import asyncio
import contextvars
import threading
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from functools import wraps
from inspect import signature
from pathlib import Path
from typing import ParamSpec, TypeVar

from . import async_workers
from .models import Album

P = ParamSpec("P")
T = TypeVar("T")


class Busy(Exception):
    """An overlapping write, full queue or shutdown refused admission."""


def _overlap(left: Iterable[Path], right: Iterable[Path]) -> bool:
    return any(a == b or a in b.parents or b in a.parents for a in left for b in right)


class Owner:
    def __init__(self, *, capacity: int = 2, pending: int = 8) -> None:
        self._condition = threading.Condition()
        self._reservations: list[Reservation] = []
        self._waiters: set[asyncio.Future[None]] = set()
        self._capacity = capacity
        self._limit = pending
        self._active = 0
        self._ended = 0
        self._stopping = False
        self.on_completed: Callable[[frozenset[Path]], None] | None = None
        self.on_completed_async: Callable[[frozenset[Path]], Awaitable[None]] | None = None
        self.pass_lock = threading.Lock()
        self.queue_lock = threading.Lock()
        self.queue: dict[str, str] = {}
        self.artwork_queue: dict[str, str] = {}
        self.lyrics_queue: dict[str, str] = {}
        # A selection of artist updates (#1078), by each NFO's file key. Kept
        # here because it shares `pass_lock` with the albums' selections; its
        # writes go through the artist runtime, never a reservation, which
        # would hold every album beneath the artist's folder.
        self.artist_queue: dict[str, str] = {}

    @property
    def capacity(self) -> int:
        """Execution workers and admission share one bound on active writes."""
        return self._capacity

    def reserve(self, folders: Iterable[Path], *, interactive: bool = True) -> Reservation:
        paths = frozenset(folder.absolute() for folder in folders)
        wanted = frozenset(folder.resolve() for folder in paths)
        return self._reserve(paths, wanted, interactive)

    async def reserve_async(
        self, folders: Iterable[Path], io: async_workers.Workers, *, interactive: bool = False
    ) -> Reservation:
        paths = frozenset(folder.absolute() for folder in folders)
        # Resolving aliases may touch a NAS. Cancellation here leaves no claim:
        # the worker only returns paths, and admission happens back on the loop.
        wanted = await io.run(lambda: frozenset(folder.resolve() for folder in paths))
        waiter = asyncio.current_task()
        assert waiter is not None
        if waiter.cancelling():
            raise asyncio.CancelledError
        return self._reserve(paths, wanted, interactive)

    def _reserve(
        self, paths: frozenset[Path], wanted: frozenset[Path], interactive: bool
    ) -> Reservation:
        if not wanted:
            raise ValueError("A write must name its folders")
        with self._condition:
            if self._stopping:
                raise Busy("Harmonist is stopping")
            if any(_overlap(wanted, r.folders) for r in self._reservations):
                raise Busy("This album is already being written")
            if len(self._reservations) >= self._limit:
                raise Busy("The write queue is full; try again when a write finishes")
            reservation = Reservation(self, wanted, paths, interactive)
            self._reservations.append(reservation)
            return reservation

    def _notify(self) -> None:
        """Wake both kinds of waiter while holding the shared condition."""
        self._condition.notify_all()
        for waiter in self._waiters:
            waiter.get_loop().call_soon_threadsafe(_wake, waiter)

    def writing(self, folders: Iterable[Path]) -> bool:
        # Snapshot paths are already absolute. Do not resolve them on the loop
        # just to draw status; admission resolves aliases on its worker.
        with self._condition:
            return any(_overlap(folders, r.folders | r.paths) for r in self._reservations)

    def any_writing(self) -> bool:
        with self._condition:
            return bool(self._reservations)

    def ended(self) -> int:
        with self._condition:
            return self._ended

    def stop(self) -> None:
        with self._condition:
            self._stopping = True
            self._condition.notify_all()

    def wait_idle(self) -> None:
        """Drain every admitted mutation, including synchronous request workers."""
        with self._condition:
            self._condition.wait_for(lambda: not self._reservations)


class Reservation:
    def __init__(
        self, owner: Owner, folders: frozenset[Path], paths: frozenset[Path], interactive: bool
    ) -> None:
        self.owner = owner
        self.folders = folders
        self.paths = paths
        self.interactive = interactive
        self._active = False
        self._released = False
        self._published = False
        self._after_release: Callable[[], None] | None = None

    def publish(self) -> None:
        if not self._published and self.owner.on_completed is not None:
            self.owner.on_completed(self.paths)
            self._published = True

    async def publish_tree(self, io: async_workers.Workers, refresh: Callable[[], None]) -> None:
        """A directory rename needs a full walk under the reservation.
        A targeted refresh can only replace already-known album paths."""
        await io.run(refresh)
        self._published = True

    async def publish_async(self, io: async_workers.Workers) -> None:
        """Await the inventory's database evidence without a file-worker bridge."""
        if self._published:
            return
        if self.owner.on_completed_async is None:
            await io.run(self.publish)
        else:
            await self.owner.on_completed_async(self.paths)
            self._published = True

    def run(self, fn: Callable[[], T]) -> T:
        with self.executing():
            return fn()

    def _ready(self) -> bool:
        return self.owner._active < self.owner._capacity and (
            self.interactive
            or not any(r.interactive and not r._active for r in self.owner._reservations)
        )

    def _activate(self) -> None:
        self._active = True
        self.owner._active += 1
        self.owner._notify()

    async def _acquire(self) -> None:
        while True:
            with self.owner._condition:
                if self._ready():
                    self._activate()
                    return
                waiter = asyncio.get_running_loop().create_future()
                self.owner._waiters.add(waiter)
            try:
                await waiter
            finally:
                with self.owner._condition:
                    self.owner._waiters.discard(waiter)

    async def run_async(
        self,
        fn: Callable[[], T],
        io: async_workers.Workers,
        *,
        prepare: Callable[[], Awaitable[None]] | None = None,
    ) -> T:
        """Finish an accepted write even if its pass is cancelled.

        Keep the pass's claim and progress alive until this album is published.
        Cancellation is then delivered before it can accept another album.
        The owned task also covers waiting for a worker and failed submission.
        """
        return await self.run_complete_async(lambda: io.run(fn), io, prepare=prepare)

    async def run_complete_async(
        self,
        fn: Callable[[], Awaitable[T]],
        io: async_workers.Workers,
        *,
        prepare: Callable[[], Awaitable[None]] | None = None,
    ) -> T:
        """Own an async completion across evidence reads, file work and publication.

        File steps inherit this reservation through their worker context. A
        native storage/provider wait holds admission but consumes no file worker.
        """
        operation = self._complete(fn, io, prepare)
        try:
            task = asyncio.create_task(operation)
        except BaseException:
            operation.close()
            self.release()
            raise
        cancelled = False
        while True:
            try:
                result = await asyncio.shield(task)
                break
            except asyncio.CancelledError:
                # Acceptance promised completion. Defer the pass's cancellation,
                # including repeated requests, without cancelling its write.
                if task.cancelled():
                    # Forced teardown can cancel the task before _complete's
                    # finally exists (#1234). Release is idempotent if it ran.
                    self.release()
                    raise
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError
        return result

    async def _complete(
        self,
        fn: Callable[[], Awaitable[T]],
        io: async_workers.Workers,
        prepare: Callable[[], Awaitable[None]] | None,
    ) -> T:
        try:
            await self._acquire()
            token = _reservation.set(self)
            try:
                with using(self.owner):
                    if prepare is not None:
                        await prepare()
                    try:
                        return await fn()
                    finally:
                        # Publication can reread changed directories and records.
                        # Keep the reservation and worker context through it.
                        await self.publish_async(io)
            finally:
                _reservation.reset(token)
        finally:
            self.release()

    @contextmanager
    def executing(self) -> Iterator[None]:
        owner = self.owner
        with owner._condition:
            if not self._active:
                while not self._ready():
                    owner._condition.wait()
                self._activate()
        token = _reservation.set(self)
        try:
            with using(owner):
                try:
                    yield
                finally:
                    self.publish()
        finally:
            _reservation.reset(token)
            self.release()

    def release(self) -> None:
        with self.owner._condition:
            if self._released:
                return
            self._released = True
            self.owner._reservations.remove(self)
            if self._active:
                self.owner._active -= 1
            self.owner._ended += 1
            self.owner._notify()
        # The follow-up may need these same folders. Admit it outside the lock,
        # but still within the completion that survives request cancellation.
        if self._after_release is not None:
            self._after_release()


def _wake(waiter: asyncio.Future[None]) -> None:
    if not waiter.done():
        waiter.set_result(None)


# Standalone synchronous callers have no application lifespan. Application
# workflows install Jobs.writes in their context; this fallback is not their owner.
_standalone = Owner()
_owner: contextvars.ContextVar[Owner] = contextvars.ContextVar(
    "album_write_owner", default=_standalone
)
_reservation: contextvars.ContextVar[Reservation | None] = contextvars.ContextVar(
    "album_write_reservation", default=None
)


def current() -> Owner:
    return _owner.get()


def executing() -> bool:
    """Whether this context is completing an accepted album mutation."""
    return _reservation.get() is not None


def after_release(start: Callable[[], None]) -> None:
    """Schedule one non-blocking follow-up after publication and folder release."""
    held = _reservation.get()
    if held is None or held._released:
        raise RuntimeError("A follow-up needs an active album write")
    if held._after_release is not None:
        raise RuntimeError("This album write already has a follow-up")
    held._after_release = start


@contextmanager
def using(owner: Owner) -> Iterator[None]:
    token = _owner.set(owner)
    try:
        yield
    finally:
        _owner.reset(token)


def run[T](folders: Iterable[Path], fn: Callable[[], T], *, interactive: bool = True) -> T:
    paths = tuple(folders)
    wanted = frozenset(folder.resolve() for folder in paths)
    held = _reservation.get()
    if held is not None:
        if not all(any(p == q or q in p.parents for q in held.folders) for p in wanted):
            raise RuntimeError("A nested write exceeded its reserved folders")
        return fn()
    return current().reserve(paths, interactive=interactive).run(fn)


def protect(
    folder: str, *, paths: str | None = None, interactive: bool = True
) -> Callable[[Callable[P, T]], Callable[P, T]]:
    """Guard a synchronous domain operation, including its initial disk reads.

    An outer route/pass keeps the same reservation through publication. Direct
    CLI callers get the same exclusion and bound without needing an executor.
    """

    def decorate(fn: Callable[P, T]) -> Callable[P, T]:
        parameters = signature(fn)

        @wraps(fn)
        def protected(*args: P.args, **kwargs: P.kwargs) -> T:
            values = parameters.bind(*args, **kwargs).arguments
            value = values[folder]
            folders = values.get(paths) if paths else None
            if not folders:
                folders = value.folders if isinstance(value, Album) else [value]
            return run(folders, lambda: fn(*args, **kwargs), interactive=interactive)

        return protected

    return decorate


def ended() -> int:
    return current().ended()


def writing(album: Album) -> bool:
    return current().writing(album.folders)


def any_writing() -> bool:
    return current().any_writing()


def publish() -> None:
    """Publish early when an outcome needs the new inventory (e.g. a merge)."""
    held = _reservation.get()
    if held is not None:
        held.publish()


async def publish_async(io: async_workers.Workers) -> None:
    """Publish an accepted async action before reporting its new identity."""
    held = _reservation.get()
    if held is not None:
        await held.publish_async(io)


def snapshot(folders: Iterable[Path]) -> tuple[tuple[Path, int, int, int], ...]:
    """Cheap local-input guard for a page Apply waiting for write capacity."""
    entries = []
    for folder in folders:
        for path in sorted(folder.iterdir()):
            stat = path.stat()
            entries.append((path, stat.st_ino, stat.st_size, stat.st_mtime_ns))
    return tuple(entries)

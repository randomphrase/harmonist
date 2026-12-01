"""Application-owned admission for complete album mutations.

Reservations exclude overlapping folders from acceptance through audit, History
and inventory publication. Execution is separately bounded: queued interactive
writes take the next slot before a background pass starts another item. The
reservation travels with the operation, so nested tag/sidecar helpers share it.
Filesystem work remains synchronous and must be called off the event loop.
"""

from __future__ import annotations

import contextvars
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from functools import wraps
from inspect import signature
from pathlib import Path
from typing import ParamSpec, TypeVar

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
        self._capacity = capacity
        self._limit = pending
        self._active = 0
        self._ended = 0
        self._stopping = False
        self.on_completed: Callable[[frozenset[Path]], None] | None = None
        self.pass_lock = threading.Lock()
        self.queue_lock = threading.Lock()
        self.queue: dict[str, str] = {}
        self.artwork_queue: dict[str, str] = {}
        # A selection of artist updates (#1078), by each NFO's file key. Kept
        # here because it shares `pass_lock` with the albums' selections; its
        # writes go through the artist runtime, never a reservation, which
        # would hold every album beneath the artist's folder.
        self.artist_queue: dict[str, str] = {}

    def reserve(self, folders: Iterable[Path], *, interactive: bool = True) -> Reservation:
        paths = frozenset(folder.absolute() for folder in folders)
        wanted = frozenset(folder.resolve() for folder in paths)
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

    def publish(self) -> None:
        if not self._published and self.owner.on_completed is not None:
            self.owner.on_completed(self.paths)
            self._published = True

    def run(self, fn: Callable[[], T]) -> T:
        with self.executing():
            return fn()

    @contextmanager
    def executing(self) -> Iterator[None]:
        owner = self.owner
        with owner._condition:
            while owner._active >= owner._capacity or (
                not self.interactive
                and any(r.interactive and not r._active for r in owner._reservations)
            ):
                owner._condition.wait()
            self._active = True
            owner._active += 1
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
            self.owner._condition.notify_all()


_standalone = Owner()
_owner: contextvars.ContextVar[Owner] = contextvars.ContextVar(
    "album_write_owner", default=_standalone
)
_reservation: contextvars.ContextVar[Reservation | None] = contextvars.ContextVar(
    "album_write_reservation", default=None
)


def current() -> Owner:
    return _owner.get()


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


def snapshot(folders: Iterable[Path]) -> tuple[tuple[Path, int, int, int], ...]:
    """Cheap local-input guard for a page Apply waiting for write capacity."""
    entries = []
    for folder in folders:
        for path in sorted(folder.iterdir()):
            stat = path.stat()
            entries.append((path, stat.st_ino, stat.st_size, stat.st_mtime_ns))
    return tuple(entries)

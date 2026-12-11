"""Which images Harmonist squished to fit, and from what (#888).

A squished copy is a different file from the image that was picked, so every
question of the form "does the album carry this image?" has to count a copy as
its original: a replaced front (#886), a choice already honoured, a stand-in
(#663), a watch's proposal. The pairs are durable in `activity_store`; this
holds them in memory, because the Library asks for every album on every
status poll.

Read once and kept up to date as squishes are recorded. A store that can't be
read is asked again on the next call rather than remembered as empty.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING

from . import activity_store, album_writes, background

if TYPE_CHECKING:
    from .job_store import JobStore

log = logging.getLogger(__name__)

_lock = threading.Lock()
_known: dict[str, str] | None = None
_generation = -1
_revision = 0


@dataclass
class _Prepared:
    generation: int
    rows: Mapping[str, str] | None


_prepared: ContextVar[_Prepared | None] = ContextVar("image_provenance", default=None)


@contextmanager
def using(rows: Mapping[str, str]) -> Iterator[None]:
    """Supply one read's answer, including a degraded answer, to pure planning.

    Accepted writers always consult the current cache. Child tasks cannot keep
    using this snapshot after the read scope ends.
    """
    prepared = _Prepared(activity_store.generation(), rows)
    token = _prepared.set(prepared)
    try:
        yield
    finally:
        prepared.rows = None
        _prepared.reset(token)


def _snapshot() -> tuple[tuple[int, int], dict[str, str] | None]:
    global _known, _generation, _revision
    with _lock:
        generation = activity_store.generation()
        if _generation != generation:
            _known = None
            _generation = generation
            _revision += 1
        return (_generation, _revision), _known


def _publish(stamp: tuple[int, int], rows: dict[str, str]) -> Mapping[str, str] | None:
    global _known
    with _lock:
        if stamp != (activity_store.generation(), _revision):
            return None
        if _known is None:
            _known = rows
        return _known


async def originals_async(store: JobStore) -> Mapping[str, str]:
    """Share cold SQL through publication, retrying if a reset or record won."""
    while True:
        stamp, known = _snapshot()
        if known is not None:
            return known

        async def load(stamp: tuple[int, int] = stamp) -> Mapping[str, str] | None:
            try:
                rows = await store.derived_images()
            except activity_store.StoreUnavailableError:
                # Already logged at the storage boundary. Preserve #888's
                # visible over-reporting of updates, but never cache failure.
                return {}
            return _publish(stamp, rows)

        result = await store.provenance_reads.run(stamp, load)
        if result is not None:
            return result


def originals() -> Mapping[str, str]:
    """Each squished image's digest, mapped to its original's; may read storage.

    A prepared scope or warm cache needs no I/O. A cold call reads SQL or joins
    the application's loop from a worker. Async planning awaits originals_async
    and supplies that answer with using(), including a degraded empty answer.

    Empty, and logged, when the store can't be read: copies then read as
    images of their own until it can, which shows as an update still to apply
    rather than hiding one."""
    prepared = _prepared.get()
    if (
        prepared is not None
        and prepared.rows is not None
        and prepared.generation == activity_store.generation()
        and not album_writes.executing()
    ):
        return prepared.rows
    while True:
        stamp, known = _snapshot()
        if known is not None:
            return known
        if jobs := background.current():
            # No cache lock crosses this bridge: completion can record a new
            # pair or replace the database while the SQL is in flight.
            return jobs.sync(
                lambda: originals_async(jobs.store),
                completing=album_writes.executing() or jobs.owns_current_job(),
            )
        try:
            rows = activity_store.derived_images()
        except activity_store.StoreUnavailableError:
            log.exception(
                "could not read which images were squished — each squished copy "
                "reads as an image of its own until the store can be read"
            )
            return {}
        result = _publish(stamp, rows)
        if result is not None:
            return result


def record(digest: str, *, original: str) -> None:
    """Remember that `digest` was squished from `original`, durably."""
    global _known, _revision
    generation = activity_store.generation()
    activity_store.record_derived_image(digest, original=original)
    with _lock:
        # Invalidate a cold load even when no warm mapping exists yet. Its
        # SELECT may have completed before this write reached SQLite.
        _revision += 1
        if generation != activity_store.generation():
            # SQL may have run on either side of the reset. Re-read the current
            # database: neither copy the old pair nor retain a warm map that
            # missed a write queued onto the replacement connection.
            _known = None
            return
        if _generation == generation and _known is not None:
            _known[digest] = original


def carried(digests: Iterable[str]) -> set[str]:
    """`digests`, with the original of each squished copy among them: what an
    album carrying them carries, for the questions that ask by digest."""
    known = originals()
    out = set(digests)
    out |= {known[d] for d in out if d in known}
    return out


def reset() -> None:
    """Forget what was read, so the next call reads the store (tests)."""
    global _known, _revision
    with _lock:
        _known = None
        _revision += 1

"""Independent, read-only passes over confirmed audio in the Library.

There is no stored cursor. The versioned evidence a manual check leaves
behind is also the checkpoint for a stopped or interrupted pass.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from heapq import nsmallest
from pathlib import Path

from . import acoustid, background
from .config import AcoustIDConfig
from .models import Album, AlbumState

TICK = timedelta(minutes=5)
BATCH = 20
RETRY = timedelta(days=1)
RECHECK_GAPS = timedelta(days=30)
RECHECK_LINKS = timedelta(days=180)


@dataclass(frozen=True)
class Candidate:
    album: Album
    path: Path
    signature: str
    due: datetime


@dataclass(frozen=True)
class Plan:
    total: int
    checked: int
    failed: int
    batch: list[Candidate]


def _plan(
    albums: list[Album],
    assessed: dict[str, acoustid.Assessment],
    gap_signatures: dict[Path, str],
    now: datetime,
    limit: int,
) -> Plan:
    total = checked = failed = 0

    def candidates() -> Iterator[Candidate]:
        nonlocal total, checked, failed
        for album in albums:
            checks = assessed[album.id].checks
            for (path, signature, _), check in zip(album.scanned_audio, checks, strict=True):
                total += 1
                if check.failed_at:
                    failed += 1
                    due = check.failed_at + RETRY
                elif check.answered_at:
                    checked += 1
                    if check.agreed:
                        continue
                    due = check.answered_at + (RECHECK_LINKS if check.linked else RECHECK_GAPS)
                else:
                    # New and changed files come first, including on a partial album.
                    due = datetime.min.replace(tzinfo=UTC)
                # Count failures as usual. Only a new file version or a manual
                # refresh warrants another attempt after confirmed audio damage.
                if due <= now and gap_signatures.get(path) != signature:
                    yield Candidate(album, path, signature, due)

    batch = nsmallest(limit, candidates(), key=lambda item: item.due)
    return Plan(total, checked, failed, batch)


async def plan(
    jobs: background.Jobs,
    inspector: acoustid.Inspector,
    albums: list[Album],
    *,
    now: datetime | None = None,
    limit: int = BATCH,
) -> Plan:
    eligible = [
        a
        for a in albums
        if a.state in (AlbumState.COMPLETE, AlbumState.INCOMPLETE)
        and a.sidecar
        and a.sidecar.mb_release_id
    ]
    assessed = await inspector.assess(jobs, eligible)
    gap_signatures = await jobs.store.audio_gap_signatures()
    return await jobs.io.run(
        partial(_plan, eligible, assessed, gap_signatures, now or datetime.now(UTC), limit)
    )


async def sweep(
    jobs: background.Jobs,
    inspector: acoustid.Inspector,
    albums: list[Album],
    keys: AcoustIDConfig,
    *,
    allowed: Callable[[Album], bool] = lambda album: True,
    now: datetime | None = None,
    limit: int = BATCH,
) -> None:
    """Spend at most half a tick starting work. A slow file can finish."""
    if not keys.background_enabled or background.stopping() or not inspector.background_ready:
        return
    generation = inspector.generation
    deadline = time.monotonic() + TICK.total_seconds() / 2
    work = await plan(jobs, inspector, albums, now=now, limit=limit)
    if not work.batch or inspector.generation != generation or time.monotonic() >= deadline:
        return

    def current(album: Album) -> bool:
        return not background.stopping() and time.monotonic() < deadline and allowed(album)

    await inspector.check_batch(
        jobs, keys, {item.path: (item.album, item.signature) for item in work.batch}, current
    )

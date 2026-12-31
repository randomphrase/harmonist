"""Opt-in, read-only timing checks. Cache evidence, never transcriptions."""

from __future__ import annotations

import hashlib
import logging
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from heapq import nsmallest
from pathlib import Path

from pydantic import TypeAdapter

from . import (
    activity,
    activity_store,
    album_files,
    background,
    gardener,
    lrclib,
    lyric_choices,
    lyric_coverage,
    lyric_writes,
    lyrics,
    sidecar,
)
from .config import GardenerConfig
from .formats.lyrics import Local
from .job_store import JobStore, LyricCheck
from .lyric_coverage import LyricsPlan, Significance, Timing
from .models import Album, AlbumState

log = logging.getLogger(__name__)
TICK = timedelta(minutes=5)
BATCH = 20
RECHECK = timedelta(days=30)
RETRY = timedelta(days=1)
_MATCHES = TypeAdapter(tuple[Timing, ...])


@dataclass(frozen=True)
class Target:
    album: Album
    path: Path
    stamp: str
    signature: str
    track_id: str

    def current(self, checks: dict[str, LyricCheck]) -> LyricCheck:
        return checks.get(self.signature) or LyricCheck(self.signature, self.stamp, None, None)


def _targets(album: Album) -> Iterator[Target]:
    sc = album.sidecar
    if (
        not sc
        or not sc.mb_release_id
        or album.state not in (AlbumState.COMPLETE, AlbumState.INCOMPLETE)
    ):
        return
    counts = Counter(tags.release_track_id for _, _, tags in album.scanned_audio)
    wordless = {tid: rec for tid, rec, _ in lyric_coverage.for_album(album).no_lyrics}
    for path, stamp, tags in album.scanned_audio:
        tid = tags.release_track_id
        if (
            not tid
            or not tid.strip()
            or counts[tid] != 1
            or tags.album_id != sc.mb_release_id
            or not (tags.artist or "").strip()
            or tags.unreadable
            or not tags.lyrics & Local.CAN_IMPROVE
            or tags.lyrics & (Local.UNREADABLE | Local.ADJACENT)
            or (tid in wordless and (not tags.recording_id or tags.recording_id == wordless[tid]))
        ):
            continue
        # Changes to unrelated sidecar fields don't invalidate a check.
        inputs = (stamp, sc.mb_release_id, tid, sc.lrclib.get(tid), sc.kept_lyric_copies.get(tid))
        signature = hashlib.sha256(repr(inputs).encode()).hexdigest()
        yield Target(album, path, stamp, signature, tid)


async def album_checks(store: JobStore, album: Album) -> dict[str, LyricCheck]:
    """The answers `plans` needs for one album, without loading the library's."""
    return await store.lyric_checks(
        matches_only=True, signatures=[target.signature for target in _targets(album)]
    )


def plans(albums: Sequence[Album], checks: dict[str, LyricCheck]) -> dict[str, LyricsPlan]:
    """Rebuild only current proposals. Rechecking an identical version keeps its selection."""
    result: dict[str, LyricsPlan] = {}
    files = {check.file for check in checks.values() if check.matches}
    for album in albums:
        if not any(stamp in files for _, stamp, _ in album.scanned_audio):
            continue
        matches: list[Timing] = []
        dates = []
        for target in _targets(album):
            saved = target.current(checks)
            if saved.matches and saved.checked_at:
                matches.extend(_MATCHES.validate_json(saved.matches))
                dates.append(saved.checked_at)
        if matches:
            ordered = tuple(sorted(matches, key=lambda m: (m.track_id, m.position)))
            digest = hashlib.sha256(_MATCHES.dump_json(ordered, by_alias=True)).hexdigest()
            result[album.id] = LyricsPlan(
                Significance.TIMING,
                digest,
                frozenset(m.track_id for m in matches),
                len(matches),
                ordered,
                datetime.fromisoformat(min(dates)),
            )
    return result


def _batch(
    albums: list[Album], checks: dict[str, LyricCheck], now: datetime, limit: int
) -> list[Target]:
    def due() -> Iterator[tuple[datetime, Target]]:
        for album in albums:
            for target in _targets(album):
                saved = target.current(checks)
                if saved.failed_at:
                    at = datetime.fromisoformat(saved.failed_at) + RETRY
                elif saved.checked_at:
                    at = datetime.fromisoformat(saved.checked_at) + RECHECK
                else:
                    at = datetime.min.replace(tzinfo=UTC)
                if at <= now:
                    yield at, target

    return [target for _, target in nsmallest(limit, due(), key=lambda pair: pair[0])]


class _Pass:
    """Deduplicate identical searches and records within this bounded pass."""

    def __init__(self, jobs: background.Jobs, provider: lrclib.Client):
        self.jobs = jobs
        self.provider = provider
        self.searches: lrclib.Searches = {}
        self.previews: dict[int, lrclib.Preview] = {}

    async def check(self, row: lyrics.Track) -> tuple[Timing, ...]:
        targets = row.upgrade_targets()
        if not targets or not row.duration_ms or not row.title or not row.release_track_id:
            return ()
        [result] = await self.provider.search(self.jobs, [row], answers=self.searches)
        if result.error and not result.candidates:
            raise lrclib.Unavailable(result.error)
        candidates = {item.id: item for item in result.candidates}
        matched = []
        for record, positions in result.suggestions.items():
            if not any(i in targets for i in positions):
                continue
            if record not in self.previews:
                self.previews[record] = await self.provider.preview(self.jobs, record)
            preview = self.previews[record]
            if preview.version in row.rejected:
                continue
            upgrade = row.upgrade(preview.source)
            if not upgrade or upgrade.kind != "Timing" or upgrade.position not in targets:
                continue
            source = targets.pop(upgrade.position)
            matched.append(
                Timing(
                    row.release_track_id,
                    row.content_key,
                    row.title,
                    upgrade.position,
                    row.can_edit_copies,
                    source.timing,
                    preview.source.timing,
                    candidates[record],
                    preview.version.digest,
                )
            )
        return tuple(matched)


def _timing_message(found: list[tuple[lyrics.Track, Timing]]) -> str:
    """Name each track as it was at discovery, sharing the timing labels across tracks."""
    groups: dict[str, list[str]] = defaultdict(list)
    for row, match in sorted(
        found, key=lambda item: (item[0].disc or 1, item[0].number or 0, item[1].position)
    ):
        title = " ".join(match.title.split())
        if row.number is not None:
            disc = f"{row.disc}." if row.disc is not None else ""
            title = f"{disc}{row.number} {title}"
        if match.multiple:
            title += f" (copy {match.position})"
        groups[f"{match.before} → {match.after}"].append(title)
    changes = " · ".join(f"{timing} for {', '.join(titles)}" for timing, titles in groups.items())
    return f"Lyrics timing available — {changes}"


async def sweep(
    jobs: background.Jobs,
    provider: lrclib.Client,
    albums: list[Album],
    routing: GardenerConfig,
    *,
    allowed: Callable[[Album], bool] = lambda album: True,
    now: datetime | None = None,
    limit: int = BATCH,
) -> bool:
    """Check a bounded number of files. Every completed file is a restart point."""
    if not routing.lyrics_background or provider.retry_in or background.stopping():
        return False
    now = now or datetime.now(UTC)
    deadline = time.monotonic() + TICK.total_seconds() / 2
    checks = await jobs.store.lyric_checks()
    todo = await jobs.io.run(partial(_batch, albums, checks, now, limit))
    batch = _Pass(jobs, provider)
    rows: dict[Path, lyrics.Track] = {}
    loaded: Album | None = None
    changed = False
    discoveries: dict[tuple[str, str], list[tuple[lyrics.Track, Timing]]] = defaultdict(list)
    for target in todo:
        album = target.album

        def current(album: Album = album) -> bool:
            return not background.stopping() and time.monotonic() < deadline and allowed(album)

        if not current():
            break
        previous = target.current(checks)
        token = lrclib.background_allowed.set(current)
        try:
            if loaded is not album:
                tracks = await jobs.io.run(partial(lyrics.read_album, album))
                rows = {t.path: t for t in tracks}
                loaded = album
            row = rows.get(target.path)
            if not row or row.release_track_id != target.track_id:
                raise OSError("Release track changed since the scan")
            if row.errors:
                raise OSError("Unreadable local lyrics")
            if album_files.signature(await jobs.io.run(target.path.stat)) != target.stamp:
                raise OSError("File changed since the scan")
            matches = await batch.check(row)
            if not current():
                break
        except lrclib.Paused:
            break
        except lrclib.Unavailable as error:
            log.warning(
                "LRCLIB timing check for %s failed: %s (backoff %.0fs)",
                target.track_id,
                error,
                provider.retry_in,
                extra={"_activity": True},
            )
            if not previous.failed_at:
                await activity.record_async(
                    jobs.store.events,
                    f"LRCLIB timing check paused — {error}",
                    activity_store.Level.WARNING,
                    album_id=album.id,
                    album_label=album.label,
                )
            await jobs.store.remember_lyric_check(
                replace(previous, file=target.stamp, failed_at=now.isoformat())
            )
            break
        except OSError, sidecar.InvalidSidecarError, sidecar.UnsupportedSchemaVersionError:
            log.exception(
                "Cannot read album for lyric timing check %s", album.id, extra={"_activity": True}
            )
            await jobs.store.remember_lyric_check(
                replace(previous, file=target.stamp, failed_at=now.isoformat())
            )
            continue
        finally:
            lrclib.background_allowed.reset(token)
        if previous.failed_at:
            log.info("LRCLIB timing check recovered for %s", target.track_id)
        data = _MATCHES.dump_json(matches, by_alias=True).decode() if matches else None
        await jobs.store.remember_lyric_check(
            LyricCheck(target.signature, target.stamp, now.isoformat(), data)
        )
        if data != previous.matches:
            changed = True
            if matches and gardener.lyrics_records(
                Significance.TIMING, routing.lyrics_activity_from
            ):
                prior = _MATCHES.validate_json(previous.matches) if previous.matches else ()
                for match in matches:
                    if match not in prior:
                        discoveries[album.id, album.label].append((row, match))
    # A pause or rate limit can end the pass part way through an album.
    for (album_id, label), found in discoveries.items():
        with activity_store.outside_action(), activity_store.action():
            await activity.record_async(
                jobs.store.events, _timing_message(found), album_id=album_id, album_label=label
            )
    return changed


async def reviewed_versions(
    jobs: background.Jobs,
    provider: lrclib.Client,
    album: Album,
    fingerprint: str,
) -> tuple[LyricsPlan, dict[int, lrclib.Preview]]:
    """Re-read just the versions the user saw. A changed answer needs fresh discovery."""
    checks = await album_checks(jobs.store, album)
    plan = plans([album], checks).get(album.id)
    if not plan or plan.fingerprint != fingerprint:
        raise lyric_choices.Stale("The timing suggestions changed. Review them again.")
    previews: dict[int, lrclib.Preview] = {}
    for match in plan.timing:
        if match.record not in previews:
            previews[match.record] = await provider.preview(jobs, match.record)
        if previews[match.record].version.digest != match.digest:
            (asked,) = (t for t in _targets(album) if t.track_id == match.track_id)
            await jobs.store.forget_lyric_check(checks[asked.signature])
            raise lyric_choices.Stale("The timing suggestion changed. Check the album again.")
    return plan, previews


async def review(
    jobs: background.Jobs,
    provider: lrclib.Client,
    album: Album,
    fingerprint: str,
    *,
    current: Callable[[], Album | None],
    decline: bool,
) -> bool:
    """Run under the same album reservation and per-album action as cleanup."""
    level = activity_store.Level.INFO
    try:
        latest = current()
        if not latest:
            raise lyric_choices.Stale("Timing checks are off or the album changed.")
        plan, previews = await reviewed_versions(jobs, provider, latest, fingerprint)
        refreshed = current()
        if not refreshed:
            raise lyric_choices.Stale("The album changed. Review it again.")
        count = await jobs.write_io.run(
            partial(lyric_writes.apply_timing, refreshed, plan, previews, decline=decline)
        )
        outcome = "Declined lyric timing" if decline else "Updated lyrics tags"
        message = f"{outcome} — {count} track{'s' if count != 1 else ''}"
    except (lyric_choices.Stale, lrclib.Unavailable) as error:
        level = activity_store.Level.WARNING
        message = f"Lyric timing skipped — {error}"
    except Exception:
        # A failed album must not strand the rest of a reviewed selection.
        log.exception("Could not update lyric timing for %s", album.id, extra={"_activity": True})
        level = activity_store.Level.ERROR
        message = "Couldn’t update lyric timing. Check History and the server log."
    await activity.record_async(
        jobs.store.events, message, level, album_id=album.id, album_label=album.label
    )
    return level == activity_store.Level.INFO

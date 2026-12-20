"""On-demand evidence about audio. Nothing here proposes an assignment.

One inspection at a time bounds decoding on a NAS and shares the service
budget across browsers. The only persistent observations belong to a version
of a file. The expected recording always comes from the current release.
"""

from __future__ import annotations

import asyncio
import gzip
import logging
import os
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import cached_property, partial
from pathlib import Path
from typing import Final, Literal
from urllib.parse import urlencode
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field

from . import (
    activity,
    album_files,
    fingerprint_preview,
    formats,
    mb_cache,
    mb_lookup,
    tagger,
    track_structure,
)
from .background import Jobs
from .config import AcoustIDConfig
from .job_store import AudioObservation
from .models import Album, Release
from .transforms import TaggingChoices

log = logging.getLogger(__name__)

#: AcoustID asks developers to ship their public application key with the
#: client (https://acoustid.org/webservice). Each owner supplies a personal key.
APPLICATION_KEY: Final = "IgJ23KtctP"
_KEY_ERROR = "AcoustID rejected the lookup. Check your personal key in Settings."


class Fingerprint(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    duration: float = Field(gt=0, allow_inf_nan=False)
    fingerprint: str = Field(min_length=1, pattern=r"^[a-zA-Z0-9_-]+=*$")


class Artist(BaseModel):
    name: str
    joinphrase: str | None = None


class Recording(BaseModel):
    id: UUID
    title: str | None = None
    artists: list[Artist] = Field(default_factory=list)

    @property
    def artist(self) -> str:
        return "".join(
            artist.name + (artist.joinphrase or (", " if i + 1 < len(self.artists) else ""))
            for i, artist in enumerate(self.artists)
        )


class Match(BaseModel):
    id: UUID
    score: float = Field(ge=0, le=1)
    recordings: list[Recording] = Field(default_factory=list)


class Answer(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    status: Literal["ok"]
    results: list[Match]


class InspectionError(Exception):
    """A safe explanation for the owner, without provider text or keys."""


class ServiceUnavailable(InspectionError):
    """The next file would hit the same failure. Stop the album here."""


async def calculate(path: Path) -> Fingerprint:
    try:
        process = await asyncio.create_subprocess_exec(
            "fpcalc",
            "-json",
            str(path.absolute()),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError as exc:
        raise ServiceUnavailable("Install Chromaprint’s fpcalc to check audio.") from exc
    try:
        async with asyncio.timeout(60):
            output, _ = await process.communicate()
    except TimeoutError as exc:
        raise InspectionError("Fingerprinting took too long. Try again.") from exc
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode != 0:
        raise InspectionError("Couldn’t fingerprint this file. It may be too short or unreadable.")
    return Fingerprint.model_validate_json(output)


@dataclass(frozen=True)
class AssignedRecording:
    id: str
    title: str
    artist: str


@dataclass(frozen=True)
class Track:
    number: str
    title: str
    artist: str
    expected: AssignedRecording | None


@dataclass(frozen=True)
class Evidence:
    file: str
    track: Track
    colours: list[str]
    release_available: bool
    answer: Answer | None
    checked: datetime | None
    error: str | None

    @cached_property
    def assigned_match(self) -> Match | None:
        """The strongest fingerprint result that actually links to the assignment."""
        if not self.track.expected or not self.answer:
            return None
        expected = self.track.expected.id
        return max(
            (m for m in self.answer.results if any(str(r.id) == expected for r in m.recordings)),
            key=lambda m: m.score,
            default=None,
        )

    @property
    def lists_assigned(self) -> bool | None:
        """Only compare an assigned recording against a nonempty set of links."""
        if (
            not self.track.expected
            or not self.answer
            or not any(m.recordings for m in self.answer.results)
        ):
            return None
        return self.assigned_match is not None

    @property
    def display_matches(self) -> list[Match]:
        """Lead with the agreement, keeping other links with their original scores."""
        matches = self.answer.results if self.answer else []
        best = self.assigned_match
        if best is None or not self.track.expected:
            return matches
        expected = self.track.expected.id
        links = sorted(best.recordings, key=lambda r: str(r.id) != expected)
        first = best.model_copy(update={"recordings": links})
        return [first, *(m for m in matches if m is not best)]


@dataclass(frozen=True)
class Report:
    rows: list[Evidence]
    warning: str | None = None

    def agrees(self, row: Evidence) -> bool:
        # A failed refresh can leave an earlier answer on screen. Keep that
        # evidence visible with its date, even if it agreed at the time.
        return not self.warning and not row.error and row.lists_assigned is True

    @property
    def agreements(self) -> int:
        return sum(self.agrees(row) for row in self.rows)

    @property
    def summary(self) -> str:
        total = len(self.rows)
        if not total or self.warning:
            return ""
        agreed = self.agreements
        if agreed == total:
            if total == 1:
                return "This track is consistent with its MusicBrainz recording."
            count = "Both" if total == 2 else f"All {total}"
            return f"{count} tracks are consistent with their MusicBrainz recordings."

        different = sum(row.lists_assigned is False for row in self.rows if not row.error)
        unknown = total - agreed - different
        parts = []
        if agreed:
            verb = "agrees" if agreed == 1 else "agree"
            parts.append(f"{agreed} of {total} tracks {verb} with MusicBrainz.")
        if different:
            parts.append(
                "1 possible mismatch." if different == 1 else f"{different} possible mismatches."
            )
        if unknown:
            subject = "1 track" if unknown == 1 else f"{unknown} tracks"
            parts.append(f"{subject} couldn’t be compared.")
        return " ".join(parts)

    @property
    def checked(self) -> datetime | None:
        return max((r.checked for r in self.rows if r.checked), default=None)


def _signature(path: Path) -> str:
    s = path.stat()
    return f"{s.st_dev}:{s.st_ino}:{s.st_size}:{s.st_mtime_ns}:{s.st_ctime_ns}"


def _tracks(paths: list[Path], release: Release | None) -> list[Track]:
    # Tags can label a file, but only an established pairing can supply an
    # expected recording. Never use an editor proposal or infer it by order.
    tags = [formats.read_tags(p) for p in paths]
    targets = tagger.tagsets_for(release, TaggingChoices()) if release else []
    video = set(mb_lookup.video_media_of(release)) if release else set()
    audio = {i for i, t in enumerate(targets) if t.disc_num not in video}
    pairs = track_structure.pairs(tags, targets, audio)
    # A recording can have a different title from the track on this release.
    names = tagger.change_names(release) if release else {}
    tracks = []
    for path, local, slot in zip(paths, tags, pairs.slots, strict=True):
        assigned = targets[slot] if slot is not None else None
        expected = None
        if assigned and assigned.mb_track_id:
            expected = AssignedRecording(
                assigned.mb_track_id,
                names.get(assigned.mb_track_id) or assigned.title,
                assigned.artist,
            )
        number = f"{local.track_num:02}" if local.track_num is not None else ""
        if (
            number
            and local.disc_num
            and (local.disc_num > 1 or (assigned and assigned.disc_total > 1))
        ):
            number = f"{local.disc_num}.{number}"
        tracks.append(Track(number, local.title or path.name, local.artist or "", expected))
    return tracks


class Inspector:
    def __init__(self) -> None:
        self._busy = asyncio.Lock()
        self._next = 0.0
        self._backoff = 0

    async def lookup(
        self, client: httpx.AsyncClient, keys: AcoustIDConfig, audio: AudioObservation
    ) -> Answer:
        if self._backoff and self._next > time.monotonic():
            raise ServiceUnavailable("AcoustID is busy. Try again later.")
        await asyncio.sleep(max(0, self._next - time.monotonic()))
        data = urlencode(
            {"meta": "recordings", "duration": audio.duration, "fingerprint": audio.fingerprint}
        )
        self._next = time.monotonic() + 1 / 3
        response = await client.post(
            "https://api.acoustid.org/v2/lookup",
            headers={
                "Acoustid-App-Key": keys.app_key or APPLICATION_KEY,
                "Acoustid-User-Key": keys.user_key,
                "Content-Type": "application/x-www-form-urlencoded",
                "Content-Encoding": "gzip",
            },
            content=gzip.compress(data.encode()),
        )
        if response.status_code in (429, 503):
            self._backoff = min(300, max(5, self._backoff * 2))
            delay = response.headers.get("Retry-After", "")
            self._next = time.monotonic() + max(
                self._backoff, int(delay) if delay.isdecimal() and len(delay) <= 9 else 0
            )
            raise ServiceUnavailable("AcoustID is busy. Try again later.")
        if response.status_code in (401, 403):
            raise ServiceUnavailable(_KEY_ERROR)
        payload = response.json()
        if isinstance(payload, dict) and payload.get("status") == "error":
            detail = payload.get("error")
            if isinstance(detail, dict) and detail.get("code") in (4, 5, 21):
                raise ServiceUnavailable(_KEY_ERROR)
            raise InspectionError("AcoustID couldn't look up this fingerprint. Try again.")
        response.raise_for_status()
        answer = Answer.model_validate(payload)
        self._backoff = 0
        return answer

    async def _check(
        self,
        jobs: Jobs,
        paths: list[Path],
        saved: dict[str, AudioObservation],
        keys: AcoustIDConfig,
        errors: dict[Path, str],
    ) -> str | None:
        if self._busy.locked():
            return "Another audio check is running. Try again when it finishes."
        # Client construction loads the TLS certificate bundle from disk.
        async with (
            self._busy,
            await jobs.local_io.run(lambda: httpx.AsyncClient(timeout=15)) as client,
        ):
            for path in paths:
                try:
                    signature = await jobs.io.run(partial(_signature, path))
                    audio = saved.get(str(path))
                    if not audio or audio.signature != signature:
                        result = await calculate(path)
                        if await jobs.io.run(partial(_signature, path)) != signature:
                            errors[path] = "File changed during the check. Try again."
                            continue
                        audio = AudioObservation(
                            signature, result.fingerprint, max(1, round(result.duration))
                        )
                        await jobs.store.remember_audio(str(path), audio)
                        saved[str(path)] = audio
                    answer = await self.lookup(client, keys, audio)
                    updated = replace(
                        audio,
                        response=answer.model_dump_json(),
                        fetched_at=datetime.now(UTC).isoformat(),
                    )
                    await jobs.store.remember_audio(str(path), updated)
                    saved[str(path)] = updated
                except ServiceUnavailable as exc:
                    await activity.log_async(
                        jobs.store.events, partial(log.warning, "Audio check stopped: %s", exc)
                    )
                    return str(exc)
                except InspectionError as exc:
                    await activity.log_async(
                        jobs.store.events,
                        partial(log.warning, "Audio inspection failed for %s: %s", path, exc),
                    )
                    errors[path] = str(exc)
                except OSError, httpx.HTTPError, ValueError:
                    await activity.log_async(
                        jobs.store.events,
                        partial(log.exception, "AcoustID check failed for %s", path),
                    )
                    errors[path] = "Lookup failed. Try checking the audio again."
        return None

    async def report(
        self, jobs: Jobs, album: Album, keys: AcoustIDConfig, *, refresh: bool
    ) -> Report:
        assert album.sidecar and album.sidecar.mb_release_id
        paths = await jobs.io.run(partial(album_files.for_paths, album.folders))
        if not paths:
            return Report([], "No audio files are available.")
        saved = await jobs.store.audio_observations([str(p) for p in paths])
        errors: dict[Path, str] = {}
        warning = await self._check(jobs, paths, saved, keys, errors) if refresh else None
        if not saved and not refresh:
            return Report([])
        release = await mb_cache.stored_release_async(album.sidecar.mb_release_id, jobs.store)
        tracks = await jobs.io.run(partial(_tracks, paths, release))
        if not release:
            warning = (
                warning
                or "No saved MusicBrainz release. Refresh MusicBrainz to compare recordings."
            )
        root = Path(os.path.commonpath([p.parent for p in paths]))

        # Read the signature once per file, on the worker that decodes the
        # cached fingerprint. A stale observation supplies neither links nor colour.
        def preview(path: Path) -> tuple[str, list[str]]:
            signature = _signature(path)
            audio = saved.get(str(path))
            if audio and audio.signature == signature:
                return signature, fingerprint_preview.colours(audio.fingerprint)
            return signature, []

        previews = await jobs.io.run(lambda: [preview(p) for p in paths])
        rows = []
        for path, track, (signature, colours) in zip(paths, tracks, previews, strict=True):
            audio = saved.get(str(path))
            answer = None
            checked = None
            if audio and audio.signature == signature and audio.response and audio.fetched_at:
                try:
                    stamp = datetime.fromisoformat(audio.fetched_at)
                    if stamp.tzinfo is None:
                        raise ValueError("Missing AcoustID lookup timezone")
                    answer = Answer.model_validate_json(audio.response)
                    checked = stamp
                except ValueError:
                    await activity.log_async(
                        jobs.store.events,
                        partial(log.exception, "Invalid stored AcoustID observation for %s", path),
                    )
                    errors[path] = "Couldn’t read this result. Check audio again."
            elif refresh and audio and signature != audio.signature:
                errors[path] = "File changed during the check. Try again."
            rows.append(
                Evidence(
                    file=str(path.relative_to(root)),
                    track=track,
                    colours=colours,
                    release_available=release is not None,
                    answer=answer,
                    checked=checked,
                    error=errors.get(path),
                )
            )
        return Report(rows, warning)

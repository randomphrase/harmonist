"""Evidence about audio. Nothing here proposes an assignment.

One inspection at a time bounds decoding on a NAS and shares the service
budget across browsers. The only persistent observations belong to a version
of a file. The expected recording always comes from the current release.
"""

from __future__ import annotations

import asyncio
import gzip
import logging
import os
import sqlite3
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from functools import cached_property, partial
from itertools import batched
from pathlib import Path
from typing import Final, Literal
from urllib.parse import urlencode
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import (
    activity,
    activity_store,
    album_files,
    audio_damage,
    compare,
    fingerprint_preview,
    formats,
    match,
    mb_cache,
    mb_lookup,
    tagger,
    track_structure,
)
from .background import Jobs
from .config import AcoustIDConfig
from .job_store import AudioCache, AudioObservation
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


class Finding(StrEnum):
    MISMATCH = "acoustid-mismatch"
    COVERAGE = "acoustid-coverage"
    UNLINKED = "acoustid-unlinked"
    NO_MATCH = "acoustid-no-match"
    FAILED = "acoustid-failed"
    UNCHECKED = "acoustid-unchecked"
    AGREEMENT = "acoustid-agreement"


class InspectionError(Exception):
    """A safe explanation for the owner, without provider text or keys."""


class ServiceUnavailable(InspectionError):
    """The next file would hit the same failure. Stop the album here."""


class DecodeError(InspectionError):
    """A local read failed. A separate decoder may be able to locate it."""

    def __init__(self, message: str, *, output: bytes = b"") -> None:
        super().__init__(message)
        self._output = output

    def verified_fingerprint(self, complete: audio_damage.CompleteAudio) -> Fingerprint | None:
        if not self._output:
            return None
        try:
            candidate = Fingerprint.model_validate_json(self._output)
        except ValidationError:
            # No usable fingerprint. The original read error still applies.
            return None
        # fpcalc prints seconds rounded to two decimal places.
        return candidate if candidate.duration == round(complete.duration, 2) else None


def _check_error(exc: OSError | httpx.HTTPError | ValueError) -> str:
    """Keep exception text and response bodies out of Activity and the cache."""
    if isinstance(exc, PermissionError):
        return "Harmonist doesn’t have permission to read the file."
    if isinstance(exc, FileNotFoundError):
        return "Harmonist couldn’t find the file."
    if isinstance(exc, OSError):
        return "Harmonist couldn’t access the file. Check that the music folder is available."
    if isinstance(exc, httpx.TimeoutException):
        return "Lookup failed. The request timed out."
    if isinstance(exc, httpx.ConnectError):
        return "Lookup failed. Harmonist couldn’t connect to AcoustID."
    if isinstance(exc, httpx.HTTPStatusError):
        return f"Lookup failed. AcoustID returned HTTP {exc.response.status_code}."
    if isinstance(exc, ValueError):
        return "Lookup failed. AcoustID returned an invalid response."
    return "Lookup failed. The request to AcoustID didn’t complete."


# Only recognised diagnostics may reach the album, Activity or database.
# The decoder's raw output can include paths and arbitrary input metadata.
_FPCALC_ERRORS: Final = {
    b"Could not open the input file": "couldn’t open the file",
    # The packaged fpcalc 1.5.1 misspells "Could" in this diagnostic.
    b"Coud not find stream information in the file": "couldn’t read the stream information",
    b"Could not find stream information in the file": "couldn’t read the stream information",
    b"Could not copy the stream parameters": "couldn’t load the audio stream settings",
    b"Could not find any audio stream in the file": "found no audio stream",
    b"Could not open the codec": "couldn’t start the audio decoder",
    b"Error reading from the audio source": "couldn’t read the audio",
    b"Error decoding audio frame": "couldn’t decode an audio frame",
    b"Error decoding the audio source": "couldn’t decode the audio",
    b"Could not create an audio converter instance": "couldn’t start the audio converter",
    b"Couldn't allocate audio converter buffer": "couldn’t allocate memory to convert the audio",
    b"Couldn't convert audio": "couldn’t convert the decoded audio",
    b"Could not process audio data": "couldn’t process the decoded audio",
    b"Could not initialize the fingerprinting process": "couldn’t start fingerprinting",
    b"Could not finish the fingerprinting process": "couldn’t finish fingerprinting",
    b"Not enough audio data": "found too little audio to create a fingerprint",
    b"Empty fingerprint": "couldn’t create a fingerprint. There may be too little audio to analyse",
}
_FPCALC_REASONS: Final = {
    b"No such file or directory": "file was not found",
    b"Permission denied": "permission denied",
    b"Invalid data found when processing input": "invalid data",
    b"Input/output error": "input/output error",
    b"End of file": "end of file",
    b"Decoder not found": "decoder unavailable",
    b"Operation not supported": "unsupported operation",
    b"Cannot allocate memory": "out of memory",
}


def _fingerprint_error(code: int, diagnostics: bytes, output: bytes) -> InspectionError:
    if code < 0:
        return InspectionError(f"Fingerprinting stopped unexpectedly (signal {-code}).")
    # A read or decode error can be followed by "Empty fingerprint".
    # Report the underlying problem first.
    lines = diagnostics.splitlines()
    for line in lines:
        if not line.startswith(b"ERROR: "):
            continue
        stage, _, detail = line.removeprefix(b"ERROR: ").partition(b" (")
        message = _FPCALC_ERRORS.get(stage)
        if message:
            reason = _FPCALC_REASONS.get(detail.removesuffix(b")"))
            if reason == "invalid data":
                if stage == b"Error reading from the audio source":
                    # Even a partial read can produce valid JSON. Only this
                    # single read error is eligible for independent verification.
                    return DecodeError(
                        "Fingerprinting stopped because the decoder found invalid audio data.",
                        output=output if code == 3 and len(lines) == 1 else b"",
                    )
                if stage in {b"Error decoding audio frame", b"Error decoding the audio source"}:
                    return DecodeError(f"Harmonist {message} (invalid data).")
            return InspectionError(f"Harmonist {message}" + (f" ({reason})." if reason else "."))
    return InspectionError(f"Fingerprinting failed on this server (fpcalc exit code {code}).")


async def calculate(path: Path) -> Fingerprint:
    try:
        process = await asyncio.create_subprocess_exec(
            "fpcalc",
            "-json",
            str(path.absolute()),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise ServiceUnavailable("Install Chromaprint’s fpcalc to check audio.") from exc
    except PermissionError as exc:
        raise ServiceUnavailable("The server doesn’t have permission to run fpcalc.") from exc
    except OSError as exc:
        raise ServiceUnavailable(
            f"The server couldn’t start fpcalc (OS error {exc.errno})."
        ) from exc
    try:
        async with asyncio.timeout(60):
            output, diagnostics = await process.communicate()
    except TimeoutError as exc:
        raise InspectionError("Fingerprinting took too long. Try again.") from exc
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode:
        raise _fingerprint_error(process.returncode, diagnostics, output)
    try:
        return Fingerprint.model_validate_json(output)
    except ValidationError as exc:
        raise InspectionError("fpcalc returned an unusable fingerprint.") from exc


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
    file_length: str | None
    release_length: str | None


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

    @property
    def other_results(self) -> str:
        """Separate extra links on the leading match from matches with their own score."""
        if not self.assigned_match or not self.answer:
            return ""
        parts = []
        if links := len(self.assigned_match.recordings) - 1:
            parts.append(f"{links} other linked recording" + ("s" if links > 1 else ""))
        if matches := len(self.answer.results) - 1:
            parts.append(f"{matches} other fingerprint match" + ("es" if matches > 1 else ""))
        return " · ".join(parts)


@dataclass(frozen=True)
class Report:
    rows: list[Evidence]
    warning: str | None = None

    @property
    def findings(self) -> Mapping[Finding, int]:
        """Count affected files, regardless of the number of results for each."""
        if self.rows and self.agreements == len(self.rows):
            return {Finding.AGREEMENT: len(self.rows)}
        found: Counter[Finding] = Counter()
        for row in self.rows:
            if row.error:
                found[Finding.FAILED] += 1
            elif row.answer is None:
                found[Finding.UNCHECKED] += 1
            elif not row.answer.results:
                found[Finding.NO_MATCH] += 1
            elif not any(m.recordings for m in row.answer.results):
                found[Finding.UNLINKED] += 1
            elif row.lists_assigned is False:
                found[Finding.MISMATCH] += 1
        if gaps := found[Finding.UNLINKED] + found[Finding.NO_MATCH]:
            found[Finding.COVERAGE] = gaps
        return found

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
    return album_files.signature(path.stat())


def _signatures(paths: list[Path]) -> dict[Path, str]:
    """Which version of each file to look up. One that can't be read is left
    out, and reported where it is opened: by its check, or by the album's report."""
    found = {}
    for path in paths:
        with suppress(OSError):
            found[path] = _signature(path)
    return found


async def _diagnose(
    jobs: Jobs, path: Path, signature: str, error: DecodeError
) -> Fingerprint | None:
    """Record timed gaps or recover a fingerprint verified by a full decode."""
    try:
        if signature in await jobs.store.audio_gaps():
            return None
        diagnosis = await audio_damage.inspect(path)
        if isinstance(diagnosis, audio_damage.CompleteAudio):
            return error.verified_fingerprint(diagnosis)
        if diagnosis:
            if await jobs.io.run(partial(_signature, path)) != signature:
                raise InspectionError("File changed during the check. Try again.")
            await jobs.store.remember_gaps(signature, diagnosis)
        return None
    except (OSError, ValueError, sqlite3.Error, activity_store.StoreUnavailableError) as exc:
        log.exception("Could not locate audio gaps in %s", path, extra={"_diagnostic": True})
        raise DecodeError(f"{error} Couldn’t check for playback gaps.") from exc


def _tracks(
    paths: list[Path], tags: list[formats.TrackTags], release: Release | None
) -> list[Track]:
    # Tags can label a file, but only an established pairing can supply an
    # expected recording. Never use an editor proposal or infer it by order.
    targets = tagger.tagsets_for(release, TaggingChoices()) if release else []
    lengths = match.mb_track_lengths(release, fallback_to_recording=False) if release else []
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
        tracks.append(
            Track(
                number,
                local.title or path.name,
                local.artist or "",
                expected,
                file_length=compare.mmss(local.duration_ms),
                release_length=compare.mmss(lengths[slot]) if slot is not None else None,
            )
        )
    return tracks


def _evidence(
    cache: AudioCache,
    path: Path,
    signature: str,
    track: Track,
    release: Release | None,
    *,
    root: Path | None = None,
    error: str | None = None,
) -> Evidence:
    """Read exactly one file version. Only the album view needs a visual preview."""
    audio = cache.saved.get(signature)
    if failure := cache.failures.get(signature):
        error = error or failure.message
        if error == "Couldn’t fingerprint this file. It may be too short or unreadable.":
            # Earlier builds discarded the reason. A passive view never retries.
            error = "The previous fingerprint check failed. Check audio again for details."
    answer = None
    checked = None
    colours = []
    if audio:
        if root:
            colours = fingerprint_preview.colours(audio.fingerprint)
        if audio.response and audio.fetched_at:
            try:
                stamp = datetime.fromisoformat(audio.fetched_at)
                if stamp.tzinfo is None:
                    raise ValueError("Missing AcoustID lookup timezone")
                answer = Answer.model_validate_json(audio.response)
                checked = stamp
            except ValueError:
                log.exception("Invalid stored AcoustID observation for %s", path)
                error = "Couldn’t read this result. Check audio again."
    return Evidence(
        str(path.relative_to(root) if root else path),
        track,
        colours,
        release is not None,
        answer,
        checked,
        error,
    )


@dataclass(frozen=True, slots=True)
class Check:
    """Compact file evidence retained with the Library comparison."""

    answered_at: datetime | None = None
    linked: bool = False
    agreed: bool = False
    failed_at: datetime | None = None


_UNCHECKED = Check()


def _check_date(row: Evidence, cache: AudioCache, signature: str) -> Check:
    if row.error:
        failure = cache.failures.get(signature)
        if failure and failure.failed_at:
            try:
                stamp = datetime.fromisoformat(failure.failed_at)
                if stamp.tzinfo is None:
                    raise ValueError("Missing AcoustID failure timezone")
                return Check(failed_at=stamp)
            except ValueError:
                log.exception("Invalid AcoustID failure date for %s, retrying", row.file)
        # An undated failure from an older build or an unreadable result.
        return Check(failed_at=datetime.min.replace(tzinfo=UTC))
    if not row.answer:
        return _UNCHECKED
    return Check(
        row.checked,
        linked=any(m.recordings for m in row.answer.results),
        agreed=row.lists_assigned is True,
    )


def _library_findings(
    album: Album, cache: AudioCache, release: Release | None
) -> tuple[Mapping[Finding, int], tuple[Check, ...]]:
    files = album.scanned_audio
    if not any(sig in cache.saved or sig in cache.failures for _, sig, _ in files):
        return {Finding.UNCHECKED: len(files)}, (_UNCHECKED,) * len(files)
    tags = [
        formats.TrackTags(
            owned={
                "mb_album_id": fields.album_id,
                "mb_release_track_id": fields.release_track_id,
                "mb_track_id": fields.recording_id,
            },
            disc_num=fields.disc_num,
            track_num=fields.track_num,
        )
        for _, _, fields in files
    ]
    tracks = _tracks([p for p, _, _ in files], tags, release)
    report = Report(
        [
            _evidence(cache, path, signature, track, release)
            for (path, signature, _), track in zip(files, tracks, strict=True)
        ]
    )
    return report.findings, tuple(
        _check_date(row, cache, signature)
        for row, (_, signature, _) in zip(report.rows, files, strict=True)
    )


@dataclass(frozen=True)
class Assessment:
    revision: object
    # Even a partly checked album depends on the release when a file has
    # an answer. An agreement can become a mismatch after an MB refresh.
    release_id: str | None
    release_time: datetime | None
    findings: Mapping[Finding, int]
    checks: tuple[Check, ...]


def _assess_batch(
    batch: list[tuple[Album, str | None]],
    cache: AudioCache,
    releases: dict[str, activity_store.CachedRelease],
) -> dict[str, Assessment]:
    results = {}
    for album, mbid in batch:
        release = releases.get(mbid) if mbid else None
        results[album.id] = Assessment(
            album.revision,
            mbid,
            release.fetched_at if release else None,
            *_library_findings(album, cache, release.payload if release else None),
        )
    return results


class Inspector:
    def __init__(self) -> None:
        self._manual = asyncio.Lock()
        self._busy = asyncio.Lock()
        self.generation = 0
        self._reading = asyncio.Lock()
        self._assessments: dict[str, Assessment] = {}
        self._next = 0.0
        self._backoff = 0

    async def library(self, jobs: Jobs, albums: list[Album]) -> dict[str, Mapping[Finding, int]]:
        assessed = await self.assess(jobs, albums)
        return {key: value.findings for key, value in assessed.items()}

    async def assess(self, jobs: Jobs, albums: list[Album]) -> dict[str, Assessment]:
        """Compare stored answers in bounded batches. Retain only the derived facts
        between page views, valid until a rescan, release refresh or audio check.
        """
        async with self._reading:
            previous = self._assessments
            times = await mb_cache.fetch_times_async(
                jobs.store, mbids={old.release_id for old in previous.values() if old.release_id}
            )
            current: dict[str, Assessment] = {}
            pending = []
            for album in albums:
                if not album.sidecar or not (mbid := album.sidecar.mb_release_id):
                    continue
                old = previous.get(album.id)
                if (
                    old
                    and old.revision is album.revision
                    and (
                        old.release_id is None
                        or (old.release_id == mbid and old.release_time == times.get(mbid))
                    )
                ):
                    current[album.id] = old
                else:
                    pending.append((album, mbid))

            for batch in batched(pending, 50):
                cache = await jobs.store.audio_observations(
                    [sig for album, _ in batch for _, sig, _ in album.scanned_audio]
                )
                comparisons = []
                for album, mbid in batch:
                    checked = any(
                        (audio := cache.saved.get(signature)) is not None and audio.response
                        for _, signature, _ in album.scanned_audio
                    )
                    comparisons.append((album, mbid if checked else None))
                releases = await mb_cache.stored_releases_async(
                    (mbid for _, mbid in comparisons if mbid), jobs.store
                )
                current.update(
                    await jobs.io.run(partial(_assess_batch, comparisons, cache, releases))
                )
            # A manual refresh may have invalidated this snapshot during an await.
            if previous is self._assessments:
                self._assessments = current
            return current

    @property
    def background_ready(self) -> bool:
        return not (self._manual.locked() or self._busy.locked() or self.backing_off)

    @property
    def backing_off(self) -> bool:
        return bool(self._backoff and self._next > time.monotonic())

    def _invalidate(self, albums: set[str]) -> None:
        # A cancelled check may already have saved part of a batch.
        self.generation += 1
        self._assessments = self._assessments.copy()
        for album_id in albums:
            self._assessments.pop(album_id, None)

    async def check_batch(
        self,
        jobs: Jobs,
        keys: AcoustIDConfig,
        targets: dict[Path, tuple[Album, str]],
        allowed: Callable[[Album], bool],
    ) -> None:
        if not self.background_ready or not keys.background_enabled:
            return

        def current(path: Path) -> str | None:
            album, planned = targets[path]
            return planned if not self._manual.locked() and allowed(album) else None

        async with self._busy:
            cache = await jobs.store.audio_observations([sig for _, sig in targets.values()])
            try:
                files = ((path, album) for path, (album, _) in targets.items())
                await self._check(jobs, files, cache, keys, {}, current=current)
            finally:
                self._invalidate({album.id for album, _ in targets.values()})

    async def lookup(
        self, client: httpx.AsyncClient, keys: AcoustIDConfig, audio: AudioObservation
    ) -> Answer:
        data = urlencode(
            {"meta": "recordings", "duration": audio.duration, "fingerprint": audio.fingerprint}
        )
        headers = {
            "Acoustid-App-Key": keys.app_key or APPLICATION_KEY,
            "Acoustid-User-Key": keys.user_key,
            "Content-Type": "application/x-www-form-urlencoded",
            "Content-Encoding": "gzip",
        }
        content = gzip.compress(data.encode())
        # Preparing a large fingerprint must not consume the interval
        # between this request and the next one.
        self._next = time.monotonic() + 1 / 3
        response = await client.post(
            "https://api.acoustid.org/v2/lookup", headers=headers, content=content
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
        try:
            payload = response.json()
        except ValueError:
            # An HTTP error may have a plain-text or HTML body instead of
            # AcoustID's usual JSON error. Keep the status in that case.
            response.raise_for_status()
            raise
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
        files: Iterable[tuple[Path, Album]],
        cache: AudioCache,
        keys: AcoustIDConfig,
        errors: dict[Path, str],
        *,
        current: Callable[[Path], str | None] | None = None,
    ) -> str | None:
        # Client construction loads the TLS certificate bundle from disk.
        async with await jobs.local_io.run(lambda: httpx.AsyncClient(timeout=15)) as client:
            for path, album in files:
                # Retain the scanner's version for a failed stat so an
                # inaccessible file cannot take a slot in every batch.
                signature = current(path) if current else None
                if current and signature is None:
                    continue
                try:
                    observed = await jobs.io.run(partial(_signature, path))
                    if current and (observed != signature or current(path) != observed):
                        continue
                    signature = observed
                    audio = cache.saved.get(signature)
                    if not audio:
                        try:
                            result = await calculate(path)
                        except DecodeError as error:
                            verified = await _diagnose(jobs, path, signature, error)
                            if verified is None:
                                raise
                            result = verified
                        if await jobs.io.run(partial(_signature, path)) != signature:
                            errors[path] = "File changed during the check. Try again."
                            continue
                        audio = AudioObservation(
                            signature, result.fingerprint, max(1, round(result.duration))
                        )
                        await jobs.store.remember_audio(audio)
                        cache.saved[signature] = audio
                    if self.backing_off:
                        raise ServiceUnavailable("AcoustID is busy. Try again later.")
                    await asyncio.sleep(max(0, self._next - time.monotonic()))
                    if current:
                        if await jobs.io.run(partial(_signature, path)) != signature:
                            continue
                        if current(path) != signature:
                            continue
                    answer = await self.lookup(client, keys, audio)
                    if await jobs.io.run(partial(_signature, path)) != signature:
                        errors[path] = "File changed during the check. Try again."
                        continue
                    updated = replace(
                        audio,
                        response=answer.model_dump_json(),
                        fetched_at=datetime.now(UTC).isoformat(),
                    )
                    await jobs.store.remember_audio(updated)
                    cache.saved[signature] = updated
                    cache.failures.pop(signature, None)
                    continue
                except (InspectionError, OSError, httpx.HTTPError, ValueError) as exc:
                    if isinstance(exc, InspectionError):
                        errors[path] = str(exc)
                        emit = log.warning
                        stop = isinstance(exc, ServiceUnavailable)
                    else:
                        errors[path] = _check_error(exc)
                        emit = log.exception
                        stop = current is not None and isinstance(exc, httpx.HTTPError)
                    # A batch can span albums, including copies of one release.
                    # Use the scanner's own identity for this particular file.
                    name = path.name if len(album.folders) == 1 else path
                    await activity.log_async(
                        jobs.store.events,
                        partial(
                            emit,
                            "AcoustID · %s · %s",
                            name,
                            errors[path],
                            extra={"album_id": album.id, "album_label": album.label},
                        ),
                    )
                if signature is not None:
                    await jobs.store.remember_audio_failure(signature, errors[path])
                if stop:
                    return errors[path]
        return None

    async def report(
        self, jobs: Jobs, album: Album, keys: AcoustIDConfig, *, refresh: bool
    ) -> Report:
        assert album.sidecar and album.sidecar.mb_release_id
        paths = await jobs.io.run(partial(album_files.for_paths, album.folders))
        if not paths:
            return Report([], "No audio files are available.")
        errors: dict[Path, str] = {}
        warning = None
        if refresh and not self._manual.locked():
            # Reserve priority while a background lookup finishes. Read the
            # cache after it yields so its completed decoding is reusable.
            async with self._manual, self._busy:
                versions = await jobs.io.run(partial(_signatures, paths))
                cache = await jobs.store.audio_observations(list(versions.values()))
                try:
                    files = ((path, album) for path in paths)
                    warning = await self._check(jobs, files, cache, keys, errors)
                finally:
                    self._invalidate({album.id})
        else:
            versions = await jobs.io.run(partial(_signatures, paths))
            cache = await jobs.store.audio_observations(list(versions.values()))
            if refresh:
                warning = "Another audio check is running. Try again when it finishes."
            elif not cache.saved and not cache.failures:
                return Report([])
        release = await mb_cache.stored_release_async(album.sidecar.mb_release_id, jobs.store)
        if not release:
            warning = (
                warning
                or "No saved MusicBrainz release. Refresh MusicBrainz to compare recordings."
            )

        def read() -> Report:
            tracks = _tracks(paths, [formats.read_tags(p) for p in paths], release)
            root = Path(os.path.commonpath([p.parent for p in paths]))
            rows = []
            for path, track in zip(paths, tracks, strict=True):
                signature = _signature(path)
                # A version written since the check began, and not the one it
                # answered for.
                changed = signature not in cache.saved and versions.get(path) != signature
                if refresh and changed and path not in errors:
                    errors[path] = "File changed during the check. Try again."
                rows.append(
                    _evidence(
                        cache, path, signature, track, release, root=root, error=errors.get(path)
                    )
                )
            return Report(rows, warning)

        return await jobs.io.run(read)

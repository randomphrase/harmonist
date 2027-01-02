"""Read-only LRCLIB searches. A candidate's duration is evidence for the
listener, never an assignment to a file or MusicBrainz recording.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING

import httpx
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from pydantic.alias_generators import to_camel

from . import lyricsfile
from .formats.lyrics import Source, digest, parse
from .models import LyricVersion

if TYPE_CHECKING:
    from . import background, lyrics

log = logging.getLogger(__name__)


# Only the gardener supplies a guard. Recheck permission after waiting for a
# busy client or rate slot, before disclosing even one more track.
background_allowed: ContextVar[Callable[[], bool] | None] = ContextVar(
    "lrclib_background_allowed", default=None
)


class Paused(Exception):
    """A pass yielded to other work or a settings change."""


class Unavailable(Exception):
    """A request failed, as distinct from a search that found nothing."""


def _name(value: str) -> str:
    # Keep qualifiers such as Live and Radio Edit intact.
    return " ".join(value.casefold().replace("’", "'").split())


class Candidate(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, strict=True, allow_inf_nan=False)

    id: int = Field(gt=0)
    track_name: str
    artist_name: str
    album_name: str
    duration: float = Field(ge=0)
    instrumental: bool
    has_word_sync: bool
    has_synced_lyrics: bool
    has_plain_lyrics: bool

    @property
    def previewable(self) -> bool:
        return self.timed or (not self.instrumental and self.has_plain_lyrics)

    @property
    def timed(self) -> bool:
        return not self.instrumental and (self.has_word_sync or self.has_synced_lyrics)

    @property
    def timing(self) -> str:
        if self.instrumental:
            return "Instrumental"
        if self.has_word_sync:
            return "Word-synced"
        if self.has_synced_lyrics:
            return "Line-synced"
        if self.has_plain_lyrics:
            return "Plain text"
        return "No text preview"

    def difference(self, duration_ms: int | None) -> str:
        if duration_ms is None:
            return ""
        delta_ms = round(self.duration * 1000) - duration_ms
        return f"{delta_ms / 1000:+g} s" if delta_ms else "Same length"

    def same_song(self, track: lyrics.Track) -> bool:
        return _name(self.track_name) == _name(track.title or "") and _name(
            self.artist_name
        ) == _name(track.artist)

    def close_duration(self, track: lyrics.Track) -> bool:
        """Two seconds is LRCLIB's duration tolerance."""
        return (
            track.duration_ms is not None and abs(self.duration * 1000 - track.duration_ms) <= 2000
        )

    def order_for(self, track: lyrics.Track) -> tuple[bool, ...]:
        """A different album can still use the same audio."""
        same_album = bool(track.album) and _name(self.album_name) == _name(track.album)
        return (
            self.instrumental,
            not self.timed,
            not self.same_song(track),
            not self.close_duration(track),
            not same_album,
            not self.has_word_sync,
        )


_results = TypeAdapter(list[object])


def _candidates(data: bytes) -> tuple[list[Candidate], str]:
    """An invalid list stops the search. A bad entry affects only that result."""
    rows = _results.validate_json(data)
    valid = []
    first_error = ""
    for row in rows:
        try:
            valid.append(Candidate.model_validate(row))
        except ValidationError as error:
            # The input may contain lyrics. Log only schema locations and codes.
            if not first_error:
                detail = error.errors(include_input=False, include_url=False)[0]
                first_error = f"{detail['loc']} ({detail['type']})"
    if not first_error:
        return valid, ""
    log.warning(
        "Skipped %d invalid LRCLIB results out of %d. First error at %s",
        len(rows) - len(valid),
        len(rows),
        first_error,
        extra={"_activity": True},
    )
    return (
        valid,
        "Skipped invalid LRCLIB results." if valid else "LRCLIB returned only invalid results.",
    )


class _Record(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, strict=True)

    id: int
    instrumental: bool
    synced_lyrics: str | None
    plain_lyrics: str | None
    has_word_sync: bool = False
    lyricsfile: object = None

    def word_timed_text(self) -> str | None:
        try:
            return lyricsfile.enhanced_lrc(self.lyricsfile)
        except TypeError, ValueError:
            # Validation errors can contain lyrics. Report only the affected ID.
            log.warning(
                "Unusable word timings for LRCLIB #%d. Checking line and plain lyrics.",
                self.id,
                extra={"_activity": True},
            )
            return None


@dataclass(frozen=True)
class Preview:
    source: Source
    version: LyricVersion
    content: str = field(repr=False)

    def upgrades(self, tracks: Sequence[lyrics.Track]) -> dict[str, lyrics.Upgrade]:
        # The browser shares a record across rows, but each file has its own copies.
        return {
            track.key: proposal
            for track in tracks
            if (proposal := track.upgrade(self.source)) is not None
        }


@dataclass(frozen=True)
class Result:
    track: lyrics.Track
    candidates: list[Candidate]
    error: str = ""
    checked: dict[int, Preview] = field(default_factory=dict)
    interrupted: bool = False

    @property
    def has_choices(self) -> bool:
        return bool(self.candidates or self.track.can_replace)

    @property
    def suggestions(self) -> dict[int, list[int]]:
        """Eligible records in picker order. Only a full preview can pick a copy."""
        track = self.track
        if not track.can_suggest:
            return {}
        targets = track.upgrade_targets()
        addition = track.can_replace and not track.sources
        eligible: dict[int, list[int]] = {}
        for item in self.candidates:
            if not item.previewable or not item.same_song(track) or not item.close_duration(track):
                continue
            preview = self.checked.get(item.id)
            if preview and preview.version in track.rejected:
                continue
            timing = preview.source.timing if preview else item.timing
            positions = [i for i, source in targets.items() if timing in source.better_timings]
            if not positions and not addition:
                continue
            eligible[item.id] = positions
            if addition:
                break
        return eligible


def _retry_delay(response: httpx.Response) -> float:
    delay = response.headers.get("Retry-After", "").strip()
    if delay.isdecimal() and len(delay) <= 9:
        return max(1, int(delay))
    if delay:
        try:
            return max(1, parsedate_to_datetime(delay).timestamp() - time.time())
        except ValueError, OverflowError, OSError:
            log.warning("Invalid LRCLIB Retry-After header, backing off for one minute")
    return 60


Searches = dict[tuple[str, str], tuple[list[Candidate], str]]


class Client:
    """One request at a time per app, including previews and other tabs."""

    def __init__(self, version: str, *, transport: httpx.AsyncBaseTransport | None = None):
        self._agent = f"Harmonist/{version} (https://github.com/randomphrase/harmonist)"
        self._transport = transport
        self._lock = asyncio.Lock()
        self._next = 0.0
        self._retry = 0.0

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url="https://lrclib.net/api/",
            headers={"User-Agent": self._agent, "Accept": "application/json"},
            transport=self._transport,
            timeout=10,
        )

    @property
    def retry_in(self) -> float:
        return max(0, self._retry - time.monotonic())

    @asynccontextmanager
    async def _slot(self) -> AsyncIterator[None]:
        guard = background_allowed.get()
        while True:
            async with self._lock:
                if guard and not guard():
                    raise Paused
                if self.retry_in:
                    raise Unavailable("LRCLIB is busy. Try again later.")
                delay = max(0, self._next - time.monotonic())
                if not guard or not delay:
                    if delay:
                        await asyncio.sleep(delay)
                    yield
                    return
            # The background queue never holds a future slot. A manual search
            # arriving during this wait can immediately claim it.
            await asyncio.sleep(delay)

    async def _read(
        self, client: httpx.AsyncClient, path: str, params: dict[str, str] | None = None
    ) -> bytes:
        async with self._slot():
            try:
                async with asyncio.timeout(15), client.stream("GET", path, params=params) as r:
                    if r.status_code in (429, 503):
                        self._retry = time.monotonic() + _retry_delay(r)
                        if r.status_code == 429:
                            raise Unavailable("LRCLIB request limit reached. Try again later.")
                    if r.status_code == 404 and path.startswith("get/"):
                        raise Unavailable("This LRCLIB record is no longer available.")
                    r.raise_for_status()
                    if (
                        r.headers.get("Content-Type", "").split(";")[0].lower()
                        != "application/json"
                    ):
                        raise Unavailable("LRCLIB returned an invalid response.")
                    data = bytearray()
                    async for chunk in r.aiter_bytes():
                        data.extend(chunk)
                        if len(data) > 1024 * 1024:
                            raise Unavailable("LRCLIB returned an oversized response.")
                    return bytes(data)
            except httpx.HTTPError, TimeoutError, httpx.InvalidURL:
                raise Unavailable("LRCLIB is unavailable. Try again later.") from None
            finally:
                # Demo and test replies stay in process. They still share the
                # lock and honour Retry-After, but consume no provider budget.
                if not isinstance(self._transport, httpx.MockTransport):
                    self._next = time.monotonic() + 0.75

    async def search(
        self, jobs: background.Jobs, tracks: list[lyrics.Track], *, answers: Searches | None = None
    ) -> list[Result]:
        if answers is None:
            answers = {}
        previews: dict[int, Preview] = {}
        results = []
        stopped = False
        async with await jobs.local_io.run(self._client) as client:
            for track in tracks:
                assert track.title and track.artist
                key = (track.title.strip(), track.artist)
                if stopped and key not in answers:
                    results.append(Result(track, [], "Not searched after the LRCLIB error."))
                    continue
                versions: list[Candidate] = []
                checked: dict[int, Preview] = {}
                known: set[int] = set()
                try:
                    if key not in answers:
                        data = await self._read(
                            client, "v2/search", {"track_name": key[0], "artist_name": key[1]}
                        )
                        answers[key] = _candidates(data)
                    # Two files sharing this query can have different durations.
                    candidates, warning = answers[key]
                    versions = sorted(candidates, key=lambda c: c.order_for(track))
                    # Summary IDs survive corrections. Only re-read rejections
                    # that actually occur in this explicit search, once per ID.
                    # The gardener verifies every eligible preview itself, including
                    # any declined version, and never asks about unrelated ones.
                    if track.rejected and background_allowed.get() is None:
                        known = {v.record_id for v in track.rejected}
                        for item in versions:
                            if item.id in known and item.previewable:
                                if item.id not in previews:
                                    if stopped:
                                        raise Unavailable("Not checked after the LRCLIB error.")
                                    previews[item.id] = await self._preview(jobs, client, item.id)
                                checked[item.id] = previews[item.id]
                    results.append(Result(track, versions, warning, checked))
                except ValidationError:
                    # The provider's raw payload can contain lyrics. Keep it
                    # out of the logs, including validation tracebacks.
                    results.append(
                        Result(track, [], "LRCLIB returned an invalid result.", interrupted=True)
                    )
                    stopped = True
                except Unavailable as error:
                    # A previously declined record can disappear between
                    # search and verification. Keep the new alternatives.
                    available = [v for v in versions if v.id not in known or v.id in checked]
                    results.append(Result(track, available, str(error), checked, interrupted=True))
                    stopped = True
        return results

    async def preview(self, jobs: background.Jobs, record_id: int) -> Preview:
        async with await jobs.local_io.run(self._client) as client:
            return await self._preview(jobs, client, record_id)

    async def _preview(
        self, jobs: background.Jobs, client: httpx.AsyncClient, record_id: int
    ) -> Preview:
        data = await self._read(client, f"get/{record_id}")
        try:
            record = _Record.model_validate_json(data)
        except ValidationError:
            raise Unavailable("LRCLIB returned an invalid preview.") from None
        if record.id != record_id:
            raise Unavailable("LRCLIB returned a different record. Search again.")
        if record.instrumental:
            raise Unavailable("LRCLIB now lists this track as instrumental.")
        words = await jobs.local_io.run(record.word_timed_text) if record.has_word_sync else None
        for text in (words, record.synced_lyrics, record.plain_lyrics):
            if text and (source := parse("LRCLIB", text)):
                # The display parser strips timestamps. Fingerprint the
                # exact text to be embedded, including offsets and word cues.
                if "\x00" in text:
                    raise Unavailable("LRCLIB returned invalid lyric text.")
                return Preview(source, LyricVersion(record_id, digest(text)), text)
        raise Unavailable("No text preview is available for this record.")

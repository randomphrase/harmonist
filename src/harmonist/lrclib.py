"""Read-only LRCLIB searches. A candidate's duration is evidence for the
listener, never an assignment to a file or MusicBrainz recording.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime

import httpx
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from pydantic.alias_generators import to_camel

from . import background, lyrics
from .formats.lyrics import Source, parse

log = logging.getLogger(__name__)


class Unavailable(Exception):
    """A request failed, as distinct from a search that found nothing."""


def _name(value: str) -> str:
    # Keep qualifiers such as Live and Radio Edit intact.
    return " ".join(value.casefold().split())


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
        return not self.instrumental and (self.has_synced_lyrics or self.has_plain_lyrics)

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

    def order_for(self, track: lyrics.Track) -> tuple[bool, ...]:
        """Order alternatives, never assign one. Two seconds is LRCLIB's
        duration tolerance. A different album can still use the same audio."""
        same_song = _name(self.track_name) == _name(track.title or "") and _name(
            self.artist_name
        ) == _name(track.artist)
        close = (
            track.duration_ms is not None and abs(self.duration * 1000 - track.duration_ms) <= 2000
        )
        same_album = bool(track.album) and _name(self.album_name) == _name(track.album)
        return (
            self.instrumental,
            not self.timed,
            not same_song,
            not close,
            not same_album,
            not self.has_word_sync,
        )


_results = TypeAdapter(list[Candidate])


class _Record(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, strict=True)

    id: int
    instrumental: bool
    synced_lyrics: str | None
    plain_lyrics: str | None


@dataclass(frozen=True)
class Result:
    track: lyrics.Track
    candidates: list[Candidate]
    error: str = ""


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

    async def _read(
        self, client: httpx.AsyncClient, path: str, params: dict[str, str] | None = None
    ) -> bytes:
        async with self._lock:
            if time.monotonic() < self._retry:
                raise Unavailable("LRCLIB is busy. Try again later.")
            await asyncio.sleep(max(0, self._next - time.monotonic()))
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
                self._next = time.monotonic() + 0.75

    async def search(self, jobs: background.Jobs, tracks: list[lyrics.Track]) -> list[Result]:
        answers: dict[tuple[str, str], list[Candidate]] = {}
        results = []
        stopped = False
        async with await jobs.local_io.run(self._client) as client:
            for track in tracks:
                assert track.title and track.artist
                key = (track.title.strip(), track.artist)
                if stopped and key not in answers:
                    results.append(Result(track, [], "Not searched after the LRCLIB error."))
                    continue
                try:
                    if key not in answers:
                        data = await self._read(
                            client, "v2/search", {"track_name": key[0], "artist_name": key[1]}
                        )
                        answers[key] = _results.validate_json(data)
                    # Two files sharing this query can have different durations.
                    versions = sorted(answers[key], key=lambda c: c.order_for(track))
                    results.append(Result(track, versions))
                except ValidationError:
                    # The provider's raw payload can contain lyrics. Keep it
                    # out of the logs, including validation tracebacks.
                    log.error("Invalid LRCLIB search response", extra={"_activity": True})
                    results.append(Result(track, [], "LRCLIB returned an invalid result."))
                    stopped = True
                except Unavailable as error:
                    log.error("LRCLIB search failed. %s", error, extra={"_activity": True})
                    results.append(Result(track, [], str(error)))
                    stopped = True
        return results

    async def preview(self, jobs: background.Jobs, record_id: int) -> Source:
        async with await jobs.local_io.run(self._client) as client:
            data = await self._read(client, f"get/{record_id}")
        try:
            record = _Record.model_validate_json(data)
        except ValidationError:
            raise Unavailable("LRCLIB returned an invalid preview.") from None
        if record.id != record_id:
            raise Unavailable("LRCLIB returned a different record. Search again.")
        if record.instrumental:
            raise Unavailable("LRCLIB now lists this track as instrumental.")
        for text in (record.synced_lyrics, record.plain_lyrics):
            if text and (source := parse("LRCLIB", text)):
                return source
        raise Unavailable("No text preview is available for this record.")

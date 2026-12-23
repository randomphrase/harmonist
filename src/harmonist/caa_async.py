"""Owned async archive reads, with aiosqlite caching and bounded image workers.

Shutdown cancels HTTP waits, then drains the pass before disposing its resources.
The application also drains accepted cache operations if their caller stops waiting.
Synchronous consumers keep using the same cover_art files and caa_cache rows.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

import httpx

from . import (
    activity,
    activity_store,
    album_writes,
    background,
    caa_cache,
    cover_art,
    images,
    timing,
    upstream,
)
from .models import Release

log = logging.getLogger(__name__)


def create(jobs: background.Jobs) -> Archive:
    """Lifespan factory; demo mode replaces it with an offline archive."""
    return Archive(jobs)


class Archive:
    def __init__(self, jobs: background.Jobs, *, http: httpx.AsyncClient | None = None) -> None:
        self.jobs = jobs
        jobs.cover_archive = self
        self.http = http or httpx.AsyncClient(
            follow_redirects=True,
            timeout=cover_art.DEFAULT_TIMEOUT,
            limits=httpx.Limits(max_connections=2, max_keepalive_connections=2),
        )

    async def close(self) -> None:
        """Called after the job owner has drained reads and cache workers."""
        await self.http.aclose()

    async def _get(self, url: str, *, headers: dict[str, str] | None = None) -> httpx.Response:
        try:
            return await self.jobs.read(partial(self.http.get, url, headers=headers))
        except httpx.HTTPError as error:
            raise cover_art.ArchiveRequestError(f"CAA {upstream.http_failure(error)}") from error

    async def fetch_bytes(self, url: str) -> tuple[bytes, str]:
        response = await self._get(url)
        if not response.is_success:
            raise cover_art.ArchiveRequestError(f"CAA image returned HTTP {response.status_code}")
        mime = (
            "image/png"
            if "png" in response.headers.get("content-type", "").lower()
            else "image/jpeg"
        )
        return response.content, mime

    async def fetch_head(self, url: str) -> tuple[bytes, int | None, str | None]:
        response = await self._get(url, headers={"Range": f"bytes=0-{cover_art.MEASURE_BYTES - 1}"})
        if not response.is_success:
            raise cover_art.ArchiveRequestError(f"CAA image returned HTTP {response.status_code}")
        return (
            response.content,
            cover_art._total_length(response),
            response.headers.get("content-type"),
        )

    async def fetch_image(self, mbid: str, url: str) -> Path | None:
        data, mime = await self.fetch_bytes(url)
        return await self.jobs.io.run(partial(cover_art.cache_image, mbid, data, mime))

    async def front_image(
        self, mbid: str, release_group_mbid: str | None = None
    ) -> cover_art.Front | None:
        """Tagging's original front-image lookup, preserving its fallback budget."""
        io = self.jobs.write_io if album_writes.executing() else self.jobs.io
        known = await io.run(partial(cover_art.cached_front, mbid))
        if known is not None:
            return known
        targets = [("release", mbid)]
        if release_group_mbid:
            targets.append(("release-group", release_group_mbid))
        failure: cover_art.CoverArtError | None = None
        for kind, key in targets:
            url = f"{cover_art.CAA_BASE}/{kind}/{key}/front"
            try:
                response = await self._get(url)
            except cover_art.CoverArtError as exc:
                await activity.log_async(
                    self.jobs.store.events,
                    partial(log.warning, "CAA front unavailable: %s", exc, exc_info=True),
                )
                failure = failure or exc
                continue
            if response.status_code == 404:
                continue
            if not response.is_success:
                await activity.log_async(
                    self.jobs.store.events,
                    partial(log.warning, "CAA: %s returned %d", url, response.status_code),
                )
                failure = failure or cover_art.CoverArtError(
                    f"CAA returned status {response.status_code} for {url}"
                )
                continue
            mime = (
                "image/png"
                if "png" in response.headers.get("content-type", "").lower()
                else "image/jpeg"
            )
            front = cover_art.Front(response.content, mime)
            await io.run(partial(cover_art.cache_image, mbid, front.data, front.mime))
            return front
        if failure is not None:
            raise failure
        return None

    async def candidate_image(self, candidate: cover_art.Candidate) -> cover_art.Front:
        known = await self.jobs.io.run(
            partial(cover_art.cached_candidate_image, candidate.image_id)
        )
        if known is not None:
            return known
        data, mime = await self.fetch_bytes(candidate.image_url)
        await self.jobs.io.run(
            partial(cover_art.cache_image, f"image-{candidate.image_id}", data, mime)
        )
        return cover_art.Front(data=data, mime=mime)

    async def candidate_thumbnail(self, candidate: cover_art.Candidate) -> cover_art.Front:
        key = f"thumb-{candidate.image_id}"
        known = await self.jobs.io.run(partial(cover_art._cached_front, key))
        if known is not None:
            return known
        data, mime = await self.fetch_bytes(candidate.thumbnail_url)
        await self.jobs.io.run(partial(cover_art.cache_image, key, data, mime))
        return cover_art.Front(data=data, mime=mime)

    async def measure(self, candidate: cover_art.Candidate) -> cover_art.Measure:
        generation = activity_store.generation()
        cached = await self.jobs.store.cached_release(candidate.image_id, caa_cache._MEASURE_KEY)
        if (known := caa_cache._measure_from_cache(cached)) is not None:
            return known
        head, length, mime = await self.fetch_head(candidate.image_url)
        size = await self.jobs.io.run(partial(images.dimensions, head))
        measured = cover_art.Measure(
            size.width if size else None, size.height if size else None, length, mime
        )
        await self.jobs.store.store_release(
            candidate.image_id,
            caa_cache._MEASURE_KEY,
            {"width": measured.width, "height": measured.height, "length": length, "mime": mime},
            generation=generation,
        )
        return measured

    async def _fetch_and_cache(self, mbid: str, url: str, mime: str | None) -> str | None:
        # As in cover_art.check_front: the measurement remains useful if this
        # optional download fails. Cancellation is not a service failure.
        try:
            data, fetched_mime = await self.fetch_bytes(url)
        except cover_art.CoverArtError as error:
            await activity.log_async(
                self.jobs.store.events,
                partial(
                    cover_art.log.warning,
                    "could not fetch the archive image for %s: %s",
                    mbid,
                    error,
                    exc_info=error.exc_info,
                ),
            )
            return None

        def keep() -> str:
            cover_art.cache_image(mbid, data, mime or fetched_mime)
            return images.digest(data)

        return await self.jobs.io.run(keep)

    async def check_front(
        self,
        mbid: str,
        *,
        release_group_mbid: str | None = None,
        known: activity_store.CachedCoverArt | None = None,
        keep_if_wider_than: int | None = None,
    ) -> activity_store.CachedCoverArt:
        now = datetime.now(UTC)
        targets = [("release", mbid)]
        if release_group_mbid:
            targets.append(("release-group", release_group_mbid))
        for kind, key in targets:
            headers = (
                {"If-None-Match": known.etag}
                if known and known.etag and (known.source or "release") == kind
                else {}
            )
            listing = await self._get(f"{cover_art.CAA_BASE}/{kind}/{key}", headers=headers)
            if listing.status_code == 304 and known is not None:
                url = await self.jobs.io.run(
                    partial(cover_art.unfetched_winner, mbid, known, keep_if_wider_than)
                )
                fetched = await self._fetch_and_cache(mbid, url, known.mime) if url else None
                return replace(known, fetched_at=now, digest=fetched or known.digest)
            if listing.status_code == 404:
                continue
            if not listing.is_success:
                raise cover_art.ArchiveRequestError(
                    f"CAA listing returned HTTP {listing.status_code}"
                )
            # The HTTP response is already in memory, as in fetch_listing.
            url = cover_art._front_url(listing)
            if url is None:
                continue
            # Only a 304 validates old bytes, including when a URL stays the
            # same. Retire them before measuring the new listing's candidate.
            await self.jobs.io.run(partial(cover_art._discard_image, mbid))
            head, length, mime = await self.fetch_head(url)
            size = await self.jobs.io.run(partial(images.dimensions, head))
            digest = None
            if keep_if_wider_than is not None and (
                keep_if_wider_than < 0 or (size is not None and size.width > keep_if_wider_than)
            ):
                digest = await self._fetch_and_cache(mbid, url, mime)
            return activity_store.CachedCoverArt(
                fetched_at=now,
                etag=listing.headers.get("etag"),
                image_url=url,
                width=size.width if size else None,
                height=size.height if size else None,
                length=length,
                mime=mime,
                source=kind,
                digest=digest,
            )
        await self.jobs.io.run(partial(cover_art._discard_image, mbid))
        return activity_store.CachedCoverArt(fetched_at=now)

    async def fetch_listing(self, kind: str, mbid: str) -> list[cover_art.Candidate]:
        response = await self._get(f"{cover_art.CAA_BASE}/{kind}/{mbid}")
        # This only parses the response already in memory. A sync caller may
        # itself occupy a file worker while awaiting this listing's bridge.
        return cover_art._listing_answer(response, kind, mbid)

    async def front(
        self,
        mbid: str,
        *,
        release_group_mbid: str | None = None,
        keep_if_wider_than: int | None = None,
        max_age: timedelta | None = None,
        release_only: bool = False,
    ) -> activity_store.CachedCoverArt:
        generation = activity_store.generation()
        known = await self.jobs.store.cached_cover_art(mbid)
        query = await self.jobs.io.run(
            partial(
                caa_cache._query_front,
                mbid,
                known,
                release_group_mbid=release_group_mbid,
                keep_if_wider_than=keep_if_wider_than,
                max_age=max_age,
                release_only=release_only,
            )
        )
        if query.ready is not None:
            if query.image_url:
                with timing.warn_if_slow(
                    "Cover Art Archive image fetch", caa_cache._SLOW_CHECK, mbid=mbid
                ):
                    await self.fetch_image(mbid, query.image_url)
            return query.ready
        with timing.warn_if_slow("Cover Art Archive check", caa_cache._SLOW_CHECK, mbid=mbid):
            answer = await self.check_front(
                mbid,
                release_group_mbid=query.group,
                known=query.known,
                keep_if_wider_than=keep_if_wider_than,
            )
        answer = caa_cache._front_answer(query, answer)
        await self.jobs.store.store_cover_art(mbid, answer, generation=generation)
        return answer

    async def listing(
        self, kind: str, mbid: str, *, max_age: timedelta | None = None
    ) -> list[cover_art.Candidate]:
        age = caa_cache._ttl if max_age is None else max_age
        inc = caa_cache._listing_key(kind)
        generation = activity_store.generation()

        async def fetch() -> Release:
            cached = await self.jobs.store.cached_release(mbid, inc)
            known = caa_cache._listing_from_cache(cached, age)
            if known is not None:
                return caa_cache._as_listing(known)
            with timing.warn_if_slow("Cover Art Archive listing", caa_cache._SLOW_CHECK, mbid=mbid):
                candidates = await self.fetch_listing(kind, mbid)
            payload = caa_cache._as_listing(candidates)
            if generation == activity_store.generation():
                await self.jobs.store.store_release(mbid, inc, payload, generation=generation)
            return payload

        if age <= caa_cache.FRESH:
            payload = await fetch()
        else:
            payload = await self.jobs.store.refreshes.run(
                (mbid, inc, age, generation), fetch, quiet=(background.Stopped,)
            )
        return cover_art.parse_listing(payload)

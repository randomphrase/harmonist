"""One application-owned MusicBrainz client, also serving legacy sync callers.

Sync album jobs submit to the application's loop; they do not create another
client, limiter or event-loop thread. Native async callers cancel their HTTP
wait directly. The owner closes this client after accepted jobs have drained.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Any

import httpx
from musicbrainzpy import MusicBrainzClient
from musicbrainzpy.exceptions import (
    AuthenticationError,
    MusicBrainzError,
    NotFoundError,
)
from pydantic import ValidationError

from . import mb_payload
from .config import parse_user_agent

NetworkError = httpx.HTTPError
ResponseError = MusicBrainzError
__all__ = ["AuthenticationError", "NotFoundError"]
_current: contextvars.ContextVar[Client | None] = contextvars.ContextVar(
    "musicbrainz", default=None
)


class Client:
    """A bounded native client on one loop, with pacing for every HTTP attempt."""

    def __init__(
        self, user_agent: str, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.user_agent = user_agent
        self._transport = transport
        self._loop: asyncio.AbstractEventLoop | None = None
        self._sdk: MusicBrainzClient | None = None
        self._admission = asyncio.Lock()
        self._pacing = asyncio.Lock()
        self._last_request: float | None = None
        self._running: set[asyncio.Task[Any]] = set()

    async def start(self) -> None:
        if self._loop is not None:
            raise RuntimeError("MusicBrainz client already started")
        self._loop = asyncio.get_running_loop()
        sdk = MusicBrainzClient(
            *parse_user_agent(self.user_agent),
            base_url="https://musicbrainz.org/ws/2/",
            rate_limit=0,
            max_retries=2,
        )
        # The pinned SDK exposes no HTTP injection/configuration API. Keep this
        # seam together: request hooks also see automatic redirect and auth
        # attempts, whereas its own limiter sees only the original get().
        await sdk._client.aclose()
        sdk._client = httpx.AsyncClient(
            headers={"User-Agent": self.user_agent, "Accept": "application/json"},
            timeout=httpx.Timeout(10),
            follow_redirects=True,
            max_redirects=5,
            event_hooks={"request": [self._pace]},
            transport=self._transport,
        )
        # Harmonist only reads public data. SDK environment credentials must not
        # silently add authentication or another HTTP exchange to these reads.
        sdk._digest_auth = None
        self._sdk = sdk

    async def _pace(self, request: httpx.Request) -> None:
        async with self._pacing:
            loop = asyncio.get_running_loop()
            if self._last_request is not None:
                await asyncio.sleep(max(0, self._last_request + 1 - loop.time()))
            self._last_request = loop.time()
            # Settings changes take effect without replacing the shared budget.
            request.headers["User-Agent"] = self.user_agent

    async def request[T](self, operation: Callable[[MusicBrainzClient], Awaitable[T]]) -> T:
        if self._sdk is None or asyncio.get_running_loop() is not self._loop:
            raise RuntimeError("MusicBrainz client is not running on this event loop")
        task = asyncio.current_task()
        assert task is not None
        self._running.add(task)
        try:
            # Bound admission, HTTP, redirects, Retry-After and retry backoff
            # together. Artist flows also retain their tighter 30s deadline.
            async with asyncio.timeout(60):
                async with self._admission:
                    return await operation(self._sdk)
        except TimeoutError as exc:
            raise ResponseError("MusicBrainz request deadline exceeded") from exc
        except json.JSONDecodeError as exc:
            raise ResponseError("MusicBrainz returned invalid JSON") from exc
        except ValidationError as exc:
            raise ResponseError("MusicBrainz returned an invalid entity") from exc
        finally:
            self._running.discard(task)

    def sync[T](self, operation: Callable[[MusicBrainzClient], Awaitable[T]]) -> T:
        if self._loop is None or self._sdk is None or not self._loop.is_running():
            raise RuntimeError("MusicBrainz requires the application lifespan")
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None  # A synchronous worker has no running event loop.
        if loop is self._loop:
            raise RuntimeError("Use the async MusicBrainz API on the application event loop")
        return asyncio.run_coroutine_threadsafe(self.request(operation), self._loop).result()

    async def close(self) -> None:
        if self._running:
            # Accepted sync jobs have already drained. Any remaining requests
            # are unowned reads and must release their HTTP connections.
            pending = tuple(self._running)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        if self._sdk is not None:
            await self._sdk.close()
            self._sdk = None


@contextmanager
def using(client: Client | None) -> Iterator[None]:
    token = _current.set(client)
    try:
        yield
    finally:
        _current.reset(token)


def current() -> Client:
    client = _current.get()
    if client is None:
        raise RuntimeError("MusicBrainz requires the application lifespan")
    return client


def set_useragent(name: str, version: str, contact: str) -> None:
    if client := _current.get():
        client.user_agent = f"{name}/{version} ( {contact} )"


def get_release_by_id(mbid: str, *, includes: list[str]) -> dict[str, Any]:
    return {
        "release": mb_payload.normalize(
            current().sync(lambda c: c.lookup("release", mbid, includes))
        )
    }


async def get_release_by_id_async(mbid: str, *, includes: list[str]) -> dict[str, Any]:
    return {
        "release": mb_payload.normalize(
            await current().request(lambda c: c.lookup("release", mbid, includes))
        )
    }


async def browse_releases_async(
    *, release_group: str, includes: list[str], limit: int
) -> dict[str, Any]:
    return mb_payload.page(
        await current().request(
            lambda c: c.browse(
                "release",
                linked_type="release-group",
                linked_id=release_group,
                includes=includes,
                limit=limit,
            )
        ),
        "release",
    )


async def get_artist_by_id_async(mbid: str, *, includes: list[str]) -> dict[str, Any]:
    return {
        "artist": mb_payload.normalize(
            await current().request(lambda c: c.lookup("artist", mbid, includes))
        )
    }


def get_artist_by_id(mbid: str, *, includes: list[str]) -> dict[str, Any]:
    return {
        "artist": mb_payload.normalize(current().sync(lambda c: c.lookup("artist", mbid, includes)))
    }


def browse_urls(*, resource: str, includes: list[str]) -> dict[str, Any]:
    return {
        "url": mb_payload.normalize(
            current().sync(lambda c: c.lookup_by_url(resource, includes=includes))
        )
    }


async def browse_urls_async(*, resource: str, includes: list[str]) -> dict[str, Any]:
    return {
        "url": mb_payload.normalize(
            await current().request(lambda c: c.lookup_by_url(resource, includes=includes))
        )
    }


def browse_releases(*, release_group: str, includes: list[str], limit: int) -> dict[str, Any]:
    return mb_payload.page(
        current().sync(
            lambda c: c.browse(
                "release",
                linked_type="release-group",
                linked_id=release_group,
                includes=includes,
                limit=limit,
            )
        ),
        "release",
    )


def search_releases(*, query: str, limit: int) -> dict[str, Any]:
    return mb_payload.page(
        current().sync(lambda c: c.search("release", query, limit=limit)), "release"
    )


def search_artists(*, query: str, limit: int) -> dict[str, Any]:
    return mb_payload.page(
        current().sync(lambda c: c.search("artist", query, limit=limit)), "artist"
    )


async def search_releases_async(*, query: str, limit: int) -> dict[str, Any]:
    return mb_payload.page(
        await current().request(lambda c: c.search("release", query, limit=limit)), "release"
    )


async def search_artists_async(*, query: str, limit: int) -> dict[str, Any]:
    return mb_payload.page(
        await current().request(lambda c: c.search("artist", query, limit=limit)), "artist"
    )


def get_releases_by_discid(disc_id: str, *, includes: list[str], cdstubs: bool) -> dict[str, Any]:
    releases = current().sync(
        lambda c: c.lookup_by_discid(disc_id, includes=includes, cdstubs=cdstubs)
    )
    return {
        "disc": {
            "release-list": [
                mb_payload.normalize(r.model_dump(by_alias=True, exclude_unset=True))
                for r in releases
            ]
        }
    }


async def get_releases_by_discid_async(
    disc_id: str, *, includes: list[str], cdstubs: bool
) -> dict[str, Any]:
    releases = await current().request(
        lambda c: c.lookup_by_discid(disc_id, includes=includes, cdstubs=cdstubs)
    )
    return {
        "disc": {
            "release-list": [
                mb_payload.normalize(r.model_dump(by_alias=True, exclude_unset=True))
                for r in releases
            ]
        }
    }

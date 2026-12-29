"""An artist's picture from fanart.tv, by the artist's MusicBrainz ID (#1020).

fanart.tv files its artist thumbnails, square and usually 1000 pixels a side,
under the artist's MBID, so the picture is about whoever MusicBrainz says the
artist is and nothing is matched by name. Harmonist fills in the first
thumbnail: choosing among several would be a guess. A person choosing one is
offered them all (`artist_choices`, #1400).

Every request carries Harmonist's project key, and a user's personal key when
they have one, which gets them newer images (two days old rather than seven).
Both go in headers rather than the address, so neither turns up anywhere an
address is logged. The project key is public by design (see
`docs/design/external-services.md`).

Nothing is cached. A picture is fetched when the user identifies an artist or
reads it again, or by the background pass a few artists at a time
(`artist_images`, #1303), which writes it beside the NFO, and the folder is
then where it lives.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Final
from urllib.parse import urlsplit

import httpx

from . import retry_after

#: Harmonist's project key, registered for it with fanart.tv by its maintainer.
#: It isn't a secret and can't be one: every copy of Harmonist carries it, as
#: every copy of Kodi and Jellyfin carries theirs. It says which project asked,
#: and opens nothing that isn't public. Moving it out of the source would hide
#: it from nobody.
PROJECT_KEY: Final = "995a4425378642b9355bd248421f9623"

#: How long one request may take. A picture is fetched while the user waits
#: for an identification, so a slow answer has to end in an error they can
#: retry rather than a page that never comes back.
TIMEOUT = httpx.Timeout(10.0)

_API = "https://webservice.fanart.tv/v3.2/music/{mbid}"
_PAGE = "https://fanart.tv/artist/{mbid}/"
_ASSET_HOST = "assets.fanart.tv"


class FanartError(Exception):
    """fanart.tv couldn't be asked, or answered something that can't be used.
    Never "no picture": that is `None` from `artist_thumb`."""

    def __init__(self, message: str, wait: timedelta | None = None) -> None:
        super().__init__(message)
        #: How long fanart.tv asked to be left alone, if it said.
        self.wait = wait


@dataclass(frozen=True)
class Thumb:
    """One of fanart.tv's artist thumbnails, and what it says about whose it
    is."""

    url: str
    #: fanart.tv's page for the artist, which the credit links to.
    page: str
    #: The copyright holder fanart.tv has recorded, if it has one.
    copyright: str = ""


def available(personal_key: str) -> bool:
    """Whether fanart.tv can be asked at all: it answers nothing without a key."""
    return bool(PROJECT_KEY or personal_key)


async def artist_thumb(
    mbid: str, *, personal_key: str, user_agent: str, client: httpx.AsyncClient
) -> Thumb | None:
    """The first of the artist `mbid`'s thumbnails on fanart.tv.

    None when fanart.tv has no artist with that ID, or no thumbnail for it.
    Raises `FanartError` when it can't be asked or answers something
    unreadable, including a thumbnail that isn't on its own image host.
    """
    listed = await _listed(mbid, personal_key, user_agent, client)
    return _thumb(mbid, listed[0]) if listed else None


async def artist_thumbs(
    mbid: str, *, personal_key: str, user_agent: str, client: httpx.AsyncClient
) -> list[Thumb]:
    """Every thumbnail fanart.tv has of the artist `mbid`, in its order, for a
    person to choose from (#1400). Empty where `artist_thumb` gives None, and
    raises as it does, for any of them."""
    listed = await _listed(mbid, personal_key, user_agent, client)
    return [_thumb(mbid, entry) for entry in listed]


def page_for(mbid: str) -> str:
    """fanart.tv's page for the artist, where an image can be added."""
    return _PAGE.format(mbid=mbid)


async def _listed(
    mbid: str, personal_key: str, user_agent: str, client: httpx.AsyncClient
) -> list[Any]:
    """The artist's thumbnails as fanart.tv lists them."""
    try:
        response = await client.get(
            _API.format(mbid=mbid), headers=_headers(personal_key, user_agent), timeout=TIMEOUT
        )
        if response.status_code == httpx.codes.NOT_FOUND:
            return []
        response.raise_for_status()
        answer: Any = response.json()
    except httpx.HTTPError as exc:
        raise FanartError(f"fanart.tv: {exc}", retry_after.of(exc)) from exc
    except ValueError as exc:
        raise FanartError("fanart.tv answered with no JSON") from exc
    if not isinstance(answer, dict):
        raise FanartError("fanart.tv answered with no object")
    thumbs = answer.get("artistthumb")
    return thumbs if isinstance(thumbs, list) else []


def _thumb(mbid: str, entry: object) -> Thumb:
    said = entry if isinstance(entry, dict) else {}
    url = str(said.get("url", ""))
    _check_host(url)
    holder = str(said.get("copyright") or "").strip()
    return Thumb(
        url=url,
        page=page_for(mbid),
        copyright="" if holder.casefold() == "unknown" else holder,
    )


def _headers(personal_key: str, user_agent: str) -> dict[str, str]:
    headers = {"User-Agent": user_agent}
    if PROJECT_KEY:
        headers["api-key"] = PROJECT_KEY
    if personal_key:
        headers["client-key"] = personal_key
    return headers


def _check_host(url: str) -> None:
    """A picture's address is fanart.tv's answer, so it must be on fanart.tv's
    own image host before anything is sent there."""
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname != _ASSET_HOST:
        raise FanartError(f"fanart.tv gave {url!r}, which isn't on {_ASSET_HOST}")

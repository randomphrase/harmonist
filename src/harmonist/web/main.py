"""FastAPI application for Harmonist."""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import math
import os

# Demo mode is conditionally imported in create_app() — keeps demo-only code
# out of the production import path entirely.
import re
import sqlite3
import sys
import unicodedata
import zoneinfo
from collections import Counter
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Container,
    Coroutine,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import lru_cache, partial, wraps
from inspect import iscoroutinefunction, signature
from ipaddress import ip_address
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Annotated, Any, Literal, Protocol, TypeIs, get_args
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError as PydanticValidationError
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from harmonist import (
    acoustid,
    acoustid_gardener,
    activity,
    activity_store,
    album_files,
    album_moves,
    album_writes,
    archive,
    artist_choices,
    artist_fill,
    artist_folders,
    artist_images,
    artist_nfo,
    artist_updates,
    artists,
    artwork,
    artwork_store,
    artwork_updates,
    artwork_watch,
    audio_damage,
    audit,
    auto_apply,
    background,
    bookmark_writes,
    caa_async,
    caa_cache,
    caa_listings,
    compare,
    contributions,
    cover_art,
    derived,
    disc_fill,
    fanart_tv,
    findability,
    folder_ops,
    formats,
    gardener,
    id_registry,
    images,
    inbox_pages,
    library_index,
    library_titles,
    live_counts,
    lrclib,
    lyric_choices,
    lyric_coverage,
    lyric_languages,
    lyric_writes,
    lyrics,
    lyrics_gardener,
    match,
    mb_cache,
    mb_client,
    mb_lookup,
    mb_search,
    mb_tracks,
    navidrome,
    nfo_history,
    nfo_records,
    nfo_writer,
    pending_downloads,
    pregaps,
    progress,
    provenance,
    reconcile,
    redownloads,
    request_load,
    scanner,
    storage_paths,
    tag_history,
    timing,
    track_assignment,
    url_recovery,
    wikimedia,
)
from harmonist import album_artwork as album_artwork_mod
from harmonist import config as config_mod
from harmonist import retag as retag_mod
from harmonist import sidecar as sidecar_mod
from harmonist import tagger as tagger_mod
from harmonist.activity_store import Level
from harmonist.artist_store import ArtistRead, ArtistStore
from harmonist.async_workers import Workers
from harmonist.bandcamp_hook import HarmonistSyncer, album_slug
from harmonist.formats import owned
from harmonist.job_store import AlbumHistory, FolderMove
from harmonist.match import Ranking, match_releases
from harmonist.models import (
    Album,
    AlbumState,
    ArtworkWatch,
    BandcampInfo,
    BorrowedArtwork,
    FoundBy,
    IncludedPregap,
    MatchCandidate,
    Release,
    Sidecar,
    store_name,
    title_words,
    titles_match,
)
from harmonist.tagger import PicardCompatibleTagger, Tagger, tagsets_for
from harmonist.transforms import NO_CHOICES, TaggingChoices, TagTransform
from harmonist.web import artist_work, cgroup, dir_watcher, pam_setup, periodic, tailscale_pam
from harmonist.web.reconcile_runner import (
    ReconcileRunner,
    reconcile_pending_orphans_async,
    wrote_anything,
)
from harmonist.web.scan_runner import ScanRunner
from harmonist.web.security import (
    BasicAuthMiddleware,
    CSRFMiddleware,
    OwnerAuthMiddleware,
    Principal,
)
from harmonist.web.server_output import ServerOutput
from harmonist.web.sync_runner import AlreadyRunningError, SyncRunner

_MB_URL_RE = re.compile(r"/release/([a-f0-9-]{36})", re.IGNORECASE)
_MB_ARTIST_URL_RE = re.compile(r"/artist/([a-f0-9-]{36})", re.IGNORECASE)
# A bare MBID can be a real UUID (36 hex+dashes) OR a demo-mode pseudo-MBID
# like "demo-rel-thamesmen". Accept any alphanumeric-plus-dashes token; the
# downstream MB lookup will fail clearly if the value isn't actually valid.
_MBID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*$")


def _extract_mbid(value: str) -> str | None:
    """Pull an MBID out of a raw input — accepts either a full MB release
    URL (extracts the UUID) or any bare MBID-shaped token.
    """
    s = (value or "").strip()
    if not s:
        return None
    if m := _MB_URL_RE.search(s):
        return m.group(1).lower()
    if _MBID_RE.fullmatch(s):
        return s
    return None


log = logging.getLogger(__name__)

# For a `log.exception` that sits beside a `_flash_response(..., album=...)`: the
# traceback belongs in the SERVER log, not in the feed. `_flash_response` has
# already recorded the failure as a user-facing entry, attributed to the album
# and carrying the reason — so without this flag the feed's WARNING+ mirror
# (activity._ActivityLogHandler) adds a second ERROR row saying "tag failed" and
# nothing else, under no album at all. One failure, one entry (#258).
#
# Only for the paired sites. A `log.exception` with no flash beside it — the
# background passes, the ignores-file writes — is the ONLY notice the user gets
# and must go on mirroring.
_LOG_ONLY = {"_activity": True}

# Cookie saves used to serialize by blocking the loop. Keep the actual file
# writes serialized on their workers, including when a request stops waiting.
_cookie_write_lock = Lock()
_ignore_write_lock = Lock()


HARMONY_BASE = "https://harmony.pulsewidth.org.uk"

# Most audit rows to render under one activity entry's "what changed". One action
# can produce hundreds — the first scan of a large library records every album it
# meets — and the feed re-polls every 2s, so rendering them all put ~150 KB on the
# wire each time. The count in the summary is always the true total; the album's
# own page carries its full history (#118).
AUDIT_DETAIL_LIMIT = 20

# Terminal states — hidden from the inbox, shown in the library.
_TERMINAL_STATES = {AlbumState.COMPLETE, AlbumState.INCOMPLETE}

# Albums per page of the Library grid, and the sizes the pager's control offers
# (#144). Each offered size divides evenly by 4 and 5 — the lg/xl column counts
# of the grid — so a full page never ends in a ragged part-row.
#
# This used to be one fixed number, on the grounds that a size changing underneath
# the reader would make the same `?page=N` link resolve to different albums. That
# holds only while the size is invisible to the URL: `?page=2&limit=40` names one
# set of albums for good. So the size is addressable state alongside the page, and
# the cookie below is only ever consulted for a URL that omits it.
_LIBRARY_PAGE_SIZES = (20, 40, 60)
_LIBRARY_PAGE_SIZE = _LIBRARY_PAGE_SIZES[0]
# Largest page the grid will render, whatever a URL asks for. Off-menu sizes are
# honoured (a hand-typed `?limit=7` is harmless, and the pager copes), but an
# unbounded one would put the whole library through a template on one request.
_LIBRARY_LIMIT_MAX = 200
# Remembers the reader's chosen page size so a bare visit to `/` renders it in the
# first paint. A cookie rather than localStorage precisely because the server has
# to know: the Library grid is server-rendered inline (#139), so a size the client
# held would mean rendering the default and then replacing it — a visible reflow
# and a second request on every load.
_LIBRARY_LIMIT_COOKIE = "harmonist-library-limit"
_LIBRARY_LIMIT_COOKIE_MAX_AGE = 365 * 24 * 60 * 60
_ARTISTS_VIEW_COOKIE = "harmonist-artists-view"
_ARTISTS_VIEW_COOKIE_MAX_AGE = 365 * 24 * 60 * 60

# Tabs on the index page. `?tab=` is validated against this before it reaches the
# template — the value is interpolated into a `panel-<name>` lookup in the tab
# script, so an unchecked one from the URL would be reflected into the page.
_INDEX_TABS = ("inbox", "library", "activity")


# Library filters (#174), slug → (label, predicate). Every predicate reads a field
# already on the in-memory Album, so filtering costs no lookup and no rescan
# (#140's no-MB-on-the-request-path constraint) and persists nothing — the grid
# asks a question about state it can already see, it does not record an answer.
#
# The control includes maintenance filters and browsing by Origin.
#
# *What is broken?* — the defect filters, which pick out albums that are terminal
# but wrong. That is the Library's original problem: it is where a defect goes to
# be forgotten. An album with a structural gap may derive COMPLETE and show only a
# small tile badge, a coverless album shows nothing at all, and a mixed-codec album
# (#316) shows nothing either — its one MP3 among the M4As is named on the album's
# own page and nowhere else. None of them is findable at library scale without a
# filter.
#
# The mixed-format filter asks about the *codec disagreement*, not about the codec.
# Which formats a library holds is a separate question from this defect filter.
# Origin (#728) is a browsing facet with the same finite choices as the album
# page; it replaces the active filter just as the maintenance choices do.
#
# *What has moved that I could take?* — `update-available` (#287), which is not the
# same question and must not be read as one. An album whose release has grown an
# ISRC is not wrong; it is current as of the last time anything looked. It is
# invisible for a different reason: today the only way to discover an update is to
# open that album's page, so at library scale improvements to MusicBrainz land
# where nobody sees them.
#
# `update_available` is the one predicate NOT derived by the scanner — it is set by
# `gardener.refresh_flag` from the album page and the startup warm-up. Reading it
# is still free; the cost was paid when the flag was written. See the field's own
# note for why a False can mean "we have not looked".
#
# Insertion order is the order the control offers them. Slugs are URL-visible and
# outlive any wording change, so they are not derived from the labels.
def _is_actionable_incomplete(a: Album) -> bool:
    """INCOMPLETE, and the user has not already accepted it as finished (#196).

    The filter answers "what is wrong that I could fix?", so an album whose
    missing tracks are known to be unobtainable does not belong in it — the
    Pink Floyd Blu-ray where only the stereo mixes were ever ripped is not a
    defect, it is a decision. The album is still INCOMPLETE and its page still
    says so; it simply stops presenting itself as work. Only completeness can be
    muted (#720), so the same album with an unassigned file stays a gap.
    """
    return a.state == AlbumState.INCOMPLETE and not (
        a.sidecar is not None and a.sidecar.tracks_unavailable
    )


def _has_unassigned_file(a: Album) -> bool:
    return a.unassigned_track_count > 0


def _is_partially_tagged(a: Album) -> bool:
    return a.partial_tag_count is not None


# Structural gaps (#1009), slug → (label, predicate). Three findings under one
# menu, because they are one concern seen from either side — the album's files
# and its release's tracklist don't line up: a track with no file (INCOMPLETE), a
# file carrying the release's ID but no track's (unassigned), and a file without
# the release's ID at all (partially tagged). The last two derive COMPLETE
# (`_files_tagged_with` is an `any()`), so nothing else finds them.
#
# The roll-up is the filter; the kinds beneath it are mostly there to say what a
# structural gap is. Each is labelled as the tile's badge for it is, and together
# they are the albums the tile's lower-left warning badges mark.
_STRUCTURAL_GAPS: dict[str, tuple[str, Callable[[Album], bool]]] = {
    "incomplete": ("Incomplete", _is_actionable_incomplete),
    "unassigned": ("Tracks unassigned", _has_unassigned_file),
    "partial": ("Partially tagged", _is_partially_tagged),
}


def _has_structural_gap(a: Album) -> bool:
    return any(found(a) for _, found in _STRUCTURAL_GAPS.values())


# The menu's options, the roll-up first.
_LIBRARY_GAPS = {
    "structural-gaps": ("Structural gaps", _has_structural_gap),
    **_STRUCTURAL_GAPS,
}


# URL slugs are explicit; the order puts the widest-reaching updates first, by
# `owned.ORDER`, which is the order the Inbox threshold is chosen on (#273).
_LIBRARY_UPDATE_LEVELS = {
    "update-structure": owned.Significance.STRUCTURE,
    "update-identity": owned.Significance.IDENTITY,
    "update-enrichment": owned.Significance.ENRICHMENT,
    "update-cosmetic": owned.Significance.COSMETIC,
    "update-settings": owned.Significance.SETTINGS,
}

_LIBRARY_ARTWORK_UPDATES = {
    "artwork-available": "Artwork updates",
    "artwork-addition": "Addition",
    "artwork-replacement": "Replacement",
}

_LIBRARY_ARTWORK = {
    "no-artwork": "No artwork",
    "artwork-missing-tracks": "Tracks missing artwork",
    "artwork-different-tracks": "Different artwork across tracks",
    "artwork-oversize": "Oversize artwork",
    "disrupts-artist-artwork": navidrome.DISRUPTS,
}

_LIBRARY_LYRICS = {
    lyric_coverage.Finding.PRESENT: "Has lyrics",
    lyric_coverage.Finding.MISSING: "Likely missing lyrics",
    lyric_coverage.Finding.UPGRADE: "Can upgrade lyrics",
    lyric_coverage.Finding.CLEANUP: "Duplicate lyrics",
}


# Stable URL slugs, independent of the labels shown on the album page.
_LIBRARY_ORIGINS = {
    "origin-bandcamp": provenance.Origin.BANDCAMP,
    "origin-qobuz": provenance.Origin.QOBUZ,
    "origin-amazon": provenance.Origin.AMAZON,
    "origin-beatport": provenance.Origin.BEATPORT,
    "origin-cd": provenance.Origin.CD,
    "origin-unknown": provenance.Origin.UNKNOWN,
}

_LIBRARY_CODECS = {
    "codec-flac": "FLAC",
    "codec-alac": "ALAC",
    "codec-mp3": "MP3",
    "codec-aac": "AAC",
    "codec-vorbis": "Vorbis",
    "codec-opus": "Opus",
}


_LIBRARY_ACOUSTID = {
    acoustid.Finding.MISMATCH: "Possible track mismatch",
    acoustid.Finding.COVERAGE: "All coverage gaps",
    acoustid.Finding.UNLINKED: "No recording linked",
    acoustid.Finding.NO_MATCH: "No fingerprint match",
    acoustid.Finding.FAILED: "Check failed",
    acoustid.Finding.UNCHECKED: "Not checked",
    acoustid.Finding.AGREEMENT: "All agree",
}

_COVERAGE_FILTERS = (
    acoustid.Finding.COVERAGE,
    acoustid.Finding.UNLINKED,
    acoustid.Finding.NO_MATCH,
)
_COVERAGE_ORDER = {
    "": "Most affected files",
    "acoustid-fewest": "Fewest affected files",
    "acoustid-artist": "Artist name",
}
_SINGLE_GAP = "acoustid-single"


@dataclass(frozen=True)
class _LibraryAudio:
    acoustid_findings: dict[str, Mapping[acoustid.Finding, int]] | None = None
    acoustid_unavailable: bool = False
    decoding_errors: frozenset[str] | None = frozenset()


def _library_facet(slug: str) -> str:
    """Single-choice categories replace themselves; other findings intersect."""
    if slug in _LIBRARY_ORIGINS:
        return "origin"
    if slug in _LIBRARY_CODECS:
        return "codec"
    if slug in _LIBRARY_ACOUSTID:
        return "acoustid"
    if slug == "update-available" or slug in _LIBRARY_UPDATE_LEVELS:
        return "updates"
    if slug in _LIBRARY_ARTWORK:
        return "artwork"
    if slug in _LIBRARY_LYRICS:
        return "lyrics"
    if slug in _LIBRARY_ARTWORK_UPDATES:
        return "artwork_updates"
    if slug in _LIBRARY_GAPS:
        return "gaps"
    return slug


def _library_filters(
    ignored: Mapping[str, activity_store.IgnoredUpdate],
    audio: _LibraryAudio = _LibraryAudio(),
    disruptions: Container[str] | None = (),
) -> dict[str, tuple[str, Callable[[Album], bool]]]:
    """The filter chips, in the order the control offers them.

    The roll-up and its significance filters share one ignore predicate: an
    album ignored at its current MusicBrainz version is not listed as work.

    Only the FILTER subtracts them. The tile keeps its Update badge, exactly as
    an album accepted with `tracks_unavailable` keeps its Incomplete one — the
    difference is still a true fact about the album, and hiding a fact is a
    different act from not presenting it as something to do.
    """

    def actionable_update(album: Album) -> bool:
        return album.update_available and not gardener.is_ignored(album, ignored)

    def at_level(level: owned.Significance) -> Callable[[Album], bool]:
        return lambda album: actionable_update(album) and album.update_significance == level

    def from_origin(origin: provenance.Origin) -> Callable[[Album], bool]:
        return lambda album: provenance.origin(album) == origin

    def contains_codec(codec: str) -> Callable[[Album], bool]:
        return lambda album: codec in album.audio_codecs

    findings = audio.acoustid_findings

    def has_finding(finding: acoustid.Finding) -> Callable[[Album], bool]:
        return lambda album: findings is not None and finding in findings.get(album.id, ())

    # Saved gaps survive removal of the key. Omit the filter only on a read failure.
    errors = audio.decoding_errors
    decoding: dict[str, tuple[str, Callable[[Album], bool]]] = {}
    if errors is not None:
        decoding["decoding-errors"] = ("Decoding errors", lambda a: a.id in errors)

    coverage: dict[int, frozenset[lyric_coverage.Finding]] = {}

    def has_lyrics_finding(finding: lyric_coverage.Finding) -> Callable[[Album], bool]:
        def matches(album: Album) -> bool:
            if id(album) not in coverage:
                coverage[id(album)] = lyric_coverage.findings(album)
            return finding in coverage[id(album)]

        return matches

    operations: dict[int, artwork.Operation | None] = {}

    def artwork_operation(album: Album) -> artwork.Operation | None:
        if id(album) not in operations:
            operations[id(album)] = artwork_updates.operation(album)
        return operations[id(album)]

    now = datetime.now(UTC)

    def is_new(album: Album) -> bool:
        added_at = album.sidecar.added_at if album.sidecar else None
        return added_at is not None and timedelta(0) <= now - added_at < timedelta(days=7)

    return {
        **{slug: (origin.value, from_origin(origin)) for slug, origin in _LIBRARY_ORIGINS.items()},
        "new": ("New", is_new),
        **_LIBRARY_GAPS,
        "no-artwork": (
            "No artwork",
            lambda a: a.artwork_local is not None and a.artwork_local.missing,
        ),
        "artwork-missing-tracks": (
            "Tracks missing artwork",
            lambda a: a.artwork_local is not None and a.artwork_local.missing_tracks,
        ),
        "artwork-different-tracks": (
            "Different artwork across tracks",
            lambda a: a.artwork_local is not None and a.artwork_local.different_tracks,
        ),
        "artwork-oversize": (
            "Oversize artwork",
            lambda a: a.artwork_local is not None and a.artwork_local.oversize,
        ),
        **(
            {"disrupts-artist-artwork": (navidrome.DISRUPTS, lambda a: a.id in disruptions)}
            if disruptions is not None
            else {}
        ),
        **{
            finding.value: (label, has_lyrics_finding(finding))
            for finding, label in _LIBRARY_LYRICS.items()
        },
        "artwork-available": ("Artwork updates", lambda a: artwork_operation(a) is not None),
        "artwork-addition": (
            "Addition",
            lambda a: artwork_operation(a) is artwork.Operation.ADDITION,
        ),
        "artwork-replacement": (
            "Replacement",
            lambda a: artwork_operation(a) is artwork.Operation.REPLACEMENT,
        ),
        "mixed-format": (
            "Mixed formats",
            lambda a: a.audio_format == scanner.MIXED_FORMAT,
        ),
        **{slug: (codec, contains_codec(codec)) for slug, codec in _LIBRARY_CODECS.items()},
        **decoding,
        "update-available": ("Tag updates", actionable_update),
        **{
            slug: (level.value.capitalize(), at_level(level))
            for slug, level in _LIBRARY_UPDATE_LEVELS.items()
        },
        **{
            finding.value: (label, has_finding(finding))
            for finding, label in _LIBRARY_ACOUSTID.items()
            if findings is not None
        },
        # Release match first (#618): an album is in at most one of these two.
        "possible-mismatch": (
            "Possible release mismatch",
            lambda a: contributions.possible_mismatch(contributions.assess(a)),
        ),
        "mb-contributions": (
            "MB contributions",
            lambda a: contributions.contribution_due(contributions.assess(a)),
        ),
    }


#: The slugs the filter control accepts, and the label each one renders under.
#: Split out because two readers need only this half — validating a query
#: parameter and titling a filtered grid — and neither has an ignore map to
#: hand, nor any use for one.
_LIBRARY_FILTER_LABELS: dict[str, str] = {
    slug: f"AcoustID · {label}" if slug in _LIBRARY_ACOUSTID else label
    for slug, (label, _) in _library_filters({}, _LibraryAudio(acoustid_findings={})).items()
}


async def _ignored_updates(jobs: background.Jobs) -> dict[str, activity_store.IgnoredUpdate]:
    """The user's ignored updates, or an empty map when the store cannot answer.

    **Falls open**, and the direction is the whole of the judgement. An empty map
    lists albums the user has asked to be left alone, which is annoying and
    visible and recoverable by pressing Ignore again; a map that wrongly said
    "ignored" would hide real work with no symptom at all. So the failure that
    shows too much is the one to take.

    Loud in the log rather than on the page: the surface it degrades is a filter
    count, and a banner over the Library saying a table could not be read is a
    worse answer than the Library simply being complete.
    """
    try:
        return await jobs.store.ignored_updates()
    except activity_store.StoreUnavailableError as error:
        await activity.log_async(
            jobs.store.events,
            partial(
                log.error,
                "could not read which updates are ignored — listing them all this time",
                exc_info=error,
            ),
        )
        return {}


async def _apply_ignored_updates(
    jobs: background.Jobs,
) -> dict[str, activity_store.IgnoredUpdate] | None:
    """Read before admitting writes; None means the pass must stop, never an empty map."""
    try:
        return await jobs.store.ignored_updates()
    except activity_store.StoreUnavailableError as error:
        # Unlike a listing, a writer cannot assume no updates are ignored.
        # The outcome is owned by storage even if this pass's caller goes away.
        await activity.log_async(
            jobs.store.events,
            partial(
                log.error,
                "Updates not applied: could not read which updates are ignored",
                exc_info=error,
            ),
        )
        return None


async def _ignored_artist_updates(
    jobs: background.Jobs,
) -> dict[str, activity_store.IgnoredArtistUpdate]:
    """The user's ignored artist updates (#1078), or an empty map when the store
    cannot answer: falls open, as `_ignored_updates` does and for its reasons."""
    try:
        return await jobs.store.ignored_artist_updates()
    except activity_store.StoreUnavailableError as error:
        await activity.log_async(
            jobs.store.events,
            partial(
                log.error,
                "could not read which artist updates are ignored — listing them all this time",
                exc_info=error,
            ),
        )
        return {}


async def _image_provenance(request: Request) -> AsyncIterator[None]:
    """Prepare artwork planning before rendering takes a file worker.

    A failed read supplies its degraded answer only for this request; the next
    one retries. Accepted writers bypass this scope and check current evidence.
    """
    jobs: background.Jobs = request.app.state.scan_runner.jobs
    rows = await jobs.read(lambda: derived.originals_async(jobs.store))
    with derived.using(rows):
        yield


async def _album_bookmarks(
    request: Request, _provenance: Annotated[None, Depends(_image_provenance)] = None
) -> dict[str, activity_store.IgnoredUpdate]:
    """Await once per request before its legacy render/file work takes a worker."""
    return await _ignored_updates(request.app.state.scan_runner.jobs)


async def _artist_bookmarks(request: Request) -> dict[str, activity_store.IgnoredArtistUpdate]:
    """Artist listings share one request-scoped snapshot, never a persistent cache."""
    return await _ignored_artist_updates(request.app.state.scan_runner.jobs)


async def _navidrome_bookmarks(request: Request) -> dict[str, str] | None:
    """On a failed read, keep the warnings but don't offer an unchecked box."""
    jobs: background.Jobs = request.app.state.scan_runner.jobs
    try:
        return await jobs.store.ignored_navidrome_artwork()
    except activity_store.StoreUnavailableError:
        return None  # Logged by the store. Both detail panels explain the failure.


NavidromeBookmarks = Annotated[dict[str, str] | None, Depends(_navidrome_bookmarks)]
AlbumBookmarks = Annotated[dict[str, activity_store.IgnoredUpdate], Depends(_album_bookmarks)]
ArtistBookmarks = Annotated[
    dict[str, activity_store.IgnoredArtistUpdate], Depends(_artist_bookmarks)
]


# When reading one album's tags is slow enough to say so (#300). Generous: this
# is every file in the album opened and parsed, so a long album on a modest NAS
# is legitimately a second or two, and #299 is the case where it is minutes.
_SLOW_ALBUM_READ = timedelta(seconds=10)

# When the whole disk-vs-MusicBrainz comparison is slow enough to say so. The
# most valuable of the three, and the reason it exists as well as the two
# beneath it: a page can be slow with no single phase crossing its own
# threshold, and this is the line that says so anyway.
_SLOW_COMPARE = timedelta(seconds=15)

# Longest search query the Library will act on (#180). Unlike `?filter=`'s slug,
# `q` is free text, and it is reflected into every URL this page builds — seventeen
# of them — so an unbounded one bloats the whole render. A hundred characters is
# past any album or artist name; beyond it, someone pasted something.
_LIBRARY_QUERY_MAX = 100

# How often the library is rescanned regardless of what the file watcher did
# (#151). A constant, not a setting: it is the period of a backstop nobody
# should have to reason about, and the two things it protects against — a
# network mount inotify can't see, a watcher killed by an exhausted watch limit
# — give the user nothing to tune against. The cost that would justify a knob
# isn't there either: an unchanged library is a stat per file and no tag reads.
_RESCAN_INTERVAL = timedelta(hours=1)

# The update check's cadence lives in `gardener` (`SWEEP_TICK`), not here
# (#349). It used to be `_UPDATE_CHECK_INTERVAL` beside the rescan's,
# which was wrong in a way that only shows up in the arithmetic: the tick is not
# an independent knob, it is the denominator the pass divides `SWEEP_WINDOW` by
# to size its slice. Kept in two modules the pair drifted, and the rate ended up
# at roughly eight times what the goal needed, delivered in hundred-request
# bursts. One constant, owned by the code that has to reason about it.

# The header that tells `/library` to name the resolved view in the address bar
# (#180). The search form cannot spell its own `hx-push-url`: it does not know the
# query until the reader types it, and the page size and filter it must carry come
# from the server anyway.
#
# A header rather than a hidden input, precisely so it stays OUT of the URL. The
# form degrades to a real GET on `action` without JS, and a marker in the field set
# would strand itself in the address bar there — the same wart `?anchor=` leaves,
# which is the bug `web-ui` rule 2b was written about. Nothing to strand if it was
# never a field.
_LIBRARY_PUSH_HEADER = "x-harmonist-push-url"


# Log-line format, with vs without a timestamp. In a container the log driver
# stamps every line at capture (`docker logs -t`, or a collector) in one clock, so
# an app timestamp only collides with the driver's in a possibly-different TZ (a
# double-stamp) — omit it there, matching uvicorn's own convention (its
# access/error lines carry none). In bare local dev nothing else stamps, so keep a
# timestamp for readability.
_LOG_FORMAT_WITH_TS = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_LOG_FORMAT_NO_TS = "%(levelname)s %(name)s: %(message)s"


def _in_container() -> bool:
    """True when running inside a container. `HARMONIST_IN_CONTAINER` is baked into
    our image (explicit, build-time); `/.dockerenv` is Docker's runtime marker, so
    the package also self-detects if run in a container we didn't build."""
    return os.environ.get("HARMONIST_IN_CONTAINER") == "1" or Path("/.dockerenv").exists()


def _configure_logging(cfg: config_mod.Config) -> ServerOutput:
    """Send `harmonist.*` logs (with tracebacks) to stdout so they show up in
    `docker logs`.

    Without this, the only handler on the `harmonist` logger is the activity
    feed mirror (`activity.install_log_handler`), which records just the
    message text and drops `exc_info`. Because that handler *exists*, Python's
    `logging.lastResort` stderr fallback is suppressed — so a `log.exception`
    in a background thread surfaces as a one-line flash with no stack trace
    anywhere. A real stream handler with a formatter fixes that.

    Idempotent: `create_app()` runs many times under test. The level always
    tracks the current config; the stdout handler is installed once.
    """
    level = getattr(logging, cfg.log_level.upper(), logging.INFO)
    logger = logging.getLogger("harmonist")
    logger.setLevel(level)

    # Quiet bandcampsync's own loggers (named "ignores", "sync", … — see its
    # logger.py). They flood every sync with one line per purchase: a
    # "Syncing item N of M" (INFO) and, worse, a "Skipping item … present in
    # the ignore file" (WARNING — for a perfectly NORMAL already-downloaded
    # item) for all ~400. Raise their thresholds so genuine third-party
    # problems still surface but the per-item normal-operation chatter doesn't.
    # Honour DEBUG: if the operator asked for DEBUG, leave them verbose.
    # (Left "bandcamp" at INFO — its "Found item …" lines are per-item but
    # have been useful for diagnosing matching; revisit in the log audit, #53.)
    if level > logging.DEBUG:
        logging.getLogger("ignores").setLevel(logging.ERROR)
        logging.getLogger("sync").setLevel(logging.WARNING)

    for handler in logger.handlers:
        if isinstance(handler, ServerOutput):
            return handler
    output = ServerOutput(sys.stdout)
    fmt = _LOG_FORMAT_NO_TS if _in_container() else _LOG_FORMAT_WITH_TS
    output.setFormatter(logging.Formatter(fmt))
    logger.addHandler(output)
    # Bubbling to the root logger could perform a second, blocking write.
    logger.propagate = False
    return output


def _validate_runtime_paths(cfg: config_mod.Config) -> None:
    """Log the process uid/gid and verify the music + config dirs are writable.

    A bind-mount permission problem otherwise surfaces as a silent "jam" — the
    scan/reconcile runs but every sidecar/config write fails — so fail fast at
    startup with an actionable message. Gates startup from the lifespan.
    """
    import platform

    log.info(
        "Harmonist %s — build %s — Python %s on %s",
        _app_version(),
        _git_sha(),
        platform.python_version(),
        platform.platform(),
    )
    ids = ""
    if hasattr(os, "getuid"):
        ids = f"uid={os.getuid()} gid={os.getgid()} groups={sorted(os.getgroups())}"
    log.info("Harmonist starting (%s)", ids or "user id unavailable on this platform")
    _check_timezone()
    for label, d in (("music", cfg.paths.music_dir), ("config", cfg.paths.config_dir)):
        try:
            d.mkdir(parents=True, exist_ok=True)
            probe = d / f".harmonist-write-test-{os.getpid()}"
            probe.touch()
            probe.unlink()
        except OSError as e:
            raise RuntimeError(
                f"The {label} directory {d} is not writable by this process "
                f"({ids or 'current user'}): {e}. Harmonist must write "
                f"{'sidecars + cover art' if label == 'music' else 'config + the id registry'} "
                f"there. Fix the bind-mount's ownership/permissions — set the container's "
                f"`user:` to the directory's owner (`id -u`/`id -g`), or chown the directory "
                f"— and restart."
            ) from e
    log.info("Path check OK — %s and %s are writable", cfg.paths.music_dir, cfg.paths.config_dir)


def create_app(
    cfg: config_mod.Config | None = None,
    *,
    tagger: Tagger | None = None,
) -> FastAPI:
    """Application factory. Tests can pass a pre-built config and/or a swap-in
    tagger implementation.
    """
    if cfg is None:
        cfg = config_mod.load()
    output = _configure_logging(cfg)
    # Durable activity + audit store (issue #33) — point it at the config dir before
    # anything records, so nothing is lost and the feed survives restarts. Demo mode
    # stays in memory: it shares the REAL config dir (only the music dir is
    # sandboxed), so a file-backed store would write demo events into the user's
    # genuine history — and re-open a DB the demo has no business touching (#69).
    if cfg.demo_mode:
        activity_store.init_memory()
    else:
        activity_store.init(cfg.paths.config_dir / "activity.db")
    activity.install_log_handler()
    project_root = Path(__file__).resolve().parent.parent.parent.parent
    if cfg.auth.mode == "tailscale_pam_setup":
        # No library routes, startup scan, sync or background work during enrollment.
        setup = pam_setup.create_app(
            cfg.paths.config_dir, _pam_host(cfg), project_root / "templates", output
        )
        _install_security_middleware(setup, cfg)
        log.info("Tailscale PAM setup is waiting for the library owner")
        return setup

    if tagger is None:
        tagger = PicardCompatibleTagger()
    mb_lookup.configure(cfg.musicbrainz.user_agent)
    # How long a fetched MusicBrainz release may be re-served (#127). After the
    # store is initialised, since that is where the rows live.
    mb_cache.configure(timedelta(seconds=cfg.musicbrainz.cache_ttl_seconds))
    # …and how long the Cover Art Archive's answer may be (#436). The same knob
    # for the other service, set from the same place, a week rather than an hour.
    caa_cache.configure(timedelta(seconds=cfg.cover_art.cache_ttl_seconds))
    # Copies of artwork a re-tag overwrote, so replacing it can be undone (#131).
    # `artwork_dir` sandboxes itself in demo mode rather than switching off, so
    # the demo exercises the real path.
    artwork_store.configure(
        cfg.artwork_dir,
        max_bytes=cfg.artwork_store.max_bytes,
        keep_per_album=cfg.artwork_store.keep_per_album,
    )
    # Where the Cover Art Archive's own images are kept once fetched (#276).
    # Beside the artwork store rather than inside it: these are copies of
    # something the archive still has, so losing one costs a re-fetch, and they
    # must not compete for the space that store promises to an album's undo.
    # Capped on its own terms for the same reason (#439).
    cover_art.configure_cache(cfg.artwork_cache_dir, max_bytes=cfg.cover_art.image_cache_max_bytes)
    # Audit paths are recorded relative to the library (#98). Demo mode already
    # has its sandbox substituted into cfg, so this follows it automatically.
    audit.set_library_root(cfg.paths.music_dir)
    # A sidecar-less album's id derives from its path relative to the same root,
    # so re-pointing a bind-mount at the same library doesn't re-identify all of
    # it (#114).
    id_registry.set_library_root(cfg.paths.music_dir)
    # Both stores are idle here; the audit store and log mirroring are ready.
    storage_paths.migrate_artwork_cache(cfg.artwork_dir / "caa", cfg.artwork_cache_dir)

    scan_runner = ScanRunner(cfg.paths.music_dir, lookup=cfg.navidrome)

    async def not_configured() -> None:
        raise RuntimeError("Sync runner has not been configured")

    sync_runner = SyncRunner(runner_fn=not_configured, jobs=scan_runner.jobs)

    if cfg.demo_mode:
        from harmonist import demo

        log.warning(
            "DEMO MODE ACTIVE — mocked MusicBrainz/Bandcamp, sandboxed music dir at %s "
            "(the configured music_dir is NOT touched)",
            cfg.paths.music_dir,
        )
        demo.install()
        demo.ensure_seeded(cfg.paths.music_dir, persistent_history=True)

        async def demo_resolve_after_download(album_dir: Path) -> None:
            # The demo twin of `resolve_after_download` below. MB is monkey-patched
            # by demo.install(), so this reaches the mocked catalogue rather than
            # the network — but it is otherwise the same code, which is the point:
            # a re-download's tagging is what the demo is there to show.
            await _resolve_by_store_url(
                album_dir, sync_runner.app.state.cfg, tagger, scan_runner.jobs
            )

        async def runner_fn() -> Any:
            cfg = sync_runner.app.state.cfg
            # Same link-only rule as the real runner: the popover override wins,
            # else auto-detect (any Needs-Link album or pending potential-download).
            override = sync_runner.link_only_override
            sync_runner.link_only_override = None
            auto = (
                any(
                    a.state == AlbumState.NEEDS_SYNC
                    for a in await scan_runner.jobs.io.run(scan_runner.scan_now)
                )
                or pending_downloads.count() > 0
            )
            link_only = override if override is not None else auto
            await activity.record_async(
                scan_runner.jobs.store.events,
                "Sync started (link-only) — downloads are paused this sync."
                if link_only
                else "Sync started (full) — new purchases will be downloaded.",
            )
            result = await demo.run_demo_sync_async(
                cfg.paths.music_dir,
                scan_runner.jobs,
                link_only=link_only,
                download_format=cfg.bandcamp.download_format,
                max_downloads_per_sync=cfg.bandcamp.max_downloads_per_sync,
                ignores_file=cfg.ignores_file,
                progress_callback=sync_runner.set_current_item,
                position_callback=sync_runner.set_position,
                # Use the real matching/tagging path for fresh and replacement downloads.
                post_download_callback=demo_resolve_after_download,
            )
            # Run the REAL post-sync mis-tag detection (like the non-demo runner),
            # so a mis-tag surfaces AFTER a sync rather than being pre-seeded. Pass
            # the demo-patched MB fns explicitly — the defaults were bound at import,
            # before demo.install() monkey-patched them.
            if result.unmatched_purchases():
                await _detect_mistags_after_sync(
                    cfg,
                    result,
                    scan_runner.jobs,
                    albums=await scan_runner.jobs.io.run(scan_runner.scan_now),
                    progress=sync_runner.set_current_item,
                )
            # Downloads done; the status bar shouldn't stay pinned to the last
            # album's name while we wrap up.
            sync_runner.set_current_item("finishing up…")
            scan_runner.request_scan()  # downloads landed → refresh the snapshot
            return result
    else:

        def resolve_after_download(album_dir: Path) -> None:
            # Each freshly-downloaded album: look up its store URL on MB and
            # tag immediately, so an in-MB release lands straight in the
            # Library rather than waiting in NEEDS_MBID for a manual search.
            # bandcampsync's synchronous hook retains the destination reservation
            # until async tagging, its records and publication have completed.
            scan_runner.jobs.sync(
                lambda: _resolve_by_store_url(
                    album_dir, sync_runner.app.state.cfg, tagger, scan_runner.jobs
                ),
                completing=True,
            )

        async def runner_fn() -> Any:
            # Read config FRESH each run (app.state.cfg, set just below) so a Settings
            # change — e.g. max-downloads — takes effect without a restart, rather
            # than using a value captured at create_app time.
            cfg = sync_runner.app.state.cfg
            # Albums waiting to link to a purchase (NEEDS_SYNC) usually need an
            # OLD purchase that an incremental sync wouldn't re-page — so the
            # backfill could never see it. Force a full collection re-page when
            # any exist (clear the checkpoint; bandcampsync rewrites a fresh one
            # at the end, so later syncs go back to incremental). Self-limiting:
            # a full sync resolves every NEEDS_SYNC album (link OR surrender).
            pending_links = await scan_runner.jobs.io.run(
                partial(_force_full_sync_if_pending_links, cfg, scan_runner)
            )
            # Adopt the existing library before fetching anything new: while any
            # album is unlinked (Needs Linking), this sync runs LINK-ONLY — it links
            # every on-disk match and surrenders the rest, but downloads nothing,
            # so we never re-download a copy of an album already on disk. The Sync
            # popover can force link-only either way (e.g. adopt a fully-reconciled
            # library); a forced link-only with nothing pending still needs the
            # full re-page that _force_full_sync only does when pending > 0.
            override = sync_runner.link_only_override
            sync_runner.link_only_override = None
            link_only = override if override is not None else pending_links > 0
            if link_only and pending_links == 0:
                await scan_runner.jobs.io.run(
                    partial(
                        _clear_bandcampsync_checkpoint,
                        cfg.paths.music_dir,
                        reason="link-only sync forced from the popover",
                    )
                )
            # The ONE sync-start entry, written here because this is where the
            # mode is decided — the runner's generic "started" line fired before
            # this point and so could never name it (#101).
            if link_only:
                await activity.record_async(
                    scan_runner.jobs.store.events,
                    f"Sync started (link-only) — {pending_links} album(s) to match. "
                    "Downloads are paused this sync and resume on the next one.",
                )
            else:
                await activity.record_async(
                    scan_runner.jobs.store.events,
                    "Sync started (full) — new purchases will be downloaded.",
                )
            result = await _run_bandcamp_sync(
                cfg,
                scan_runner.jobs,
                progress_callback=sync_runner.set_current_item,
                position_callback=sync_runner.set_position,
                post_download_callback=resolve_after_download,
                link_only=link_only,
            )
            if background.stopping():
                scan_runner.request_scan()
                return result
            # Downloads are done; the remaining work (mis-tag detection, the
            # unmatched report, the rescan) can take a few seconds. Re-label the
            # status so it doesn't sit pinned to the last album's name.
            sync_runner.set_current_item("finishing up — checking matches…")

            # Post-sync matching used to cold-scan the whole library TWICE (~80s
            # each on a big NAS) for a silent multi-minute hang. Now: each pass
            # gets a FAST cache-backed scan_now() (only just-changed albums re-read
            # tags), runs in pipeline order so each sees the prior pass's links/
            # demotes (a shared stale snapshot would re-surrender a just-linked
            # album), shows progress, and the relink + mis-tag passes are SKIPPED
            # entirely when no purchase linked to nothing (the common case).
            #   1. relink albums whose purchase used a DIFFERENT one of the
            #      release's Bandcamp URLs than the tagged slug,
            #   2. spot mis-tags (release-group join → demote with a suggestion),
            #   3. surrender whatever's genuinely still unlinked.
            def post_sync_albums() -> list[Album]:
                # A concurrent correction made the match inconclusive. Even a
                # full sync must leave that album for a fresh pass (#1233).
                return [a for a in scan_runner.scan_now() if a.path not in result.deferred_albums]

            if await scan_runner.jobs.io.run(result.unmatched_purchases):
                # The relink + mis-tag passes do one MB lookup per still-unlinked
                # album, and MusicBrainz caps us at ~1/sec — so tell the user why
                # "finishing up" can sit for minutes, rather than looking hung.
                await activity.record_async(
                    scan_runner.jobs.store.events,
                    "Cross-checking unmatched albums against MusicBrainz — limited to "
                    "~1 lookup/sec, so this can take a few minutes on a large sync.",
                )
                await _link_unmatched_by_release_urls(
                    cfg,
                    result,
                    scan_runner.jobs,
                    albums=await scan_runner.jobs.io.run(post_sync_albums),
                    progress=sync_runner.set_current_item,
                )
                await _detect_mistags_after_sync(
                    cfg,
                    result,
                    scan_runner.jobs,
                    albums=await scan_runner.jobs.io.run(post_sync_albums),
                    progress=sync_runner.set_current_item,
                )
            # `collection_checkpoint_token is None` means bandcampsync paged the
            # WHOLE collection (no checkpoint applied) — only then is "no matching
            # purchase" conclusive enough to surrender an album to NEEDS_MBID.
            full_sync = getattr(result, "collection_checkpoint_token", None) is None
            await _report_unmatched_after_sync(
                cfg,
                scan_runner.jobs,
                full_sync=full_sync,
                albums=await scan_runner.jobs.io.run(post_sync_albums),
            )
            # Observability for failed links: pair the surrender line's store_url
            # with the purchase URLs to answer "why didn't X link?". On a full
            # library these are few and meaningful (a real mismatch / re-download),
            # so log the count summary AND each purchase URL at INFO.
            unmatched = await scan_runner.jobs.io.run(result.unmatched_purchases)
            if unmatched:
                await audit.record_async(
                    scan_runner.jobs.store.events, "unmatched_purchases", count=len(unmatched)
                )
                for pid, purl, plabel in unmatched:
                    await audit.record_async(
                        scan_runner.jobs.store.events,
                        "unmatched_purchase",
                        item_id=pid,
                        url=purl,
                        label=plabel,
                    )
            scan_runner.request_scan()  # downloads/links landed → refresh the snapshot
            return result

    sync_runner._runner_fn = runner_fn
    # The Downloads chosen before the last stop, from the store opened above,
    # demo's included (#1243): listed in the Inbox, and fetched by the next sync.
    pending_downloads.load()

    # Paths the user has explicitly Forgot. Exempted from auto-reconcile so
    # the runner doesn't immediately undo the user's intent. In-memory only:
    # restart clears the set (acceptable tradeoff per user feedback).
    forgotten_paths: set[Path] = set()

    async def reconcile_runner_fn(status_updater: Callable[..., None]) -> None:
        # A manual pass can start before the initial scan has finished.
        snapshot = scan_runner.albums() if scan_runner.has_completed() else None
        try:
            stats = await reconcile_pending_orphans_async(
                cfg.paths.music_dir,
                scan_runner.jobs,
                status_updater=status_updater,
                exempt_paths=forgotten_paths,
                albums=snapshot,
            )
        except Exception:
            # Died partway: whatever it wrote before then is unknown, so refresh.
            scan_runner.request_scan()
            raise
        # Each reservation refreshes its folders and ScanRunner requests a full
        # scan if that fails (#1337). Without an initial snapshot, a write may
        # have landed after the scanner passed its folder but before publication.
        if snapshot is None and wrote_anything(stats):
            scan_runner.request_scan()

    reconcile_runner = ReconcileRunner(runner_fn=reconcile_runner_fn, jobs=scan_runner.jobs)

    # Auto-run reconcile once the initial library scan finishes — so MBID-tagged
    # (and ©cmt-URL-recoverable) orphans get sidecars on startup without needing
    # someone to open the inbox first.
    # Two things want the first snapshot, so the slot holds both rather than
    # either one quietly displacing the other: reconcile, and #287's warm-up of
    # the update-available flags. Reconcile goes first — it can change an album's
    # identity, and warming a flag onto an Album that reconcile is about to
    # replace would be work thrown away.
    def _on_first_scan() -> None:
        reconcile_runner.start()
        _start_flag_warm_up(scan_runner)
        _artwork_check_if_idle(app, sync_runner, reconcile_runner, scan_runner, check=False)

    scan_runner.set_on_first_complete(_on_first_scan)
    scan_runner.set_on_rebuilt(lambda albums: _start_rebuilt_recheck(scan_runner, albums))

    templates_dir = project_root / "templates"
    static_dir = project_root / "static"
    templates = Jinja2Templates(directory=str(templates_dir))
    templates.env.globals["harmony_base"] = HARMONY_BASE
    templates.env.globals["AlbumState"] = AlbumState
    templates.env.globals["DISRUPTS_ARTIST_ARTWORK"] = navidrome.DISRUPTS
    templates.env.globals["album_artist_parts"] = artists.credit_parts
    templates.env.globals["all_no_lyrics"] = lyrics.all_no_lyrics
    templates.env.filters["lyric_language_name"] = lyric_languages.name
    # Widest-reaching first, as the Library's update menu lists them (#273).
    templates.env.globals["update_levels"] = tuple(reversed(owned.ORDER))
    # Widest first, as the tag levels are listed (#852).
    templates.env.globals["artwork_operations"] = tuple(reversed(artwork_updates.ORDER))
    templates.env.globals["lyrics_levels"] = tuple(lyric_coverage.Significance)
    templates.env.globals["artist_levels"] = artist_updates.SCALE
    templates.env.globals["nfo_updates"] = tuple(artists.NfoUpdate)
    templates.env.globals["update_lead_rows"] = gardener.LEAD_ROWS
    templates.env.globals["held_reason"] = auto_apply.held_reason
    templates.env.globals["artwork_held_reason"] = auto_apply.artwork_held_reason
    templates.env.globals["lyrics_held_reason"] = auto_apply.lyrics_held_reason
    templates.env.globals["artwork_queued"] = auto_apply.artwork_queued
    templates.env.globals["lyrics_queued"] = auto_apply.lyrics_queued
    templates.env.globals["update_queued"] = auto_apply.queued
    templates.env.globals["artist_update_queued"] = auto_apply.artist_queued
    templates.env.globals["artist_nfo_queued"] = auto_apply.nfo_queued
    templates.env.globals["applying_updates"] = auto_apply.is_applying
    templates.env.globals["any_queued"] = auto_apply.any_queued
    templates.env.globals["album_writing"] = album_writes.writing
    templates.env.globals["store_name"] = store_name
    templates.env.globals["display_path"] = _display_path
    templates.env.globals["rel_path"] = _rel_path
    templates.env.globals["ago"] = _ago
    templates.env.globals["until"] = _until
    templates.env.globals["local_time"] = _local_time
    templates.env.globals["local_stamp"] = _local_stamp
    templates.env.globals["missing_discs"] = _missing_discs
    # The one MusicBrainz note's legend (#328), composed from BOTH comparisons.
    # A global rather than a context key because the two partials that render
    # the note are included from two different responses, and threading one more
    # value through each call site is how they drift apart.
    templates.env.globals["headline"] = compare.headline
    # Whether that note has anything to act on (#352) — a global for the same
    # reason, and reading the same two comparisons, so the tint cannot disagree
    # with the legend it is drawn behind.
    templates.env.globals["advisory"] = compare.advisory
    # The album page's Additional info (#634), and the URLs inside a comment.
    templates.env.globals["additional_info"] = provenance.info
    templates.env.globals["link_parts"] = url_recovery.link_parts
    # An artist NFO's biography is HTML, as the players read it (#1018).
    templates.env.globals["biography_text"] = artist_nfo.biography_text
    # A single release named by its title and disambiguation (#635).
    templates.env.globals["release_title"] = _release_title
    templates.env.globals["suggested_row"] = _suggested_row
    templates.env.globals["AUDIT_DETAIL_LIMIT"] = AUDIT_DETAIL_LIMIT
    # "1400×1400 · JPEG · 718 KB" (#155). A global rather than a filter for the
    # reason `headline` is one: the Artwork section states the same facts about
    # an image in three places — the row, the incoming side, the full-size view —
    # and they must not be three spellings of it.
    templates.env.globals["describe_image"] = artwork.describe
    templates.env.globals["too_large_image"] = artwork.too_large
    templates.env.globals["image_size_limit"] = artwork.PLAYER_MAX_BYTES
    # No `track_columns` global any more (#309). The tracklist's headings used
    # to be a module constant, which only worked while the answer was the same
    # for every album; they are now a property of the comparison, which is what
    # lets a column be EARNED by this album's tags. `_track_list.html` reads
    # `tracklist.columns`, so the headings and the row's cells still come from
    # one source and cannot get out of step.
    templates.env.globals["demo_mode"] = cfg.demo_mode
    # Evaluated per-render (callable, not a constant) so the header's
    # Sync/Set-up button flips the moment cookies are saved.
    templates.env.globals["bandcamp_configured"] = lambda: _bandcamp_configured(cfg)

    # Cache-bust the static links by each file's mtime, so a rebuilt stylesheet
    # or a changed script is always re-fetched — a newly-added utility class
    # can't be missed because the browser served a stale bundle. The script
    # needs it as much as the stylesheet: with no Cache-Control, Safari reuses a
    # file by heuristic for a long time, and served an `artwork-viewer.js` that
    # predated the Artwork section's row controls, which then did nothing
    # (#659). Re-read per render (cheap stat) so a `make css` during dev takes
    # effect without a server restart.
    def static_version(name: str) -> int:
        path = static_dir / name
        return int(path.stat().st_mtime) if path.exists() else 0

    templates.env.globals["static_version"] = static_version

    shutdown_tasks: set[asyncio.Task[None]] = set()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            async with services(_app):
                yield
        finally:
            await output.drain()

    @asynccontextmanager
    async def services(_app: FastAPI) -> AsyncIterator[None]:
        # Fail fast on a bind-mount permission problem (otherwise it looks like
        # a silent scan/reconcile jam) and log the process uid/gid.
        try:
            await scan_runner.jobs.probe_io.run(partial(_validate_runtime_paths, cfg))
            # Startup just created and removed a file in the music directory.
            _app.state.music_probe = (cfg.paths.music_dir, True, True, monotonic())
        except BaseException:
            # Startup has not reached the normal lifespan cleanup yet.
            await scan_runner.jobs.close()
            raise
        musicbrainz = mb_client.Client(_app.state.cfg.musicbrainz.user_agent)
        await musicbrainz.start()
        _app.state.musicbrainz = musicbrainz
        scan_runner.jobs.musicbrainz = musicbrainz
        scan_runner.jobs.attach_loop()
        cover_archive = caa_async.create(scan_runner.jobs)
        _app.state.cover_archive = cover_archive
        # Opt-in allocation tracing for memory diagnosis (off by default — it
        # roughly doubles per-object overhead). Set HARMONIST_TRACEMALLOC=1, then
        # read the top allocations from GET /debug/memory.
        if os.environ.get("HARMONIST_TRACEMALLOC"):
            import tracemalloc

            tracemalloc.start(int(os.environ.get("HARMONIST_TRACEMALLOC_FRAMES", "1")))
            log.info("tracemalloc enabled — GET /debug/memory for top allocations")
        # Engage the background scanner once the event loop is running, kicking
        # the initial library scan off the request path.
        scan_runner.attach_loop()
        # Watch the music dir so files added/removed outside the app (manual
        # copies) trigger a rescan. Fires only on local mounts (see dir_watcher).
        watch_stop = asyncio.Event()
        watch_task = asyncio.create_task(
            dir_watcher.watch_music_dir(
                cfg.paths.music_dir,
                scan_runner.request_refresh,
                io=scan_runner.jobs.io,
                events=scan_runner.jobs.store.events,
                settle=timedelta(seconds=cfg.library.watch_settle_seconds),
                stop_event=watch_stop,
            )
        )
        # And rescan on a timer regardless, as the backstop for a watcher that
        # isn't working — blind on a network mount (#152), or dead from an
        # exhausted inotify watch limit. Both are silent, which is the whole
        # reason this exists; neither is common, which is why it stays out of
        # sight (#151). It coalesces with the watcher's kick through `_dirty`
        # rather than competing with it — two kicks are one scan — and a rescan
        # that finds nothing changed is a stat per file and no tag reads.
        rescan_task = asyncio.create_task(
            periodic.run_periodically(
                _RESCAN_INTERVAL,
                lambda: _periodic_rescan_if_idle(sync_runner, reconcile_runner, scan_runner),
                name="library rescan",
                events=scan_runner.jobs.store.events,
                stop_event=watch_stop,
            )
        )
        # And ask MusicBrainz what it has been doing (#270) — still off unless
        # the user turned it on, but the *tick* is what checks, not the startup
        # config. The level moves from Settings now (#312), and a task that was
        # never created cannot be started by a config change; a sleeping timer
        # that returns immediately costs one asyncio task per process, which is
        # cheaper than the restart it saves. `_app.state.cfg` is read per tick
        # for the same reason — the closure's `cfg` is the startup one, and
        # reading it would make the setting save, look applied, and do nothing.
        check_task = asyncio.create_task(
            periodic.run_periodically(
                gardener.SWEEP_TICK,
                lambda: _update_check_if_idle(_app, sync_runner, reconcile_runner, scan_runner),
                name="update check",
                events=scan_runner.jobs.store.events,
                stop_event=watch_stop,
                on_schedule=gardener.note_next_pass,
            )
        )
        # And write what the user trusts Harmonist with (#273): on its own tick,
        # since it spends no MusicBrainz budget and so does not wait on the
        # update check's level. Reads the threshold per tick, like the check.
        apply_task = asyncio.create_task(
            periodic.run_periodically(
                gardener.SWEEP_TICK,
                lambda: _auto_apply_if_idle(_app, sync_runner, reconcile_runner, scan_runner),
                name="auto-apply",
                events=scan_runner.jobs.store.events,
                stop_event=watch_stop,
            )
        )
        artwork_task = asyncio.create_task(
            periodic.run_periodically(
                artwork_updates.TICK,
                lambda: _artwork_check_if_idle(_app, sync_runner, reconcile_runner, scan_runner),
                name="artwork check",
                events=scan_runner.jobs.store.events,
                stop_event=watch_stop,
            )
        )
        lyrics_task = asyncio.create_task(
            periodic.run_periodically(
                lyrics_gardener.TICK,
                lambda: _lyrics_check_if_idle(_app, sync_runner, reconcile_runner, scan_runner),
                name="lyrics check",
                events=scan_runner.jobs.store.events,
                stop_event=watch_stop,
            )
        )
        audio_task = asyncio.create_task(
            periodic.run_periodically(
                acoustid_gardener.TICK,
                lambda: _acoustid_check_if_idle(_app, sync_runner, reconcile_runner, scan_runner),
                name="AcoustID check",
                events=scan_runner.jobs.store.events,
                stop_event=watch_stop,
                on_schedule=lambda at: setattr(_app.state, "acoustid_next_pass", at),
            )
        )
        _app.state.artist_work = artist_work.ArtistWork()
        try:
            yield
        finally:
            # Accepted writes own their audit/history, Activity and
            # inventory publication. Keep the store and scanner alive until
            # every such completion has drained, regardless of request fate.
            scan_runner.jobs.stop()
            scan_runner.stop()
            _app.state.artist_work.stop()
            watch_stop.set()
            watch_task.cancel()
            rescan_task.cancel()
            check_task.cancel()
            apply_task.cancel()
            artwork_task.cancel()
            lyrics_task.cancel()
            audio_task.cancel()

            async def finish() -> None:
                for task in (
                    watch_task,
                    rescan_task,
                    check_task,
                    apply_task,
                    artwork_task,
                    lyrics_task,
                    audio_task,
                ):
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass  # These timers were explicitly stopped above.
                    except Exception as error:
                        # A failed timer or watcher must be reported without
                        # preventing accepted writes from finishing teardown.
                        await activity.log_async(
                            scan_runner.jobs.store.events,
                            partial(
                                log.error, "background timer or watcher failed", exc_info=error
                            ),
                        )
                try:
                    await _app.state.artist_work.close()
                finally:
                    try:
                        await scan_runner.jobs.drain()
                    finally:
                        try:
                            await scan_runner.close()
                        finally:
                            try:
                                await scan_runner.jobs.close()
                            finally:
                                try:
                                    await cover_archive.close()
                                finally:
                                    await musicbrainz.close()

            # Keep the whole completion alive if the lifespan's waiter is
            # cancelled. In particular, scanner disposal follows write history
            # and publication, even when the server stops waiting for teardown.
            closing = asyncio.create_task(finish())
            shutdown_tasks.add(closing)

            def finished(task: asyncio.Task[None]) -> None:
                shutdown_tasks.discard(task)
                if not task.cancelled() and (error := task.exception()) is not None:
                    log.error("application shutdown failed", exc_info=error, extra=_LOG_ONLY)

            closing.add_done_callback(finished)
            await asyncio.shield(closing)

    app = FastAPI(title="Harmonist", lifespan=lifespan)
    app.state.cfg = cfg
    app.state.acoustid = None if cfg.demo_mode else acoustid.Inspector()
    app.state.lrclib = lrclib.Client(
        _app_version(), transport=demo.lyrics_transport() if cfg.demo_mode else None
    )
    app.state.settings_lock = asyncio.Lock()
    app.state.purchase_lock = asyncio.Lock()
    sync_runner.app = app  # lets runner_fn read app.state.cfg fresh each sync

    # The update check plans what a re-tag would write, so it judges each album
    # under the spelling settings the write would apply (#685) — read off the
    # live config at the moment it looks, since Settings applies without a
    # restart.
    def titles_changed(before: library_titles.Membership, after: library_titles.Membership) -> None:
        settings = app.state.cfg.tagging.choices()
        if TagTransform.ALBUM_DISAMBIGUATION_IF_NEEDED in settings.transforms:
            _start_settings_recheck(
                scan_runner,
                replace(settings, library_releases=before),
                replace(settings, library_releases=after),
            )

    def begin_library(*, keep_timer: bool = False) -> None:
        # The store and scan are being replaced together. A surviving release
        # ID says nothing about this library's files, refusals or observations.
        library_index.reset_from(())
        live_counts.reset_from(())
        library_titles.configure(titles_changed)
        auto_apply.reset()
        gardener.reset_pacing(keep_timer=keep_timer)
        gardener.configure(
            lambda: library_titles.choices(app.state.cfg.tagging.choices()), owner=scan_runner
        )
        gardener.configure_routing(
            lambda: app.state.cfg.gardener, artists=lambda: app.state.cfg.artists
        )
        artwork_updates.configure(
            lambda: app.state.cfg.tagging.folder_cover,
            lambda: app.state.cfg.gardener,
        )

    begin_library()
    app.state.templates = templates
    app.state.sync_runner = sync_runner
    app.state.reconcile_runner = reconcile_runner
    app.state.scan_runner = scan_runner
    app.state.forgotten_paths = forgotten_paths
    app.state.tagger = tagger

    @app.middleware("http")
    async def _rescan_after_mutation(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        # The counters the status poll redraws on, as they stand before the
        # handler reads anything, for the page to carry to its first poll
        # (#1013). They have to be read first: a scan publishes its snapshot,
        # and an artwork check its observation, before advancing its counter,
        # so a counter read first is never newer than what is drawn after it.
        # At worst the page redraws once for nothing; it never misses a change.
        request.state.scan_seq = request.app.state.scan_runner.seq
        request.state.artwork_revision = artwork_updates.revision()
        request.state.writes_ended = album_writes.ended()
        # One action scope per state-changing request, so the activity entry the
        # handler writes and every audit record beneath it share an action_id
        # (#84). Opened HERE, before call_next, because the id must be in scope
        # while the handler runs. Tasks and the bounded file adapters copy the
        # context, so awaited storage and synchronous writers share the action.
        # GETs are excluded: they mutate nothing, so they produce no audit rows.
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            with activity_store.action():
                response = await call_next(request)
        else:
            response = await call_next(request)
        # A state-changing request likely touched the library (tag, forget,
        # confirm, erase…). Trigger a background re-scan; the per-album mtime
        # cache keeps it cheap, and request_scan() is a no-op until engaged.
        # An endpoint that changed nothing the inbox reflects (e.g. skipping a
        # potential download, or matching one to a Library album) sets
        # `request.state.skip_rescan` to opt out — a rescan there is pure inbox
        # flicker while it runs.
        if request.method in ("POST", "PUT", "PATCH", "DELETE") and not getattr(
            request.state, "skip_rescan", False
        ):
            request.app.state.scan_runner.request_scan()
        return response

    @app.middleware("http")
    async def _write_owner(request: Request, call_next: Any) -> Response:
        with (
            background.using(scan_runner.jobs if hasattr(app.state, "musicbrainz") else None),
            album_writes.using(scan_runner.jobs.writes),
            mb_client.using(getattr(app.state, "musicbrainz", None)),
        ):
            response: Response = await call_next(request)
            return response

    _install_security_middleware(app, cfg)
    # Outermost, so a request counts as in flight for everything the server does
    # with it — the security stack included.
    app.add_middleware(_CountInFlight)

    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    _register_routes(app)
    if cfg.demo_mode:
        _register_demo_routes(app, partial(begin_library, keep_timer=True))
    return app


class _CountInFlight:
    """Mark every HTTP request as in flight while it is served (#793), so the
    library-wide background passes can stay out of its way (`request_load`).

    Plain ASGI rather than `@app.middleware("http")`: it has to span the whole
    response, body included, and it should cost nothing on a request beyond a
    lock taken twice.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        with request_load.serving():
            await self.app(scope, receive, send)


def _pam_host(cfg: config_mod.Config) -> str:
    hosts = cfg.server.allowed_hosts
    if len(hosts) != 1 or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", hosts[0]):
        raise RuntimeError(
            "Tailscale PAM requires one exact service hostname in server.allowed_hosts. "
            'Use allowed_hosts = ["music-example.border0.io"] with your PAM hostname '
            "in [server]. Check HARMONIST_ALLOWED_HOSTS for an override."
        )
    return hosts[0]


def _is_loopback(host: str) -> bool:
    try:
        return ip_address(host).is_loopback
    except ValueError:
        # A hostname outside Docker gives no assurance of a local bind.
        return host == "localhost"


def _install_security_middleware(app: FastAPI, cfg: config_mod.Config) -> None:
    """Install the security stack from inside out.

    Starlette wraps middleware in registration order so that the *last*
    one added is the outermost. We want hostname rejection to happen
    first (cheapest, blocks DNS rebinding before any other code runs),
    then CSRF (no DB lookup, fast reject), then optional auth (innermost
    so a failed auth challenge doesn't expose internal headers to
    untrusted hosts). Hence: auth → CSRF → trusted-host, in that order.
    """
    if cfg.auth.mode == "tailscale_pam":
        subject = cfg.auth.pam_owner_subject
        assert subject is not None  # Required by AuthConfig in this mode.
        app.add_middleware(
            OwnerAuthMiddleware,
            owner=Principal(tailscale_pam.PROVIDER, _pam_host(cfg), subject),
            verify=tailscale_pam.Verifier(app.state.scan_runner.jobs.store.events).verify,
        )
        log.info("Tailscale PAM owner verification enabled")
    elif cfg.auth.enabled or cfg.auth.mode == "basic":
        if not cfg.auth.username or not cfg.auth.password_hash:
            log.error(
                "Basic auth selected but auth.username/password_hash is empty; "
                "REFUSING TO START with broken auth. Run "
                "`python -m harmonist.web.security` to generate a password hash."
            )
            raise RuntimeError(
                "Basic auth (auth.enabled or auth.mode) requires username and password_hash"
            )
        app.add_middleware(
            BasicAuthMiddleware,
            username=cfg.auth.username,
            password_hash=cfg.auth.password_hash,
            workers=app.state.scan_runner.jobs.passwords,
        )

    app.add_middleware(CSRFMiddleware)
    # Always allow loopback so the container healthcheck (Host: 127.0.0.1) and
    # local curl keep working when the list is tightened to real hostnames —
    # TrustedHostMiddleware strips the port, so bare loopback names suffice.
    # (Skip when "*" is present; the list is already permissive.)
    allowed_hosts = list(cfg.server.allowed_hosts)
    if "*" not in allowed_hosts:
        allowed_hosts += ["127.0.0.1", "localhost", "::1"]
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)

    # Best-effort warning: a non-loopback bind with a permissive host
    # allow-list is the configuration that hands the worst-case DNS-
    # rebinding attack to a passing browser. We don't refuse to start
    # — some setups (Docker behind a trusted proxy) intentionally use
    # ["*"] — but we want this to land in the logs.
    if not _is_loopback(cfg.server.host) and cfg.server.allowed_hosts == ["*"]:
        log.warning(
            "server.host=%s but server.allowed_hosts=['*']. For non-loopback "
            "binds, set allowed_hosts to your actual hostname(s) to enable "
            "DNS-rebinding protection. See docs/security.md.",
            cfg.server.host,
        )


def _register_demo_routes(app: FastAPI, begin_library: Callable[[], None]) -> None:
    from harmonist import demo

    @app.post("/demo/reset", response_class=HTMLResponse)
    async def demo_reset(request: Request) -> Response:
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        return await jobs.complete(lambda: reset_library(request))

    async def reset_library(request: Request) -> Response:
        runner: ScanRunner = request.app.state.scan_runner
        with runner.jobs.pause_passes() as ready:
            if (
                not ready
                or request.app.state.sync_runner.is_running
                or request.app.state.reconcile_runner.is_running
                or runner.status()["state"] == "scanning"
                or album_writes.any_writing()
            ):
                return await _flash_response_async(
                    request,
                    "Demo is busy",
                    "Wait for the current operation before resetting.",
                    level=Level.WARNING,
                    tasks_changed=False,
                    status_code=409,
                )
            try:
                await runner.jobs.io.run(
                    partial(
                        demo.reset, request.app.state.cfg.paths.music_dir, persistent_history=True
                    )
                )
            except RuntimeError as e:
                return await _flash_response_async(
                    request,
                    "Demo reset failed",
                    str(e),
                    level=Level.ERROR,
                    tasks_changed=False,
                    status_code=400,
                )
            begin_library()
            request.app.state.forgotten_paths.clear()
            runner.reset_on_loop()
        return await _flash_response_async(request, "Demo data reset", "back to original state")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _display_path(p: Path | str) -> str:
    """Friendlier path for the UI: abbreviate the home dir to ~. Absolute
    paths rarely mean anything to the user; the tail is what matters."""
    path = Path(p)
    try:
        return "~/" + str(path.relative_to(Path.home()))
    except ValueError:
        return str(path)


def _rel_path(p: Path | str, base: Path | str) -> str:
    """Album path shown relative to the music root (full paths are noise)."""
    try:
        return str(Path(p).relative_to(base))
    except ValueError:
        return _display_path(p)


def _album_comparison(
    album_dir: Path,
    release: Release,
    paths: Sequence[Path] | None = None,
    *,
    reads: tuple[_FileTags, _FileTags] | None = None,
    tagging: TaggingChoices = NO_CHOICES,
    included_pregaps: tuple[IncludedPregap, ...] = (),
) -> tuple[compare.AlbumComparison, compare.TracklistComparison]:
    """Read the album's files and compare their tags to `release` (#106, #135).

    Per-track rather than one album-level read, because whether the tracks agree
    with each other is itself information the panel shows — a field carried by
    six of eight tracks is what the album says, with two to point at.

    The MusicBrainz side goes through `tagsets_for`, so the comparison is against
    what tagging WOULD write rather than a second reading of the release. Files
    are read in track order, which is what breaks a tie.

    Both halves of the page come out of this ONE pass over the files. The album
    panel and the tracklist want the same tags, and this is a full open of every
    file in the album — the read cost #106 flags, and the same cost problem as
    #44 / #74. Reading them twice for one page view would be careless.

    `reads` extends that to a THIRD consumer (#485): the artwork view is built
    from the same tags, so the album page's comparison hands over the pass it
    already made rather than leaving the Artwork section to open every file
    again.
    """
    audio, video = _album_tracks(album_dir, paths, reads)
    tagsets = tagsets_for(release, tagging)
    mb_tracks = [
        compare.MBTrack(tags=ts, length_ms=length)
        for ts, length in zip(tagsets, match.mb_track_lengths(release), strict=True)
    ]
    return (
        # The album panel is the AUDIO's account of itself, deliberately (#226).
        # A video carries the same album-level tags but Harmonist never rewrites
        # them, so the first re-tag of an album with a bonus DVD would leave the
        # two halves disagreeing for good — a "label differs on 26 of 47 tracks"
        # pill that nothing on the page can clear.
        compare.AlbumComparison(
            fields=compare.album_fields(
                audio,
                tagsets[0] if tagsets else None,
                # Any country the release names is the country it came out in,
                # whichever one Picard's `preferred_release_countries` put on
                # the file (#346) — and Harmonist offers no setting to pick
                # between them, so reporting it would be a row the reader can
                # only silence by giving in. The album title had this too and
                # lost it in #547, because that one the user CAN resolve; see
                # `compare.album_fields`.
                accepted_countries=tagger_mod.release_countries(release),
            )
        ),
        compare.tracklist(
            _in_track_order(audio + video),
            mb_tracks,
            _media_of(release),
            confirmed_mbid=release["id"],
            # Which tracks carry artwork of their own, or none (#404) — off the
            # AUDIO only, since Harmonist never writes a video's tags and the
            # artwork plan never targets one. Costs no read: the images came off
            # disk with the tags, in the pass above.
            art=artwork.marks(audio),
            included_pregaps={
                p.pregap: p.track
                for p in pregaps.effective_for_tags(
                    [t for _, t in audio], included_pregaps, release["id"]
                )
            },
        ),
    )


def _album_disk_view(
    album_dir: Path,
    paths: Sequence[Path] | None = None,
    *,
    reads: tuple[_FileTags, _FileTags] | None = None,
) -> tuple[compare.AlbumComparison, compare.TracklistComparison]:
    """The same two halves as `_album_comparison`, from the files ALONE (#228).

    For an album whose MusicBrainz release has been deleted. Both panels used to
    decline to show anything, which drops the wrong half: the banner says "your
    files are untouched and still carry its tags" and the page then declines to
    show them, when those tags are the evidence the user would use to find the
    replacement release.

    One pass over the files, for the same reason `_album_comparison` makes one —
    and `reads` shares it with the artwork view, which this page's deleted-release
    response now renders too (#485).
    """
    audio, video = _album_tracks(album_dir, paths, reads)
    return (
        compare.AlbumComparison(fields=compare.album_fields(audio, None), mb_available=False),
        # Marked here too (#404): the release is gone, the artwork in the user's
        # own files is not, and this page renders the Artwork section for exactly
        # that reason (#485).
        compare.disk_tracklist(_in_track_order(audio + video), art=artwork.marks(audio)),
    )


#: The album's files read once — `(path, tags)`, before names are put on them.
_FileTags = list[tuple[Path, formats.TrackTags]]


def _album_file_tags(album_dir: Path, paths: Sequence[Path] | None) -> tuple[_FileTags, _FileTags]:
    """THE pass over the album's files, audio and video kept apart (#485).

    The tag comparison, artwork and embedded lyrics share this read. The
    comparison and artwork used to make a pass each,
    which is the read cost #106 flags and the same problem as #44 / #74: the
    page opened every file twice to answer two questions about the same tags.

    Paths rather than names, because the artwork plan names its targets BY PATH
    and the fingerprint a re-tag carries back has to mean the same files on both
    sides (#469). `_album_tracks` puts the names on for `compare`, which speaks
    in names so a multi-folder album's two "01 - Intro.m4a" stay distinct.
    """
    audio = album_files.for_paths(paths) if paths else album_files.audio_files(album_dir)
    video = album_files.videos_for_paths(paths) if paths else album_files.video_files(album_dir)
    # The whole pass, not each file: one line naming a slow album is the signal,
    # twenty-seven lines naming its tracks is the noise (#300).
    with timing.warn_if_slow(
        "album tag read", _SLOW_ALBUM_READ, album=album_dir, files=len(audio) + len(video)
    ):
        return (
            [(f, formats.read_tags(f)) for f in audio],
            [(f, formats.read_video_tags(f)) for f in video],
        )


def _album_tracks(
    album_dir: Path,
    paths: Sequence[Path] | None,
    reads: tuple[_FileTags, _FileTags] | None = None,
) -> tuple[list[tuple[str, formats.TrackTags]], list[tuple[str, formats.TrackTags]]]:
    """The album's files read as `(name, tags)`, audio and video kept apart.

    `reads` is a pass someone else has already made (#485), so a caller that
    also wants the artwork view does not open every file a second time to get
    it. Without one this makes the pass itself.

    Video is read too since #226 — a Picard-tagged `.m4v` states its disc, its
    position and its title exactly as the audio does, and not looking is what
    made a DVD with 26 of its 29 videos on disk report as entirely absent.

    Two lists rather than one because the two halves are used differently: the
    tracklist wants both, the album panel wants only the audio, and nothing that
    WRITES tags may see the video at all (#66).

    Names are relative to the album, so the two "01 - Intro.m4a" of a
    multi-folder album (#197) stay distinguishable in the tracklist. Identical
    to the bare name for a one-folder album.
    """
    audio, video = reads if reads is not None else _album_file_tags(album_dir, paths)
    return (
        [(_rel_to(f, album_dir), tags) for f, tags in audio],
        [(_rel_to(f, album_dir), tags) for f, tags in video],
    )


def _in_track_order(
    tracks: list[tuple[str, formats.TrackTags]],
) -> list[tuple[str, formats.TrackTags]]:
    """Audio and video interleaved back into one list, in track order.

    By name, which is the order both halves already arrived in — so "2-01
    Intro.m4v" lands after "1-21 Outro.m4a" rather than the videos trailing the
    whole album. Only matters where file order is what decides something: the
    disk-only tracklist (#228) renders in this order, and files carrying no
    track number at all are dealt into MusicBrainz's free slots by it.
    """
    return sorted(tracks, key=lambda t: album_files.sort_key(Path(t[0])))


def _merge_unscoped_audit(
    events: list[activity.Event], rows: Sequence[activity_store.StoredEvent]
) -> list[activity.Event]:
    """Fold audit rows that belong to no action into a page of activity entries,
    newest first (#123).

    They can't hang off an entry the way scoped rows do, so they take rows of
    their own. Merged by timestamp rather than appended, or a reconcile's
    `sidecar.create` would sit at the bottom of the page instead of beside the
    entry it happened alongside.
    """
    unscoped = [activity.from_stored(row) for row in rows]
    if not unscoped:
        return events
    return sorted([*events, *unscoped], key=lambda e: e.ts, reverse=True)


def _detail_by_anchor(
    events: Sequence[activity.Event],
    by_action: Mapping[str, list[activity_store.StoredEvent]],
) -> dict[int, list[activity_store.StoredEvent]]:
    """An action's audit rows, re-keyed from its action to the ONE entry that
    should carry them (#572).

    The feed used to look detail up by `action_id` straight from the template,
    which quietly assumed one activity entry per action. A re-tag that follows a
    MusicBrainz merge breaks that: it reports the tagging and names the merge,
    two entries the design requires to be said separately
    (docs/design/external-services.md), and both matched — so every
    audit row of the press was printed twice, under each of them.

    The anchor is the action's **user-facing outcome**: its first activity entry
    in feed order, which is newest-first, so it is the row the action finished
    by writing. That is `tag_history.group_records`' rule verbatim, and it is
    the same rule deliberately — the album page hangs a tagging's field-change
    summary off that entry, and two surfaces disagreeing about which row an
    action's records belong to is worse than either choice.

    Audit rows carry their own `action_id` but are never anchors: they are what
    is being hung, and `source` is what tells them apart. An entry with no id
    cannot anchor anything, which costs nothing — `recent()` always sets one.
    """
    anchors: dict[str, int] = {}
    for e in events:
        if e.action_id and e.source is activity_store.Source.ACTIVITY and e.id is not None:
            anchors.setdefault(e.action_id, e.id)
    return {
        anchor: rows for action_id, anchor in anchors.items() if (rows := by_action.get(action_id))
    }


def _missing_discs(absent: frozenset[int], disc_total: int | None) -> str:
    """The completeness badge's text — "Disc 2 of 2 is missing" — for an album
    whose shortfall is a whole medium with no files at all (#245).

    Names the disc because it can: `absent_media` is scanner-derived from the
    files' own `disk` tags, so this costs no MusicBrainz call. What it cannot
    name is the disc's TITLE — MusicBrainz has that, the files don't, and the
    badge renders before the release is fetched. The number is what's free.

    "of N" only in the singular. "Discs 2 and 3 of 4 are missing" parses as a
    fraction of a fraction; the plural drops it and stays readable.

    Deliberately says nothing about "disk". The badge's other branch already ends
    "tracks on disk", and this one used to read "a disc of this release has no
    tracks on disk" — two load-bearing near-homophones four words apart, which is
    a pun to parse before the fact arrives (#245).
    """
    discs = sorted(absent)
    if not discs:
        return ""  # caller's branch guards this; nothing sensible to say
    if len(discs) == 1:
        of_total = f" of {disc_total}" if disc_total else ""
        return f"Disc {discs[0]}{of_total} is missing"
    listed = f"{', '.join(str(d) for d in discs[:-1])} and {discs[-1]}"
    return f"Discs {listed} are missing"


def _ago(when: datetime | None) -> str:
    """A timestamp as rough elapsed time — "3 days ago".

    What the user actually wants to know from these is recency ("did this happen
    recently?"), not the calendar date, and a relative figure answers that at a
    glance. Templates pair it with the exact timestamp in a `title` so nothing is
    lost. Deliberately coarse: no "1 month" vs "4 weeks" hair-splitting, since
    the precise answer is one hover away."""
    if when is None:
        return ""
    seconds = (datetime.now(UTC) - when).total_seconds()
    if seconds < 0:
        return "just now"  # clock skew; don't render "in -3 days"
    for size, unit in ((31_536_000, "year"), (2_592_000, "month"), (86_400, "day"), (3600, "hour")):
        if seconds >= size:
            n = int(seconds // size)
            return f"{n} {unit}{'s' if n != 1 else ''} ago"
    if seconds >= 60:
        n = int(seconds // 60)
        return f"{n} minute{'s' if n != 1 else ''} ago"
    return "just now"


def _until(when: datetime) -> str:
    """A time still to come as rough remaining time — "in 6 minutes" (#623).

    Rounded up to the minute, so the countdown never says "in 0 minutes" while
    there is still time on it. A time already past — the batch is starting — is
    "any moment now" rather than a negative figure."""
    seconds = (when - datetime.now(UTC)).total_seconds()
    if seconds <= 0:
        return "any moment now"
    if seconds >= 3600:
        n = math.ceil(seconds / 3600)
        return f"in {n} hour{'s' if n != 1 else ''}"
    n = math.ceil(seconds / 60)
    return f"in {n} minute{'s' if n != 1 else ''}"


def _check_timezone() -> None:
    """Say which zone times are shown in, and warn about a `TZ` the system does
    not know (#865): libc quietly falls back to UTC for one, which would show
    every time an offset away from where the user set it, with no other sign."""
    zone = datetime.now().astimezone().tzname()
    tz = os.environ.get("TZ")
    if tz:
        try:
            zoneinfo.ZoneInfo(tz.removeprefix(":"))
        except zoneinfo.ZoneInfoNotFoundError, ValueError:
            log.warning(
                "TZ=%s is not a timezone this system knows; times are shown in %s", tz, zone
            )
            return
    log.info("times are shown in %s", zone)


def _local_time(when: datetime) -> str:
    """A stored UTC time as a short local date and time — "Oct 26 07:15" (#865).

    Local means the process's zone: `TZ` in a container, as other self-hosted
    images read it, and the system's zone elsewhere. Stored times stay UTC; only
    what the reader sees moves, so changing `TZ` re-renders every row at once.

    A single-digit day is padded with a figure space, one digit wide, so the
    feed's column of times stays aligned without a leading zero."""
    local = when.astimezone()
    return f"{local:%b} {local.day:\N{FIGURE SPACE}>2} {local:%H:%M}"


def _local_stamp(when: datetime) -> str:
    """The exact time for a tooltip, with its zone, and the UTC time beside it
    when they differ, since that is how `docker logs -t` stamps the log."""
    local = when.astimezone()
    exact = f"{local:%Y-%m-%d %H:%M:%S} {local.tzname()}"
    if local.utcoffset():
        return f"{exact} ({when.astimezone(UTC):%H:%M:%S} UTC)"
    return exact


# Libraries Harmonist builds on, for the About page. (name, pip distribution or
# None for non-Python deps, homepage, licence). Versions are filled in live.
_CREDITS: list[tuple[str, str | None, str, str]] = [
    ("FastAPI", "fastapi", "https://fastapi.tiangolo.com", "MIT"),
    ("Uvicorn", "uvicorn", "https://www.uvicorn.org", "BSD-3-Clause"),
    ("Pydantic", "pydantic", "https://docs.pydantic.dev", "MIT"),
    ("Jinja2", "jinja2", "https://jinja.palletsprojects.com", "BSD-3-Clause"),
    ("HTMX", None, "https://htmx.org", "0BSD"),
    ("Tailwind CSS", None, "https://tailwindcss.com", "MIT"),
    ("mutagen", "mutagen", "https://mutagen.readthedocs.io", "GPL-2.0-or-later"),
    (
        "musicbrainzpy",
        "musicbrainzpy",
        "https://github.com/zas/musicbrainzpy",
        "GPL-3.0-or-later",
    ),
    ("bandcampsync", "bandcampsync", "https://github.com/meeb/bandcampsync", "BSD-3-Clause"),
    ("HTTPX", "httpx", "https://www.python-httpx.org", "BSD-3-Clause"),
    ("tomlkit", "tomlkit", "https://github.com/python-poetry/tomlkit", "MIT"),
]


def _app_version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("harmonist")
    except PackageNotFoundError:
        return "dev"


def _git_sha() -> str:
    """The build's git commit — so a startup log line answers 'which build is
    this?' and prevents testing a stale deploy. Baked at Docker build time via
    HARMONIST_GIT_SHA; falls back to `git rev-parse` for a dev checkout (marking a
    dirty tree); else 'unknown'."""
    import subprocess

    if sha := os.environ.get("HARMONIST_GIT_SHA", "").strip():
        return sha[:12]
    root = Path(__file__).resolve().parent
    try:
        r = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if r.returncode != 0 or not r.stdout.strip():
            return "unknown"
        sha = r.stdout.strip()
        dirty = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        return f"{sha}-dirty" if dirty.returncode == 0 and dirty.stdout.strip() else sha
    except Exception:
        return "unknown"


def _credits() -> list[dict[str, str]]:
    from importlib.metadata import PackageNotFoundError, version

    out: list[dict[str, str]] = []
    for name, dist, url, lic in _CREDITS:
        ver = ""
        if dist:
            try:
                ver = version(dist)
            except PackageNotFoundError:
                ver = ""
        out.append({"name": name, "version": ver, "url": url, "license": lic})
    return out


def _templates(request: Request) -> Jinja2Templates:
    """Typed accessor for the app's Jinja2Templates. `app.state` is dynamically
    typed (Any), so going through here keeps route return types as Response."""
    templates: Jinja2Templates = request.app.state.templates
    return templates


def _file_response(
    fn: Callable[..., Response], *, local: bool = False
) -> Callable[..., Coroutine[Any, Any, Response]]:
    """Await a bounded file/render adapter after native request dependencies.

    These adapters read files and render templates; provider and database reads
    belong in awaited dependencies, before a file worker is occupied. Local
    diagnostics use separate capacity so a slow library does not hide status.
    """
    parameters = signature(fn)

    @wraps(fn)
    async def response(*args: Any, **kwargs: Any) -> Response:
        request: Request = parameters.bind(*args, **kwargs).arguments["request"]
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        io = jobs.local_io if local else jobs.io
        return await io.run(partial(fn, *args, **kwargs))

    return response


def _maintenance_action(
    fn: Callable[..., Coroutine[Any, Any, Response]],
    *,
    settings: bool = False,
) -> Callable[..., Coroutine[Any, Any, Response]]:
    """Own a maintenance decision through persistence and its visible outcome."""
    parameters = signature(fn)

    @wraps(fn)
    async def action(*args: Any, **kwargs: Any) -> Response:
        request: Request = parameters.bind(*args, **kwargs).arguments["request"]
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        accepted = False

        async def complete() -> Response:
            nonlocal accepted
            # Read live config/purchases only after the preceding decision
            # published its file changes and recorded its outcome.
            lock = request.app.state.settings_lock if settings else request.app.state.purchase_lock
            async with lock:
                # A running sync owns the purchases (#1260): bandcampsync
                # rewrites ignores.txt from the copy it read at its start, and
                # takes up approvals and links as it goes. A sync starts under
                # this lock, so a decision either lands first or sees it here.
                if not settings and request.app.state.sync_runner.is_running:
                    raise album_writes.Busy("a sync is running — decide once it finishes")
                accepted = True
                return await fn(*args, **kwargs)

        try:
            return await jobs.complete(complete)
        except (background.Stopped, album_writes.Busy) as error:
            if accepted:
                raise
            request.state.skip_rescan = True
            refused = _flash_response(
                "Not started",
                str(error) or "Harmonist is stopping",
                level=Level.WARNING,
                tasks_changed=False,
                record_activity=False,
            )
            # Purchase decisions swap their section with the answer; a refusal
            # changed nothing, so the section stays as it is.
            refused.headers["HX-Reswap"] = "none"
            return refused

    return action


def _completeness_oob(request: Request, album: Album) -> str:
    """The album page's completeness badge + its acceptance checkbox, rendered as
    an out-of-band swap (#227).

    The album passed in must be the album as it is AFTER whatever just changed —
    the badge states what the sidecar now says, and the caller holds the new one.
    Renders to nothing for an album that isn't INCOMPLETE, which is exactly right:
    there is no such blob on that page to replace.
    """
    template = _templates(request).env.get_template("partials/_completeness.html")
    return template.render(_ctx(request, album=album, oob=True))


def _update_ignore_oob(request: Request, album: Album, *, ignored: bool) -> str:
    """The album page's Ignore block, as an out-of-band swap (#271).

    The album passed in must carry the flag and the version as they are AFTER
    whatever just changed, since that is what the block reads. Renders to an
    empty wrapper when there is no update to act on, which is what clears the
    block after a re-tag has taken one.
    """
    template = _templates(request).env.get_template("partials/_update_ignore.html")
    # `oob` everywhere now (#443). It used to be set here and NOT where the
    # update section included this block, because an OOB element nested inside
    # an OOB swap is processed twice (#366) — but the block is no longer nested
    # in anything: it is the foot of the findings section, and a sibling of the
    # findings themselves, so every renderer sets the flag.
    return template.render(_ctx(request, album=album, update_ignored=ignored, oob=True))


async def _update_check_times(request: Request) -> dict[str, datetime] | None:
    """Read before rendering Settings or accepting a Settings save.

    The handlers dispatch their filesystem work separately. This status query
    awaits the application's connection without occupying a file worker.
    """
    try:
        return await mb_cache.fetch_times_async(request.app.state.scan_runner.jobs.store)
    except activity_store.StoreUnavailableError:
        # Logged by the store. Keep the page usable and the status poll alive.
        return None


def _update_check_ctx(request: Request, times: Mapping[str, datetime] | None) -> dict[str, Any]:
    """What the background check's status line reads (#623): the pass's counts
    and schedule, and why a batch would not start now. No I/O."""
    state = request.app.state
    return {
        "update_status": (
            gardener.status(state.scan_runner.albums(), times=times) if times is not None else None
        ),
        "update_wait": _update_check_waiting(
            request.app, state.sync_runner, state.reconcile_runner, state.scan_runner
        ),
    }


def _retag_short_oob(
    request: Request,
    album: Album,
    *,
    files: int,
    tracks: int,
    overwrite_art: bool,
    include_artwork: bool,
    art_plan: str,
    artwork_scope: str,
    use: str,
) -> str:
    """The album page's alert slot, stating that MusicBrainz now lists more tracks
    than the album has files, and offering the re-tag that accepts that (#252).

    Rendered out of band because the page had no way to know: the counts only
    disagree once the re-tag has fetched the release, and the album's own state
    says what MusicBrainz said at *tagging* time (#195), not what it says now.

    EVERY decision the refused press carried has to ride back out with the
    offer, because the offer is a fresh POST and the endpoint's defaults are not
    the user's choices. `include_artwork` defaults to True there — correct for
    every caller that never had a checkbox, and wrong for exactly this one
    (#482): a user who unticked artwork, hit the guard, and accepted the offer
    would have had their exclusion silently reversed by the second press.

    The rest of the artwork request rides back for the same reason (#488). The
    checkbox was the only half carried, so accepting the offer re-tagged against
    no reviewed plan, at the default scope, with any chosen image forgotten —
    the second press writing a different action from the one that was refused.
    """
    template = _templates(request).env.get_template("partials/_retag_short.html")
    return template.render(
        _ctx(
            request,
            album=album,
            files=files,
            tracks=tracks,
            overwrite_art=overwrite_art,
            include_artwork=include_artwork,
            art_plan=art_plan,
            artwork_scope=artwork_scope,
            use=use,
        )
    )


def _library_limit(request: Request, limit: int | None) -> int:
    """The page size for this render: the URL's `?limit=` when it names one, else
    the size the reader last chose, else the default (#144).

    The cookie is untrusted input like any other header, and it outlives the code
    that wrote it — a value from an older build, or one hand-edited — so it is
    parsed defensively and anything unreadable falls through to the default. A
    bad cookie must degrade to a normal-looking Library, never to a 500.
    """
    if limit is not None:
        return max(1, min(limit, _LIBRARY_LIMIT_MAX))
    remembered = request.cookies.get(_LIBRARY_LIMIT_COOKIE)
    if remembered:
        try:
            return max(1, min(int(remembered), _LIBRARY_LIMIT_MAX))
        except ValueError:
            pass
    return _LIBRARY_PAGE_SIZE


def _remember_library_limit(response: Response, limit: int | None) -> None:
    """Persist a page size the URL explicitly named, so the reader's choice
    survives the next visit.

    Only an explicit `?limit=` is remembered. Writing the cookie on every render
    would echo the default back at readers who never chose it, and would then keep
    re-asserting it — a preference nobody set, that nothing but clearing cookies
    could shift.
    """
    if limit is None:
        return
    response.set_cookie(
        _LIBRARY_LIMIT_COOKIE,
        str(max(1, min(limit, _LIBRARY_LIMIT_MAX))),
        max_age=_LIBRARY_LIMIT_COOKIE_MAX_AGE,
        httponly=True,  # read server-side only; no script needs it
        samesite="lax",
        # Deliberately NOT `secure`: Harmonist is commonly reached over plain HTTP
        # on a LAN (http://nas.local:8080). A Secure cookie there is silently never
        # stored, so the preference would appear to save and never stick.
    )


def _encode_library_filter(slugs: set[str], single: bool, order: str) -> str | None:
    """Keep coverage options with their filter across searches, paging and album links."""
    parts = [slug for slug in _LIBRARY_FILTER_LABELS if slug in slugs]
    if any(f in slugs for f in _COVERAGE_FILTERS):
        if single:
            parts.append(_SINGLE_GAP)
        if order:
            parts.append(order)
    return ",".join(parts) or None


def _library_filter(
    value: str | None, *, available: Container[str] = _LIBRARY_FILTER_LABELS
) -> str | None:
    """Canonical comma-separated selection; old single-slug links still work.

    Only known slugs may reach URLs or templates. Repeated single-choice facets
    use the last supplied choice; duplicates and unknown slugs are discarded.
    """
    tokens = (value or "").split(",")
    choices = {_library_facet(slug): slug for slug in tokens if slug in available}
    order = next((s for s in reversed(tokens) if s and s in _COVERAGE_ORDER), "")
    return _encode_library_filter(set(choices.values()), _SINGLE_GAP in tokens, order)


def _library_search(value: str | None) -> str | None:
    """The search query for this render, or None for "not searching" (#180).

    `?filter=` could be checked against a known set; `q` is free text and cannot
    be, so it is normalised instead: stripped, length-clamped, and reduced to None
    when nothing is left. That last step matters more than it looks — it makes a
    blank box indistinguishable from no box at all, so `?q=` never appears in a URL
    promising a search that isn't happening, and every "is a search on?" test in
    the template is a plain truthiness check.
    """
    if value is None:
        return None
    # Clamp between two strips, so a cut landing mid-space doesn't leave a trailing
    # one to show up in the box and in every URL.
    return value.strip()[:_LIBRARY_QUERY_MAX].strip() or None


def _search_key(text: str) -> str:
    """`text` folded for searching: accents stripped, casefolded, anything that
    isn't a word character flattened to a space.

    So `Bjork` finds *Björk*, `dont` finds *Don't*, and `85 92` finds
    *…Works 85-92*. Deliberately its OWN function rather than `models.title_words`:
    those are the approximate-matching primitives that decide what gets LINKED to a
    MusicBrainz release, and they are safe only because their callers wrap them in a
    uniqueness guard. Sharing them here would create a path where loosening a search
    box loosens what Harmonist is willing to tag.
    """
    decomposed = unicodedata.normalize("NFKD", text)
    unaccented = "".join(c for c in decomposed if not unicodedata.combining(c))
    return re.sub(r"\W+", " ", unaccented).casefold()


def _search_matches(albums: list[Album], q: str) -> list[Album]:
    """`albums` narrowed to those whose artist or title matches `q` (#180).

    Every whitespace-separated term must appear somewhere in the folded
    "artist title" — so `aphex ambient` finds *Aphex Twin — Selected Ambient
    Works*, and word order doesn't matter. Substring, not prefix: `ambient` should
    find *Ambient* wherever it sits.

    Costs one fold per album per request and touches no disk and no network — the
    artist and title are already in the scanned `Album` (#140's constraint).
    """
    terms = _search_key(q).split()
    if not terms:
        # Folding left nothing word-like — and bands called `!!!` or `†††` are real,
        # so this is not a hypothetical. Matching everything (which `all([])` would
        # do) would silently ignore a query the reader can still see in the box, so
        # fall back to a raw case-insensitive substring test, which is exactly right
        # for a name made entirely of punctuation.
        needle = q.casefold()
        return [a for a in albums if needle in f"{a.artist} {a.title}".casefold()]
    return [a for a in albums if all(t in _search_key(f"{a.artist} {a.title}") for t in terms)]


def _library_index_url(page: int, limit: int, filter_: str | None, q: str | None = None) -> str:
    """The index URL naming one Library view. The template's `library_query` macro
    builds the same string for links it renders; this is for the two cases only the
    server can answer — where an `?anchor=` landed (#144), and what the search form
    just asked for (#180).

    `filter_` and `q` are omitted when empty so that the default view keeps the
    short URL. The slug is interpolated raw, which is safe *because* it came through
    `_library_filter`; `q` is free text, so it is percent-encoded — an unencoded `&`
    or `#` in a query would truncate this URL and silently drop the parameters after
    it.
    """
    url = f"/?tab=library&page={page}&limit={limit}"
    if filter_:
        url += f"&filter={filter_}"
    if q:
        url += f"&q={quote(q)}"
    return url


def _library_page_vars(
    albums: list[Album],
    page: int,
    limit: int,
    anchor: int | None = None,
    filter_: str | None = None,
    q: str | None = None,
    *,
    ignored: Mapping[str, activity_store.IgnoredUpdate],
    audio: _LibraryAudio = _LibraryAudio(),
    timing: Container[str] = (),
    disruptions: Container[str] | None = (),
) -> dict[str, Any]:
    """Everything `partials/library_page.html` needs to render one page of the
    Library grid (#139).

    Shared by `/library` and by the index, which renders the first page inline
    rather than fetching it: that keeps the grid's page a property of the
    server-rendered HTML, so a `?page=` link, a reload and a Back all produce the
    same thing, with no client-side state to fall out of step.
    """
    done = [a for a in albums if a.state in _TERMINAL_STATES]
    # Newest tagged first; albums missing tagged_at sink to the bottom. Ties go by
    # folder path, sorted first so the stable sort below keeps it: left to the scan,
    # they would follow the filesystem's directory order, which differs between
    # filesystems and would move an album between pages (#963).
    _floor = datetime.min.replace(tzinfo=UTC)
    done.sort(key=lambda a: a.path)
    done.sort(
        key=lambda a: a.sidecar.tagged_at if a.sidecar and a.sidecar.tagged_at else _floor,
        reverse=True,
    )
    # How many terminal albums exist, before any filter — the Library's own count,
    # and the number `data-total-done` reports. Captured here because `shown` below
    # is a DIFFERENT number once a filter is on, and the two must not be conflated:
    # the dataset says how big the library is, the pager says how much of it is on
    # screen (#174).
    total_done = len(done)
    # Search narrows BEFORE the filter, and the filter counts below are taken after
    # it, so every chip reports what it would yield *within this search* (#180).
    # The other order would have "No artwork · 40" sitting above a searched grid and
    # deliver 2 when clicked — a count that describes a population the reader can't
    # see is worse than no count.
    if q:
        done = _search_matches(done, q)
    # After search, before any filters.
    total_matched = len(done)
    library_filters = _library_filters(ignored, audio, disruptions)
    # A bookmark may outlive the personal key. Drop only unavailable choices.
    filter_ = _library_filter(filter_, available=library_filters)
    tokens = set(filter_.split(",")) if filter_ else set()
    selected = tokens.intersection(library_filters)
    single = _SINGLE_GAP in tokens
    order = next((s for s in _COVERAGE_ORDER if s in tokens), "")
    # Evaluate each predicate once per album, then intersect sets for the counts.
    # In particular, contribution assessment must not repeat for every option.
    matches = {
        slug: {i for i, album in enumerate(done) if pred(album)}
        for slug, (_, pred) in library_filters.items()
    }
    # Tiles reuse the filter's decision, including the same clock reading at
    # the seven-day boundary. No separate age rule lives in the template.
    new_album_ids = {done[i].id for i in matches["new"]}
    lyrics_updates = {
        done[i].id: lyric_coverage.Significance.CLEANUP
        for i in matches[lyric_coverage.Finding.CLEANUP]
    }
    artwork_operations = {
        done[i].id: operation
        for slug, operation in (
            ("artwork-addition", artwork.Operation.ADDITION),
            ("artwork-replacement", artwork.Operation.REPLACEMENT),
        )
        for i in matches[slug]
    }

    findings = audio.acoustid_findings or {}
    # One gap on the whole album, even when looking at just one kind.
    one_gap = {
        i
        for i in matches.get(acoustid.Finding.COVERAGE, ())
        if findings[done[i].id][acoustid.Finding.COVERAGE] == 1
    }

    def matching(slugs: set[str], *, only_one: bool = single) -> set[int]:
        result = set(range(len(done))).intersection(*(matches[slug] for slug in slugs))
        if only_one and any(f in slugs for f in _COVERAGE_FILTERS):
            result.intersection_update(one_gap)
        return result

    def encode(slugs: set[str]) -> str | None:
        return _encode_library_filter(slugs, single, order)

    def without(facet: str) -> set[str]:
        return {slug for slug in selected if _library_facet(slug) != facet}

    filters = []
    for slug, (label, _) in library_filters.items():
        rest = without(_library_facet(slug))
        active = slug in selected
        filters.append(
            {
                "slug": slug,
                "label": label,
                "active": active,
                "count": len(matching(rest | {slug})),
                # Single-choice menu selections stay selected. Standalone controls
                # toggle off; the category's unrestricted choice clears a menu.
                "next_filter": encode(
                    rest if active and _library_facet(slug) == slug else rest | {slug}
                ),
            }
        )
    clear_facets = {
        facet: encode(without(facet))
        for facet in (
            "origin",
            "codec",
            "updates",
            "artwork",
            "lyrics",
            "artwork_updates",
            "gaps",
            "acoustid",
        )
    }
    shown = matching(selected)
    coverage = next((f for f in _COVERAGE_FILTERS if f in selected), None)
    coverage_controls = None
    affected = {}
    if coverage:
        affected = {done[i].id: findings[done[i].id][coverage] for i in shown}
        coverage_controls = {
            "total": sum(affected.values()),
            "single": {
                "slug": _SINGLE_GAP,
                "label": "Just one gap",
                "active": single,
                "count": len(matching(selected, only_one=True)),
                "next_filter": _encode_library_filter(selected, not single, order),
            },
            "orders": [
                (label, _encode_library_filter(selected, single, slug), order == slug)
                for slug, label in _COVERAGE_ORDER.items()
            ],
        }
    done = [album for i, album in enumerate(done) if i in shown]
    if coverage:
        if order == "acoustid-artist":
            done.sort(key=lambda a: (_search_key(a.artist), _search_key(a.title)))
        else:
            done.sort(key=lambda a: affected[a.id], reverse=order != "acoustid-fewest")
    limit = max(1, min(limit, _LIBRARY_LIMIT_MAX))  # clamp; defensive
    total_pages = max(1, -(-len(done) // limit))  # ceil; always at least one page
    # `anchor` is the 1-based position of the first album on screen at the moment
    # the reader changed the page size (#144), and it wins over `page`. Carrying
    # the page NUMBER across a size change teleports them — "page 3" is rows 41–60
    # at 20 per page and rows 81–120 at 40 — whereas resolving the anchor against
    # the new size leaves the album they were looking at on screen. Like `page`,
    # it's a hint and not identity: clamped, never trusted to be in range.
    if anchor is not None:
        page = (max(1, anchor) - 1) // limit + 1
    # Clamp rather than serve an empty grid. A page number outlives the albums that
    # filled it — bookmarked, restored by Back, or just held while a sync removed a
    # few — and a saved link resolving to a blank screen reads as "my library is
    # gone".
    page = max(1, min(page, total_pages))
    start = (page - 1) * limit
    rows = done[start : start + limit]
    return {
        "rows": rows,
        "coverage_controls": coverage_controls,
        "affected_files": affected,
        "new_album_ids": new_album_ids,
        "disruptions": disruptions or (),
        "lyrics_updates": lyrics_updates,
        "timing_updates": timing,
        "artwork_operations": artwork_operations,
        "page": page,
        "total_pages": total_pages,
        "prev_page": page - 1 if page > 1 else None,
        "next_page": page + 1 if page < total_pages else None,
        "limit": limit,
        # The sizes the control offers. An off-menu `limit` (hand-typed, or held
        # from an older build) is rendered as an extra option by the template
        # rather than being silently corrected, so the control always shows the
        # truth about what's on screen.
        "page_sizes": _LIBRARY_PAGE_SIZES,
        # The whole Library, unfiltered — the `data-total-done` attribute and the
        # "search all N" links both read this. A filtered grid must not let it
        # start reporting the rows it happens to be rendering (#140).
        "total_done": total_done,
        # How many albums the search left, before any filters. Equal to
        # `total_done` when nothing is being searched for (#180).
        "total_matched": total_matched,
        # How many albums the CURRENT view holds: the same number when nothing is
        # filtered, the matching subset when something is.
        "total_shown": len(done),
        # The canonical selection — None means unrestricted. Rides in every
        # pager URL, the size form and the tile links, so the whole view stays one
        # set of parameters (#174).
        "filter": filter_,
        # Its human label, for the sentence the search box uses to say what it is
        # searching over. Resolved here so the template doesn't have to hunt through
        # `filters` for the active one (#180).
        "filter_label": " + ".join(
            _LIBRARY_FILTER_LABELS[s] for s in library_filters if s in selected
        ),
        "clear_facets": clear_facets,
        "filters": [
            f
            for f in filters
            if f["slug"] not in _LIBRARY_UPDATE_LEVELS
            and f["slug"] not in _LIBRARY_ORIGINS
            and f["slug"] not in _LIBRARY_CODECS
            and f["slug"] != "decoding-errors"
            and f["slug"] not in _LIBRARY_ACOUSTID
            and f["slug"] not in _LIBRARY_LYRICS
            and f["slug"] not in _LIBRARY_ARTWORK_UPDATES
            # The artwork menu stands where No artwork would, and the gaps menu
            # where its roll-up would; their other options live only inside them.
            and (f["slug"] not in _LIBRARY_ARTWORK or f["slug"] == "no-artwork")
            and (f["slug"] not in _LIBRARY_GAPS or f["slug"] == "structural-gaps")
        ],
        "gap_filters": [f for f in filters if f["slug"] in _LIBRARY_GAPS],
        "origin_filters": [f for f in filters if f["slug"] in _LIBRARY_ORIGINS],
        "codec_filters": [f for f in filters if f["slug"] in _LIBRARY_CODECS],
        "audio_toggles": [f for f in filters if f["slug"] in ("mixed-format", "decoding-errors")],
        "decoding_errors_unavailable": audio.decoding_errors is None,
        "acoustid_filters": [f for f in filters if f["slug"] in _LIBRARY_ACOUSTID],
        "acoustid_unavailable": audio.acoustid_unavailable,
        "update_filters": [
            {**f, "significance": _LIBRARY_UPDATE_LEVELS[f["slug"]]}
            for f in filters
            if f["slug"] in _LIBRARY_UPDATE_LEVELS
        ],
        "update_filter_active": (any(_library_facet(slug) == "updates" for slug in selected)),
        "artwork_filters": [f for f in filters if f["slug"] in _LIBRARY_ARTWORK],
        "lyrics_filters": [f for f in filters if f["slug"] in _LIBRARY_LYRICS],
        "artwork_filter_active": any(_library_facet(slug) == "artwork" for slug in selected),
        "artwork_update_filters": [f for f in filters if f["slug"] in _LIBRARY_ARTWORK_UPDATES],
        "artwork_update_filter_active": any(
            _library_facet(slug) == "artwork_updates" for slug in selected
        ),
        # The search query, normalised — None means no search. Rides in every URL
        # this page builds, and is echoed back into the box (#180).
        "q": q,
        # 1-based inclusive range of this page within the whole list, for the
        # "31–60 of 412" readout — a bare page number says nothing about scale.
        "first_row": start + 1 if rows else 0,
        "last_row": start + len(rows),
    }


def _ctx(request: Request, **extra: Any) -> dict[str, Any]:
    cfg: config_mod.Config = request.app.state.cfg
    base: dict[str, Any] = {
        "request": request,
        "release_title": partial(_release_title, stored=partial(_page_release, request)),
        "suggested_row": partial(_suggested_row, stored=partial(_page_release, request)),
        # A page-local replacement choice travels with the shared review's
        # requests. It never changes the sidecar before confirmation.
        "replacement": request.query_params.get("replacement", ""),
        # So does a release the user chose to review (#933), and how they found it.
        "chosen": request.query_params.get("release", ""),
        # Both, as the query every step of that review carries (`review_url`).
        "review": urlencode(
            {
                k: v
                for k in ("replacement", "release", "found_by")
                if (v := request.query_params.get(k))
            }
        ),
        "cfg": cfg,
        "now": datetime.now(UTC),
        # Sync-popover state (header renders on every page): whether link-only
        # should default ON (unlinked albums or pending downloads exist → the
        # user is mid-adoption).
        "sync_link_only_default": (
            live_counts.to_status()["needs_sync"] > 0 or pending_downloads.count() > 0
        ),
        # Why the header's global actions are inert on this page, or None if they
        # aren't. Derived here rather than passed per-route so a new page can't
        # forget it, and server-side because it is about the page, not about what
        # is running: the poll JS's *busy*-state gating, on every page since #757,
        # leaves a button marked `data-globals-off` alone.
        "globals_off_reason": (
            "Finish in Settings first — a sync started here would read settings you're"
            " partway through changing."
            if request.url.path == "/settings"
            else None
        ),
    }
    base.update(extra)
    album = extra.get("album")
    if isinstance(album, Album):
        base["artwork_watching"] = artwork_watch.active(album.sidecar) is not None
    return base


# bandcampsync's collection checkpoint (Syncer.STATE_FILENAME) — lives in the
# music dir root. Hardcoded to avoid importing bandcampsync internals here.
_BANDCAMPSYNC_STATE_FILE = ".bandcampsync-state.json"


def _clear_bandcampsync_checkpoint(music_dir: Path, *, reason: str) -> bool:
    """Remove bandcampsync's collection-checkpoint file if present. Returns
    True if a file was removed. Never raises — best-effort.

    `reason` goes in the audit line. There are two callers now and they clear it
    for genuinely different reasons — unlinked albums whose purchase an
    incremental sync wouldn't re-page, and a re-download whose purchase is
    older still (#132) — so the reason can't be a constant here without the log
    confidently misattributing half of them."""
    state_file = music_dir / _BANDCAMPSYNC_STATE_FILE
    try:
        if state_file.is_file():
            audit.record("checkpoint.clear", path=state_file, reason=reason)
            state_file.unlink()
            return True
    except OSError as e:
        log.warning("could not remove bandcampsync checkpoint %s: %s", state_file, e)
    return False


def _force_full_sync_if_pending_links(cfg: config_mod.Config, scan_runner: ScanRunner) -> int:
    """Count albums waiting to link to a Bandcamp purchase (NEEDS_SYNC) at sync
    start, and if any, clear the collection checkpoint so the upcoming sync
    re-pages the WHOLE collection (their purchase is usually an old one an
    incremental sync wouldn't load). Returns that count.

    The caller uses ``>0`` to run the sync **link-only** — adopt the existing
    library (link every match, surrender the rest) and download nothing — so we
    never re-download a copy of an album that's sitting on disk unlinked. A full
    link-only pass drains NEEDS_SYNC to 0; downloads resume on the next sync.
    Self-limiting and self-correcting.

    Uses the scanner's existing snapshot (no fresh walk) when available.
    Best-effort: never raises into the sync runner (returns 0 on error).
    """
    try:
        albums = (
            scan_runner.albums() if scan_runner.is_engaged() else scanner.scan(cfg.paths.music_dir)
        )
        pending = sum(1 for a in albums if a.state == AlbumState.NEEDS_SYNC)
        if pending and _clear_bandcampsync_checkpoint(
            cfg.paths.music_dir, reason="pending Needs-Sync links"
        ):
            log.info(
                "Forcing a full Bandcamp sync: %d album(s) await a purchase link",
                pending,
            )
        return pending
    except Exception:
        log.exception("force-full-sync check failed")
        return 0


# Mis-tag detection does ~1 MB browse per still-unlinked album, so it's bounded
# by Set A (the "unmatched after sync" albums) — NOT by the collection. If even
# Set A is this large after a sync, something's off; bail rather than storm MB.
_MISTAG_DETECTION_MAX_ALBUMS = 200


class _UnmatchedSource(Protocol):
    """Structural type for mis-tag detection's only dependency on the syncer:
    the list of owned purchases that linked to no album. A real
    `HarmonistSyncer` satisfies it, as does any test double."""

    def unmatched_purchases(self) -> list[tuple[int, str, str]]: ...


def _release_group_id(release: Release) -> str | None:
    g = release.get("release-group") or {}
    rg = g.get("id")
    return str(rg) if rg else None


def _release_name_parts(release: Release) -> tuple[str, str]:
    """Split an MB release into ('Artist / Title', 'disambiguation') so the UI
    can render the disambiguation visually distinct from the title (as MB does).
    The disambiguation is "" when the release has none."""
    artist = (release.get("artist-credit-phrase") or "").strip()
    if not artist:
        parts = []
        for ac in release.get("artist-credit") or []:
            # Bare strings are the join phrases — see `_artist_phrase` in tagger.py.
            if isinstance(ac, str):
                parts.append(ac)
            elif isinstance(ac, dict):
                parts.append(ac.get("name") or ac.get("artist", {}).get("name", ""))
        artist = "".join(parts).strip()
    title = (release.get("title") or "").strip()
    name = f"{artist} / {title}" if artist else title
    return name, (release.get("disambiguation") or "").strip()


#: How each way of finding a release reads in an album's History (#639).
_FOUND_BY = {
    FoundBy.STORE_URL: "found by store URL",
    FoundBy.BARCODE: "found by barcode",
    FoundBy.DISC_ID: "found by disc ID",
    FoundBy.NAME_SEARCH: "chosen from a name search",
    FoundBy.RELEASE_GROUP: "chosen from its release group",
    FoundBy.MBID: "entered by MBID",
    FoundBy.UNDO: "restored by an undo",
}


def _suggested_row(
    candidate: MatchCandidate, *, stored: Callable[[str], Release | None] | None = None
) -> dict[str, Any]:
    """A waiting suggestion as a release row, the shape a search result has (#933).

    Read from the store like `_release_title`, so a card costs no MusicBrainz
    request. With nothing stored the row still names and links the release,
    and its facts wait for the review that reads it.
    """
    release = (stored or mb_cache.stored_release)(candidate.mb_release_id)
    if release is not None:
        return mb_lookup.release_summary(release)
    return {
        "id": candidate.mb_release_id,
        "title": candidate.mistag_owned_label or "MusicBrainz release",
        "disambiguation": candidate.mistag_owned_disambig or "",
        "track_count": candidate.track_count or None,
    }


def _waiting_rows(album: Album) -> dict[str, Any]:
    """What a release list needs to show the suggestion stored on `album` (#933).

    A row for that release is that suggestion: marked, and reviewed as stored.
    A surrender's candidate is the album's own release, not a suggestion."""
    candidate = album.sidecar.mb_match_candidate if album.sidecar else None
    if candidate is None or candidate.unmatched_purchase:
        return {"waiting": None, "restored": False}
    return {
        "waiting": candidate.mb_release_id,
        "restored": candidate.found_by == FoundBy.UNDO,
    }


def _release_title(
    mbid: str | None, *, stored: artists.StoredRelease | None = None
) -> tuple[str, str] | None:
    """A release's (title, disambiguation) as MusicBrainz last gave it, or None
    when nothing is stored (#635).

    What tells one release from its siblings, which share a title: the
    disambiguation is "24bits" against nothing at all. The artist is left out,
    because everywhere this is shown already names the album's artist. Read
    from the store and never the network, so naming a release costs no
    MusicBrainz request; a caller with None shows what it showed before.
    """
    release = (stored or mb_cache.stored_release)(mbid) if mbid else None
    title = (release.get("title") or "").strip() if release else ""
    if not release or not title:
        return None
    return title, (release.get("disambiguation") or "").strip()


def _matched_detail(
    mbid: str, how: str | None, *, stored: artists.StoredRelease | None = None
) -> str:
    """The release a match landed on, and how it was found: "Far & Off
    (24bits), found by store URL" (#639).

    The tagging has just fetched the release, so it is stored. The id stands in
    on the unlikely path where it isn't, rather than leaving the record unable
    to say which release it was. `how` is None when nothing is known, and then
    the record says nothing about it.
    """
    named = _release_title(mbid, stored=stored)
    if named is None:
        name = mbid
    else:
        title, disambiguation = named
        name = f"{title} ({disambiguation})" if disambiguation else title
    return f"{name}, {how}" if how else name


#: The "wrong match" pencil's History entry. One constant for the writer and
#: the reader, because the album page finds the row to put its Undo on by it.
_MATCH_CLEARED = "MB match cleared"


def _cleared_release(album: Album) -> str | None:
    """The release an Undo of the "wrong match" pencil would put back, or None
    when there is nothing it could (#639).

    The files are the evidence, and nothing is stored for this: the pencil
    leaves the tags alone, so they still name the release it cleared. Offered
    only while that is plainly so — the album has no release, and every one of
    its files names the same one. A file without an id, or two ids, means the
    tags have been changed since, and there is no longer one release to go
    back to.
    """
    sc = album.sidecar
    if sc is None or sc.mb_release_id:
        return None
    ids = {formats.read_scan_fields(path).album_id for path in album_files.for_paths(album.folders)}
    if len(ids) != 1:
        return None
    return ids.pop() or None


def _demote_to_needs_mbid(
    album_path: Path, sc: Sidecar, *, candidate: MatchCandidate | None
) -> None:
    """Drop a mis-tagged album back to NEEDS_MBID so the user can re-match it:
    clear the wrong MBID but KEEP the store_url, and pre-load the correct
    release as `mb_match_candidate` — the NEEDS_MBID card then shows the
    side-by-side and a one-click Confirm."""
    # `replace`, not a fresh `Sidecar(...)` (#263). The surrenders are claims
    # about the SOURCE — no purchase exists, no more tracks exist — so a demote
    # over the release identity leaves them as true as it found them. Stale
    # `video_media` rides along harmlessly: nothing reads it while the album has
    # no MBID, and `retag.tag_with_release` recomputes it from the release it uses.
    sidecar_mod.write(
        album_path,
        # Acceptance was of the release being taken away (#618).
        replace(
            sc,
            mb_release_id=None,
            mb_match_candidate=candidate,
            tagged_at=None,
            accepted_release_id=None,
        ),
    )
    # Surrender / mis-tag demote: the album was an unlinked NEEDS_SYNC, now back
    # to NEEDS_MBID. Keep the live counts moving between scans.
    live_counts.move(AlbumState.NEEDS_SYNC, AlbumState.NEEDS_MBID)


def _link_album_to_purchase(album_path: Path, sc: Sidecar, *, item_id: int, store_url: str) -> None:
    """Fill in the Bandcamp item_id on an already-tagged album's sidecar (Needs
    Sync → Library), adopting the matched purchase URL as the store_url."""
    # `replace`, not a fresh `Sidecar(...)` (#263).
    sidecar_mod.write(
        album_path,
        replace(
            sc,
            store_url=store_url,
            bandcamp=BandcampInfo(
                item_id=item_id,
                band_id=sc.bandcamp.band_id if sc.bandcamp else None,
                is_private=sc.bandcamp.is_private if sc.bandcamp else False,
            ),
            # Cleared deliberately — see `_link_pending_to_album`. A linked
            # purchase falsifies "there is no purchase to link, ever".
            purchase_unavailable=False,
        ),
    )
    # NEEDS_SYNC → Library (COMPLETE proxy; the scan reset splits the library
    # total into COMPLETE/INCOMPLETE exactly).
    live_counts.move(AlbumState.NEEDS_SYNC, AlbumState.COMPLETE)


async def _link_unmatched_by_release_urls(
    cfg: config_mod.Config,
    syncer: _UnmatchedSource,
    jobs: background.Jobs,
    *,
    fetch_urls: Callable[[str], Coroutine[Any, Any, list[str]]] | None = None,
    albums: list[Album] | None = None,
    progress: Callable[[str], None] | None = None,
) -> None:
    """Link an unmatched NEEDS_SYNC album to an unmatched purchase when the
    purchase's slug is ANY of the album's MB release's Bandcamp URLs — not just
    the single store_url it was tagged with.

    A release often exposes several Bandcamp URLs (e.g. ``/album/x`` and
    ``/album/x-2``, or an artist page plus a label page). The purchase frequently
    uses a different slug than the one the album was tagged with, so the plain
    slug match misses it and the album would needlessly surrender to NEEDS_MBID.
    Runs BEFORE mis-tag detection/surrender. Cost is one MB url-rels call per
    unmatched album — bounded by the (small) failed set. Best-effort; never
    raises into the sync runner."""
    try:
        owned: dict[str, tuple[int, str]] = {}  # slug -> (item_id, url)
        for item_id, url, _label in await jobs.io.run(syncer.unmatched_purchases):
            if slug := album_slug(url):
                owned.setdefault(slug, (item_id, url))
        scanned = (
            albums
            if albums is not None
            else await jobs.io.run(partial(scanner.scan, cfg.paths.music_dir))
        )
        unmatched = [
            a
            for a in scanned
            if a.state == AlbumState.NEEDS_SYNC and a.sidecar and a.sidecar.mb_release_id
        ]
    except Exception as error:
        await activity.log_async(
            jobs.store.events,
            partial(log.error, "relink-by-release-urls: setup failed", exc_info=error),
        )
        return
    if not unmatched or not owned:
        return
    if len(unmatched) > _MISTAG_DETECTION_MAX_ALBUMS:
        return  # the mis-tag step reports the over-cap warning; don't double-report

    for i, a in enumerate(background.items(unmatched), 1):
        if progress:
            progress(f"checking matches on MusicBrainz (~1/sec)… linking {i}/{len(unmatched)}")
        assert a.sidecar is not None  # guaranteed by the comprehension filter
        assert a.sidecar.mb_release_id is not None
        try:
            urls = await jobs.read(
                partial(fetch_urls, a.sidecar.mb_release_id)
                if fetch_urls
                else partial(mb_cache.fetch_release_urls_async, a.sidecar.mb_release_id, jobs.store)
            )
        except mb_lookup.MBError:
            continue
        release_slugs = {s for u in urls if (s := album_slug(u))}
        matches = {s: owned[s] for s in release_slugs if s in owned}
        if len(matches) != 1:
            continue  # 0 = no owned purchase for this release; ≥2 = ambiguous
        item_id, purchase_url = next(iter(matches.values()))
        try:
            reservation = await jobs.writes.reserve_async(a.folders, jobs.io)
        except album_writes.Busy:
            continue

        def write(a: Album = a, item_id: int = item_id, purchase_url: str = purchase_url) -> bool:
            if sidecar_mod.read(a.path) != a.sidecar:
                return False
            assert a.sidecar is not None
            _link_album_to_purchase(a.path, a.sidecar, item_id=item_id, store_url=purchase_url)
            return True

        async def complete(
            a: Album = a, item_id: int = item_id, write: Callable[[], bool] = write
        ) -> bool:
            with activity_store.action():
                if not await jobs.write_io.run(write):
                    return False
                await activity.record_async(
                    jobs.store.events,
                    f"{a.artist} — {a.title}: Needs Linking → Library "
                    f"(linked to Bandcamp purchase {item_id} via the release's MB URL)",
                )
                return True

        if await reservation.run_complete_async(complete, jobs.write_io):
            owned = {s: v for s, v in owned.items() if v[0] != item_id}


async def _detect_mistags_after_sync(
    cfg: config_mod.Config,
    syncer: _UnmatchedSource,
    jobs: background.Jobs,
    *,
    browse_rg: Callable[[str], Coroutine[Any, Any, list[tuple[str, list[str]]]]] | None = None,
    fetch_release: Callable[[str], Coroutine[Any, Any, Release]] | None = None,
    albums: list[Album] | None = None,
    progress: Callable[[str], None] | None = None,
) -> None:
    """Spot mis-tags driven by the "unmatched after sync" albums.

    For each on-disk NEEDS_SYNC album (tagged, but no purchase linked), look up
    the *other editions in its MusicBrainz release group* and check whether the
    user OWNS one of them (a Bandcamp purchase that linked to no album). If an
    owned sibling edition differs from the tag, the album is the same record,
    mis-tagged (e.g. 24-bit files tagged as the standard release while you own
    the 24-bit on Bandcamp) — demote it to NEEDS_MBID with that edition
    suggested.

    Cost is bounded by the unmatched-album set (one browse per album), NOT by
    the collection: the owned purchases are just an in-memory slug set we test
    membership against. Best-effort; never raises into the sync runner.
    """
    try:
        # Owned-but-unlinked purchases → a slug set (no MB calls). album_slug is
        # subdomain-agnostic, so a label vs artist page for the same edition
        # still matches.
        owned: dict[str, tuple[int, str, str]] = {}  # slug -> (item_id, url, label)
        for item_id, url, label in await jobs.io.run(syncer.unmatched_purchases):
            slug = album_slug(url)
            if slug:
                owned.setdefault(slug, (item_id, url, label))

        scanned = (
            albums
            if albums is not None
            else await jobs.io.run(partial(scanner.scan, cfg.paths.music_dir))
        )
        albums = [
            a
            for a in scanned
            if a.state == AlbumState.NEEDS_SYNC and a.sidecar and a.sidecar.mb_release_id
        ]
    except Exception as error:
        await activity.log_async(
            jobs.store.events, partial(log.error, "mis-tag detection: setup failed", exc_info=error)
        )
        return
    if not albums or not owned:
        return
    if len(albums) > _MISTAG_DETECTION_MAX_ALBUMS:
        await activity.record_async(
            jobs.store.events,
            f"Mis-tag detection skipped: {len(albums)} unmatched albums after sync exceeds "
            f"the cap of {_MISTAG_DETECTION_MAX_ALBUMS} — something looks wrong with this sync.",
            Level.WARNING,
        )
        return

    # Only act on release groups with exactly one unmatched album — otherwise we
    # can't tell which album an owned release pairs with. Keep each album's
    # currently-tagged (wrong) release so we can name it in the UI without a
    # second fetch.
    rg_albums: dict[str, list[tuple[Album, Release]]] = {}
    for i, a in enumerate(albums, 1):
        if progress:
            progress(f"checking matches on MusicBrainz (~1/sec)… mis-tags {i}/{len(albums)}")
        assert a.sidecar is not None  # guaranteed by the comprehension filter
        assert a.sidecar.mb_release_id is not None
        try:
            tagged_release = await jobs.read(
                partial(fetch_release, a.sidecar.mb_release_id)
                if fetch_release
                else partial(mb_cache.fetch_release_async, a.sidecar.mb_release_id, jobs.store)
            )
        except mb_lookup.MBError:
            continue
        rg = _release_group_id(tagged_release)
        if rg:
            rg_albums.setdefault(rg, []).append((a, tagged_release))

    for rg, albs in rg_albums.items():
        if len(albs) != 1:
            continue  # ambiguous: multiple unmatched albums in this group
        album, tagged_release = albs[0]
        assert album.sidecar is not None
        tagged = album.sidecar.mb_release_id
        try:
            siblings = await jobs.read(
                partial(browse_rg or mb_lookup.browse_release_group_releases_async, rg)
            )
        except mb_lookup.MBError:
            continue
        # Releases in this group the user OWNS (Bandcamp URL slug in `owned`),
        # other than the one it's currently tagged as.
        owned_siblings = {
            mbid: s
            for mbid, urls in siblings
            if mbid != tagged
            for u in urls
            if (s := album_slug(u)) in owned
        }
        if len(owned_siblings) != 1:
            continue  # 0 = not a mis-tag; ≥2 = you own several releases, ambiguous
        owned_mbid, owned_slug = next(iter(owned_siblings.items()))
        owned_item_id, url, label = owned[owned_slug]
        try:
            rel = await jobs.read(
                partial(fetch_release, owned_mbid)
                if fetch_release
                else partial(mb_cache.fetch_release_async, owned_mbid, jobs.store)
            )
        except mb_lookup.MBError:
            continue
        # One release in, so the ranking has nothing to be ambiguous between.
        ranking = await jobs.io.run(partial(match_releases, album.path, [rel]))
        candidate = None
        if ranking is not None:
            candidate = ranking.best
            # Mis-tag provenance as STRUCTURED fields, not a free-text note — so
            # the UI can name both releases (each linked to MB, disambiguation
            # rendered distinctly) and the purchase URL, separate from the
            # matcher's technical notes (file/track count).
            owned_name, owned_disambig = _release_name_parts(rel)
            tagged_name, tagged_disambig = _release_name_parts(tagged_release)
            candidate.mistag_owned_url = url
            candidate.mistag_owned_label = owned_name
            candidate.mistag_owned_disambig = owned_disambig
            candidate.mistag_tagged_mbid = tagged
            candidate.mistag_tagged_label = tagged_name
            candidate.mistag_tagged_disambig = tagged_disambig
            candidate.mistag_release_group_mbid = rg
            candidate.found_by = FoundBy.STORE_URL  # the purchase's URL, on its sibling
        try:
            reservation = await jobs.writes.reserve_async(album.folders, jobs.io)
        except album_writes.Busy:
            continue

        def write(
            album: Album = album,
            candidate: MatchCandidate | None = candidate,
            owned_item_id: int = owned_item_id,
        ) -> tuple[str | None, str] | None:
            if sidecar_mod.read(album.path) != album.sidecar:
                return None
            assert album.sidecar is not None
            _demote_to_needs_mbid(album.path, album.sidecar, candidate=candidate)
            pending_downloads.remove(owned_item_id)
            return _live_album_ref(album)

        async def complete(
            write: Callable[[], tuple[str | None, str] | None] = write,
            label: str = label,
            url: str = url,
            owned_mbid: str = owned_mbid,
        ) -> None:
            with activity_store.action():
                identity = await jobs.write_io.run(write)
                if identity is not None:
                    await activity.record_async(
                        jobs.store.events,
                        f"Possible mis-tag. You own “{label}” on Bandcamp ({url}) — the same "
                        f"release group but a different release than it's tagged as. Moved to "
                        f"Needs MBID with {owned_mbid} suggested; confirm to re-tag.",
                        Level.WARNING,
                        album_id=identity[0],
                        album_label=identity[1],
                    )

        await reservation.run_complete_async(complete, jobs.write_io)


async def _report_unmatched_after_sync(
    cfg: config_mod.Config,
    jobs: background.Jobs,
    *,
    full_sync: bool,
    albums: list[Album] | None = None,
) -> None:
    """After a sync, handle albums still lacking a Bandcamp link.

    An album reaches `NEEDS_SYNC` with `bandcamp.item_id` still unset when the
    sync's store_url + slug + title match couldn't tie it to a purchase.

    What we do depends on whether the WHOLE collection was paged:

    - **Full sync** (`full_sync=True`, no collection checkpoint applied): we've
      genuinely seen every purchase and still can't link it, so we stop nagging
      and hand control to the user — drop the album back to NEEDS_MBID, keeping
      its current release as a *read-only* suggestion (`unmatched_purchase`) plus
      a "couldn't find a purchase" note. From there they can seed the release on
      Harmony or fix the store URL.
    - **Partial sync** (checkpoint-limited): the purchase may simply not have
      been paged this run, so we must NOT demote — just warn, pointing at the
      manual fix. A later full sync resolves or surrenders it.

    Best-effort: never raises into the sync runner.
    """
    try:
        scanned = (
            albums
            if albums is not None
            else await jobs.io.run(partial(scanner.scan, cfg.paths.music_dir))
        )
    except Exception as error:
        await activity.log_async(
            jobs.store.events, partial(log.error, "post-sync unmatched scan failed", exc_info=error)
        )
        return
    unmatched = [a for a in scanned if a.state == AlbumState.NEEDS_SYNC]
    if not unmatched:
        log.info("Sync: all Bandcamp-sourced albums are linked")
        return

    if not full_sync:
        # Partial sync — only warn; the purchase may be below the checkpoint.
        log.info(
            "Sync: %d album(s) not linked to a Bandcamp purchase (partial sync — "
            "not demoting; a full sync will resolve or surrender them)",
            len(unmatched),
        )
        for a in unmatched:
            store_url = a.sidecar.store_url if a.sidecar else None
            await activity.record_async(
                jobs.store.events,
                f"Not linked to a Bandcamp purchase: {a.artist} — {a.title} "
                f"[{store_url or 'no store URL'}] (use 'Try a different URL' to link it)",
                Level.WARNING,
            )
        return

    # Albums already LINKED to a purchase, keyed by release — used to flag a
    # surrendered album that's tagged as the SAME release as a linked one (a
    # likely duplicate copy, OR a legitimate release split across directories —
    # we don't try to tell them apart here, just surface it).
    linked_by_release: dict[str, list[Album]] = {}
    for a in scanned:
        s = a.sidecar
        if s and s.mb_release_id and s.bandcamp and s.bandcamp.item_id is not None:
            linked_by_release.setdefault(s.mb_release_id, []).append(a)

    # Full sync: surrender — the whole collection was paged and these still have
    # no matching purchase. Drop each back to NEEDS_MBID for manual resolution.
    for a in background.items(unmatched):
        sc = a.sidecar
        if sc is None or not sc.mb_release_id:
            continue  # nothing to keep as a suggestion
        twins = linked_by_release.get(sc.mb_release_id, [])
        candidate = MatchCandidate(
            mb_release_id=sc.mb_release_id,
            confidence="exact",  # the files are already tagged with this release
            file_count=a.track_count,
            track_count=a.track_count,
            unmatched_purchase=True,
        )
        try:
            reservation = await jobs.writes.reserve_async(a.folders, jobs.io)
        except album_writes.Busy:
            continue

        def write(a: Album = a, sc: Sidecar = sc, candidate: MatchCandidate = candidate) -> bool:
            if sidecar_mod.read(a.path) != sc:
                return False
            _demote_to_needs_mbid(a.path, sc, candidate=candidate)
            return True

        async def complete(
            a: Album = a, twins: list[Album] = twins, write: Callable[[], bool] = write
        ) -> None:
            with activity_store.action():
                if not await jobs.write_io.run(write):
                    return
                await activity.record_async(
                    jobs.store.events,
                    f"No Bandcamp purchase matched {a.artist} — {a.title} — kept its tags, moved "
                    "to Needs MBID. Add its Bandcamp URL to the MusicBrainz release (or match it "
                    "manually) so it links instead of risking a duplicate download.",
                    Level.WARNING,
                )
                if twins:
                    await activity.record_async(
                        jobs.store.events,
                        f"Heads up: {a.artist} — {a.title} is tagged as the same MusicBrainz "
                        f"release as “{twins[0].title}” ({twins[0].path.name}), which already "
                        f"linked to a purchase — possibly a duplicate copy, or a release split "
                        f"across directories.",
                        Level.WARNING,
                    )

        await reservation.run_complete_async(complete, jobs.write_io)


def _artwork_plan(history: AlbumHistory, event_id: int) -> tuple[tag_history.ArtworkRevert, ...]:
    """What undoing the artwork change shown under `event_id` would do, per file.

    Rebuilt from this album's own stored records — never from client input —
    and grouped by exactly the function that produced the summary the user is
    looking at, so Undo cannot act on a different set of files from the one it
    described.
    """
    records = tag_history.group_records(history.events, history.detail).get(event_id)
    return tag_history.artwork_revert_plan(records) if records else ()


def _restorable_anchors(
    history: list[activity_store.StoredEvent],
    detail: dict[int, activity_store.TagChanges],
) -> set[int]:
    """Which history rows can actually have their artwork undone.

    Checked before rendering rather than on click: the store evicts oldest
    first, so an old enough change has no images left, and offering a button
    that would fail is worse than offering none. One `path_for` glob per
    distinct digest — cheap enough for a page render.

    TWO conditions, because an undo both puts images back and destroys what is
    there now. The images it puts back must still be kept — that is the
    per-digest check. And the store must be able to keep what the undo itself
    overwrites or removes (#470), which is a fact about the store rather than
    about this row.

    An ADDITION needs nothing put back, which is why it used to be treated as
    always undoable (#471) — but it is undone by REMOVING an image, and
    Harmonist keeps an image before destroying it. With the store switched off
    that undo was offered and then refused on press, availability and execution
    disagreeing about the same button (#493).

    Coarse on purpose: whether a particular image will fit is answered at write
    time, where it can be answered truthfully. This rules out only the case the
    page can already see.
    """
    out: set[int] = set()
    if not artwork_store.can_keep():
        return out
    for anchor, records in tag_history.group_records(history, detail).items():
        plan = tag_history.artwork_revert_plan(records)
        # A rename that kept its image puts nothing back but the name (#907).
        needed = {
            item.before for item in plan if item.before is not None and item.before != item.after
        }
        if plan and all(artwork_store.path_for(d) is not None for d in needed):
            out.add(anchor)
    return out


def _revert_plan(history: AlbumHistory, event_id: int) -> tuple[tag_history.FileRevert, ...]:
    """The per-file revert for the tagging shown under `event_id`.

    Rebuilt from this album's own stored records — never from client input —
    and grouped by exactly the function that produced the summary the user is
    looking at, so Undo cannot act on a different set of files from the one it
    described. Same contract as `_artwork_plan`.
    """
    records = tag_history.group_records(history.events, history.detail).get(event_id)
    return tag_history.revert_plan(records) if records else ()


def _unlink_after_revert(album: Album, outcome: tagger_mod.RevertOutcome) -> bool:
    """Make the sidecar follow the files after an undo moved `mb_album_id` (#158).

    A sidecar naming a release the files no longer carry derives as **TAGGING**
    (`scanner._derive_state`) — the transient spinner state, with no action on
    it and no way out. So when the undo changes the album's identity, the
    sidecar's release id goes with it and the album derives as NEEDS_MBID.

    **The release is kept as a suggestion**, not thrown away: the card then
    offers Confirm & Tag, which is the one-click way back, and a note says why
    the album is there. Without it the user would have to know an MBID by heart
    to undo their own undo.

    **Which release to suggest** is whatever the files now say, falling back to
    the one being unlinked when they say nothing. Undoing a re-match reverts the
    files to the *older* release, and that older release — not the one the
    sidecar happened to be holding — is what the user just asked to go back to.

    Confirming re-tags through the ordinary path, which rewrites the release's
    own totals into the files, so nothing here has to guess a track count it has
    no lookup for.

    The mutation itself is `sidecar.unlink`, shared with the "wrong match"
    pencil (#166) — the two differ only in the candidate they pass, which is
    exactly the part that should differ.

    Returns whether the sidecar was rewritten.
    """
    sc = album.sidecar
    if not outcome.release_id_reverted or sc is None:
        return False
    if not owned.values_differ(sc.mb_release_id, outcome.release_id_now):
        return False  # already agrees — nothing to do

    suggest = outcome.release_id_now or sc.mb_release_id
    files = len(album_files.audio_files(album.path))
    candidate = (
        MatchCandidate(
            mb_release_id=suggest,
            # It WAS the confirmed release — this is not a fresh guess, and
            # calling it approximate would invite the user to re-check a match
            # they made themselves.
            confidence="exact",
            file_count=files,
            # The count the FILES report (#195), so the card offers the same
            # Confirm it would have before. `track_comparisons` stays empty: it
            # would need an MB fetch, and an undo makes no network call.
            track_count=album.expected_track_count or files,
            proposed_at=datetime.now(UTC),
            notes=["Unlinked when you undid the tagging that linked this album"],
            found_by=FoundBy.UNDO,
        )
        if suggest
        else None
    )
    sidecar_mod.unlink(album.path, sc, candidate=candidate)
    return True


def _revert_detail(outcome: tagger_mod.RevertOutcome, *, unlinked: bool = False) -> str:
    """What the undo did, as one line under the flash heading.

    Counts what went back, but NAMES what didn't. The fields that were put back
    are the ones the user just read in the summary and expected to move; the
    ones left alone are the surprise, and a bare count of those would leave them
    guessing which. Usually there are none, sometimes one or two, and the case
    where a later re-tag moved everything is exactly the case worth spelling out.
    """
    parts: list[str] = []
    if outcome.files:
        fields = len(outcome.restored)
        parts.append(
            f"{fields} field{'s' if fields != 1 else ''} across "
            f"{outcome.files} file{'s' if outcome.files != 1 else ''}"
        )
    if outcome.stale:
        parts.append(f"{_named_fields(outcome.stale)} left alone (changed since)")
    if unlinked:
        # The one consequence that isn't a tag: the album has left the Library.
        # Saying where it went, and that the release is still on offer, is the
        # difference between an undo and an album that vanished.
        parts.append("now Needs MBID — its release is kept as a suggestion")
    return "; ".join(parts)


#: How many field names a message spells out before it starts counting. Naming
#: the outliers is the point, but a re-tag that moved everything would otherwise
#: put the whole owned set in the status bar.
_NAMED_FIELD_LIMIT = 4


def _named_fields(fields: tuple[str, ...]) -> str:
    """Field names for prose, capped so a long list stays a sentence."""
    named = [tag_history.label_for(f) for f in fields[:_NAMED_FIELD_LIMIT]]
    rest = len(fields) - len(named)
    return ", ".join(named) + (f" and {rest} more" if rest else "")


def _revertable_anchors(
    history: list[activity_store.StoredEvent],
    detail: dict[int, activity_store.TagChanges],
) -> set[int]:
    """Which history rows are worth offering an Undo on.

    Deliberately a WEAKER check than `_restorable_anchors` does for artwork,
    and the asymmetry is the point. Artwork availability is one `glob` per
    digest — cheap enough to answer before rendering, so no button is offered
    that would fail. Whether a tag revert would still apply can only be
    answered by reading every file's tags, which is a full pass over the album
    per tagging on the page, on the request path. Not worth it.

    So the button appears when the tagging changed something revertable at all,
    and a revert that finds every field already changed says so when clicked —
    "nothing left to put back" rather than a silent success.
    """
    out: set[int] = set()
    for anchor, records in tag_history.group_records(history, detail).items():
        if any(item.fields for item in tag_history.revert_plan(records)):
            out.add(anchor)
    return out


def _media_of(release: Release) -> list[compare.Medium]:
    """The release's discs, in position order — position, name, format.

    MusicBrainz names a medium where it has a name, and the names are often
    better than "Disc 2": Hybrid's two are *Wide Angle* and *Live Angle*. Most
    releases have none, in which case the tracklist heading falls back to the
    number (#216).
    """
    out: list[compare.Medium] = []
    for medium in release.get("medium-list") or []:
        try:
            position = int(medium.get("position", 0))
        except TypeError, ValueError:
            continue
        out.append(
            compare.Medium(
                position=position,
                title=(medium.get("title") or None),
                format=(medium.get("format") or None),
            )
        )
    return out


def _shape_mismatch(album: Album, release: Release) -> tuple[int, int] | None:
    """`(what the files say, what MusicBrainz says)` when they disagree about how
    many media the release has — else None.

    TISM's *The White Albun* is the case (#204): 16 files tagged `disc 1/1`,
    against a release MusicBrainz says is a DVD, a CD and another DVD. The album
    derives COMPLETE because by its own tags it IS complete, and nothing else
    ever notices — the disagreement is the only evidence, and it is discarded.

    That is not an incompleteness to count. It means the album is tagged against
    a release its own tags do not describe, which is closer to a mis-tag (#17):
    either the tags are stale, or the release is the wrong one. Both are the
    user's call, and both are fixed from this page — Re-tag rewrites the tags
    from the release, Wrong MusicBrainz match picks a different one.

    Checked here rather than at scan time because it needs the release, and the
    scan has no MusicBrainz by design. Same discoverability limit as #194: it
    surfaces when the album is opened, not before.
    """
    if album.disc_total is None:
        return None  # the files do not agree on a shape, so there is none to check
    media = len(release.get("medium-list") or [])
    return None if media in (0, album.disc_total) else (album.disc_total, media)


def _absent_media_summary(album: Album, release: Release) -> list[tuple[int, str, int]]:
    """The release's media that have no files on disk, as (position, format, tracks).

    Read off the release the page has just fetched for its comparison, so it
    costs nothing extra. The state derivation cannot do this — it runs at scan
    time with no MusicBrainz — which is exactly why an album missing only video
    discs needs `sidecar.video_media` recorded to come out COMPLETE (#206).
    Showing them is the other half: "complete" must not mean "we quietly stopped
    mentioning two whole discs".
    """
    if not album.absent_media:
        return []
    out: list[tuple[int, str, int]] = []
    for medium in release.get("medium-list") or []:
        try:
            position = int(medium.get("position", 0))
        except TypeError, ValueError:
            continue
        if position in album.absent_media:
            count = mb_tracks.track_total(medium)
            out.append((position, str(medium.get("format") or "Disc"), count))
    return out


def _album_folders(album: Album, music_dir: Path) -> list[tuple[str, int]]:
    """Every directory this album's files come from, as (relative path, count).

    An album can span several directories since #16, and the page's single Path
    row could then only ever name one of them. Listing them is how the user
    confirms Harmonist picked up ALL the files — the grouping is otherwise
    invisible, and the only alternative check is counting tracks and hoping
    (#198).

    Reads `album.folders`, which is the album's own answer since #197 — NOT
    `audio_files(album.path)`, which is directory-scoped and therefore sees only
    the primary folder. Getting that wrong made this feature silently report a
    single folder for exactly the albums it was built for.

    Returns [] for the ordinary one-folder album — the Path row above already
    names it, so there is nothing to add.

    Paths are relative to the LIBRARY ROOT rather than to the album, because
    since #197 an album's folders need not share a parent at all: `Hybrid/Wide
    Angle` and `Live Albums/Hybrid/Live Angle` is a supported layout, and a path
    relative to one of them would be nonsense.
    """
    if len(album.folders) <= 1:
        return []
    return [(_rel_to(d, music_dir), len(album_files.audio_files(d))) for d in sorted(album.folders)]


def _rel_to(path: Path, root: Path) -> str:
    """`path` relative to `root`, or its bare name when it is not underneath."""
    try:
        return str(path.relative_to(root))
    except ValueError:
        return path.name


def _embedded_cover(album_path: Path) -> tuple[bytes, str] | None:
    """Extract embedded cover art (bytes, mime) from the album's first audio
    file, or None. Used by /cover to serve art without writing it to disk."""
    try:
        files = album_files.audio_files(album_path)
    except OSError:
        return None
    if not files:
        return None
    return formats.read_cover(files[0])


#: The album's cover lives at its id, which outlives the image (#636): a re-tag
#: against the same release replaces the cover under the same URL. Without this
#: a browser applies heuristic freshness to the `Last-Modified` — a tenth of the
#: file's age, days for an old `cover.jpg` — and keeps showing the replaced
#: image without asking. So it asks every time, and `_not_modified` keeps the
#: answer to a 304 when nothing changed.
_REVALIDATE = {"Cache-Control": "no-cache"}


def _not_modified(
    request: Request, etag: str, *, cache: Mapping[str, str] = _REVALIDATE
) -> Response | None:
    """A 304 when the browser already holds the image `etag` names, else None."""
    held = {
        tag.strip().removeprefix("W/")
        for tag in request.headers.get("if-none-match", "").split(",")
    }
    if etag.removeprefix("W/") not in held:
        return None
    return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers={"ETag": etag, **cache})


#: A sha256, as the artwork image route requires it to be spelled. Anything else
#: never reaches a file read.
_DIGEST = re.compile(r"[0-9a-f]{64}")

#: Content-addressed images and archive uploads can be reused across views.
#: Owner authentication overrides this policy and requires revalidation.
_IMMUTABLE = {"Cache-Control": "public, max-age=31536000, immutable"}


def _widest(view: artwork.ArtworkView) -> int | None:
    """The same download threshold as the background assessment (#269).

    Compare against the folder cover, not a larger embedded image that could
    conceal an improvement to it. Missing art, stand-ins and a front the
    archive has replaced (#886) accept any size.
    """
    local = artwork_updates.LocalArtwork(
        tuple((Path(t.name), r.image) for r in view.rows for t in r.tracks),
        view.cover,
        bool(view.unreadable or view.cover_unreadable),
        # Without these, an album whose tracks a larger front could embiggen
        # (#872) downloaded nothing, so the page never proposed it.
        view.lossless,
        view.audio_bytes,
    )
    return artwork_updates.download_threshold(local, frozenset(view.borrowed) | view.superseded)


def _caa_check_due(
    mbid: str, view: artwork.ArtworkView, *, reads: caa_cache.Reads | None = None
) -> bool:
    """Whether a render of the Artwork section should send the archive check
    (#436): the stored answer is stale or short of a picture, or a listing
    since has named a front it says isn't there (#974). One rule for every
    response that draws the section."""
    return caa_listings.front_listed_since_answer(mbid, reads=reads) or caa_cache.due(
        mbid, keep_if_wider_than=_widest(view), reads=reads
    )


def _release_of(album: Album) -> str | None:
    return album.sidecar.mb_release_id if album.sidecar else None


def _album_revision(album: Album) -> str | None:
    """What an album page is drawn from, as a short token (#975): the scan
    signature of each of the album's folders, read now. Every audio file's
    mtime and size, the sidecar's mtime and the folder covers, so anything
    written into the album changes it.

    None when it can't be told: a folder that no longer holds an album, or
    one that couldn't be read. An open page takes None as no answer, never as
    a change, so a mount that blinked doesn't redraw it.
    """
    signatures = []
    for folder in album.folders:
        try:
            contents = scanner.read_dir(folder)
        except OSError:
            # Kept out of the feed, as the album refresh keeps it: an open
            # page asks this after every scan, and a flaky mount costs the
            # user nothing but a redraw that waits for the next one.
            log.warning(
                "could not read %s to see if it changed", folder, exc_info=True, extra=_LOG_ONLY
            )
            return None
        if contents is None:
            return None
        signatures.append(contents.signature)
    return hashlib.sha256(repr(signatures).encode()).hexdigest()[:16]


def _listed_candidate(
    mbid: str | None, image_id: str, *, reads: caa_cache.Reads | None = None
) -> cover_art.Candidate | None:
    """The image this release's listings name `image_id`, or None.

    The ONLY way an image id from a request reaches a fetch: what is fetched is
    the URL the archive's own listing gave for it, so a request can never point
    a server-side fetch anywhere else."""
    return next(
        (
            x.listing
            for x in caa_listings.listings(mbid, reads=reads)
            if x.listing.image_id == image_id
        ),
        None,
    )


async def _save_artwork_decision(
    request: Request, album: Album, save: Callable[[Album, caa_cache.Reads], bool]
) -> bool:
    """Admit only the file mutation, after async provider preparation.

    Another action may have changed the album while HTTP was pending. Re-read
    under the reservation, then finish audit and publication even if the page
    goes away. The checkbox itself reports success (#911).
    """
    jobs: background.Jobs = request.app.state.scan_runner.jobs

    async def complete() -> bool:
        fresh = await _refreshed_from_disk_async(
            request, await jobs.io.run(lambda: _find_album(request, album.id))
        )
        if fresh.sidecar != album.sidecar or fresh.folders != album.folders:
            raise HTTPException(
                409, "The album changed; reload before changing its artwork choices."
            )
        mbid = _release_of(fresh)
        reads = await _artwork_reads(request, mbid)
        changed = await jobs.write_io.run(lambda: save(fresh, reads))
        if mbid is not None:
            await artwork_updates.observe_async(mbid, jobs, completing=True)
        return changed

    try:
        reservation = await jobs.writes.reserve_async(album.folders, jobs.io, interactive=True)
    except album_writes.Busy as error:
        raise HTTPException(409, str(error)) from error
    return await reservation.run_complete_async(complete, jobs.write_io)


async def _list_another_release(
    mbid: str, archive: caa_async.Archive, *, browsed: bool
) -> str | None:
    """List the next release in the album's group that has images to offer
    (#659), and return its id — or None when there is no release left.

    Pressed for, never on page open: the user stepped past the last image the
    picker had. The group is browsed live the first time in a page's life
    (`browsed` false): that browse decides what is offered, so it is never the
    stored page another screen left behind, which may be missing a release
    added since (see `mb_cache.fetch_release_group_editions`). Later steps on
    the same page go on from that browse.

    One MusicBrainz request at most, and an archive request per release
    listed, up to `_LISTINGS_PER_STEP` when releases turn out to have nothing
    to show. `MBError` and `CoverArtError` propagate, and nothing is stored for
    a release whose listing failed.
    """
    reads = await archive.jobs.read(
        lambda: caa_cache.read_async([mbid], archive.jobs.store, siblings=True)
    )
    group = caa_listings.group_of(mbid, reads=reads)
    if group is None:
        return None
    if not browsed or (group, mb_cache._group_key()) not in reads.rows:
        await archive.jobs.read(
            partial(mb_cache.fetch_release_group_editions_async, group, archive.jobs.store)
        )
        reads = await archive.jobs.read(
            lambda: caa_cache.read_async([mbid], archive.jobs.store, siblings=True)
        )
    tried = 0
    for release in caa_listings.other_releases(mbid, group, reads=reads):
        release_id = str(release["id"])
        if caa_cache.stored_listing("release", release_id, fresh=True, reads=reads) is not None:
            continue
        tried += 1
        if await archive.listing("release", release_id):
            return release_id
        if tried >= _LISTINGS_PER_STEP:
            break
    return None


async def _artwork_reads(request: Request, mbid: str | None) -> caa_cache.Reads:
    jobs: background.Jobs = request.app.state.scan_runner.jobs
    return await jobs.read(
        lambda: caa_cache.read_async(
            [mbid] if mbid else [], jobs.store, siblings=True, measurements=True
        )
    )


#: How many releases one step lists before giving up on finding one with an
#: image: MusicBrainz's own "has artwork" can be stale, and a release can list
#: only images the picker never offers (#659).
_LISTINGS_PER_STEP = 3


def _another_release_possible(
    mbid: str | None, *, browsed: bool, reads: caa_cache.Reads | None = None
) -> bool:
    """Whether a step past the last image could find another release (#659).

    Before this page has browsed the group, any release in a group might have
    a sibling — and the stored browse is not consulted to say otherwise, since
    a page that left a new release out would hide it here for good. After,
    whether that browse has a release not yet listed."""
    if mbid is None or (group := caa_listings.group_of(mbid, reads=reads)) is None:
        return False
    if not browsed:
        return True
    return any(
        caa_cache.stored_listing("release", str(r["id"]), fresh=True, reads=reads) is None
        for r in caa_listings.other_releases(mbid, group, reads=reads)
    )


def _selected_row(view: artwork.ArtworkView, carriers: Sequence[str], fallback: int) -> int:
    """Which row the Artwork section's picker sits beside (#659): the first row
    standing for any of `carriers`, or `fallback` when none does — clamped, so
    an index from a page with more rows never selects nothing at all."""
    wanted = set(carriers)
    found = next((i for i, r in enumerate(view.rows) if wanted & set(r.carriers)), None)
    if found is not None:
        return found
    return fallback if 0 <= fallback < len(view.rows) else 0


def _folder_cover_policy(request: Request) -> artwork.FolderCoverPolicy:
    """The user's `[tagging] folder_cover` as it stands right now (#516).

    Read off `app.state.cfg` per request rather than closed over from
    `create_app`'s argument, because Settings replaces that object live: a
    closure would keep proposing (or refusing) folder covers by whatever the
    policy was when the process started, and the setting advertises itself as
    applying without a restart.
    """
    cfg: config_mod.Config = request.app.state.cfg
    return cfg.tagging.folder_cover


def _tagging(request: Request, album: Album) -> TaggingChoices:
    """The user's spelling settings as they stand right now (#544).

    Read per request off `app.state.cfg` for the reason the folder-cover policy
    above is: Settings replaces that object live, and the setting says it needs
    no restart.
    """
    cfg: config_mod.Config = request.app.state.cfg
    return library_titles.choices(cfg.tagging.choices(), excluding=album.folders)


def _remaining_stand_ins(sc: Sidecar, own: str) -> tuple[BorrowedArtwork, ...]:
    # A stand-in squished to fit is recorded as the copy (#888).
    originals = derived.originals()
    return tuple(
        b
        for b in sc.borrowed_artwork
        if not (b.release == sc.mb_release_id and originals.get(b.digest, b.digest) == own)
    )


async def _settle_own_front(
    album: Album,
    mbid: str,
    jobs: background.Jobs,
    caa: activity_store.CachedCoverArt | None,
    archive: formats.EmbeddedArt | None,
) -> bool:
    # Even a no-op reservation excludes Apply through inventory refresh (#1223).
    # The page's evidence can rule out a change. Recheck the archive and each
    # folder's sidecar under the reservation before actually clearing anything.
    sc = album.sidecar
    if background.stopping() or sc is None or not sc.borrowed_artwork:
        return False
    if caa is None or not caa.has_art or caa.from_release_group or archive is None:
        return False
    kept = await jobs.io.run(partial(_remaining_stand_ins, sc, archive.digest))
    if kept == sc.borrowed_artwork:
        return False
    try:
        reservation = await jobs.writes.reserve_async(album.folders, jobs.io, interactive=False)
    except album_writes.Busy:
        return False  # The current write will publish; a later check can settle it.

    async def complete() -> bool:
        with activity_store.action():
            known = await jobs.store.cached_cover_art(mbid)
            if known is None or not known.has_art or known.from_release_group:
                return False
            originals = await derived.originals_async(jobs.store)
            with derived.using(originals):
                changed = await jobs.write_io.run(lambda: _settle_own_front_complete(album, mbid))
            if changed:
                album_id, label = await jobs.write_io.run(lambda: _live_album_ref(album))
                await activity.record_async(
                    jobs.store.events,
                    "Artwork was previously borrowed, but now updated to match the release's own",
                    album_id=album_id,
                    album_label=label,
                )
            return changed

    return await reservation.run_complete_async(complete, jobs.write_io)


def _settle_own_front_complete(album: Album, mbid: str) -> bool:
    """Drop the stand-ins the release's own front turned out to be (#663), and
    say whether any were.

    A stand-in whose bytes ARE the front the release now has was its cover all
    along — the group's front is very often one release's own — so there is
    nothing to give way to and nothing borrowed to say. Called after the
    archive check, the one moment that learns the front: a render only reads.
    Every part of a multi-folder album carries its own sidecar, and the record
    is the album's, so each is re-read and rewritten if it held one.
    """
    # The accepted async caller has checked the release-only observation.
    front = cover_art.cached_front(mbid)
    if front is None:
        return False
    own = images.digest(front.data)
    settled = False
    for folder in album.folders or [album.path]:
        sc = sidecar_mod.read(folder)
        if sc is None or sc.mb_release_id != mbid:
            continue
        kept = _remaining_stand_ins(sc, own)
        if kept != sc.borrowed_artwork:
            sidecar_mod.write(folder, replace(sc, borrowed_artwork=kept))
            settled = True
    return settled


def _artwork_view(
    album: Album,
    caa: activity_store.CachedCoverArt | None = None,
    archive: formats.EmbeddedArt | None = None,
    *,
    folder_cover: artwork.FolderCoverPolicy,
    chosen: artwork.Source | None = None,
    choices: artwork.Choices | None = None,
    tracks: _FileTags | None = None,
    browsed: bool = False,
    reads: caa_cache.Reads | None = None,
) -> artwork.ArtworkView:
    """`album_artwork_mod.view`, whether the picker can step on to another
    release (#659) — `browsed` being whether this page has browsed the group
    already — and whether the archive has answered that it has nothing (#946).
    Every render of the section comes through here, so none of them leaves
    that out."""
    try:
        view = album_artwork_mod.view(
            album,
            caa,
            archive,
            folder_cover=folder_cover,
            chosen=chosen,
            choices=choices,
            tracks=tracks,
            reads=reads,
        )
    except FileNotFoundError as exc:
        # A background artwork check can outlive the folder it started on
        # when Move album reloads this page. Other missing files are errors.
        if not exc.filename or Path(exc.filename) not in album.folders:
            raise
        raise HTTPException(409, "The album folder changed. Reload the page.") from exc
    mbid = _release_of(album)
    group = caa_listings.group_of(mbid, reads=reads) if mbid else None
    return replace(
        view,
        other_releases=_another_release_possible(mbid, browsed=browsed, reads=reads),
        # Asked, not merely unlisted: a listing never stored is a check still
        # to make, or one that failed, and neither is the archive's answer.
        archive_has_none=not view.candidates
        and mbid is not None
        and group is not None
        and caa_cache.stored_listing("release", mbid, reads=reads) is not None
        and caa_cache.stored_listing("release-group", group, reads=reads) is not None,
    )


def _albums(request: Request) -> list[Album]:
    return _library_albums(request.app)


def _library_albums(app: FastAPI) -> list[Album]:
    """`_albums`, for work that outlives its request (#1053)."""
    cfg: config_mod.Config = app.state.cfg
    runner: ScanRunner = app.state.scan_runner
    # In production the background scanner is engaged (lifespan ran): serve its
    # snapshot instantly — never walk the tree on the request path. In unit
    # tests the TestClient is built without the lifespan, so the runner isn't
    # engaged and we scan synchronously, preserving request-time freshness.
    if runner.is_engaged():
        return runner.albums()
    albums = scanner.scan(cfg.paths.music_dir)
    library_titles.reset_from(albums)
    return albums


def _artist_for(request: Request, key: str, inventory: artist_nfo.Inventory) -> artists.Artist:
    found = _artist_index(request, inventory).get(artists.page_key(key) or "")
    if found is None:
        raise HTTPException(status_code=404, detail="artist not found in the library")
    return found


def _artist_index(
    request: Request, inventory: artist_nfo.Inventory, albums: list[Album] | None = None
) -> dict[str, artists.Artist]:
    if albums is None:
        albums = _albums(request)
    eligible = [a for a in albums if a.state in _TERMINAL_STATES]
    index = artists.build_index(eligible, inventory)
    return {
        a.key: a for a in artists.disambiguate(index, partial(_page_release, request), inventory)
    }


def _grid_artists(
    request: Request,
    albums: list[Album],
    inventory: artist_nfo.Inventory,
    ignored_artwork: Mapping[str, str] | None,
) -> tuple[dict[str, str], set[str] | None]:
    """Use the same unfiltered Library for the tiles' credits and their warnings."""
    listed = _artist_index(request, inventory, albums)
    disruptions = None
    if inventory.identities_complete:
        findings = navidrome.findings(
            listed.values(),
            inventory,
            request.app.state.cfg.paths.music_dir,
            ignored=ignored_artwork,
        )
        disruptions = {
            album_id for f in findings.values() if not f.ignored for album_id in f.restored
        }
    return _album_artists(listed), disruptions


async def _prepare_page_releases(request: Request, mbids: Iterable[str]) -> None:
    """Reuse selected presentation evidence within this request, including misses.

    This map is only for page names and labels. Write/publication guards call
    mb_cache directly and always read the current stored answer.
    """
    known: dict[str, activity_store.CachedRelease | None] = getattr(
        request.state, "release_answers", {}
    )
    request.state.release_answers = known
    wanted = set(mbids) - known.keys()
    found = await mb_cache.stored_releases_async(wanted, request.app.state.scan_runner.jobs.store)
    known.update((mbid, found.get(mbid)) for mbid in wanted)


def _page_release(request: Request, mbid: str) -> Release | None:
    known: dict[str, activity_store.CachedRelease | None] = getattr(
        request.state, "release_answers", {}
    )
    if mbid in known:
        cached = known[mbid]
        return cached.payload if cached is not None else None
    # File/review workflows still discover IDs during their bounded file work.
    # Their bridge reads the owner now, without extending this page snapshot.
    return mb_cache.stored_release(mbid)


async def _prepare_artist_names(
    request: Request,
    inventory: artist_nfo.Inventory,
    *,
    artist_key: str | None = None,
    hints: bool = False,
) -> None:
    runner: ScanRunner = request.app.state.scan_runner
    albums = (
        runner.albums()
        if runner.is_engaged()
        else await runner.jobs.io.run(lambda: _albums(request))
    )
    eligible = [a for a in albums if a.state in _TERMINAL_STATES]
    profiles = (
        inventory.by_key.get(artist_key, ())
        if artist_key
        else [p for p in inventory.profiles if p.mbid is None]
        if hints
        else ()
    )
    wanted = artists.naming_releases(
        artists.build_index(eligible, inventory),
        inventory,
        artist_key=artist_key,
        hints=profiles,
        albums=eligible,
        root=request.app.state.cfg.paths.music_dir,
    )
    await _prepare_page_releases(request, wanted)


async def _artist_names(request: Request) -> None:
    runner: ScanRunner = request.app.state.scan_runner
    inventory = await runner.nfo_inventory_async(runner.jobs.io)
    await _prepare_artist_names(request, inventory)


def _album_artists(listed: Mapping[str, artists.Artist]) -> dict[str, str]:
    """The artists an album's credit can link to, by page key, each with the
    link's tooltip: the canonical name, with its disambiguation where shared.
    The link itself keeps the credit's words, which are the album's (#1001)."""
    return {key: artist.label for key, artist in listed.items()}


def _artist_cards(request: Request, albums: list[Album]) -> list[artists.Unidentified]:
    """The Inbox's artist NFOs without an ID (#996), each hinted at by the
    Library albums beneath it: the albums an artist page lists."""
    return artists.unidentified(
        _nfo_inventory(request),
        [a for a in albums if a.state in _TERMINAL_STATES],
        request.app.state.cfg.paths.music_dir,
        partial(_page_release, request),
    )


@dataclass(frozen=True)
class ArtistListing:
    """One request's local evidence, shared by filters, Inbox cards and counts."""

    inventory: artist_nfo.Inventory
    levels: dict[str, owned.Significance | None] | None
    ignored: frozenset[str]
    #: Each update the user hasn't ignored, with what of it is about to be
    #: written and why any isn't (#1382), and those of them the Inbox lists.
    waiting: list[artist_updates.Waiting] | None
    cards: list[artist_updates.Waiting] | None
    #: The stored answers, and the artists being filled in (`_filling`), or None
    #: where they couldn't be read.
    stored: Mapping[str, activity_store.CachedArtist] | None
    filling: frozenset[str]


@dataclass(frozen=True)
class _FolderResult:
    verb: str
    details: str
    label: str
    level: Level = Level.INFO
    failed: bool = False


@dataclass(frozen=True)
class InboxRouting:
    """One response's inventory and derived disc joins; never persisted."""

    albums: list[Album]
    joined: set[str]
    damaged: list[audio_damage.Finding] | None
    timing: dict[str, lyric_coverage.LyricsPlan]
    folder_fixes: findability.Review


def _artist_update_ctx(listing: ArtistListing) -> dict[str, Any]:
    """The Inbox's artist update cards, and whether they couldn't be listed."""
    cards = listing.cards
    return {"artist_update_cards": cards or [], "artist_updates_unavailable": cards is None}


async def _nfos_to_create(
    request: Request, listing: ArtistListingRead
) -> list[artists.NfoToCreate] | None:
    """The Inbox's artists without an NFO (#1186), where the setting asks for
    them: none when it doesn't, and None when which have been left can't be
    read, since listing them all would bring back what the user cleared, and
    listing none would say there are none. Shared by the Inbox and its count.

    Where Harmonist creates them itself (#1381), only those it's held back
    from, each with why: the rest are about to have one."""
    settings: config_mod.ArtistsConfig = request.app.state.cfg.artists
    if not (settings.inbox_without_nfo or settings.create_nfos):
        return []
    jobs: background.Jobs = request.app.state.scan_runner.jobs
    root = request.app.state.cfg.paths.music_dir
    try:
        left = await jobs.store.artists_left()
        cards = await jobs.io.run(
            lambda: artists.without_nfo(_albums(request), listing.inventory, root, left)
        )
        if not settings.create_nfos or not cards:
            return cards
        created = await jobs.store.nfos_created()
    except activity_store.StoreUnavailableError:
        return None  # logged by the store

    def held() -> list[artists.NfoToCreate]:
        return [
            replace(card, held=why)
            for card in cards
            if (why := _nfo_held(card, created)) is not None
        ]

    return await jobs.io.run(held)


def _nfo_held(card: artists.NfoToCreate, created: Container[str]) -> str | None:
    """Why Harmonist won't create this NFO without asking, or None where it's
    about to, or just has: History has a new one a moment before the listing
    does, which isn't one that was removed (#1389)."""
    why = auto_apply.nfo_held_reason(card, created)
    return why if why is not None and not (card.folder / "artist.nfo").exists() else None


NfosToCreate = Annotated[list[artists.NfoToCreate] | None, Depends(_nfos_to_create)]


async def _artists_left(request: Request) -> Container[str] | None:
    """The artists left without an NFO, for the count beside the setting
    (#1381), or None where they can't be read."""
    jobs: background.Jobs = request.app.state.scan_runner.jobs
    try:
        return await jobs.store.artists_left()
    except activity_store.StoreUnavailableError:
        return None  # logged by the store


ArtistsLeft = Annotated[Container[str] | None, Depends(_artists_left)]


def _nfo_create_ctx(cards: list[artists.NfoToCreate] | None) -> dict[str, Any]:
    """The Inbox's artists without an NFO, and whether they couldn't be listed."""
    return {"nfo_cards": cards or [], "nfo_cards_unavailable": cards is None}


def _artist_ignore(
    profile: artist_nfo.Profile | None,
    stored: activity_store.CachedArtist | None,
    updates: Iterable[artist_updates.Update],
    ignored: Mapping[str, activity_store.IgnoredArtistUpdate],
) -> bool | None:
    """Whether the artist page's Ignore is ticked (#1078), or None where it
    isn't offered: on an identified page with an update."""
    if profile is None or profile.mbid is None or stored is None or not any(updates):
        return None
    return artist_updates.held_by(ignored.get(profile.mbid), stored)


def _artist_ignore_oob(request: Request, key: str, mbid: str, ignore: bool | None) -> str:
    """The artist page's Ignore block, as an out-of-band swap, as an album's
    is (`_update_ignore_oob`)."""
    template = _templates(request).env.get_template("partials/_artist_update_ignore.html")
    return template.render(
        _ctx(request, artist_key=key, artist_mbid=mbid, artist_ignore=ignore, oob=True)
    )


def _nfo_file(
    inventory: artist_nfo.Inventory, artist_key: str, file_key: str
) -> artist_nfo.Profile:
    """One readable NFO on this artist's page, by the hash of its path: a
    request names a file only as one the page lists, never by its path."""
    for profile in inventory.by_key.get(artists.page_key(artist_key) or "", ()):
        if id_registry.get_or_mint(profile.path) == file_key:
            return profile
    raise HTTPException(status_code=404, detail="no such artist NFO on this page")


def _artist_input(value: str) -> str | None:
    """An artist MBID from a pasted MusicBrainz artist URL or a bare MBID."""
    found = _MB_ARTIST_URL_RE.search(value or "")
    return artists.mbid(found.group(1) if found else (value or ""))


class _NoArtist(Exception):
    """Why there is no MusicBrainz artist to show, in words for the user."""


async def _fetch_artist_async(
    mbid: str, work: artist_work.ArtistWork, *, deadline: float
) -> ArtistRead:
    """The same live lookup, with its cache write on aiosqlite's worker, by
    `deadline`: Identify's, which writes what it reads, so announces nothing."""
    try:
        async with asyncio.timeout_at(deadline):
            return await mb_cache.fetch_artist_async(mbid, work.store)
    except mb_lookup.ArtistNotFoundError as exc:
        raise _NoArtist("MusicBrainz has no artist with this ID.") from exc
    except mb_lookup.MBError as exc:
        log.warning("could not read MusicBrainz artist %s: %s", mbid, exc, extra=_LOG_ONLY)
        raise _NoArtist("Couldn't read MusicBrainz. Try again later.") from exc


async def _reread_artist(
    mbid: str,
    work: artist_work.ArtistWork,
    runner: ScanRunner,
    *,
    asking: artist_fill.Asking,
    deadline: float,
    lacking: bool,
) -> tuple[ArtistRead, artist_fill.Filled | None]:
    """↻'s read: MusicBrainz's answer now, and the biography it looked up, if
    it looked one up (#1074), by `deadline`. The scanner supplies the files
    currently carrying the ID: what the read says that they don't is recorded in
    Activity if this read brought it, as the page's read behind itself records
    (#1072). `lacking` is whether the file ↻ was pressed for has no biography,
    as just read: the one ↻ fills in."""
    try:
        answer, looked, news = await _observe_artist(
            work, mbid, runner, asking=asking, deadline=deadline, ask=True, lacking=lacking
        )
    except mb_lookup.ArtistNotFoundError as exc:
        raise _NoArtist("MusicBrainz has no artist with this ID.") from exc
    except mb_lookup.MBError as exc:
        log.warning("could not read MusicBrainz artist %s: %s", mbid, exc, extra=_LOG_ONLY)
        raise _NoArtist("Couldn't read MusicBrainz. Try again later.") from exc
    if news is not None:
        await activity.log_async(work.store.events, partial(gardener.record_artist_update, news))
    return answer, looked


async def _observe_artist(
    work: artist_work.ArtistWork,
    mbid: str,
    runner: ScanRunner,
    *,
    asking: artist_fill.Asking,
    deadline: float,
    ask: bool,
    lacking: bool = False,
) -> tuple[ArtistRead, artist_fill.Filled | None, artist_updates.News | None]:
    """Read the artist `mbid` now, keep the answer, look a biography up where
    one is wanted (#1074), and judge what they say that the current files
    carrying the ID don't (#1072): against the answer stored before the read
    and what it kept, so only an update this read brought is news, and it's
    claimed so no other read announces it. Returns the answer, the lookup if
    one was made, and the news.

    A biography is wanted where a file has none, or holds Harmonist's from an
    item MusicBrainz no longer links; `lacking` adds the file ↻ was pressed
    for. `ask` is whether to ask Wikipedia again what the last lookup answered
    for the same item and languages: ↻ does, being the user asking, and the
    shared read doesn't, so an artist costs a lookup once per item rather than
    once per read. A lookup running out of time by `deadline` is a failed one,
    and the answer stands; MusicBrainz running out of it raises `TimeoutError`.
    """
    async with asyncio.timeout_at(deadline):
        inventory = await runner.nfo_inventory_async(work.io)
        profiles = inventory.by_key.get(mbid, ())
        before, credits = await _baseline(work.store, mbid, profiles)
        read = await mb_cache.fetch_artist_async(mbid, work.store)
    answer = read.payload
    lookup: Mapping[str, Any] | None = before.biography if before is not None else None
    item = wikimedia.wikidata_item(answer)
    looked: artist_fill.Filled | None = None
    if (
        item is not None
        and (lacking or any(_wants_biography(p, credits, item) for p in profiles))
        and (ask or not artist_fill.answered(lookup, item, asking.languages))
    ):
        looked = await artist_fill.biography(
            mbid,
            answer,
            languages=asking.languages,
            user_agent=asking.user_agent,
            client=work.http,
            deadline=deadline,
        )
        await looked.keep(read, work.store)
    news = await _current_artist_news(work, mbid, runner, before, read)
    return read, looked, news


async def _current_artist_news(
    work: artist_work.ArtistWork,
    mbid: str,
    runner: ScanRunner,
    before: activity_store.CachedArtist | None,
    read: ArtistRead,
) -> artist_updates.News | None:
    """Rejudge from current local evidence, then claim under its owner (#1083).

    Reading biography provenance can yield to a scan or an accepted write.
    Retry just that local judgement if publication overtakes it; never ask
    either provider again. An obsolete MB read never claims news (#1082).

    Nothing is news about a file still waiting to be filled in (#1186): the
    next pass writes it, and that's what Activity says.
    """

    while True:
        inventory = await runner.nfo_inventory_async(work.io)
        profiles = inventory.by_key.get(mbid, ())
        after, credits = await _baseline(work.store, mbid, profiles)
        if not read.matches(after) or not work.store.current(read):
            return None
        assert after is not None
        try:
            if await _new_nfos(work, inventory, runner.music_dir, {}, io=work.io, mbid=mbid):
                return None
        except activity_store.StoreUnavailableError:
            # Logged by the store. Whether it waits can't be told, so this
            # under-reports, as without a baseline.
            return None
        accepted, news = runner.accept_artist_judgement(
            mbid, profiles, partial(work.judgements.news, profiles, before, after, credits=credits)
        )
        if accepted:
            return news


async def _baseline(
    store: ArtistStore, mbid: str, profiles: Sequence[artist_nfo.Profile]
) -> tuple[activity_store.CachedArtist | None, dict[Path, nfo_history.CreditedBiography | None]]:
    """What a read is judged against: the answer stored for `mbid` before it,
    with the biography lookup kept beside it, and whose biography each of
    `profiles` holds, as History says (#1074). A file's text is credited only
    where History says Harmonist wrote it, so this is read for every file with
    a biography, though few have Harmonist's."""
    try:
        stored = await store.cached_artist(mbid)
    except activity_store.StoreUnavailableError:
        # The store has logged it. Without a baseline nothing is news, which
        # is the direction an update check fails in: under-reporting.
        stored = None
    credits: dict[Path, nfo_history.CreditedBiography | None] = {}
    for profile in profiles:
        digest = profile.biography_digest
        if digest is None or profile.held is None:
            continue
        try:
            _events, detail = await store.history(profile.key)
            credits[profile.path] = nfo_history.scanned_biography(detail, digest)
        except activity_store.StoreUnavailableError:
            # Logged by the store. A biography nobody can say is Harmonist's
            # isn't replaced, so the replacement waits for History to be
            # readable: under-reporting again.
            credits[profile.path] = None
    return stored, credits


def _wants_biography(
    profile: artist_nfo.Profile,
    credits: Mapping[Path, nfo_history.CreditedBiography | None],
    item: str,
) -> bool:
    """Whether a file the writer can write wants a biography looked up for
    `item`: it has none, or holds Harmonist's from another item (#1074)."""
    if profile.held is None:
        return False
    previous = credits.get(profile.path)
    return artist_updates.wants_biography(
        profile.biography_digest, previous.credit if previous else None, item
    )


#: What an answer says when a biography lookup failed rather than found none.
#: Why there is none otherwise is the Biography row's to say (#1022).
_BIOGRAPHY_FAILED = "couldn't fetch a biography from Wikipedia"


def _asking(cfg: config_mod.Config) -> artist_fill.Asking:
    """What filling an artist NFO in asks its lookups with (#1018, #1020)."""
    return artist_fill.Asking(
        languages=cfg.artists.biography_languages,
        user_agent=cfg.musicbrainz.user_agent,
        fanart_key=cfg.artists.fanart_tv_personal_key,
    )


@asynccontextmanager
async def _artist_runtime(request: Request) -> AsyncIterator[artist_work.ArtistWork]:
    work = getattr(request.app.state, "artist_work", None)
    if work is not None:
        yield work
    else:
        # Embedders and existing TestClients may run without ASGI lifespan.
        # Their request owns a scoped runtime and drains it before closing.
        work = artist_work.ArtistWork()
        try:
            yield work
        finally:
            await work.close()


def _artist_inputs(
    request: Request, artist_key: str, file: str
) -> tuple[artist_nfo.Profile, bytes, bool, bool]:
    profile = _nfo_file(_nfo_inventory(request), artist_key, file)
    with nfo_history.serialized(profile.path):
        data = profile.path.read_bytes()
        if nfo_history.page_key(profile.path, data) != profile.key:
            raise nfo_writer.NfoChangedError("The file has just changed, so nothing was written.")
        named = artist_nfo.image_ref(data)
        return (
            profile,
            data,
            nfo_writer.lacks(data, "biography"),
            artist_nfo.picture_in(profile.path.parent, named) is None,
        )


def _artist_page_files(
    result: artist_nfo.Result,
    root: Path,
    inventory: artist_nfo.Inventory,
    history: Sequence[activity_store.StoredEvent],
    detail: Mapping[int, activity_store.NfoChanges],
) -> tuple[artist_nfo.Result, dict[int, nfo_history.HistoryWrite]]:
    """Share one document for this render's biography and Undo checks.
    Undo itself always reads the file afresh."""
    writes_of = partial(nfo_history.history_writes, history, detail, root=root, inventory=inventory)
    if result.profile is None or result.profile.biography_digest is None:
        return result, writes_of()

    read_bytes = lru_cache(maxsize=1)(artist_nfo.read_document)
    try:
        profile = artist_nfo.with_biography(result.profile, root, read_bytes=read_bytes)
        result = replace(result, profile=profile)
    except artist_nfo.NfoError as exc:
        log.warning("Biography unavailable: %s", exc, exc_info=True, extra=_LOG_ONLY)
        result = replace(result, errors=(*result.errors, f"Biography unavailable: {exc}"))
    return result, writes_of(read_bytes=read_bytes)


def _file_updates(
    files: Sequence[tuple[str, artist_nfo.Profile]],
    stored: activity_store.CachedArtist | None,
    detail: Mapping[int, activity_store.NfoChanges],
) -> dict[str, artist_updates.Update]:
    """What `stored` says that each of a page's files doesn't (#1054), by the
    handle a request names the file with: the dry run of the write, by file,
    since each is written on its own. Every file on an identified page carries
    the page's ID, so one answer serves them all. Whose a file's biography is
    comes from the page's History, `detail`, as its From Wikipedia credit does
    (#1074)."""

    def credited(digest: bytes) -> nfo_history.CreditedBiography | None:
        return nfo_history.scanned_biography(detail, digest)

    return {
        file_key: update
        for file_key, profile in files
        if (update := artist_updates.for_profile(profile, stored, credited=credited)) is not None
    }


def _artist_about(
    profile: artist_nfo.Profile | None, updates: Mapping[str, artist_updates.Update]
) -> tuple[artist_updates.Row, ...]:
    """Artist info's rows about who the artist is, each with the change its
    update would make (#1185). Where two files share the ID neither supplies
    the artist, so a page with a profile has one file, and at most one update."""
    if profile is None:
        return ()
    return artist_updates.about(profile, next(iter(updates.values()), None))


def _update_inputs(
    request: Request, artist_key: str, file: str
) -> tuple[artist_nfo.Profile, bytes]:
    """Read Apply's local inputs; stored evidence is awaited outside the worker.

    The write checks the file still holds these bytes.
    """
    profile = _nfo_file(_nfo_inventory(request), artist_key, file)
    if profile.mbid is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "this NFO isn't identified")
    with nfo_history.serialized(profile.path):
        data = profile.path.read_bytes()
    if nfo_history.page_key(profile.path, data) != profile.key:
        raise nfo_writer.NfoChangedError("the file has just changed, so nothing was written")
    return profile, data


async def _judged_now(
    work: artist_work.ArtistWork, mbid: str | None, data: bytes, *, io: Workers
) -> artist_updates.Update | None:
    """The update for the file holding `data`, identified as `mbid`, from the
    stored answer and the biography its last lookup kept, and from History for
    whose the file's biography is (#1074). Raises `StoreUnavailableError` when
    either can't be read: Apply then writes nothing."""
    if mbid is None:
        return None
    held = await io.run(lambda: nfo_writer.values(data, dict.fromkeys(nfo_writer.ELEMENTS)))
    while True:
        generation = activity_store.generation()
        stored = await work.store.cached_artist(mbid)
        # Let the judge ask for provenance only when replacement could follow,
        # as page preparation does. A missing attribution is not a failed read.
        needed: set[str] = set()
        update = await io.run(
            partial(artist_updates.judge, mbid, held, stored, credited=needed.add)
        )
        if needed:
            credits = {value: await work.store.biography_credit(mbid, value) for value in needed}
            update = await io.run(
                partial(artist_updates.judge, mbid, held, stored, credited=credits.get)
            )
        # Provenance and comparison may have waited behind other work. Check
        # the stored answer again before handing this proposal to the writer.
        current = await work.store.cached_artist(mbid)
        if current == stored and generation == activity_store.generation():
            return update


async def _ignore_undone(
    work: artist_work.ArtistWork, jobs: background.Jobs, written: nfo_history.Written, data: bytes
) -> bool:
    """Ignore the update an Undo has just taken back out of a file, which now
    holds `data`, as its page's box does (#1382): whoever undid it has seen it
    and said no, so until MusicBrainz changes the artist it's neither written
    again nor listed. Whether there was one to ignore.

    With no update left, as when an Undo is itself undone, an earlier Ignore
    ends instead, as it does when an update is applied. Raises
    `StoreUnavailableError`."""
    mbid = artists.mbid(written.key)
    if mbid is None or not written.changes:
        return False
    # Read before judging: should MusicBrainz's answer change in between, the
    # bookmark is against the older one, and the new update is still listed.
    stored = await work.store.cached_artist(mbid)
    update = await _judged_now(work, mbid, data, io=work.write_io)
    if update is None:
        await work.write_io.run(
            partial(bookmark_writes.artist_written, mbid, written.key, written.label)
        )
        return False
    version = artist_updates.answer_version(stored) if stored is not None else None
    if version is None or not update.overwrites(written.changes):
        return False
    await jobs.store.ignore_artist_update(mbid, answer_version=version)
    return True


class _UpdateMoved(Exception):
    """The update judged now isn't the one shown: the file or MusicBrainz's
    answer has moved since. `caught_up` when there's no update left at all."""

    def __init__(self, *, caught_up: bool) -> None:
        super().__init__("the update has moved since it was shown")
        self.caught_up = caught_up


class _UpdateRefused(Exception):
    """Why an artist update wasn't written, as the status bar says it."""

    def __init__(self, verb: str, details: str, level: Level) -> None:
        super().__init__(details)
        self.verb = verb
        self.details = details
        self.level = level


async def _validated_artist_update(
    work: artist_work.ArtistWork, profile: artist_nfo.Profile, data: bytes, token: str
) -> artist_updates.Update:
    """Recheck current evidence after write admission, before file mutation."""
    try:
        latest = await _judged_now(work, profile.mbid, data, io=work.write_io)
    except activity_store.StoreUnavailableError as exc:
        raise _UpdateRefused(
            "Not updated", "the stored answer can't be read right now", Level.WARNING
        ) from exc
    if latest is None or latest.token != token:
        raise _UpdateMoved(caught_up=latest is None)
    return latest


def _write_artist_update(
    root: Path,
    profile: artist_nfo.Profile,
    data: bytes,
    update: artist_updates.Update,
    *,
    filling: bool = False,
) -> nfo_history.Written | None:
    """Write the validated update under file serialization, checking its bytes.
    `filling` as for `nfo_history.write`.

    A biography is written from the text its lookup kept, credited to the
    article and the item it came through, asking Wikipedia nothing (#1074).
    Writing ends the artist's Ignore, since there's then nothing to wait for
    (#1078). Returns the write, or None where it changed nothing; raises
    `_UpdateRefused` when the file cannot be written."""
    try:
        written = nfo_history.write(
            profile.path,
            root=root,
            expected=data,
            wanted=update.wanted,
            credits=update.credits,
            filling=filling,
        )
    except OSError as exc:
        raise _UpdateRefused(
            "Not updated",
            f"couldn't write the file or read its folder: {exc.strerror}",
            Level.ERROR,
        ) from exc
    except nfo_writer.NfoChangedError as exc:
        raise _UpdateRefused(
            "Not updated", "the file has just changed, so nothing was written", Level.WARNING
        ) from exc
    except nfo_writer.NfoWriteError as exc:
        raise _UpdateRefused("Couldn't write the artist NFO", str(exc), Level.ERROR) from exc
    if written is not None and profile.mbid is not None:
        bookmark_writes.artist_written(profile.mbid, written.key, written.label)
    return written


def _updated_details(
    root: Path, path: Path, update: artist_updates.Update, written: nfo_history.Written
) -> tuple[str, Level]:
    """What an artist update's write says, and how loud: the file, a merge
    written with it, and History that couldn't be recorded."""
    details = [_relative_path(path, root)]
    if update.merged_to:
        details.append(f"merged on MusicBrainz into {update.name or update.merged_to}")
    if written.history_error:
        details.append(written.history_error)
    return "; ".join(details), Level.WARNING if written.history_error else Level.INFO


def _publish_artist_update(
    runner: ScanRunner,
    root: Path,
    profile: artist_nfo.Profile,
    data: bytes,
    update: artist_updates.Update,
    verb: str,
    *,
    filling: bool = False,
) -> bool:
    """A pass's write of one artist's update, recorded in Activity as `verb`:
    whether it changed anything. Raises as `_write_artist_update` does."""
    written = _write_artist_update(root, profile, data, update, filling=filling)
    if written is None:
        return False
    details, level = _updated_details(root, profile.path, update, written)
    _record_artist_written(runner, written, profile.path, verb, details, level)
    return True


def _scanned_bytes(runner: ScanRunner, profile: artist_nfo.Profile) -> bytes | None:
    """The file `profile` was read from, if it still holds what was scanned.
    None once it doesn't, and it's then scanned again."""
    try:
        data = profile.path.read_bytes()
    except FileNotFoundError:
        data = None
    except OSError as exc:
        raise _UpdateRefused(
            "Not updated", f"couldn't read the file: {exc.strerror}", Level.ERROR
        ) from exc
    if data is None or images.digest(data) != profile.digest:
        runner.refresh_nfo(profile.path)
        return None
    return data


async def _chosen_artist_complete(
    work: artist_work.ArtistWork, root: Path, runner: ScanRunner, chosen: auto_apply.ChosenArtist
) -> bool | str | None:
    """Write one artist update of an Inbox selection (#1078), as the artist
    page's Apply writes it, once the artist runtime has admitted the write:
    from the file as it is now, if it still holds the update its card showed.
    True when written; the reason, recorded against the artist in Activity,
    when not; None when nothing is left to write. Admission covers the whole
    completion; file mutation and publication also retain file serialization."""
    profile = chosen.profile
    label = chosen.label

    async def refuse(reason: str, level: Level = Level.WARNING) -> str:
        await activity.record_async(
            work.store.events,
            f"Artist update not applied: {reason}",
            level,
            artist_id=profile.key,
            artist_label=label,
        )
        return reason

    def read() -> bytes | None:
        data = profile.path.read_bytes()
        return data if nfo_history.page_key(profile.path, data) == profile.key else None

    def write(data: bytes, update: artist_updates.Update) -> bool | None:
        return _publish_artist_update(runner, root, profile, data, update, "Updated") or None

    try:
        data = await work.write_io.run(read)
    except OSError as exc:
        return await refuse(f"couldn't read the file: {exc.strerror}", Level.ERROR)
    if data is None:
        return await refuse("the file names another artist now")
    try:
        update = await _validated_artist_update(work, profile, data, chosen.token)
        return await work.write_io.run(
            lambda: _serialized_artist(profile.path, lambda: write(data, update))
        )
    except _UpdateMoved as moved:
        if moved.caught_up:
            return None  # applied, or caught up some other way, since it was selected
        return await refuse("MusicBrainz or the file changed after it was selected")
    except _UpdateRefused as refused:
        return await refuse(refused.details, refused.level)


def _artist_selection_writer(
    work: artist_work.ArtistWork, root: Path, runner: ScanRunner
) -> Callable[[auto_apply.ChosenArtist], Awaitable[bool | str | None]]:
    """How an Inbox selection's async pass writes one artist
    update (#1078): through the artist runtime, as the artist page's Apply
    does, never an album folder reservation, which would hold every album
    beneath the artist's folder."""

    async def write(chosen: auto_apply.ChosenArtist) -> bool | str | None:
        return await _pass_write(
            work,
            chosen.profile.path,
            lambda: _chosen_artist_complete(work, root, runner, chosen),
        )

    return write


async def _pass_write[T](
    work: artist_work.ArtistWork, path: Path, complete: Callable[[], Awaitable[T]]
) -> T:
    """One write of an async pass to an artist's NFO, through the artist
    runtime. Each is an action of its own, as the design has each album's be,
    so its audit lines and History entry are its own rather than the pass's.

    Shutdown stops the runtime before the job owner, which refuses the write
    or cancels its wait: `background.Stopped`, which ends the pass. A write
    the runtime has accepted is finished by it."""
    with activity_store.outside_action(), activity_store.action():
        try:
            return await work.write_async(path, complete)
        except artist_work.Stopping as exc:
            raise background.Stopped from exc
        except asyncio.CancelledError:
            if work.stopping:
                raise background.Stopped from None
            raise


async def _artist_due(
    request: Request, artist_key: str, work: artist_work.ArtistWork
) -> str | None:
    """The ID an artist page's read behind it should ask about (#1054): the page's
    identified artist, while its stored answer is missing or past the TTL.
    None once it isn't, so a second read inside the TTL asks nobody, and None
    where the store can't say, as the page then has no date to judge."""
    runner: ScanRunner = request.app.state.scan_runner
    inventory = await runner.nfo_inventory_async(work.io)
    profile = inventory.for_artist(artists.page_key(artist_key)).profile
    if profile is None or profile.mbid is None:
        return None
    try:
        due = await mb_cache.artist_due_async(profile.mbid, work.store)
    except activity_store.StoreUnavailableError:
        return None
    return profile.mbid if due else None


async def _shared_artist_read(
    work: artist_work.ArtistWork,
    mbid: str,
    runner: ScanRunner,
    *,
    due: Callable[[], Awaitable[bool]] | None,
    announce: bool,
    asking: artist_fill.Asking,
) -> artist_updates.News | None:
    """Read the artist `mbid` from MusicBrainz through the shared read (#1051):
    the read behind an artist page, and the background update check's (#1072).
    Readers asking at once share one request, whoever started it, and none
    cancels it by going away. It writes nothing: filling an NFO in is ↻'s or,
    for a new one, the background pass's (#1186), and an update Apply's. It looks a biography up where a file wants one
    and Wikipedia hasn't answered for the item and languages yet, with
    `asking` (#1074), so a visit's read, which moves the artist to the back
    of the check's queue, looks up as the check would.

    The read judges the scanner's current files carrying the ID and claims what's
    new (`_observe_artist`). `announce` records it in Activity at once, as the
    page's read does; the update check passes False, records it in its digest,
    and gets it back from here. Only the reader that started the read gets its
    news back: one that joined finds it recorded by the reader that started it.

    `due` is asked again once the read is admitted, since another reader may
    have only just finished; None always asks, as the update check does, whose
    job is to look again.

    Raises `mb_lookup.MBError` (an `ArtistNotFoundError` for a 404) or
    `TimeoutError`, which every reader reports for itself, and
    `artist_work.Stopping` or a cancellation once the runtime stops. A
    biography lookup failing fails nothing: it's kept as failed, and asked
    again by the next read.
    """
    found: list[artist_updates.News] = []

    async def read() -> None:
        deadline = asyncio.get_running_loop().time() + artist_work.LOOKUP_SECONDS
        if due is not None:
            async with asyncio.timeout_at(deadline):
                if not await due():
                    return
        _answer, _looked, news = await _observe_artist(
            work, mbid, runner, asking=asking, deadline=deadline, ask=False
        )
        if news is None:
            return
        found.append(news)
        if announce:
            await activity.log_async(
                work.store.events, partial(gardener.record_artist_update, news)
            )

    await work.refresh(mbid, read, quiet=(mb_lookup.MBError, TimeoutError))
    return found[0] if found else None


async def _pass_read(
    work: artist_work.ArtistWork,
    runner: ScanRunner,
    asking: artist_fill.Asking,
    mbid: str,
    *,
    due: Callable[[], Awaitable[bool]] | None = None,
    announce: bool = False,
) -> artist_updates.News | None:
    """One read of an async pass (#1072): through the shared read on the
    artist runtime's loop, so it and a page visit share one request. The read
    judges the current files carrying the ID, looks a biography up with
    `asking` where one is wanted (#1074), and what's new comes back for the
    pass's digest, unless `announce` has it recorded at once.

    Shutdown stops the runtime before the pass's owner, which refuses the read
    or cancels it part-way: `background.Stopped`, which ends the pass.
    """
    try:
        return await _shared_artist_read(
            work, mbid, runner, due=due, announce=announce, asking=asking
        )
    except artist_work.Stopping as exc:
        raise background.Stopped from exc
    except asyncio.CancelledError:
        if work.stopping:
            raise background.Stopped from None
        raise


async def _artist_check(
    work: artist_work.ArtistWork,
    runner: ScanRunner,
    asking: artist_fill.Asking,
    new: Iterable[gardener.NewNfo] = (),
) -> gardener.Artists:
    """The identified artists the background update check may ask about, and
    how its async pass reads one. Not one of `new` MusicBrainz hasn't answered
    about yet: those are asked about ahead of the queue (#1186), and counting
    them in it too would enlarge its share of the rest."""
    inventory = await runner.nfo_inventory_async(runner.jobs.io)
    ahead = {waiting.mbid for waiting in new if gardener.unread(waiting)}
    return gardener.Artists(
        frozenset(
            profile.mbid
            for profile in inventory.profiles
            if profile.mbid is not None and profile.mbid not in ahead
        ),
        partial(_pass_read, work, runner, asking),
    )


async def _new_nfos(
    work: artist_work.ArtistWork,
    inventory: artist_nfo.Inventory,
    root: Path,
    ignored: Mapping[str, activity_store.IgnoredArtistUpdate],
    *,
    io: Workers,
    mbid: str | None = None,
) -> list[gardener.NewNfo]:
    """The NFOs Harmonist created with no more than a name and an ID that are
    still to be filled in (#1186), or the artist `mbid`'s alone. Worked out from
    the files and History each time, so nothing is stored to say what's waiting.

    Not one whose update the user has ignored since it was created (`ignored`,
    by MBID): creating it agreed to the filling in, and that took it back. Nor
    one whose artist has another file, a conflict to settle first, nor one that
    couldn't be written. History is asked only about files that hold so little,
    so a library with none of them costs no query to list.

    Raises `StoreUnavailableError` when History or the answers can't be read:
    nothing can then be said to be waiting, nor not to be."""
    groups = inventory.by_key.values() if mbid is None else [inventory.by_key.get(mbid, ())]
    bare = {
        profiles[0].mbid: profiles[0]
        for profiles in groups
        if len(profiles) == 1
        and profiles[0].mbid is not None
        and nfo_history.bare(profiles[0])
        and profiles[0].path not in work.unfillable
    }
    if not bare:
        return []
    newest = await work.store.newest_nfo_writes(
        {artist: _relative_path(p.path, root) for artist, p in bare.items()}
    )
    created: list[tuple[artist_nfo.Profile, str, datetime]] = []
    for artist, (written, at) in newest.items():
        profile = bare[artist]
        if not nfo_history.unfilled(profile, written):
            continue
        bookmark = ignored.get(artist)
        if bookmark is None or bookmark.ignored_at < at:
            created.append((profile, artist, at))
    if not created:
        return []
    stored = await work.store.cached_artists(artist for _profile, artist, _at in created)

    def judge() -> list[gardener.NewNfo]:
        found = []
        for profile, artist, at in created:
            answer = stored.get(artist)
            found.append(
                gardener.NewNfo(
                    path=profile.path,
                    mbid=artist,
                    label=profile.name or profile.path.parent.name,
                    created_at=at,
                    read_at=answer.fetched_at if answer is not None else None,
                    # A file this bare holds no biography to credit.
                    ready=artist_updates.for_profile(profile, answer, credited=lambda _text: None)
                    is not None,
                )
            )
        return found

    return await io.run(judge)


async def _waiting_new_nfos(
    work: artist_work.ArtistWork, runner: ScanRunner
) -> list[gardener.NewNfo]:
    """`_new_nfos` for a pass: none where the store can't say, since nothing
    may be written on a guess. The store has logged it, and the next tick looks
    again."""
    try:
        return await _new_nfos(
            work,
            await runner.nfo_inventory_async(work.io),
            runner.music_dir,
            await runner.jobs.store.ignored_artist_updates(),
            io=work.io,
        )
    except activity_store.StoreUnavailableError:
        return []


async def _read_for_new_nfo(
    work: artist_work.ArtistWork,
    runner: ScanRunner,
    asking: artist_fill.Asking,
    new: gardener.NewNfo,
) -> artist_updates.News | None:
    """Read a new NFO's artist for `gardener.fill_new_nfos` (#1186), unless a
    page has since the pass began: the last of several hundred is reached
    minutes later. An update it brings is news only where the file stopped
    being a new one meanwhile, so it's announced at once, as a page's read
    does, rather than kept for a digest that may not follow."""

    async def due() -> bool:
        try:
            stored = await work.store.cached_artist(new.mbid)
        except activity_store.StoreUnavailableError:
            return True  # logged by the store; asking again is the cheaper mistake
        return stored is None or stored.fetched_at < new.created_at

    return await _pass_read(work, runner, asking, new.mbid, due=due, announce=True)


async def _fill_new_nfo(
    work: artist_work.ArtistWork, runner: ScanRunner, new: gardener.NewNfo
) -> bool:
    """Write what the stored answer adds to one new NFO (#1186), once the
    artist runtime has admitted the write, and say whether it did.

    What made it one to write is worked out again here, where nothing else
    Harmonist does can move it: that the file is still exactly as created,
    that the user hasn't ignored its update since, and what the answer adds.
    Where any has changed there's nothing to say: it's an ordinary file now, or
    has gone. A file that can't be written is said once (`unfillable`)."""
    path, root = new.path, runner.music_dir

    def write(profile: artist_nfo.Profile, data: bytes, update: artist_updates.Update) -> bool:
        return _publish_artist_update(
            runner, root, profile, data, update, "Filled in", filling=True
        )

    async def fill() -> bool:
        inventory = await runner.nfo_inventory_async(work.write_io)
        ignored = await runner.jobs.store.ignored_artist_updates()
        waiting = await _new_nfos(work, inventory, root, ignored, io=work.write_io, mbid=new.mbid)
        if not any(current.path == path and current.ready for current in waiting):
            return False
        (profile,) = inventory.by_key[new.mbid]
        data = await work.write_io.run(partial(_scanned_bytes, runner, profile))
        if data is None:
            return False
        update = await _judged_now(work, profile.mbid, data, io=work.write_io)
        if update is None:
            return False
        return await work.write_io.run(
            lambda: _serialized_artist(path, lambda: write(profile, data, update))
        )

    async def complete() -> bool:
        try:
            return await fill()
        except activity_store.StoreUnavailableError:
            return False  # logged by the store, and the next pass looks again
        except _UpdateRefused as refused:
            if isinstance(refused.__cause__, nfo_writer.NfoChangedError):
                return False
            reason, level = refused.details, refused.level
        except Exception:
            # The runtime reports it, and the job it ends. Left to be tried
            # again, it would end every pass at the same file.
            work.unfillable.add(path)
            raise
        work.unfillable.add(path)
        await activity.record_async(
            work.store.events,
            f"Not filled in — {reason}",
            level,
            artist_id=new.mbid,
            artist_label=new.label,
        )
        return False

    return await _pass_write(work, path, complete)


def _filling(new: Iterable[gardener.NewNfo]) -> frozenset[str]:
    """The artists whose new NFO the background pass has still to fill in."""
    return frozenset(n.mbid for n in new if n.ready or gardener.unread(n))


async def _wanted_images(
    work: artist_work.ArtistWork,
    inventory: artist_nfo.Inventory,
    root: Path,
    ignored: Mapping[str, activity_store.IgnoredArtistUpdate],
    *,
    io: Workers,
    checking: bool,
    mbid: str | None = None,
    stored: Mapping[str, activity_store.CachedArtist] | None = None,
    filling: frozenset[str] | None = None,
) -> dict[str, artist_images.Wanted]:
    """The identified artists with an NFO and no image, by MBID, and where each
    stands (#1303), or the artist `mbid`'s alone. Not one with several files,
    a conflict to settle first, nor one whose file couldn't be written, nor a
    new file whose filling in the user took back by ignoring its update.

    A page that has already read the artists' `stored` answers, or which are
    `filling` in, passes them, rather than have them read twice.

    Raises `StoreUnavailableError`, as `_new_nfos` does."""
    groups = inventory.by_key.values() if mbid is None else [inventory.by_key.get(mbid, ())]
    profiles = {
        group[0].mbid: group[0]
        for group in groups
        if len(group) == 1
        and group[0].mbid is not None
        and group[0].held is not None
        and group[0].lacks_picture
        and group[0].path not in work.unfillable
        and not (group[0].mbid in ignored and nfo_history.bare(group[0]))
    }
    if not profiles:
        return {}
    if filling is None:
        filling = _filling(await _new_nfos(work, inventory, root, ignored, io=io, mbid=mbid))
    if stored is None:
        stored = await work.store.cached_artists(profiles)
    recorded = await work.store.recorded_images(
        {artist: _relative_path(p.path, root) for artist, p in profiles.items()}
    )
    found = {}
    for artist, profile in profiles.items():
        answer = stored.get(artist)
        history = recorded.get(artist, nfo_records.Recorded())
        found[artist] = artist_images.Wanted(
            profile,
            artist,
            answer,
            history,
            artist_images.standing(
                answer,
                history,
                checking=checking,
                filling=artist in filling,
                gone=gardener.asked_about(artist),
            ),
        )
    return found


def _lacks_image(profile: artist_nfo.Profile) -> bool:
    """Whether the folder of an NFO the scan found no image for still has none,
    asked just before looking one up. A folder that can't be listed doesn't say
    so, and the scan reports it."""
    try:
        return artist_nfo.picture_in(profile.path.parent, profile.image_ref) is None
    except OSError:
        log.warning("could not list %s", profile.path.parent, exc_info=True, extra=_LOG_ONLY)
        return False


async def _fetch_images(
    work: artist_work.ArtistWork,
    runner: ScanRunner,
    asking: artist_fill.Asking,
    *,
    checking: bool,
) -> None:
    """Look up an image for the next few artists waiting for one, and write
    those found (#1303). A failure ends the run, since the next artist would
    most likely meet the same one, and a service that said how long to leave it
    alone is left that long."""
    if artist_images.paused():
        return
    try:
        wanted = await _wanted_images(
            work,
            await runner.nfo_inventory_async(work.io),
            runner.music_dir,
            await runner.jobs.store.ignored_artist_updates(),
            io=work.io,
            checking=checking,
        )
    except activity_store.StoreUnavailableError:
        return  # logged by the store, and the next pass looks again
    asked = 0
    for one in background.items(artist_images.in_order(wanted.values())):
        if asked == artist_images.PER_PASS:
            return
        if not await work.io.run(partial(_lacks_image, one.profile)):
            continue
        asked += 1
        try:
            filled = await _fetch_image(work, runner, asking, one, checking=checking)
        except background.Stopped:
            return
        if filled.picture_failed:
            if filled.wait is not None:
                artist_images.pause(filled.wait)
            return


async def _fetch_image(
    work: artist_work.ArtistWork,
    runner: ScanRunner,
    asking: artist_fill.Asking,
    wanted: artist_images.Wanted,
    *,
    checking: bool,
) -> artist_fill.Filled:
    """Look up one artist's image, keep what that came to, and write what it
    found. Whether the artist still wants one is judged again once the write is
    admitted: a page may have fetched one, or the user undone one, meanwhile.
    A write that fails is said once (`unfillable`)."""
    stored = wanted.stored
    assert stored is not None  # `due` only with an answer
    path, root = wanted.profile.path, runner.music_dir
    read = ArtistRead(
        stored.payload, (wanted.mbid,), stored.fetched_at, activity_store.generation()
    )
    try:
        filled = await work.lookup(
            lambda: artist_fill.picture(
                wanted.mbid,
                stored.payload,
                asking=asking,
                client=work.http,
                deadline=asyncio.get_running_loop().time() + artist_work.LOOKUP_SECONDS,
            )
        )
    except artist_work.Stopping as exc:
        raise background.Stopped from exc
    except asyncio.CancelledError:
        if work.stopping:
            raise background.Stopped from None
        raise
    if filled.picture is None:
        await filled.keep(read, work.store)
        return filled

    def write(profile: artist_nfo.Profile) -> None:
        data = path.read_bytes()
        if images.digest(data) != profile.digest:
            runner.refresh_nfo(path)
            return
        written = nfo_history.write(
            path, root=root, expected=data, wanted={}, picture=filled.picture
        )
        if written is None:
            return  # one has appeared since, which stands
        failures = _filled_failures(filled, written)
        _record_artist_written(
            runner,
            written,
            path,
            "Filled in",
            _filled_details(_relative_path(path, root), written, failures),
            Level.WARNING if failures else Level.INFO,
        )

    async def complete() -> None:
        try:
            now = await _wanted_images(
                work,
                await runner.nfo_inventory_async(work.write_io),
                root,
                await runner.jobs.store.ignored_artist_updates(),
                io=work.write_io,
                checking=checking,
                mbid=wanted.mbid,
            )
            current = now.get(wanted.mbid)
            if current is None or current.profile.path != path or not current.standing.due:
                return
            profile = current.profile
            await filled.keep(read, work.store)
            await work.write_io.run(lambda: _serialized_artist(path, lambda: write(profile)))
            return
        except activity_store.StoreUnavailableError, nfo_writer.NfoChangedError:
            return  # the next pass looks again
        except nfo_writer.NfoWriteError as exc:
            reason = str(exc)
        except OSError as exc:
            reason = f"couldn't read the file or its folder: {exc.strerror}"
        except Exception:
            # As for a new NFO: tried again, it would end every pass here.
            work.unfillable.add(path)
            raise
        work.unfillable.add(path)
        await activity.record_async(
            work.store.events,
            f"Not filled in — {reason}",
            Level.ERROR,
            artist_id=wanted.mbid,
            artist_label=wanted.label,
        )

    await _pass_write(work, path, complete)
    return filled


async def _check_artist(request: Request, artist_key: str) -> str | None:
    """Read an artist again behind its page, as an album comparison's
    `?check=1` does (#387, #1054), and return why it couldn't, for the page to
    say beside the answer it still shows. A failure stores nothing. An update
    the read brings is recorded in Activity, as an album page's read records
    one (#1024, #1072)."""
    mbid: str | None = None
    async with _artist_runtime(request) as work:
        try:
            due = await _artist_due(request, artist_key, work)
            if due is None:
                return None
            mbid = due
            asked = mbid
            await _shared_artist_read(
                work,
                asked,
                request.app.state.scan_runner,
                # Another reader may have finished between this page's due
                # check and the shared read's admission.
                due=lambda: mb_cache.artist_due_async(asked, work.store),
                announce=True,
                asking=_asking(request.app.state.cfg),
            )
        except artist_work.Stopping:
            return "Harmonist is stopping"
        except TimeoutError:
            reason = said = "MusicBrainz didn't answer within 30 seconds"
            warn = partial(
                log.warning, "MusicBrainz didn't answer for artist %s within 30 seconds", mbid
            )
        except mb_lookup.ArtistNotFoundError as exc:
            # The exception's own words give the ID.
            reason = said = "MusicBrainz has no artist with this ID"
            warn = partial(log.warning, "could not refresh artist %s: %s", mbid, exc)
        except mb_lookup.MBError as exc:
            # As an album's failed refresh is (#387): the page keeps the answer
            # it had, and says what it is.
            reason = str(exc)
            said = f"Couldn't read MusicBrainz — {reason}"
            warn = partial(log.warning, "could not refresh artist %s: %s", mbid, exc)
        else:
            return None
        # The server log gives the ID; Activity links the artist by name.
        about = await _artist_ref(request, work, mbid)
        await activity.log_async(
            work.store.events, partial(warn, extra={**about, "activity_message": said})
        )
        return reason


async def _artist_ref(
    request: Request, work: artist_work.ArtistWork, mbid: str | None
) -> dict[str, str]:
    """An artist for a log record's `extra`, so that its Activity entry links
    to their page, by the name that page has for them. Nothing where they have
    no page, as Various Artists has none."""
    runner: ScanRunner = request.app.state.scan_runner
    inventory = await runner.nfo_inventory_async(work.io)

    def named() -> str | None:
        eligible = [a for a in _albums(request) if a.state in _TERMINAL_STATES]
        index = artists.build_index(eligible, inventory)
        return next((a.name for a in index if a.key == mbid), None)

    name = await work.io.run(named)
    return {} if mbid is None or name is None else {"artist_id": mbid, "artist_label": name}


#: What the Image section says where Apply found either image changed (#1400),
#: as an album's Artwork section does.
_IMAGE_MOVED = (
    "The image changed after the page showed it, so nothing was written. "
    "This is what applying would do now."
)


async def _choosing_profile(
    request: Request, work: artist_work.ArtistWork, artist_key: str
) -> artist_nfo.Profile:
    """The NFO whose image an artist page's Image section is about (#1400)."""
    runner: ScanRunner = request.app.state.scan_runner
    inventory = await runner.nfo_inventory_async(work.io)
    profile = inventory.for_artist(artists.page_key(artist_key)).profile
    if profile is None or not profile.offers_pictures:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no image to choose for this artist")
    return profile


async def _image_listing(
    request: Request,
    work: artist_work.ArtistWork,
    profile: artist_nfo.Profile,
    *,
    check: bool = False,
    again: bool = False,
) -> artist_choices.Listing:
    """The images there are to choose from for an artist (#1400), asking for
    them as `Choices.listing` says. Which Commons images are the artist's is
    MusicBrainz's to say, so an answer that was never stored is read first,
    through the read the page makes behind itself."""
    assert profile.mbid is not None
    answer = await _stored_answer(work, profile.mbid)
    if answer is None and (check or again or work.choices.known(profile.mbid, None) is None):
        await _check_artist(request, profile.mbid)
        answer = await _stored_answer(work, profile.mbid)
    return await work.choices.listing(
        profile.mbid,
        answer,
        asking=_asking(request.app.state.cfg),
        client=work.http,
        check=check,
        again=again,
    )


async def _stored_answer(work: artist_work.ArtistWork, mbid: str) -> Mapping[str, Any] | None:
    """What MusicBrainz last said about the artist, or None where it hasn't
    been read or that can't be: either way nobody knows what it links."""
    try:
        stored = await work.store.cached_artist(mbid)
    except activity_store.StoreUnavailableError:
        return None  # logged by the store
    return stored.payload if stored is not None else None


async def _image_candidate(
    request: Request, work: artist_work.ArtistWork, artist_key: str, image_id: str
) -> tuple[artist_nfo.Profile, artist_choices.Candidate]:
    """One image listed for this artist, by the ID its page names it by, and
    the artist's NFO."""
    profile = await _choosing_profile(request, work, artist_key)
    found = (await _image_listing(request, work, profile)).get(image_id)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such image")
    return profile, found


async def _fetch_choice(
    request: Request, work: artist_work.ArtistWork, candidate: artist_choices.Candidate
) -> artist_choices.Fetched | None:
    """A listed image, or None where it couldn't be fetched: each caller says
    so where the image would be, and the log has why."""
    try:
        return await work.choices.image(
            candidate, asking=_asking(request.app.state.cfg), client=work.http
        )
    except artist_fill.PictureFetchError as exc:
        log.warning("could not fetch an artist image: %s", exc, extra=_LOG_ONLY)
        return None


def _current_image(
    profile: artist_nfo.Profile, detail: Mapping[int, activity_store.NfoChanges]
) -> artist_choices.Current | None:
    """The image the artist has, read now, so that it's what is replaced.
    Raises `OSError` where there is one that can't be read."""
    path = profile.image_path
    if path is None:
        return None
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None  # Gone since the scan, which will notice.
    art = formats.EmbeddedArt.of(data, f"image/{path.suffix.lstrip('.').lower()}")
    credit = nfo_history.recorded_picture_credit(detail, path.name, art.digest)
    return artist_choices.Current(path, art, credit)


async def _artist_image_section(
    request: Request,
    work: artist_work.ArtistWork,
    artist_key: str,
    *,
    check: bool = False,
    again: bool = False,
    use: str = "",
    candidate: str = "",
    notice: str = "",
) -> HTMLResponse:
    """An artist page's Image section (#1400): the image the artist has, the
    one `use` names in its place, and the picker showing `candidate`. `notice`
    is what came of the last press, where that isn't what it asked for.

    With none of those it's being opened, and drawn from what's held about the
    artist, with an element that comes back to `check` where that isn't fresh,
    as an album's Artwork section does (#436): asking the services takes a
    while, and the image the artist has shouldn't wait for them."""
    profile = await _choosing_profile(request, work, artist_key)
    assert profile.mbid is not None
    opening = not (check or again or use or candidate)
    listing = (
        work.choices.known(profile.mbid, await _stored_answer(work, profile.mbid))
        if opening
        else await _image_listing(request, work, profile, check=check, again=again)
    )
    chosen = listing.get(use) if listing else None
    if use and chosen is None:
        notice = notice or "That image isn't listed any more."
    incoming = await _fetch_choice(request, work, chosen) if chosen else None
    if chosen and incoming is None:
        notice = f"Couldn't fetch that image from {chosen.credit.source}."
        chosen = None
    try:
        _history, detail = await work.store.history(profile.key)
    except activity_store.StoreUnavailableError:
        detail = {}  # Logged by the store; the image's source isn't named.
    current, unreadable = None, False
    try:
        current = await work.io.run(partial(_current_image, profile, detail))
    except OSError:
        log.warning("could not read %s", profile.image_path, exc_info=True, extra=_LOG_ONLY)
        unreadable = True
    lacks_address = not profile.image_ref

    def has_already(listed: artist_choices.Candidate, art: formats.EmbeddedArt) -> bool:
        return current is not None and artist_choices.has_already(
            listed, art, current.art.digest, lacks_address=lacks_address
        )

    if chosen and incoming and has_already(chosen, incoming.art):
        chosen, incoming = None, None
    listed = listing.candidates if listing else ()
    facts = {c.id: held.art for c in listed if (held := work.choices.held(c)) is not None}
    section = artist_choices.Section(
        listing=listing,
        current=current,
        lacks_address=lacks_address,
        chosen=chosen,
        incoming=incoming.art if incoming else None,
        shown=(listing.get(candidate) if listing else None)
        or chosen
        or next(
            (c for c in listed if not (c.id in facts and has_already(c, facts[c.id]))),
            listed[0] if listed else None,
        ),
        facts=facts,
        due=opening and (listing is None or not listing.fresh),
    )
    return await work.io.run(
        lambda: _templates(request).TemplateResponse(
            request,
            "partials/_artist_images.html",
            _ctx(
                request,
                artist_key=profile.key,
                images=section,
                image_version=profile.image_version,
                image_unreadable=unreadable,
                image_notice=notice,
                fanart_page=fanart_tv.page_for(profile.mbid or ""),
            ),
        )
    )


def _replace_artist_image(
    request: Request,
    profile: artist_nfo.Profile,
    chosen: artist_choices.Candidate,
    image: artist_choices.Fetched,
    showing: str,
) -> dict[str, str]:
    """Put the image someone chose beside an artist's NFO (#1400), and its
    address in it (#1433), and record it, and return the headers that tell the
    page: none where the artist had both already. Raises
    `nfo_writer.NfoWriteError` or `OSError`, and then nothing was written."""
    data = profile.path.read_bytes()
    if nfo_history.page_key(profile.path, data) != profile.key:
        raise nfo_writer.NfoChangedError("the NFO has just changed")
    written = nfo_history.write(
        profile.path,
        root=request.app.state.cfg.paths.music_dir,
        expected=data,
        wanted={},
        picture=nfo_history.NewPicture(image.data, chosen.credit, chosen.address),
        replacing=nfo_history.Shown(profile.image_path, showing),
    )
    runner: ScanRunner = request.app.state.scan_runner
    if written is None:
        # Someone added the address since the scan, which the page went by.
        runner.refresh_nfo(profile.path)
        return {}
    if written.picture is None:
        # Its address alone: the image was there, or couldn't be written.
        verb = f"Image URL {_address_changed(written)}"
        shown = profile.image_path.name if profile.image_path else artist_choices.NO_IMAGE_NAME
    else:
        verb, shown = "Image replaced" if showing else "Image added", written.picture
    problems = [p for p in (written.picture_error, written.history_error) if p]
    details = "; ".join([f"{shown} from {chosen.credit.source}", *problems])
    level = Level.WARNING if problems else Level.INFO
    _record_artist_written(runner, written, profile.path, verb, details, level)
    told = _flash_response(
        verb, details, level=level, artist=(written.key, written.label), record_activity=False
    )
    return {"HX-Trigger": told.headers["HX-Trigger"]}


def _address_changed(written: nfo_history.Written) -> str:
    """What a write did to the address of the artist's image, in a word."""
    change = written.address
    if change is None or (change.before and change.after):
        return "replaced"
    return "added" if change.after else "removed"


async def _gather_artist(
    request: Request,
    work: artist_work.ArtistWork,
    artist_key: str,
    file: str,
    requested: str | None,
) -> tuple[artist_nfo.Profile, bytes, ArtistRead, artist_fill.Filled]:
    deadline = asyncio.get_running_loop().time() + artist_work.LOOKUP_SECONDS
    async with asyncio.timeout_at(deadline):
        profile, data, lacks_biography, lacks_picture = await work.io.run(
            lambda: _artist_inputs(request, artist_key, file)
        )
        # ↻ records an update its read brings for any file carrying the ID
        # (#1072). Identify writes what it reads, so it has nothing to record.
        announcing = requested is None
    mbid = requested or profile.mbid
    if mbid is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "this NFO isn't identified")
    asking = _asking(request.app.state.cfg)
    # ↻'s read looks the biography up itself, as the shared read does, so
    # what it finds is judged and claimed with the answer (#1074). Only the
    # file's own missing biography is filled in; a replacement is kept for
    # the page to offer, and a person applies it.
    observation: ArtistRead | None = None
    looked: artist_fill.Filled | None = None

    async def read() -> Mapping[str, Any]:
        nonlocal observation, looked
        if not announcing:
            observation = await _fetch_artist_async(mbid, work, deadline=deadline)
        else:
            observation, looked = await _reread_artist(
                mbid,
                work,
                request.app.state.scan_runner,
                asking=asking,
                deadline=deadline,
                lacking=lacks_biography,
            )
        return observation.payload

    _answer, filled = await artist_fill.fill(
        mbid,
        read,
        lacks_biography=lacks_biography if not announcing else False,
        lacks_picture=lacks_picture,
        asking=asking,
        client=work.http,
        deadline=deadline,
    )
    if lacks_biography and looked is not None:
        # The read has kept what it found already.
        filled = replace(filled, biography=looked.biography, failed=looked.failed, item=looked.item)
    assert observation is not None
    return profile, data, observation, filled


def _new_nfo_place(request: Request, artist_key: str) -> tuple[Path, str, bool]:
    """Where Create writes the NFO of the artist on this page (#1181), the ID
    they are credited with, and whether the folder lacks a picture. Worked out
    again from the scan: the request names the artist and never a folder.
    Raises `_NoArtist` with the reason when there's no place for one."""
    inventory = _nfo_inventory(request)
    index = _artist_index(request, inventory)
    artist = index.get(artists.page_key(artist_key) or "")
    if artist is None or artist.mbid is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "artist not found in the library")
    root = request.app.state.cfg.paths.music_dir
    place = artists.nfo_places(list(index.values()), inventory, root).get(artist.key)
    if place is None:
        raise _NoArtist("This artist has an NFO already")
    if place.folder is None:
        raise _NoArtist(place.why_not)
    return (
        place.folder / "artist.nfo",
        artist.mbid,
        artist_nfo.picture_in(place.folder) is None,
    )


async def _gather_new_nfo(
    request: Request, work: artist_work.ArtistWork, artist_key: str
) -> tuple[Path, ArtistRead, artist_fill.Filled]:
    """Where Create writes, and what: the lookups Identify makes for an empty
    file, by the same deadline (#1181)."""
    deadline = asyncio.get_running_loop().time() + artist_work.LOOKUP_SECONDS
    async with asyncio.timeout_at(deadline):
        path, mbid, lacks_picture = await work.io.run(lambda: _new_nfo_place(request, artist_key))
    observation: ArtistRead | None = None

    async def read() -> Mapping[str, Any]:
        nonlocal observation
        observation = await _fetch_artist_async(mbid, work, deadline=deadline)
        return observation.payload

    _answer, filled = await artist_fill.fill(
        mbid,
        read,
        lacks_biography=True,
        lacks_picture=lacks_picture,
        asking=_asking(request.app.state.cfg),
        client=work.http,
        deadline=deadline,
    )
    assert observation is not None
    return path, observation, filled


def _serialized_artist[T](path: Path, complete: Callable[[], T]) -> T:
    with nfo_history.serialized(path):
        return complete()


def _filled_failures(filled: artist_fill.Filled, written: nfo_history.Written | None) -> list[str]:
    """What an answer to filling an NFO in says went wrong: a lookup that
    failed rather than found nothing, and a picture found but not written.
    Why there is none otherwise is the artist page's to say."""
    failures = [_BIOGRAPHY_FAILED] if filled.failed else []
    if filled.picture_failed:
        failures.append(f"couldn't fetch an image from {filled.picture_failed}")
    if written is not None and written.picture_error:
        failures.append(written.picture_error)
    if written is not None and written.history_error:
        failures.append(written.history_error)
    return failures


def _picture_note(
    profile: artist_nfo.Profile | None,
    checked: activity_store.CachedArtist | None,
    image: Path | None,
    standing: artist_images.Standing,
) -> str | None:
    """Why an identified artist's page shows no picture (#1020): a picture
    in the folder that Harmonist doesn't show, and so didn't fill in beside,
    or what the last lookup found and whether another is coming (#1303). None
    where there is a picture, or the NFO isn't identified."""
    if profile is None or profile.mbid is None or image is not None:
        return None
    try:
        present = artist_nfo.picture_in(profile.path.parent, profile.image_ref)
    except OSError:
        # Drawing a page: the scan reports a folder it can't read.
        log.warning("could not list %s", profile.path.parent, exc_info=True, extra=_LOG_ONLY)
        return None
    if present is not None:
        if present == profile.image_ref:
            return f"None fetched, since the NFO names {present}"
        return f"None fetched, since {present} is here"
    return artist_images.note(standing, artist_fill.picture_note(checked))


def _filled_details(where: str, written: nfo_history.Written, failures: Sequence[str]) -> str:
    """The details of an answer to filling an NFO in: the file, a picture
    put beside it, and what went wrong."""
    added = [f"added {written.picture}"] if written.picture else []
    return "; ".join([where, *added, *failures])


def _artist_results(
    request: Request,
    artist_key: str,
    file_key: str,
    *,
    results: Sequence[Mapping[str, Any]] = (),
    total: int = 0,
    query: str = "",
    error: str | None = None,
) -> Response:
    """The artists the finder found for one NFO, each with Identify (#981)."""
    return _templates(request).TemplateResponse(
        request,
        "partials/_artist_search_results.html",
        _ctx(
            request,
            results=results,
            total=total,
            query=query,
            artist_key=artists.page_key(artist_key),
            file_key=file_key,
            error=error,
        ),
    )


def _nfo_inventory(request: Request) -> artist_nfo.Inventory:
    runner: ScanRunner = request.app.state.scan_runner
    if runner.is_engaged():
        return runner.nfo_inventory()
    return runner.scan_nfos_now()


def _artists_layout(request: Request, explicit: str | None) -> str:
    """URL overrides the browser preference; invalid input never reaches markup."""
    if explicit is not None and explicit in artists.VIEWS:
        return explicit
    remembered = request.cookies.get(_ARTISTS_VIEW_COOKIE)
    return remembered if remembered is not None and remembered in artists.VIEWS else "list"


async def _artist_credits(
    work: artist_work.ArtistWork,
    profiles: Sequence[artist_nfo.Profile],
    stored: Mapping[str, activity_store.CachedArtist],
    *,
    io: Workers,
) -> dict[tuple[str, bytes], nfo_history.CreditedBiography | None]:
    """Read provenance only where judging an update needs it, once per page key."""
    needed: dict[str, set[bytes]] = {}

    def remember(key: str, digest: bytes) -> None:
        needed.setdefault(key, set()).add(digest)

    # The same judge decides which biographies need attribution. This avoids
    # maintaining a second version of its eligibility rules in the storage path.
    await io.run(partial(artist_updates.by_artist, profiles, stored, credited=remember))
    credits: dict[tuple[str, bytes], nfo_history.CreditedBiography | None] = {}
    for key, digests in needed.items():
        _events, detail = await work.store.history(key)
        for digest in digests:
            credits[key, digest] = nfo_history.scanned_biography(detail, digest)
    return credits


async def _artist_listing(request: Request, ignored: ArtistBookmarks) -> ArtistListing:
    """Await artist evidence before rendering; FastAPI shares it within the request."""
    async with _artist_runtime(request) as work:
        runner: ScanRunner = request.app.state.scan_runner
        inventory = await runner.nfo_inventory_async(work.io)
        try:
            return await _list_artists(work, inventory, request.app.state.cfg, ignored, io=work.io)
        except activity_store.StoreUnavailableError:
            # The store logged the failure. No updates would be an unchecked claim.
            return ArtistListing(inventory, None, frozenset(), None, None, None, frozenset())


def _as_listed(profile: artist_nfo.Profile) -> bool:
    """Whether the file still holds what the list of NFOs says it does."""
    try:
        return artist_nfo.read(profile.path).digest == profile.digest
    except artist_nfo.NfoError:
        return False


async def _list_artists(
    work: artist_work.ArtistWork,
    inventory: artist_nfo.Inventory,
    cfg: config_mod.Config,
    ignored: Mapping[str, activity_store.IgnoredArtistUpdate],
    *,
    io: Workers,
    mbid: str | None = None,
) -> ArtistListing:
    """Every identified artist's update, or `mbid`'s alone, and where each goes
    by the settings in `cfg`: for the pages that list them, and for the pass
    that writes some without asking (#1382), so none can disagree.

    Raises `StoreUnavailableError` when what they're judged by can't be read."""
    listed = (
        inventory
        if mbid is None
        else replace(inventory, profiles=tuple(inventory.by_key.get(mbid, ())))
    )
    held = {
        key: digest
        for key, group in listed.by_key.items()
        if len(group) == 1 and (digest := group[0].biography_digest) is not None
    }
    stored = await work.store.cached_artists((p.mbid for p in listed.profiles if p.mbid), held=held)
    credits = await _artist_credits(work, listed.profiles, stored, io=io)
    new = await _new_nfos(work, listed, cfg.paths.music_dir, ignored, io=io)

    def judge() -> tuple[dict[str, owned.Significance | None], list[artist_updates.Waiting]]:
        def credited(key: str, digest: bytes) -> nfo_history.CreditedBiography | None:
            return credits.get((key, digest))

        # A new NFO's is about to be written without asking (#1186), so
        # there's nothing to review in it. Nor, for the moment before the list
        # is read again, in what has just been written (#1389): History has it
        # already, so only the file can say.
        filling = {waiting.path for waiting in new}
        waiting = artist_updates.waiting(listed, stored, ignored, credited=credited)
        filling |= {
            card.profile.path
            for card in waiting
            if nfo_history.bare(card.profile) and not _as_listed(card.profile)
        }
        reviewed = [p for p in listed.profiles if p.path not in filling]
        return artist_updates.by_artist(reviewed, stored, credited=credited), [
            card for card in waiting if card.profile.path not in filling
        ]

    levels, waiting = await io.run(judge)
    routed = [
        auto_apply.route_artist(card, cfg.gardener, carried=inventory.by_key) for card in waiting
    ]
    return ArtistListing(
        inventory,
        levels,
        artist_updates.muted(levels, stored, ignored),
        routed,
        gardener.artists_for_review(routed, cfg.gardener),
        stored,
        _filling(new),
    )


ArtistListingRead = Annotated[ArtistListing, Depends(_artist_listing)]


async def _queued_images(
    request: Request, listing: ArtistListingRead, ignored: ArtistBookmarks
) -> frozenset[str] | None:
    """The artists waiting for an image (#1303), by MBID, or None where the
    store can't say."""
    if listing.stored is None:
        return None
    async with _artist_runtime(request) as work:
        try:
            wanted = await _wanted_images(
                work,
                listing.inventory,
                request.app.state.cfg.paths.music_dir,
                ignored,
                io=work.io,
                checking=request.app.state.cfg.gardener.level != "off",
                stored=listing.stored,
                filling=listing.filling,
            )
        except activity_store.StoreUnavailableError:
            return None  # logged by the store
    return frozenset(mbid for mbid, w in wanted.items() if w.standing.queued)


async def _folder_ignores(request: Request) -> dict[str, str] | None:
    runner: ScanRunner = request.app.state.scan_runner
    try:
        return await runner.jobs.store.folder_ignores()
    except activity_store.StoreUnavailableError:
        return None  # Logged by the store. Disable this filter and its preference.


def _artists_view(
    albums: list[Album],
    page: int,
    q: str | None,
    *,
    listing: ArtistListing,
    ignored_artwork: Mapping[str, str] | None,
    queued_images: frozenset[str] | None,
    folder_ignores: dict[str, str] | None,
    root: Path,
    stored: artists.StoredRelease,
    nfo: str | None = None,
    artwork: str | None = None,
    album_filter: str | None = None,
    updates: str | None = None,
    new: bool = False,
    view: str = "list",
) -> dict[str, object]:
    return artists.page_vars(
        [a for a in albums if a.state in _TERMINAL_STATES],
        page,
        q,
        inventory=listing.inventory,
        stored=stored,
        nfo=nfo,
        artwork=artwork,
        album_filter=album_filter,
        updates=updates,
        update_levels=listing.levels,
        ignored_updates=listing.ignored,
        ignored_artwork=ignored_artwork,
        queued_images=queued_images,
        mismatches=None
        if folder_ignores is None
        else frozenset(
            key
            for key, folder in artist_folders.owned(albums, listing.inventory, root).items()
            if folder.mismatch and folder_ignores.get(key) != folder.evidence
        ),
        new=new,
        view=view,
        root=root,
    )


def _periodic_rescan_if_idle(
    sync_runner: SyncRunner, reconcile_runner: ReconcileRunner, scan_runner: ScanRunner
) -> None:
    """One tick of the hourly library rescan (#151) — unless something else is
    mid-flight.

    The watcher waits for the music dir to go quiet precisely so it can never
    scan mid-copy. A timer has no such instinct, and a rescan landing halfway
    through a sync would read a part-written album directory and hand it to
    `_announce_discoveries`, which would record Harmonist as having "started
    tracking" a folder that was still being written — a permanent feed entry
    about a transient. Reconcile is milder, since sidecar writes are atomic, but
    it is actively invalidating the snapshot the rescan would build.

    Skipping the tick is enough. Sync requests a scan when it finishes and
    reconciliation refreshes each album it changes.
    """
    if sync_runner.is_running or reconcile_runner.is_running:
        log.info("Skipping periodic rescan: sync or reconcile in progress")
        return
    scan_runner.request_quiet_rescan()


def _lyrics_check_if_idle(
    app: FastAPI,
    sync_runner: SyncRunner,
    reconcile_runner: ReconcileRunner,
    scan_runner: ScanRunner,
) -> None:
    routing: config_mod.GardenerConfig = app.state.cfg.gardener
    jobs = scan_runner.jobs

    def available() -> bool:
        return (
            routing.lyrics_background
            and app.state.cfg.gardener == routing
            and not sync_runner.is_running
            and not reconcile_runner.is_running
            and not jobs.writes.any_writing()
        )

    if (
        not available()
        or not scan_runner.has_completed()
        or scan_runner.status()["state"] == "scanning"
    ):
        return

    def allowed(album: Album) -> bool:
        # Settings itself can trigger a scan after this pass starts. The
        # runner checks the file revision. An unrelated refreshed observation
        # needn't interrupt discovery, but new work evidence can rule it out.
        current = scan_runner.current(album)
        return (
            available()
            and current is not None
            and (
                lyric_coverage.for_album(current).no_lyrics
                == lyric_coverage.for_album(album).no_lyrics
            )
        )

    async def run() -> None:
        if await jobs.read(
            lambda: lyrics_gardener.sweep(
                jobs,
                app.state.lrclib,
                scan_runner.albums(),
                routing,
                allowed=allowed,
            )
        ):
            scan_runner.lyrics_changed()

    jobs.start_async("lyrics-check", run)


def _acoustid_check_if_idle(
    app: FastAPI,
    sync_runner: SyncRunner,
    reconcile_runner: ReconcileRunner,
    scan_runner: ScanRunner,
) -> None:
    """The same opt-in and idle conditions apply before each lookup."""
    inspector: acoustid.Inspector | None = app.state.acoustid
    keys: config_mod.AcoustIDConfig = app.state.cfg.acoustid
    jobs = scan_runner.jobs

    def idle() -> bool:
        return (
            app.state.cfg.acoustid == keys
            and scan_runner.has_completed()
            and scan_runner.status()["state"] != "scanning"
            and not sync_runner.is_running
            and not reconcile_runner.is_running
            and not jobs.writes.any_writing()
        )

    if not keys.background_enabled or inspector is None or not idle():
        return

    async def run() -> None:
        await jobs.read(
            lambda: acoustid_gardener.sweep(
                jobs,
                inspector,
                scan_runner.albums(),
                keys,
                allowed=lambda album: idle() and scan_runner.current(album) is not None,
            )
        )

    jobs.start_async("acoustid-check", run)


def _artwork_check_if_idle(
    app: FastAPI,
    sync_runner: SyncRunner,
    reconcile_runner: ReconcileRunner,
    scan_runner: ScanRunner,
    *,
    check: bool = True,
) -> None:
    """CAA has its own job and due dates; explicit watches also opt in.

    A slow archive must not block the tag check. Startup only warms
    durable observations, including when background network checks are off.
    """
    if not scan_runner.has_completed():
        return
    if check and (
        sync_runner.is_running
        or reconcile_runner.is_running
        or (
            app.state.cfg.gardener.level == "off"
            and not any(artwork_watch.active(a.sidecar) for a in scan_runner.albums())
        )
    ):
        return

    async def run() -> None:
        albums = scan_runner.albums()
        await artwork_updates.warm_async(albums, scan_runner.jobs)
        if check:
            if app.state.cfg.gardener.level == "off":
                albums = [a for a in albums if artwork_watch.active(a.sidecar)]
            await artwork_updates.sweep(
                albums, archive=app.state.cover_archive, current=scan_runner.current
            )

    scan_runner.jobs.start_async("artwork-check", run)


UpdateCheckWait = Literal["off", "busy", "unscanned", "running"]


def _update_check_waiting(
    app: FastAPI,
    sync_runner: SyncRunner,
    reconcile_runner: ReconcileRunner,
    scan_runner: ScanRunner,
) -> UpdateCheckWait | None:
    """Why a pass would not start now, or None if it would — without starting one.

    The guards `_update_check_if_idle` applies, read-only, so the Settings page
    can say what the background check is doing (#623).
    """
    cfg: config_mod.Config = app.state.cfg
    if cfg.gardener.level == "off":
        return "off"
    if sync_runner.is_running or reconcile_runner.is_running:
        return "busy"
    if not scan_runner.has_completed():
        return "unscanned"
    if scan_runner.jobs.running("update-check"):
        return "running"
    return None


def _update_check_if_idle(
    app: FastAPI,
    sync_runner: SyncRunner,
    reconcile_runner: ReconcileRunner,
    scan_runner: ScanRunner,
) -> str | None:
    """The ten-minute tick: one gardener pass (#270), unless something with a
    better claim is running. Returns as `_start_filling_in` does; the tick
    discards it, since the log line beside each guard is its channel, and the
    Settings page states the same conditions through `_update_check_waiting`.

    The level decides only whether the pass goes on to the check. `off` means
    Harmonist hasn't been given the budget to go and look for itself, which
    isn't what filling in an NFO the user asked for is (#1186).

    `app` rather than the level itself, because the level moves at runtime
    (#312): `app.state.cfg` is re-read on every tick, so saving the setting
    takes effect on the next one instead of at the next restart. The runners are
    the same three objects for the life of the process, so they are passed."""
    return _start_filling_in(
        app,
        sync_runner,
        reconcile_runner,
        scan_runner,
        check=app.state.cfg.gardener.level != "off",
        fetch_images=True,
    )


def _start_filling_in(
    app: FastAPI,
    sync_runner: SyncRunner,
    reconcile_runner: ReconcileRunner,
    scan_runner: ScanRunner,
    *,
    check: bool,
    fetch_images: bool = False,
) -> str | None:
    """Start filling in the NFOs waiting for it (#1186), and go on to the
    routine update check where `check` says so. The two are one pass, so they
    never ask MusicBrainz at once. Returns `None` when a pass was started, and
    otherwise the reason it wasn't.

    `fetch_images` is the ten-minute tick's: between the two, it looks up the
    next few artists' images (#1303). A pass started any other way doesn't, or
    creating NFOs in quick succession would outrun the pacing.

    Its guards share one reason: the MusicBrainz rate limit is a single
    shared queue, and anything the user set in motion is waiting on it. A sync or
    a reconcile pass is spending it already, and the pass is in no hurry — its
    albums have been unasked-about for a week and ten more minutes change
    nothing.
    It skips the tick rather than deferring it, like the periodic rescan does,
    because the next one comes round soon and nothing is waiting on this one. The
    first scan is the same argument at startup: the pass reads
    `scan_runner.albums()`, which is empty until then, so an early tick would
    report a library of nothing. And a pass still running refuses a second on top
    of itself, which would ask about the same albums twice.

    The application owns an async pass, with native provider waits and bounded
    workers for file/SQLite work. Shutdown stops reads and drains completion.
    """
    cfg: config_mod.Config = app.state.cfg
    work: artist_work.ArtistWork | None = getattr(app.state, "artist_work", None)
    if work is None and not check:
        log.debug("Skipping update check: background update checks are off")
        return "background update checks are off"
    if sync_runner.is_running or reconcile_runner.is_running:
        # DEBUG since #349 shortened the tick to ten minutes: a long sync would
        # otherwise write this same line six times an hour for as long as it
        # ran, which is the noise that makes a log unread. Nothing is lost by
        # standing aside quietly — the user started the sync, and the Settings
        # page says the check is waiting for it.
        log.debug("Skipping update check: sync or reconcile in progress")
        return "a sync or reconcile is using the MusicBrainz budget"
    if not scan_runner.has_completed():
        # DEBUG for the same reason: the first scan of a large library outlasts
        # several ten-minute ticks, and "not scanned yet" during the first scan
        # is the expected state rather than news. The scan announces itself.
        log.debug("Skipping update check: the library has not been scanned yet")
        return "the library hasn't finished scanning yet"
    if scan_runner.jobs.running("update-check"):
        # INFO, so out of the Activity feed: filling in as many new NFOs as fit
        # in a pass can outlast the tick it started in, and nothing is wrong.
        log.info("Skipping update check: the previous pass is still running")
        return "a check is already running"

    async def _run() -> None:
        # Identified artists share the pass's queue and runtime. The job owner
        # reports unexpected failures through its off-loop Activity boundary.
        asking = _asking(cfg)
        new: list[gardener.NewNfo] = []
        if work is not None:
            new = await _waiting_new_nfos(work, scan_runner)
            await gardener.fill_new_nfos(
                gardener.new_nfos_due(new),
                jobs=scan_runner.jobs,
                read=partial(_read_for_new_nfo, work, scan_runner, asking),
                write=partial(_fill_new_nfo, work, scan_runner),
            )
            if fetch_images and not background.stopping():
                await _fetch_images(work, scan_runner, asking, checking=check)
        # The check follows even where MusicBrainz stopped answering, or one
        # artist it always fails on would hold the check up for good.
        if not check or background.stopping():
            return
        checked = await _artist_check(work, scan_runner, asking, new) if work is not None else None
        await gardener.sweep(scan_runner.albums(), jobs=scan_runner.jobs, artists=checked)

    if not scan_runner.jobs.start_async("update-check", _run):
        return "a check is already running or the application is stopping"
    return None


def _auto_apply_if_idle(
    app: FastAPI,
    sync_runner: SyncRunner,
    reconcile_runner: ReconcileRunner,
    scan_runner: ScanRunner,
) -> str | None:
    """Write the waiting updates the user trusts Harmonist with, tags (#273),
    artwork additions (#853) and artists' NFOs (#1381, #1382), unless something
    with a better claim is running. `None` when a pass was started, otherwise
    the reason it wasn't, as for `_update_check_if_idle`.

    Independent of the update check's level: that switch guards the MusicBrainz
    budget, and applying writes from stored releases and cached images, spending
    none of it. An update found by an album page or a Settings re-check is
    applied as one the check found is.

    Stands aside for a sync or a reconcile pass, which are rewriting sidecars and
    moving albums between states, and until the first scan: there is no library
    to apply to before it. The next tick, ten minutes on, is soon enough.
    """
    routing = app.state.cfg.gardener
    updates = not (
        routing.apply_up_to == routing.artwork_apply_up_to == routing.lyrics_apply_up_to == "none"
    )
    work: artist_work.ArtistWork | None = getattr(app.state, "artist_work", None)
    # An artist MusicBrainz has merged is written whatever is set (#1382), so
    # the artists are always looked at.
    if not updates and not app.state.cfg.artists.create_nfos and work is None:
        return "nothing is set to apply automatically"
    if sync_runner.is_running or reconcile_runner.is_running:
        log.debug("Skipping auto-apply: sync or reconcile in progress")
        return "a sync or reconcile is running"
    if not scan_runner.has_completed():
        log.debug("Skipping auto-apply: the library has not been scanned yet")
        return "the library hasn't finished scanning yet"

    async def _run() -> None:
        # An album's Ignore says nothing about an artist's NFO, so not being
        # able to read those stops only the albums' updates.
        ignored = await _apply_ignored_updates(scan_runner.jobs) if updates else None
        due = await _due_artists(work, app) if work is not None else []
        if ignored is not None or due:
            await auto_apply.apply_due(
                scan_runner.albums() if ignored is not None else [],
                app.state.cfg,
                app.state.tagger,
                ignored or {},
                io=scan_runner.jobs.io,
                write_io=scan_runner.jobs.write_io,
                artists=due,
                write_artist=partial(_write_due_artist, work, app) if work is not None else None,
            )
        if app.state.cfg.artists.create_nfos and not background.stopping():
            await _create_due_nfos(app)

    if not scan_runner.jobs.start_async("auto-apply", _run):
        return "an apply pass is running or the application is stopping"
    return None


def _history_kept(app: FastAPI) -> bool:
    """Whether History is the user's own. The stand-in for one that couldn't be
    opened starts empty, so it would say nobody had decided anything, and
    keeps nothing to undo with. Demo mode's is meant to be thrown away."""
    return app.state.cfg.demo_mode or activity_store.persistent()


async def _due_artists(work: artist_work.ArtistWork, app: FastAPI) -> list[artist_updates.Waiting]:
    """The artists' updates Harmonist may write without asking (#1382).

    None while what the user has ignored can't be read, since writing one would
    overrule them. Without a History of the user's own that's reported only
    where there's something to write."""
    scan_runner: ScanRunner = app.state.scan_runner
    if work.stopping:
        return []
    try:
        listing = await _list_artists(
            work,
            await scan_runner.nfo_inventory_async(work.io),
            app.state.cfg,
            await scan_runner.jobs.store.ignored_artist_updates(),
            io=work.io,
        )
        due = [card for card in listing.waiting or () if card.due is not None]
        if due and not _history_kept(app):
            raise activity_store.StoreUnavailableError("history is unavailable")
        return due
    except activity_store.StoreUnavailableError as error:
        await activity.log_async(
            scan_runner.jobs.store.events,
            partial(
                log.error,
                "Artist updates not applied: could not read which are ignored",
                exc_info=error,
            ),
        )
        return []


async def _write_due_artist(
    work: artist_work.ArtistWork, app: FastAPI, card: artist_updates.Waiting
) -> bool | str | None:
    """Write what `card` found due of one artist's update (#1382): True when
    written, why it's held when it can't be, None when there's nothing to write.

    Hundreds can be waiting, so where it goes is worked out again once the
    write is admitted: the file, MusicBrainz's answer, the settings, and what
    the user has ignored may each have changed. What's due then is written, and
    anything else is left for the next pass to judge afresh."""
    runner: ScanRunner = app.state.scan_runner
    profile = card.profile
    path, root = profile.path, runner.music_dir
    update = card.update

    async def apply() -> bool | None:
        nonlocal update
        listing = await _list_artists(
            work,
            await runner.nfo_inventory_async(work.write_io),
            app.state.cfg,
            await runner.jobs.store.ignored_artist_updates(),
            io=work.write_io,
            mbid=profile.mbid,
        )
        current = next((c for c in listing.waiting or () if c.profile.path == path), None)
        if current is None or current.due is None:
            return None
        now, update = current.profile, current.update
        data = await work.write_io.run(partial(_scanned_bytes, runner, now))
        if data is None:
            return None
        await _validated_artist_update(work, now, data, update.token)
        write = partial(
            _publish_artist_update, runner, root, now, data, current.due, "Updated automatically"
        )
        return await work.write_io.run(lambda: _serialized_artist(path, write)) or None

    async def complete() -> bool | str | None:
        try:
            return await apply()
        except activity_store.StoreUnavailableError, _UpdateMoved:
            return None  # the store logs its own, and the next pass looks again
        except _UpdateRefused as refused:
            if isinstance(
                refused.__cause__, nfo_writer.NfoChangedError | activity_store.StoreUnavailableError
            ):
                return None
            reason, level = refused.details, refused.level
        except Exception:
            # The runtime reports it, and the job it ends. Left to be tried
            # again, it would end every pass at the same file.
            auto_apply.hold_artist(path, update, "it couldn't be written")
            raise
        auto_apply.hold_artist(path, update, reason)
        await activity.record_async(
            work.store.events,
            f"Artist update not applied: {reason}",
            level,
            artist_id=profile.key,
            artist_label=card.label,
        )
        return reason

    return await _pass_write(work, path, complete)


def _start_bulk_apply(app: FastAPI, chosen: Mapping[str, str | None]) -> str | None:
    """Write the Inbox updates the user selected (#814), in the background.
    `None` when the pass was started, otherwise why not.

    Stands aside as the auto-apply pass does, for a sync or reconcile and until
    the first scan, and for a pass already writing. Unlike that pass it says so
    to the user, who pressed the button and can press it again.
    """
    state = app.state
    if state.sync_runner.is_running or state.reconcile_runner.is_running:
        return "A sync or reconcile is running"
    if not state.scan_runner.has_completed():
        return "The library hasn't finished scanning yet"
    scan_runner = state.scan_runner
    # Claimed here rather than in the task, so the Inbox this response
    # refreshes already shows the selection queued.
    with album_writes.using(scan_runner.jobs.writes):
        todo = auto_apply.claim(scan_runner.albums(), chosen)
    if todo is None:
        return "Updates are already being applied"

    async def _run() -> None:
        try:
            ignored = await _apply_ignored_updates(scan_runner.jobs)
        except BaseException:
            # The pass has not entered its cleanup scope yet.
            auto_apply.release_claim()
            raise
        if ignored is None:
            auto_apply.release_claim()
            return
        await auto_apply.write_claimed(
            todo,
            chosen,
            state.cfg,
            state.tagger,
            ignored,
            io=scan_runner.jobs.io,
            write_io=scan_runner.jobs.write_io,
        )

    return _submit_async_apply_pass(scan_runner.jobs, "bulk-apply", _run, auto_apply.release_claim)


def _start_bulk_artwork_apply(app: FastAPI, chosen: Mapping[str, str]) -> str | None:
    """Write the Inbox artwork updates the user selected (#859), in the
    background, standing aside as `_start_bulk_apply` does. `None` when the pass
    was started, otherwise why not."""
    state = app.state
    if state.sync_runner.is_running or state.reconcile_runner.is_running:
        return "A sync or reconcile is running"
    if not state.scan_runner.has_completed():
        return "The library hasn't finished scanning yet"
    scan_runner = state.scan_runner
    # Claimed here rather than in the task, so the Inbox this response
    # refreshes already shows the selection queued.
    with album_writes.using(scan_runner.jobs.writes):
        todo = auto_apply.claim_artwork(scan_runner.albums(), chosen)
    if todo is None:
        return "Updates are already being applied"

    async def _run() -> None:
        await auto_apply.write_claimed_artwork(
            todo,
            chosen,
            state.cfg,
            io=scan_runner.jobs.io,
            write_io=scan_runner.jobs.write_io,
        )

    return _submit_async_apply_pass(
        scan_runner.jobs, "bulk-artwork-apply", _run, auto_apply.release_artwork_claim
    )


def _start_lyrics_review(
    app: FastAPI, chosen: Mapping[str, str], *, keep: bool, timing: bool
) -> str | None:
    state = app.state
    runner: ScanRunner = state.scan_runner
    if state.sync_runner.is_running or state.reconcile_runner.is_running:
        return "A sync or reconcile is running"
    if not runner.has_completed():
        return "The library hasn't finished scanning yet"
    if not keep and not state.cfg.demo_mode and not activity_store.persistent():
        return "History is unavailable. Nothing applied."
    albums = [a for a in runner.albums() if a.id in chosen and a.state in _TERMINAL_STATES]
    if len(albums) != len(chosen):
        return "The selection changed. Review the current albums."
    with album_writes.using(runner.jobs.writes):
        todo = auto_apply.claim_lyrics(albums, chosen)
    if todo is None:
        return "Updates are already being applied"

    async def review(album: Album, jobs: background.Jobs) -> bool:
        def current() -> Album | None:
            if not state.cfg.gardener.lyrics_background:
                return None
            return runner.current(album)

        return await lyrics_gardener.review(
            jobs, state.lrclib, album, chosen[album.id], current=current
        )

    async def run() -> None:
        await auto_apply.write_claimed_lyrics(
            todo, chosen, runner.jobs, keep=keep, timing=review if timing else None
        )

    return _submit_async_apply_pass(
        runner.jobs,
        "lyrics-timing" if timing else "lyrics-cleanup",
        run,
        auto_apply.release_lyrics_claim,
    )


def _start_bulk_artist_apply(app: FastAPI, chosen: Mapping[str, str]) -> str | None:
    """Write the Inbox artist updates the user selected (#1078), in the
    background, standing aside as `_start_bulk_apply` does and sharing its
    pass, so one pass runs at a time. `None` when the pass was started,
    otherwise why not.

    Each file is found by the key its card named it with, among the NFOs the
    last scan read; one gone since is left out, as an album gone since is.
    The writes go through the application's artist runtime."""
    state = app.state
    if state.sync_runner.is_running or state.reconcile_runner.is_running:
        return "A sync or reconcile is running"
    scan_runner: ScanRunner = state.scan_runner
    if not scan_runner.has_completed():
        return "The library hasn't finished scanning yet"
    work: artist_work.ArtistWork | None = getattr(state, "artist_work", None)
    if work is None:
        return "Harmonist is starting or stopping"
    inventory = (
        scan_runner.nfo_inventory() if scan_runner.is_engaged() else scan_runner.scan_nfos_now()
    )
    todo = [
        auto_apply.ChosenArtist(file_key, profile, chosen[file_key])
        for profile in inventory.profiles
        if profile.mbid is not None
        and (file_key := id_registry.get_or_mint(profile.path)) in chosen
    ]
    # Claimed here rather than in the task, so the Inbox this response
    # refreshes already shows the selection queued.
    with album_writes.using(scan_runner.jobs.writes):
        if not auto_apply.claim_artists(c.file_key for c in todo):
            return "Updates are already being applied"
    write = _artist_selection_writer(work, state.cfg.paths.music_dir, scan_runner)

    async def _run() -> None:
        await auto_apply.write_claimed_artists(todo, write)

    return _submit_async_apply_pass(
        scan_runner.jobs, "bulk-artist-apply", _run, auto_apply.release_artist_claim
    )


def _start_bulk_nfo_create(app: FastAPI, chosen: Sequence[auto_apply.ChosenNfo]) -> str | None:
    """Create the NFOs of the Inbox artists the user selected (#1186), in the
    background, sharing the pass that applies updates: nothing is asked of
    MusicBrainz, so it's as quick. Filling them in then starts at once rather
    than at the next tick. `None` when the pass was started, otherwise why
    not, as `_start_bulk_artist_apply` says."""
    state = app.state
    if state.sync_runner.is_running or state.reconcile_runner.is_running:
        return "A sync or reconcile is running"
    scan_runner: ScanRunner = state.scan_runner
    if not scan_runner.has_completed():
        return "The library hasn't finished scanning yet"
    work: artist_work.ArtistWork | None = getattr(state, "artist_work", None)
    if work is None:
        return "Harmonist is starting or stopping"
    with album_writes.using(scan_runner.jobs.writes):
        if not auto_apply.claim_artists(c.queue_key for c in chosen):
            return "Updates are already being applied"

    async def _run() -> None:
        await _create_claimed_nfos(app, chosen, partial(_create_chosen_nfo, work, app))

    return _submit_async_apply_pass(
        scan_runner.jobs, "bulk-nfo-create", _run, auto_apply.release_artist_claim
    )


async def _create_claimed_nfos(
    app: FastAPI,
    chosen: Sequence[auto_apply.ChosenNfo],
    create: Callable[[auto_apply.ChosenNfo], Awaitable[bool | str | None]],
) -> None:
    """Create the NFOs a pass has claimed, and start filling them in at once
    rather than at the next tick."""
    state = app.state
    result = await auto_apply.create_claimed_nfos(chosen, create)
    if result.applied and not background.stopping():
        # The tick's own guards decide; a refusal leaves them to the next
        # tick, and its log line says why.
        _start_filling_in(
            app, state.sync_runner, state.reconcile_runner, state.scan_runner, check=False
        )


async def _create_due_nfos(app: FastAPI) -> None:
    """Create the NFOs Harmonist may without asking (#1381): for the artists
    the Inbox would offer, except those it's held back from.

    Nothing is created while who has been left without one, or has had one
    before, can't be read: each is a decision this would overrule. That's
    reported only when there's someone to create one for."""
    scan_runner: ScanRunner = app.state.scan_runner
    jobs = scan_runner.jobs
    work: artist_work.ArtistWork | None = getattr(app.state, "artist_work", None)
    if work is None:
        return
    root: Path = app.state.cfg.paths.music_dir
    inventory = await scan_runner.nfo_inventory_async(work.io)
    cards = await work.io.run(
        lambda: artists.without_nfo(_library_albums(app), inventory, root, frozenset())
    )
    if not cards:
        return

    async def kept_from() -> tuple[Container[str], Container[str]]:
        if not _history_kept(app):
            raise activity_store.StoreUnavailableError("history is unavailable")
        return await jobs.store.artists_left(), await jobs.store.nfos_created()

    async def create(chosen: auto_apply.ChosenNfo) -> bool | str | None:
        # Hundreds can be waiting, so the user can leave this one, or turn
        # the setting off, while the ones before it are written.
        if not app.state.cfg.artists.create_nfos:
            return None
        left, created = await kept_from()
        if chosen.key in left or chosen.key in created:
            return None
        return await _create_chosen_nfo(work, app, chosen, asked=False)

    try:
        left, created = await kept_from()
        due = [
            auto_apply.ChosenNfo(card.artist.key, card.artist.name, card.token)
            for card in cards
            if card.artist.key not in left and auto_apply.nfo_held_reason(card, created) is None
        ]
        if not due:
            return
        with album_writes.using(jobs.writes):
            if not auto_apply.claim_artists(c.queue_key for c in due):
                return
        await _create_claimed_nfos(app, due, create)
    except activity_store.StoreUnavailableError as error:
        await activity.log_async(
            jobs.store.events,
            partial(
                log.error,
                "Artist NFOs not created: could not read which artists to leave without one",
                exc_info=error,
            ),
        )


async def _create_chosen_nfo(
    work: artist_work.ArtistWork,
    app: FastAPI,
    chosen: auto_apply.ChosenNfo,
    *,
    asked: bool = True,
) -> bool | str | None:
    """Create one artist's NFO (#1186), holding their name and MBID as the
    Library albums' tags credit them, and nothing asked of anyone.

    Its place is worked out again first, from the scan as it is now. Where it
    isn't the folder the card showed, or there's no place any more, nothing is
    written, and Activity says why: True when created, otherwise the reason.
    Creating it takes back leaving the artist without one.

    Where nobody asked for this one (#1381, `asked` False), there's no card to
    answer to: a place that has changed is None, for the next pass to judge
    afresh. One that can't be written is held, so it isn't tried again."""
    runner: ScanRunner = app.state.scan_runner
    root: Path = app.state.cfg.paths.music_dir

    async def failed(reason: str, level: Level = Level.WARNING) -> str:
        await activity.record_async(
            work.store.events,
            f"NFO not created — {reason}",
            level,
            artist_id=chosen.key,
            artist_label=chosen.label,
        )
        return reason

    async def refused(reason: str) -> str | None:
        return await failed(reason) if asked else None

    if work.stopping:
        # Its pools close with it; the pass ends here, as a write refused
        # by the runtime ends it.
        raise background.Stopped
    inventory = await runner.nfo_inventory_async(work.io)

    def find() -> tuple[artists.Artist | None, artists.NfoPlace | None]:
        eligible = [a for a in _library_albums(app) if a.state in _TERMINAL_STATES]
        index = artists.build_index(eligible, inventory)
        artist = next((a for a in index if a.key == chosen.key), None)
        return artist, artists.nfo_places(index, inventory, root).get(chosen.key)

    artist, place = await work.io.run(find)
    if artist is None or artist.mbid is None:
        return await refused("no Library album credits this artist any more")
    if place is None:
        return await refused("this artist has an NFO already")
    if place.folder is None:
        return await refused(place.why_not)
    if artists.place_token(place.folder) != chosen.token:
        rel = _relative_path(place.folder, root)
        return await refused(f"its folder is now {rel}, not the one its card showed")
    path = place.folder / "artist.nfo"
    mbid = artist.mbid
    wanted: dict[str, str | None] = {"name": artist.name, "musicbrainzartistid": mbid}

    def create() -> nfo_history.Written:
        return nfo_history.create(path, root=root, key=chosen.key, wanted=wanted)

    def recorded(written: nfo_history.Written) -> None:
        failures = [written.history_error] if written.history_error else []
        _record_artist_written(
            runner,
            written,
            path,
            "Created NFO",
            _filled_details(_relative_path(path, root), written, failures),
            Level.WARNING if failures else Level.INFO,
        )
        try:
            activity_store.take_back_left(mbid)
        except activity_store.StoreUnavailableError:
            # Logged by the store. The artist now has an NFO, so being left
            # without one hides nothing while it's there.
            pass

    async def complete() -> bool | str | None:
        try:
            written = await work.write_io.run(lambda: _serialized_artist(path, create))
        except nfo_writer.NfoExistsError:
            await work.write_io.run(partial(runner.refresh_nfo, path))
            return await refused(f"{_relative_path(path, root)} is there already")
        except nfo_writer.NfoWriteError as exc:
            if not asked:
                auto_apply.hold_nfo(chosen, str(exc))
            return await failed(str(exc), Level.ERROR)
        await work.write_io.run(partial(recorded, written))
        return True

    return await _pass_write(work, path, complete)


def _submit_async_apply_pass(
    jobs: background.Jobs,
    name: str,
    fn: Callable[[], Coroutine[Any, Any, None]],
    release: Callable[[], None],
) -> str | None:
    action_id = activity_store.current_action()

    async def run() -> None:
        with activity_store.continued(action_id):
            await fn()

    accepted = False
    try:
        accepted = jobs.start_async(name, run)
        return None if accepted else "the application is stopping or its job queue is full"
    finally:
        if not accepted:
            with album_writes.using(jobs.writes):
                release()


async def _start_confirm_write(
    app: FastAPI,
    album: Album,
    folders: Sequence[Path],
    added: Sequence[Album],
    write: Callable[[], Coroutine[Any, Any, tagger_mod.TaggingOutcome]],
    *,
    mbid: str,
    how: str | None,
) -> str | None:
    """Write a confirmed review in the background (#1053). `None` when the
    write was started, otherwise why not.

    The review has been checked by now (`retag.check_review`), so nothing is
    left for the user to decide and the request answers at once. Written within
    the request, a three-disc album on a NAS took over a minute: long enough for
    a reverse proxy to give up and leave the review stranded, modal, while the
    server finished. The write keeps the request's action, as an accepted write
    does (docs/design/history.md), and reports its outcome where the other
    background writes report theirs: Activity, and the status bar's closing line.

    Holds every folder it writes (`album_writes`), so a second confirm of the
    album, or of a folder the review added to it, is refused until it ends.
    """
    action_id = activity_store.current_action()
    jobs: background.Jobs = app.state.scan_runner.jobs
    _, label = await jobs.io.run(partial(_live_album_ref, album))

    async def _run() -> None:
        with activity_store.continued(action_id), progress.job("Matching", total=1) as job:
            job.item = label
            await _write_confirmed(app, album, folders, added, write, job, mbid=mbid, how=how)

    return await jobs.start_write_async(folders, _run)


async def _write_confirmed(
    app: FastAPI,
    album: Album,
    folders: Sequence[Path],
    added: Sequence[Album],
    write: Callable[[], Coroutine[Any, Any, tagger_mod.TaggingOutcome]],
    job: progress.Job,
    *,
    mbid: str,
    how: str | None,
) -> None:
    """`_start_confirm_write`'s owned async preparation, write and completion."""
    outcome: tagger_mod.TaggingOutcome | None = None
    failure: tuple[str, str, Level] | None = None
    try:
        outcome = await write()
    except (retag_mod.ConfirmationChanged, track_assignment.AssignmentChanged) as e:
        # The review was checked when it was confirmed. This is what changed
        # since, and nothing was written.
        log.warning("could not apply reviewed changes: %s", e, extra=_LOG_ONLY)
        failure = ("Not matched", str(e), Level.WARNING)
    except Exception as e:
        # Per-album boundary. The write is the user's work, so its failure is
        # reported in Activity and the status bar rather than ending with the
        # thread; the traceback stays in the log, out of the feed.
        log.exception("confirmation tagging failed", extra=_LOG_ONLY)
        failure = ("Tagging failed", str(e), Level.ERROR)
    jobs: background.Jobs = app.state.scan_runner.jobs
    # Refreshed whatever happened: a failure can leave some files written.
    await album_writes.publish_async(jobs.write_io)
    current = await jobs.write_io.run(
        lambda: next((a for a in _library_albums(app) if album.path in a.folders), None)
    )
    album_id, label = await jobs.write_io.run(partial(_live_album_ref, album))
    if failure is None:
        assert outcome is not None
        if current is not None:
            # Confirmation can change the album's canonical id; links to the old
            # one, and to each folder the review added, lead to the album now.
            if current.id != album_id:
                await jobs.store.events.record_alias(
                    activity_store.AliasWrite(album.id, current.id)
                )
            for part in added:
                if part.id != current.id:
                    await jobs.store.events.record_alias(
                        activity_store.AliasWrite(part.id, current.id)
                    )
        incomplete = current is not None and current.state == AlbumState.INCOMPLETE
        verb = "Matched as incomplete" if incomplete else "Matched"
        release = await mb_cache.stored_release_async(mbid, jobs.store)
        details = _confirmed_details(mbid, how, outcome, stored=lambda _: release)
        level = Level.INFO
    else:
        verb, details, level = failure
    await activity.record_async(
        jobs.store.events, f"{verb} — {details}", level, album_id=album_id, album_label=label
    )
    job.closing_verb = verb
    job.closing = f"{label} — {details}"
    job.closing_level = level
    job.advance()


@dataclass(frozen=True)
class _AlbumOutcome:
    verb: str
    details: str | None = None
    level: Level = Level.INFO
    record: bool = True


async def _accept_album_write_async(
    request: Request,
    album: Album,
    label: str,
    write: Callable[[], Awaitable[_AlbumOutcome]],
    *,
    refusal_target: str | None = None,
) -> Response:
    """Accept awaited validation and file work through the recorded outcome."""
    app = request.app
    jobs: background.Jobs = app.state.scan_runner.jobs
    action_id = activity_store.current_action()

    async def complete() -> None:
        with (
            activity_store.continued(action_id),
            progress.job(label, total=1, foreground=True) as job,
        ):
            job.item = album.label
            try:
                outcome = await write()
            except (
                retag_mod.ConfirmationChanged,
                track_assignment.AssignmentChanged,
                tagger_mod.ArtworkChangedError,
                lyric_choices.Stale,
            ) as error:
                log.warning("album write refused: %s", error, extra=_LOG_ONLY)
                outcome = _AlbumOutcome("Not applied", str(error), Level.WARNING)
            except Exception as error:
                # Accepted-operation boundary: report even if the page vanished.
                log.exception("album write failed", extra=_LOG_ONLY)
                outcome = _AlbumOutcome("Write failed", str(error), Level.ERROR)

            await album_writes.publish_async(jobs.write_io)
            album_id, current_label = await jobs.write_io.run(partial(_live_album_ref, album))
            if outcome.record:
                message = outcome.verb
                if outcome.details:
                    message += f" — {outcome.details}"
                await activity.record_async(
                    jobs.store.events,
                    message,
                    outcome.level,
                    album_id=album_id,
                    album_label=current_label,
                )
            job.closing_verb = outcome.verb
            job.closing = (
                f"{current_label} — {outcome.details}" if outcome.details else current_label
            )
            job.closing_level = outcome.level
            job.advance()

    reason = await jobs.start_write_async(album.folders, complete)
    request.state.skip_rescan = True
    if reason is not None:
        response = _flash_response(
            "Not started",
            reason,
            level=Level.WARNING,
            tasks_changed=False,
            album=album,
            record_activity=False,
        )
        if refusal_target is not None:
            response.headers["HX-Retarget"] = refusal_target
        return response
    return _flash_response(
        label,
        tasks_changed=False,
        album=album,
        record_activity=False,
        extra_triggers={"album-write-accepted": {"album_id": album.id}},
    )


type _AsyncMutation = Callable[..., Coroutine[Any, Any, Response]]
type _Mutation = Callable[..., Response] | _AsyncMutation


def _is_async_mutation(fn: _Mutation) -> TypeIs[_AsyncMutation]:
    # inspect's type guard loses the response type and doesn't narrow the sync branch.
    return iscoroutinefunction(fn)


def _album_mutation(fn: _Mutation) -> _AsyncMutation:
    """Await admission, then own a complete album action through publication.

    Synchronous bodies are bounded file adapters. Async bodies await evidence
    and dispatch their local steps without relinquishing the reservation.
    """
    parameters = signature(fn)

    @wraps(fn)
    async def guarded(*args: Any, **kwargs: Any) -> Response:
        values = parameters.bind(*args, **kwargs).arguments
        request: Request = values["request"]
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = (
            await jobs.io.run(lambda: _find_album(request, values["album_id"]))
            if "album_id" in values
            else None
        )
        folders = album.folders if album is not None else [request.app.state.cfg.paths.music_dir]

        async def complete() -> Response:
            if _is_async_mutation(fn):
                return await fn(*args, **kwargs)
            return await jobs.write_io.run(lambda: fn(*args, **kwargs))

        try:
            reservation = await jobs.writes.reserve_async(folders, jobs.io, interactive=True)
        except album_writes.Busy as error:
            request.state.skip_rescan = True
            return _flash_response(
                "Not started",
                str(error),
                level=Level.WARNING,
                tasks_changed=False,
                album=album,
                record_activity=False,
            )
        return await reservation.run_complete_async(complete, jobs.write_io)

    return guarded


def _retag_details(outcome: tagger_mod.TaggingOutcome, accept_short: bool) -> str | None:
    art = outcome.artwork
    parts = [
        *(["now listed as incomplete"] if accept_short else []),
        *(
            ["could not prepare artwork — images left alone; check file permissions and retry"]
            if outcome.artwork_unavailable
            else []
        ),
        *(
            ["artwork left alone — it changed after the page showed it"]
            if outcome.artwork_withheld
            else []
        ),
        *(
            [f"artwork written to {art.changed} file{'s' if art.changed != 1 else ''}"]
            if art.changed
            else []
        ),
        *([f"left alone, changed since: {', '.join(art.stale)}"] if art.stale else []),
        *([f"not replaced, no copy could be kept: {', '.join(art.unkept)}"] if art.unkept else []),
        *([f"could not be written: {', '.join(art.failed)}"] if art.failed else []),
    ]
    return ", ".join(parts) or None


def _confirmed_details(
    mbid: str,
    how: str | None,
    outcome: tagger_mod.TaggingOutcome,
    *,
    stored: artists.StoredRelease | None = None,
) -> str:
    """What a confirmed review's write did: which release and how it was found
    (#639), and whatever happened to the tags and artwork the user would not
    otherwise know."""
    details = [_matched_detail(mbid, how, stored=stored)]
    if not outcome.tags_changed:
        details.append("tags already matched")
    if outcome.artwork_withheld:
        details.append(
            "artwork changed since the preview and was left alone; review it on the album page"
        )
    if outcome.artwork_unavailable:
        details.append("could not prepare artwork; images left alone")
    if outcome.artwork.changed:
        details.append(f"artwork written to {outcome.artwork.changed} files")
    if outcome.artwork.failed:
        details.append("artwork could not be written: " + ", ".join(outcome.artwork.failed))
    if outcome.artwork.unkept:
        details.append(
            "artwork not replaced, no backup could be kept: " + ", ".join(outcome.artwork.unkept)
        )
    if outcome.artwork.stale:
        details.append("artwork left alone, changed since: " + ", ".join(outcome.artwork.stale))
    return "; ".join(details)


def _start_flag_warm_up(scan_runner: ScanRunner) -> None:
    """Rebuild the update-available flags once the library snapshot exists (#287).

    The flags live in process memory, so a restart leaves the Library's "Update
    available" filter reading zero until something looks at each album again.
    `gardener.warm_from_cache_async` refills it from stored MusicBrainz payloads and
    the files on disk, spending **no** MusicBrainz requests.

    The owned async pass dispatches file reads to bounded workers and awaits
    storage separately. The scan can complete before this pass finishes.

    The app owns the pass through shutdown. It stops between albums, after
    the current file read and its publication have completed.
    """

    async def _run() -> None:
        try:
            ignored = await _ignored_updates(scan_runner.jobs)
            await gardener.warm_from_cache_async(
                scan_runner.albums(), scan_runner.jobs, ignored=ignored, held=auto_apply.is_held
            )
        except background.Stopped:
            # Jobs handles shutdown of a passive read without reporting a failure.
            raise
        except Exception as error:
            # Boundary catch: one unforeseen failure in a background hint must
            # not take down the thread silently. Loud, because nobody is
            # watching — the visible symptom would otherwise be a filter that
            # is simply emptier than it should be, which reads as "no updates".
            await activity.log_async(
                scan_runner.jobs.store.events,
                partial(log.error, "update-available warm-up failed", exc_info=error),
            )

    scan_runner.jobs.start_async("flag-warmup", _run)


def _start_rebuilt_recheck(scan_runner: ScanRunner, albums: list[Album]) -> None:
    """Re-judge the update flags of albums a scan just rebuilt (#758).

    The warm-up covers the first scan; this covers every publish after it, for
    only the albums it rebuilt — on an hourly rescan of an untouched library,
    none, and no job is started. Like the warm-up, the async pass awaits storage
    and dispatches file work, coalescing repeat requests for the same local copies.
    """

    scan_runner.queue_rechecks(albums)

    async def _run() -> None:
        try:
            await gardener.recheck_rebuilt_async(scan_runner.take_rechecks(), scan_runner.jobs)
        except background.Stopped:
            raise
        except Exception as error:
            # Boundary catch, as for the warm-up: a background hint must not die
            # silently, and its symptom would be albums quietly missing from the
            # Library's filter and the Inbox, which reads as "no updates".
            await activity.log_async(
                scan_runner.jobs.store.events,
                partial(
                    log.error, "update-available re-check after a rescan failed", exc_info=error
                ),
            )

    scan_runner.jobs.start_async("flag-rebuilt", _run, repeat=True)


def _start_settings_recheck(
    scan_runner: ScanRunner,
    before: TaggingChoices,
    after: TaggingChoices,
    then: Callable[[], object] | None = None,
) -> None:
    """Re-judge the albums a change to the spelling settings can move (#685, #678).

    The Library follows the setting without anyone opening the albums: an album
    whose tags the new setting would rewrite gains a Settings update, and one
    it no longer would loses it. Like the warm-up, the owned async pass awaits
    storage separately from its bounded file work.

    `then` runs once the re-check is done, so the updates it found can be
    applied straight away when the user trusts Harmonist with them (#273).

    Not before the first scan has finished: there are no albums to re-judge
    yet, and the warm-up that scan triggers already reads the new setting.
    `then` still runs, since it was not waiting on this re-check alone and can
    judge for itself whether there is anything to do.
    """
    if not scan_runner.has_completed():
        if then is not None:
            then()
        return

    async def _run() -> None:
        try:
            await gardener.recheck_for_settings_async(
                scan_runner.albums(), before, after, scan_runner.jobs
            )
        except background.Stopped:
            raise
        except Exception as error:
            # Boundary catch, as for the warm-up: a background hint must not die
            # silently, and the symptom would otherwise be a filter that still
            # describes the setting the user just changed.
            await activity.log_async(
                scan_runner.jobs.store.events,
                partial(
                    log.error,
                    "update-available re-check after a settings change failed",
                    exc_info=error,
                ),
            )
            return
        # A pass stopped between albums can also return normally.
        if then is not None and not background.stopping():
            then()

    # Retain every affected local copy when settings changes overlap. The
    # normal settings pass remains selective; its coalesced successor judges
    # current cached inputs for the accumulated copies.
    if not scan_runner.jobs.start_async("flag-recheck", _run) and not background.stopping():
        _start_rebuilt_recheck(scan_runner, scan_runner.albums())


async def _refreshed_from_disk_async(request: Request, album: Album) -> Album:
    """Refresh one album using awaited cache evidence and bounded file reads."""
    runner: ScanRunner = request.app.state.scan_runner
    if not runner.is_engaged():
        return album
    known = album.paths or (album.path,)
    await runner.refresh_album_async(known)
    return next(
        (a for a in runner.albums() if any(p in known for p in (a.paths or (a.path,)))),
        album,
    )


def _snapshot_album(albums: list[Album], album_id: str) -> Album | None:
    """Resolve current identities and registry IDs without database or file I/O."""
    for a in albums:
        if a.id == album_id:
            return a
    # A link written when this release was on disk once, and holding its bare
    # MBID (#424). One copy left → it is unambiguously what the link meant.
    # Several → say so, rather than opening whichever comes first: which copy
    # a re-tag or a re-download acts on is not a coin to toss.
    copies = [a for a in albums if a.sidecar and a.sidecar.mb_release_id == album_id]
    if len(copies) == 1:
        return copies[0]
    if copies:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"this release is in your library {len(copies)} times "
            f"({', '.join(sorted(a.path.name for a in copies))}) — open the copy you "
            "mean from the Library, where each has its own tile",
        )
    # Race fallback: the rendered page may hold the pre-sidecar id of an album
    # whose canonical id has since changed (auto-reconcile beat the user). That
    # id derives from the album's path, so re-derive it for each album on disk
    # and see which one matches.
    legacy_path = id_registry.path_for(album_id, [a.path for a in albums])
    if legacy_path is not None:
        for a in albums:
            if a.path == legacy_path:
                return a
    return None


@dataclass
class _AlbumRouting:
    """Request-local evidence; every use still checks the current scan snapshot."""

    requested_id: str
    target_id: str
    album: Album | None = None
    error: HTTPException | None = None


async def _prepare_album_routing(request: Request, album_id: str) -> str:
    jobs: background.Jobs = request.app.state.scan_runner.jobs
    routing = _AlbumRouting(album_id, album_id)
    request.state.album_routing = routing

    def snapshot() -> tuple[list[Album], Album | None]:
        albums = _albums(request)
        return albums, _snapshot_album(albums, album_id)

    try:
        # Production reads a published in-memory snapshot. Only the standalone
        # fallback (no scanner lifespan) walks files and needs a worker.
        albums, routing.album = (
            snapshot()
            if request.app.state.scan_runner.is_engaged()
            else await jobs.io.run(snapshot)
        )
    except HTTPException as exc:
        # Defer the conflict to the consumer, as with an unavailable alias read:
        # the legacy Inbox link and re-download page have their own fallbacks.
        routing.error = exc
        return album_id
    if routing.album is not None or redownloads.for_album(album_id) is not None:
        return album_id
    try:
        routing.target_id = await jobs.store.resolve_alias(album_id) or album_id
        # The target may have moved again during the await. The earlier
        # snapshot can establish its folder; _find_album checks that folder
        # against current evidence rather than returning this older Album.
        routing.album = next((a for a in albums if a.id == routing.target_id), None)
    except activity_store.StoreUnavailableError as exc:
        routing.error = HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "can't resolve this link right now — the history store is unavailable. "
            "The album may still be in your library; try the Library tab.",
        )
        routing.error.__cause__ = exc
    return album_id


async def _album_route_id(request: Request, album_id: str) -> str:
    return await _prepare_album_routing(request, album_id)


async def _form_album_route_id(request: Request, album_id: str = Form(...)) -> str:
    return await _prepare_album_routing(request, album_id)


async def _legacy_album_route_id(request: Request, album: str | None = None) -> str | None:
    if album:
        await _prepare_album_routing(request, album)
    return album


AlbumRouteId = Annotated[str, Depends(_album_route_id)]
FormAlbumRouteId = Annotated[str, Depends(_form_album_route_id)]
LegacyAlbumRouteId = Annotated[str | None, Depends(_legacy_album_route_id)]


def _find_album(request: Request, album_id: str) -> Album:
    """Recheck current evidence using the request's already-awaited alias read.

    Async route dependencies prepare the fallback before any file/write worker
    starts. Remember only an album observed within this request, so a later
    refresh can follow that same folder when a write changes its identity. Never
    return the remembered object: it may be stale or have left the library.
    """
    albums = _albums(request)
    routing: _AlbumRouting | None = getattr(request.state, "album_routing", None)
    album = _snapshot_album(albums, album_id)
    if album is None:
        if routing is None or routing.requested_id != album_id:
            raise RuntimeError("album routing was not prepared")
        if routing.error is not None:
            raise routing.error
        if routing.target_id != album_id:
            album = _snapshot_album(albums, routing.target_id)
        if album is None and routing.album is not None:
            folders = routing.album.folders
            matches = [a for a in albums if any(p in folders for p in a.folders)]
            if len(matches) == 1:
                album = matches[0]
    if album is not None:
        if routing is not None:
            routing.album = album
        return album
    raise HTTPException(status.HTTP_404_NOT_FOUND, f"album {album_id} not found")


async def _redownloading_page(
    request: Request, entry: redownloads.PendingRedownload, back_to: dict[str, Any]
) -> Response:
    """The page of an album that is off disk while it is fetched again (#1003).

    There are no files to describe, so it is what is known without them: the
    re-download, drawn as the Inbox draws it, and the album's history, which is
    where the archive was recorded.
    """
    history: list[activity_store.StoredEvent] = []
    history_unavailable = False
    jobs: background.Jobs = request.app.state.scan_runner.jobs
    try:
        history = (await jobs.store.album_history(entry.album_id, with_detail=False)).events
    except activity_store.StoreUnavailableError:
        history_unavailable = True  # already logged with a traceback in the store

    def render() -> Response:
        return _templates(request).TemplateResponse(
            request,
            "album_redownloading.html",
            _ctx(
                request,
                awaited=entry,
                redownloading=[entry],
                sync=request.app.state.sync_runner.status(),
                history=history,
                history_unavailable=history_unavailable,
                **back_to,
            ),
        )

    return await jobs.io.run(render)


def _awaited_redownload(
    request: Request, album_id: str
) -> tuple[redownloads.PendingRedownload, Album | None] | None:
    """The re-download this album's page is waiting on, and the album that has
    come back for it once there is one (#1003). None when the id awaits nothing.

    Asked before `_find_album`, which has no answer for an album that is off
    disk and would give a stale one from a snapshot taken before the archive.
    `library_index` is the test of the purchase being on disk again, as it is
    for the Inbox card: Re-download takes the purchase out of it as it deletes
    the folders, and the sidecar the download writes puts it back. The album
    itself then comes from the snapshot, so the page waits for the scan that
    has seen it.
    """
    entry = redownloads.for_album(album_id)
    if entry is None:
        return None
    if entry.item_id not in library_index.item_ids():
        return entry, None
    for album in _albums(request):
        bc = album.sidecar.bandcamp if album.sidecar else None
        if bc and bc.item_id == entry.item_id:
            return entry, album
    return entry, None


def _norm_name(s: str) -> str:
    """Casefold + strip to alphanumerics for approximate artist/title matching:
    '&' → 'and', drop punctuation, collapse whitespace. Deliberately strict — we
    require an exact *normalized* match AND a unique candidate, so the safety comes
    from uniqueness, not fuzziness. Loosen later if it misses (e.g. compilations)."""
    s = (s or "").casefold().replace("&", " and ")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s).split())


_ARTIST_FEAT_MARKERS = {"feat", "featuring", "ft"}


def _norm_artist(s: str) -> str:
    """Normalize an artist for the match scope so trivially-different renderings of
    a collaboration land in the same bucket: Bandcamp writes 'A / B', tags write
    'A and B' or 'A & B' — drop the 'and' (the '/', ',' separators already collapse
    to gaps, '&' → 'and') so all three match. Also truncate at a featuring marker,
    since Bandcamp's band page is usually the primary artist ('A feat. B' ↔ 'A')."""
    words = _norm_name(s).split()
    for i, w in enumerate(words):
        if w in _ARTIST_FEAT_MARKERS:
            words = words[:i]
            break
    return " ".join(w for w in words if w != "and")


def _unlinked_by_artist(albums: list[Album]) -> dict[str, list[tuple[tuple[str, ...], Album]]]:
    """Unlinked on-disk albums grouped by normalized artist → (title words, album)."""
    by_artist: dict[str, list[tuple[tuple[str, ...], Album]]] = {}
    for a in albums:
        linked = bool(a.sidecar and a.sidecar.bandcamp and a.sidecar.bandcamp.item_id)
        words = title_words(a.title)
        if linked or not words:
            continue
        by_artist.setdefault(_norm_artist(a.artist), []).append((words, a))
    return by_artist


def _resembling(
    p: pending_downloads.PendingPurchase,
    by_artist: dict[str, list[tuple[tuple[str, ...], Album]]],
) -> list[Album]:
    """The unlinked albums a purchase's artist and title match."""
    words = title_words(p.title)
    return [a for (w, a) in by_artist.get(_norm_artist(p.band), []) if titles_match(words, w)]


@dataclass(frozen=True)
class _Lookalikes:
    """What on disk a potential download resembles, when there is no one album
    to suggest beside it (#1221). Either keeps it from being ticked: it is
    decided on its own card, which says which."""

    #: How many albums its artist and title match, when more than one.
    albums: int
    #: The albums whose address on another Bandcamp page ends in the same
    #: /album/ name (#425), as "Artist — Title".
    same_address: tuple[str, ...]
    #: That name, as `album_slug` gives it ("album/…").
    slug: str


def _pending_lookalikes(
    albums: list[Album], pending: list[pending_downloads.PendingPurchase]
) -> dict[int, _Lookalikes]:
    """The potential downloads that look like more than one album on disk, or
    share their Bandcamp address's /album/ name with one on another Bandcamp
    page, by item_id.

    The sync puts a purchase of the second kind in the Inbox when MusicBrainz
    doesn't confirm the two are one release (#425); on the same page, the name
    is the release, and the sync links it. Whatever the reason a purchase was
    listed, either resemblance means no one album can be named beside it, so
    its decision is the user's, card by card."""
    by_artist = _unlinked_by_artist(albums)
    by_slug: dict[str, list[tuple[str | None, Album]]] = {}
    for a in albums:
        url = a.sidecar.store_url if a.sidecar else None
        if url and (slug := album_slug(url)):
            by_slug.setdefault(slug, []).append((url_recovery.store_host(url), a))
    found: dict[int, _Lookalikes] = {}
    for p in pending:
        matched = len(_resembling(p, by_artist))
        slug = album_slug(p.url) or ""
        host = url_recovery.store_host(p.url)
        shared = tuple(
            f"{a.artist or '?'} — {a.title}"
            for (other, a) in by_slug.get(slug, [])
            if other != host
            and not (a.sidecar and a.sidecar.bandcamp and a.sidecar.bandcamp.item_id == p.item_id)
        )
        if matched > 1 or shared:
            found[p.item_id] = _Lookalikes(matched if matched > 1 else 0, shared, slug)
    return found


def _reconcile_suggestions(
    albums: list[Album],
    pending: list[pending_downloads.PendingPurchase],
    base: Path,
) -> tuple[dict[int, dict[str, str]], dict[str, pending_downloads.PendingPurchase]]:
    """Best-effort case-B pairing between potential downloads and on-disk albums by
    approximate (normalized) artist+title — the store_url join having failed
    (re-slug, or a pre-existing CD rip). Returns:

    - ``pending_suggestions``: ``item_id`` → the on-disk album a potential download
      probably already IS (shown on the potential-download card), and
    - ``surrender_suggestions``: ``album.id`` → the potential download a NEEDS_SYNC
      album probably IS (shown on the surrender card).

    Match rule: **exact artist** (normalized) scopes the comparison to one
    artist's catalogue, then titles match by **word-subsequence** (`titles_match`)
    — loose is fine at that scope, and it absorbs MB-vs-Bandcamp title differences
    (a trailing "EP", "(Deluxe)", a dropped "The", …). Only **unambiguous** pairs
    are offered: exactly one candidate on that side (non-empty title; album side
    not already ``item_id``-linked). Otherwise the manual search box is the
    fallback. Both directions call the same ``/pending/{id}/match`` link."""
    albums_by_artist = _unlinked_by_artist(albums)

    pend_by_artist: dict[str, list[tuple[tuple[str, ...], pending_downloads.PendingPurchase]]] = {}
    for p in pending:
        words = title_words(p.title)
        if not words:
            continue
        pend_by_artist.setdefault(_norm_artist(p.band), []).append((words, p))

    pending_suggestions: dict[int, dict[str, str]] = {}
    for p in pending:
        alb_cands = _resembling(p, albums_by_artist)
        if len(alb_cands) == 1:
            a = alb_cands[0]
            pending_suggestions[p.item_id] = {
                "id": a.id,
                "artist": a.artist,
                "title": a.title,
                "path": str(a.path),
                "rel_path": _rel_path(a.path, base),
            }

    # The reverse suggestion shows on cards for owned-but-unlinked albums: a
    # NEEDS_SYNC album, or a *surrendered* one (NEEDS_MBID whose candidate is an
    # `unmatched_purchase` — a full sync couldn't find its purchase). Both are
    # "you own this, we just couldn't link it" — the natural place to offer the
    # matching potential download.
    surrender_suggestions: dict[str, pending_downloads.PendingPurchase] = {}
    for a in albums:
        cand = a.sidecar.mb_match_candidate if a.sidecar else None
        surrendered = (
            a.state == AlbumState.NEEDS_MBID and cand is not None and cand.unmatched_purchase
        )
        if a.state != AlbumState.NEEDS_SYNC and not surrendered:
            continue
        aw = title_words(a.title)
        cand_pend = pend_by_artist.get(_norm_artist(a.artist), [])
        pend_cands = [p for (w, p) in cand_pend if titles_match(aw, w)]
        if len(pend_cands) == 1:
            surrender_suggestions[a.id] = pend_cands[0]

    return pending_suggestions, surrender_suggestions


def _pending_resemblances(
    request: Request,
) -> tuple[dict[int, dict[str, str]], dict[int, _Lookalikes]]:
    """The potential-download → on-disk-album suggestions for the current state,
    and the lookalikes of those with none to suggest — used when re-rendering
    the pending section/card outside the full inbox."""
    cfg: config_mod.Config = request.app.state.cfg
    albums, pending = _albums(request), pending_downloads.all_pending()
    ps, _ = _reconcile_suggestions(albums, pending, cfg.paths.music_dir)
    return ps, _pending_lookalikes(albums, pending)


def _render_ignored_section(request: Request) -> Response:
    """Re-render the #ignored-section partial (the target of a Restore swap)."""
    cfg: config_mod.Config = request.app.state.cfg
    ctx = _ctx(request, ignored=_read_user_ignores(cfg.ignores_file), ignored_open=True)
    return _templates(request).TemplateResponse(request, "partials/_ignored.html", ctx)


async def _inbox_paging(request: Request) -> inbox_pages.Pages:
    """The page each Inbox section is on, as the request sends it back (#1186,
    #1221): in the query of the Inbox's refresh, and in the body of an action
    whose answer redraws a section, so the section comes back on its page."""
    if request.method == "GET":
        return inbox_pages.Pages(request.query_params)
    form = await request.form()
    return inbox_pages.Pages(
        {name: value for name, value in form.items() if isinstance(value, str)}
    )


InboxPaging = Annotated[inbox_pages.Pages, Depends(_inbox_paging)]


def _render_pending_section(request: Request, paging: inbox_pages.Pages) -> Response:
    """Re-render the #pending-section partial (the target of every action swap)."""
    suggestions, lookalikes = _pending_resemblances(request)
    ctx = _ctx(
        request,
        pending=pending_downloads.all_pending(),
        approved_downloads=pending_downloads.all_approved(),
        pending_suggestions=suggestions,
        pending_lookalikes=lookalikes,
        inbox_pages=paging,
        sync=request.app.state.sync_runner.status(),
    )
    return _templates(request).TemplateResponse(request, "partials/_pending.html", ctx)


async def _approve_purchase(jobs: background.Jobs, item_id: int) -> None:
    """Download a potential download: what its card's Download does, and the
    heading's for each card ticked (#1221). The next sync fetches it, even
    after a restart (#1243). Raises StoreUnavailableError, changing nothing and
    saying nothing, where the choice can't be kept."""
    p = pending_downloads.get(item_id)
    label = f"{p.band} — {p.title}" if p else str(item_id)
    await jobs.local_io.run(partial(pending_downloads.approve, item_id))
    await activity.record_async(
        jobs.store.events, f"Will download {label} on the next sync — click Sync"
    )


async def _decline_purchase(jobs: background.Jobs, ignores_file: Path, item_id: int) -> None:
    """Don't download a potential download: what its card's Don't download
    does, and the heading's for each card ticked (#1221). Settings → Won't
    download takes it back."""
    p = pending_downloads.get(item_id)
    label = f"{p.band} — {p.title}" if p else str(item_id)
    await jobs.local_io.run(partial(_append_ignore, ignores_file, item_id, label))
    pending_downloads.remove(item_id)
    await activity.record_async(
        jobs.store.events, f"Won't download {label} — added to your Bandcamp ignores"
    )


def _declined_ids(ignores_file: Path) -> set[str]:
    """Every purchase ignores.txt holds, as `_append_ignore` reads it."""
    try:
        text = ignores_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return set()  # nothing declined yet: a genuinely empty answer
    return _ignored_ids(text)


async def _decide_ticked(
    request: Request, paging: inbox_pages.Pages, picks: list[str], *, decline: bool
) -> Response:
    """Download, or don't, the potential downloads ticked in the Inbox
    (#1221): for each, what a press on its card does, all as one action.

    Each pick is a purchase and the token of the card it was ticked on, as
    `item_id:token`. A purchase is decided only as its card showed it, and
    only while nothing in the library resembles it; such a one is decided on
    its own card, beside the album or saying what it looks like. So one a
    sync has since dropped or listed differently, or that now looks like an
    album on disk, is left as it is, and the answer says how many. One
    decided this way already, as when the same selection is sent twice, is
    done, and says nothing. The section is drawn again on the page it was
    on."""
    request.state.skip_rescan = True  # only decided on purchases; no album changed
    jobs: background.Jobs = request.app.state.scan_runner.jobs
    cfg: config_mod.Config = request.app.state.cfg
    chosen: dict[int, str] = {}
    for value in picks:
        item, _, token = value.partition(":")
        if item.isdigit() and token:
            chosen[int(item)] = token
    flash: HTMLResponse | None = None
    if not chosen:
        flash = await _flash_response_async(
            request,
            "Nothing decided",
            "no potential downloads were selected",
            level=Level.WARNING,
            tasks_changed=False,
        )
    else:
        suggested, lookalikes = await jobs.io.run(partial(_pending_resemblances, request))
        declined = (
            await jobs.local_io.run(partial(_declined_ids, cfg.ignores_file)) if decline else set()
        )
        left = unsaved = 0
        for item_id, token in chosen.items():
            shown = pending_downloads.get(item_id)
            if shown is None:
                # Gone: decided this way already says nothing; otherwise a
                # sync or another decision took it.
                if decline:
                    left += str(item_id) not in declined
                else:
                    left += not pending_downloads.is_approved(item_id)
            elif shown.token != token or item_id in suggested or item_id in lookalikes:
                left += 1
            elif decline:
                await _decline_purchase(jobs, cfg.ignores_file, item_id)
            else:
                try:
                    await _approve_purchase(jobs, item_id)
                except activity_store.StoreUnavailableError:
                    unsaved += 1  # logged by the store; still undecided
        if unsaved:
            flash = await _flash_response_async(
                request,
                "Download not chosen",
                f"{unsaved} potential download{'s' if unsaved != 1 else ''} could not be "
                "saved; try again",
                level=Level.ERROR,
                tasks_changed=False,
            )
        elif left:
            flash = await _flash_response_async(
                request,
                "Not decided",
                f"{left} potential download{'s' if left != 1 else ''} changed since "
                f"{'they were' if left != 1 else 'it was'} shown",
                level=Level.WARNING,
                tasks_changed=False,
            )
    section = await jobs.io.run(partial(_render_pending_section, request, paging))
    if flash is not None:
        section.headers["HX-Trigger"] = flash.headers["HX-Trigger"]
    return section


# A comment line of 10+ '=' splits ignores.txt: user-entered ids above,
# bandcampsync's "already downloaded" ids below. Mirrors its own detection.
_IGNORES_SEPARATOR = re.compile(r"^\s*#.*={10,}")


def _ignores_split(text: str) -> tuple[list[str], list[str]]:
    """`(user_lines, auto_lines)` — the halves of ignores.txt either side of the
    separator. With no separator the whole file is the user region, which is
    correct: bandcampsync appends the separator *at the end* when it first adds
    one, so everything already present becomes user data."""
    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if _IGNORES_SEPARATOR.match(line):
            return lines[:i], lines[i:]
    return lines, []


def _ignored_ids(text: str) -> set[str]:
    """Every item_id already present in ignores.txt, from BOTH regions —
    bandcampsync honours an id wherever it appears in the file."""
    ids: set[str] = set()
    for line in text.splitlines():
        token = line.partition("#")[0].strip()
        if token.isdigit():
            ids.add(token)
    return ids


def _ignore_file_mutation[T](fn: Callable[..., T]) -> Callable[..., T]:
    """Keep each ignores-file read/modify/write intact across its callers."""

    @wraps(fn)
    def write(*args: Any, **kwargs: Any) -> T:
        with _ignore_write_lock:
            return fn(*args, **kwargs)

    return write


@_ignore_file_mutation
def _append_ignore(ignores_file: Path, item_id: int, label: str) -> None:
    """Record a purchase the user declined, in ignores.txt's USER region.

    Written above the separator, not appended (#77). Below it is bandcampsync's
    auto-managed list of already-downloaded ids, which it rewrites wholesale from
    the copy it read at startup — so an append there is both semantically wrong
    (indistinguishable from "already downloaded", which is what blocks a UI over
    this data) and racy: bandcampsync's own source notes that changes made while
    it runs are lost.

    Best-effort; a failed write just means the purchase may re-surface."""
    try:
        ignores_file.parent.mkdir(parents=True, exist_ok=True)
        text = ignores_file.read_text(encoding="utf-8") if ignores_file.exists() else ""
        # Already ignored? Nothing to do (#79). Checked across BOTH regions: an
        # id in the auto-managed region is honoured just the same, so re-adding
        # it changes no behaviour and only inflates the file. bandcampsync guards
        # its own writes this way; ours didn't, so re-deciding a purchase — which
        # the pre-#77 write race made routine — appended a duplicate each time.
        if str(item_id) in _ignored_ids(text):
            return
        user, auto = _ignores_split(text)
        if user and not user[-1].endswith("\n"):
            user[-1] += "\n"
        user.append(f"{item_id}  # {label}\n")
        ignores_file.write_text("".join(user + auto), encoding="utf-8")
    except OSError as e:
        log.warning("could not append %s to ignores %s: %s", item_id, ignores_file, e)


def _read_user_ignores(ignores_file: Path) -> list[dict[str, Any]]:
    """Purchases the user explicitly declined — newest first.

    ONLY the user region (above the separator). The auto-managed region below it
    is bandcampsync's record of everything already downloaded; listing that would
    present the user's whole collection as "ignored" (#19).

    Entries written before #77 landed in the auto region and are unrecoverable as
    user intent, so they simply don't appear. That's the safe direction to fail:
    an ignore we can't prove was deliberate is better hidden than wrongly offered
    for un-ignoring."""
    try:
        text = ignores_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []  # nothing declined yet — a genuinely empty answer
    except OSError:
        # A permission or I/O error is NOT "you have declined nothing". Settings
        # would show an empty list, so nothing could be restored and the user
        # would have no way to tell why (#104).
        log.exception(
            "could not read ignores %s — declined purchases can't be listed", ignores_file
        )
        return []
    user, _ = _ignores_split(text)
    out: list[dict[str, Any]] = []
    for line in user:
        token, _, comment = line.partition("#")
        token = token.strip()
        if token.isdigit():
            out.append({"item_id": int(token), "label": comment.strip() or token})
    out.reverse()  # newest first — they're appended in order
    return out


@_ignore_file_mutation
def _remove_user_ignore(ignores_file: Path, item_id: int) -> bool:
    """Drop one id from the USER region so the next sync considers it again.
    Returns True if a line was removed. Never touches the auto-managed region —
    removing an already-downloaded id there would re-download the album."""
    # False means "there was no such line", which the caller treats as a no-op and
    # reports nothing. A read/write failure is a different thing entirely — the
    # user pressed Restore and nothing happened — so it has to be loud (#104).
    try:
        text = ignores_file.read_text(encoding="utf-8")
    except OSError:
        log.exception("could not read ignores %s — Restore did nothing", ignores_file)
        return False
    user, auto = _ignores_split(text)
    kept = [ln for ln in user if (ln.partition("#")[0].strip() or None) != str(item_id)]
    if len(kept) == len(user):
        return False
    try:
        ignores_file.write_text("".join(kept + auto), encoding="utf-8")
    except OSError:
        log.exception("could not rewrite ignores %s — Restore did nothing", ignores_file)
        return False
    return True


@_ignore_file_mutation
def _remove_ignore_anywhere(
    ignores_file: Path, item_id: int
) -> Literal["removed", "absent", "failed"]:
    """Drop one id from BOTH regions so the next sync downloads it again (#132).

    The sibling above refuses to touch the auto-managed region, on the grounds
    that removing an already-downloaded id there would re-download the album.
    That is precisely the intent here: the album has just been archived off disk,
    so there is no copy to duplicate and the ignore is now the only thing
    standing between the user and the files they asked for.

    Rewriting bandcampsync's region is safe *between* syncs and only then — it
    reads the file once at startup and rewrites it wholesale from that snapshot,
    so an edit made while a sync runs is silently discarded. The caller refuses
    to archive anything while a sync is in flight, which is what makes this hold.

    Three outcomes, not two, because "the id wasn't in the file" and "I couldn't
    rewrite the file" want opposite responses and a bool would conflate them. An
    adopted album was never downloaded by bandcampsync, so it has no auto-region
    line and `absent` is the *ordinary* result — warning about it would cry wolf
    on the common case. `failed` is the one worth interrupting the user for: the
    ignore stands, so the replacement they were promised will never arrive.
    """
    try:
        text = ignores_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "absent"  # nothing ignored yet — genuinely nothing to remove
    except OSError:
        log.exception("could not read ignores %s — %s stays ignored", ignores_file, item_id)
        return "failed"

    def keep(line: str) -> bool:
        return (line.partition("#")[0].strip() or None) != str(item_id)

    user, auto = _ignores_split(text)
    kept_user, kept_auto = [ln for ln in user if keep(ln)], [ln for ln in auto if keep(ln)]
    if len(kept_user) + len(kept_auto) == len(user) + len(auto):
        return "absent"
    try:
        ignores_file.write_text("".join(kept_user + kept_auto), encoding="utf-8")
    except OSError:
        log.exception("could not rewrite ignores %s — %s stays ignored", ignores_file, item_id)
        return "failed"
    audit.record("ignores.remove", item_id=item_id, file=ignores_file, reason="re-download")
    return "removed"


def _search_albums(request: Request, q: str, *, limit: int = 25) -> list[dict[str, str]]:
    """On-disk albums whose artist/title/folder matches `q` — the Match picker's
    candidates, each carrying its display path for disambiguation."""
    ql = q.strip().lower()
    if not ql:
        return []
    base = request.app.state.cfg.paths.music_dir
    out: list[dict[str, str]] = []
    for a in _albums(request):
        if ql in f"{a.artist} {a.title} {a.path.name}".lower():
            out.append(
                {
                    "id": a.id,
                    "artist": a.artist,
                    "title": a.title,
                    "path": str(a.path),
                    "rel_path": _rel_path(a.path, base),
                }
            )
            if len(out) >= limit:
                break
    return out


def _link_pending_to_album(album: Album, p: pending_downloads.PendingPurchase) -> None:
    """Link a potential download to an existing on-disk album: fill the purchase's
    item_id (+ store_url) onto its sidecar, creating a minimal one if untagged.

    If the album had **surrendered** (a full sync couldn't find its purchase, so it
    was demoted to NEEDS_MBID with an `unmatched_purchase` candidate), the purchase
    turned out to exist after all — so un-surrender it: restore the release id from
    the candidate (the files are still tagged with it, so no re-tag) → Library.
    """
    sc = album.sidecar
    if sc is None:
        sidecar_mod.write(
            album.path,
            Sidecar(
                store_url=p.url,
                bandcamp=BandcampInfo(item_id=p.item_id),
            ),
        )
        return

    cand = sc.mb_match_candidate
    surrendered = sc.mb_release_id is None and cand is not None and cand.unmatched_purchase
    resolved_mbid = cand.mb_release_id if (surrendered and cand is not None) else sc.mb_release_id
    sidecar_mod.write(
        album.path,
        # `replace`, not a fresh `Sidecar(...)` (#263).
        replace(
            sc,
            store_url=p.url,
            bandcamp=BandcampInfo(
                item_id=p.item_id,
                band_id=sc.bandcamp.band_id if sc.bandcamp else None,
                is_private=sc.bandcamp.is_private if sc.bandcamp else False,
            ),
            mb_release_id=resolved_mbid,
            mb_match_candidate=None if surrendered else sc.mb_match_candidate,
            # Cleared DELIBERATELY, not carried (#263). `purchase_unavailable`
            # is the claim "there is no purchase to link, ever" — and a purchase
            # is being linked on this very line, so the claim is now false. This
            # is the one place the flag is falsified by evidence rather than by
            # the user changing their mind.
            purchase_unavailable=False,
        ),
    )
    # If it's now tagged, it leaves the inbox for the Library — move counts from
    # the album's ACTUAL state (NEEDS_SYNC or surrendered NEEDS_MBID). The scan
    # reset splits COMPLETE/INCOMPLETE exactly.
    if resolved_mbid is not None and album.state not in _TERMINAL_STATES:
        live_counts.move(album.state, AlbumState.COMPLETE)


def _inbox_albums(albums: list[Album], *, joined: set[str]) -> list[Album]:
    """Albums that warrant attention in the inbox (terminal states excluded).

    `joined` are those shown as a disc of another album's suggestion (#876).
    """
    return [a for a in albums if a.state not in _TERMINAL_STATES and a.id not in joined]


def _levels(values: Sequence[str]) -> list[owned.Significance]:
    """The ticked levels of one grid column; an unknown name raises ValueError,
    which the Settings save reports rather than dropping."""
    return [owned.Significance(v.strip()) for v in values]


def _narrowest(values: Sequence[str]) -> config_mod.ReviewFrom:
    """The Inbox threshold the ticked levels describe: the least far-reaching one,
    since the Inbox takes that level and everything above it."""
    levels = _levels(values)
    if not levels:
        return "none"
    narrowest: owned.Significance = min(levels, key=owned.ranked)
    return narrowest


def _widest_level(values: Sequence[str]) -> config_mod.ReviewFrom:
    """The apply threshold the ticked levels describe: the furthest-reaching one,
    since applying takes that level and everything below it."""
    levels = _levels(values)
    if not levels:
        return "none"
    widest: owned.Significance = max(levels, key=owned.ranked)
    return widest


def _artwork_review_from(values: Sequence[str]) -> config_mod.ArtworkReviewFrom:
    """The artwork Inbox threshold the ticked operations describe (#852): the
    least an update does, since the Inbox takes that and everything after it.
    An unknown name raises ValueError, which the Settings save reports."""
    ops = [artwork.Operation(v.strip()) for v in values]
    if not ops:
        return "none"
    least: artwork.Operation = min(ops, key=artwork_updates.ORDER.index)
    return least


def _artwork_apply_up_to(values: Sequence[str]) -> config_mod.ArtworkReviewFrom:
    """The artwork apply threshold the ticked operations describe (#853): the
    most an update does, since applying takes that and everything before it.
    A replacement is refused by the config, with a message the save reports."""
    ops = [artwork.Operation(v.strip()) for v in values]
    if not ops:
        return "none"
    most: artwork.Operation = max(ops, key=artwork_updates.ORDER.index)
    return most


def _review_updates(
    request: Request, albums: list[Album], ignored: Mapping[str, activity_store.IgnoredUpdate]
) -> list[Album]:
    """Library albums whose update waits in the Inbox, by the live routing (#273):
    those reaching the review level, and those auto-apply had to hold back."""
    cfg: config_mod.Config = request.app.state.cfg
    return gardener.for_review(albums, ignored, cfg.gardener, held=auto_apply.is_held)


def _review_artwork(request: Request, albums: list[Album]) -> list[Album]:
    """Library albums whose artwork update waits in the Inbox, by the live
    routing (#852): those the review threshold takes, and those the apply pass
    had to hold back (#853)."""
    cfg: config_mod.Config = request.app.state.cfg
    return artwork_updates.for_review(albums, cfg.gardener, held=auto_apply.is_artwork_held)


def _artwork_cards(
    request: Request, albums: list[Album]
) -> list[tuple[Album, artwork_updates.Proposal]]:
    """The routed artwork updates with what each would write, for their Inbox
    cards: from the scan's descriptions and the stored archive answers, so
    drawing them reads no audio and asks no service."""
    return [
        (album, proposal)
        for album in _review_artwork(request, albums)
        if (proposal := artwork_updates.proposal(album)) is not None
    ]


def _lyrics_cards(
    request: Request, albums: list[Album], timing: dict[str, lyric_coverage.LyricsPlan]
) -> list[tuple[Album, lyric_coverage.LyricsPlan]]:
    routing: config_mod.GardenerConfig = request.app.state.cfg.gardener
    if routing.lyrics_apply_up_to == routing.lyrics_review_from == "none":
        return []
    cards = []
    review_timing = gardener.lyrics_outcome(lyric_coverage.Significance.TIMING, routing) == "review"
    for album in albums:
        if review_timing and album.id in timing:
            cards.append((album, timing[album.id]))
        if plan := lyric_coverage.cleanup(album):
            outcome = gardener.lyrics_outcome(plan.significance, routing)
            if outcome == "review" or (
                outcome == "apply" and auto_apply.lyrics_held_reason(album, plan)
            ):
                cards.append((album, plan))
    return cards


def _bandcamp_configured(cfg: config_mod.Config) -> bool:
    """True when a non-empty cookies file is present, i.e. Bandcamp sync
    has been set up. Drives the header's Sync vs Set-up button.

    Always True in demo mode — demo sync is mocked and needs no real
    cookies, so the Sync button should be available out of the box.
    """
    if cfg.demo_mode:
        return True
    try:
        f = cfg.cookies_file
        return f.exists() and f.stat().st_size > 0
    except OSError:
        return False


# bandcampsync's own ignores template, verbatim. It ships this ONLY inside its
# Docker image (at the hard-coded path "/ignores.template.txt"), not in the pip
# package, so we vendor it here. The auto-managed id section + delimiter is
# written by bandcampsync itself on first add, so this is just the documented
# header; pre-writing it means bandcampsync's broken `copyfile` is skipped.
_IGNORES_TEMPLATE = """\
# This file allows you to exclude releases from downloads.
#
# Add one bandcamp item id per line, optionally followed by a comment.
# For example:
# 1546934218  # Chrome Sparks / Sparks EP
# 1418240212  # Chrome Sparks / Goddess EP
#
# To get an item id, you can click on Share/Embed on the release page, click
# "Embed this album", choose an embed size, and within the embed code, look for
# the album=<...> portion of the link.
"""


async def _run_bandcamp_sync(
    cfg: config_mod.Config,
    jobs: background.Jobs,
    *,
    progress_callback: Callable[[str], None] | None = None,
    position_callback: Callable[[int, int], None] | None = None,
    post_download_callback: Callable[[Path], None] | None = None,
    link_only: bool = False,
) -> HarmonistSyncer:
    """Build a HarmonistSyncer and let it run end-to-end.

    ``link_only`` runs the sync in adopt mode: link on-disk matches + surrender
    the rest, download nothing (used while any album is still Needs Linking).
    """
    syncer = await jobs.io.run(
        partial(
            _make_bandcamp_syncer,
            cfg,
            progress_callback=progress_callback,
            position_callback=position_callback,
            post_download_callback=post_download_callback,
            link_only=link_only,
        )
    )
    await syncer.run_async(jobs)
    return syncer


def _make_bandcamp_syncer(
    cfg: config_mod.Config,
    *,
    progress_callback: Callable[[str], None] | None,
    post_download_callback: Callable[[Path], None] | None,
    link_only: bool,
    position_callback: Callable[[int, int], None] | None = None,
) -> HarmonistSyncer:
    """Blocking upstream initialization: authentication, collection and local index."""
    if not cfg.cookies_file.exists():
        raise FileNotFoundError(
            f"cookies file not found at {cfg.cookies_file} — Bandcamp sync requires a cookies.txt"
        )
    cookies = cfg.cookies_file.read_text(encoding="utf-8")
    cfg.paths.music_dir.mkdir(parents=True, exist_ok=True)
    cfg.ignores_file.parent.mkdir(parents=True, exist_ok=True)
    # Seed a missing ignores file from the vendored template (see above), so
    # bandcampsync's first-run `copyfile` of its image-only template is skipped.
    if not cfg.ignores_file.exists():
        cfg.ignores_file.write_text(_IGNORES_TEMPLATE, encoding="utf-8")
    return HarmonistSyncer(
        cookies=cookies,
        # bandcampsync's LocalMedia uses .iterdir() / Path arithmetic on
        # whatever we hand it — must be a Path, not a string.
        dir_path=cfg.paths.music_dir,
        media_format=cfg.bandcamp.download_format,
        temp_dir_root=None,
        ign_file_path=str(cfg.ignores_file),
        ign_patterns="",
        notify_url=None,
        max_downloads_per_sync=cfg.bandcamp.max_downloads_per_sync,
        progress_callback=progress_callback,
        position_callback=position_callback,
        post_download_callback=post_download_callback,
        link_only=link_only,
        auto_run=False,
    )


def _reassigns_release(files: Sequence[Path], mbid: str) -> bool:
    """Existing release tags make this a reassignment, even after unlinking."""
    return any(
        current and current != mbid
        for current in (formats.read_scan_fields(path).album_id for path in files)
    )


async def _apply_best_match(
    album_path: Path,
    mbids: list[str],
    cfg: config_mod.Config,
    tagger: Tagger,
    jobs: background.Jobs,
    *,
    found_by: FoundBy,
    download: bool = False,
) -> tuple[str, str]:
    """Fetch every candidate MB release, pick the best fit, then tag or stash.

    A Bandcamp URL can resolve to several MB releases; we assess the album
    against each and act on the strongest match (``match.match_releases``).

    `found_by` is how `mbids` were found, which a stashed suggestion carries to
    its confirm (#639). Required, so no caller can forget to say.

    `download` says the files are known to be a download, which lets media
    settle a tie between editions (`_settle_by_media`).

    Returns (status, message) where status is
    'tagged' | 'needs_confirmation' | 'ambiguous' | 'no_match'.
    """
    # Cached: this is assessment, not action. `retag.tag_with_release` below re-reads
    # the chosen release fresh before it writes anything (#127).
    releases = [await mb_cache.fetch_release_async(m, jobs.store) for m in mbids]
    ranking = await jobs.write_io.run(partial(match_releases, album_path, releases))
    if ranking is None:
        return "no_match", "No MusicBrainz release linked."
    if download and not ranking.unique:
        ranking = _settle_by_media(ranking, releases)
    candidate = ranking.best

    if not ranking.unique:
        # Several editions fit these files identically, so which one "won" was
        # decided by the order MusicBrainz listed them in (#426). Nothing is
        # written and nothing is stashed: a suggestion carries one release's id,
        # and picking which one to suggest is the same coin-toss as picking
        # which one to tag. The album stays as it is, with its store URL, so
        # "Choose a release" lists every edition and the user picks one.
        message = (
            f"{len(ranking.equal_best)} MusicBrainz releases fit these files "
            "equally — choose the right one."
        )
        return "ambiguous", message

    if candidate.confidence == "exact" and not await jobs.write_io.run(
        lambda: _reassigns_release(album_files.audio_files(album_path), candidate.mb_release_id)
    ):
        prepared = await retag_mod.prepare_tagging_async(
            album_path, candidate.mb_release_id, cfg, jobs
        )
        await retag_mod.validate_prepared_async(prepared, jobs.store)
        await jobs.write_io.run(
            partial(
                retag_mod.tag_with_release,
                album_path,
                candidate.mb_release_id,
                cfg,
                tagger,
                prepared=prepared,
            )
        )
        return "tagged", "Match exact — files tagged."

    existing = await jobs.write_io.run(partial(sidecar_mod.read, album_path))
    # `replace` off whatever is there (#263) — a lookup that lands a suggestion
    # must not also silently undo a surrender the user recorded.
    new = replace(
        existing or Sidecar(),
        added_at=(existing.added_at if existing else None) or datetime.now(UTC),
        mb_release_id=None,
        mb_match_candidate=replace(candidate, found_by=found_by),
        accepted_release_id=None,  # of a release this album no longer has (#618)
    )
    await jobs.write_io.run(partial(sidecar_mod.write, album_path, new))
    return (
        "needs_confirmation",
        f"Match found ({candidate.confidence}) — please review and confirm.",
    )


def _settle_by_media(ranking: Ranking, releases: list[Release]) -> Ranking:
    """Break a tie between editions by their media, for files that are a
    download (#715).

    One store page is often linked from every edition sold on it, digital and
    vinyl or CD alike, and their tracklists and lengths agree, so the ranking
    can't separate them. Their media can: a download is only ever a digital
    release (`contributions.media_fit`, the rule the edition check uses). Only
    the tied editions are weighed, so this never beats a better fit. The ones
    that aren't digital are dropped, so a single digital edition becomes the
    unique best, and several stay tied. Nothing is dropped when none is digital,
    or when one has a medium MusicBrainz hasn't specified, which could be
    digital too.
    """
    by_id = {release["id"]: release for release in releases}
    tied = ranking.equal_best
    fits = [contributions.media_fit(by_id[c.mb_release_id], rip=False) for c in tied]
    if None in fits or True not in fits:
        return ranking
    ruled_out = {c.mb_release_id for c, fit in zip(tied, fits, strict=True) if not fit}
    return Ranking(tuple(c for c in ranking.candidates if c.mb_release_id not in ruled_out))


class _ReplacementUnavailable(Exception):
    """A page-local replacement cannot safely continue its review."""


def _album_location(request: Request, album_id: str, *, edit_assignments: bool = False) -> str:
    """Keep the Library return context when review replaces the album page."""
    query = request.headers.get("HX-Current-URL", "").partition("?")[2].split("#", 1)[0]
    context = {
        k: v
        for k, v in parse_qsl(query)
        if k
        in {
            "from_page",
            "from_filter",
            "from_q",
            "from_artist",
            "artist_page",
            "artist_q",
            "artist_nfo",
            "artist_artwork",
            "artist_albums",
            "artist_updates",
            "artist_new",
            "artist_view",
        }
    }
    if edit_assignments:
        context["edit_assignments"] = "true"
    location = "/album/" + quote(album_id, safe="")
    if context:
        location += "?" + urlencode(context)
    return location + ("#album-tracks" if edit_assignments else "")


async def _tag_as_redownloaded(
    album_path: Path, sc: Sidecar, cfg: config_mod.Config, tagger: Tagger, jobs: background.Jobs
) -> str | None:
    """Tag a just-downloaded album as the release its archived copy was (#132).

    Returns a status string if it handled the album, or **None to fall through**
    to the ordinary store-URL resolution — which is every case this can't settle,
    so the fallback is always today's behaviour rather than a worse one.

    **Why carry the release at all.** Re-downloading says the *files* are wrong,
    not the match: the user is looking at an album they already accepted as this
    release and replacing its audio. Re-resolving the store URL from scratch
    re-opens a question they did not ask — it can land on a different release, or
    on none, turning a finished album into inbox work. Carrying it also keeps the
    album's id stable across the round trip, which is what lets its history span
    the archive (docs/design/bandcamp.md).

    This is `Confirm`'s semantics, not a guess: an explicit user decision to tag
    an album as a named release, so the match-confidence assessment is skipped
    exactly as Confirm skips it. What is NOT skipped is the tagger's own count
    guard, and that is the right remaining check — it asks whether the tagging is
    *representable*, which no assertion by the user can make true. Files that
    don't fit the release fall through, and the user meets the ordinary
    side-by-side with Confirm / Confirm as Incomplete on it.
    """
    item_id = sc.bandcamp.item_id if sc.bandcamp else None
    if item_id is None:
        return None
    carried = redownloads.take_match(item_id)
    if carried is None:
        return None  # not a re-download, or its match was already consumed
    if carried.added_at is not None:
        # Preserve this even when the carried match fails: replacement files
        # still belong to an album already known to Harmonist.
        await jobs.write_io.run(
            partial(sidecar_mod.write, album_path, replace(sc, added_at=carried.added_at))
        )
    mbid = carried.mb_release_id
    try:
        # `incomplete` is carried, not decided here. An album that was already
        # short keeps being taggable while short — refusing would cost it its
        # tags over a shortfall it had before the user pressed anything. One that
        # was COMPLETE gets the strict guard, so a truncated download is caught.
        prepared = await retag_mod.prepare_tagging_async(album_path, mbid, cfg, jobs)
        await retag_mod.validate_prepared_async(prepared, jobs.store)
        await jobs.write_io.run(
            partial(
                retag_mod.tag_with_release,
                album_path,
                mbid,
                cfg,
                tagger,
                incomplete=carried.incomplete,
                prepared=prepared,
            )
        )
    except tagger_mod.TagMismatchError as e:
        # The replacement doesn't fit the release the old copy was. Genuinely
        # possible and worth seeing: MusicBrainz may not have caught up with a
        # release the artist has grown, and extra files on disk need an explicit
        # assignment review either way. Fall through to the normal path,
        # which stashes a suggestion and puts it in the inbox with the tools.
        log.info("re-download of %s doesn't fit release %s: %s", album_path.name, mbid, e)
        await activity.record_async(
            jobs.store.events,
            "Re-downloaded — the new files don't fit the release it was tagged as, "
            "so it needs a look",
            album_id=await jobs.write_io.run(partial(sidecar_mod.album_id_for, album_path)),
            album_label=album_path.name,
            level=Level.WARNING,
        )
        return None
    except mb_lookup.MBError as error:
        # The release is gone from MusicBrainz, or MB is down. Same answer.
        await activity.log_async(
            jobs.store.events,
            partial(
                log.error,
                "could not fetch release %s for the re-download of %s",
                mbid,
                album_path,
                exc_info=error,
            ),
        )
        return None
    await activity.record_async(
        jobs.store.events,
        "Re-downloaded and tagged as the same MusicBrainz release",
        album_id=await jobs.write_io.run(partial(sidecar_mod.album_id_for, album_path)),
        album_label=album_path.name,
    )
    return "tagged"


async def _resolve_by_store_url(
    album_path: Path, cfg: config_mod.Config, tagger: Tagger, jobs: background.Jobs
) -> str:
    """Auto-resolve a sidecar's store_url against MusicBrainz.

    Used right after a Bandcamp download so a release that IS in MB goes
    straight to COMPLETE (Library) instead of waiting in NEEDS_MBID for a
    manual search. Looks up the store URL, and on a match runs the normal
    match assessment: exact → tag (COMPLETE), approximate → stash candidate
    (NEEDS_MBID with a suggestion shown), no match → NEEDS_MBID. Never raises — returns a
    short status string for logging.

    A **re-download** (#132) short-circuits all of that: the album is tagged as
    the release its archived copy was, because that match is not what the user
    asked to revisit. Only if those files won't fit it does this run.
    """
    sc = await jobs.write_io.run(partial(sidecar_mod.read, album_path))
    if sc is None or not sc.store_url or sc.mb_release_id:
        return "skipped"  # nothing to resolve, or already resolved
    if (carried := await _tag_as_redownloaded(album_path, sc, cfg, tagger, jobs)) is not None:
        return carried
    # The album's name for the feed's album column. No artist/title is available
    # on this path — neither MatchCandidate nor BandcampInfo carries one, and
    # _apply_best_match returns plain strings — so use the directory name, which
    # is what these messages already displayed and what bandcampsync put on disk.
    label = album_path.name
    try:
        mbids = await mb_lookup.lookup_by_bandcamp_url_async(sc.store_url)
        if not mbids:
            # Ids are read back from disk AFTER each mutation below, never from
            # `sc` above: tagging drops temp_uid for the MBID, so the id captured
            # before the write is often already dead (#65).
            await activity.record_async(
                jobs.store.events,
                "Synced — no MusicBrainz match yet",
                album_id=await jobs.write_io.run(partial(sidecar_mod.album_id_for, album_path)),
                album_label=label,
            )
            return "no_match"
        status_str, msg = await _apply_best_match(
            album_path,
            mbids,
            cfg,
            tagger,
            jobs,
            found_by=FoundBy.STORE_URL,
            download=sc.bandcamp_downloaded,
        )
        album_id = await jobs.write_io.run(partial(sidecar_mod.album_id_for, album_path))
        if status_str == "tagged":
            await activity.record_async(
                jobs.store.events,
                "Auto-tagged from MusicBrainz after sync",
                album_id=album_id,
                album_label=label,
            )
        elif status_str == "ambiguous":
            # The download landed and nothing is wrong with it — but the edition
            # is a question only the user can settle (#426), and an album
            # waiting on one has to say so rather than sit in the inbox looking
            # like every other unmatched download. The message names the count,
            # since "several" is the whole reason it stopped.
            await activity.record_async(
                jobs.store.events,
                f"Synced — {msg}",
                Level.WARNING,
                album_id=album_id,
                album_label=label,
            )
        else:
            await activity.record_async(
                jobs.store.events,
                "Synced — MusicBrainz suggestion to review",
                album_id=album_id,
                album_label=label,
            )
        return status_str
    except Exception as e:
        await activity.log_async(
            jobs.store.events, partial(log.warning, "auto-resolve failed for %s: %s", album_path, e)
        )
        return "error"


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


def _register_routes(app: FastAPI) -> None:
    folder_inbox = findability.Inbox(app.state.cfg.paths.music_dir)

    async def _folder_fixes(
        request: Request, albums: list[Album], inventory: artist_nfo.Inventory
    ) -> findability.Review:
        settings: config_mod.GardenerConfig = request.app.state.cfg.gardener
        if not settings.findability_review:
            return findability.Review()
        if not _history_kept(request.app):
            return findability.Review(unavailable=True)
        saved: dict[config_mod.FindabilityFix, dict[str, str] | None] = {}
        if "artist-folder" in settings.findability_review:
            saved["artist-folder"] = await _folder_ignores(request)
        if "album-move" in settings.findability_review:
            saved["album-move"] = await _navidrome_bookmarks(request)
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        return await jobs.io.run(
            partial(
                folder_inbox.review, albums, inventory, saved, retry=request.url.path == "/tasks"
            )
        )

    async def _scanned_albums(request: Request) -> list[Album]:
        runner: ScanRunner = request.app.state.scan_runner
        if runner.is_engaged():
            return runner.albums()
        albums = await runner.jobs.io.run(lambda: _albums(request))
        # Without a background scanner there is no retained release evidence.
        # Only the Library grid needs it for albums without a known origin.
        if request.url.path in {"/", "/library"}:
            for i, album in enumerate(albums):
                if album.state in _TERMINAL_STATES and not contributions.assess(album).eligible:
                    albums[i] = await contributions.warm_async(album, runner.jobs.store)
        return albums

    async def _scanned_audio_findings(
        request: Request, albums: list[Album] = Depends(_scanned_albums)
    ) -> dict[str, audio_damage.Finding] | None:
        # Share one read per request. Only the Inbox excludes muted warnings.
        return await _audio_findings(request.app.state.scan_runner.jobs, albums)

    async def _library_audio(
        request: Request,
        albums: list[Album] = Depends(_scanned_albums),
        findings: dict[str, audio_damage.Finding] | None = Depends(_scanned_audio_findings),
    ) -> _LibraryAudio:
        audio = _LibraryAudio(decoding_errors=frozenset(findings) if findings is not None else None)
        inspector: acoustid.Inspector | None = request.app.state.acoustid
        if not request.app.state.cfg.acoustid.enabled or inspector is None:
            return audio
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        eligible = [a for a in albums if a.state in _TERMINAL_STATES]
        try:
            return replace(audio, acoustid_findings=await inspector.library(jobs, eligible))
        except sqlite3.Error, activity_store.StoreUnavailableError:
            log.exception("Cannot read saved AcoustID results", extra={"_activity": True})
            return replace(audio, acoustid_unavailable=True)

    async def _audio_findings(
        jobs: background.Jobs, albums: list[Album]
    ) -> dict[str, audio_damage.Finding] | None:
        try:
            observations = await jobs.store.audio_gaps()
            if not observations:
                return {}
            return await jobs.io.run(
                lambda: {
                    album.id: finding
                    for album in albums
                    if (finding := audio_damage.finding(album, observations))
                }
            )
        except sqlite3.Error, activity_store.StoreUnavailableError, PydanticValidationError:
            log.exception("Could not read saved audio gaps", extra=_LOG_ONLY)
            return None

    async def _timing_plans(
        request: Request, albums: list[Album] = Depends(_scanned_albums)
    ) -> dict[str, lyric_coverage.LyricsPlan]:
        if not request.app.state.cfg.gardener.lyrics_background:
            return {}
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        try:
            if len(albums) == 1:
                checks = await lyrics_gardener.album_checks(jobs.store, albums[0])
            else:
                checks = await jobs.store.lyric_checks(matches_only=True)
            return await jobs.local_io.run(partial(lyrics_gardener.plans, albums, checks))
        except sqlite3.Error, activity_store.StoreUnavailableError, PydanticValidationError:
            log.exception("Cannot read LRCLIB timing observations", extra={"_activity": True})
            request.state.timing_unavailable = True
            return {}

    async def _inbox_routing(
        request: Request,
        artist_listing: ArtistListingRead,
        albums: list[Album] = Depends(_scanned_albums),
        findings: dict[str, audio_damage.Finding] | None = Depends(_scanned_audio_findings),
        timing: dict[str, lyric_coverage.LyricsPlan] = Depends(_timing_plans),
    ) -> InboxRouting:
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        runner: ScanRunner = request.app.state.scan_runner
        wanted = {
            a.sidecar.mb_match_candidate.mb_release_id
            for a in albums
            if a.state == AlbumState.NEEDS_MBID
            and a.sidecar is not None
            and a.sidecar.mb_match_candidate is not None
            and a.track_count < a.sidecar.mb_match_candidate.track_count
        }
        stored = await mb_cache.stored_releases_async(wanted, jobs.store)
        joined = (
            await jobs.io.run(lambda: _auto_filled(request, albums, stored)) if stored else set()
        )
        if request.url.path in {"/", "/tasks"}:
            request.state.release_answers = {mbid: stored.get(mbid) for mbid in wanted}
            await _prepare_page_releases(
                request,
                (
                    a.sidecar.mb_match_candidate.mb_release_id
                    for a in albums
                    if a.sidecar and a.sidecar.mb_match_candidate
                ),
            )
            inventory = await runner.nfo_inventory_async(jobs.io)
            await _prepare_artist_names(request, inventory, hints=request.url.path == "/tasks")
        damaged = [f for f in findings.values() if not f.muted] if findings is not None else None
        fixes = await _folder_fixes(request, albums, artist_listing.inventory)
        return InboxRouting(albums, joined, damaged, timing, fixes)

    @app.exception_handler(_ReplacementUnavailable)
    async def replacement_unavailable(request: Request, exc: _ReplacementUnavailable) -> Response:
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        return await jobs.local_io.run(partial(_replacement_unavailable, request, exc))

    def _replacement_unavailable(request: Request, exc: _ReplacementUnavailable) -> Response:
        log.warning("replacement review unavailable: %s", exc, extra=_LOG_ONLY)
        if request.url.path.startswith("/assignments/") and not request.url.path.endswith(
            "/artwork"
        ):
            album = _find_album(request, request.path_params["album_id"])
            return _templates(request).TemplateResponse(
                request,
                "partials/_replacement_review_error.html",
                _ctx(request, album=album, error=str(exc)),
            )
        return _templates(request).TemplateResponse(
            request,
            "partials/_assignment_error.html",
            _ctx(request, error=str(exc)),
            headers={"HX-Reswap": "innerHTML settle:0ms"},
        )

    @app.get("/", response_class=HTMLResponse)
    @_file_response
    def index(
        request: Request,
        ignored: AlbumBookmarks,
        ignored_artwork: NavidromeBookmarks,
        artist_listing: ArtistListingRead,
        nfo_cards: NfosToCreate,
        routing: InboxRouting = Depends(_inbox_routing),
        audio: _LibraryAudio = Depends(_library_audio),
        album: LegacyAlbumRouteId = None,
        tab: str | None = None,
        page: int = 1,
        limit: int | None = None,
        anchor: int | None = None,
        # Named for the URL parameter it binds, `?filter=` — FastAPI takes the
        # query key from the parameter name, and the shadowed builtin is not one
        # this function has any use for.
        filter: str | None = None,
        q: str | None = None,
        artist_page: int = 1,
        artist_q: str | None = None,
    ) -> Response:
        if tab == "artists":
            return RedirectResponse(artists.index_url(artist_page, artist_q or ""), status_code=303)
        albums = routing.albums
        # `?album=<id>` was the deep link before there was an album page (#65).
        # Now there is one, so redirect rather than opening a modal — links
        # already written into activity entries keep working, and land somewhere
        # better. Kept permanently: those entries are durable, so this URL will
        # be arriving for as long as the store holds them.
        #
        # An id that resolves to nothing still degrades to the normal page plus a
        # notice, never a whole-page 404 or a silently dead link.
        deep_link_missing = False
        if album:
            try:
                return RedirectResponse(
                    f"/album/{_find_album(request, album).id}",
                    status_code=status.HTTP_303_SEE_OTHER,
                )
            except HTTPException as exc:
                if exc.status_code != status.HTTP_404_NOT_FOUND:
                    raise
                deep_link_missing = True
        names, disruptions = _grid_artists(
            request, albums, artist_listing.inventory, ignored_artwork
        )
        ctx = _ctx(
            request,
            albums=_inbox_albums(albums, joined=routing.joined),
            damaged=routing.damaged,
            updates=_review_updates(request, albums, ignored),
            artwork_cards=_artwork_cards(request, albums),
            lyrics_cards=_lyrics_cards(request, albums, routing.timing),
            **_artist_update_ctx(artist_listing),
            **_nfo_create_ctx(nfo_cards),
            total_albums=len(albums),
            sync_status=request.app.state.sync_runner.status(),
            deep_link_missing=deep_link_missing,
            # `?tab=` / `?page=` make the page the user was looking at a real URL
            # (#139): the Library pager pushes them, and the album page's Back link
            # carries them. Unrecognised tab → None, and the script falls back to
            # the remembered one, so a mangled link still lands somewhere sane.
            initial_tab=tab if tab in _INDEX_TABS else None,
            nav_counts=_nav_counts(request, routing, ignored, artist_listing, nfo_cards),
            # The Library grid renders inline, so `?page=` / `?limit=` / `?filter=` /
            # `?q=` are honoured by the HTML itself rather than by a follow-up fetch
            # that would have to be told which page it's on.
            **_library_page_vars(
                albums,
                page,
                _library_limit(request, limit),
                anchor,
                filter,
                _library_search(q),
                ignored=ignored,
                audio=audio,
                timing=routing.timing,
                disruptions=disruptions,
            ),
            album_artists=names,
        )
        response = _templates(request).TemplateResponse(request, "index.html", ctx)
        _remember_library_limit(response, limit)
        return response

    @app.get("/artists", response_class=HTMLResponse, dependencies=[Depends(_artist_names)])
    @_file_response
    def artist_list(
        request: Request,
        ignored: AlbumBookmarks,
        ignored_artwork: NavidromeBookmarks,
        artist_listing: ArtistListingRead,
        nfo_cards: NfosToCreate,
        queued_images: Annotated[frozenset[str] | None, Depends(_queued_images)],
        folder_ignores: Annotated[dict[str, str] | None, Depends(_folder_ignores)],
        routing: InboxRouting = Depends(_inbox_routing),
        artist_page: int = 1,
        artist_q: str | None = None,
        nfo: str | None = None,
        artwork: str | None = None,
        album_filter: Annotated[str | None, Query(alias="albums")] = None,
        updates: str | None = None,
        new: bool = False,
        view: str | None = None,
        remember_view: bool = False,
    ) -> Response:
        albums = routing.albums
        vars_ = _artists_view(
            albums,
            artist_page,
            artist_q,
            listing=artist_listing,
            ignored_artwork=ignored_artwork,
            queued_images=queued_images,
            folder_ignores=folder_ignores,
            root=request.app.state.cfg.paths.music_dir,
            stored=partial(_page_release, request),
            nfo=nfo,
            artwork=artwork,
            album_filter=album_filter,
            updates=updates,
            new=new,
            view=_artists_layout(request, view),
        )
        fragment = (
            request.headers.get("HX-Target") == "artists-rows"
            and request.headers.get("HX-History-Restore-Request") != "true"
        )
        headers = (
            {"HX-Push-Url": str(vars_["url"])}
            if request.headers.get("X-Harmonist-Push-Url")
            else {}
        )
        response: Response = (
            RedirectResponse(str(vars_["url"]), status_code=303)
            if remember_view and not fragment
            else _templates(request).TemplateResponse(
                request,
                "partials/artists_page.html" if fragment else "artists.html",
                _ctx(
                    request,
                    artists_view=vars_,
                    nav_counts=_nav_counts(request, routing, ignored, artist_listing, nfo_cards),
                    standalone_artists=True,
                ),
                headers={**headers, "Vary": "HX-Target, HX-History-Restore-Request, Cookie"},
            )
        )
        if remember_view and request.query_params.get("view") in artists.VIEWS:
            response.set_cookie(
                _ARTISTS_VIEW_COOKIE,
                str(vars_["view"]),
                max_age=_ARTISTS_VIEW_COOKIE_MAX_AGE,
                httponly=True,
                samesite="lax",
            )
        return response

    @app.get("/artist/{artist_key}", response_class=HTMLResponse)
    async def artist_page(
        request: Request,
        artist_key: str,
        ignored_artwork: NavidromeBookmarks,
        page: int = 1,
        artist_page: int = 1,
        artist_q: str = "",
        artist_nfo: str | None = None,
        artist_artwork: str | None = None,
        artist_albums: str | None = None,
        artist_updates: str | None = None,
        artist_new: bool = False,
        artist_view: str | None = None,
        find: str | None = None,
        check: bool = False,
    ) -> Response:
        """An artist's page, drawn from the stored answer whatever its age.

        `check` is the read behind a page whose answer is missing or past the
        TTL, as `?check=1` is an album comparison's (#387, #1054). It goes
        through the TTL, so it asks only while the answer is still due, and the
        page it draws never asks again. It reads MusicBrainz and nothing else:
        filling an NFO in is ↻'s, which the user presses.

        Only a visit reads behind itself. The page's own swaps of
        `#artist-detail` (its refresh on `tasks-changed`, the finder opening
        and closing, the album pages) draw what's stored: a read that failed
        stores nothing, so the answer is still due, and every refresh, which
        nobody asked for, would read MusicBrainz again. A write sends the
        browser to the page, which is a visit."""
        failed = await _check_artist(request, artist_key) if check else None
        ignored = await _album_bookmarks(request)
        ignored_artists = await _artist_bookmarks(request)
        swapped = request.headers.get("HX-Target") == "artist-detail"
        async with _artist_runtime(request) as work:
            runner: ScanRunner = request.app.state.scan_runner
            inventory = await runner.nfo_inventory_async(work.io)
            await _prepare_artist_names(request, inventory, artist_key=artists.page_key(artist_key))
            listed = await work.io.run(partial(_artist_index, request, inventory))
            key = artists.page_key(artist_key) or ""
            while key not in listed:
                if not key:
                    raise HTTPException(status_code=404, detail="artist not found in the library")
                before = listed.keys()
                try:
                    successors = await work.lookup(lambda: work.store.successors(key))
                except activity_store.StoreUnavailableError as exc:
                    raise HTTPException(
                        status.HTTP_503_SERVICE_UNAVAILABLE,
                        "artist history can't be read right now",
                    ) from exc
                # Identification or Undo may have published while SQL waited.
                # Reuse published evidence; only unengaged embedders rescan.
                inventory = await runner.nfo_inventory_async(work.io)
                await _prepare_artist_names(request, inventory, artist_key=key)
                listed = await work.io.run(partial(_artist_index, request, inventory))
                if listed.keys() != before:
                    continue
                moved = next((successor for successor in successors if successor in listed), None)
                if moved is None:
                    raise HTTPException(status_code=404, detail="artist not found in the library")
                suffix = f"?{request.url.query}" if request.url.query else ""
                redirect = RedirectResponse(f"/artist/{moved}{suffix}", status_code=307)
                redirect.headers.add_vary_header("HX-Target")
                return redirect
            last_album_move = None
            history_read = None
            last_move = None
            checked = None
            checked_unavailable = False
            try:
                last_move = await runner.jobs.store.latest_folder_move(key)
                last_album_move = await runner.jobs.store.latest_album_move(key)
                history_read = await work.store.history(key)
            except activity_store.StoreUnavailableError:
                pass  # Logged by the store; the History section reports unavailable.
            profile = inventory.for_artist(key).profile
            if profile and profile.mbid:
                try:
                    checked = await work.store.cached_artist(profile.mbid)
                except activity_store.StoreUnavailableError:
                    checked_unavailable = True
            # Whether an artist without an NFO has been left without one
            # (#1186), which this page is where to take back. None where it
            # can't be read: then the page offers neither, rather than guess.
            nfo_left: datetime | Literal[False] | None = False
            if profile is None and (mbid := listed[key].mbid):
                try:
                    nfo_left = (await runner.jobs.store.artists_left()).get(mbid, False)
                except activity_store.StoreUnavailableError:
                    nfo_left = None  # logged by the store
            # Whom Harmonist has created an NFO for before, which it won't do
            # again without asking (#1411). None where it creates none by
            # itself: without the setting, and while that can't be read.
            nfos_created: Container[str] | None = None
            if (
                profile is None
                and listed[key].mbid
                and request.app.state.cfg.artists.create_nfos
                and _history_kept(request.app)
            ):
                try:
                    nfos_created = await runner.jobs.store.nfos_created()
                except activity_store.StoreUnavailableError:
                    pass  # logged by the store
            # Whether an image is on its way (#1303). Nothing is promised where
            # that can't be read.
            standing = artist_images.Standing()
            if profile and profile.mbid and profile.image_path is None and not checked_unavailable:
                try:
                    wanted = await _wanted_images(
                        work,
                        inventory,
                        runner.music_dir,
                        ignored_artists,
                        io=work.io,
                        checking=request.app.state.cfg.gardener.level != "off",
                        mbid=profile.mbid,
                        stored={profile.mbid: checked} if checked else {},
                    )
                    if profile.mbid in wanted:
                        standing = wanted[profile.mbid].standing
                except activity_store.StoreUnavailableError:
                    pass  # logged by the store
            response = await work.io.run(
                partial(
                    _draw_artist_page,
                    request,
                    artist_key,
                    inventory=inventory,
                    listed=listed,
                    last_album_move=last_album_move,
                    history_read=history_read,
                    last_move=last_move,
                    folder_ignores=await _folder_ignores(request),
                    checked=checked,
                    checked_unavailable=checked_unavailable,
                    page=page,
                    artist_page=artist_page,
                    artist_q=artist_q,
                    artist_nfo=artist_nfo,
                    artist_artwork=artist_artwork,
                    artist_albums=artist_albums,
                    artist_updates=artist_updates,
                    artist_new=artist_new,
                    artist_view=artist_view,
                    find=find,
                    may_read=not (check or swapped),
                    check_failed=failed,
                    ignored=ignored,
                    ignored_artists=ignored_artists,
                    ignored_artwork=ignored_artwork,
                    nfo_left=nfo_left,
                    nfos_created=nfos_created,
                    standing=standing,
                )
            )
        # The address is the same either way, and only a visit carries the read.
        response.headers.add_vary_header("HX-Target")
        return response

    def _draw_artist_page(
        request: Request,
        artist_key: str,
        *,
        inventory: artist_nfo.Inventory,
        listed: Mapping[str, artists.Artist],
        folder_ignores: dict[str, str] | None,
        last_move: FolderMove | None,
        last_album_move: album_moves.Recorded | None,
        history_read: tuple[list[activity_store.StoredEvent], dict[int, activity_store.NfoChanges]]
        | None,
        checked: activity_store.CachedArtist | None,
        checked_unavailable: bool,
        ignored: Mapping[str, activity_store.IgnoredUpdate],
        ignored_artists: Mapping[str, activity_store.IgnoredArtistUpdate],
        ignored_artwork: Mapping[str, str] | None,
        page: int,
        artist_page: int,
        artist_q: str,
        artist_nfo: str | None,
        artist_artwork: str | None,
        artist_albums: str | None,
        artist_updates: str | None,
        artist_new: bool,
        artist_view: str | None,
        find: str | None,
        may_read: bool,
        check_failed: str | None,
        standing: artist_images.Standing,
        nfo_left: datetime | Literal[False] | None = False,
        nfos_created: Container[str] | None = None,
    ) -> Response:
        key = artists.page_key(artist_key) or ""
        artist = listed[key]
        root = request.app.state.cfg.paths.music_dir
        folder = artist_folders.owned(_albums(request), inventory, root).get(key)
        mismatch = folder if folder and folder.mismatch else None
        muted = bool(mismatch and folder_ignores and folder_ignores.get(key) == mismatch.evidence)
        rename = None
        refused = ""
        can_review = not muted and folder_ignores is not None
        if folder and (can_review if mismatch else last_move):
            if history_read is None or not _history_kept(request.app):
                refused = "History is unavailable. A folder rename needs a record for Undo."
            else:
                try:
                    rename = artist_folders.plan(
                        root, key, folder, inventory, None if mismatch else last_move
                    )
                except folder_ops.Unavailable as exc:
                    refused = str(exc)
                except OSError as exc:
                    refused = f"Couldn’t check the folder. {exc}"
        result = inventory.for_artist(artist.key)
        image = inventory.image_for(artist.key)
        artist = replace(artist, nfo_paths=result.candidates, artwork_path=image)
        # Each readable NFO on the page, by the handle a request names it with.
        files = [
            (id_registry.get_or_mint(profile.path), profile)
            for profile in inventory.by_key.get(artist.key, ())
        ]
        # The NFO whose finder is open (#938). One that isn't identified always
        # has it, as a new album has its release search. An identified one has
        # it once its edit button asks, in `find`. An album's edit button
        # un-matches the album; doing that to an NFO would write the file just
        # to look, so the address keeps "open" instead, through a reload and
        # the page's own redraws. A `find` naming no file here opens nothing.
        finding = next(((k, p) for k, p in files if p.mbid is None or k == find), None)
        opened = finding[0] if finding and finding[1].mbid else None
        artwork_finding = navidrome.findings(
            listed.values(), inventory, root, only=key, ignored=ignored_artwork
        ).get(key)
        grid = _library_page_vars(
            list(artist.albums),
            page,
            _library_limit(request, None),
            ignored=ignored,
            disruptions=artwork_finding.restored
            if artwork_finding and not artwork_finding.ignored
            else (),
        )
        layout = _artists_layout(request, artist_view)
        # The same tiles retain the return context for this artist and album page.
        query = {
            "from_artist": artist.key,
            "from_page": str(grid["page"]),
            "artist_page": str(max(1, artist_page)),
            "artist_q": artist_q[:100],
            "artist_view": layout,
        }
        if artist_nfo:
            query["artist_nfo"] = artist_nfo
        if artist_artwork:
            query["artist_artwork"] = artist_artwork
        if artist_albums:
            query["artist_albums"] = artist_albums
        if artist_updates:
            query["artist_updates"] = artist_updates
        if artist_new:
            query["artist_new"] = "true"

        def location(number: int, finder: str | None = opened) -> str:
            return artists.detail_url(
                artist.key,
                page=number,
                artist_page=max(1, artist_page),
                artist_q=artist_q[:100],
                artist_nfo=artist_nfo,
                artist_artwork=artist_artwork,
                artist_albums=artist_albums,
                artist_updates=artist_updates,
                artist_new=artist_new,
                artist_view=layout,
                find=finder,
            )

        # What Harmonist wrote into this artist's NFOs, and the Undo for each
        # write (#981). "Couldn't read" is not "nothing recorded" (#104).
        history_unavailable = history_read is None
        history, detail = history_read if history_read is not None else ([], {})
        # As with NFO changes, keep Undo on the visible Activity row even
        # when "Show details" is off. The POST still names the audit record.
        undo_row = rename.undo if rename else None
        if undo_row:
            action = next((e.action_id for e in history if e.id == undo_row), None)
            if action:
                undo_row = next(
                    (
                        e.id
                        for e in history
                        if e.action_id == action and e.source == activity_store.Source.ACTIVITY
                    ),
                    undo_row,
                )
        result, history_writes = _artist_page_files(
            result, request.app.state.cfg.paths.music_dir, inventory, history, detail
        )

        # When MusicBrainz was last read for the NFO's artist, and why the file
        # has no biography if it has none (#1022), both from the stored answer:
        # drawing the page asks nobody. "Couldn't read" is not "not yet". An
        # answer that's missing or past the TTL is read again behind a visit
        # (#1054), never behind the page that read drew or the page's own swaps.
        due = (
            may_read
            and not checked_unavailable
            and result.profile is not None
            and result.profile.mbid is not None
            and mb_cache.artist_answer_due(checked)
        )
        unavailable = bool(
            result.profile and result.profile.biography_digest and not result.profile.biography
        )
        updates = {} if unavailable else _file_updates(files, checked, detail)
        # Where Create would put this artist's NFO, or why nowhere (#1181). None
        # for one who has an NFO, or whom no album credits.
        place = artists.nfo_places(
            list(listed.values()), inventory, request.app.state.cfg.paths.music_dir
        ).get(artist.key)
        # Whether Harmonist creates it without asking, unless they're left
        # without one, by what its own pass goes by (#1411).
        creates = (
            nfos_created is not None
            and place is not None
            and place.folder is not None
            and _nfo_held(artists.NfoToCreate(artist, place.folder, ()), nfos_created) is None
        )

        return _templates(request).TemplateResponse(
            request,
            "artist.html",
            _ctx(
                request,
                **grid,
                album_artists=_album_artists(listed),
                artist=artist,
                # The link to MusicBrainz names the artist as MusicBrainz does,
                # so a canonical name that has drifted from it shows (#1001). It
                # has the canonical name until MusicBrainz's is known.
                artist_musicbrainz=artists.musicbrainz_name(
                    artist,
                    partial(_page_release, request),
                    checked.payload if checked is not None else None,
                )
                or artist,
                artist_badges=artists.badges(
                    artist, artwork_finding, mismatch=bool(mismatch and not muted)
                ),
                album_undo=album_moves.undo_button(
                    root,
                    key,
                    artist.albums,
                    inventory,
                    history,
                    last_album_move if _history_kept(request.app) else None,
                ),
                move_offer=album_moves.offer(
                    root,
                    key,
                    artist.albums,
                    inventory,
                    artwork_finding,
                    available=history_read is not None
                    and _history_kept(request.app)
                    and ignored_artwork is not None,
                ),
                artwork_finding=artwork_finding,
                artwork_artist=artist,
                artwork_evidence=artwork_finding.evidence(key, inventory, root)
                if artwork_finding and ignored_artwork is not None
                else None,
                mismatch=mismatch,
                folder_muted=muted,
                folder_preference=folder_ignores is not None,
                folder_changes=artist_folders.changes(mismatch.path.name, mismatch.credit)
                if mismatch
                else (),
                folder_rename=rename,
                folder_undo_row=undo_row,
                folder_refused=refused,
                nfo=result,
                nfo_files=files,
                nfo_place=place,
                nfo_creates=creates,
                # And whether it's about to, so that Create would only do
                # what's coming.
                nfo_coming=creates and nfo_left is False,
                # Whether they've been left without one (#1186): when, False
                # where not, None where that can't be read.
                nfo_left=nfo_left,
                # The file being found, where an identified file's edit button
                # leads, and where Cancel goes back to.
                artist_finding=finding,
                artist_find_url=lambda file_key: location(grid["page"], file_key),
                artist_find_close_url=location(grid["page"], None),
                # What each file's folder's albums offer, as on its Inbox card (#996).
                nfo_hints=artists.folder_hints(
                    inventory.by_key.get(artist.key, ()),
                    [a for a in _albums(request) if a.state in _TERMINAL_STATES],
                    request.app.state.cfg.paths.music_dir,
                    partial(_page_release, request),
                ),
                history=history,
                history_writes=history_writes,
                history_unavailable=history_unavailable,
                # Wikipedia is credited while the file holds the text Harmonist
                # took from it (#1018).
                biography_credit=nfo_history.credit_for(
                    history_writes,
                    "biography",
                    result.profile.biography if result.profile else None,
                ),
                artist_checked=checked,
                artist_checked_unavailable=checked_unavailable,
                artist_check_url=f"{location(grid['page'])}&check=1" if due else None,
                artist_check_failed=check_failed,
                nfo_updates=updates,
                artist_about=_artist_about(result.profile, updates),
                # Ignore until MusicBrainz changes, beneath the update (#1078).
                artist_ignore=_artist_ignore(
                    result.profile, checked, updates.values(), ignored_artists
                ),
                artist_mbid=result.profile.mbid if result.profile else None,
                artist_key=artist.key,
                biography_note="Biography unavailable"
                if unavailable
                else artist_fill.note(checked),
                biography_unlinked=not unavailable and artist_fill.unlinked(checked),
                artist_image=image is not None,
                artist_image_url=inventory.image_url(artist.key),
                # The name of what the Image section replaces, for its heading.
                artist_image_name=image.name if image is not None else None,
                # The picture's source is credited while it is the file
                # Harmonist wrote, and an identified artist without one says
                # why (#1020).
                picture_credit=nfo_history.picture_credit_for(history_writes, image),
                picture_note=_picture_note(result.profile, checked, image, standing),
                artist_back_url=artists.index_url(
                    max(1, artist_page),
                    artist_q[:100],
                    nfo=artist_nfo,
                    artwork=artist_artwork,
                    albums=artist_albums,
                    updates=artist_updates,
                    new=artist_new,
                    view=layout,
                ),
                artist_album_query=urlencode(query),
                artist_previous=location(grid["prev_page"]) if grid["prev_page"] else None,
                artist_next=location(grid["next_page"]) if grid["next_page"] else None,
                artist_refresh_url=location(grid["page"]),
                nfo_modified=(
                    datetime.fromtimestamp(result.profile.modified_ns / 1e9, UTC)
                    if result.profile
                    else None
                ),
            ),
        )

    @app.get("/artist/{artist_key}/image")
    @_file_response
    def artist_image(request: Request, artist_key: str) -> Response:
        runner: ScanRunner = request.app.state.scan_runner
        if runner.is_engaged():
            identity = artists.page_key(artist_key)
            found = runner.artist_inventory(identity)
            if found is None:
                raise HTTPException(status_code=404, detail="artist not found in the library")
            inventory = found
        else:
            inventory = _nfo_inventory(request)
            identity = _artist_for(request, artist_key, inventory).key
        try:
            image = inventory.image_for(identity)
            if image is None:
                raise HTTPException(status_code=404, detail="local artist artwork not found")
            if image.stat().st_size > artist_nfo.IMAGE_LIMIT:
                raise HTTPException(status_code=413, detail="artist artwork exceeds 20 MiB")
            info = image.stat()
            response = FileResponse(
                image,
                stat_result=info,
                headers={
                    **_REVALIDATE,
                    "ETag": f'"{info.st_mtime_ns}-{info.st_ctime_ns}-{info.st_size}-{info.st_ino}"',
                },
            )
            return _not_modified(request, response.headers["etag"]) or response
        except OSError as exc:
            log.exception("Could not serve local artist artwork")
            raise HTTPException(status_code=503, detail="local artist artwork unavailable") from exc

    @app.get("/artist/{artist_key}/images", response_class=HTMLResponse)
    async def artist_images_section(
        request: Request,
        artist_key: str,
        check: bool = False,
        reread: bool = False,
        use: str = "",
        candidate: str = "",
        pick: str = "",
        drop: str = "",
    ) -> Response:
        """An artist page's Image section (#1400), which asks for itself when
        it's opened, and takes the parameters an album's Artwork section does:
        `check` asks the services what they have unless they've answered
        lately, `reread` asks whatever they answered, `use` is the image
        chosen so far, `candidate` the one the picker shows, and `pick` and
        `drop` choose that one and take the choice back. It writes nothing."""
        async with _artist_runtime(request) as work:
            return await _artist_image_section(
                request,
                work,
                artist_key,
                check=check,
                again=reread,
                use=candidate if pick else "" if drop else use,
                candidate=candidate,
            )

    @app.get("/artist/{artist_key}/images/{image_id}")
    async def artist_candidate_image(request: Request, artist_key: str, image_id: str) -> Response:
        """One of the images the section offers, through Harmonist, so the page
        talks to one host. Only an image listed for this artist is fetched.

        Asked about again each time it's drawn, unlike an album's candidates:
        an address on Commons can come to serve another image."""
        async with _artist_runtime(request) as work:
            _profile, listed = await _image_candidate(request, work, artist_key, image_id)
            image = await _fetch_choice(request, work, listed)
        if image is None:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "image unavailable")
        etag = f'"{image.art.digest}"'
        return _not_modified(request, etag) or Response(
            image.data, media_type=image.art.mime, headers={"ETag": etag, **_REVALIDATE}
        )

    @app.get("/artist/{artist_key}/images/{image_id}/facts", response_class=HTMLResponse)
    async def artist_candidate_facts(
        request: Request, artist_key: str, image_id: str, showing: str = ""
    ) -> Response:
        """The facts line of one of the section's images, asked for the first
        time it's shown, as an album's candidates' are (#659), and whether it's
        the one the artist has, whose digest is `showing`."""
        async with _artist_runtime(request) as work:
            profile, listed = await _image_candidate(request, work, artist_key, image_id)
            image = await _fetch_choice(request, work, listed)
            current = image is not None and artist_choices.has_already(
                listed, image.art, showing, lacks_address=not profile.image_ref
            )
            return await work.io.run(
                lambda: _templates(request).TemplateResponse(
                    request,
                    "partials/_candidate_facts.html",
                    {
                        "facts": artwork.describe(image.art) if image else "couldn't be fetched",
                        "oversize": False,
                        "current": current,
                    },
                )
            )

    @app.post("/artist/{artist_key}/images", response_class=HTMLResponse)
    async def apply_artist_image(
        request: Request,
        artist_key: str,
        use: str = Form(...),
        digest: str = Form(...),
        showing: str = Form(""),
    ) -> Response:
        """Write the image the section shows under After Apply (#1400).

        `digest` is that image's and `showing` the one under Now, or "" for
        none. Nothing is written unless both are still what the page showed:
        the section comes back as it would be now, to be looked at again."""
        request.state.skip_rescan = True
        async with _artist_runtime(request) as work:
            again = partial(_artist_image_section, request, work, artist_key)
            profile = await _choosing_profile(request, work, artist_key)
            chosen = (await _image_listing(request, work, profile)).get(use)
            image = await _fetch_choice(request, work, chosen) if chosen else None
            if chosen is None or image is None:
                return await again(use=use)  # Which finds the same, and says it.
            if image.art.digest != digest:
                return await again(use=use, notice=_IMAGE_MOVED)
            try:
                told = await work.write(
                    profile.path,
                    lambda: _serialized_artist(
                        profile.path,
                        lambda: _replace_artist_image(request, profile, chosen, image, showing),
                    ),
                )
            except artist_work.Stopping:
                return await again(use=use, notice="Harmonist is stopping; nothing was written.")
            except nfo_history.PictureChangedError:
                # The scan may not have noticed yet either.
                runner: ScanRunner = request.app.state.scan_runner
                await work.io.run(partial(runner.refresh_nfo, profile.path))
                return await again(use=use, notice=_IMAGE_MOVED)
            except (OSError, nfo_writer.NfoWriteError) as exc:
                return await again(use=use, notice=f"Nothing was written: {exc}.")
            response = await again(candidate=use)
            response.headers.update(told)
            return response

    @app.get("/artist/{artist_key}/search", response_class=HTMLResponse)
    async def artist_search(
        request: Request, artist_key: str, file: str, name: str = ""
    ) -> Response:
        """MusicBrainz artists by name, each with Identify, for one of this
        page's NFOs (#981). A search the user asked for, so never cached."""
        async with _artist_runtime(request) as work:
            await work.io.run(lambda: _nfo_file(_nfo_inventory(request), artist_key, file))
            try:
                results, total = await work.lookup(lambda: mb_search.search_artists_async(name))
            except mb_search.MBSearchError as exc:
                log.warning("artist search failed: %s", exc, extra=_LOG_ONLY)
                return await work.io.run(
                    partial(
                        _artist_results,
                        request,
                        artist_key,
                        file,
                        error="Couldn't search MusicBrainz. Try again later.",
                    )
                )
            return await work.io.run(
                partial(
                    _artist_results,
                    request,
                    artist_key,
                    file,
                    results=results,
                    total=total,
                    query=name.strip(),
                )
            )

    @app.get("/artist/{artist_key}/lookup", response_class=HTMLResponse)
    async def artist_lookup(
        request: Request, artist_key: str, file: str, artist: str = ""
    ) -> Response:
        """The MusicBrainz artist a pasted URL or MBID names, listed as a search
        finds one (#981)."""
        async with _artist_runtime(request) as work:
            await work.io.run(lambda: _nfo_file(_nfo_inventory(request), artist_key, file))
            try:
                mbid = _artist_input(artist)
                if mbid is None:
                    raise _NoArtist("That isn't a MusicBrainz artist URL or MBID.")
                read = await work.lookup(
                    lambda: _fetch_artist_async(
                        mbid, work, deadline=asyncio.get_running_loop().time() + 30
                    )
                )
                answer = read.payload
            except _NoArtist as exc:
                return await work.io.run(
                    partial(_artist_results, request, artist_key, file, error=str(exc))
                )
            return await work.io.run(
                partial(
                    _artist_results,
                    request,
                    artist_key,
                    file,
                    results=[mb_lookup.artist_summary(answer)],
                )
            )

    @app.post("/artist/{artist_key}/identify", response_class=HTMLResponse)
    async def artist_identify(
        request: Request, artist_key: str, file: str = Form(...), artist: str = Form(...)
    ) -> Response:
        mbid = _artist_input(artist)
        if mbid is None:
            return _identify_problem("That isn't a MusicBrainz artist URL or MBID.")
        request.state.skip_rescan = True
        async with _artist_runtime(request) as work:
            try:
                profile, data, answer, filled = await work.lookup(
                    lambda: _gather_artist(request, work, artist_key, file, mbid)
                )
                return await work.write(
                    profile.path,
                    lambda: _serialized_artist(
                        profile.path,
                        lambda: _identify_complete(request, profile, data, answer.payload, filled),
                    ),
                    prepare=lambda: filled.keep(answer, work.store),
                )
            except _NoArtist as exc:
                return _identify_problem(str(exc))
            except TimeoutError:
                return _identify_problem(
                    "MusicBrainz didn't answer within 30 seconds. Try again later."
                )
            except artist_work.Stopping:
                return _identify_problem("Harmonist is stopping; nothing was written.")
            except (OSError, nfo_writer.NfoWriteError) as exc:
                return _identify_problem(f"Nothing was written: {exc}")

    def _identify_complete(
        request: Request,
        profile: artist_nfo.Profile,
        data: bytes,
        answer: Mapping[str, Any],
        filled: artist_fill.Filled,
    ) -> Response:
        """Fill in one of this page's NFOs from a MusicBrainz artist, and record
        it (#981), with a biography from the Wikipedia article MusicBrainz links
        the artist to where the file has none (#1018), and a picture where its
        folder has none (#1020).

        The row that was pressed is all the review there is, so this writes
        what MusicBrainz says now. A failure answers 200 with the reason, which
        lands above the rows. A biography or picture that can't be fetched
        doesn't stop the identification: the rest is written, and the answer
        says so."""
        cfg = request.app.state.cfg
        root = cfg.paths.music_dir
        try:
            written = nfo_history.write(
                profile.path,
                root=root,
                expected=data,
                wanted=nfo_writer.mapped(answer) | filled.wanted,
                credits=filled.credits,
                picture=filled.picture,
            )
        except OSError as exc:
            return _identify_problem(f"Couldn't read the folder: {exc.strerror}")
        except nfo_writer.NfoChangedError:
            return _identify_problem("The file has just changed, so nothing was written.")
        except nfo_writer.NfoWriteError as exc:
            activity.record(
                f"Couldn't write the artist NFO — {exc}",
                Level.ERROR,
                artist_id=profile.key,
                artist_label=profile.name or profile.path.parent.name,
            )
            return _identify_problem(f"Nothing was written: {exc}")
        failures = _filled_failures(filled, written)
        level = Level.WARNING if failures else Level.INFO
        if written is None:
            # A lookup that failed is still a failure to report in Activity,
            # though nothing was written.
            return _close_finder(
                request,
                _flash_response(
                    "Nothing to change",
                    "; ".join(["the file already holds what MusicBrainz says", *failures]),
                    level=level,
                    tasks_changed=False,
                    artist=(profile.key, profile.name or profile.path.parent.name),
                    record_activity=bool(failures),
                ),
                profile.key,
            )
        return _artist_written(
            request,
            written,
            profile.path,
            "Identified" if "musicbrainzartistid" in written.changes else "Filled in",
            _filled_details(_relative_path(profile.path, root), written, failures),
            level=level,
        )

    @app.post("/artist/{artist_key}/create-nfo", response_class=HTMLResponse)
    async def artist_create_nfo(request: Request, artist_key: str) -> Response:
        """Create the NFO of an artist who has none, in the folder named after
        them (#1181), holding what Identify would write into an empty one.

        The page says who the artist is and the scan says where, so the request
        carries neither. Nothing is written where there's no such folder now, or
        where an NFO has appeared since. One Harmonist is about to create anyway
        is still created here: the button waits then (#1411), but a page drawn
        earlier can ask."""
        request.state.skip_rescan = True
        async with _artist_runtime(request) as work:

            def problem(reason: str, *, redraw: bool = False) -> Response:
                # Recording nothing, this only renders: it needs no worker, and
                # there may be none left when Harmonist is stopping.
                return _flash_response(
                    "Couldn't create the NFO",
                    reason,
                    level=Level.WARNING,
                    tasks_changed=redraw,
                    record_activity=False,
                )

            try:
                path, answer, filled = await work.lookup(
                    lambda: _gather_new_nfo(request, work, artist_key)
                )
                return await work.write(
                    path,
                    lambda: _serialized_artist(
                        path,
                        lambda: _create_complete(request, artist_key, path, answer.payload, filled),
                    ),
                    prepare=lambda: filled.keep(answer, work.store),
                )
            except _NoArtist as exc:
                return problem(str(exc), redraw=True)
            except TimeoutError:
                return problem("MusicBrainz didn't answer within 30 seconds")
            except artist_work.Stopping:
                return problem("Harmonist is stopping")
            except OSError as exc:
                return problem(f"couldn't read the folder: {exc.strerror}")

    def _create_complete(
        request: Request,
        artist_key: str,
        path: Path,
        answer: Mapping[str, Any],
        filled: artist_fill.Filled,
    ) -> Response:
        """Write and record the new file, as `_identify_complete` fills in one
        that's there. A biography or picture that can't be fetched is said, and
        doesn't stop the rest."""
        root = request.app.state.cfg.paths.music_dir
        key = artists.page_key(artist_key) or ""
        try:
            written = nfo_history.create(
                path,
                root=root,
                key=key,
                wanted=nfo_writer.mapped(answer) | filled.wanted,
                credits=filled.credits,
                picture=filled.picture,
            )
        except nfo_writer.NfoExistsError:
            # The page offered this from a scan that hadn't seen the file.
            request.app.state.scan_runner.refresh_nfo(path)
            return _flash_response(
                "Couldn't create the NFO",
                f"{_relative_path(path, root)} is there already",
                level=Level.WARNING,
                record_activity=False,
            )
        except nfo_writer.NfoWriteError as exc:
            return _flash_response(
                "Couldn't create the NFO",
                str(exc),
                level=Level.ERROR,
                tasks_changed=False,
                artist=(key, str(answer.get("name") or path.parent.name)),
            )
        failures = _filled_failures(filled, written)
        if mbid := artists.mbid(artist_key):
            try:
                # Creating one takes back leaving the artist without one (#1186).
                activity_store.take_back_left(mbid)
            except activity_store.StoreUnavailableError:
                pass  # Logged by the store; with an NFO there, it hides nothing.
        return _artist_written(
            request,
            written,
            path,
            "Created NFO",
            _filled_details(_relative_path(path, root), written, failures),
            level=Level.WARNING if failures else Level.INFO,
        )

    @app.post("/artist/{artist_key}/refresh", response_class=HTMLResponse)
    async def artist_refresh(request: Request, artist_key: str, file: str = Form(...)) -> Response:
        request.state.skip_rescan = True
        async with _artist_runtime(request) as work:
            try:
                profile, data, _answer, filled = await work.lookup(
                    lambda: _gather_artist(request, work, artist_key, file, None)
                )
                return await work.write(
                    profile.path,
                    lambda: _serialized_artist(
                        profile.path,
                        lambda: _refresh_complete(request, profile, data, _answer.payload, filled),
                    ),
                    prepare=lambda: filled.keep(_answer, work.store),
                )
            except artist_work.Stopping:
                return _flash_response(
                    "Not filled in",
                    "Harmonist is stopping; nothing was written",
                    level=Level.WARNING,
                    tasks_changed=False,
                    record_activity=False,
                )
            except (_NoArtist, TimeoutError, OSError, nfo_writer.NfoWriteError) as exc:
                details = (
                    "MusicBrainz didn't answer within 30 seconds; try again later"
                    if isinstance(exc, TimeoutError)
                    else str(exc)
                )
                return await work.io.run(
                    lambda: _flash_response(
                        "Not filled in",
                        details,
                        level=Level.WARNING,
                        tasks_changed=False,
                    )
                )

    def _refresh_complete(
        request: Request,
        profile: artist_nfo.Profile,
        data: bytes,
        answer: Mapping[str, Any],
        filled: artist_fill.Filled,
    ) -> Response:
        """Read an identified artist from MusicBrainz again, keep the answer,
        and fill in what its NFO lacks (#1022): additions only, as an album's
        re-read doesn't re-tag. Where MusicBrainz now says something else about
        a mapped field, writing it is step 2's update, with its own review. A
        biography where the file has none, and a picture where its folder has
        none (#1020), are what there is to fill in.

        The page is drawn again whatever happens, since the date it shows has
        moved. A read that fills nothing in says nothing: the page shows it."""
        mbid = profile.mbid
        if mbid is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "this NFO isn't identified")
        artist = (profile.key, profile.name or profile.path.parent.name)
        cfg = request.app.state.cfg
        root = cfg.paths.music_dir
        try:
            written = nfo_history.write(
                profile.path,
                root=root,
                expected=data,
                wanted=filled.wanted,
                credits=filled.credits,
                picture=filled.picture,
            )
        except OSError as exc:
            return _flash_response(
                "Not filled in",
                f"couldn't read the file or its folder: {exc.strerror}",
                level=Level.ERROR,
                tasks_changed=False,
                artist=artist,
            )
        except nfo_writer.NfoChangedError:
            return _flash_response(
                "Not filled in",
                "the file has just changed, so nothing was written",
                level=Level.WARNING,
                tasks_changed=False,
                artist=artist,
            )
        except nfo_writer.NfoWriteError as exc:
            return _flash_response(
                "Couldn't write the artist NFO",
                str(exc),
                level=Level.ERROR,
                tasks_changed=False,
                artist=artist,
            )
        failures = _filled_failures(filled, written)
        if written is not None:
            return _artist_written(
                request,
                written,
                profile.path,
                "Filled in",
                _filled_details(_relative_path(profile.path, root), written, failures),
                level=Level.WARNING if failures else Level.INFO,
            )
        if failures:
            response = _flash_response(
                "Not filled in",
                "; ".join(failures),
                level=Level.WARNING,
                tasks_changed=False,
                artist=artist,
            )
        else:
            response = _quiet_response(tasks_changed=False)
        return _close_finder(request, response, profile.key)

    @app.post("/artist/{artist_key}/update", response_class=HTMLResponse)
    async def artist_update(
        request: Request, artist_key: str, file: str = Form(...), token: str = Form(...)
    ) -> Response:
        """Write the update an identified NFO's page showed (#1054): what
        MusicBrainz's stored answer says that the file doesn't.

        It writes what was shown, or nothing, as a reviewed write does (#532),
        so it asks MusicBrainz nothing: a page whose answer was past the TTL
        read the artist again before Apply could be pressed. `token` names the
        update the page was drawn with, and the update is judged again from the
        file and the stored answer as they are now; if either has moved, the page is drawn
        again to show what there is now. A merge in it is written with the rest,
        as a release's is (#268)."""
        request.state.skip_rescan = True
        async with _artist_runtime(request) as work:
            try:
                profile, data = await work.lookup(
                    lambda: work.io.run(lambda: _update_inputs(request, artist_key, file))
                )
                update = await work.lookup(
                    lambda: _judged_now(work, profile.mbid, data, io=work.io)
                )
                if update is None or update.token != token:
                    return await work.io.run(
                        lambda: _close_finder(
                            request,
                            _flash_response(
                                "Not updated",
                                "the file or MusicBrainz's answer has changed since the page "
                                "was drawn",
                                level=Level.WARNING,
                                tasks_changed=False,
                                record_activity=False,
                            ),
                            profile.key,
                        )
                    )
                return await work.write_async(
                    profile.path,
                    lambda: _update_complete(request, work, profile, data, update),
                )
            except artist_work.Stopping:
                return _flash_response(
                    "Not updated",
                    "Harmonist is stopping; nothing was written",
                    level=Level.WARNING,
                    tasks_changed=False,
                    record_activity=False,
                )
            except (OSError, nfo_writer.NfoWriteError, activity_store.StoreUnavailableError) as exc:
                details = (
                    "the stored answer can't be read right now"
                    if isinstance(exc, activity_store.StoreUnavailableError)
                    else f"couldn't read the file: {exc.strerror}"
                    if isinstance(exc, OSError)
                    else str(exc)
                )
                return await work.io.run(
                    lambda: _flash_response(
                        "Not updated", details, level=Level.WARNING, tasks_changed=False
                    )
                )

    async def _update_complete(
        request: Request,
        work: artist_work.ArtistWork,
        profile: artist_nfo.Profile,
        data: bytes,
        update: artist_updates.Update,
    ) -> Response:
        """Validate after admission, then finish the file write and its records."""
        root = request.app.state.cfg.paths.music_dir
        artist = (profile.key, profile.name or profile.path.parent.name)

        def write(latest: artist_updates.Update) -> Response:
            written = _write_artist_update(root, profile, data, latest)
            if written is None:
                return _close_finder(request, _quiet_response(tasks_changed=False), profile.key)
            details, level = _updated_details(root, profile.path, latest, written)
            return _artist_written(request, written, profile.path, "Updated", details, level=level)

        try:
            latest = await _validated_artist_update(work, profile, data, update.token)
            return await work.write_io.run(
                lambda: _serialized_artist(profile.path, lambda: write(latest))
            )
        except _UpdateMoved:
            return await work.write_io.run(
                lambda: _close_finder(
                    request,
                    _flash_response(
                        "Not updated",
                        "MusicBrainz's answer has changed since the page was drawn",
                        level=Level.WARNING,
                        tasks_changed=False,
                        record_activity=False,
                    ),
                    profile.key,
                )
            )
        except _UpdateRefused as refused:
            return await work.write_io.run(
                partial(
                    _flash_response,
                    refused.verb,
                    refused.details,
                    level=refused.level,
                    tasks_changed=False,
                    artist=artist,
                )
            )

    def _folder_inventory(runner: ScanRunner) -> artist_nfo.Inventory:
        return runner.nfo_inventory() if runner.is_engaged() else runner.scan_nfos_now()

    async def _album_move_plan(
        app: FastAPI,
        key: str,
        event_id: int | None,
        *,
        fresh: bool = False,
        album_id: str | None = None,
    ) -> album_moves.Plan:
        runner: ScanRunner = app.state.scan_runner
        if not _history_kept(app):
            raise folder_ops.Unavailable("A folder move needs History for Undo.")
        undo = None
        if event_id is not None:
            undo = await runner.jobs.store.latest_album_move(key)
            if not undo or undo.event_id != event_id:
                raise folder_ops.Unavailable("This album move is no longer available to undo.")
        ignored = await runner.jobs.store.ignored_navidrome_artwork()

        def check() -> album_moves.Plan:
            if fresh:
                albums, inventory = runner.scan_for_move()
            else:
                albums, inventory = _library_albums(app), _folder_inventory(runner)
            eligible = [a for a in albums if a.state in _TERMINAL_STATES]
            index = artists.build_index(eligible, inventory)
            finding = navidrome.findings(
                index, inventory, runner.music_dir, only=key, ignored=ignored
            ).get(key)
            if not undo and finding and finding.ignored:
                raise folder_ops.Unavailable("The artist artwork warning has been dismissed.")
            return album_moves.plan(
                runner.music_dir, key, eligible, inventory, finding, undo, album_id=album_id
            )

        io = runner.jobs.write_io if fresh else runner.jobs.io
        return await io.run(check)

    @app.post("/artist/{artist_key}/move-albums", response_class=HTMLResponse)
    async def move_albums(
        request: Request, artist_key: str, token: str = Form(...), event_id: int | None = Form(None)
    ) -> Response:
        return await _folder_action(request, artist_key, token, event_id, rename=False)

    async def _folder_action(
        request: Request, artist_key: str, token: str, event_id: int | None, *, rename: bool
    ) -> Response:
        """Detail pages keep their own confirmation, group moves and Undo."""
        request.state.skip_rescan = True
        key = artists.mbid(artist_key) or ""
        try:
            proposed = (
                await _folder_plan(request.app, key, event_id)
                if rename
                else await _album_move_plan(request.app, key, event_id)
            )
            if proposed.token != token:
                raise folder_ops.Unavailable(_changed(rename))
            async with _artist_runtime(request) as work:
                result = await work.write_async(
                    proposed.nfo, partial(_commit_folders, request.app, key, proposed)
                )
        except (
            folder_ops.Unavailable,
            album_writes.Busy,
            activity_store.StoreUnavailableError,
        ) as exc:
            reason = str(exc)
        except OSError:
            reason = "Couldn’t verify the folders. Check the paths and permissions."
        except artist_work.Stopping:
            reason = "Harmonist is stopping."
        else:
            response = await _flash_response_async(
                request,
                result.verb,
                result.details,
                artist=(key, result.label),
                level=result.level,
                status_code=409 if result.failed else 200,
                record_activity=False,
            )
            if (
                not rename
                and not result.failed
                and urlsplit(request.headers.get("HX-Current-URL", "")).path.startswith("/album/")
            ):
                response.headers["HX-Refresh"] = "true"
            return response
        folder_inbox.invalidate()
        return await _flash_response_async(
            request,
            "Folder not renamed" if rename else "Albums not moved",
            reason,
            level=Level.WARNING,
            status_code=409,
            tasks_changed=rename,
            record_activity=False,
        )

    def _changed(rename: bool) -> str:
        if rename:
            return "The folder or its albums changed. Review the rename again."
        return "The albums changed. Reload the page and try again."

    async def _commit_folders(
        app: FastAPI,
        key: str,
        proposed: artist_folders.Plan | album_moves.Plan,
        *,
        album_id: str | None = None,
    ) -> _FolderResult:
        """One reviewed write. Both surfaces own the artist path already.
        Hold both trees through the fresh scan, audit, write and publication."""
        runner: ScanRunner = app.state.scan_runner
        root, jobs = runner.music_dir, runner.jobs
        if isinstance(proposed, artist_folders.Plan):
            paths = [root / proposed.source, root / proposed.target]
        else:
            paths = [root / p for f in proposed.folders for p in (f.source, f.target)]
        reservation = await jobs.writes.reserve_async(paths, jobs.io, interactive=True)

        async def complete() -> _FolderResult:
            if isinstance(proposed, artist_folders.Plan):
                rename = await _folder_plan(app, key, proposed.undo, fresh=True)
                if rename.token != proposed.token or rename.nfo != proposed.nfo:
                    raise folder_ops.Unavailable(_changed(True))
                result = await _rename_artist(runner, key, rename)
            else:
                move = await _album_move_plan(
                    app, key, proposed.undo, fresh=True, album_id=album_id
                )
                if move.token != proposed.token or move.nfo != proposed.nfo:
                    raise folder_ops.Unavailable(_changed(False))
                try:
                    await album_moves.apply(jobs, root, key, move)
                except (folder_ops.Unavailable, activity_store.StoreUnavailableError) as exc:
                    result = _FolderResult(
                        "Move stopped", str(exc), move.artist, Level.ERROR, failed=True
                    )
                else:
                    result = _FolderResult(
                        "Undid album move" if move.undo else "Moved album folders",
                        " · ".join(f"{f.source} → {f.target}" for f in move.folders),
                        move.artist,
                    )
            folder_inbox.invalidate()
            if runner.is_engaged():
                try:
                    await reservation.publish_tree(
                        jobs.write_io, partial(runner.refresh_now, moved=reservation.paths)
                    )
                except OSError:
                    # The reservation requests a recovery scan when released.
                    result = replace(
                        result,
                        level=Level.ERROR,
                        details=result.details
                        + ". Couldn’t refresh the library. Rescan to check the paths.",
                    )
            await activity.record_async(
                jobs.store.events,
                f"{result.verb} — {result.details}",
                result.level,
                artist_id=key,
                artist_label=result.label,
            )
            return result

        return await reservation.run_complete_async(complete, jobs.write_io)

    async def _rename_artist(
        runner: ScanRunner, key: str, move: artist_folders.Plan
    ) -> _FolderResult:
        jobs = runner.jobs
        audit_id = await audit.record_async(
            jobs.store.events,
            "artist.folder.rename",
            artist_id=key,
            source=move.source,
            destination=move.target,
            undo=move.undo,
        )
        if audit_id is None:
            raise folder_ops.Unavailable("Couldn’t record this rename in History. Try again.")
        try:
            await jobs.write_io.run(partial(artist_folders.rename, runner.music_dir, move))
        except (folder_ops.Unavailable, OSError) as exc:
            return _FolderResult(
                "Folder not renamed", str(exc), move.source.name, Level.WARNING, failed=True
            )
        record = FolderMove(audit_id, str(move.source), str(move.target), move.identity)
        details = f"{move.source} → {move.target}"
        level = Level.INFO
        try:
            await jobs.store.record_folder_move(key, record, move.aliases)
        except activity_store.StoreUnavailableError:
            details += ". Couldn’t save Undo and the old album links."
            level = Level.ERROR
        return _FolderResult(
            "Undid folder rename" if move.undo else "Renamed folder",
            details,
            move.source.name if move.undo else move.target.name,
            level,
        )

    async def _apply_folder_fix(
        work: artist_work.ArtistWork, card: findability.Proposal
    ) -> bool | str:
        key = card.artist.key
        write = partial(
            _commit_folders, app, key, card.plan, album_id=card.album.id if card.album else None
        )
        try:
            result = await _pass_write(work, card.plan.nfo, write)
        except (
            folder_ops.Unavailable,
            album_writes.Busy,
            activity_store.StoreUnavailableError,
        ) as exc:
            reason = str(exc)
        except OSError:
            reason = "Couldn’t verify the folders. Check the paths and permissions."
        else:
            return result.details if result.failed else True
        folder_inbox.invalidate()
        with activity_store.outside_action(), activity_store.action():
            await activity.record_async(
                work.store.events,
                f"Folder change skipped — {reason}",
                Level.WARNING,
                artist_id=key,
                artist_label=card.artist.label,
            )
        return reason

    @app.post("/folder-fixes/apply", response_class=HTMLResponse)
    async def apply_folder_fixes(request: Request, album: list[str] = Form(default=[])) -> Response:
        """Accept only tokens still offered, in scan order.
        The browser supplies no paths and changed proposals never inherit ticks."""
        request.state.skip_rescan = True
        state = request.app.state
        runner: ScanRunner = state.scan_runner
        jobs = runner.jobs
        chosen = set(album)
        work: artist_work.ArtistWork | None = getattr(state, "artist_work", None)
        if state.sync_runner.is_running or state.reconcile_runner.is_running:
            refused = "A sync or reconcile is running"
        elif not runner.has_completed():
            refused = "The library hasn't finished scanning yet"
        elif work is None:
            refused = "Harmonist is starting or stopping"
        else:
            review = await _folder_fixes(
                request, await _scanned_albums(request), await runner.nfo_inventory_async(jobs.io)
            )
            todo, deferred = review.selection(chosen)
            if not todo:
                refused = "No selected folder changes are still available. Review the Inbox again."
            elif not auto_apply.claim_artists(c.value for c in todo):
                refused = "Updates are already being applied"
            else:
                write = partial(_apply_folder_fix, work)

                async def run() -> None:
                    await auto_apply.write_folder_fixes(todo, write)

                reason = _submit_async_apply_pass(
                    jobs, "bulk-folder-fixes", run, auto_apply.release_artist_claim
                )
                if reason is None:
                    skipped = len(chosen) - len(todo) - deferred
                    details = f"{len(todo)} selected"
                    if skipped:
                        details += f", {skipped} changed or no longer available"
                    if deferred:
                        details += ". Review the new album paths after the rename."
                    return await _flash_response_async(
                        request, "Applying folder changes", details, record_activity=False
                    )
                refused = reason
        return await _flash_response_async(
            request,
            "No folder changes applied",
            refused,
            level=Level.WARNING,
            record_activity=False,
        )

    @app.post("/artist/{artist_key}/navidrome-warning", response_class=HTMLResponse)
    async def navidrome_warning(
        request: Request, artist_key: str, evidence: str = Form(), ignore: bool = Form(False)
    ) -> Response:
        """Both pages dismiss the artist's current search, never an album in isolation."""
        request.state.skip_rescan = True
        key = artists.page_key(artist_key) or ""
        runner: ScanRunner = request.app.state.scan_runner
        root = request.app.state.cfg.paths.music_dir

        def current() -> bool:
            inventory = _nfo_inventory(request)
            albums = [a for a in _albums(request) if a.state in _TERMINAL_STATES]
            index = artists.build_index(albums, inventory)
            finding = navidrome.findings(index, inventory, root, only=key).get(key)
            return finding is not None and finding.evidence(key, inventory, root) == evidence

        async with _artist_runtime(request) as work:
            inventory = await runner.nfo_inventory_async(work.io)
            profiles = inventory.by_key.get(key, ())

            async def save() -> bool:
                if not await work.write_io.run(current):
                    return False
                await runner.jobs.store.set_navidrome_ignore(key, evidence, ignore)
                return True

            try:
                anchor = min((p.path for p in profiles), default=None)
                if anchor is not None and await work.write_async(anchor, save):
                    return _quiet_response()
            except artist_work.Stopping, activity_store.StoreUnavailableError:
                return await _flash_response_async(
                    request,
                    "Couldn’t save the Navidrome warning preference. Try again.",
                    level=Level.ERROR,
                    status_code=503,
                    tasks_changed=False,
                    record_activity=False,
                )
        return await _flash_response_async(
            request,
            "The artist artwork search has changed. Reload the page and try again.",
            level=Level.WARNING,
            status_code=409,
            tasks_changed=False,
            record_activity=False,
        )

    @app.post("/artist/{artist_key}/ignore-update", response_class=HTMLResponse)
    async def artist_ignore_update(
        request: Request, artist_key: str, ignore: bool = Form(False)
    ) -> Response:
        """Ignore an identified artist's update until MusicBrainz changes the
        artist, or take the ignore back (#1078), as an album's is (#271): a
        ticked box posts `ignore=true`, an unticked one nothing.

        A bookmark against the stored answer, by the artist's MBID, so it mutes
        every file carrying the ID. Writes nothing to the files; the page keeps
        its update, and the Inbox and the Artists page's filter leave it out."""
        request.state.skip_rescan = True
        jobs: background.Jobs = request.app.state.scan_runner.jobs

        def inputs() -> tuple[artist_nfo.Profile, str]:
            profile = _nfo_inventory(request).for_artist(artists.page_key(artist_key) or "").profile
            if profile is None or profile.mbid is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "this artist isn't identified")
            return profile, profile.mbid

        async with _artist_runtime(request) as work:
            profile, mbid = await work.io.run(inputs)
            artist = (profile.key, profile.name or profile.path.parent.name)
            response: Response | None = None
            changed = False

            async def eligible() -> str | Response:
                current, current_mbid = await work.io.run(inputs)
                if current.path != profile.path or current_mbid != mbid:
                    raise HTTPException(status.HTTP_409_CONFLICT, "this artist has changed")
                if not ignore:
                    return ""  # Removing a bookmark never requires an outstanding update.
                runner: ScanRunner = request.app.state.scan_runner
                inventory = await runner.nfo_inventory_async(work.io)
                stored = await work.store.cached_artist(mbid)
                profiles = inventory.by_key.get(profile.key, ())
                credits = await _artist_credits(
                    work, profiles, {mbid: stored} if stored is not None else {}, io=work.io
                )

                def credited(key: str, digest: bytes) -> nfo_history.CreditedBiography | None:
                    return credits.get((key, digest))

                updates = [
                    update
                    for p in profiles
                    if (
                        update := artist_updates.for_profile(
                            p, stored, credited=partial(credited, p.key)
                        )
                    )
                    is not None
                ]
                version = artist_updates.answer_version(stored) if stored is not None else None
                if version is None or _artist_ignore(current, stored, updates, {}) is None:
                    return await work.io.run(
                        lambda: _flash_response(
                            "Nothing to ignore",
                            "no update from MusicBrainz is outstanding for this artist",
                            level=Level.WARNING,
                            artist=artist,
                            tasks_changed=False,
                            oob=_artist_ignore_oob(request, profile.key, mbid, None),
                        )
                    )
                return version

            async def prepare() -> None:
                nonlocal response, changed
                try:
                    version = await eligible()
                    if isinstance(version, Response):
                        response = version
                    elif ignore:
                        await jobs.store.ignore_artist_update(mbid, answer_version=version)
                        changed = True
                    else:
                        changed = await jobs.store.unignore_artist_update(mbid)
                except activity_store.StoreUnavailableError:
                    response = await work.io.run(
                        lambda: _flash_response(
                            "Ignore not changed",
                            "the bookmark could not be saved; try again",
                            level=Level.ERROR,
                            status_code=503,
                            artist=artist,
                            tasks_changed=False,
                        )
                    )

            def complete() -> Response:
                if response is not None:
                    return response
                return _flash_response(
                    "Ignored" if ignore else "Listing updates again" if changed else "Not ignored",
                    "listed again when MusicBrainz next changes the artist"
                    if ignore
                    else None
                    if changed
                    else "this artist's updates were already being listed",
                    level=Level.INFO if changed else Level.WARNING,
                    artist=artist,
                    tasks_changed=changed,
                    oob=_artist_ignore_oob(request, profile.key, mbid, ignore),
                )

            try:
                return await work.write(profile.path, complete, prepare=prepare)
            except artist_work.Stopping:
                return await work.io.run(
                    lambda: _flash_response(
                        "Ignore not changed",
                        "Harmonist is stopping; try again later",
                        level=Level.WARNING,
                        status_code=503,
                        artist=artist,
                        tasks_changed=False,
                    )
                )

    @app.post("/artist-updates/apply", response_class=HTMLResponse)
    async def apply_artist_updates(
        request: Request, artist: list[str] = Form(default=[])
    ) -> Response:
        """Apply the Inbox artist updates the user selected (#1078), in the
        background, as `/updates/apply` does for albums' tags.

        Each `artist` is an NFO's file key and the token of the update its card
        showed, as `key:token`: the update is what the user reviewed, and one
        that has moved past it is left alone. Never a library rescan: each
        write reads its own file again."""
        request.state.skip_rescan = True
        chosen: dict[str, str] = {}
        for value in artist:
            file_key, _, token = value.rpartition(":")
            if file_key and token:
                chosen[file_key] = token
        if not chosen:
            return await _flash_response_async(
                request,
                "Nothing applied",
                "no artist updates were selected",
                level=Level.WARNING,
                tasks_changed=False,
            )
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        refused = await jobs.io.run(partial(_start_bulk_artist_apply, request.app, chosen))
        if refused is not None:
            return await _flash_response_async(
                request, "Not applied", refused, level=Level.WARNING, tasks_changed=False
            )
        count = len(chosen)
        return await _flash_response_async(
            request, "Applying updates", f"{count} artist{'s' if count != 1 else ''} selected"
        )

    @app.post("/artist-nfos/create", response_class=HTMLResponse)
    async def create_artist_nfos(
        request: Request, artist: list[str] = Form(default=[])
    ) -> Response:
        """Create the NFOs of the Inbox artists the user selected (#1186), in
        the background, then fill them in.

        Each `artist` is a page key and the token of the folder its card
        showed, as `key:token`, so a selection creates the file where the card
        said or nowhere. The folder itself is worked out again from the scan."""
        request.state.skip_rescan = True
        chosen: dict[str, str] = {}
        for value in artist:
            key, _, token = value.rpartition(":")
            if (page_key := artists.page_key(key)) and token:
                chosen[page_key] = token
        if not chosen:
            return await _flash_response_async(
                request,
                "Nothing created",
                "no artists were selected",
                level=Level.WARNING,
                tasks_changed=False,
            )
        jobs: background.Jobs = request.app.state.scan_runner.jobs

        def labelled() -> list[auto_apply.ChosenNfo]:
            eligible = [a for a in _albums(request) if a.state in _TERMINAL_STATES]
            names = {a.key: a.name for a in artists.build_index(eligible, _nfo_inventory(request))}
            # One no album credits any more has nothing to be created for,
            # and no name to say so under.
            return [
                auto_apply.ChosenNfo(key, names[key], token)
                for key, token in chosen.items()
                if key in names
            ]

        todo = await jobs.io.run(labelled)
        refused = await jobs.io.run(partial(_start_bulk_nfo_create, request.app, todo))
        if refused is not None:
            return await _flash_response_async(
                request, "Not created", refused, level=Level.WARNING, tasks_changed=False
            )
        count = len(todo)
        return await _flash_response_async(
            request, "Creating NFOs", f"{count} artist{'s' if count != 1 else ''} selected"
        )

    @app.post("/artist/{artist_key}/leave-nfo", response_class=HTMLResponse)
    async def artist_leave_nfo(
        request: Request, artist_key: str, leave: bool = Form(False)
    ) -> Response:
        """Leave an artist without an NFO, or take that back (#1186): the
        box on their page posts `leave=true` ticked, and nothing unticked.

        Kept by the artist's MBID, and writes nothing to the files. The Inbox
        stops offering them; their page still offers Create, which takes it
        back, and **Can create NFO** still lists them."""
        request.state.skip_rescan = True
        jobs: background.Jobs = request.app.state.scan_runner.jobs

        def find() -> artists.Artist | None:
            return _artist_index(request, _nfo_inventory(request)).get(
                artists.page_key(artist_key) or ""
            )

        found = await jobs.io.run(find)
        if found is None or found.mbid is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "artist not found in the library")
        label = (found.key, found.name)
        try:
            if leave:
                changed = await jobs.store.leave_artist(found.mbid)
            else:
                changed = await jobs.store.take_back_left(found.mbid)
        except activity_store.StoreUnavailableError:
            return await _flash_response_async(
                request,
                "NFO creation not changed",
                "it could not be saved; try again",
                level=Level.ERROR,
                status_code=503,
                artist=label,
                tasks_changed=False,
            )
        # The same words whichever way the setting has it: the box stops both
        # the Inbox offering one and Harmonist creating it (#1411).
        if not changed:
            outcome = "NFO creation not changed"
        else:
            outcome = "NFO creation turned off" if leave else "NFO creation turned back on"
        return await _flash_response_async(
            request,
            outcome,
            None if changed else f"it was already {'off' if leave else 'on'} for this artist",
            level=Level.INFO if changed else Level.WARNING,
            artist=label,
            tasks_changed=changed,
        )

    @app.post("/artist/{artist_key}/folder-warning")
    async def folder_warning(
        request: Request, artist_key: str, evidence: str = Form(...), ignore: bool = Form(False)
    ) -> Response:
        request.state.skip_rescan = True
        runner: ScanRunner = request.app.state.scan_runner
        key = artists.mbid(artist_key) or ""
        inventory = await runner.nfo_inventory_async(runner.jobs.io)
        folder = await runner.jobs.io.run(
            lambda: artist_folders.owned(_albums(request), inventory, runner.music_dir).get(key)
        )
        if not folder or not folder.mismatch or folder.evidence != evidence:
            return await _flash_response_async(
                request,
                "Folder warning changed",
                "Check the folder again.",
                status_code=409,
                level=Level.WARNING,
                record_activity=False,
            )
        try:
            await runner.jobs.store.ignore_folder(key, evidence, ignore)
        except activity_store.StoreUnavailableError:
            return await _flash_response_async(
                request,
                "Folder warning not changed",
                "Couldn’t save the preference. Try again.",
                status_code=503,
                level=Level.ERROR,
                tasks_changed=False,
                record_activity=False,
            )
        return _quiet_response()

    async def _folder_plan(
        app: FastAPI, key: str, event_id: int | None, *, fresh: bool = False
    ) -> artist_folders.Plan:
        runner: ScanRunner = app.state.scan_runner
        if not _history_kept(app):
            raise folder_ops.Unavailable(
                "History is unavailable. A folder rename needs a record for Undo."
            )
        undo = None
        if event_id is not None:
            undo = await runner.jobs.store.latest_folder_move(key)
            if undo is None or undo.event_id != event_id:
                raise folder_ops.Unavailable("This rename is no longer available to undo.")

        ignored = await runner.jobs.store.folder_ignores() if undo is None else {}

        def check() -> artist_folders.Plan:
            if fresh:
                albums, inventory = runner.scan_for_move()
            else:
                albums, inventory = _library_albums(app), _folder_inventory(runner)
            folder = artist_folders.owned(albums, inventory, runner.music_dir).get(key)
            if not folder or key not in artists.library_ids(albums, inventory):
                raise folder_ops.Unavailable(
                    "The scan no longer identifies one folder for this artist."
                )
            if ignored.get(key) == folder.evidence:
                raise folder_ops.Unavailable("The folder warning has been dismissed.")
            return artist_folders.plan(runner.music_dir, key, folder, inventory, undo)

        io = runner.jobs.write_io if fresh else runner.jobs.io
        return await io.run(check)

    @app.get("/artist/{artist_key}/rename-folder", response_class=HTMLResponse)
    async def review_folder(
        request: Request, artist_key: str, event_id: int | None = None
    ) -> Response:
        key = artists.mbid(artist_key) or ""
        move = None
        error = ""
        try:
            move = await _folder_plan(request.app, key, event_id)
        except (folder_ops.Unavailable, OSError, activity_store.StoreUnavailableError) as exc:
            error = str(exc)
        if error:
            folder_inbox.invalidate()
        return _templates(request).TemplateResponse(
            request,
            "partials/artist_folder_review.html",
            {
                "key": key,
                "move": move,
                "error": error,
                "folder_changes": artist_folders.changes(move.source.name, move.target.name)
                if move
                else (),
            },
        )

    @app.post("/artist/{artist_key}/rename-folder", response_class=HTMLResponse)
    async def rename_folder(
        request: Request, artist_key: str, token: str = Form(...), event_id: int | None = Form(None)
    ) -> Response:
        return await _folder_action(request, artist_key, token, event_id, rename=True)

    @app.post("/artist/{artist_key}/undo", response_class=HTMLResponse)
    async def artist_nfo_undo(
        request: Request, artist_key: str, event_id: int = Form(...)
    ) -> Response:
        request.state.skip_rescan = True
        async with _artist_runtime(request) as work:
            try:
                key = artists.page_key(artist_key) or ""
                record = await work.lookup(lambda: work.store.undo_record(key, event_id))
                if record is None:
                    raise HTTPException(
                        status.HTTP_404_NOT_FOUND, "no NFO change on that history entry"
                    )
                runner: ScanRunner = request.app.state.scan_runner
                inventory = await runner.nfo_inventory_async(work.io)
                find = partial(
                    nfo_history.undo_path,
                    record,
                    root=request.app.state.cfg.paths.music_dir,
                    inventory=inventory,
                )
                try:
                    path = await work.io.run(find)
                except (nfo_history.UndoUnavailableError, nfo_writer.NfoWriteError) as exc:
                    refused = partial(
                        _flash_response,
                        "Couldn't undo",
                        str(exc),
                        level=Level.ERROR,
                        tasks_changed=False,
                    )
                    return await work.io.run(refused)
                since: list[activity_store.NfoChanges] = []
                if record.created is not None:
                    _events, detail = await work.store.history(key)
                    since = nfo_history.later_writes(detail, event_id)
                return await work.write_async(
                    path, lambda: _undo_complete(request, work, record, since, path, inventory)
                )
            except artist_work.Stopping:
                return _flash_response(
                    "Couldn't undo",
                    "Harmonist is stopping; nothing was written",
                    level=Level.WARNING,
                    tasks_changed=False,
                    record_activity=False,
                )
            except activity_store.StoreUnavailableError:
                return await work.io.run(
                    lambda: _flash_response(
                        "Couldn't undo",
                        "this artist's history can't be read right now",
                        level=Level.ERROR,
                        tasks_changed=False,
                    )
                )

    async def _undo_complete(
        request: Request,
        work: artist_work.ArtistWork,
        record: activity_store.NfoChanges,
        since: Sequence[activity_store.NfoChanges],
        path: Path,
        inventory: artist_nfo.Inventory,
    ) -> Response:
        """Undo one write, then ignore the update it took back (#1382), all
        under the admission of one write to `path`, so that no pass can come
        between and write it again."""
        done = await work.write_io.run(
            lambda: _serialized_artist(
                path, lambda: _undo_write(request, record, since, path, inventory)
            )
        )
        if isinstance(done, Response):
            return done
        plan, written = done
        ignored, problem = False, None
        # A creation's Undo removes the file, so there's no update to ignore.
        if plan.created_from is None:
            jobs: background.Jobs = request.app.state.scan_runner.jobs
            try:
                data = await work.write_io.run(plan.path.read_bytes)
                ignored = await _ignore_undone(work, jobs, written, data)
            except OSError, activity_store.StoreUnavailableError:
                # The file is put back either way, and the store logs its own.
                problem = "couldn't ignore the update, so it may be written again"
        return await work.write_io.run(
            lambda: _serialized_artist(
                path, lambda: _undo_written(request, plan, written, ignored, problem)
            )
        )

    def _undo_write(
        request: Request,
        record: activity_store.NfoChanges,
        since: Sequence[activity_store.NfoChanges],
        path: Path,
        inventory: artist_nfo.Inventory,
    ) -> Response | tuple[nfo_history.UndoPlan, nfo_history.Written]:
        """Put back the NFO fields one write changed (#981), and remove a
        picture it put beside the file (#1020) with its address (#1433). The
        answer where there was nothing to put back, or it couldn't be.

        `event_id` names a write in this page's own History, and the change is
        worked out again from the stored record and the file as it is now, as
        the tag Undo does: a request can name a History entry, never a file, a
        field or a value. Fields changed since the write are left alone, and so
        is a picture replaced since."""
        root = request.app.state.cfg.paths.music_dir
        # A write of a picture alone (#1020, #1400) has no fields to speak of.
        if record.changes:
            moved, done = "these fields have changed", "these fields are already back"
        elif record.picture:
            moved = "the image has changed"
            restores = activity_store.replaced_pictures(record.picture)
            done = "the image is already back" if restores else "the image is already gone"
        else:
            moved, done = "the image URL has changed", "the image URL is already as it was"
        try:
            plan = nfo_history.undo_plan(record, root=root, inventory=inventory, since=since)
            if plan.path != path:
                raise nfo_history.UndoUnavailableError(
                    "the file has just moved, so nothing was written"
                )
            if plan.empty:
                return _flash_response(
                    "Nothing to undo",
                    f"{moved} since that write" if plan.kept else done,
                    tasks_changed=False,
                    # A no-op writes no History line, as for tags (#86).
                    record_activity=False,
                )
            written = (
                nfo_history.remove(plan, root=root)
                if plan.created_from is not None
                else nfo_history.write(
                    plan.path,
                    root=root,
                    expected=plan.expected,
                    wanted=plan.revert,
                    remove_picture=plan.picture,
                    restore=plan.restore,
                    portraits=plan.portraits,
                )
            )
        except (nfo_history.UndoUnavailableError, nfo_writer.NfoWriteError) as exc:
            return _flash_response(
                "Couldn't undo", str(exc), level=Level.ERROR, tasks_changed=False
            )
        if written is None:
            return _flash_response(
                "Nothing to undo",
                done,
                tasks_changed=False,
                record_activity=False,
            )
        return plan, written

    def _undo_written(
        request: Request,
        plan: nfo_history.UndoPlan,
        written: nfo_history.Written,
        ignored: bool,
        problem: str | None,
    ) -> Response:
        """Record an Undo and answer it: what it put back or left alone, whether
        the update is now ignored, and anything that went wrong beside it."""
        root = request.app.state.cfg.paths.music_dir
        kept = ", ".join(nfo_writer.LABELS.get(f, f) for f in plan.kept)
        details = [
            f"left alone, changed since: {kept}" if kept else _relative_path(plan.path, root)
        ]
        if written.picture and written.changes:
            details.append("put the image back" if plan.restore else f"removed {written.picture}")
        if ignored:
            details.append("ignored until MusicBrainz changes")
        problems = [p for p in (written.picture_error, problem, written.history_error) if p]
        details += problems
        if plan.created_from is not None:
            verb = "Removed NFO"
        elif written.changes:
            verb = "NFO fields put back"
        elif written.picture:
            verb = "Image put back" if plan.restore else f"Removed {written.picture}"
        else:
            removed = _address_changed(written) == "removed"
            verb = "Image URL removed" if removed else "Image URL put back"
        return _artist_written(
            request,
            written,
            plan.path,
            verb,
            "; ".join(details),
            level=Level.WARNING if problems else Level.INFO,
        )

    @app.get("/tasks", response_class=HTMLResponse)
    @_file_response
    def tasks(
        request: Request,
        ignored: AlbumBookmarks,
        artist_listing: ArtistListingRead,
        nfo_cards: NfosToCreate,
        paging: InboxPaging,
        routing: InboxRouting = Depends(_inbox_routing),
    ) -> Response:
        albums = routing.albums
        # Capture reconcile status BEFORE (maybe) kicking a new pass, so THIS
        # render reflects only a genuinely in-flight reconcile. A pass this very
        # request starts shouldn't flip the inbox to "Reconciling…" on the same
        # response — it surfaces on the next poll. (Otherwise opening the inbox
        # with any NEW album would always flash "Reconciling".)
        reconcile_status = request.app.state.reconcile_runner.status()
        # Auto-kick the reconciler ONLY when there's an orphan it can actually
        # resolve: a NEW album whose tags carry an MBID or barcode, and which the user
        # hasn't Forgotten. Reconcile writes a sidecar for every such album, so
        # it leaves NEW — meaning a finished pass clears its own trigger and we
        # don't re-fire on incidental inbox refreshes (after a search, a tag,
        # etc.). Untagged orphans with no barcode do not kick it.
        forgotten: set[Path] = request.app.state.forgotten_paths
        # NEW (MBID-tagged) orphans get a sidecar; TAGGING albums (sidecar MBID
        # disagrees with the file tags — an external re-tag) get the file tags
        # adopted. Both are reconcile's job, so either kicks it.
        if any(
            a.path not in forgotten
            and (
                (a.state == AlbumState.NEW and (a.has_tag_mbid or a.barcode))
                or a.state == AlbumState.TAGGING
            )
            for a in albums
        ):
            request.app.state.reconcile_runner.start()
        pending = pending_downloads.all_pending()
        # Awaited re-downloads clear by derivation (#132): anything whose purchase
        # the library can see again has come back, whether the sync we kicked
        # fetched it, a later one did, or the user unzipped the archive by hand.
        redownloads.prune(library_index.item_ids())
        pending_suggestions, surrender_suggestions = _reconcile_suggestions(
            albums, pending, request.app.state.cfg.paths.music_dir
        )
        pending_lookalikes = _pending_lookalikes(albums, pending)
        ctx = _ctx(
            request,
            albums=_inbox_albums(albums, joined=routing.joined),
            damaged=routing.damaged,
            updates=_review_updates(request, albums, ignored),
            artwork_cards=_artwork_cards(request, albums),
            lyrics_cards=_lyrics_cards(request, albums, routing.timing),
            artist_cards=_artist_cards(request, albums),
            folder_fixes=routing.folder_fixes,
            **_artist_update_ctx(artist_listing),
            **_nfo_create_ctx(nfo_cards),
            # The page each section is on, as the Inbox's refresh sends it
            # back (#1186, #1201, #1221): only those cards are drawn.
            inbox_pages=paging,
            total_albums=len(albums),
            pending=pending,
            approved_downloads=pending_downloads.all_approved(),
            redownloading=redownloads.all_pending(),
            pending_suggestions=pending_suggestions,
            pending_lookalikes=pending_lookalikes,
            surrender_suggestions=surrender_suggestions,
            scan=request.app.state.scan_runner.status(),
            reconcile=reconcile_status,
            sync=request.app.state.sync_runner.status(),
        )
        return _templates(request).TemplateResponse(request, "tasks.html", ctx)

    # ----- Potential-download actions (see pending_downloads) -----

    @app.post("/pending/{item_id}/skip", response_class=HTMLResponse)
    @_maintenance_action
    async def pending_skip(request: Request, item_id: int, paging: InboxPaging) -> Response:
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        cfg: config_mod.Config = request.app.state.cfg
        await _decline_purchase(jobs, cfg.ignores_file, item_id)
        request.state.skip_rescan = True  # only removed a pending; no album changed
        return await jobs.io.run(partial(_render_pending_section, request, paging))

    @app.post("/pending/{item_id}/download", response_class=HTMLResponse)
    @_maintenance_action
    async def pending_download(request: Request, item_id: int, paging: InboxPaging) -> Response:
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        request.state.skip_rescan = True  # only approved a pending; no album changed
        try:
            await _approve_purchase(jobs, item_id)
        except activity_store.StoreUnavailableError:
            return await _flash_response_async(
                request,
                "Download not chosen",
                "it could not be saved; try again",
                level=Level.ERROR,
                status_code=503,
                tasks_changed=False,
            )
        return await jobs.io.run(partial(_render_pending_section, request, paging))

    @app.post("/pending/{item_id}/undo", response_class=HTMLResponse)
    @_maintenance_action
    async def pending_undo(request: Request, item_id: int, paging: InboxPaging) -> Response:
        """Undo a Download before a sync takes the purchase up (#1221): it is a
        potential download again. Once undone, or once a sync has taken it,
        there is nothing to undo, and nothing is said. Forgotten durably
        (#1243), or not at all: a restart mustn't revive what was undone."""
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        request.state.skip_rescan = True  # only a purchase's decision; no album changed
        try:
            undone = await jobs.local_io.run(partial(pending_downloads.unapprove, item_id))
        except activity_store.StoreUnavailableError:
            return await _flash_response_async(
                request,
                "Download not undone",
                "it could not be saved; try again",
                level=Level.ERROR,
                status_code=503,
                tasks_changed=False,
            )
        if undone is not None:
            await activity.record_async(
                jobs.store.events,
                f"Download of {undone.band} — {undone.title} undone — back in Potential downloads",
            )
        return await jobs.io.run(partial(_render_pending_section, request, paging))

    @app.post("/pending/skip", response_class=HTMLResponse)
    @_maintenance_action
    async def pending_skip_ticked(
        request: Request, paging: InboxPaging, purchase: list[str] = Form(default=[])
    ) -> Response:
        """Don't download the potential downloads ticked in the Inbox (#1221)."""
        return await _decide_ticked(request, paging, purchase, decline=True)

    @app.post("/pending/download", response_class=HTMLResponse)
    @_maintenance_action
    async def pending_download_ticked(
        request: Request, paging: InboxPaging, purchase: list[str] = Form(default=[])
    ) -> Response:
        """Download the potential downloads ticked in the Inbox (#1221)."""
        return await _decide_ticked(request, paging, purchase, decline=False)

    @app.get("/pending/{item_id}/match/results", response_class=HTMLResponse)
    @_file_response
    def pending_match_results(request: Request, item_id: int, q: str = "") -> Response:
        # Live results for a card's inline "already in your library?" search. Empty
        # query → the seeded auto-match is already shown by the card, so return the
        # empty/hint state (the card's initial render carries the suggestion).
        ctx = _ctx(request, results=_search_albums(request, q), item_id=item_id, q=q)
        return _templates(request).TemplateResponse(
            request, "partials/_pending_match_results.html", ctx
        )

    @app.post("/pending/{item_id}/match", response_class=HTMLResponse)
    @_maintenance_action
    @_album_mutation
    def pending_match_link(
        request: Request, item_id: int, album_id: FormAlbumRouteId, paging: InboxPaging
    ) -> Response:
        cfg: config_mod.Config = request.app.state.cfg
        p = pending_downloads.get(item_id)
        if p is None:
            return _render_pending_section(request, paging)
        album = _find_album(request, album_id)
        # Only a match to an INBOX album (a surrender leaving Needs Linking) changes
        # the inbox, so only then let the post-mutation middleware rescan. Matching
        # a Library album (the adoption case) leaves it COMPLETE — a rescan there is
        # pure overhead and just flickers the inbox while it runs.
        was_inbox = album.state not in _TERMINAL_STATES
        _link_pending_to_album(album, p)
        _append_ignore(cfg.ignores_file, item_id, f"{p.band} — {p.title}")
        pending_downloads.remove(item_id)
        # This one IS about an on-disk album (unlike the skip/approve entries
        # above, which concern a purchase with nothing on disk yet), so it links.
        # Id read back after _link_pending_to_album wrote the sidecar.
        album_id_now, album_label = _live_album_ref(album)
        activity.record(
            f"Linked purchase {p.band} — {p.title}",
            album_id=album_id_now,
            album_label=album_label,
        )
        request.state.skip_rescan = not was_inbox
        return _render_pending_section(request, paging)

    @app.post("/ignored/{item_id}/restore", response_class=HTMLResponse)
    @_maintenance_action
    async def ignored_restore(request: Request, item_id: int) -> Response:
        """Un-ignore a declined purchase so the next sync considers it again (#19).

        "Considers", not "offers": whether it resurfaces as a potential-download
        card or is fetched outright depends on link-only vs a full sync.

        Only ever removes from the USER region — the auto-managed region records
        what is already downloaded, and dropping an id from there would make the
        next sync re-download an album the user already has."""
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        cfg: config_mod.Config = request.app.state.cfg

        def restore() -> str | None:
            entry = next(
                (i for i in _read_user_ignores(cfg.ignores_file) if i["item_id"] == item_id), None
            )
            if _remove_user_ignore(cfg.ignores_file, item_id):
                return str(entry["label"]) if entry else str(item_id)
            return None

        label = await jobs.local_io.run(restore)
        if label is not None:
            await activity.record_async(
                jobs.store.events, f"Restored {label} — the next sync will consider it again"
            )
        # Nothing on disk changed; a rescan here would just flicker the inbox.
        request.state.skip_rescan = True
        return await jobs.io.run(partial(_render_ignored_section, request))

    @app.get("/activity", response_class=HTMLResponse)
    async def activity_feed(
        request: Request,
        offset: int = 0,
        limit: int = 50,
        audit: bool = False,
        have: str = "",
    ) -> Response:
        """One page of the Activity feed.

        `audit=1` interleaves the raw audit records. They're opt-in because they
        are forensics rather than outcomes — but they matter: rows written
        outside an action scope have no `action_id`, so no "what changed"
        disclosure can show them, and without this they'd be unreachable.

        `have` is the version the client already has on screen. When it matches,
        the answer is 204 and htmx leaves the DOM alone — the feed polls every 2s
        and was otherwise re-sending every entry each time, 154 KB of it on a
        large library, for a panel that usually hasn't changed (#118).
        """
        limit = max(1, min(limit, 200))  # clamp; defensive
        offset = max(0, offset)
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        try:
            page = await jobs.store.activity_feed(
                limit=limit, offset=offset, include_audit=audit, have=have
            )
        except activity_store.StoreUnavailableError:
            # A failed page has no valid token: otherwise the next poll could
            # answer 204 and leave the unavailable notice stuck until a write.
            page = None
            store_unavailable = True
        else:
            store_unavailable = False
        if page is None and not store_unavailable:
            # 204: htmx's documented "do not swap". Deliberately not 304 — the
            # browser turns that back into a 200-from-cache for XHR, so htmx would
            # swap and idiomorph would still diff the whole feed.
            return Response(status_code=status.HTTP_204_NO_CONTENT)

        def render() -> Response:
            # Template loading and incidental file reads remain bounded file work.
            # Failed reads discard the entire page, including its audit detail.
            events = [activity.from_stored(event) for event in page.events] if page else []
            audit_detail = _detail_by_anchor(events, page.by_action) if page else {}
            if page:
                events = _merge_unscoped_audit(events, page.unscoped)
            has_more = page.has_more if page else False
            ctx = _ctx(
                request,
                events=events,
                audit_detail=audit_detail,
                has_more=has_more,
                next_offset=(offset + limit) if has_more else None,
                limit=limit,
                include_audit=audit,
                is_first_page=(offset == 0),
                store_unavailable=store_unavailable,
                feed_version=page.version if page else "",
            )
            return _templates(request).TemplateResponse(request, "partials/activity.html", ctx)

        return await jobs.io.run(render)

    @app.post("/diagnostics/htmx")
    async def htmx_failure(
        request: Request,
        reason: Literal["script", "startup"] = Form(...),
        action: Literal["reload", "error"] = Form(...),
        message: str = Form(""),
        stack: str = Form(""),
    ) -> Response:
        """Keep HTMX startup failures and any browser exception in the server log."""
        request.state.skip_rescan = True
        # Bound untrusted browser text and escape line breaks and control characters.
        details = ""
        if message:
            details += f" message={message[:512]!r}"
        if stack:
            details += f" stack={stack[:4096]!r}"
        log.warning(
            "Browser reported HTMX failure (htmx.min.js) reason=%s action=%s%s",
            reason,
            action,
            details,
            extra={"_diagnostic": True},
        )
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.get("/about", response_class=HTMLResponse)
    @_file_response
    def about_page(request: Request) -> Response:
        ctx = _ctx(request, app_version=_app_version(), git_sha=_git_sha(), credits=_credits())
        return _templates(request).TemplateResponse(request, "about.html", ctx)

    async def _audio_status(request: Request) -> acoustid_gardener.Plan | None:
        inspector: acoustid.Inspector | None = request.app.state.acoustid
        if inspector is None or not request.app.state.cfg.acoustid.background_enabled:
            return None
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        try:
            return await acoustid_gardener.plan(jobs, inspector, await _scanned_albums(request))
        except sqlite3.Error, activity_store.StoreUnavailableError:
            log.exception("Cannot read AcoustID progress", extra={"_activity": True})
            return None

    @app.get("/settings/acoustid-check", response_class=HTMLResponse)
    async def audio_check_status(request: Request) -> Response:
        jobs: background.Jobs = request.app.state.scan_runner.jobs

        async def respond() -> Response:
            context = _ctx(request, audio_status=await _audio_status(request))
            return await jobs.local_io.run(
                partial(
                    _templates(request).TemplateResponse,
                    request,
                    "partials/_acoustid_check.html",
                    context,
                )
            )

        return await jobs.respond(respond)

    def _settings_ctx(
        request: Request,
        cfg: config_mod.Config,
        *,
        ignored: Mapping[str, activity_store.IgnoredUpdate],
        update_times: Mapping[str, datetime] | None,
        left: Container[str] | None,
        listing: ArtistListing,
        timing: dict[str, lyric_coverage.LyricsPlan],
        **extra: Any,
    ) -> dict[str, Any]:
        """The settings page's context, in one place.

        Three routes render this template — the page, a save, and a rejected
        save — and each used to assemble this by hand. A key added to only some
        of them is a template that renders on the paths you tested and raises on
        the one you didn't, which is exactly what adding the artwork figure did.
        """
        subject = cfg.auth.pam_owner_subject
        albums = _albums(request)
        return _ctx(
            request,
            auth_mode=cfg.auth.mode or ("basic" if cfg.auth.enabled else "none"),
            pam_subject_suffix=subject[-4:] if subject and len(subject) >= 8 else "",
            bandcamp_ok=_bandcamp_configured(cfg),
            sidecar_count=sidecar_mod.count_all(cfg.paths.music_dir),
            ignored=_read_user_ignores(cfg.ignores_file),
            artwork_usage=artwork_store.usage(),
            cache_usage=cover_art.cache_usage(cfg.artwork_cache_dir),
            default_user_agent=config_mod.MusicBrainzConfig().user_agent,
            download_formats=get_args(config_mod.DownloadFormat),
            # Per-album preference when the backup store exceeds its cap.
            keep_per_album=cfg.artwork_store.keep_per_album,
            waiting_by_level=gardener.waiting_by_level(albums, ignored),
            update_outcome={level: gardener.outcome(level, cfg.gardener) for level in owned.ORDER},
            update_logged={
                level: gardener.records(level, cfg.gardener.activity_from) for level in owned.ORDER
            },
            artwork_waiting=artwork_updates.waiting_by_operation(albums),
            artwork_outcome={
                op: artwork_updates.outcome(op, cfg.gardener) for op in artwork_updates.ORDER
            },
            artwork_logged={
                op: artwork_updates.records(op, cfg.gardener.artwork_activity_from)
                for op in artwork_updates.ORDER
            },
            lyrics_waiting=Counter(
                {
                    lyric_coverage.Significance.CLEANUP: sum(
                        lyric_coverage.cleanup(a) is not None for a in albums
                    ),
                    lyric_coverage.Significance.TIMING: len(timing)
                    if cfg.gardener.lyrics_background
                    else 0,
                }
            ),
            lyrics_outcome={
                level: gardener.lyrics_outcome(level, cfg.gardener)
                for level in lyric_coverage.Significance
            },
            lyrics_logged={
                level: gardener.lyrics_records(level, cfg.gardener.lyrics_activity_from)
                for level in lyric_coverage.Significance
            },
            artist_waiting=dict.fromkeys(artist_updates.SCALE)
            if listing.waiting is None
            else gardener.artists_by_level(listing.waiting),
            artist_outcome={
                level: gardener.artist_outcome(level, cfg.gardener)
                for level in artist_updates.SCALE
            },
            artist_logged={
                level: gardener.records(level, cfg.gardener.record_artists_from)
                for level in artist_updates.SCALE
            },
            # One update, so its thresholds are switches (#1381). Creating
            # wins, as an applied level does.
            nfo_waiting={
                artists.NfoUpdate.NEW: None
                if left is None
                else len(
                    artists.without_nfo(albums, _nfo_inventory(request), cfg.paths.music_dir, left)
                )
            },
            nfo_outcome={
                artists.NfoUpdate.NEW: "apply"
                if cfg.artists.create_nfos
                else "review"
                if cfg.artists.inbox_without_nfo
                else "library"
            },
            nfo_logged={artists.NfoUpdate.NEW: cfg.artists.log_without_nfo},
            **_update_check_ctx(request, update_times),
            **extra,
        )

    @app.get("/settings", response_class=HTMLResponse)
    @_file_response
    def settings_page(
        request: Request,
        ignored: AlbumBookmarks,
        left: ArtistsLeft,
        artist_listing: ArtistListingRead,
        update_times: Annotated[dict[str, datetime] | None, Depends(_update_check_times)],
        timing: dict[str, lyric_coverage.LyricsPlan] = Depends(_timing_plans),
        audio_status: acoustid_gardener.Plan | None = Depends(_audio_status),
    ) -> Response:
        cfg: config_mod.Config = request.app.state.cfg
        return _templates(request).TemplateResponse(
            request,
            "settings.html",
            _settings_ctx(
                request,
                cfg,
                ignored=ignored,
                update_times=update_times,
                left=left,
                listing=artist_listing,
                audio_status=audio_status,
                timing=timing,
            ),
        )

    @app.post("/settings/erase-sidecars", response_class=HTMLResponse)
    @_album_mutation
    def erase_sidecars(request: Request) -> Response:
        cfg: config_mod.Config = request.app.state.cfg
        removed = sidecar_mod.delete_all(cfg.paths.music_dir)
        # "Start fresh" should also forget where the last sync left off, so the
        # next sync re-pages the whole Bandcamp collection rather than stopping
        # at bandcampsync's saved checkpoint. ignores.txt is deliberately left
        # alone — clearing it would re-download audio, which nuke is not about.
        state_cleared = _clear_bandcampsync_checkpoint(
            cfg.paths.music_dir, reason="sidecars erased — start fresh"
        )
        suffix = " · sync checkpoint reset" if state_cleared else ""
        # Drop the now-stale snapshot + counts and kick a fresh scan, so the inbox
        # shows the "Scanning…" screen (then the rebuilt inbox) when the user
        # returns to the main page — not the pre-erase cards lingering.
        live_counts.reset_from([])
        request.app.state.scan_runner.reset_and_rescan()
        activity.warning(
            f"Erased {removed} sidecar(s) — albums revert to tag-derived state{suffix}"
        )
        return _flash_response(
            "Sidecars erased",
            f"{removed} removed — audio untouched; albums re-derive on next scan{suffix}",
            level=Level.WARNING,
        )

    @app.post("/settings", response_class=HTMLResponse)
    @partial(_maintenance_action, settings=True)
    async def settings_save(
        request: Request,
        ignored: AlbumBookmarks,
        left: ArtistsLeft,
        artist_listing: ArtistListingRead,
        update_times: Annotated[dict[str, datetime] | None, Depends(_update_check_times)],
        download_format: str = Form(...),
        max_downloads_per_sync: int = Form(...),
        user_agent: str = Form(...),
        gardener_level: str = Form(...),
        # Absent from a form that predates it, which keeps the saved level.
        # The tag-update grid (#273): a level per ticked cell. Unticked boxes
        # post nothing, so the grid also posts a marker, without which an empty
        # list could not be told apart from a form that has no grid.
        gardener_routing: str | None = Form(None),
        gardener_apply: list[str] = Form(default=[]),
        gardener_review: list[str] = Form(default=[]),
        # The grid's Log column (#1024), behind the same marker.
        gardener_log: list[str] = Form(default=[]),
        # The artwork grid (#852), posting the same way, with a marker of its own.
        gardener_artwork_routing: str | None = Form(None),
        gardener_artwork_review: list[str] = Form(default=[]),
        gardener_artwork_apply: list[str] = Form(default=[]),
        gardener_artwork_log: list[str] = Form(default=[]),
        timing: dict[str, lyric_coverage.LyricsPlan] = Depends(_timing_plans),
        gardener_lyrics_background: bool = Form(False),
        gardener_lyrics_routing: str | None = Form(None),
        gardener_lyrics_review: list[str] = Form(default=[]),
        gardener_lyrics_apply: list[str] = Form(default=[]),
        gardener_lyrics_log: list[str] = Form(default=[]),
        # Identified artists' updates (#1382). Without the marker they go on
        # following the tag choices, where they still do.
        gardener_artist_routing: str | None = Form(None),
        gardener_artist_review: list[str] = Form(default=[]),
        gardener_artist_apply: list[str] = Form(default=[]),
        gardener_artist_log: list[str] = Form(default=[]),
        gardener_findability_routing: str | None = Form(None),
        gardener_findability_review: list[str] = Form(default=[]),
        # Artists without an NFO (#1381): one row, posting the same way.
        artist_nfo_routing: str | None = Form(None),
        artist_nfo_review: list[str] = Form(default=[]),
        artist_nfo_apply: list[str] = Form(default=[]),
        artist_nfo_log: list[str] = Form(default=[]),
        folder_cover: str = Form(...),
        # Empty dropdown values and an omitted field both clear the list.
        transforms: list[str] = Form(default=[]),
        standardize_artist_names: str = Form(...),
        # A checkbox, so an unticked one sends nothing and the default is "off".
        always_standardize_multivalue_artist: bool = Form(default=False),
        log_level: str = Form(...),
        # The user's own fanart.tv key (#1038), empty to remove it. An empty
        # field arrives as no field at all, so the section posts a marker, as
        # the update grid does; a form that predates the section keeps the key.
        fanart_tv: str | None = Form(None),
        fanart_tv_personal_key: str | None = Form(None),
        acoustid_user_key: str = Form(""),
        acoustid_key_shown: bool = Form(False),
        acoustid_background: bool | None = Form(None),
    ) -> Response:
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        cfg: config_mod.Config = request.app.state.cfg
        # Re-validate by constructing fresh sub-models (model_copy does NOT
        # validate). Bad values (e.g. an unknown gardener level) raise here.
        try:
            new_bandcamp = config_mod.BandcampConfig.model_validate(
                {
                    "download_format": download_format.strip(),
                    "max_downloads_per_sync": max_downloads_per_sync,
                    "ignores_file": cfg.bandcamp.ignores_file,
                    "cookies_file": cfg.bandcamp.cookies_file,
                }
            )
            new_mb = config_mod.MusicBrainzConfig(user_agent=user_agent.strip())
            # model_validate (vs the constructor) keeps mypy happy about the
            # str→Literal narrowing while still validating the value at runtime.
            routing: dict[str, object] = {
                "review_from": cfg.gardener.review_from,
                "apply_up_to": cfg.gardener.apply_up_to,
                "activity_from": cfg.gardener.activity_from,
                "artwork_review_from": cfg.gardener.artwork_review_from,
                "artwork_apply_up_to": cfg.gardener.artwork_apply_up_to,
                "artwork_activity_from": cfg.gardener.artwork_activity_from,
                "lyrics_background": cfg.gardener.lyrics_background,
                "lyrics_review_from": cfg.gardener.lyrics_review_from,
                "lyrics_apply_up_to": cfg.gardener.lyrics_apply_up_to,
                "lyrics_activity_from": cfg.gardener.lyrics_activity_from,
                "artist_review_from": cfg.gardener.artist_review_from,
                "artist_apply_up_to": cfg.gardener.artist_apply_up_to,
                "artist_activity_from": cfg.gardener.artist_activity_from,
                "findability_review": gardener_findability_review
                if gardener_findability_routing is not None
                else cfg.gardener.findability_review,
            }
            if gardener_routing is not None:
                routing |= {
                    "review_from": _narrowest(gardener_review),
                    "apply_up_to": _widest_level(gardener_apply),
                    # The least far-reaching ticked level, as for the Inbox.
                    "activity_from": _narrowest(gardener_log),
                }
            if gardener_artwork_routing is not None:
                routing["artwork_review_from"] = _artwork_review_from(gardener_artwork_review)
                routing["artwork_apply_up_to"] = _artwork_apply_up_to(gardener_artwork_apply)
                routing["artwork_activity_from"] = _artwork_review_from(gardener_artwork_log)
            if gardener_lyrics_routing is not None:
                routing["lyrics_background"] = gardener_lyrics_background
                levels = list(lyric_coverage.Significance)
                for key, ticks in (
                    ("lyrics_review_from", gardener_lyrics_review),
                    ("lyrics_apply_up_to", gardener_lyrics_apply),
                    ("lyrics_activity_from", gardener_lyrics_log),
                ):
                    selected = [lyric_coverage.Significance(tick) for tick in ticks]
                    if len(selected) != len(set(selected)) or (
                        key == "lyrics_apply_up_to" and len(selected) > 1
                    ):
                        raise ValueError("Only Cleanup can be applied automatically.")
                    routing[key] = max(selected, key=levels.index) if selected else "none"
            if gardener_artist_routing is not None:
                routing |= {
                    "artist_review_from": _narrowest(gardener_artist_review),
                    "artist_apply_up_to": _widest_level(gardener_artist_apply),
                    "artist_activity_from": _narrowest(gardener_artist_log),
                }
            new_gardener = config_mod.GardenerConfig.model_validate(
                {"level": gardener_level.strip(), **routing}
            )
            new_tagging = config_mod.TaggingConfig.model_validate(
                {
                    "folder_cover": folder_cover.strip(),
                    "transforms": [t.strip() for t in transforms if t.strip()],
                    "standardize_artist_names": standardize_artist_names.strip(),
                    "always_standardize_multivalue_artist": always_standardize_multivalue_artist,
                }
            )
            # Only a form that showed the key can clear it. Saving unrelated
            # settings must not copy an unchanged environment key into the file.
            audio_changes: dict[str, str | bool] = {}
            personal_key = acoustid_user_key.strip()
            if not personal_key and not acoustid_key_shown:
                personal_key = cfg.acoustid.user_key
            requested = (
                cfg.acoustid.background_enabled
                if acoustid_background is None
                else acoustid_background
            )
            if requested and not personal_key and not cfg.acoustid.user_key:
                raise ValueError(
                    "Enter an AcoustID personal key in Services to enable background checks."
                )
            new_audio = config_mod.AcoustIDConfig(
                app_key=cfg.acoustid.app_key,
                user_key=personal_key,
                background=bool(personal_key) and requested,
            )
            if personal_key != cfg.acoustid.user_key:
                audio_changes["acoustid.user_key"] = new_audio.user_key
            if new_audio.background != cfg.acoustid.background:
                audio_changes["acoustid.background"] = new_audio.background
            nfo_routing: dict[str, bool] = {}
            if artist_nfo_routing is not None:
                for key, ticks in (
                    ("inbox_without_nfo", artist_nfo_review),
                    ("create_nfos", artist_nfo_apply),
                    ("log_without_nfo", artist_nfo_log),
                ):
                    # As for lyrics: anything but the one row's own value is
                    # refused, not taken for leave to write.
                    if len(ticks) > 1:
                        raise ValueError("Only New NFO is available for artists without one.")
                    nfo_routing[key] = bool([artists.NfoUpdate(tick) for tick in ticks])
            new_artists = config_mod.ArtistsConfig.model_validate(
                {
                    **cfg.artists.model_dump(),
                    **(
                        {"fanart_tv_personal_key": fanart_tv_personal_key or ""}
                        if fanart_tv is not None
                        else {}
                    ),
                    **nfo_routing,
                }
            )
            new_cfg = cfg.model_copy(
                update={
                    "bandcamp": new_bandcamp,
                    "musicbrainz": new_mb,
                    "gardener": new_gardener,
                    "tagging": new_tagging,
                    "artists": new_artists,
                    "acoustid": new_audio,
                    "log_level": log_level.strip().lower(),
                }
            )
        except (PydanticValidationError, ValueError) as e:
            error = (
                "Invalid AcoustID key. Check for spaces or unexpected characters."
                if isinstance(e, PydanticValidationError) and e.title == "AcoustIDConfig"
                else str(e)
            )
            audio_status = await _audio_status(request)
            return await jobs.io.run(
                lambda: _templates(request).TemplateResponse(
                    request,
                    "settings.html",
                    _settings_ctx(
                        request,
                        cfg,
                        ignored=ignored,
                        update_times=update_times,
                        left=left,
                        listing=artist_listing,
                        error=error,
                        audio_status=audio_status,
                        timing=timing,
                    ),
                )
            )

        await jobs.local_io.run(
            partial(
                config_mod.write_settings,
                cfg.paths.config_dir,
                {
                    "bandcamp.download_format": new_bandcamp.download_format,
                    "bandcamp.max_downloads_per_sync": new_bandcamp.max_downloads_per_sync,
                    "musicbrainz.user_agent": new_mb.user_agent,
                    "gardener.level": new_gardener.level,
                    # A plain string for the reason `.value` is used below.
                    "gardener.review_from": str(new_gardener.review_from),
                    "gardener.apply_up_to": str(new_gardener.apply_up_to),
                    "gardener.activity_from": str(new_gardener.activity_from),
                    "gardener.artwork_review_from": str(new_gardener.artwork_review_from),
                    "gardener.artwork_apply_up_to": str(new_gardener.artwork_apply_up_to),
                    "gardener.artwork_activity_from": str(new_gardener.artwork_activity_from),
                    "gardener.lyrics_background": new_gardener.lyrics_background,
                    "gardener.lyrics_review_from": str(new_gardener.lyrics_review_from),
                    "gardener.lyrics_apply_up_to": str(new_gardener.lyrics_apply_up_to),
                    "gardener.lyrics_activity_from": str(new_gardener.lyrics_activity_from),
                    "gardener.artist_apply_up_to": str(new_gardener.artist_apply_up_to),
                    "gardener.findability_review": new_gardener.findability_review,
                    # Only once chosen: until then they follow the tag choices,
                    # which a value written here would end (#1382).
                    **{
                        f"gardener.{name}": str(value)
                        for name in ("artist_review_from", "artist_activity_from")
                        if (value := getattr(new_gardener, name)) is not None
                    },
                    # `.value` so the file holds the plain string the loader
                    # parses, rather than relying on StrEnum's str-ness surviving
                    # tomlkit and every reader of the file after it.
                    "tagging.folder_cover": new_tagging.folder_cover.value,
                    # `.value` for the reason above — and a list even when empty, so
                    # turning the last transform off REWRITES the key rather than
                    # leaving the old one in the file to be read back at startup.
                    "tagging.transforms": [t.value for t in new_tagging.transforms],
                    # Picard's own option names and values (#678), `.value` for the
                    # reason above; the bool always written, so unticking the box
                    # rewrites the key rather than leaving `true` to be read back.
                    "tagging.standardize_artist_names": new_tagging.standardize_artist_names.value,
                    "tagging.always_standardize_multivalue_artist": (
                        new_tagging.always_standardize_multivalue_artist
                    ),
                    # Always written, so emptying the field rewrites the key
                    # rather than leaving the old one to be read back at startup.
                    "artists.fanart_tv_personal_key": new_artists.fanart_tv_personal_key,
                    **audio_changes,
                    # Always written, so unticking rewrites the key.
                    "artists.inbox_without_nfo": new_artists.inbox_without_nfo,
                    "artists.create_nfos": new_artists.create_nfos,
                    "artists.log_without_nfo": new_artists.log_without_nfo,
                    "log_level": new_cfg.log_level,
                },
            )
        )
        # Apply live — code reads these from app.state.cfg at use-time. The
        # MB user-agent is applied at startup, so re-configure it now too.
        # The gardener's level needs nothing further: its timer is always
        # running and reads the level off this config on its next tick (#312).
        # Nor does the folder-cover policy: every artwork plan reads it off
        # `app.state.cfg` as it is built, so the next album page drawn is
        # already under the new one (#516). The transforms are read the same way
        # and are live in the same sense (#544). They also decide which albums
        # have an update (#685), so a change re-judges the albums it can move —
        # from the cache, writing nothing to any file.
        request.app.state.cfg = new_cfg
        mb_lookup.configure(new_cfg.musicbrainz.user_agent)
        before = library_titles.choices(cfg.tagging.choices())
        after = library_titles.choices(new_tagging.choices())
        # Applied as soon as the save lands (#273): the user just chose what
        # Harmonist may write, with each level's count in front of them. After
        # the re-check when there is one, so the updates a new spelling setting
        # creates are among those applied.
        state = request.app.state

        def _apply() -> object:
            return _auto_apply_if_idle(
                request.app, state.sync_runner, state.reconcile_runner, state.scan_runner
            )

        if before != after:
            _start_settings_recheck(state.scan_runner, before, after, then=_apply)
        else:
            _apply()
        if new_gardener.lyrics_background and not cfg.gardener.lyrics_background:
            _lyrics_check_if_idle(
                request.app, state.sync_runner, state.reconcile_runner, state.scan_runner
            )
        await activity.record_async(jobs.store.events, "Settings updated")
        audio_status = await _audio_status(request)

        return await jobs.io.run(
            lambda: _templates(request).TemplateResponse(
                request,
                "settings.html",
                _settings_ctx(
                    request,
                    new_cfg,
                    ignored=ignored,
                    update_times=update_times,
                    left=left,
                    listing=artist_listing,
                    saved=True,
                    audio_status=audio_status,
                    timing=timing,
                ),
            )
        )

    @app.get("/settings/update-check", response_class=HTMLResponse)
    async def update_check_status(request: Request) -> Response:
        """The background check's status line, which polls this (#623).

        It replaced **Check now**, which ran one ordinary batch — a couple of
        albums, since #349 — and so read as a check of the library that it
        wasn't. What that button existed for, a first batch one whole interval
        after turning the check on reading as a setting that didn't take (#312),
        the line answers instead by saying when the next batch runs.

        Read-only: one database read for the counts, and no request.
        """
        jobs: background.Jobs = request.app.state.scan_runner.jobs

        async def respond() -> Response:
            update_times = await _update_check_times(request)
            context = _ctx(request, **_update_check_ctx(request, update_times))
            # Template loading can read local files. Its capacity stays
            # available while the library's NAS reads are occupied.
            return await jobs.local_io.run(
                partial(
                    _templates(request).TemplateResponse,
                    request,
                    "partials/_update_check.html",
                    context,
                )
            )

        return await jobs.respond(respond)

    @app.get("/sync/status")
    async def sync_status(request: Request) -> Response:
        return JSONResponse(request.app.state.sync_runner.status())

    @app.get("/reconcile/status")
    async def reconcile_status(request: Request) -> Response:
        return JSONResponse(request.app.state.reconcile_runner.status())

    @app.get("/scan/status")
    async def scan_status(request: Request) -> Response:
        return JSONResponse(request.app.state.scan_runner.status())

    def _nav_counts(
        request: Request,
        routing: InboxRouting,
        ignored: Mapping[str, activity_store.IgnoredUpdate],
        artist_listing: ArtistListing,
        nfo_cards: Sequence[artists.NfoToCreate] | None,
    ) -> dict[str, int]:
        """The counts the status poll reports, and the navigation's badges draw
        with the page: a badge left for the first poll to fill shows empty on
        every page load (#962)."""
        albums = routing.albums
        counts = live_counts.to_status()
        # The Inbox also holds the updates routed to it (#273). Derived on each
        # poll from the snapshot's flags, which move without a state transition
        # for live_counts to see.
        inventory = artist_listing.inventory
        counts["artists"] = artists.library_count(albums, inventory)
        counts["inbox"] += len(_review_updates(request, albums, ignored))
        # And the artist NFOs waiting to be identified (#996), counted without
        # working out their hints, which only the Inbox itself shows.
        counts["inbox"] += sum(1 for p in inventory.profiles if p.mbid is None)
        # And the artwork updates routed to it (#852), each its own card: an
        # album with both a tag and an artwork update has two things to look at.
        counts["inbox"] += len(_review_artwork(request, albums))
        counts["inbox"] += len(_lyrics_cards(request, albums, routing.timing))
        # And identified artists' updates routed to it (#1078), a card per file.
        # None counted while the store can't be read; the Inbox says so.
        counts["inbox"] += len(artist_listing.cards or [])
        # And the artists without an NFO it offers to create one for (#1186).
        counts["inbox"] += len(nfo_cards or [])
        counts["inbox"] += len(routing.damaged or [])
        counts["inbox"] += len(routing.folder_fixes.cards)
        # Less the folders shown only as a disc of another album's suggestion
        # (#876), which the Inbox doesn't list either.
        for album in albums:
            if album.id in routing.joined:
                counts["inbox"] -= 1
                counts[album.state.value] -= 1
        return counts

    @app.get("/status")
    async def app_status(
        request: Request,
        ignored: AlbumBookmarks,
        artist_listing: ArtistListingRead,
        nfo_cards: NfosToCreate,
        routing: InboxRouting = Depends(_inbox_routing),
    ) -> Response:
        """Consolidated status — one poll instead of three. The status bar
        polls only this; the individual endpoints above remain for tests/curl."""
        state = request.app.state
        return JSONResponse(
            {
                "sync": state.sync_runner.status(),
                "reconcile": state.reconcile_runner.status(),
                "scan": state.scan_runner.status(),
                # Single source of truth for the inbox/library counts — kept live
                # by transitions (live_counts.move) and reset from each scan.
                "counts": _nav_counts(request, routing, ignored, artist_listing, nfo_cards),
                # Potential downloads awaiting a decision (in-memory, from the last
                # link-only sync). They need attention, so they count toward inbox.
                "pending": pending_downloads.count(),
                "artwork_revision": artwork_updates.revision(),
                # Bulk background work and the last one's closing line (#757).
                "progress": progress.status(),
                # Confirmed reviews' background writes that have ended (#1053),
                # including any that published no new scan.
                "writes": album_writes.ended(),
            }
        )

    @app.post("/reconcile", response_class=HTMLResponse)
    async def reconcile_start(request: Request) -> Response:
        """Manual trigger — same handler the inbox auto-kicks. Useful when
        the user wants to force a re-run after dropping files in."""
        started = request.app.state.reconcile_runner.start()
        if started:
            return await _flash_response_async(
                request, "Reconcile started", "watch the inbox", tasks_changed=False
            )
        return await _flash_response_async(
            request,
            "Reconcile busy",
            "already running or just finished",
            level=Level.WARNING,
            tasks_changed=False,
        )

    @app.post("/sync", response_class=HTMLResponse)
    async def start_sync(
        request: Request,
        link_only: bool | None = Form(None),
        from_popover: bool = Form(False),
    ) -> Response:
        # Backstop the UI gating: don't kick a sync while a reconcile pass is
        # in flight (it's mutating sidecars / the inbox). The button is
        # disabled client-side, but a stale page or the race window before the
        # next /status poll could still POST here.
        if request.app.state.reconcile_runner.is_running:
            return await _flash_response_async(
                request,
                "Sync unavailable",
                "reconciling — try again in a moment",
                level=Level.WARNING,
                tasks_changed=False,
                status_code=status.HTTP_409_CONFLICT,
            )
        # Same backstop for the cold-start scan: until it lands there's no
        # snapshot, so a sync would run against an inbox/library it can't see.
        # `seq == 0` narrows this to the FIRST scan (the counter only increments
        # on a completed one), leaving later rescans free to overlap a sync.
        scan = request.app.state.scan_runner.status()
        if scan.get("state") == "scanning" and scan.get("seq") == 0:
            return await _flash_response_async(
                request,
                "Sync unavailable",
                "still scanning your library — try again when it finishes",
                level=Level.WARNING,
                tasks_changed=False,
                status_code=status.HTTP_409_CONFLICT,
            )
        # Sync-popover knob: link-only is a one-shot override for THIS sync (the
        # download cap lives in Settings only — see #399).
        runner = request.app.state.sync_runner
        # `from_popover` — not the checkbox — is what makes the choice explicit.
        # The Sync button hx-includes the popover's inputs either way, so a ticked
        # checkbox rides along even when the user never opened it; the flag is
        # enabled only once they actually touch the box. Without it → None →
        # auto-detect from a fresh scan, which is the answer that protects an
        # adoption sync from re-downloading a library already on disk.
        runner.link_only_override = bool(link_only) if from_popover else None
        try:
            # Under the purchase lock, so a purchase decision in flight lands
            # before the sync reads what it decided (#1260).
            async with request.app.state.purchase_lock:
                runner.start()
        except AlreadyRunningError:
            return await _flash_response_async(
                request,
                "Sync busy",
                "already running",
                level=Level.WARNING,
                tasks_changed=False,
                status_code=status.HTTP_409_CONFLICT,
            )
        # No activity entry here: the runner writes the single sync-start line
        # once it knows link-only vs full (#101). This is just the status flash.
        return await _flash_response_async(
            request, "Sync started", "watch the inbox", tasks_changed=False, record_activity=False
        )

    @app.get("/bandcamp/setup", response_class=HTMLResponse)
    @_file_response
    def bandcamp_setup(request: Request) -> Response:
        """Return the cookie-setup modal fragment."""
        return _templates(request).TemplateResponse(
            request,
            "partials/bandcamp_setup_modal.html",
            {"request": request},
        )

    @app.post("/bandcamp/cookies", response_class=HTMLResponse)
    async def bandcamp_cookies(
        request: Request,
        cookies_text: str = Form(""),
        cookies_file: UploadFile | None = File(None),
    ) -> Response:
        """Persist a pasted/uploaded cookies.txt, then reload so the header
        flips from 'Set up Bandcamp sync' to 'Sync Bandcamp'.
        """
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        content = ""
        if cookies_file is not None and cookies_file.filename:
            content = (await cookies_file.read()).decode("utf-8", errors="replace")
        elif cookies_text.strip():
            content = cookies_text
        if not content.strip():
            # Re-render the modal with an error rather than refreshing.
            return await jobs.local_io.run(
                lambda: _templates(request).TemplateResponse(
                    request,
                    "partials/bandcamp_setup_modal.html",
                    {
                        "request": request,
                        "error": "Paste your cookies.txt contents or choose a file.",
                    },
                )
            )
        cfg: config_mod.Config = request.app.state.cfg

        def save() -> None:
            # Credentials are never included in Activity or audit messages.
            with _cookie_write_lock:
                cfg.cookies_file.parent.mkdir(parents=True, exist_ok=True)
                cfg.cookies_file.write_text(content, encoding="utf-8")

        await jobs.local_io.run(save)
        # Full reload: the header re-renders with the Sync button enabled.
        return HTMLResponse("", headers={"HX-Refresh": "true"})

    @app.get("/library", response_class=HTMLResponse, dependencies=[Depends(_artist_names)])
    @_file_response
    def library(
        request: Request,
        ignored: AlbumBookmarks,
        ignored_artwork: NavidromeBookmarks,
        timing: dict[str, lyric_coverage.LyricsPlan] = Depends(_timing_plans),
        albums: list[Album] = Depends(_scanned_albums),
        audio: _LibraryAudio = Depends(_library_audio),
        page: int = 1,
        limit: int | None = None,
        anchor: int | None = None,
        # Named for the URL parameter it binds, `?filter=` — FastAPI takes the
        # query key from the parameter name, and the shadowed builtin is not one
        # this function has any use for.
        filter: str | None = None,
        q: str | None = None,
    ) -> Response:
        """One page of terminal albums (Complete + Incomplete), newest tagged first.

        Paged rather than accumulated (#139). The position is a *parameter*, not
        DOM built up by clicking Load more, which is what lets the pager push it
        onto the browser's history and the album page's Back link carry it — so a
        Library → album → Library round-trip lands where it started instead of
        snapping back to the newest page.

        `?limit=` is the page size and belongs to the same addressable view (#144);
        `?anchor=` is how the size control asks to keep the album at the top of the
        screen on screen across a size change.

        `?filter=` narrows the grid to terminal albums that are nonetheless wrong —
        incomplete, partially tagged, missing artwork (#174). Unlike `?limit=` it is
        deliberately NOT remembered: a page size is a standing preference, whereas a
        filter is a question asked once, and one silently restored weeks later reads
        as "my library has shrunk".

        `?q=` searches artist and title (#180). It composes with `?filter=` rather
        than replacing it, and is remembered exactly as little — for the same
        reason.
        """
        names, disruptions = _grid_artists(
            request, albums, _nfo_inventory(request), ignored_artwork
        )
        vars_ = _library_page_vars(
            albums,
            page,
            _library_limit(request, limit),
            anchor,
            filter,
            _library_search(q),
            ignored=ignored,
            audio=audio,
            timing=timing,
            disruptions=disruptions,
        )
        response = _templates(request).TemplateResponse(
            request,
            "partials/library_page.html",
            _ctx(
                request,
                **vars_,
                album_artists=names,
            ),
        )
        _remember_library_limit(response, limit)
        if anchor is not None or request.headers.get(_LIBRARY_PUSH_HEADER):
            # Only the server knows which page the anchor resolved to, and only the
            # server knows the whole view the search form just asked for, so the
            # address bar is corrected from here rather than by an hx-push-url the
            # control would have to guess before the answer existed.
            #
            # Confined to those two cases deliberately: this grid re-requests itself
            # on every `tasks-changed`, and a push per background refresh would bury
            # the Back button under a stack of identical entries. Every other control
            # here is a link that already spells its own URL.
            response.headers["HX-Push-Url"] = _library_index_url(
                vars_["page"], vars_["limit"], vars_["filter"], vars_["q"]
            )
        return response

    async def _log_lyrics_exception(jobs: background.Jobs, album: Album, message: str) -> None:
        # Keep the traceback on stdout and mirror just the album-linked outcome.
        await activity.log_async(
            jobs.store.events,
            partial(
                log.exception, message, extra={"album_id": album.id, "album_label": album.label}
            ),
        )

    @app.get("/lyrics/languages", response_class=HTMLResponse)
    async def lyric_language_options(request: Request, q: str = "") -> Response:
        """Keep the full ISO catalogue out of every album response."""
        request.state.skip_rescan = True
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        options = await jobs.io.run(partial(lyric_languages.search, q))
        return _templates(request).TemplateResponse(
            request, "partials/_lyric_languages.html", {"options": options, "query": q.strip()}
        )

    @app.get("/album/{album_id}/lyrics", response_class=HTMLResponse)
    @app.post("/album/{album_id}/lyrics", response_class=HTMLResponse)
    async def find_lyrics(
        request: Request,
        album_id: AlbumRouteId,
        track: list[str] = Form(default=[]),
        cleanup: bool = False,
        timing: str = "",
    ) -> Response:
        """Find lyrics sends only the eligible tracks shown when the button was pressed."""
        request.state.skip_rescan = True
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        provider: lrclib.Client = request.app.state.lrclib

        album = await jobs.io.run(partial(_find_album, request, album_id))
        if album.contribution_observation is None:
            # A fresh scan may lack the work evidence shown in the comparison.
            album = await contributions.warm_async(album, jobs.store)

        results = []
        warning = ""
        try:
            tracks = await jobs.io.run(partial(lyrics.read_album, album))
        except OSError, sidecar_mod.InvalidSidecarError, sidecar_mod.UnsupportedSchemaVersionError:
            await _log_lyrics_exception(jobs, album, "Cannot read tracks for lyrics search")
            tracks = []
            warning = "Couldn’t read the album’s files."
        local = cleanup and request.method == "GET" and any(t.cleanup for t in tracks)
        request.state.lyric_timing = (await _timing_plans(request, [album])).get(album.id)
        if tracks and request.method == "POST" and timing:
            try:
                if not request.state.lyric_timing:
                    raise lyric_choices.Stale("Timing checks are off or the suggestions changed.")
                plan, previews = await lyrics_gardener.reviewed_versions(
                    jobs, provider, album, timing
                )
                results = lyric_choices.timing_results(tracks, plan, previews)
            except (lyric_choices.Stale, lrclib.Unavailable) as error:
                warning = str(error)
                if isinstance(error, lyric_choices.Stale):
                    request.state.lyric_timing = None
                    request.app.state.scan_runner.lyrics_changed()
                await activity.record_async(
                    jobs.store.events,
                    f"Lyric timing review — {warning}",
                    Level.WARNING,
                    album_id=album.id,
                    album_label=album.label,
                )
        elif tracks and request.method == "POST":
            chosen = set(track)
            selected = [t for t in tracks if t.searchable and t.key in chosen]
            if not chosen or len(selected) != len(chosen):
                warning = "The tracks have changed. Search again to use the current tracks."
            else:
                results = await provider.search(jobs, selected)
                # One outcome for the selection. A service failure takes priority
                # over skipped candidates and the tracks left unsearched.
                problems = [result for result in results if result.error]
                if problems:
                    first = next((r for r in problems if r.interrupted), problems[0])
                    await activity.record_async(
                        jobs.store.events,
                        f"Lyrics search for {first.track.title} — {first.error}",
                        Level.ERROR if first.interrupted or not first.candidates else Level.WARNING,
                        album_id=album.id,
                        album_label=album.label,
                    )
        return await jobs.io.run(
            lambda: _templates(request).TemplateResponse(
                request,
                "partials/_lyrics_chooser.html" if results or local else "partials/_lyrics.html",
                _ctx(
                    request,
                    album=album,
                    lyric_tracks=tracks,
                    results={r.track.release_track_id: r for r in results},
                    cleanup_only=local,
                    timing_only=bool(timing),
                    lyrics_warning=warning,
                ),
                headers={"Cache-Control": "no-store"},
            )
        )

    @app.post("/album/{album_id}/lyrics/resume-cleanup", response_class=HTMLResponse)
    async def resume_lyrics_cleanup(
        request: Request, album_id: AlbumRouteId, track: str = Form()
    ) -> Response:
        request.state.skip_rescan = True
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(partial(_find_album, request, album_id))

        def write() -> _AlbumOutcome:
            lyric_writes.resume_cleanup(album, track)
            return _AlbumOutcome("Restored lyrics cleanup suggestion")

        return await _accept_album_write_async(
            request, album, "Restoring lyrics suggestion", lambda: jobs.write_io.run(write)
        )

    @app.post("/album/{album_id}/lyrics/apply", response_class=HTMLResponse)
    async def apply_lyrics(
        request: Request, album_id: AlbumRouteId, changes: str = Form()
    ) -> Response:
        request.state.skip_rescan = True
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(partial(_find_album, request, album_id))
        try:
            edits = lyric_choices.changes.validate_json(changes)
        except PydanticValidationError:
            raise HTTPException(422, "Invalid lyrics choices.") from None

        def refused(message: str) -> Response:
            return HTMLResponse(
                html.escape(message),
                headers={"HX-Retarget": "#lyrics-apply-error", "HX-Reswap": "innerHTML"},
            )

        if (
            any(e.pick or e.remove or e.replacements for e in edits)
            and not request.app.state.cfg.demo_mode
            and not activity_store.persistent()
        ):
            return refused("History is unavailable. Nothing applied.")
        try:
            decisions = await lyric_choices.prepare(jobs, request.app.state.lrclib, album, edits)
        except lyric_choices.Stale as error:
            return refused(str(error))
        except lrclib.Unavailable as error:
            await activity.record_async(
                jobs.store.events,
                f"Couldn’t apply lyrics. {error}",
                Level.ERROR,
                album_id=album.id,
                album_label=album.label,
            )
            return refused(f"Nothing applied. {error}")
        except OSError, sidecar_mod.InvalidSidecarError, sidecar_mod.UnsupportedSchemaVersionError:
            await _log_lyrics_exception(jobs, album, "Cannot read tracks to apply lyrics")
            return refused("Couldn’t check the album. No files changed.")

        def write() -> _AlbumOutcome:
            count, preferences = lyric_writes.apply(album, decisions)
            if not count:
                if preferences:
                    return _AlbumOutcome("Updated lyrics preferences")
                return _AlbumOutcome("Lyrics already up to date", record=False)
            outcome = (
                "Updated lyrics tags"
                if any(e.pick == "no-lyrics" or e.remove or e.replacements for e in edits)
                else "Embedded lyrics"
            )
            return _AlbumOutcome(outcome, f"{count} track{'s' if count != 1 else ''}")

        return await _accept_album_write_async(
            request, album, "Applying lyrics", lambda: jobs.write_io.run(write)
        )

    @app.post("/lyrics/restore/{album_id}", response_class=HTMLResponse)
    async def restore_lyrics(
        request: Request, album_id: AlbumRouteId, event_id: int = Form()
    ) -> Response:
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(partial(_find_album, request, album_id))
        try:
            history = await jobs.store.album_history(album.id, also=album.shared_history_ids)
        except activity_store.StoreUnavailableError:
            return await jobs.io.run(
                lambda: _flash_response(
                    "Couldn’t undo",
                    "this album’s history can’t be read right now",
                    level=Level.ERROR,
                    tasks_changed=False,
                    album=album,
                )
            )
        if not request.app.state.cfg.demo_mode and not activity_store.persistent():
            raise HTTPException(503, "History is unavailable. No files changed.")
        plan = lyric_writes.history_rows(history).get(event_id)
        if not plan:
            raise HTTPException(404, "No lyrics change to undo on that history entry.")

        def write() -> _AlbumOutcome:
            count, skipped = lyric_writes.restore(
                album,
                plan,
                keep_duplicates=request.app.state.cfg.gardener.lyrics_apply_up_to
                == lyric_coverage.Significance.CLEANUP,
            )
            details = f"{count} track{'s' if count != 1 else ''}"
            if skipped:
                details += ". Changed or unmatched files left alone: " + ", ".join(skipped)
            return _AlbumOutcome(
                "Lyrics restored" if count else "Nothing to undo",
                details,
                Level.WARNING if skipped else Level.INFO,
                record=bool(count),
            )

        return await _accept_album_write_async(
            request, album, "Undoing lyrics", lambda: jobs.write_io.run(write)
        )

    @app.post("/album/{album_id}/lyrics/{record_id}", response_class=HTMLResponse)
    async def preview_lyrics(
        request: Request, album_id: AlbumRouteId, record_id: int, track: str = Form()
    ) -> Response:
        request.state.skip_rescan = True
        if record_id <= 0:
            raise HTTPException(404)
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(partial(_find_album, request, album_id))
        provider: lrclib.Client = request.app.state.lrclib
        warning = ""
        preview = None
        tracks: list[lyrics.Track] = []
        try:
            tracks = await jobs.io.run(lambda: lyrics.read_album(album, external=False))
            if not any(t.key == track and t.searchable for t in tracks):
                raise HTTPException(409, "The track changed. Search again.")
            preview = await provider.preview(jobs, record_id)
        except OSError, sidecar_mod.InvalidSidecarError, sidecar_mod.UnsupportedSchemaVersionError:
            await _log_lyrics_exception(jobs, album, "Cannot read tracks for lyrics preview")
            warning = "Couldn’t read the album’s files."
        except lrclib.Unavailable as error:
            await activity.record_async(
                jobs.store.events,
                f"Couldn’t preview LRCLIB #{record_id}. {error}",
                Level.ERROR,
                album_id=album.id,
                album_label=album.label,
            )
            warning = str(error)
        return await jobs.io.run(
            lambda: _templates(request).TemplateResponse(
                request,
                "partials/_lyrics_preview.html",
                _ctx(
                    request,
                    album=album,
                    record_id=record_id,
                    track_key=track,
                    lyric_tracks=tracks,
                    preview=preview,
                    warning=warning,
                ),
                headers={"Cache-Control": "no-store"},
            )
        )

    @app.post("/album/{album_id}/audio-warning")
    async def audio_warning(
        request: Request,
        album_id: AlbumRouteId,
        evidence: str = Form(...),
        mute: bool = Form(False),
    ) -> Response:
        request.state.skip_rescan = True
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(partial(_find_album, request, album_id))
        album = await _refreshed_from_disk_async(request, album)
        findings = await _audio_findings(jobs, [album])
        if findings is not None:
            finding = findings.get(album.id)
            try:
                if (
                    finding
                    and finding.evidence == evidence
                    and await jobs.store.mute_audio_gaps(finding, mute)
                ):
                    return _quiet_response()
            except sqlite3.Error, activity_store.StoreUnavailableError:
                log.exception(
                    "Could not save audio warning preference for %s", album.id, extra=_LOG_ONLY
                )
            else:
                return await _flash_response_async(
                    request,
                    "The affected tracks changed. Reload the album and try again.",
                    level=Level.WARNING,
                    status_code=409,
                    tasks_changed=False,
                    record_activity=False,
                )
        return await _flash_response_async(
            request,
            "Couldn’t save the audio warning preference. Try again.",
            level=Level.ERROR,
            status_code=503,
            tasks_changed=False,
            record_activity=False,
        )

    @app.get("/album/{album_id}/acoustid", response_class=HTMLResponse)
    @app.post("/album/{album_id}/acoustid", response_class=HTMLResponse)
    async def album_acoustid(request: Request, album_id: AlbumRouteId) -> Response:
        """GET only reads evidence. Only an explicit POST can send fingerprints."""
        request.state.skip_rescan = True
        cfg: config_mod.Config = request.app.state.cfg
        if not cfg.acoustid.enabled or request.app.state.acoustid is None:
            raise HTTPException(404)
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(partial(_find_album, request, album_id))
        if not album.sidecar or not album.sidecar.mb_release_id:
            raise HTTPException(404)
        inspector: acoustid.Inspector = request.app.state.acoustid
        try:
            report = await inspector.report(
                jobs, album, cfg.acoustid, refresh=request.method == "POST"
            )
        except OSError, sqlite3.Error, activity_store.StoreUnavailableError:
            log.exception(
                "Could not read AcoustID evidence for %s", album.id, extra={"_activity": True}
            )
            report = acoustid.Report(
                [], "Couldn’t read the audio files or AcoustID cache. Try again."
            )
        findings = await _audio_findings(jobs, [album]) if request.method == "POST" else {}
        return await jobs.io.run(
            lambda: _templates(request).TemplateResponse(
                request,
                "partials/_acoustid.html",
                _ctx(
                    request,
                    album=album,
                    audio=report,
                    audio_findings=findings,
                    refresh_damage=request.method == "POST",
                ),
            )
        )

    @app.get("/album/{album_id}/revision")
    @_file_response
    def album_revision(request: Request, album_id: AlbumRouteId) -> JSONResponse:
        """What the album is now, for a page open on it (#975).

        The page asks after the status bar's `tasks-changed`, which says a scan
        published something, and after its own writes. A revision that differs
        from the one it was drawn from is the album changing under it. Read
        from the folders rather than the snapshot, so a page asking straight
        after its own write sees that write. `album_id` is where the album is
        now, since a re-tag can move it (#268), so a redraw lands there.

        An album archived for a re-download is off disk, with nothing to take a
        revision of (#1003): `redownloading` says its page is still waiting.
        Only a question here. The page's own route is what sends it on to the
        replacement, and settles the wait.

        `writing` says a confirmed review is still being written into the album
        in the background (#1053). Its files are part-written, so the page waits
        for the write to end rather than redrawing half of it.
        """
        album: Album | None = None
        if (awaited := _awaited_redownload(request, album_id)) is not None:
            _, album = awaited
            if album is None:
                return JSONResponse({"revision": None, "album_id": album_id, "redownloading": True})
        album = album or _find_album(request, album_id)
        if album_writes.writing(album):
            return JSONResponse({"revision": None, "album_id": album.id, "writing": True})
        return JSONResponse({"revision": _album_revision(album), "album_id": album.id})

    @app.get(
        "/album/{album_id}", response_class=HTMLResponse, dependencies=[Depends(_artist_names)]
    )
    async def album_page(
        request: Request,
        album_id: AlbumRouteId,
        ignored_artwork: NavidromeBookmarks,
        from_page: int = 1,
        from_filter: str | None = None,
        from_q: str | None = None,
        from_artist: str | None = None,
        artist_page: int = 1,
        artist_q: str = "",
        artist_nfo: str | None = None,
        artist_artwork: str | None = None,
        artist_albums: str | None = None,
        artist_updates: str | None = None,
        artist_new: bool = False,
        artist_view: str | None = None,
        edit_assignments: bool = False,
    ) -> Response:
        """The standalone album page (#103) — full tracklist plus the album's
        history, neither of which fits a viewport-constrained dialog.

        `?from_page=` is the Library page the tile was clicked on, so Back can
        return there (#139). It is a hint, not identity: absent (a bookmark, a
        link from Activity) simply means page 1, and the page renders the same
        either way.

        `?from_filter=` is the same idea for the Library's filter (#174), and it
        has to be carried explicitly: the page size survives this round trip in a
        cookie, but a filter is deliberately not remembered anywhere, so without
        this the trip out to an album and back would silently drop it — landing the
        reader in the whole library, one album into a list they were working
        through. Validated here too; this value reaches an href.

        `?from_q=` carries the search the same way and for the same reason (#180) —
        an album opened from a search of "aphex" goes Back to that search, not to
        the whole library.

        Served for a stale id too: `_find_album` resolves one forward through the
        alias chain, so a link written before the album was re-identified still
        lands here rather than 404-ing.

        The album's own directories are re-read before rendering (#151), so what
        this page shows is what is on disk now — not what the last background
        scan happened to see, which on a network mount could be startup.

        An album archived for a re-download keeps its page while it is off disk
        (#1003): that is where Re-download was pressed, and where the reader
        waits. It says what the Inbox card says, over the album's history, and
        once the replacement is in the library it is the album's page again,
        at the replacement's address if that is no longer this one.
        """
        # Where Back goes, which is the same wherever on this address it is drawn.
        back_to: dict[str, Any] = {
            "from_page": max(1, from_page),
            "from_filter": _library_filter(from_filter),
            "from_q": _library_search(from_q),
            "artist_back_url": (
                artists.detail_url(
                    from_artist,
                    page=max(1, from_page),
                    artist_page=max(1, artist_page),
                    artist_q=artist_q[:100],
                    artist_nfo=artist_nfo,
                    artist_artwork=artist_artwork,
                    artist_albums=artist_albums,
                    artist_updates=artist_updates,
                    artist_new=artist_new,
                    artist_view=_artists_layout(request, artist_view),
                )
                if from_artist and artists.mbid(from_artist)
                else None
            ),
        }
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        if (
            awaited := await jobs.io.run(lambda: _awaited_redownload(request, album_id))
        ) is not None:
            entry, back = awaited
            if back is None:
                return await _redownloading_page(request, entry, back_to)
            redownloads.settle(album_id)
            if back.id != album_id:
                # The replacement couldn't be tagged as the same release, so it
                # has an id of its own and this one will never answer again.
                query = f"?{request.url.query}" if request.url.query else ""
                return RedirectResponse(f"/album/{quote(back.id, safe='')}{query}", status_code=303)

        album = await jobs.io.run(partial(_find_album, request, album_id))
        album = await _refreshed_from_disk_async(request, album)
        cached = (
            await mb_cache.stored_release_snapshot_async(album.sidecar.mb_release_id, jobs.store)
            if album.sidecar and album.sidecar.mb_release_id
            else None
        )
        if album.sidecar:
            if album.sidecar.mb_release_id:
                request.state.release_answers[album.sidecar.mb_release_id] = cached
            if album.sidecar.mb_match_candidate:
                await _prepare_page_releases(
                    request, [album.sidecar.mb_match_candidate.mb_release_id]
                )
        if cached is not None and contributions.assess(album).eligible:
            observed = await contributions.observe_async(
                album, cached.payload, cached.fetched_at, jobs.store
            )
            request.app.state.scan_runner.publish_observations(album, observed)
            album = observed
        last_album_move = None
        try:
            history_read = await jobs.store.album_history(album.id, also=album.shared_history_ids)
            if (
                len(album.artist_credits) == 1
                and (artist_id := album.artist_credits[0].mbid)
                and any(e.artist_id == artist_id for e in history_read.events)
                and _history_kept(request.app)
            ):
                last_album_move = await jobs.store.latest_album_move(artist_id)
        except activity_store.StoreUnavailableError:
            history_read = None  # the unavailable section must not show a partial read
        caa = (
            await jobs.store.cached_cover_art(album.sidecar.mb_release_id)
            if album.sidecar and album.sidecar.mb_release_id
            else None
        )
        findings = await _audio_findings(jobs, [album])
        return await jobs.io.run(
            lambda: _render_album_page(
                request,
                album,
                history_read,
                last_album_move,
                cached,
                back_to,
                edit_assignments,
                caa,
                findings,
                ignored_artwork,
            )
        )

    def _render_album_page(
        request: Request,
        album: Album,
        history_read: AlbumHistory | None,
        last_album_move: album_moves.Recorded | None,
        cached: activity_store.CachedRelease | None,
        back_to: dict[str, Any],
        edit_assignments: bool,
        caa: activity_store.CachedCoverArt | None,
        findings: dict[str, audio_damage.Finding] | None,
        ignored_artwork: Mapping[str, str] | None,
    ) -> Response:
        # The tracklist and actions don't depend on the store, so a broken store
        # must not take the whole page down — but the history section has to say
        # it couldn't read rather than fall through to "Nothing recorded for this
        # album yet", which is the confident lie #104 is about.
        history = history_read.events if history_read is not None else []
        history_unavailable = history_read is None
        tag_changes: dict[int, tuple[tag_history.FieldChange, ...]] = {}
        restorable: set[int] = set()
        revertable: set[int] = set()
        if history_read is not None:
            # Already read as one group for this album's current identity and
            # its ancestors. File-based Undo checks remain outside SQL.
            detail = history_read.detail
            # Ids named from the release the album follows now (#801): a local
            # read, and the names History's older ids were given at the time
            # are the ones still on it. An id it no longer carries, a merged
            # release's say, shows shortened.
            stored = cached.payload if cached is not None else None
            names = tagger_mod.change_names(stored) if stored else {}
            tag_changes = {
                anchor: tag_history.named(rows, names)
                for anchor, rows in tag_history.group_by_action(history, detail).items()
            }
            # Only offer Undo where the images are actually still there (#131).
            restorable = _restorable_anchors(history, detail)
            # And where the tagging changed a tag this build can put back (#157).
            revertable = _revertable_anchors(history, detail)
        # The "wrong match" pencil's Undo (#639), on its newest row only, and only
        # while there is a release to put back. The cheap checks come first: the
        # files are read only for an album with no release and a row to offer.
        cleared_row = next(
            (
                e.id
                for e in history
                if e.source is activity_store.Source.ACTIVITY
                and e.message.startswith(_MATCH_CLEARED)
            ),
            None,
        )
        rematch_undo = (
            cleared_row
            if cleared_row is not None
            and album.sidecar is not None
            and not album.sidecar.mb_release_id
            and _cleared_release(album) is not None
            else None
        )
        albums = _albums(request)
        inventory = _nfo_inventory(request)
        listed = _artist_index(request, inventory, albums)
        sole = (
            listed.get(album.artist_credits[0].mbid or "")
            if len(album.artist_credits) == 1
            else None
        )
        diagnosis = None
        root = request.app.state.cfg.paths.music_dir
        if sole:
            diagnosis = navidrome.findings(
                listed.values(),
                inventory,
                root,
                only=sole.key,
                ignored=ignored_artwork,
            ).get(sole.key)
            if diagnosis and album.id not in diagnosis.restored:
                diagnosis = None
        ctx = _ctx(
            request,
            album=album,
            folders=_album_folders(album, root),
            audio_findings=findings,
            history=history,
            history_unavailable=history_unavailable,
            contribution=contributions.assess(album),
            tag_changes=tag_changes,
            lyric_changes=lyric_writes.history_summary(history_read) if history_read else {},
            restorable=restorable,
            revertable=revertable,
            rematch_undo=rematch_undo,
            # When this release was last read from MusicBrainz, for the panel's
            # "Checked" date (#355). A local SQLite read with no MusicBrainz call
            # in it, so the panel can state it as the page is built rather than
            # waiting on the /compare fetch that lands afterwards — which is what
            # let this move out of the note, whose every other value does need
            # that fetch.
            #
            # None when nothing has ever been read, and on an untagged album
            # there is no release to have read: both render no line at all,
            # rather than a claim about a check that never happened. No fallback
            # to `now` here, unlike /compare — that response IS a read, and this
            # one is not.
            mb_read_at=cached.fetched_at if cached is not None else None,
            # …and when the Cover Art Archive was last asked (#276). Another
            # local read; the row is simply absent until it has been asked once.
            caa_checked_at=caa.fetched_at if caa is not None else None,
            # The inbox's "you may already own this" pairing, for the action
            # blocks this page now renders (#150). Without it a surrendered
            # album's page would show the no-purchase panel while its inbox card
            # offers the Link — the same album, two answers, decided by which
            # surface you happened to open.
            #
            # In-memory and O(albums + potential downloads), against a page that
            # has already re-read the album's folders from disk. `_inbox_albums`
            # is not applied: this album's own suggestion is wanted whatever
            # group it would or wouldn't be filed under.
            surrender_suggestions=_reconcile_suggestions(
                albums,
                pending_downloads.all_pending(),
                request.app.state.cfg.paths.music_dir,
            )[1],
            album_artists=_album_artists(listed),
            album_undo=album_moves.undo_button(
                root, sole.key, sole.albums, inventory, history, last_album_move, album_id=album.id
            )
            if sole
            else {},
            move_offer=album_moves.offer(
                root,
                sole.key,
                sole.albums,
                inventory,
                diagnosis,
                available=history_read is not None
                and _history_kept(request.app)
                and ignored_artwork is not None,
            )
            if sole and diagnosis
            else None,
            artwork_finding=diagnosis,
            artwork_artist=sole,
            artwork_evidence=diagnosis.evidence(sole.key, inventory, root)
            if sole and diagnosis and ignored_artwork is not None
            else None,
            **back_to,
        )
        ctx["edit_assignments"] = edit_assignments
        # What the page is drawn from, so it can tell when the album changes
        # under it (#975): see `album_revision`. A page drawn while a confirmed
        # review is written into the album (#1053) is drawn from no finished
        # state, so whatever the write leaves differs from it, even when the
        # write had finished with the files by the time this read them.
        ctx["album_revision"] = "writing" if album_writes.writing(album) else _album_revision(album)
        # Format evidence exists before a release is chosen too. Keep the
        # header's link useful on an unmatched album, using files alone (#720).
        if not (album.sidecar and album.sidecar.mb_release_id):
            reads = _album_file_tags(album.path, album.folders)
            _, ctx["disk_tracks"] = _album_disk_view(album.path, album.folders, reads=reads)
            ctx["lyric_tracks"] = lyrics.tracks(album, reads[0])
            ctx["mb_names"] = {}
            ctx["mb_credits"] = {}
        return _templates(request).TemplateResponse(request, "album.html", ctx)

    @app.get("/library/{album_id}/contributions/editions", response_class=HTMLResponse)
    async def contribution_editions(request: Request, album_id: AlbumRouteId) -> Response:
        """An explicit, bounded sibling search; never replace the current match."""
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(partial(_find_album, request, album_id))
        album = await _refreshed_from_disk_async(request, album)
        contribution = contributions.assess(album)
        check: contributions.SiblingCheck | None = None
        current_release: dict[str, Any] | None = None
        group_id = None
        error = None
        sc = album.sidecar
        if not contribution.eligible or sc is None or not sc.mb_release_id:
            error = "No confirmed download or CD rip with source evidence to check."
        else:
            try:
                cached = await mb_cache.stored_release_snapshot_async(sc.mb_release_id, jobs.store)
                release = cached.payload if cached else None
                if release is None:
                    release = await mb_cache.fetch_release_async(sc.mb_release_id, jobs.store)
                    cached = await mb_cache.stored_release_snapshot_async(
                        str(release["id"]), jobs.store
                    )
                if release["id"] != sc.mb_release_id:
                    error = "MusicBrainz merged this release. Refresh the album header first."
                elif not (group_id := (release.get("release-group") or {}).get("id")):
                    error = "MusicBrainz has not supplied a release group for this release."
                else:
                    if album.contribution_observation is None:
                        # Fetched just now for want of a stored one: what it says
                        # about media and links is the observation.
                        observed = contributions.observe(
                            album, release, cached.fetched_at if cached else None
                        )
                        request.app.state.scan_runner.publish_observations(album, observed)
                        album = observed
                    releases, total = await mb_cache.fetch_release_group_editions_async(
                        str(group_id), jobs.store
                    )
                    # The live album, so the Library's filters see this browse.
                    observed = contributions.observe_group(album, releases, total)
                    request.app.state.scan_runner.publish_observations(album, observed)
                    album = observed
                    contribution = contributions.assess(album)
                    # A URL on any release (even physical or unspecified media)
                    # needs review before inviting an edit on the current one.
                    check = contributions.sibling_check(
                        releases, contribution, sc.mb_release_id, total
                    )
                    current_release = {
                        **mb_lookup.release_summary(release),
                        "barcode": release.get("barcode"),
                    }
            except mb_lookup.ReleaseGoneError:
                error = "MusicBrainz no longer has this release. Review its match."
            except mb_lookup.MBError as exc:
                await activity.log_async(
                    jobs.store.events,
                    partial(
                        log.warning,
                        "digital-release discovery failed for %s: %s",
                        sc.mb_release_id,
                        exc,
                    ),
                )
                error = f"Could not check digital releases: {exc}"
        return await jobs.io.run(
            lambda: _templates(request).TemplateResponse(
                request,
                "partials/_contribution_editions.html",
                _ctx(
                    request,
                    album=album,
                    contribution=contribution,
                    check=check,
                    current_release=current_release,
                    panel=contributions.panel(contribution, check) if check else None,
                    editions_group=group_id,
                    editions_error=error,
                    suggested_edition=(
                        linked[0]
                        if check
                        and check.complete
                        and len(linked := check.source_matches) == 1
                        and linked[0]["track_count"] == album.track_count
                        else None
                    ),
                ),
            )
        )

    @app.get("/library/{album_id}/origin", response_class=HTMLResponse)
    async def edit_origin(request: Request, album_id: AlbumRouteId) -> Response:
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(partial(_find_album, request, album_id))
        album = await _refreshed_from_disk_async(request, album)
        return await jobs.io.run(
            lambda: _templates(request).TemplateResponse(
                request,
                "partials/origin_modal.html",
                _ctx(request, album=album, origins=list(provenance.Origin)),
            )
        )

    @app.post("/library/{album_id}/origin", response_class=HTMLResponse)
    @_album_mutation
    async def set_origin(
        request: Request, album_id: AlbumRouteId, origin: str = Form(...)
    ) -> Response:
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(partial(_find_album, request, album_id))
        album = await _refreshed_from_disk_async(request, album)
        changed, response = await jobs.write_io.run(
            partial(_set_origin_files, request, album, origin)
        )
        runner: ScanRunner = request.app.state.scan_runner
        if changed and runner.is_engaged():
            await runner.refresh_album_async(album.folders)
        return response

    def _set_origin_files(request: Request, album: Album, origin: str) -> tuple[bool, Response]:
        if origin != "automatic" and origin not in {o.value for o in provenance.Origin}:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Unknown origin choice")
        target = None if origin == "automatic" else provenance.Origin(origin)
        changed = False
        # Each folder remains independently usable. Re-read its own sidecar,
        # never write the merged view back over unrelated per-folder decisions.
        parts = [(folder, sidecar_mod.read(folder)) for folder in album.folders]
        origin_changed = any((sc.origin_override if sc else None) != target for _, sc in parts)
        for folder, current in parts:
            if current is None:
                if target is None:
                    continue
                current = Sidecar(
                    mb_release_id=album.sidecar.mb_release_id if album.sidecar else None,
                    added_at=datetime.now(UTC),
                )
            # Accepting the release used the previous origin evidence. Clear it
            # across every part when the choice changes, including parts already
            # carrying the requested origin. An identical save remains a no-op.
            updated = replace(
                current,
                origin_override=target,
                accepted_release_id=None if origin_changed else current.accepted_release_id,
                mismatch_dismissal=None if origin_changed else current.mismatch_dismissal,
            )
            if current == updated:
                continue
            if not changed:
                audit.record(
                    "origin.set",
                    album_id=album.id,
                    origin=target.value if target is not None else "automatic",
                    folders=[str(folder) for folder in album.folders],
                )
            sidecar_mod.write(folder, updated)
            changed = True
        request.state.skip_rescan = True
        return changed, _flash_response(
            "Origin changed" if changed else "No change",
            "Automatic detection" if target is None else target.value,
            album=album,
            record_activity=changed,
            tasks_changed=changed,
        )

    @app.post("/library/{album_id}/release-accepted", response_class=HTMLResponse)
    @_album_mutation
    async def set_release_accepted(
        request: Request,
        album_id: AlbumRouteId,
        mbid: str = Form(...),
        accept: bool = Form(False),
        evidence: str = Form(""),
    ) -> Response:
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(partial(_find_album, request, album_id))
        album = await _refreshed_from_disk_async(request, album)
        result = await jobs.write_io.run(
            partial(_set_release_accepted, request, album, mbid, accept, evidence)
        )
        if isinstance(result, str):
            return await _flash_response_async(
                request,
                "Not changed",
                result,
                level=Level.WARNING,
                album=album,
                tasks_changed=False,
                status_code=status.HTTP_409_CONFLICT,
            )
        await album_writes.publish_async(jobs.write_io)
        if not isinstance(result, Album):
            return result
        rendered = await contribution_editions(request, album_id)
        rendered.headers["HX-Trigger"] = _quiet_response().headers["HX-Trigger"]
        rendered.headers["HX-Retarget"] = f"#contribution-editions-{result.id}"
        rendered.headers["HX-Reswap"] = "innerHTML settle:0ms"
        return rendered

    def _set_release_accepted(
        request: Request, album: Album, mbid: str, accept: bool, evidence: str
    ) -> Response | Album | str:
        """Dismiss the shown candidate evidence until better evidence appears (#779).

        `mbid` is the release the page showed: an acceptance of whatever the
        album is matched to by the time the click lands would accept a release
        nobody reviewed. Writes nothing but the sidecar field; tags, files and
        the match are untouched.

        The checkbox folds the already-rendered sections in place. Retiring a
        legacy acceptance replaces the panel to change its meaning and actions.
        A refusal is an error status, which puts the box back.
        """
        sc = album.sidecar
        if sc is None or not sc.mb_release_id:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "no confirmed release to accept")
        if sc.mb_release_id != mbid:
            return "this album is now matched to a different release; reload the page"
        assessment = contributions.assess(album)
        target = assessment.dismissal if accept else None
        if accept and (target is None or evidence != assessment.dismissal_token):
            return "the release comparison changed or is incomplete; reload the page"
        parts = [(folder, sidecar_mod.read(folder)) for folder in album.folders]
        if any(part is None or part.mb_release_id != mbid for _, part in parts):
            raise HTTPException(status.HTTP_409_CONFLICT, "album folders changed; reload the page")
        if all(
            part is not None
            and part.mismatch_dismissal == target
            and part.accepted_release_id is None
            for _, part in parts
        ):
            # Idempotent: a double click writes nothing.
            return _quiet_response(tasks_changed=False)
        for folder, part in parts:
            assert part is not None
            updated = replace(part, accepted_release_id=None, mismatch_dismissal=target)
            if updated != part:
                sidecar_mod.write(folder, updated)
        request.state.skip_rescan = True
        response = _quiet_response()
        if sc.accepted_release_id == mbid:
            # Retiring an older permanent acceptance changes the available
            # contribution and checkbox meaning. Swap it in this response, not
            # a later GET that could replace a release button mid-click.
            return album
        return response

    @app.get("/library/{album_id}/compare", response_class=HTMLResponse)
    async def library_compare(
        request: Request,
        album_id: AlbumRouteId,
        ignored: AlbumBookmarks,
        check: bool = False,
        reread: bool = False,
    ) -> Response:
        """On-demand disk-vs-MB comparison for a tagged album — the per-field tag
        comparison (#106) and the per-track one, from a SINGLE MusicBrainz fetch.

        Both halves need the same release, so they share one request rather than
        costing two against a 1-req/sec budget (review-gate item 6).

        Served from the release cache (#127), so opening album pages no longer
        spends a rate-limited request each. Three ways in, spelled the way the
        Artwork section spells them (#436) — and only two of them can leave the
        machine:

        * **no parameter** — render from the stored payload *whatever its age*,
          network untouched, and ask the browser to come back for a fresh one
          when that payload is past its TTL (#387). Nothing stored is the one
          case that must fetch here: there is no comparison to show while it
          waits.
        * **`?check=1`** — the refresh behind that render. Goes through the TTL,
          so it costs a request exactly when the render it replaces was stale,
          and never re-triggers.
        * **`?reread=1`** — the user pressing "read again" on the staleness line:
          a live fetch regardless, refreshing the stored row. That control is
          what keeps a cached comparison from being a dead end — the user can
          always see how old the answer is, and always get a newer one, without
          touching a config file.

        The MusicBrainz cost is unchanged in all three: a stale album spent one
        request when the page blocked on it, and spends one now that the page
        doesn't.
        """
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(lambda: _find_album(request, album_id))
        sc = album.sidecar
        if sc is None or not sc.mb_release_id:
            return HTMLResponse(
                '<p class="text-2xs text-muted italic mt-2">'
                "No MusicBrainz release to compare against.</p>"
            )
        request.state.lyric_timing = (await _timing_plans(request, [album])).get(album.id)
        # Around the whole thing (#300). The MusicBrainz fetch and the tag read
        # carry their own guards, but this is the one that catches a page that
        # was slow without any single phase crossing its threshold — which is
        # the shape of #299, where the page stalls and nothing says why.
        with timing.warn_if_slow(
            "album comparison", _SLOW_COMPARE, album=album.path, mbid=sc.mb_release_id
        ):
            cached = await mb_cache.stored_release_snapshot_async(sc.mb_release_id, jobs.store)
            lookup: Release | mb_lookup.MBError | None = None
            if check or reread or cached is None:
                try:
                    lookup = await jobs.read(
                        partial(
                            mb_cache.fetch_release_async,
                            sc.mb_release_id,
                            jobs.store,
                            max_age=mb_cache.FRESH if reread else None,
                        )
                    )
                except mb_lookup.MBError as error:
                    # Carry the failure to the renderer's existing deleted /
                    # unavailable branches, alongside prepared local artwork.
                    lookup = error
            # A cold lookup can supply the release group for the first time.
            # Read artwork evidence afterwards, so its sibling control is live
            # even if the later, out-of-band archive request fails.
            caa_reads = await _artwork_reads(request, sc.mb_release_id)
            prepared = cached
            fetched_over = None
            if isinstance(lookup, mb_lookup.ReleaseGoneError):
                prepared = None
                await activity.log_async(
                    jobs.store.events,
                    partial(
                        log.warning,
                        "album %s names release %s, which MusicBrainz no longer has",
                        album.path,
                        sc.mb_release_id,
                    ),
                )
            elif isinstance(lookup, mb_lookup.MBError):
                prepared = await mb_cache.stored_release_snapshot_async(
                    sc.mb_release_id, jobs.store
                )
                if prepared is not None:
                    await activity.log_async(
                        jobs.store.events,
                        partial(
                            log.warning,
                            "could not refresh release %s: %s",
                            sc.mb_release_id,
                            lookup,
                        ),
                    )
            elif lookup is not None:
                observed = await mb_cache.stored_release_snapshot_async(
                    str(lookup["id"]), jobs.store
                )
                prepared = activity_store.CachedRelease(
                    lookup, observed.fetched_at if observed is not None else datetime.now(UTC)
                )
                fetched_over = cached.payload if cached is not None else None
            assessment = (
                await gardener.refresh_after_fetch_async(
                    album, prepared.payload, jobs, before=fetched_over
                )
                if prepared is not None
                else None
            )
            return await jobs.io.run(
                partial(
                    _compare_response,
                    request,
                    album,
                    sc.mb_release_id,
                    cached,
                    lookup,
                    prepared=prepared,
                    assessment=assessment,
                    caa_reads=caa_reads,
                    ignored=ignored,
                    check=check,
                    reread=reread,
                )
            )

    def _compare_response(
        request: Request,
        album: Album,
        mbid: str,
        cached: activity_store.CachedRelease | None,
        lookup: Release | mb_lookup.MBError | None,
        *,
        prepared: activity_store.CachedRelease | None,
        assessment: gardener.Assessment | None,
        caa_reads: caa_cache.Reads,
        ignored: Mapping[str, activity_store.IgnoredUpdate],
        check: bool,
        reread: bool,
    ) -> Response:
        """Render a prepared answer or failure alongside its artwork evidence.

        Provider and cache waits precede this file/render work. Re-raising a
        prepared failure here preserves the distinct deleted and unavailable
        responses, including their local artwork and retry controls.

        Takes the release id rather than the sidecar: the caller has already
        established it is present, and passing the narrowed value states that
        precondition in the signature instead of leaving it as something the
        two functions have to agree about silently."""
        if not (check or reread) and cached is not None:
            assert assessment is not None
            # The stored payload, at any age, and no network at all (#387). An
            # album read last night has the whole answer sitting in SQLite, and
            # the page used to show "Checking tags against MusicBrainz…" over the
            # top of it until a live fetch came back — a placeholder standing in
            # for data we already had.
            #
            # `stored_release`, not `fetch_release(max_age=...)`: the TTL decides
            # whether to ASK AGAIN, and this render does not depend on the answer.
            # The answer's age schedules the refresh; `?check=1` makes it.
            #
            # A merged id has no row of its own — rows are keyed by the id the
            # release actually has (#268) — so a merge always falls through to
            # the fetch below and is discovered there, never half-reported off a
            # row that predates it.
            return _comparison_response(
                request,
                album,
                mbid,
                cached.payload,
                assessment=assessment,
                caa_reads=caa_reads,
                ignored=ignored,
                refreshing=mb_cache.release_answer_due(cached),
                read_at=cached.fetched_at,
            )
        try:
            if isinstance(lookup, mb_lookup.MBError):
                raise lookup
            assert lookup is not None  # A cold or explicit check always prepared a result.
            release = lookup
        except mb_lookup.ReleaseGoneError:
            # A 404 is an ANSWER, not a failure: the release has been deleted
            # from MusicBrainz, and no amount of retrying will bring it back.
            # Saying "couldn't fetch" would invite the user to try again forever.
            #
            # This is the only place that finds out, so it carries the whole
            # response to it (#210): the tags here, the tracklist and a banner
            # out-of-band, and a disabled Re-tag out-of-band — nothing behind
            # that button can succeed. The banner ASKS rather than sending the
            # album to the inbox: the user may have opened this page for
            # something else.
            #
            # Both panels still render, from the files alone (#228). MusicBrainz
            # is gone; the tags are not, and they are what the user needs to go
            # find the replacement release.
            gone_reads = _album_file_tags(album.path, album.folders)
            comparison, tracks = _album_disk_view(album.path, album.folders, reads=gone_reads)
            gone_artwork = _artwork_view(
                album,
                tracks=gone_reads[0],
                folder_cover=_folder_cover_policy(request),
                reads=caa_reads,
            )
            return _templates(request).TemplateResponse(
                request,
                "partials/_release_gone.html",
                # No release, so no names to put on the ids the files carry
                # (#298) and no credits to break an artist phrase into (#309) —
                # they render as raw MBIDs, still linked, and as the flat strings
                # the files carry, which is what the user searches MusicBrainz
                # with to find the replacement.
                _ctx(
                    request,
                    album=album,
                    comparison=comparison,
                    tracklist=tracks,
                    mb_names={},
                    mb_credits={},
                    # …and no release events either (#329): MusicBrainz has
                    # deleted the release, so there is nothing to say about
                    # where it came out beyond the country the files carry.
                    mb_release_events=(),
                    # The Artwork section, from the pass just made (#485). This
                    # response is the only thing that fills it on an identified
                    # album, and a deleted release is no reason to stop showing
                    # the user their own artwork — the same argument #228 makes
                    # for still showing them their own tags.
                    lyric_tracks=lyrics.tracks(album, gone_reads[0]),
                    artwork=gone_artwork,
                    # …and the archive is still asked (#436). It is keyed by the
                    # MBID, not by whether MusicBrainz still serves the release —
                    # a deleted release can have a cover in the archive, and this
                    # album's artwork is exactly what its owner is about to go
                    # through looking for the replacement.
                    caa_check_due=_caa_check_due(mbid, gone_artwork, reads=caa_reads),
                ),
            )
        except mb_lookup.MBError as e:
            # A refresh that failed still has the answer it was refreshing (#387).
            # Wiping a comparison the user is reading, to report that a request
            # they never made didn't work, would make a stale-first render worse
            # than the placeholder it replaced — so keep showing what we had, and
            # say what it is. The re-read control comes back with it, which is
            # the way to try again.
            if prepared is not None:
                assert assessment is not None
                return _comparison_response(
                    request,
                    album,
                    mbid,
                    prepared.payload,
                    assessment=assessment,
                    read_at=prepared.fetched_at,
                    caa_reads=caa_reads,
                    ignored=ignored,
                    refreshing=False,
                    refresh_error=str(e),
                    asking=check or reread,
                )
            # A template rather than a bare string so the failure reaches BOTH
            # halves of the page (#228): the in-band note here settled Tags, and
            # Tracks was left on its "checking…" placeholder forever, reading as
            # a request still in flight when this one had already failed.
            #
            # Jinja autoescapes `error`, which is what keeps upstream
            # MusicBrainz client text — off-box, unsanitised — out of the DOM as
            # markup.
            #
            # The Artwork section still renders (#485). This response is the
            # only thing that fills it, and the section never needed the
            # release: holding it hostage to a fetch that failed would empty it
            # for the length of a MusicBrainz outage.
            #
            # Its own pass over the files — this branch made none, and there is
            # no comparison here to share one with.
            audio, _ = _album_file_tags(album.path, album.folders)
            failed_artwork = _artwork_view(
                album, tracks=audio, folder_cover=_folder_cover_policy(request), reads=caa_reads
            )
            return _templates(request).TemplateResponse(
                request,
                "partials/_compare_failed.html",
                _ctx(
                    request,
                    album=album,
                    error=str(e),
                    lyric_tracks=lyrics.tracks(album, audio),
                    artwork=failed_artwork,
                    # …and the archive is still asked (#436): a different
                    # service, and MusicBrainz being unreachable is no reason to
                    # stop asking it. The section armed this when it fetched
                    # itself, and must still.
                    caa_check_due=_caa_check_due(mbid, failed_artwork, reads=caa_reads),
                ),
            )
        assert prepared is not None and assessment is not None
        return _comparison_response(
            request,
            album,
            mbid,
            release,
            assessment=assessment,
            read_at=prepared.fetched_at,
            caa_reads=caa_reads,
            ignored=ignored,
            asking=check or reread,
        )

    def _comparison_response(
        request: Request,
        album: Album,
        mbid: str,
        release: Release,
        *,
        assessment: gardener.Assessment,
        read_at: datetime,
        caa_reads: caa_cache.Reads,
        ignored: Mapping[str, activity_store.IgnoredUpdate],
        refreshing: bool = False,
        refresh_error: str | None = None,
        asking: bool = False,
    ) -> Response:
        """Render the comparison from `release`, whether it came off the wire or
        out of the store (#387).

        `refreshing` asks the browser to come back for a fresher payload and
        holds the controls that act on this one — Re-tag and the ignore box —
        for as long as that takes. `refresh_error` is the other end of the same
        story: the fresher payload was asked for and did not come.

        Both are properties of THIS response rather than of the release, which
        is why they are arguments and not something the template infers from a
        timestamp: the same stored payload renders one way behind a refresh and
        another way after one failed.

        `asking` says this response IS one of those refreshes, and it decides
        one thing: whether the Artwork section rides along (#485). It cannot be
        inferred from `refreshing`, which is false on a refresh response and
        equally false on the first render of an album whose payload is fresh.

        `assessment` has already published the matching update verdict and
        recorded any news through the async owner (#1024); only file reads and
        rendering remain here."""
        known: dict[str, activity_store.CachedRelease | None] = getattr(
            request.state, "release_answers", {}
        )
        known[str(release["id"])] = activity_store.CachedRelease(release, read_at)
        request.state.release_answers = known
        # No `assess_match` here any more (#135). It re-opened every file in the
        # album for a duration and a title that `_album_comparison` had just
        # read, to produce a release-fit verdict that is stale news on an album
        # already linked to that release — the tracklist now says what actually
        # differs, track by track. It stays where it earns its keep: behind the
        # Needs MBID suggestion card, deciding whether to link at all.

        # ONE pass over the files, for both halves of what this response
        # describes (#485). The Artwork section used to fetch itself and open
        # every file again; it is rendered from here now, so a page view reads
        # the album once instead of twice.
        reads = _album_file_tags(album.path, album.folders)
        tagging = _tagging(request, album)
        comparison, tracks = _album_comparison(
            album.path,
            release,
            album.folders,
            reads=reads,
            tagging=tagging,
            included_pregaps=album.sidecar.included_pregaps if album.sidecar else (),
        )
        # Opening an album is a look at exactly the question the Library filter
        # asks, against a release already in hand — the prepared assessment has
        # recorded it on the snapshot's Album (#287). That is what lets the filter
        # be useful before the background pass exists (#270): browsing fills it
        # in, and a re-tag taken from this very page clears the flag on the next
        # visit, because the plan then comes back empty.
        #
        # Costs one read per file on top of the comparison, which is affordable
        # on a page the user asked for and is exactly why the Library's own
        # render cannot do this for every tile.
        album = assessment.album
        plan = assessment.plan
        assignment_review = tagger_mod.assignment_review(release, [t for _, t in reads[0]])
        # The artwork half of the page's findings, from the pass made above
        # rather than from one of its own (#485).
        #
        # ONLY on the render that opened the page. A MusicBrainz refresh
        # re-renders this response, and the Artwork section has no business
        # riding along on it: artwork facts are disk facts, built from the file
        # pass and the cover-art cache, and nothing in a fresher MB payload can
        # change them. Sending it anyway would swap the whole section a second
        # time — over the top of whatever the archive's own check had just put
        # there, from an older answer — which is the #477 failure exactly.
        #
        # The tag finding no longer owns the artwork description or checkbox
        # (#509). A refresh needs neither an artwork view nor its image bytes:
        # the artwork response owns the plan, and the page keeps the checkbox.
        #
        # No network in any of it: the archive's answer and its image both come
        # from the local cache, exactly as the artwork endpoint's render does,
        # and the file pass is one this response has already made. Asking the
        # archive stays where it was, behind the out-of-band check the section
        # triggers once it is on screen (#436).
        caa_answer = caa_cache.stored(mbid, reads=caa_reads)
        artwork_view = (
            None
            if asking
            else _artwork_view(
                album,
                caa_answer,
                album_artwork_mod.archive_image(mbid, reads=caa_reads),
                tracks=reads[0],
                folder_cover=_folder_cover_policy(request),
                reads=caa_reads,
            )
        )
        ctx = _ctx(
            request,
            album=album,
            # Whether a newer payload is on its way, and whether the last attempt
            # at one failed (#387). The template turns the first into the
            # out-of-band trigger that goes and gets it, a spinner where the
            # re-read control sits, and a hold on the two controls that act on a
            # release — Re-tag and the ignore box — because the release they
            # would act on may not be the one that answers.
            refreshing=refreshing,
            refresh_error=refresh_error,
            # Judge the bookmark snapshot AFTER `refresh_flag` sets
            # `album.mb_version`, against the payload actually on display.
            update_ignored=gardener.is_ignored(album, ignored),
            # Whether any of the update is the user's own setting arriving
            # (#685), which the section says so they look to Settings for it.
            follows_settings=plan is not None and gardener.follows_settings(plan),
            tag_updates=plan is not None and not plan.empty,
            # The release this update was judged against, for Apply to write
            # exactly that or nothing: a reviewed write (#532, #1060). Taken
            # under the choices `/retag` checks it with, as the apply pass's is.
            release_fingerprint=retag_mod.release_fingerprint(release, mbid, tagging),
            contribution=contributions.assess(album),
            comparison=comparison,
            tracklist=tracks,
            lyric_tracks=lyrics.tracks(album, reads[0]),
            assignment_review=assignment_review,
            absent_media=_absent_media_summary(album, release),
            shape_mismatch=_shape_mismatch(album, release),
            # What the note beside the hexagon reports — now a real timestamp
            # rather than an assumed "just now" (#127). The release may have come
            # from the cache, in which case this is when it was actually read,
            # which is the whole point: a user comparing their tags against
            # MusicBrainz needs to know whether an edit they just made upstream
            # is in what they are looking at.
            #
            # Falls back to now only when the row is somehow missing (a store
            # that failed the write it was just asked for) — "read just now" is
            # then still true of the fetch that produced this response.
            mb_read_at=read_at,
            # The Artwork header's date, if this response renders that section.
            caa_checked_at=(caa_answer.fetched_at if caa_answer else None),
            # What the Artwork section shows, rendered out of band from here
            # (#485).
            artwork=artwork_view,
            # …and whether this response should swap that section (#477, #488).
            # False on a refresh: the section may have been
            # redrawn since — by a choice, or by a candidate that has landed —
            # and this response's older answer must not overwrite it.
            artwork_section=not asking,
            # …and whether it should ask the archive once it is on screen — the
            # same rule the artwork endpoint applies (#436). Never on a response
            # that carries no section, which is what keeps one page view to one
            # check: the render that opened the page arms it, and the refresh
            # landing afterwards does not arm it again.
            # `artwork_view` is None exactly when this response is `asking`.
            caa_check_due=artwork_view is not None
            and _caa_check_due(mbid, artwork_view, reads=caa_reads),
            # What the panel's MusicBrainz ids are called (#298). Off the same
            # release the comparison is built from, so an id and the name shown
            # for it can never come from two different payloads — which is the
            # one way this could put an artist's name over another artist's id.
            mb_names=tagger_mod.mbid_names(release),
            # How MusicBrainz spells each artist credit on this release, keyed by
            # the phrase it renders as (#309), so "A feat. B" can be drawn as the
            # two artists it names rather than as one flat string. Off the same
            # release as the comparison, for the reason `mb_names` is: the phrase
            # and its parts must come from one payload, or the page shows one
            # artist's name over another artist's link.
            mb_credits=tagger_mod.artist_credits(release),
            # Where and when MusicBrainz says this release came out (#329). The
            # Country row shows one code because that is what the tag carries —
            # Picard's `releasecountry` is a scalar too — and a release issued
            # in three countries then reads as MusicBrainz knowing only one.
            #
            # Page context rather than part of the comparison, alongside
            # `mb_names` and `mb_credits` and for the same reason: `compare` is
            # pure functions over values and never sees a release payload.
            mb_release_events=tagger_mod.release_events(release),
            # The release MusicBrainz now serves under the id this album names,
            # when that is a DIFFERENT release — i.e. it has been merged away
            # (#361). None on every album whose release has not moved, which is
            # all but a handful.
            #
            # The redirect is the whole of the evidence, and this is the only
            # place with both halves of it in hand: `mbid` is what was asked for
            # and `release["id"]` is what came back. #268 detects it identically
            # one function over, at re-tag time, and that is where the merge is
            # RECORDED — an album page is a look, and looking is not an event.
            #
            # The old id is not passed alongside: the sidecar carries it, the
            # badge already links it, and a second copy in the context is a
            # second thing to keep true.
            merged_to=release["id"] if release["id"] != mbid else None,
            # The re-tag box went in #863. It listed what a re-tag would change
            # in fields nothing else on this page showed (#291), and #295, #309,
            # #360 and #361 each gave one of those a place of its own. The last
            # was a per-track tag over the column cap, which is now stated under
            # each track it changes on.
        )
        return _templates(request).TemplateResponse(request, "partials/library_compare.html", ctx)

    @app.post("/library/{album_id}/unlink", response_class=HTMLResponse)
    @_album_mutation
    def library_unlink(
        request: Request, album_id: AlbumRouteId, forget_url: bool = Form(False)
    ) -> Response:
        """Undo a Bandcamp link. Two modes:

        - **Unlink** (`forget_url=False`): clear the purchase `item_id` but keep the
          `store_url`, so the album reverts to Needs Linking and a later sync/manual
          match can re-link it. For temporarily undoing a *correct* link.
        - **Wrong match** (`forget_url=True`): also drop the `store_url` (and the
          bandcamp block), so no future sync re-links it by slug and adoption can't
          re-adopt it. The album stays correctly tagged in the Library (COMPLETE);
          the freed purchase re-surfaces as unmatched for correct handling. Without
          this, keeping the wrong `store_url` would just re-link the same wrong
          purchase on the next sync.

        The activity entry is `_flash_response`'s, and only its — recording one
        here as well wrote the feed twice for one press (#342). The purchase id
        being dropped isn't lost with it: `_audit_sidecar_change` diffs `item_id`
        (and `store_url`) as `old->new` under this request's action id."""
        album = _find_album(request, album_id)
        sc = album.sidecar
        if sc is None or sc.bandcamp is None or sc.bandcamp.item_id is None:
            return _flash_response(
                "Nothing to unlink",
                "not linked to a Bandcamp purchase",
                level=Level.WARNING,
                album=album,
            )
        if forget_url:
            new_sc = replace(sc, store_url=None, bandcamp=None)
            dest = "Library (URL forgotten)"
        else:
            new_sc = replace(sc, bandcamp=BandcampInfo(item_id=None, band_id=sc.bandcamp.band_id))
            dest = "Needs Linking"
        sidecar_mod.write(album.path, new_sc)
        request.app.state.scan_runner.request_scan()
        return _flash_response("Unlinked", f"now {dest}", album=album)

    @app.post("/library/{album_id}/rematch", response_class=HTMLResponse)
    @_album_mutation
    async def library_rematch(
        request: Request, album_id: AlbumRouteId, on_album_page: bool = Form(False)
    ) -> Response:
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(partial(_find_album, request, album_id))
        album = await _refreshed_from_disk_async(request, album)
        changed, response = await jobs.write_io.run(
            partial(_rematch_files, request, album, on_album_page)
        )
        runner: ScanRunner = request.app.state.scan_runner
        if changed and runner.is_engaged():
            await runner.refresh_album_async(album.folders)
        return response

    def _rematch_files(
        request: Request, album: Album, on_album_page: bool
    ) -> tuple[bool, Response]:
        """Mark the MusicBrainz match as wrong, deriving the album back to Needs
        MBID — where the manual search / store-URL-candidate tools let the user
        pick the correct release and re-tag.

        Unlinks through `sidecar.unlink`, shared with the undo that removes a
        release id (#158/#166): it mints the path-derived `temp_uid`, audits the
        identity change, and keeps the Bandcamp link (`store_url` / `item_id`).
        No candidate — re-offering the release the user just called wrong would
        undo their own judgement, which is the one way this differs from the undo.

        The activity entry is `_flash_response`'s, and only its — recording one
        here as well wrote the feed twice for one press (#342). The release id
        being cleared isn't lost with it: the `sidecar.unlink` write above audits
        `mbid` as `old->new` under this request's action id.

        The on-disk tags are left untouched until the user re-tags.
        Non-destructive."""
        sc = sidecar_mod.read(album.path)
        if sc is None or not sc.mb_release_id:
            return False, _flash_response(
                "Nothing to re-match",
                "no MusicBrainz release to replace",
                level=Level.WARNING,
                album=album,
                tasks_changed=False,
                record_activity=False,
            )
        # The temporary ID identifies the same whole album, including parts in
        # other directories. Each part retains its own provenance (#743).
        uid = id_registry.get_or_mint(album.path)
        parts = [(folder, sidecar_mod.read(folder)) for folder in album.folders]
        for _, part in parts:
            if part is None or part.mb_release_id != sc.mb_release_id:
                raise HTTPException(
                    409, "The album changed. Reload it before changing its release."
                )
        for folder, part in parts:
            assert part is not None
            sidecar_mod.unlink(folder, replace(part, temp_uid=uid))
        # A duplicate copy's address includes its location; sidecar.write only
        # knows the bare release ID. Preserve links to this particular copy.
        if album.id != sc.mb_release_id:
            activity_store.record_alias(album.id, uid)
        request.state.skip_rescan = True
        response = _flash_response(
            _MATCH_CLEARED,
            "→ Needs MBID — pick the correct release",
            album=album,
        )
        if on_album_page:
            response.headers["HX-Redirect"] = _album_location(request, uid)
        return True, response

    @app.post("/library/{album_id}/rematch/undo", response_class=HTMLResponse)
    @_album_mutation
    async def undo_rematch(request: Request, album_id: AlbumRouteId) -> Response:
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(partial(_find_album, request, album_id))
        album = await _refreshed_from_disk_async(request, album)
        result = await jobs.write_io.run(partial(_undo_rematch_files, request, album))
        if isinstance(result, Response):
            return result
        runner: ScanRunner = request.app.state.scan_runner
        if runner.is_engaged():
            await runner.refresh_album_async(album.folders)
        return await jobs.write_io.run(partial(_undo_rematch_response, request, album, result))

    def _undo_rematch_files(request: Request, album: Album) -> Response | str:
        """Put back the release the "wrong match" pencil cleared (#639).

        The release is the one the files still carry (`_cleared_release`): the
        pencil left them alone, so they are the record of what it took away, and
        nothing had to be kept for this. The sidecar follows the files, as
        adoption does when it links an album from its own tags — the release id,
        and `tagged_at` stamped now. Any suggestion made since goes with the
        Undo: the user has just said which release this is.

        Idempotent: once relinked there is nothing to put back, and a second
        press writes nothing — not even a History line saying so.
        """
        mbid = _cleared_release(album)
        if album.sidecar is None or mbid is None:
            return _flash_response(
                "Nothing to undo",
                "this album's files no longer name one release to put back",
                tasks_changed=False,
                album=album,
                record_activity=False,
            )
        parts = [(folder, sidecar_mod.read(folder)) for folder in album.folders]
        for _, part in parts:
            if part is None or part.mb_release_id:
                raise HTTPException(
                    409, "The album changed. Reload it before restoring its release."
                )
        for folder, part in parts:
            assert part is not None
            sidecar_mod.write(
                folder,
                replace(
                    part, mb_release_id=mbid, mb_match_candidate=None, tagged_at=datetime.now(UTC)
                ),
            )
        request.state.skip_rescan = True
        return mbid

    def _undo_rematch_response(request: Request, album: Album, mbid: str) -> Response:
        current = next(a for a in _albums(request) if album.path in a.folders)
        if current.id != mbid:
            activity_store.record_alias(album.id, current.id)
        return _flash_response(
            "MB match restored",
            _matched_detail(mbid, "the release its files carry"),
            extra_triggers={"album-retagged": {"album_id": current.id}},
            album=album,
        )

    @app.post("/retag/{album_id}", response_class=HTMLResponse)
    async def retag(
        request: Request,
        album_id: AlbumRouteId,
        overwrite_art: bool = Form(False),
        accept_short: bool = Form(False),
        art_plan: str = Form(""),
        include_artwork: Literal["true", "false"] = Form("true"),
        artwork_scope: str = Form("additions"),
        use: str = Form(""),
        release_fingerprint: str = Form(""),
    ) -> Response:
        """Re-tag a Library album from the MusicBrainz release it names.

        `release_fingerprint` is the release the album page's update was
        judged against, from its **Apply updates** (#1060). With it this is a
        reviewed write (#532): exactly that stored release, whatever its age,
        with no request, or nothing at all if a newer one has been stored
        since, and the page is drawn again to show it. Without it, from a
        control that shows no update, the release is fetched fresh, as an
        unreviewed write's must be.

        `accept_short=True` is the user's answer to the offer this endpoint makes
        when the guard refuses (#252) — tag the files against a release that lists
        more tracks than are on disk. It is a decision, so it arrives from a
        control the user pressed; the endpoint never infers it from the counts.

        `art_plan` is the fingerprint of the artwork this re-tag would add, as
        the Artwork section drew it (#469). Absent when the section has not
        loaded — the re-tag then writes what its own plan says, as every
        tagging without a page does.

        `use` is the choices the user made row by row, spelled as the Artwork
        section's own render spells them (#472, #488, #659). The plan is
        REBUILT here, so the choices have to be made again: without them the
        rebuilt plan is the size rule's, which matches its own fingerprint and
        writes the image the user had just overridden. It arrives with `art_plan` and
        `artwork_scope` from the section's own element, which is what keeps all
        three describing one plan.

        `include_artwork` is the album page's artwork checkbox (#482). DEFAULTS
        TO TRUE, because absence means "a caller with no checkbox at all", which
        must keep the artwork half it has always had.

        That default is why the page cannot rely on the usual checkbox contract.
        An unticked box posts NOTHING, and here nothing means *included* — the
        opposite of what the user just asked for. So the control posts the
        choice explicitly: a hidden `false` ahead of a checkbox sending `true`,
        which Starlette resolves last-wins, making all three states distinct.

        It is declared as the two strings on the wire, not as a `bool`, because
        FastAPI applies that same checkbox contract itself: from 0.147 a `bool`
        form field the request leaves out reads as False whatever default it
        declares (#808). That silently stripped the artwork from every caller
        without the checkbox. A string keeps the default this route declares,
        and anything but the two values is still refused.

        `artwork_scope` says which fingerprint `art_plan` was taken at, and has
        to be declared rather than inferred. The combined **Apply updates**
        control carries the plan the page drew in full — `Scope.ALL`,
        replacements included — while every other host of this endpoint carries
        the ADDITIONS fingerprint through `hx-include`. Comparing one against
        the other always mismatches, so an undeclared scope would withhold the
        artwork on every press and report a page that had gone stale when
        nothing had changed at all.
        """
        artwork_included = include_artwork == "true"
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(partial(_find_album, request, album_id))
        sc = album.sidecar
        if not sc or not sc.mb_release_id:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "no mb_release_id on sidecar to re-tag from"
            )
        try:
            inputs = await jobs.io.run(partial(album_writes.snapshot, album.folders))
            prepared = await retag_mod.prepare_tagging_async(
                album.path,
                sc.mb_release_id,
                request.app.state.cfg,
                jobs,
                paths=album.folders,
                expected_release=release_fingerprint or None,
                artwork_included=False,
            )
            fingerprint = await jobs.io.run(
                partial(
                    retag_mod.prepare_apply,
                    album,
                    request.app.state.cfg,
                    # An album already known to be missing tracks has to be
                    # re-tagged in incomplete mode, or the tagger's file-count guard
                    # refuses it and re-tagging is impossible for exactly the albums
                    # a MusicBrainz correction is most likely to affect (#133).
                    #
                    # Keyed on the album's DERIVED state (#195), which is the honest
                    # form of what this always meant. It used to test
                    # `track_count_expected is not None` and call that "the persisted
                    # confirmation" — but `retag.tag_with_release` wrote that field on
                    # every tag, incomplete or not, so the test was true for every
                    # album Harmonist had ever tagged and distinguished nothing. The
                    # state does distinguish: a COMPLETE album still gets
                    # `incomplete=False` and the count guard still applies to it.
                    #
                    # `accept_short` is the residual half (#252): the state answers
                    # "were the files short of what MusicBrainz said when they were
                    # tagged", and the guard asks "are they short of what it says
                    # now". They diverge on exactly the album a MusicBrainz
                    # correction has grown, and no derived fact can settle that — so
                    # the refusal below turns into a question, and this carries the
                    # user's answer to it.
                    incomplete=accept_short
                    or album.state == AlbumState.INCOMPLETE
                    or bool(album.included_pregap_count),
                    expected_release=release_fingerprint or None,
                    prepared=prepared,
                )
            )
        except retag_mod.ConfirmationChanged:
            # The page showed an update judged against a release that is no
            # longer the stored one (#1060). Nothing was written; the page is
            # drawn again, as after a re-tag, so the update it shows now is the
            # one Apply would write.
            request.state.skip_rescan = True
            return await _flash_response_async(
                request,
                "Not re-tagged",
                "MusicBrainz's release changed since the page showed it, so nothing was written",
                level=Level.WARNING,
                tasks_changed=False,
                album=album,
                extra_triggers=await jobs.io.run(partial(_retagged_trigger, album)),
            )
        except mb_lookup.ReleaseGoneError:
            # Not a failure to report as one: MusicBrainz has deleted the release
            # this album names, so re-tagging from it is impossible now and will
            # stay impossible. "Re-tag failed: HTTP Error 404" reads as something
            # to retry; this says what is actually true and names the way out
            # (#194). The flash is the feed entry; `_LOG_ONLY` keeps the log
            # line out of it (#466).
            log.warning(
                "retag: MusicBrainz no longer has release %s", sc.mb_release_id, extra=_LOG_ONLY
            )
            return await _flash_response_async(
                request,
                "That release is gone from MusicBrainz",
                "use Wrong MusicBrainz match to pick the current one",
                level=Level.WARNING,
                tasks_changed=False,
                album=album,
            )
        except tagger_mod.TrackAssignmentRequired:
            # A stale/general Apply entry point must arrive at the same editor
            # as Review assignments. Nothing was written; don't trigger a scan.
            request.state.skip_rescan = True
            return Response(
                headers={"HX-Redirect": _album_location(request, album.id, edit_assignments=True)}
            )
        except tagger_mod.TagMismatchError as e:
            if not e.short:
                # More files than the release has tracks. Refused by the tagger
                # in *both* modes without an assignment review, so there is no decision to
                # offer — it stays an error, as it was.
                log.exception("retag failed", extra=_LOG_ONLY)
                return await _flash_response_async(
                    request,
                    "Re-tag failed",
                    str(e),
                    level=Level.ERROR,
                    tasks_changed=False,
                    album=album,
                )
            # Not a failure to report as one (#252). Nothing was written and the
            # guard did its job; what the user needs is the two counts and the
            # one control that resolves them, which rides back out of band.
            log.info("retag: %s", e)
            mismatch = e
            oob = await jobs.local_io.run(
                partial(
                    _retag_short_oob,
                    request,
                    album,
                    files=mismatch.files,
                    tracks=mismatch.tracks,
                    overwrite_art=overwrite_art,
                    include_artwork=artwork_included,
                    art_plan=art_plan,
                    artwork_scope=artwork_scope,
                    use=use,
                )
            )
            return await _flash_response_async(
                request,
                "MusicBrainz lists more tracks than you have",
                f"{mismatch.tracks} there, {mismatch.files} here — re-tag as incomplete to take its tags anyway",
                level=Level.WARNING,
                tasks_changed=False,
                album=album,
                oob=oob,
            )
        except Exception as e:
            log.exception("retag failed", extra=_LOG_ONLY)
            return await _flash_response_async(
                request,
                "Re-tag failed",
                str(e),
                level=Level.ERROR,
                tasks_changed=False,
                album=album,
            )
        app = request.app
        tagger = app.state.tagger
        mbid = sc.mb_release_id

        async def write() -> _AlbumOutcome:
            prepared = await retag_mod.prepare_tagging_async(
                album.path,
                mbid,
                app.state.cfg,
                jobs,
                paths=album.folders,
                expected_release=fingerprint,
                artwork_included=artwork_included,
                read_unreviewed_artwork=not release_fingerprint,
            )
            await retag_mod.validate_prepared_async(prepared, jobs.store)
            return await jobs.write_io.run(partial(write_files, prepared))

        def write_files(prepared: retag_mod.PreparedTagging) -> _AlbumOutcome:
            if album_writes.snapshot(album.folders) != inputs:
                raise retag_mod.ConfirmationChanged(
                    "The album's files changed before Apply started"
                )
            outcome = retag_mod.tag_with_release(
                album.path,
                mbid,
                app.state.cfg,
                tagger,
                incomplete=accept_short
                or album.state == AlbumState.INCOMPLETE
                or bool(album.included_pregap_count),
                overwrite_art=overwrite_art,
                paths=album.folders,
                expected_artwork=art_plan or None,
                artwork_included=artwork_included,
                scope=artwork.Scope.ALL if artwork_scope == "all" else artwork.Scope.ADDITIONS,
                choices=artwork.parse_choices(use),
                expected_release=fingerprint,
                read_unreviewed_artwork=not release_fingerprint,
                prepared=prepared,
            )
            return _AlbumOutcome("Re-tagged", _retag_details(outcome, accept_short))

        return await _accept_album_write_async(request, album, "Applying updates", write)

    @app.post("/artwork/restore/{album_id}", response_class=HTMLResponse)
    async def restore_artwork(
        request: Request, album_id: AlbumRouteId, event_id: int = Form(...)
    ) -> Response:
        """Put back the artwork one tagging replaced (#131).

        `event_id` names the history row the change is shown under, not the
        images — so the button undoes exactly the change the user just read,
        and the plan is rebuilt server-side from the stored records rather than
        trusted from the form. A client cannot ask for arbitrary files or
        digests; it can only name a row of this album's own history.
        """
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(lambda: _find_album(request, album_id))
        try:
            history = await jobs.store.album_history(album.id, also=album.shared_history_ids)
        except activity_store.StoreUnavailableError:
            return await jobs.io.run(
                lambda: _flash_response(
                    "Couldn't undo",
                    "this album's history can't be read right now",
                    level=Level.ERROR,
                    tasks_changed=False,
                    album=album,
                )
            )
        plan = _artwork_plan(history, event_id)
        if not plan:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, "no artwork change to undo on that history entry"
            )

        def write() -> _AlbumOutcome:
            try:
                outcome = tagger_mod.restore_artwork(album.path, plan, paths=album.folders)
            except tagger_mod.ArtworkUnavailableError as error:
                log.warning("artwork undo unavailable: %s", error, extra=_LOG_ONLY)
                return _AlbumOutcome("Couldn't undo", str(error), Level.ERROR)
            left = (
                f"left alone, changed since: {', '.join(outcome.stale)}" if outcome.stale else None
            )
            if not outcome.changed:
                return _AlbumOutcome(
                    "Nothing undone" if outcome.stale else "Nothing to undo",
                    left or "the artwork already matches",
                    Level.WARNING if outcome.stale else Level.INFO,
                )

            def files(n: int) -> str:
                return f"{n} file{'s' if n != 1 else ''}"

            done = [
                *([f"{files(outcome.restored)} put back"] if outcome.restored else []),
                *([f"{files(outcome.removed)} taken back off"] if outcome.removed else []),
                *([left] if left else []),
            ]
            return _AlbumOutcome(
                "Artwork restored", "; ".join(done), Level.WARNING if outcome.stale else Level.INFO
            )

        return await _accept_album_write_async(
            request, album, "Undoing artwork", lambda: jobs.write_io.run(write)
        )

    @app.post("/tags/restore/{album_id}", response_class=HTMLResponse)
    async def restore_tags(
        request: Request, album_id: AlbumRouteId, event_id: int = Form(...)
    ) -> Response:
        """Put back the tags one tagging changed (#157).

        `event_id` names the history row the change is shown under, not the
        fields — so the button undoes exactly the tagging the user just read,
        and the plan is rebuilt server-side from the stored records rather than
        trusted from the form. A client cannot name a file, a field or a value;
        only a row of this album's own history. Same contract as the artwork
        restore beside it.
        """
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(lambda: _find_album(request, album_id))
        try:
            history = await jobs.store.album_history(album.id, also=album.shared_history_ids)
        except activity_store.StoreUnavailableError:
            return await jobs.io.run(
                lambda: _flash_response(
                    "Couldn't undo",
                    "this album's history can't be read right now",
                    level=Level.ERROR,
                    tasks_changed=False,
                    album=album,
                )
            )
        plan = _revert_plan(history, event_id)
        if not plan:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, "no tag change to undo on that history entry"
            )

        def write() -> _AlbumOutcome:
            try:
                outcome = tagger_mod.revert_tags(album.path, plan, paths=album.folders)
            except tagger_mod.RevertUnavailableError as error:
                log.warning("tag undo unavailable: %s", error, extra=_LOG_ONLY)
                return _AlbumOutcome("Couldn't undo", str(error), Level.ERROR)
            if not outcome.changed:
                return _AlbumOutcome(
                    "Nothing to undo",
                    "these tags have changed since that tagging"
                    if outcome.stale
                    else "these tags are already back",
                    record=False,
                )
            unlinked = _unlink_after_revert(album, outcome)
            return _AlbumOutcome("Tags put back", _revert_detail(outcome, unlinked=unlinked))

        return await _accept_album_write_async(
            request, album, "Undoing tags", lambda: jobs.write_io.run(write)
        )

    @app.post("/library/{album_id}/redownload", response_class=HTMLResponse)
    @_album_mutation
    def redownload(request: Request, album_id: AlbumRouteId) -> Response:
        """Archive the album's files off disk and let the next sync fetch it again
        (#132) — a format upgrade, or a release the artist has since added to.

        Four things have to be undone for a sync to re-fetch a purchase it has
        already got, and the order matters:

        1. **Archive and delete the directories** (`archive.archive_and_remove`,
           which verifies the zip before removing anything). This is what clears
           `library_index`, the `bandcamp_item_id.txt` marker and the on-disk
           `store_url` — the three things `sync_item` short-circuits on.
        2. **Un-ignore the purchase**, including bandcampsync's auto-managed
           region. Done here rather than during the sync because bandcampsync
           snapshots the file at startup and discards concurrent edits.
        3. **Approve the download**, which is the existing flag that gets an item
           past both link-only mode and the per-sync cap.
        4. **Clear the collection checkpoint**, or an incremental sync starts past
           an old purchase and never re-pages it.

        Then start the sync. A sync already in flight is refused outright: step 2
        would be thrown away by the run that is already going.
        """
        cfg: config_mod.Config = request.app.state.cfg
        album = _find_album(request, album_id)
        sc = album.sidecar
        item_id = sc.bandcamp.item_id if sc and sc.bandcamp else None
        if item_id is None:
            # No purchase id, no re-download: an album linked only by
            # `candidate_item_ids` has several purchases it could be and we would
            # be guessing which to fetch (review-gate item 2).
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "This album isn't linked to a single Bandcamp purchase, so there's "
                "nothing to re-download.",
            )
        runner: SyncRunner = request.app.state.sync_runner
        if runner.is_running:
            return _flash_response(
                "Can't re-download now",
                "a sync is already running — wait for it to finish and try again",
                level=Level.WARNING,
                tasks_changed=False,
                status_code=409,
                album=album,
            )

        # Captured BEFORE the mutation, unlike everywhere else (event-recording
        # rule 2), because the mutation *destroys* the sidecar this id would be
        # re-read from. It is the right id regardless: a re-downloadable album is
        # matched, so `Album.id` is its `mb_release_id`, which the replacement
        # will be tagged with in turn — so the archive, the delete and the
        # re-tagging all land on one album history.
        aid = album.id
        label = f"{album.artist} — {album.title}".strip(" —")
        # One scope, so the audit rows beneath the archive attach to the activity
        # entry as its "what changed" (#97).
        with activity_store.action():
            try:
                result = archive.archive_and_remove(
                    album.folders,
                    music_root=cfg.paths.music_dir,
                    label=label,
                    album_id=aid,
                )
            except archive.ArchiveError as e:
                # Nothing was deleted (or, in the one partial-removal case, the
                # message says so) and no ignore was touched — the album is where
                # it was and the user can try again.
                return _flash_response(
                    "Couldn't archive this album",
                    str(e),
                    level=Level.ERROR,
                    tasks_changed=False,
                    status_code=500,
                    album=album,
                )
            # Drop it from the in-memory index NOW rather than waiting for the
            # rescan: `sync_items` seeds bandcampsync's ignore set from
            # `library_index.item_ids()`, and the sync starts below.
            for d in album.folders:
                library_index.remove(d)
            unignore = _remove_ignore_anywhere(cfg.ignores_file, item_id)
            try:
                pending_downloads.approve(item_id)
            except activity_store.StoreUnavailableError:
                # The files are archived already, so refusing now would leave
                # nothing to bring them back; the sync started below takes the
                # purchase up in seconds, so only a restart in them forgets it.
                log.error("re-download of purchase %s: chosen only until a restart", item_id)
                pending_downloads.approve(item_id, durable=False)
            _clear_bandcampsync_checkpoint(
                cfg.paths.music_dir, reason=f"re-download of purchase {item_id}"
            )
            redownloads.add(
                redownloads.PendingRedownload(
                    item_id=item_id,
                    album_id=aid,
                    artist=album.artist,
                    title=album.title,
                    url=sc.store_url or "" if sc else "",
                    archive_name=result.path.name,
                    requested_at=datetime.now(UTC),
                ),
                # Carried through the round trip so the replacement is tagged as
                # THIS release rather than re-resolved from the store URL (#132).
                # Re-downloading says the files are wrong, not the match.
                match=(
                    redownloads.CarriedMatch(
                        mb_release_id=sc.mb_release_id,
                        # Re-downloading an INCOMPLETE album is the issue's own
                        # case: the artist added tracks. It may well come back
                        # just as short (they haven't, or Bandcamp hasn't caught
                        # up), and that is the state it was already in — so it
                        # stays taggable rather than being demoted to the inbox.
                        incomplete=album.state == AlbumState.INCOMPLETE
                        or bool(album.included_pregap_count),
                        added_at=sc.added_at,
                    )
                    if sc and sc.mb_release_id
                    else None
                ),
            )
            # The album has left every state — it isn't on disk any more. The
            # next scan's reset_from would correct this anyway; doing it here
            # keeps the Library count honest in the same render (#11).
            live_counts.move(album.state, None)
            activity.record(
                f"Archived to {result.path.name} ({result.file_count} files) — "
                "re-downloading from Bandcamp",
                album_id=aid,
                album_label=label,
            )
        if unignore == "failed":
            # The album is already gone, so this is not fatal — but bandcampsync
            # will skip the purchase and the replacement never arrives. Say so
            # where the user will see it rather than only in the log. ("absent"
            # is not this: an adopted album was never in the ignores file, and
            # nothing was blocking the download in the first place.)
            activity.warning(
                f"Couldn't take Bandcamp purchase {item_id} out of your ignores file, so "
                "the sync may skip it. Restore it from Settings → Ignored, or unzip the "
                "archive to put the album back.",
                album_id=aid,
                album_label=label,
            )

        def start_replacement() -> None:
            try:
                runner.start()
            except AlreadyRunningError as error:
                # The purchase stays approved for the next sync if an
                # overlapping sync missed it or the runner is stopping.
                log.info("deferring re-download of %s to the next sync: %s", label, error)

        # Both downloaders defer busy destinations. The archive still owns
        # the old folders through the response's Activity entry and publication.
        album_writes.after_release(start_replacement)
        return _flash_response(
            "Re-downloading",
            f"old files archived to {result.path.name} in your music folder",
            album=album,
        )

    @app.post("/forget/{album_id}", response_class=HTMLResponse)
    @_album_mutation
    def forget(request: Request, album_id: AlbumRouteId) -> Response:
        """Delete the sidecar — album reverts to NEW. Files are not touched.

        Adds the album's path to the in-memory forgotten_paths set so the
        auto-reconciliation runner won't immediately undo this. The user's
        Forget intent is respected until they explicitly Reconcile, or
        until the server restarts.
        """
        album = _find_album(request, album_id)
        sc_path = sidecar_mod.sidecar_path(album.path)
        if sc_path.exists():
            sc_path.unlink()
        request.app.state.forgotten_paths.add(album.path)
        return _flash_response("Forgotten", "reverted to NEW", album=album)

    @app.get("/healthz")
    async def healthz(request: Request) -> Response:
        state = request.app.state
        cfg: config_mod.Config = state.cfg
        music = cfg.paths.music_dir
        jobs: background.Jobs = state.scan_runner.jobs
        loop = asyncio.get_running_loop()

        def probe() -> tuple[bool, bool]:
            sample = (music.exists(), _is_writable(music))
            # Even if every probe misses the HTTP deadline, the next check
            # should see the most recent measurement that did finish.
            loop.call_soon_threadsafe(setattr, state, "music_probe", (music, *sample, monotonic()))
            return sample

        headers = {}
        # Docker checks process liveness. Keep the legacy mount diagnostics
        # fresh when possible, without tying liveness to a stalled NAS.
        exists: bool | None
        writable: bool | None
        try:
            async with asyncio.timeout(0.25):
                exists, writable = await jobs.probe_io.run(probe)
        except TimeoutError:
            last = getattr(state, "music_probe", None)
            if last is not None and last[0] == music:
                _, exists, writable, measured = last
                headers["X-Harmonist-Music-Probe"] = "cached"
                headers["X-Harmonist-Music-Probe-Age"] = str(int(monotonic() - measured))
            else:
                # An embedder running without lifespan has no startup sample.
                exists = writable = None
                headers["X-Harmonist-Music-Probe"] = "unknown"
        return JSONResponse(
            {
                "status": "ok",
                "music_dir": str(music),
                "music_dir_exists": exists,
                "music_dir_writable": writable,
                "config_dir": str(cfg.paths.config_dir),
                "sync_state": state.sync_runner.status()["state"],
            },
            headers=headers,
        )

    @app.get("/debug/memory")
    @partial(_file_response, local=True)
    def debug_memory(request: Request) -> Response:
        """Process and container memory, album and artist counts, cache sizes, GC generation
        counts and, with HARMONIST_TRACEMALLOC=1, the top allocation sites."""
        import gc
        import tracemalloc

        scan_runner = request.app.state.scan_runner
        rss, peak_rss, swap = _process_memory_bytes()
        albums = scan_runner.albums()
        inventory = scan_runner.nfo_inventory()
        payload: dict[str, Any] = {
            "rss_mb": round(rss / 1e6, 1) if rss is not None else None,
            "peak_rss_mb": round(peak_rss / 1e6, 1) if peak_rss is not None else None,
            "swap_mb": round(swap / 1e6, 1) if swap is not None else None,
            "container": cgroup.memory(),
            "albums_in_snapshot": len(albums),
            "scan_cache_entries": scan_runner.cache_size(),
            "artists_in_snapshot": artists.library_count(albums, inventory),
            "nfo_profiles": len(inventory.profiles),
            "nfos_with_biography": sum(p.biography_digest is not None for p in inventory.profiles),
            "nfo_cache_entries": artist_nfo.cache_size(),
            "gc_counts": gc.get_count(),
            "tracemalloc": None,
        }
        if tracemalloc.is_tracing():
            current, peak = tracemalloc.get_traced_memory()
            top = tracemalloc.take_snapshot().statistics("lineno")[:15]
            payload["tracemalloc"] = {
                "current_mb": round(current / 1e6, 1),
                "peak_mb": round(peak / 1e6, 1),
                "top": [
                    {
                        "source": str(stat.traceback),
                        "size_mb": round(stat.size / 1e6, 2),
                        "blocks": stat.count,
                    }
                    for stat in top
                ],
            }
        else:
            payload["tracemalloc_hint"] = (
                "set HARMONIST_TRACEMALLOC=1 and restart for top allocations"
            )
        return JSONResponse(payload)

    @app.post(
        "/album/{album_id}/artwork/watch",
        response_class=HTMLResponse,
        dependencies=[Depends(_image_provenance)],
    )
    async def album_artwork_watch(
        request: Request,
        album_id: AlbumRouteId,
        release: str = Form(...),
        watch: bool = Form(False),
    ) -> Response:
        request.state.skip_rescan = True
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        archive: caa_async.Archive = request.app.state.cover_archive
        album = await _refreshed_from_disk_async(
            request, await jobs.io.run(lambda: _find_album(request, album_id))
        )
        if _release_of(album) != release:
            raise HTTPException(
                409, "The release changed; reload before changing its artwork watch."
            )
        changed = False
        error = None
        try:
            current = artwork_watch.active(album.sidecar)
            if watch and current is None:
                # The group is source evidence, not guessed from the album name.
                # A cached payload suffices; a cold cache costs one MB request.
                known = await jobs.read(partial(mb_cache.stored_release_async, release, jobs.store))
                if known is None:
                    known = await jobs.read(
                        partial(mb_cache.fetch_release_async, release, jobs.store)
                    )
                if known.get("id") != release:
                    raise HTTPException(409, "The release was merged; refresh the match first.")
                group = (known.get("release-group") or {}).get("id")
                if not isinstance(group, str):
                    raise HTTPException(
                        409, "The release group is unavailable; refresh the match first."
                    )
                await artwork_watch.check_async(release, archive, fresh=True)
                assert album.sidecar is not None
                decision = ArtworkWatch(release)
                await artwork_watch.prepare_async(
                    [replace(album, sidecar=replace(album.sidecar, artwork_watch=decision))],
                    archive,
                )
                changed = await _save_artwork_decision(
                    request, album, lambda fresh, reads: artwork_watch.save(fresh, decision)
                )
            elif not watch and current is not None:
                changed = await _save_artwork_decision(
                    request, album, lambda fresh, reads: artwork_watch.save(fresh, None)
                )
        except (cover_art.CoverArtError, mb_lookup.MBError) as exc:
            log.exception("could not start artwork watch for %s", release, extra=_LOG_ONLY)
            error = f"Couldn't start the artwork watch: {exc}"

            def report() -> None:
                aid, label = _live_album_ref(album)
                activity.warning(error, album_id=aid, album_label=label)

            await jobs.io.run(report)
        # The checkbox is the report: the sidecar write is audited, and nothing
        # goes to the Activity feed (#911). A failure to start still does, above.
        fresh_album = await _refreshed_from_disk_async(
            request, await jobs.io.run(lambda: _find_album(request, album_id))
        )
        reads = await _artwork_reads(request, _release_of(fresh_album))
        caa = caa_cache.stored(release, reads=reads)
        response = await jobs.io.run(
            lambda: _templates(request).TemplateResponse(
                request,
                "partials/_artwork.html",
                _ctx(
                    request,
                    album=fresh_album,
                    artwork_watch_error=error,
                    artwork=_artwork_view(
                        fresh_album,
                        caa,
                        album_artwork_mod.archive_image(release, reads=reads),
                        folder_cover=_folder_cover_policy(request),
                        reads=reads,
                    ),
                    caa_check_due=False,
                    caa_checked_at=caa.fetched_at if caa else None,
                ),
            )
        )
        if changed:
            response.headers["HX-Trigger"] = "tasks-changed"
        return response

    @app.post(
        "/album/{album_id}/artwork/suggestion/{image_id}",
        response_class=HTMLResponse,
        dependencies=[Depends(_image_provenance)],
    )
    async def artwork_suggestion(
        request: Request,
        album_id: AlbumRouteId,
        image_id: str,
        rejected: bool = Form(False),
        use: str = Form(""),
    ) -> Response:
        request.state.skip_rescan = True
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await _refreshed_from_disk_async(
            request, await jobs.io.run(lambda: _find_album(request, album_id))
        )
        mbid = _release_of(album)
        reads = await _artwork_reads(request, mbid)
        if mbid is None or _listed_candidate(mbid, image_id, reads=reads) is None:
            raise HTTPException(404, "No such artwork candidate")
        assert album.sidecar is not None
        ids = (
            tuple(dict.fromkeys((*album.sidecar.artwork_rejected, image_id)))
            if rejected
            else tuple(i for i in album.sidecar.artwork_rejected if i != image_id)
        )
        try:
            await artwork_watch.prepare_async(
                [replace(album, sidecar=replace(album.sidecar, artwork_rejected=ids))],
                request.app.state.cover_archive,
            )
        except cover_art.CoverArtError as error:
            await jobs.io.run(
                partial(
                    log.error,
                    "could not prepare the next artwork alternative for %s",
                    mbid,
                    exc_info=error,
                )
            )

        def save(current: Album, current_reads: caa_cache.Reads) -> bool:
            if _listed_candidate(mbid, image_id, reads=current_reads) is None:
                raise HTTPException(
                    409, "The artwork listing changed; reload before changing its choices."
                )
            return artwork_watch.reject(current, image_id, rejected)

        await _save_artwork_decision(request, album, save)
        fresh = await _refreshed_from_disk_async(
            request, await jobs.io.run(lambda: _find_album(request, album_id))
        )
        reads = await _artwork_reads(request, _release_of(fresh))
        # A rejected suggestion disappears from the preview, while other row
        # choices survive. Explicitly pressing Use afterwards still overrides it.
        choices = {
            k: v for k, v in artwork.parse_choices(use).items() if not rejected or v != image_id
        }
        caa = caa_cache.stored(mbid, reads=reads)
        response = await jobs.io.run(
            lambda: _templates(request).TemplateResponse(
                request,
                "partials/_artwork.html",
                _ctx(
                    request,
                    album=fresh,
                    artwork=_artwork_view(
                        fresh,
                        caa,
                        album_artwork_mod.archive_image(mbid, reads=reads),
                        choices=choices,
                        folder_cover=_folder_cover_policy(request),
                        reads=reads,
                    ),
                    artwork_candidate=image_id,
                    caa_check_due=False,
                    caa_checked_at=caa.fetched_at if caa else None,
                ),
            )
        )
        response.headers["HX-Trigger"] = "tasks-changed"
        return response

    @app.get(
        "/album/{album_id}/artwork",
        response_class=HTMLResponse,
        dependencies=[Depends(_image_provenance)],
    )
    async def album_artwork(
        request: Request,
        album_id: AlbumRouteId,
        check: bool = False,
        reread: bool = False,
        use: str = "",
        row: str = "",
        pick: str = "",
        drop: str = "",
        selected: int = 0,
        candidate: str = "",
        front_only: Annotated[list[str], Query()] = [],  # noqa: B006 — FastAPI copies it
        more: Literal["", "step", "ahead"] = "",
        browsed: bool = False,
    ) -> Response:
        """The Artwork section (#155), fetched after the page paints.

        Lazy for the reason Tags and Tracks are — it opens every file in the
        album — but unlike them it is not gated on a MusicBrainz release, and
        renders for an album in any state.

        Three ways in, and only two of them can leave the machine:

        * **no parameter** — render from what is stored, network untouched.
          Whatever the archive last said is shown with its age, however old.
        * **`?check=1`** — ask the archive *if the stored answer is stale*, the
          way the MusicBrainz comparison asks (#436). This is what the section
          itself triggers, out of band, once it has rendered: a check took
          sixteen seconds over a remote link, so it must never be on the path
          that paints the panel.
        * **`?reread=1`** — ask regardless. The control beside the "CAA checked"
          row (#419), whose whole meaning is "look again", spelled the same way
          the MusicBrainz re-read control spells it.

        Both asking forms go through `caa_cache`, so a forced check still
        refreshes the stored row and still sends the stored etag.

        `?use=` previews the choices made row by row (#472, #659) — the
        archive's image on a row however it measures, or a row kept as it is
        over the size rule's suggestion. It WRITES NOTHING: choosing is a
        render, and the Apply button in that state carries the choices back
        with the fingerprint of the plan this response showed.

        The picker's form sends the rest: `row`, the checked row's carriers;
        `pick`, the image pressed for it; and `drop`, the carriers of a row
        whose incoming image was removed. The next set of choices is composed
        HERE, from those, rather than spelled out by each button — one place
        decides what a press means, and the page stays a form of plain values.
        `selected` is which row the picker was on, for a response that has no
        `row` to find it by (the out-of-band archive check).

        `candidate` is the image the picker is showing: the archive's, by id
        (#659), or one of the album's own, by digest (#1012). A press of Use
        (`pick=1`) chooses it for the row — fetching an archive image's
        original first, because a choice is previewed as the plan it makes and
        a plan is made of the image's exact bytes. `pick=archive` still names the
        release's own front. `front_only` is the picker's checkbox, posted as a
        hidden `0` ahead of a checkbox `1` so its last value is the answer, and
        absent on a render nobody's form asked for.

        `more` lists another release in the album's group (#659): `step` when
        the user pressed › on the picker's last image, which then shows the
        first of the new images; `ahead` when they have only arrived at the
        last image, so the next release is listed before they ask for it.
        `browsed` is whether this page has browsed the group already — see
        `_list_another_release` for what that spares. A release listed with a
        front since the stored answer said there is none makes that answer out
        of date (#974): a step asks again, as `reread` does, and any other
        render sends the check (`caa_listings.front_listed_since_answer`).
        """
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await _refreshed_from_disk_async(
            request, await jobs.io.run(lambda: _find_album(request, album_id))
        )
        mbid = _release_of(album)
        reads = await _artwork_reads(request, mbid)
        showing_fronts = front_only[-1] == "1" if front_only else None
        another: str | None = None
        if more and mbid is not None:
            try:
                another = await _list_another_release(
                    mbid, request.app.state.cover_archive, browsed=browsed
                )
                browsed = True
            except (mb_lookup.MBError, cover_art.CoverArtError) as e:
                # An archive failure comes after a browse that worked: only a
                # MusicBrainz one leaves the group still to browse.
                browsed = browsed or isinstance(e, cover_art.CoverArtError)
                another = None
                if more == "step":
                    # Loud: somebody pressed › and is waiting for a picture.
                    # The flash is the feed entry; `_LOG_ONLY` keeps the log
                    # line out of it (#713).
                    log.warning(
                        "could not list another release of %s",
                        mbid,
                        exc_info=True,
                        extra=_LOG_ONLY,
                    )
                    return await jobs.io.run(
                        partial(
                            _flash_response,
                            "Couldn't look at the album's other releases",
                            str(e),
                            level=Level.ERROR,
                            tasks_changed=False,
                        )
                    )
                # Looking ahead is nobody's request; the step it was ahead of
                # will try again, and say so if it fails.
                log.warning(
                    "could not list another release of %s ahead of a step",
                    mbid,
                    exc_info=True,
                    extra=_LOG_ONLY,
                )
            if more == "step" and another is not None:
                reads = await _artwork_reads(request, mbid)
                theirs = caa_cache.stored_listing("release", another, reads=reads) or []
                # The first image the carousel will show, under Front only.
                shown = [c for c in theirs if c.front or showing_fronts is False] or theirs
                candidate = shown[0].image_id
            else:
                reads = await _artwork_reads(request, mbid)
        # After the step, since what it lists can make the stored answer out
        # of date (#974). A plain render only sends the later check.
        contradicted = mbid is not None and caa_listings.front_listed_since_answer(
            mbid, reads=reads
        )
        asking = check or reread or (contradicted and bool(more))
        if asking and mbid is not None:
            # An update the check turns up is recorded in Activity if it is
            # news, as the background check's are (#1024).
            async with artwork_updates.recording_async(mbid, [album], jobs):
                current_view = await jobs.io.run(
                    lambda: _artwork_view(
                        album, folder_cover=_folder_cover_policy(request), reads=reads
                    )
                )
                await _check_cover_art(
                    mbid,
                    current_view,
                    request.app.state.cover_archive,
                    max_age=caa_cache.FRESH if reread or contradicted else None,
                )
                if artwork_watch.active(album.sidecar):
                    try:
                        await artwork_watch.prepare_async([album], request.app.state.cover_archive)
                    except cover_art.CoverArtError as error:
                        await jobs.io.run(
                            partial(
                                log.error,
                                "could not prepare artwork alternatives for %s",
                                mbid,
                                exc_info=error,
                            )
                        )
                    await artwork_updates.observe_async(mbid, jobs)
            reads = await _artwork_reads(request, mbid)
        caa = caa_cache.stored(mbid, reads=reads) if mbid else None
        archive = await jobs.io.run(partial(album_artwork_mod.archive_image, mbid, reads=reads))
        if asking and mbid is not None and await _settle_own_front(album, mbid, jobs, caa, archive):
            album = await _refreshed_from_disk_async(
                request, await jobs.io.run(lambda: _find_album(request, album_id))
            )
        choices = artwork.parse_choices(use)
        # What a press of Use names: the image the picker shows, by archive id,
        # or — as the section spelled it before #659 — the release's own front.
        picked = "archive" if pick == "archive" else candidate if pick else ""
        # The album's own images are on disk already: the plan finds them there,
        # or leaves the choice out if the album no longer carries one.
        if picked and picked != "archive" and not artwork.names_own_image(picked):
            listed = _listed_candidate(mbid, picked, reads=reads)
            if listed is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "no such image for this album")
            try:
                # Fetched only if it is not here already — the release's own
                # front usually is, downloaded by the archive check.
                if (
                    await jobs.io.run(partial(caa_listings.in_hand, mbid, listed, reads=reads))
                    is None
                ):
                    await request.app.state.cover_archive.candidate_image(listed)
            except cover_art.CoverArtError as e:
                # Loud: somebody pressed this and is waiting for a picture.
                log.exception("could not fetch archive image %s", picked, extra=_LOG_ONLY)
                return await jobs.io.run(
                    partial(
                        _flash_response,
                        "Couldn't fetch that image from the Cover Art Archive",
                        str(e),
                        level=Level.ERROR,
                        tasks_changed=False,
                    )
                )
        # Composed through `parse_choices` like everything else a request
        # carries, so a carrier nobody's page drew is dropped the same way.
        if picked:
            choices |= artwork.parse_choices(",".join(f"{c}={picked}" for c in row.split()))
        if drop:
            choices |= artwork.parse_choices(",".join(f"{c}=keep" for c in drop.split()))
        view = await jobs.io.run(
            partial(
                _artwork_view,
                album,
                caa,
                archive,
                choices=choices,
                folder_cover=_folder_cover_policy(request),
                browsed=browsed,
                reads=reads,
            )
        )
        return await jobs.io.run(
            partial(
                _artwork_response,
                request,
                album,
                mbid,
                reads,
                caa,
                view,
                choices,
                row,
                selected,
                candidate,
                showing_fronts,
                browsed,
                more,
                asking,
            )
        )

    def _artwork_response(
        request: Request,
        album: Album,
        mbid: str | None,
        reads: caa_cache.Reads,
        caa: activity_store.CachedCoverArt | None,
        view: artwork.ArtworkView,
        choices: artwork.Choices,
        row: str,
        selected: int,
        candidate: str,
        showing_fronts: bool | None,
        browsed: bool,
        more: str,
        asking: bool,
    ) -> Response:
        ctx = _ctx(
            request,
            album=album,
            artwork=view,
            # The picker stays on the row it was on. Rows are re-derived from the
            # new plan and can merge or split (#479), so it is found again by
            # what it stands for rather than by position.
            artwork_selected=_selected_row(view, row.split(), selected),
            # …and on the image it was showing, with the front-only box as the
            # user left it.
            artwork_candidate=candidate,
            artwork_front_only=view.front_only if showing_fronts is None else showing_fronts,
            artwork_browsed=browsed,
            # Whether this response answers a look at another release, which
            # an empty picker sends itself (#946): never sent again from the
            # answer, even when MusicBrainz failed and the group is unbrowsed.
            artwork_looked=bool(more),
            # Asked for an image that is not here — the cache dropped it, or it
            # was never loaded. Said rather than quietly showing the ordinary
            # plan instead, which would be the unannounced fallback #472 forbids.
            artwork_choice_unavailable=any(
                c != artwork.Choice.KEEP and view.choices.get(k) != c for k, c in choices.items()
            ),
            # Whether this response should ask the browser to come back and put
            # the question to the archive (#436). Never on a response that has
            # just tried: a check that failed leaves the answer stale, and a
            # section that re-triggered on staleness alone would retry forever.
            caa_check_due=mbid is not None
            and not asking
            and _caa_check_due(mbid, view, reads=reads),
            # The Artwork header travels with the answer it describes.
            caa_checked_at=caa.fetched_at if caa else None,
        )
        return _templates(request).TemplateResponse(request, "partials/_artwork.html", ctx)

    async def _check_cover_art(
        mbid: str,
        current: artwork.ArtworkView,
        archive: caa_async.Archive,
        *,
        max_age: timedelta | None = None,
    ) -> None:
        """Ask the archive, and remember the answer — including "nothing".

        Failure is swallowed here on purpose, and it is the one place in this
        feature where that is right: this is something optional Harmonist wanted
        to learn about the user's artwork, the album page around it is
        unaffected, and the stored answer keeps whatever it said before rather
        than being overwritten with a failure. Loud in the log, per the
        unattended rule, and the panel's timestamp simply does not move — which
        is the honest signal that the check did not happen.

        That matters more now the check can happen without anyone pressing
        anything (#436): a page that opened a red banner because the Internet
        Archive was slow this morning would be reporting a failure the user did
        not ask for and cannot act on.
        """
        try:
            # The release group, from the STORED release payload — a local read
            # with no MusicBrainz request in it (#434). An album whose release
            # has never been fetched simply gets no fallback this time, which
            # costs nothing and fixes itself the moment the page fetches one.
            stored = await mb_cache.stored_release_async(mbid, archive.jobs.store)
            group = (stored.get("release-group") or {}).get("id") if stored else None
            await archive.front(
                mbid,
                release_group_mbid=group if isinstance(group, str) else None,
                keep_if_wider_than=_widest(current),
                max_age=max_age,
            )
            # …and every image the picker offers (#659): the release's listing
            # and its group's, on the same TTL and the same terms — a check that
            # fails part-way leaves what was stored before.
            await archive.listing("release", mbid, max_age=max_age)
            if isinstance(group, str):
                await archive.listing("release-group", group, max_age=max_age)
        except cover_art.CoverArtError as error:
            # `_LOG_ONLY`, because the docstring above is the design and the feed
            # is part of the UI (#464). At ERROR this was mirrored into the
            # Activity tab by `_ActivityLogHandler` — so the banner this function
            # is careful not to raise arrived there instead, once per album page
            # opened while the archive was down, naming an MBID and attributed
            # to no album. The stale "CAA checked" date is the signal, as below.
            #
            # WARNING, not ERROR: nothing was lost and nothing stopped working.
            # The stored answer is intact and the check will be re-asked.
            log.warning(
                "Cover Art Archive check failed for release %s: %s. The stored answer is unchanged",
                mbid,
                error,
                exc_info=error.exc_info,
                extra=_LOG_ONLY,
            )
        await artwork_updates.observe_async(mbid, archive.jobs)

    @app.post(
        "/album/{album_id}/artwork/update",
        response_class=HTMLResponse,
        dependencies=[Depends(_image_provenance)],
    )
    async def album_artwork_update(
        request: Request, album_id: AlbumRouteId, plan: str = Form(""), use: str = Form("")
    ) -> Response:
        """Apply the artwork the section shows: the plan its rows were read off
        (#418, #469).

        Artwork only — no tags are written, not even stale ones. A button about
        images that quietly re-tagged an album would defeat the separation this
        exists for: replacing artwork is the change a user is most likely to
        want to undo on its own, and History has offered a separate Undo for it
        since #131.

        `plan` is the fingerprint of what the page showed. The section is
        rebuilt from disk here, and nothing is written unless it still says the
        same thing — an image edited in another tab, or an archive candidate that
        arrived after the page was drawn, sends the section back to be looked at
        again rather than being written under a preview that described something
        else. No MusicBrainz request either way: the archive's image comes from
        the same local cache the page read.

        `use` is the choices the user made, row by row (#472, #659). The plan is
        rebuilt with those same choices, so the fingerprint compared here is the
        one the page showed — a choice that has since become impossible simply
        fails the comparison, and the section comes back to be looked at.

        A stale preview re-renders the section for review. A completed apply
        refreshes the page as well: its cover and History also changed.
        """
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await _refreshed_from_disk_async(
            request, await jobs.io.run(lambda: _find_album(request, album_id))
        )
        reads = await _artwork_reads(request, _release_of(album))
        return await _artwork_update_response(request, album_id, album, reads, plan, use)

    async def _artwork_update_response(
        request: Request, album_id: str, album: Album, reads: caa_cache.Reads, plan: str, use: str
    ) -> Response:
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        mbid = album.sidecar.mb_release_id if album.sidecar else None
        caa = caa_cache.stored(mbid, reads=reads) if mbid else None
        view = await jobs.io.run(
            lambda: _artwork_view(
                album,
                caa,
                album_artwork_mod.archive_image(mbid, reads=reads),
                choices=artwork.parse_choices(use),
                folder_cover=_folder_cover_policy(request),
                reads=reads,
            )
        )

        def section(fresh: Album, *, changed_since: bool = False) -> Response:
            # Re-read from disk: the files may just have changed, and the
            # section describes what they carry.
            return _templates(request).TemplateResponse(
                request,
                "partials/_artwork.html",
                _ctx(
                    request,
                    album=fresh,
                    artwork=_artwork_view(
                        fresh,
                        caa,
                        album_artwork_mod.archive_image(mbid, reads=reads),
                        folder_cover=_folder_cover_policy(request),
                        reads=reads,
                    ),
                    artwork_changed_since=changed_since,
                    # Stated rather than left undefined: writing artwork changes
                    # what the album carries, not what the archive holds, so this
                    # response has no reason to send anyone back to ask (#436).
                    caa_check_due=False,
                ),
            )

        if view.plan is None or plan != view.fingerprint:
            log.info("artwork for %s changed since the page was drawn; not applying", album.path)
            fresh = await _refreshed_from_disk_async(
                request, await jobs.io.run(lambda: _find_album(request, album_id))
            )
            return await jobs.io.run(lambda: section(fresh, changed_since=True))
        policy = _folder_cover_policy(request)

        async def write() -> _AlbumOutcome:
            fresh = await jobs.write_io.run(
                lambda: replace(
                    album,
                    cover_path=cover_art.cached_cover(album.path),
                    sidecar=sidecar_mod.read(album.path),
                )
            )
            current_mbid = fresh.sidecar.mb_release_id if fresh.sidecar else None
            if fresh.sidecar != album.sidecar:
                raise tagger_mod.ArtworkChangedError("The album changed while waiting")
            current_reads = await _artwork_reads(request, current_mbid)
            return await jobs.write_io.run(lambda: apply(fresh, current_mbid, current_reads))

        def apply(
            fresh: Album, current_mbid: str | None, current_reads: caa_cache.Reads
        ) -> _AlbumOutcome:
            current = _artwork_view(
                fresh,
                caa_cache.stored(current_mbid, reads=current_reads) if current_mbid else None,
                album_artwork_mod.archive_image(current_mbid, reads=current_reads),
                choices=artwork.parse_choices(use),
                folder_cover=policy,
                reads=current_reads,
            )
            if current.plan is None or current.fingerprint != plan:
                raise retag_mod.ConfirmationChanged("Artwork changed since the page showed it")
            outcome = album_artwork_mod.apply(
                fresh, current.plan, current.choices, reads=current_reads
            )
            notes = [
                f"{why}: {', '.join(names)}"
                for why, names in (
                    ("changed since", outcome.stale),
                    ("no copy could be kept", outcome.unkept),
                    ("could not be written", outcome.failed),
                )
                if names
            ]
            return _AlbumOutcome(
                "Artwork updated" if outcome.changed else "Artwork unchanged",
                "; ".join([f"{outcome.changed} files written", *notes]),
                Level.WARNING if notes else Level.INFO,
                record=False,
            )

        return await _accept_album_write_async(
            request, album, "Applying artwork", write, refusal_target="#artwork-apply-error"
        )

    # No `/album/{id}/artwork/load-archive`. It fetched the archive's one front
    # cover when it lost on size, so it could be looked at (#448); since #659
    # every image the archive lists is shown from its thumbnail and fetched
    # whole only when it is used, so there is nothing left to load.

    @app.get("/artwork/candidate/{album_id}/{image_id}")
    async def artwork_candidate(
        request: Request, album_id: AlbumRouteId, image_id: str
    ) -> Response:
        """A picker candidate's thumbnail (#659), by archive image id.

        Served from Harmonist rather than linked to, as the archive's cover
        always has been (#276): the page talks to one host, so opening an album
        cannot tell the Internet Archive which records this user owns. Only an
        image this album's own listings name — `_listed_candidate` — so the id
        can never steer the fetch anywhere else.

        Immutable: an archive image id names one image for good, and the picker
        shows several, so each is fetched once per browser.
        """
        if not image_id.isdigit():
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such image")
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        mbid = await jobs.io.run(lambda: _release_of(_find_album(request, album_id)))
        reads = await _artwork_reads(request, mbid)
        listed = _listed_candidate(mbid, image_id, reads=reads)
        if listed is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such image")
        # Validate the listing first. The archive upload identifies the image
        # without reading the bytes, even when the server's cache is empty.
        etag = f'W/"caa-thumb-{listed.image_id}"'
        if cached := _not_modified(request, etag, cache=_IMMUTABLE):
            return cached
        try:
            thumb = await request.app.state.cover_archive.candidate_thumbnail(listed)
        except cover_art.CoverArtError as e:
            # A broken thumbnail in the carousel is the visible signal; the log
            # has why. Not the feed: nobody pressed anything.
            log.warning(
                "could not fetch archive thumbnail %s", image_id, exc_info=True, extra=_LOG_ONLY
            )
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "thumbnail unavailable") from e
        return Response(
            content=thumb.data, media_type=thumb.mime, headers={"ETag": etag, **_IMMUTABLE}
        )

    @app.get("/artwork/candidate/{album_id}/{image_id}/original")
    async def artwork_candidate_original(
        request: Request, album_id: AlbumRouteId, image_id: str
    ) -> Response:
        """A picker candidate's original, for its full-size view (#659).

        Fetched when the view is opened — somebody asked to look at it — and
        kept, so a Use after looking costs nothing more, and the picker can
        tell from then on whether a row already has it. Only an image this
        album's listings name, as for the thumbnail.
        """
        if not image_id.isdigit():
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such image")
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        mbid = await jobs.io.run(lambda: _release_of(_find_album(request, album_id)))
        reads = await _artwork_reads(request, mbid)
        listed = _listed_candidate(mbid, image_id, reads=reads)
        if listed is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such image")
        etag = f'W/"caa-original-{listed.image_id}"'
        if cached := _not_modified(request, etag, cache=_IMMUTABLE):
            return cached
        try:
            original = await jobs.io.run(partial(caa_listings.in_hand, mbid, listed, reads=reads))
            if original is None:
                original = await request.app.state.cover_archive.candidate_image(listed)
        except cover_art.CoverArtError as e:
            # The viewer's broken image is the visible signal; the log has why.
            log.warning(
                "could not fetch archive image %s", image_id, exc_info=True, extra=_LOG_ONLY
            )
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "image unavailable") from e
        return Response(
            content=original.data, media_type=original.mime, headers={"ETag": etag, **_IMMUTABLE}
        )

    @app.get("/artwork/candidate/{album_id}/{image_id}/facts", response_class=HTMLResponse)
    async def artwork_candidate_facts(
        request: Request, album_id: AlbumRouteId, image_id: str
    ) -> Response:
        """A picker candidate's facts line (#659): the original's size, type and
        weight, measured off its first bytes rather than downloaded.

        Asked for by the carousel the first time it shows the image — a request
        per image someone looks at, never per image listed — and kept, so every
        render after has it without asking. Only an image this album's listings
        name, as for the thumbnail.

        Quiet when the archive can't be reached: the line stays empty, the log
        has why, and the next time the image is shown asks again.
        """
        if not image_id.isdigit():
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such image")
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        mbid = await jobs.io.run(lambda: _release_of(_find_album(request, album_id)))
        reads = await _artwork_reads(request, mbid)
        listed = _listed_candidate(mbid, image_id, reads=reads)
        if listed is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such image")
        known = album_artwork_mod.measurement(mbid, listed, reads=reads)
        if known is None:
            try:
                known = await request.app.state.cover_archive.measure(listed)
            except cover_art.CoverArtError:
                log.warning(
                    "could not measure archive image %s", image_id, exc_info=True, extra=_LOG_ONLY
                )
        # Not `_ctx`: the line needs none of the page's state, and this is
        # asked once per image shown.
        return await jobs.io.run(
            lambda: _templates(request).TemplateResponse(
                request,
                "partials/_candidate_facts.html",
                {
                    "facts": album_artwork_mod.facts(known) if known is not None else None,
                    "oversize": known is not None and artwork.over_limit(known.length),
                },
            )
        )

    @app.get("/artwork/image/{album_id}/{digest}")
    async def artwork_image(request: Request, album_id: AlbumRouteId, digest: str) -> Response:
        """One of the album's images, by content digest.

        Addressed by digest rather than by file because that is what the section
        is *about*: a row is one image however many tracks carry it, and a URL
        naming a track would make two rows sharing a cover look like two
        different pictures to the browser cache. It also keeps a user-supplied
        path out of a file read — the digest is checked against the hex it has to
        be, and only ever compared to images already found in this album.

        The folder cover is tried first: it is the one the incoming side of every
        row asks for, and it is a single read.
        """
        if not _DIGEST.fullmatch(digest):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such image")
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album, mbid = await _artwork_image_album(request, album_id)
        reads = await _artwork_reads(request, mbid)
        return await jobs.io.run(
            partial(_artwork_image_response, request, album, mbid, digest, reads)
        )

    async def _artwork_image_album(request: Request, album_id: str) -> tuple[Album, str | None]:
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(partial(_find_album, request, album_id))
        mbid = album.sidecar.mb_release_id if album.sidecar else None
        # A sibling or a chosen release under review is named only by the query.
        if request.query_params.get("replacement") or request.query_params.get("release"):
            try:
                candidate = await _assignment_candidate(request, album)
            except _ReplacementUnavailable as exc:
                raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
            mbid = candidate.mb_release_id if candidate else None
        elif not mbid and album.sidecar and album.sidecar.mb_match_candidate:
            selected = album.sidecar.mb_match_candidate.mb_release_id
            release = await mb_cache.stored_release_async(selected, jobs.store)
            mbid = release["id"] if release else selected
        return album, mbid

    def _artwork_image_response(
        request: Request, album: Album, mbid: str | None, digest: str, reads: caa_cache.Reads
    ) -> Response:
        def serve(data: bytes, media_type: str) -> Response:
            # Only revalidate once this album has supplied the requested digest.
            etag = f'"{digest}"'
            return _not_modified(request, etag, cache=_IMMUTABLE) or Response(
                content=data, media_type=media_type, headers={"ETag": etag, **_IMMUTABLE}
            )

        if album.cover_path is not None and album.cover_path.exists():
            data = album.cover_path.read_bytes()
            if images.digest(data) == digest:
                media = "image/png" if album.cover_path.suffix.lower() == ".png" else "image/jpeg"
                return serve(data, media)
        for path in album_files.for_paths(album.folders):
            art = formats.read_cover(path)
            if art is not None and images.digest(art[0]) == digest:
                return serve(*art)
        # …and the Cover Art Archive's candidate, which is not in the album at
        # all (#276). Served from Harmonist rather than linked to the archive:
        # the page talks to one host, so opening an album cannot tell the
        # Internet Archive which records this user owns.
        own = caa_cache.stored(mbid, release_only=True, reads=reads) if mbid else None
        cached = (
            cover_art.cached_front(mbid)
            if mbid
            and (not request.query_params.get("replacement") or (own is not None and own.has_art))
            else None
        )
        if cached is not None and images.digest(cached.data) == digest:
            return serve(cached.data, cached.mime)
        # A picker selection is cached by upload ID, separately from the default
        # front. Resolve only originals in this release's known listings (#742).
        for listed in caa_listings.listings(mbid, reads=reads):
            original = cover_art.cached_candidate_image(listed.listing.image_id)
            if original is not None and images.digest(original.data) == digest:
                return serve(original.data, original.mime)
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such image")

    @app.get("/cover/{album_id}")
    @_file_response
    def cover(request: Request, album_id: AlbumRouteId) -> Response:
        # File response preparation belongs to the application's bounded pool.
        album = _find_album(request, album_id)
        if album.cover_path and album.cover_path.exists():
            media_type = "image/png" if album.cover_path.suffix.lower() == ".png" else "image/jpeg"
            # Stat up front so the ETag exists before the response is sent: it
            # is what a revalidation is answered against.
            response = FileResponse(
                album.cover_path,
                media_type=media_type,
                stat_result=album.cover_path.stat(),
                headers=_REVALIDATE,
            )
            return _not_modified(request, response.headers["etag"]) or response
        # No folder cover — serve the art embedded in the tracks directly,
        # extracted on the fly (no need to write a cover.* to disk). The image
        # is its own validator: it has no file of its own to take a date from.
        embedded = _embedded_cover(album.path)
        if embedded is not None:
            data, media_type = embedded
            etag = f'"{images.digest(data)}"'
            return _not_modified(request, etag) or Response(
                content=data, media_type=media_type, headers={"ETag": etag, **_REVALIDATE}
            )
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no cover")

    @app.post("/reconcile/{album_id}", response_class=HTMLResponse)
    async def reconcile_album_route(request: Request, album_id: AlbumRouteId) -> Response:
        """Per-album reconcile trigger. Idempotent — safe to click even if
        the album has already been reconciled by the background runner.

        Also clears any prior Forget exemption: explicit user intent wins.
        """
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(partial(_find_album, request, album_id))
        request.app.state.forgotten_paths.discard(album.path)

        async def write() -> _AlbumOutcome:
            sc = await reconcile.reconcile_album_async(album.path, jobs)
            if sc is None:
                if await jobs.write_io.run(partial(sidecar_mod.has_sidecar, album.path)):
                    return _AlbumOutcome("Already reconciled")
                return _AlbumOutcome(
                    "No MBID atom", "no MusicBrainz Album Id in its tags", Level.WARNING
                )
            return _AlbumOutcome(
                "Reconciled", "Bandcamp source" if sc.store_url else "manual source"
            )

        return await _accept_album_write_async(request, album, "Reconciling", write)

    async def _assignment_candidate(
        request: Request, album: Album, *, load_replacement: bool = False, reread: bool = False
    ) -> MatchCandidate | None:
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        replacement = request.query_params.get("replacement", "")
        if replacement:
            original, separator, selected = replacement.partition(":")
            sc = await jobs.io.run(partial(sidecar_mod.read, album.path))
            if not separator or not selected or sc is None or sc.mb_release_id != original:
                raise _ReplacementUnavailable(
                    "The album's release changed. Close this review and choose again."
                )
            current = await mb_cache.stored_release_async(original, jobs.store)
            release = await mb_cache.stored_release_async(selected, jobs.store)
            if load_replacement and (release is None or reread):
                try:
                    release = await mb_cache.fetch_release_async(
                        selected, jobs.store, max_age=mb_cache.FRESH if reread else None
                    )
                except mb_lookup.MBError as exc:
                    raise _ReplacementUnavailable(f"Could not load the release: {exc}") from exc
            group = (current.get("release-group") or {}).get("id") if current else None
            # The candidates' own rule: a digital release for a download, a
            # physical one for a CD rip (#633), so any candidate offered is usable.
            if (
                not group
                or not release
                or release["id"] != selected
                or (release.get("release-group") or {}).get("id") != group
                or not contributions.media_fit(release, contributions.assess(album).rip)
            ):
                raise _ReplacementUnavailable(
                    "The release is no longer available for this review. Close it and check again.",
                )
            return MatchCandidate(
                mb_release_id=selected,
                confidence="no_match",
                file_count=album.track_count,
                track_count=mb_lookup.release_summary(release)["track_count"] or 0,
            )
        chosen = request.query_params.get("release", "")
        if chosen:
            # A release the user picked, reviewed without storing it (#933):
            # nothing is written until Confirm, so closing has nothing to undo.
            release = await mb_cache.stored_release_async(chosen, jobs.store)
            if load_replacement and (release is None or reread):
                try:
                    release = await mb_cache.fetch_release_async(
                        chosen, jobs.store, max_age=mb_cache.FRESH if reread else None
                    )
                except mb_lookup.MBError as exc:
                    raise _ReplacementUnavailable(f"Could not load the release: {exc}") from exc
            try:
                found_by = FoundBy(request.query_params.get("found_by", FoundBy.MBID))
            except ValueError:
                found_by = FoundBy.MBID
            return MatchCandidate(
                mb_release_id=chosen,
                confidence="no_match",
                file_count=album.track_count,
                track_count=(mb_lookup.release_summary(release)["track_count"] or 0)
                if release
                else 0,
                found_by=found_by,
            )
        if album.sidecar is None:
            return None
        if album.sidecar.mb_match_candidate is not None:
            return album.sidecar.mb_match_candidate
        if album.sidecar.mb_release_id:
            return MatchCandidate(
                mb_release_id=album.sidecar.mb_release_id,
                confidence="no_match",
                file_count=album.track_count,
                track_count=0,
            )
        return None

    def _review_fill(request: Request, album: Album, fill: Sequence[str]) -> dict[int, Album]:
        """The folders a review has added to `album`, by the disc each fills (#876).

        Posted as `disc:album_id`, and resolved against the library as it is
        now: an added album that has since been matched, or has gone, can't be
        taken into this release, so the review has to be looked at again.
        """
        pool = {
            a.id: a for a in disc_fill.eligible(album, _albums(request), exclude=set(album.folders))
        }
        added: dict[int, Album] = {}
        for value in fill:
            disc, _, album_id = value.partition(":")
            if not disc.isdecimal() or int(disc) in added or album_id not in pool:
                raise track_assignment.AssignmentChanged(
                    "A folder added to this review has changed. Review the assignments again."
                )
            added[int(disc)] = pool[album_id]
        if len({a.id for a in added.values()}) != len(added):
            raise track_assignment.AssignmentChanged("A folder can fill only one disc.")
        return added

    def _with_fill(album: Album, added: Mapping[int, Album]) -> Album:
        """`album` with the folders its review added (#876): what confirming it tags.

        Everything the review shows is drawn over these, its artwork above all
        (#881): a plan drawn over the suggested folder alone is a different
        plan from the one the tagging rebuilds, and never matches it.
        """
        return replace(
            album, paths=(*album.folders, *(f for a in added.values() for f in a.folders))
        )

    def _fill_changed(fill: Sequence[str], add: str, remove: str) -> list[str]:
        """The review's added folders after one add (`disc:album_id`) or remove (`disc`)."""
        changed = [v for v in fill if v.partition(":")[0] not in {remove, add.partition(":")[0]}]
        return [*changed, add] if add else changed

    def _folder_lengths(request: Request, album: Album) -> list[int | None]:
        """Each file's length, from what the scan already read where it can."""
        runner: ScanRunner = request.app.state.scan_runner
        lengths: list[int | None] = []
        for folder in sorted(album.folders):
            fields = runner.scanned_fields(folder)
            if fields is None:
                fields = [formats.read_scan_fields(f) for f in album_files.audio_files(folder)]
            lengths.extend(f.duration_ms for f in fields)
        return lengths

    def _fill_choices(
        request: Request,
        album: Album,
        panel: track_assignment.Panel,
        release: Release,
        added: Mapping[int, Album],
        *,
        albums: list[Album] | None = None,
    ) -> dict[int, list[disc_fill.Candidate]]:
        """For each disc with nothing on disk, the unmatched albums that could fill it."""
        exclude = set(album.folders).union(*(a.folders for a in added.values()))
        pool = disc_fill.eligible(
            album, _albums(request) if albums is None else albums, exclude=exclude
        )
        return {
            gap.disc: disc_fill.candidates(gap, pool, lambda a: _folder_lengths(request, a))
            for gap in disc_fill.gaps(panel, release)
        }

    def _auto_filled(
        request: Request,
        albums: list[Album],
        stored: Mapping[str, activity_store.CachedRelease],
    ) -> set[str]:
        """The albums a suggestion's review fills a missing disc with on its own.

        The Inbox leaves them out (#876): each is shown as a disc of the album
        it fills, and listing it again as an album to identify asks for the same
        decision twice. Derived on each render, from the same rule the review
        uses, so the two can't disagree; nothing about the join is stored.
        The status poll asks too, so it has to be cheap: only a suggestion with
        fewer files than its release loads the release (cached, never fetched),
        and only when some unmatched album is the size of one of its discs does
        anything get read from disk.
        """
        sizes = {
            a.track_count
            for a in albums
            if a.state in {AlbumState.NEW, AlbumState.NEEDS_MBID} and not a.has_tag_mbid
        }
        out: set[str] = set()
        for album in albums:
            candidate = album.sidecar.mb_match_candidate if album.sidecar else None
            if (
                album.state != AlbumState.NEEDS_MBID
                or candidate is None
                or album.track_count >= candidate.track_count
            ):
                continue  # nothing missing, so no disc to fill
            cached = stored.get(candidate.mb_release_id)
            if cached is None:
                continue  # the review can't fill anything without it either
            release = cached.payload
            discs = Counter(t.disc_num for t in tagsets_for(release, NO_CHOICES))
            if album.track_count >= sum(discs.values()) or not sizes.intersection(discs.values()):
                continue
            try:
                panel = track_assignment.panel(
                    album_files.for_paths(album.folders),
                    release,
                    confirmed=bool(
                        album.sidecar and album.sidecar.mb_release_id == candidate.mb_release_id
                    ),
                    included_pregaps=album.sidecar.included_pregaps if album.sidecar else (),
                )
            except (OSError, ValueError) as e:
                # The review reports this when opened; here it only means the
                # disc's folder stays listed as an album of its own.
                log.warning(
                    "could not check %s for a missing disc: %s", album.path, e, extra=_LOG_ONLY
                )
                continue
            filled = disc_fill.automatic(
                _fill_choices(request, album, panel, release, {}, albums=albums)
            )
            out.update(a.id for a in filled.values())
        return out

    async def _assignment_editor(
        request: Request,
        album_id: str,
        *,
        fill: Sequence[str] = (),
        fill_decided: bool = False,
        draft: track_assignment.Draft | None = None,
        review_draft: track_assignment.Draft | None = None,
        release_fingerprint: str = "",
        move: str = "",
        on_album_page: bool = False,
        cancel: bool = False,
        reread: bool = False,
        release_only: bool = False,
        album_tracks: bool = False,
    ) -> Response:
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(partial(_find_album, request, album_id))
        candidate = await _assignment_candidate(
            request, album, load_replacement=request.method == "GET", reread=reread
        )
        if candidate is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "no candidate to assign")
        panel = None
        error = None
        checked_at = None
        assignment_changes = None
        assignment_error = None
        added: dict[int, Album] = {}
        fill_choices: dict[int, list[disc_fill.Candidate]] = {}
        tagging = _tagging(request, album)
        # Opening the inbox may display many candidates. Only an explicit
        # refresh (or entering an uncached editor) may spend an MB request.
        release = await mb_cache.stored_release_async(candidate.mb_release_id, jobs.store)
        if release is not None or not cancel or reread:
            try:
                if draft:
                    release = await retag_mod.reviewed_release_async(
                        candidate.mb_release_id, release_fingerprint, jobs.store, tagging
                    )
                elif (reread and not request.query_params.get("replacement")) or release is None:
                    release = await mb_cache.fetch_release_async(
                        candidate.mb_release_id,
                        jobs.store,
                        max_age=mb_cache.FRESH if reread else None,
                    )
                current = retag_mod.release_fingerprint(release, candidate.mb_release_id, tagging)
                cached = await mb_cache.stored_release_snapshot_async(release["id"], jobs.store)
                checked_at = cached.fetched_at if cached else None
                if draft and current != release_fingerprint:
                    raise track_assignment.AssignmentChanged(
                        "MusicBrainz changed. Reset assignments to review the current release."
                    )
                added = await jobs.io.run(partial(_review_fill, request, album, fill))

                def build(added: Mapping[int, Album]) -> track_assignment.Panel:
                    assert release is not None
                    return track_assignment.panel(
                        album_files.for_paths(_with_fill(album, added).folders),
                        release,
                        draft,
                        # A merged release still reviews the confirmed album; its
                        # returned ID differs, but that cannot permit positional
                        # guesses for the old track identities.
                        confirmed=bool(
                            album.sidecar and album.sidecar.mb_release_id == candidate.mb_release_id
                        ),
                        included_pregaps=album.sidecar.included_pregaps if album.sidecar else (),
                        fill={d: album_files.for_paths(a.folders) for d, a in added.items()},
                    )

                panel = await jobs.io.run(partial(build, added))
                fill_choices = await jobs.io.run(
                    partial(_fill_choices, request, album, panel, release, added)
                )
                if not fill_decided and draft is None and not added:
                    # The one folder that fits a missing disc is filled in on
                    # first sight; the user can still take it out (#876).
                    added = disc_fill.automatic(fill_choices)
                    if added:
                        panel = await jobs.io.run(partial(build, added))
                        fill_choices = await jobs.io.run(
                            partial(_fill_choices, request, album, panel, release, added)
                        )
                release_fingerprint = current
                if move:
                    panel.move(move)
                if release_only:
                    panel.move("release-only")
            except mb_lookup.ReleaseGoneError:
                error = (
                    "This release is no longer on MusicBrainz. Cancel and choose another release."
                )
            except (retag_mod.ConfirmationChanged, ValueError, OSError, mb_lookup.MBError) as e:
                # A failed read is not an empty tracklist. Keep the failure
                # visible and offer a fresh editor, never an automatic write.
                log.warning("could not build track assignments: %s", e, extra=_LOG_ONLY)
                error = str(e)
                panel = None
        else:
            error = "Track comparison is not cached. Read MusicBrainz to load it."
        if panel is not None and release is not None:
            try:
                assignment_changes = (
                    await jobs.io.run(
                        partial(
                            tagger_mod.plan_album,
                            album.path,
                            release,
                            files=panel.files,
                            artwork=False,
                            assignment=panel.mapping(),
                            # The preview is of what the apply will write, so it plans
                            # under the same spelling settings the apply uses (#544).
                            tagging=tagging,
                        )
                    )
                ).changes
            except (ValueError, OSError, tagger_mod.TagMismatchError) as e:
                log.warning("could not preview assignment tags: %s", e, extra=_LOG_ONLY)
                assignment_error = str(e)
        reads = await _artwork_reads(request, _release_of(album))
        return await jobs.io.run(
            lambda: _templates(request).TemplateResponse(
                request,
                "partials/_assignment_editor.html",
                _ctx(
                    request,
                    album=album,
                    candidate=candidate,
                    panel=panel,
                    error=error,
                    release_fingerprint=release_fingerprint,
                    on_album_page=on_album_page,
                    album_tracks=album_tracks,
                    cancel=cancel,
                    checked_at=checked_at,
                    fragment=True,
                    assignment_changes=assignment_changes,
                    assignment_error=assignment_error,
                    review_draft=review_draft,
                    added=added,
                    fill_choices=fill_choices,
                    artwork=(
                        _artwork_view(
                            _with_fill(album, added),
                            folder_cover=_folder_cover_policy(request),
                            reads=reads,
                        )
                        if panel is not None and not album_tracks
                        else None
                    ),
                    field_label=tag_history.label_for,
                    display_tag=tag_history.display,
                ),
            )
        )

    @app.get("/review/{album_id}", response_class=HTMLResponse)
    async def review_dialog(
        request: Request,
        album_id: AlbumRouteId,
        on_album_page: bool = False,
        release: str = "",
        found_by: FoundBy = FoundBy.MBID,
    ) -> Response:
        """The Review dialog, in the page's modal mount (#933).

        Only the shell: the editor loads into it. It spends nothing except on a
        chosen release not yet read, which the review needs either way. It
        reviews the suggestion waiting on the album, a
        sibling from the release group check (`replacement`), or a `release`
        the user picked from a search or pasted. None of them is written until
        Confirm, so closing decides nothing."""
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(partial(_find_album, request, album_id))
        replacement = request.query_params.get("replacement", "")
        candidate = album.sidecar.mb_match_candidate if album.sidecar else None
        review = urlencode({"replacement": replacement}) if replacement else ""
        if release:
            mbid = _extract_mbid(release)
            if mbid is None:
                response = _flash_response(
                    "Could not parse",
                    "Paste a full MB release URL or the 36-char MBID",
                    level=Level.ERROR,
                    tasks_changed=False,
                    album=album,
                    record_activity=False,
                )
                response.headers["HX-Reswap"] = "none"
                return response
            # Read the release once, here, and carry the id MusicBrainz gave it:
            # after a merge that isn't the one asked for, and the store keeps
            # it under the one it has (#268), where every later step finds it.
            try:
                mbid = str((await mb_cache.fetch_release_async(mbid, jobs.store))["id"])
            except mb_lookup.MBError as e:
                response = _flash_response(
                    "MB lookup failed",
                    str(e),
                    level=Level.ERROR,
                    tasks_changed=False,
                    album=album,
                    record_activity=False,
                )
                response.headers["HX-Reswap"] = "none"
                return response
            review = urlencode({"release": mbid, "found_by": found_by.value})
            candidate = None
        elif not replacement and candidate is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "no suggestion to review")
        return await jobs.io.run(
            lambda: _templates(request).TemplateResponse(
                request,
                "partials/_review_dialog.html",
                _ctx(
                    request,
                    album=album,
                    candidate=None if replacement else candidate,
                    on_album_page=on_album_page,
                    review=review,
                ),
            )
        )

    @app.get("/assignments/{album_id}", response_class=HTMLResponse)
    async def assignment_editor(
        request: Request,
        album_id: AlbumRouteId,
        on_album_page: bool = False,
        cancel: bool = False,
        reread: bool = False,
        album_tracks: bool = False,
    ) -> Response:
        return await _assignment_editor(
            request,
            album_id,
            on_album_page=on_album_page,
            cancel=cancel,
            reread=reread,
            album_tracks=album_tracks,
        )

    @app.post("/assignments/{album_id}", response_class=HTMLResponse)
    async def move_assignment(
        request: Request,
        album_id: AlbumRouteId,
        disk_order: str = Form(...),
        mb_order: str = Form(...),
        disk_fingerprint: str = Form(...),
        release_fingerprint: str = Form(...),
        move: str = Form(""),
        assignment_action: Literal["edit", "review", "cancel", "reset"] | None = Form(None),
        review_disk_order: str = Form(""),
        review_mb_order: str = Form(""),
        review_disk_fingerprint: str = Form(""),
        on_album_page: bool = Form(False),
        album_tracks: bool = Form(False),
        included_pregaps: list[str] = Form([]),
        fill: list[str] = Form([]),
        fill_add: list[str] = Form([]),
        fill_remove: str = Form(""),
        view: bool = Form(False),
    ) -> Response:
        request.state.skip_rescan = True  # page-local draft; no library mutation
        # One picker per missing disc, and only the one just changed has a value.
        add = next((v for v in fill_add if v), "")
        if add or fill_remove:
            # Different files make a different review: pair them afresh, and
            # stay on whichever view the folder was chosen from.
            return await _assignment_editor(
                request,
                album_id,
                fill=_fill_changed(fill, add, fill_remove),
                fill_decided=True,
                cancel=view,
                on_album_page=on_album_page,
                album_tracks=album_tracks,
            )
        draft = track_assignment.Draft(
            disk_order, mb_order, disk_fingerprint, tuple(included_pregaps)
        )
        baseline = (
            track_assignment.Draft(review_disk_order, review_mb_order, review_disk_fingerprint)
            if review_disk_fingerprint
            else draft
        )
        # Cancel returns to the last accepted page-local pairing, not a fresh
        # automatic match. None of these controls persists a decision.
        editor_draft: track_assignment.Draft | None = draft
        if assignment_action == "reset":
            editor_draft = None
        elif assignment_action == "cancel":
            editor_draft = baseline
        return await _assignment_editor(
            request,
            album_id,
            fill=fill,
            fill_decided=True,
            draft=editor_draft,
            review_draft=None if assignment_action in {"review", "cancel"} else baseline,
            cancel=assignment_action in {"review", "cancel"},
            release_fingerprint=release_fingerprint,
            move=move,
            on_album_page=on_album_page,
            album_tracks=album_tracks,
        )

    @app.get(
        "/assignments/{album_id}/artwork",
        response_class=HTMLResponse,
        dependencies=[Depends(_image_provenance)],
    )
    async def assignment_artwork(
        request: Request,
        album_id: AlbumRouteId,
        release_fingerprint: str,
        reread: bool = False,
        fill: Annotated[list[str], Query()] = [],  # noqa: B006 — FastAPI copies it
    ) -> Response:
        """Load candidate artwork independently of the assignment/accept path.

        `fill` is the review's added folders, as its form posts them: the plan
        shown here is the one confirming checks, so it covers what is tagged."""
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        archive: caa_async.Archive = request.app.state.cover_archive
        album = await jobs.io.run(lambda: _find_album(request, album_id))
        candidate = await _assignment_candidate(request, album)
        if candidate is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "no candidate to review")
        view = None
        error = None
        answer = None
        archive_image = None
        added: dict[int, Album] = {}
        release_only = bool(request.query_params.get("replacement"))
        try:
            added = await jobs.io.run(partial(_review_fill, request, album, fill))
            release = await retag_mod.reviewed_release_async(
                candidate.mb_release_id, release_fingerprint, jobs.store, _tagging(request, album)
            )
            answer = await archive.front(
                release["id"],
                release_group_mbid=(release.get("release-group") or {}).get("id"),
                max_age=caa_cache.FRESH if reread else None,
                release_only=release_only,
            )
            if answer.image_url and (
                reread or await jobs.io.run(partial(cover_art.cached_image, release["id"])) is None
            ):
                await archive.fetch_image(release["id"], answer.image_url)
            reads = await jobs.read(
                lambda: caa_cache.read_async(
                    [release["id"], *([mbid] if (mbid := _release_of(album)) else [])],
                    jobs.store,
                    siblings=True,
                    measurements=True,
                )
            )
            archive_image = await jobs.io.run(
                partial(
                    album_artwork_mod.archive_image,
                    release["id"],
                    release_only=release_only,
                    reads=reads,
                )
            )
            view = await jobs.io.run(
                lambda: _artwork_view(
                    _with_fill(album, added),
                    answer,
                    archive_image,
                    chosen=artwork.Source.ARCHIVE,
                    folder_cover=_folder_cover_policy(request),
                    reads=reads,
                )
            )
        except (retag_mod.ConfirmationChanged, track_assignment.AssignmentChanged) as e:
            error = str(e)
        except cover_art.CoverArtError:
            log.exception("could not load assignment artwork", extra=_LOG_ONLY)
            error = "Artwork could not be loaded. You can still apply tags and keep your images."
        if view is None:
            # A failed remote check does not erase the local images already
            # shown in the review. The error remains visible beside them.
            reads = await _artwork_reads(request, _release_of(album))
            view = await jobs.io.run(
                lambda: _artwork_view(
                    _with_fill(album, added),
                    folder_cover=_folder_cover_policy(request),
                    reads=reads,
                )
            )
        return await jobs.io.run(
            lambda: _templates(request).TemplateResponse(
                request,
                "partials/_assignment_artwork.html",
                _ctx(
                    request,
                    album=album,
                    candidate=candidate,
                    release_fingerprint=release_fingerprint,
                    added=added,
                    artwork=view,
                    archive_image=archive_image,
                    caa=answer,
                    artwork_error=error,
                ),
            )
        )

    def _confirmation_error(
        request: Request,
        error: str,
    ) -> Response:
        """Keep the user's review and artwork choice in place on failure."""
        request.state.skip_rescan = True
        response = _templates(request).TemplateResponse(
            request,
            "partials/_assignment_error.html",
            _ctx(request, error=error),
        )
        # The clicked action targets its own review's error region, even when
        # sibling selection and confirmed-track review share an album page.
        response.headers["HX-Reswap"] = "innerHTML settle:0ms"
        return response

    @app.get("/confirm/{album_id}/preview", response_class=HTMLResponse)
    async def confirmation_preview(
        request: Request,
        album_id: AlbumRouteId,
        incomplete: bool = False,
        on_album_page: bool = False,
        reread: bool = False,
        release_only: bool = False,
    ) -> Response:
        # Legacy read-only entry point uses the same inline review.
        return await _assignment_editor(
            request,
            album_id,
            on_album_page=on_album_page,
            reread=reread,
            release_only=release_only,
        )

    @app.post("/confirm/{album_id}/accept", response_class=HTMLResponse)
    @app.post("/confirm/{album_id}", response_class=HTMLResponse)
    @app.post("/confirm/{album_id}/incomplete", response_class=HTMLResponse)
    async def confirm_match(
        request: Request,
        album_id: AlbumRouteId,
        candidate_mbid: str = Form(""),
        release_fingerprint: str = Form(""),
        art_plan: str = Form(""),
        include_artwork: bool = Form(False),
        disk_order: str = Form(""),
        mb_order: str = Form(""),
        disk_fingerprint: str = Form(""),
        incomplete: bool = Form(False),
        included_pregaps: list[str] = Form([]),
        fill: list[str] = Form([]),
    ) -> Response:
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(partial(_find_album, request, album_id))
        album = await _refreshed_from_disk_async(request, album)
        sc = album.sidecar
        candidate = await _assignment_candidate(request, album)
        # A chosen release (#933) may be confirmed on an album with no sidecar
        # yet: it was never stored, so the reviewed draft is all there is.
        if candidate is None or (sc is None and not request.query_params.get("release")):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "no candidate to confirm")
        if (sc is None or sc.mb_match_candidate is None) and not disk_fingerprint:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "review assignments for the confirmed release"
            )
        incomplete = incomplete or request.url.path.endswith("/incomplete")
        draft = None
        if disk_order or mb_order or disk_fingerprint:
            if not all((disk_order, mb_order, disk_fingerprint, release_fingerprint)):
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "incomplete assignment review")
            draft = track_assignment.Draft(
                disk_order, mb_order, disk_fingerprint, tuple(included_pregaps)
            )
        if request.url.path.endswith("/accept") and draft is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "review assignments before applying")
        if fill and draft is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "review the added folders first")
        try:
            # The folders the review added are tagged with the album's own, and
            # the draft's fingerprint holds them to the files that were shown.
            added = await jobs.io.run(partial(_review_fill, request, album, fill))
            folders = list(_with_fill(album, added).folders)
            if candidate_mbid and candidate_mbid != candidate.mb_release_id:
                raise retag_mod.ConfirmationChanged(
                    "The selected release changed. Review the new suggestion."
                )
            if release_fingerprint and include_artwork:
                reviewed = await retag_mod.reviewed_release_async(
                    candidate.mb_release_id,
                    release_fingerprint,
                    jobs.store,
                    _tagging(request, album),
                )
                release_only = bool(request.query_params.get("replacement"))
                reads = await caa_cache.read_async(
                    [str(reviewed["id"])], jobs.store, siblings=True, measurements=True
                )
                view = await jobs.io.run(
                    lambda: _artwork_view(
                        _with_fill(album, added),
                        caa_cache.stored(reviewed["id"], release_only=release_only, reads=reads),
                        album_artwork_mod.archive_image(
                            reviewed["id"], release_only=release_only, reads=reads
                        ),
                        chosen=artwork.Source.ARCHIVE,
                        folder_cover=_folder_cover_policy(request),
                        reads=reads,
                    )
                )
                if not art_plan or view.fingerprint != art_plan:
                    raise retag_mod.ConfirmationChanged(
                        "Artwork changed since the review. Go back and review the artwork again."
                    )
            if release_fingerprint:
                # Answered here, while the review is open to show it: the write
                # runs after the request has answered (#1053).
                prepared = await retag_mod.prepare_tagging_async(
                    album.path,
                    candidate.mb_release_id,
                    request.app.state.cfg,
                    jobs,
                    paths=folders,
                    expected_release=release_fingerprint,
                    artwork_included=False,
                )
                await jobs.io.run(
                    partial(
                        retag_mod.check_review,
                        album.path,
                        candidate.mb_release_id,
                        request.app.state.cfg,
                        paths=folders,
                        expected_release=release_fingerprint,
                        assignment_draft=draft,
                        prepared=prepared,
                    )
                )
        except (retag_mod.ConfirmationChanged, track_assignment.AssignmentChanged) as e:
            log.warning("could not apply reviewed changes: %s", e, extra=_LOG_ONLY)
            return await jobs.local_io.run(partial(_confirmation_error, request, str(e)))
        except Exception as e:
            # Per-album request boundary: retain the review and report the failure.
            log.exception("confirmation check failed", extra=_LOG_ONLY)
            if release_fingerprint:
                return await jobs.local_io.run(
                    partial(_confirmation_error, request, f"Tagging failed: {e}")
                )
            return await _flash_response_async(
                request,
                "Tagging failed",
                str(e),
                level=Level.ERROR,
                tasks_changed=False,
                album=album,
            )
        cfg = request.app.state.cfg
        tagger = request.app.state.tagger
        replacement = bool(request.query_params.get("replacement"))
        # A release chosen from the album page's release review (#618), or for
        # a tagged album whose match was cleared or forgotten: a chosen release
        # stores no sidecar first (#933), so a forgotten album may have none.
        accept_release = replacement or bool(
            album.has_tag_mbid and not (album.sidecar and album.sidecar.mb_release_id)
        )

        async def write() -> tagger_mod.TaggingOutcome:
            prepared = await retag_mod.prepare_tagging_async(
                album.path,
                candidate.mb_release_id,
                cfg,
                jobs,
                paths=folders,
                expected_release=release_fingerprint or None,
                artwork_included=include_artwork and bool(release_fingerprint and art_plan),
                release_artwork_only=replacement,
            )
            await retag_mod.validate_prepared_async(prepared, jobs.store)
            return await jobs.write_io.run(
                partial(
                    retag_mod.tag_with_release,
                    album.path,
                    candidate.mb_release_id,
                    cfg,
                    tagger,
                    incomplete=incomplete,
                    store_url_override=candidate.mistag_owned_url,
                    paths=folders,
                    expected_release=release_fingerprint or None,
                    expected_artwork=art_plan or None,
                    artwork_included=include_artwork and bool(release_fingerprint and art_plan),
                    scope=artwork.Scope.ALL,
                    chosen=artwork.Source.ARCHIVE,
                    assignment_draft=draft,
                    release_artwork_only=replacement,
                    accept_release=accept_release,
                    prepared=prepared,
                )
            )

        # The decision is the event (#639): which release, and how it was found.
        # A release chosen from the album page's release review carries no
        # stored suggestion, so the review itself is how it was found.
        how = (
            "chosen from its release group"
            if replacement
            else _FOUND_BY.get(candidate.found_by)
            if candidate.found_by
            else None
        )
        refused = await _start_confirm_write(
            request.app,
            album,
            folders,
            list(added.values()),
            write,
            mbid=candidate.mb_release_id,
            how=how,
        )
        # Nothing is written yet: the write refreshes the album when it ends.
        request.state.skip_rescan = True
        if refused is not None:
            if release_fingerprint:
                return await jobs.local_io.run(partial(_confirmation_error, request, refused))
            return await _flash_response_async(
                request,
                "Not matched",
                refused,
                level=Level.WARNING,
                tasks_changed=False,
                album=album,
            )
        # The outcome is the write's to record, once there is one. This only
        # closes the review and redraws the Inbox, which covers the album's card
        # while its folders are held. An album page keeps its own cover up until
        # the write ends and then redraws where the album is (album.html): a
        # redirect now would draw it half-written, or at an address it has left.
        return _flash_response(
            "Matching",
            album=album,
            record_activity=False,
            extra_triggers={"confirmation-applied": True},
        )

    @app.post("/reject/{album_id}", response_class=HTMLResponse)
    @_album_mutation
    def reject_match(request: Request, album_id: AlbumRouteId) -> Response:
        album = _find_album(request, album_id)
        sc = album.sidecar
        if sc is None or sc.mb_match_candidate is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "no candidate to reject")
        # Clear the decision, retaining each part's own provenance rather than
        # persisting the merged display sidecar onto the first folder (#743).
        for folder in album.folders:
            part = sidecar_mod.read(folder)
            if part is not None and part.mb_match_candidate is not None:
                sidecar_mod.write(
                    folder,
                    replace(
                        part, mb_release_id=None, mb_match_candidate=None, accepted_release_id=None
                    ),
                )
        return _flash_response("Match rejected", album=album)

    @app.post("/library/{album_id}/tracks-unavailable", response_class=HTMLResponse)
    @_album_mutation
    async def set_tracks_unavailable(
        request: Request, album_id: AlbumRouteId, accept: bool = Form(False)
    ) -> Response:
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(partial(_find_album, request, album_id))
        changed, response = await jobs.write_io.run(
            partial(_set_tracks_unavailable_files, request, album, accept)
        )
        runner: ScanRunner = request.app.state.scan_runner
        if changed and runner.is_engaged():
            await runner.refresh_album_async(album.folders)
        return response

    def _set_tracks_unavailable_files(
        request: Request, album: Album, accept: bool
    ) -> tuple[bool, Response]:
        """Accept an INCOMPLETE album as finished, or take that acceptance back.

        The claim being recorded is about the SOURCE — there are no more tracks
        to get — so it is offered only where that claim can be true: on an album
        that really is short. Accepting a complete album would be recording a
        fact about nothing.

        `accept` defaults to **False** because the control is a checkbox (#227),
        and an unticked checkbox posts no value at all — that absence IS the
        request to take the acceptance back. A caller that means to accept says
        so; nothing accepts by omission.

        Deliberately does NOT touch state or files. The album is still
        INCOMPLETE and no tag is rewritten. The Library hides its completeness
        badge and stops listing it as something to fix; the album page retains
        the count as a neutral reminder (#196, #720).
        """
        sc = album.sidecar
        if sc is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "no sidecar on this album")
        if accept and album.state != AlbumState.INCOMPLETE:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "only an incomplete album can be accepted as finished",
            )
        if sc.tracks_unavailable == accept:
            # Idempotent: the sidecar write would be a no-op anyway, but returning
            # here keeps a double-click out of the audit log entirely. Still
            # re-states the badge, so a checkbox that raced itself ends up
            # showing what is on disk rather than what the last click typed.
            return False, _quiet_response(oob=_completeness_oob(request, album))
        updated = replace(sc, tracks_unavailable=accept)
        sidecar_mod.write(album.path, updated)
        # The Library's filter counts change, and nothing else does — the state is
        # untouched, so there is no live_counts move to make. Refresh the snapshot
        # in one render rather than letting the async rescan dim the page (#11).
        request.state.skip_rescan = True
        # The album page states the completeness beside this control (#227), so it
        # is now stale on the very page the click came from. Swap it out of band
        # from the album as it is AFTER the write — `album` was resolved before it.
        return True, _quiet_response(
            oob=_completeness_oob(request, replace(album, sidecar=updated))
        )

    @app.post("/library/{album_id}/ignore-update", response_class=HTMLResponse)
    async def ignore_update(
        request: Request, album_id: AlbumRouteId, ignore: bool = Form(False)
    ) -> Response:
        """Start or stop ignoring this album's update, from one checkbox (#366).

        ONE endpoint for both directions, and `ignore` defaulting to False is the
        whole of the mechanism: a ticked box posts `ignore=true`, an unticked one
        posts nothing at all, and the default reads that absence as taking the
        ignore back. That is the platform's own contract for a checkbox, and the
        same shape `/tracks-unavailable` already uses — which is why the two
        endpoints this used to need became one when the two buttons became a box.

        Stop listing this album's update until MusicBrainz changes the release.

        A bookmark, not a refusal, and the wording of every surface says so
        (#271). MusicBrainz is canonical — Harmonist keeps no local exception to
        what it says — so the answer to an update you disagree with is to edit
        the release, and this is how you stop being asked about it in the
        meantime. The edit landing is exactly what brings the album back.

        Recorded against `album.mb_version`, which is the version of the cached
        payload the flag was last computed from. Refused when there isn't one:
        nothing has compared this album yet, so there is no update on offer and
        nothing to be ignoring — and a bookmark against no version could never
        lapse, which would make the mute permanent.

        Writes nothing to the album. The files, the sidecar and the derived state
        are all untouched; the flag stays true, because it is a fact about the
        files against MusicBrainz rather than a piece of work. Only the Library's
        filter and this block change.
        """
        request.state.skip_rescan = True
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(lambda: _find_album(request, album_id))
        response: Response | None = None
        changed = False

        def eligible() -> str | Response:
            nonlocal album
            album = _find_album(request, album_id)
            if not ignore:
                return ""  # Unignore is unconditional, even after an update has disappeared.
            if not album.update_available or album.mb_version is None:
                details = "no update is outstanding for this album"
            elif album.update_significance == owned.Significance.SETTINGS:
                details = "these changes follow your Settings — change the setting instead"
            else:
                return album.mb_version
            return _flash_response(
                "Nothing to ignore",
                details,
                level=Level.WARNING,
                album=album,
                tasks_changed=False,
                oob=_update_ignore_oob(request, album, ignored=False),
            )

        async def prepare() -> None:
            nonlocal response, changed
            try:
                version = await jobs.io.run(eligible)
                if isinstance(version, Response):
                    response = version
                elif ignore:
                    await jobs.store.ignore_update(album.id, release_version=version)
                    changed = True
                else:
                    changed = await jobs.store.unignore_update(album.id)
            except activity_store.StoreUnavailableError:
                response = await jobs.io.run(
                    lambda: _flash_response(
                        "Ignore not changed",
                        "the bookmark could not be saved; try again",
                        level=Level.ERROR,
                        status_code=503,
                        album=album,
                        tasks_changed=False,
                    )
                )

        def complete() -> Response:
            if response is not None:
                return response
            return _flash_response(
                "Ignored" if ignore else "Listing updates again" if changed else "Not ignored",
                "listed again when MusicBrainz next changes the release"
                if ignore
                else None
                if changed
                else "this album's updates were already being listed",
                level=Level.INFO if changed else Level.WARNING,
                album=album,
                tasks_changed=changed,
                oob=_update_ignore_oob(request, album, ignored=ignore),
            )

        try:
            reservation = await jobs.writes.reserve_async(album.folders, jobs.io, interactive=True)
        except album_writes.Busy as error:
            return await jobs.io.run(
                partial(
                    _flash_response,
                    "Ignore not changed",
                    str(error),
                    level=Level.WARNING,
                    status_code=409,
                    album=album,
                    tasks_changed=False,
                    record_activity=False,
                )
            )
        return await reservation.run_async(complete, jobs.write_io, prepare=prepare)

    @app.post("/updates/apply", response_class=HTMLResponse)
    async def apply_updates(request: Request, album: list[str] = Form(default=[])) -> Response:
        """Apply the Inbox tag updates the user selected (#814), in the background.

        Each `album` is an album id and the MusicBrainz version its card was
        drawn at, as `id:version`: the version is what the user reviewed, and
        the pass leaves alone any update that has moved past it. The pass
        refreshes each album as it goes, so the Inbox drops them one at a time,
        and the status bar shows its progress; this only starts it.

        Never a library rescan, whatever the outcome: the pass refreshes each
        album it writes, falling back to a scan itself only where a folder can't
        be re-read, and a refused or empty request wrote nothing. A rescan here
        would lock the Inbox for the whole library's sake while the pass runs.
        """
        request.state.skip_rescan = True
        chosen: dict[str, str | None] = {}
        for value in album:
            album_id, _, version = value.rpartition(":")
            if album_id:
                chosen[album_id] = version or None
        if not chosen:
            return await _flash_response_async(
                request,
                "Nothing applied",
                "no updates were selected",
                level=Level.WARNING,
                tasks_changed=False,
            )
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        refused = await jobs.io.run(partial(_start_bulk_apply, request.app, chosen))
        if refused is not None:
            return await _flash_response_async(
                request, "Not applied", refused, level=Level.WARNING, tasks_changed=False
            )
        # The Inbox re-renders now so the selected cards show they are queued;
        # each album's own refresh then takes it out as it is written.
        count = len(chosen)
        return await _flash_response_async(
            request, "Applying updates", f"{count} album{'s' if count != 1 else ''} selected"
        )

    @app.post("/lyrics-updates/{action}", response_class=HTMLResponse)
    async def review_lyrics_updates(
        request: Request,
        action: Literal["apply", "keep", "timing"],
        album: list[str] = Form(default=[]),
    ) -> Response:
        request.state.skip_rescan = True
        chosen: dict[str, str] = {}
        for value in album:
            album_id, _, fingerprint = value.rpartition(":")
            if not album_id or album_id in chosen or not re.fullmatch("[0-9a-f]{64}", fingerprint):
                raise HTTPException(422, "Invalid lyrics selection.")
            chosen[album_id] = fingerprint
        if not chosen or len(chosen) > max(inbox_pages.SIZES):
            return await _flash_response_async(
                request,
                "Nothing applied",
                "Select albums on the current page.",
                level=Level.WARNING,
                tasks_changed=False,
            )
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        keep = action == "keep"
        timing = action == "timing"
        refused = await jobs.io.run(
            partial(_start_lyrics_review, request.app, chosen, keep=keep, timing=timing)
        )
        if refused is not None:
            return await _flash_response_async(
                request, "Not applied", refused, level=Level.WARNING, tasks_changed=False
            )
        count = len(chosen)
        return await _flash_response_async(
            request,
            "Updating lyric timing"
            if timing
            else ("Keeping duplicate lyrics" if keep else "Removing duplicate lyrics"),
            f"{count} album{'s' if count != 1 else ''} selected",
        )

    @app.post("/artwork-updates/apply", response_class=HTMLResponse)
    async def apply_artwork_updates(
        request: Request, album: list[str] = Form(default=[])
    ) -> Response:
        """Apply the Inbox artwork updates the user selected (#859), in the
        background, as `/updates/apply` does for tags.

        Each `album` is an album id and the fingerprint of the plan its card
        showed, as `id:fingerprint`: the plan is what the user reviewed, and the
        pass leaves alone any album whose plan has moved past it. Never a
        library rescan, for the reason given there.
        """
        request.state.skip_rescan = True
        chosen: dict[str, str] = {}
        for value in album:
            album_id, _, fingerprint = value.rpartition(":")
            if album_id and fingerprint:
                chosen[album_id] = fingerprint
        if not chosen:
            return await _flash_response_async(
                request,
                "Nothing applied",
                "no artwork updates were selected",
                level=Level.WARNING,
                tasks_changed=False,
            )
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        refused = await jobs.io.run(partial(_start_bulk_artwork_apply, request.app, chosen))
        if refused is not None:
            return await _flash_response_async(
                request, "Not applied", refused, level=Level.WARNING, tasks_changed=False
            )
        count = len(chosen)
        return await _flash_response_async(
            request, "Applying artwork", f"{count} album{'s' if count != 1 else ''} selected"
        )

    @app.post("/surrender/{album_id}/keep", response_class=HTMLResponse)
    @_album_mutation
    async def surrender_keep(request: Request, album_id: AlbumRouteId) -> Response:
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(partial(_find_album, request, album_id))
        response = await jobs.write_io.run(partial(_surrender_keep_files, request, album))
        runner: ScanRunner = request.app.state.scan_runner
        if runner.is_engaged():
            await runner.refresh_album_async(album.folders)
        return response

    def _surrender_keep_files(request: Request, album: Album) -> Response:
        """Accept a surrendered album as done — there's no purchase to link (the
        release was withdrawn from Bandcamp, or it was bought elsewhere / ripped).
        Restore the release id from the read-only candidate, flag the purchase as
        unavailable, and clear the candidate → the scanner classifies it as a
        terminal Library album (COMPLETE/INCOMPLETE) and no future sync re-surrenders
        it. The files are already tagged with this release, so nothing is re-written."""
        sc = album.sidecar
        cand = sc.mb_match_candidate if sc else None
        if sc is None or cand is None or not cand.unmatched_purchase:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "not a surrendered album")
        sidecar_mod.write(
            album.path,
            # `replace`, not a fresh `Sidecar(...)` (#263) — recording one
            # surrender used to erase the other, so an album accepted as
            # incomplete re-accused itself of missing tracks the moment its
            # purchase was accepted as gone.
            replace(
                sc,
                mb_release_id=cand.mb_release_id,
                mb_match_candidate=None,
                purchase_unavailable=True,
            ),
        )
        if album.state not in _TERMINAL_STATES:
            live_counts.move(album.state, AlbumState.COMPLETE)
        # The route awaits the targeted refresh before returning this response,
        # without the whole-library rescan whose scanning status dims the Inbox.
        request.state.skip_rescan = True
        return _flash_response("Moved to Library", album=album)

    @app.post("/unconfirmed/{album_id}/url", response_class=HTMLResponse)
    @_album_mutation
    def update_unconfirmed_url(
        request: Request, album_id: AlbumRouteId, url: str = Form(...)
    ) -> Response:
        album = _find_album(request, album_id)
        sc = album.sidecar
        if sc is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "no sidecar")
        # Update the store URL; clear bandcamp.item_id since the URL changed
        # and the old item_id (if any) is no longer authoritative.
        new_bandcamp = None
        if sc.bandcamp and sc.bandcamp.band_id is not None:
            from harmonist.models import BandcampInfo

            new_bandcamp = BandcampInfo(item_id=None, band_id=sc.bandcamp.band_id)
        new_sc = _replace_url(sc, url.strip(), new_bandcamp)
        sidecar_mod.write(album.path, new_sc)
        return _flash_response("URL updated", "run Sync to confirm", album=album)

    @app.post("/manual/{album_id}/search", response_class=HTMLResponse)
    async def manual_search(
        request: Request,
        album_id: AlbumRouteId,
        artist: str = Form(""),
        title: str = Form(""),
        # Which page asked (#150). The search form is rendered on both the inbox
        # card and the album page, and the rows it comes back with carry an
        # action whose right answer differs between the two.
        on_album_page: bool = Form(False),
    ) -> Response:
        # Validate album exists; a 404 is the right signal for a stale UI.
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(partial(_find_album, request, album_id))
        try:
            # Cap to what a scrolled list can sensibly offer (#878) — beyond
            # this, MB's own search is the better tool, and the list ends with
            # a link to it. Each row links out to the release for closer
            # inspection.
            results, total = await jobs.read(
                lambda: mb_search.search_releases_async(artist, title, limit=15)
            )
        except mb_search.MBSearchError as e:
            return await _flash_response_async(
                request,
                "MB search failed",
                str(e),
                level=Level.ERROR,
                tasks_changed=False,
                album=album,
            )
        return await jobs.io.run(
            partial(
                _render_release_picker,
                request,
                album,
                results,
                total,
                heading="MusicBrainz search results",
                on_album_page=on_album_page,
                mb_query=mb_search.release_query(artist, title),
            )
        )

    @app.post("/manual/{album_id}/barcode", response_class=HTMLResponse)
    async def barcode_lookup(
        request: Request, album_id: AlbumRouteId, on_album_page: bool = Form(False)
    ) -> Response:
        from harmonist import barcodes

        request.state.skip_rescan = True
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(partial(_find_album, request, album_id))
        evidence = await jobs.io.run(
            lambda: barcodes.evidence(
                [formats.read_scan_fields(f) for f in album_files.for_paths(album.folders)]
            )
        )
        if evidence is None or (album.sidecar and album.sidecar.mb_release_id):
            response = await _flash_response_async(
                request,
                "Barcode lookup unavailable",
                "Requires an unmatched album with consistent barcode tags",
                level=Level.WARNING,
                tasks_changed=False,
                album=album,
            )
            response.headers["HX-Retarget"] = f"#mbid-results-{album.id}"
            return response
        try:
            results, total = await jobs.read(lambda: mb_search.search_barcode_async(evidence))
            # The release the evidence narrows the barcode to, if one, is the
            # list's suggested row. A search only lists: nothing is stored
            # until a review of one of its rows is confirmed (#933).
            release = (
                None
                if album.has_tag_mbid
                else await jobs.read(
                    lambda: mb_search.barcode_suggestion_async(
                        evidence,
                        results,
                        total,
                        origin=provenance.origin(album),
                        track_count=album.track_count,
                        max_age=mb_cache.FRESH,
                        store=jobs.store,
                    )
                )
            )
        except (mb_search.MBSearchError, mb_lookup.MBError) as exc:
            response = await _flash_response_async(
                request,
                "Barcode lookup failed",
                str(exc),
                level=Level.ERROR,
                tasks_changed=False,
                album=album,
            )
            # Keep an automatic lookup failure visible instead of reloading
            # the page and immediately triggering another lookup.
            response.headers["HX-Retarget"] = f"#mbid-results-{album.id}"
            return response
        return await jobs.io.run(
            partial(
                _render_release_picker,
                request,
                album,
                results,
                total,
                heading=None,
                on_album_page=on_album_page,
                retarget=True,
                barcode=evidence.barcode,
                suggested=release["id"] if release else None,
            )
        )

    @app.post("/manual/{album_id}/disc-id", response_class=HTMLResponse)
    async def disc_id_lookup(
        request: Request,
        album_id: AlbumRouteId,
        on_album_page: bool = Form(False),
        automatic: bool = Form(False),
    ) -> Response:
        """The releases this album's disc ID is attached to (#984).

        Only ever a list for review: the table of contents it comes from may
        have been synthesized by a transcoder, so it is evidence of nothing.
        """
        request.state.skip_rescan = True
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(partial(_find_album, request, album_id))
        if album.disc_id is None or (album.sidecar and album.sidecar.mb_release_id):
            response = await _flash_response_async(
                request,
                "Disc ID lookup unavailable",
                "Requires an unmatched album with a complete CD table of contents",
                level=Level.WARNING,
                tasks_changed=False,
                album=album,
            )
            response.headers["HX-Retarget"] = f"#mbid-results-{album.id}"
            return response
        try:
            disc_id = album.disc_id
            results, total = await jobs.read(lambda: mb_search.search_disc_id_async(disc_id))
        except mb_search.MBSearchError as exc:
            response = await _flash_response_async(
                request,
                "Disc ID lookup failed",
                str(exc),
                level=Level.ERROR,
                tasks_changed=False,
                album=album,
            )
            # Keep an automatic lookup failure visible instead of reloading
            # the page and immediately triggering another lookup.
            response.headers["HX-Retarget"] = f"#mbid-results-{album.id}"
            return response
        picker = await jobs.io.run(
            partial(
                _render_release_picker,
                request,
                album,
                results,
                total,
                heading=None,
                on_album_page=on_album_page,
                retarget=True,
                disc_id=album.disc_id,
            )
        )
        # Few releases have disc IDs attached, so a miss says little. One the
        # user didn't ask for moves on to the search that usually works; one
        # they did ask for stays on screen.
        if automatic and not results:
            picker.headers["HX-Trigger-After-Swap"] = json.dumps(
                {"disc-id-empty": {"target": f"#mbid-results-{album.id}"}}
            )
        return picker

    @app.post("/manual/{album_id}/candidates", response_class=HTMLResponse)
    async def manual_candidates(
        request: Request,
        album_id: AlbumRouteId,
        on_album_page: bool = Form(False),
    ) -> Response:
        """List the MB releases linked to this album's store URL so the user can
        pick the right one. Fresh lookup each call — no caching — so a fix made
        on MusicBrainz shows up immediately."""
        request.state.skip_rescan = True
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(partial(_find_album, request, album_id))
        sc = album.sidecar
        if sc is None or not sc.store_url:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "no store URL on sidecar")
        try:
            url = sc.store_url
            results, total = await jobs.read(
                lambda: mb_lookup.candidate_summaries_for_url_async(url, jobs.store)
            )
        except mb_lookup.MBError as e:
            response = await _flash_response_async(
                request,
                "MB lookup failed",
                str(e),
                level=Level.ERROR,
                tasks_changed=False,
                album=album,
            )
            response.headers["HX-Retarget"] = f"#mbid-results-{album.id}"
            return response
        return await jobs.io.run(
            partial(
                _render_release_picker,
                request,
                album,
                results,
                total,
                heading=None,
                on_album_page=on_album_page,
                retarget=True,
                store_url=sc.store_url,
            )
        )

    @app.get("/manual/{album_id}/siblings", response_class=HTMLResponse)
    async def release_siblings(
        request: Request, album_id: AlbumRouteId, on_album_page: bool = False, reread: bool = False
    ) -> Response:
        """One live group browse, with the same rows and review as Inbox search."""
        jobs: background.Jobs = request.app.state.scan_runner.jobs
        album = await jobs.io.run(partial(_find_album, request, album_id))
        album = await _refreshed_from_disk_async(request, album)
        previous = await jobs.io.run(partial(_cleared_release, album))
        releases: list[Release] = []
        total = 0
        no_alternatives = previous is None
        retryable = False
        error = None if previous else "The files do not all carry the same MusicBrainz release."
        if previous:
            try:
                release = (
                    await mb_cache.fetch_release_async(previous, jobs.store, max_age=mb_cache.FRESH)
                    if reread
                    else await mb_cache.fetch_release_async(previous, jobs.store)
                )
                group = _release_group_id(release)
                if group:
                    releases, total = await mb_cache.fetch_release_group_editions_async(
                        group, jobs.store
                    )
                    no_alternatives = total <= len(releases) and not any(
                        r["id"] != release["id"] for r in releases
                    )
                else:
                    error = "MusicBrainz has no release group for the tagged release."
                    no_alternatives = True
            except mb_lookup.ReleaseGoneError:
                error = "The tagged release is no longer on MusicBrainz. Search for a release or paste its MBID."
                no_alternatives = True
            except mb_lookup.MBError as exc:
                log.warning("could not load sibling releases: %s", exc, extra=_LOG_ONLY)
                error = f"Could not load releases in this group: {exc}"
                retryable = True
        response = await jobs.io.run(
            lambda: _templates(request).TemplateResponse(
                request,
                "partials/_release_siblings.html",
                _ctx(
                    request,
                    album=album,
                    album_id=album.id,
                    previous_release=previous,
                    siblings_error=error,
                    siblings_retryable=retryable,
                    results=[mb_lookup.release_summary(r) for r in releases],
                    more_count=total,
                    heading=None,
                    local_track_count=album.track_count,
                    local_artist=album.artist,
                    on_album_page=on_album_page,
                    found_by=FoundBy.RELEASE_GROUP,
                    **_waiting_rows(album),
                ),
            )
        )
        if no_alternatives:
            response.headers["HX-Trigger-After-Swap"] = json.dumps(
                {"release-group-empty": {"target": f"#release-siblings-{album.id}"}}
            )
        return response

    @app.post("/unconfirmed/{album_id}/manual", response_class=HTMLResponse)
    @_album_mutation
    def mark_unconfirmed_manual(request: Request, album_id: AlbumRouteId) -> Response:
        """Drop the store URL + Bandcamp block. Album becomes "manually
        sourced" (store_url is None, store_name() returns None)."""
        album = _find_album(request, album_id)
        sc = album.sidecar
        if sc is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "no sidecar")
        # `replace`, not a fresh `Sidecar(...)` (#263).
        new_sc = replace(sc, store_url=None, bandcamp=None, notes="marked as purchased elsewhere")
        sidecar_mod.write(album.path, new_sc)
        return _flash_response("Marked manual", "purchased elsewhere", album=album)


def _replace_url(sc: Sidecar, new_url: str, new_bandcamp: BandcampInfo | None) -> Sidecar:
    """Build a new Sidecar with store_url and bandcamp block replaced."""
    # `replace`, not a fresh `Sidecar(...)` (#263).
    return replace(
        sc,
        store_url=new_url,
        bandcamp=new_bandcamp,
    )


def _is_writable(path: Path) -> bool:
    try:
        return path.exists() and (path.is_dir() or path.parent.is_dir())
    except OSError:
        return False


def _process_memory_bytes() -> tuple[int | None, int | None, int | None]:
    """Current RSS, peak RSS and swap. An unavailable reading is unknown."""
    values: dict[str, int] = {}
    try:
        with open("/proc/self/status", encoding="ascii") as f:
            for line in f:
                if line.startswith(("VmRSS:", "VmHWM:", "VmSwap:")):
                    key, amount, _unit = line.split()
                    values[key] = int(amount) * 1024
        return values.get("VmRSS:"), values.get("VmHWM:"), values.get("VmSwap:")
    except OSError:
        pass  # No procfs on macOS. Only the high-water mark is available there.
    try:
        import resource

        maxrss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        peak = maxrss if sys.platform == "darwin" else maxrss * 1024
        return None, peak, None
    except ImportError, OSError:
        return None, None, None


def _flash(message: str, *, level: str) -> str:
    """Render a small flash message fragment for HTMX swap-or-replace.

    `message` is escaped: it routinely carries `str(e)` from a failed MB call,
    and album/track text read off disk. Plain text only — no caller passes
    markup, and any that wanted to would have to render it elsewhere. The
    client half of this path already escapes (the `esc()` helper behind the
    `harmonist-status` trigger in index.html); this keeps the server-rendered
    fragment consistent with it.
    """
    classes = {
        "warning": "notice notice-warning",
        "error": "notice notice-danger",
    }.get(level, "notice")
    return f'<div class="{classes} font-bold">{html.escape(message)}</div>'


def _live_album_ref(album: Album) -> tuple[str | None, str]:
    """`(current_id, label)` for an album an action just changed.

    The id is re-derived from the album's sidecar ON DISK rather than taken from
    the passed-in `Album`, because that object was resolved BEFORE the mutation
    and its `id` is frequently already dead by the time we record the event:
    tagging drops the sidecar's `temp_uid` in favour of the MBID (models.py), and
    unlink reverses that. The old id isn't merely un-indexed, it's erased — the
    registry fallback in `_find_album` can't recover it, so an entry recorded
    with it links nowhere forever (#65).

    Reading the sidecar here is one small file read on an action path that just
    wrote that same file, so it's warm.
    """
    label = f"{album.artist} — {album.title}".strip(" —")
    current = sidecar_mod.album_id_for(album.path)
    if current is not None:
        return current, label
    # No sidecar (still NEW, or it was just erased): the registry id the caller
    # already holds is the best available handle, and it IS resolvable.
    return album.id, label


def _retagged_trigger(album: Album) -> dict[str, Any]:
    """The `album-retagged` event, carrying where the album lives NOW (#375).

    The album page listens for this and refreshes itself, because a tagging
    rewrites everything on it. It used to be a bare `true`, so the only refresh
    the page could perform was a reload of the address it was already on — and a
    re-tag can MOVE the album's id out from under that address: MusicBrainz
    redirects a merged release, so following the merge (#268) leaves the page at
    an id the album has just stopped claiming. The alias chain still resolves it,
    so the reload came back correct and looked settled; the address bar, a
    bookmark taken from it and every later refresh stayed on the dead id.

    The id is re-derived from the sidecar on disk — see `_live_album_ref`, for
    exactly the reason it does: the caller's `Album` was resolved before the
    mutation, so its `id` is the one that may have just been superseded.
    """
    album_id, _ = _live_album_ref(album)
    return {"album-retagged": {"album_id": album_id}}


async def _flash_response_async(
    request: Request,
    verb: str,
    details: str | None = None,
    *,
    level: Level = Level.INFO,
    tasks_changed: bool = True,
    status_code: int = 200,
    extra_triggers: dict[str, Any] | None = None,
    album: Album | None = None,
    artist: tuple[str, str] | None = None,
    record_activity: bool = True,
    oob: str = "",
) -> HTMLResponse:
    """Read the completed identity on file capacity, then record and render it.

    A display-only response needs the label already in memory. Reading a
    sidecar for it would couple local status work to the music filesystem.
    """
    jobs: background.Jobs = request.app.state.scan_runner.jobs
    album_label = album.label if album is not None else None
    artist_id, artist_label = artist if artist is not None else (None, None)
    if record_activity:
        io = jobs.write_io if album_writes.executing() else jobs.io
        album_id, album_label = (
            (None, None) if album is None else await io.run(partial(_live_album_ref, album))
        )
        await activity.record_async(
            jobs.store.events,
            verb if not details else f"{verb} — {details}",
            level,
            album_id=album_id,
            album_label=album_label,
            artist_id=artist_id,
            artist_label=artist_label,
        )
    return _render_flash_response(
        verb,
        details,
        level=level,
        tasks_changed=tasks_changed,
        status_code=status_code,
        extra_triggers=extra_triggers,
        label=album_label or artist_label,
        oob=oob,
    )


def _flash_response(
    verb: str,
    details: str | None = None,
    *,
    level: Level = Level.INFO,
    tasks_changed: bool = True,
    status_code: int = 200,
    extra_triggers: dict[str, Any] | None = None,
    album: Album | None = None,
    artist: tuple[str, str] | None = None,
    record_activity: bool = True,
    oob: str = "",
) -> HTMLResponse:
    """Standard action response: flash HTML body + HX-Trigger events.

    The status bar renders the message as a level-coloured pill around
    `verb` followed by `details` in plain text. Splitting the two keeps
    the status bar visually light when the details run long.

    Emits:
      - `harmonist-status` — picked up by the status-bar JS in index.html.
      - `tasks-changed` (when `tasks_changed=True`) — inbox + library refresh.
      - any `extra_triggers` — endpoint-specific client events (e.g. an open
        modal reloading itself). Merged last; don't shadow the two above.

    Use for every endpoint that mutates album state. For pure-display
    failures (e.g. MB lookup error with no state change), pass
    `tasks_changed=False` to avoid spurious refreshes.

    `oob` is markup carrying `hx-swap-oob`, appended to the flash. Every caller
    of this helper posts with `hx-swap="none"`, so the flash body itself is
    discarded — but htmx still processes out-of-band elements in it, which is how
    a mutation can re-state the one region it changed without the page reloading.
    Pass it on *every* return path of an endpoint that uses it, including the
    no-op ones: a response without the fragment leaves the region as it was.

    Pass `album` whenever the action concerns one album, so the entry joins that
    album's history (#33) and the feed can link + name it (#65). The album's id
    is re-derived from disk before recording — see `_live_album_ref` for why
    the caller's `album.id` is not safe to record. With `record_activity=False`,
    this only renders the label already held in memory. `artist` does the same
    for an artist page, as its key and name once the action is over (#981).
    """
    message = verb if not details else f"{verb} — {details}"
    album_label = album.label if album is not None else None
    artist_id, artist_label = artist if artist is not None else (None, None)
    # Every action outcome is also an activity-log entry (the Activity tab).
    # `record_activity=False` is for the rare case where a background worker
    # writes the authoritative entry itself — starting a sync, where only the
    # runner knows link-only vs full — and this would just duplicate it (#101).
    if record_activity:
        album_id, album_label = (None, None) if album is None else _live_album_ref(album)
        activity.record(
            message,
            level,
            album_id=album_id,
            album_label=album_label,
            artist_id=artist_id,
            artist_label=artist_label,
        )
    return _render_flash_response(
        verb,
        details,
        level=level,
        tasks_changed=tasks_changed,
        status_code=status_code,
        extra_triggers=extra_triggers,
        label=album_label or artist_label,
        oob=oob,
    )


def _render_flash_response(
    verb: str,
    details: str | None,
    *,
    level: Level,
    tasks_changed: bool,
    status_code: int,
    extra_triggers: dict[str, Any] | None,
    label: str | None,
    oob: str,
) -> HTMLResponse:
    """Render the prepared outcome without filesystem or database access."""
    message = verb if not details else f"{verb} — {details}"
    triggers: dict[str, Any] = {
        "harmonist-status": {
            "verb": verb,
            "details": details,
            "level": level,
            # Carried SEPARATELY rather than folded into `details`, because the two
            # surfaces compose it differently: the feed puts the name in its own
            # (linked) position, while the status bar has no such column and must
            # inline it. Baking it into details would double it up in the feed —
            # the #65 mistake — and dropping it left the bar saying just "Tagged".
            # An artist's name takes the same place: the bar only names things.
            "album": label,
        }
    }
    if tasks_changed:
        triggers["tasks-changed"] = True
    if extra_triggers:
        triggers.update(extra_triggers)
    return HTMLResponse(
        _flash(message, level=level) + oob,
        status_code=status_code,
        headers={"HX-Trigger": json.dumps(triggers)},
    )


def _artist_written(
    request: Request,
    written: nfo_history.Written,
    path: Path,
    verb: str,
    details: str,
    *,
    level: Level = Level.INFO,
) -> HTMLResponse:
    """The answer to an NFO write (#981): the runner reads the file again, so
    the page the browser is sent to lists it under the key it has now, which an
    identification or its Undo has just changed.

    The Inbox, at `/`, stays where it is (#996): the card leaves as a confirmed
    album's does, so the next can be done in turn."""
    # Completion is recorded before constructing any HTTP response. The app
    # owns this worker after acceptance, even if its request has disappeared.
    _record_artist_written(request.app.state.scan_runner, written, path, verb, details, level)
    request.state.skip_rescan = True
    response = _flash_response(
        verb, details, level=level, artist=(written.key, written.label), record_activity=False
    )
    return _close_finder(request, response, written.key)


def _record_artist_written(
    runner: ScanRunner,
    written: nfo_history.Written,
    path: Path,
    verb: str,
    details: str,
    level: Level,
) -> None:
    """Record an NFO write in Activity, against the artist it names now, and
    read the file again, so pages and the Inbox list it under its new key: the
    outcome of a write whether a page asked for it or an Inbox selection did
    (#1078)."""
    message = verb if not details else f"{verb} — {details}"
    activity.record(message, level, artist_id=written.key, artist_label=written.label)
    runner.refresh_nfo(path)


def _close_finder(request: Request, response: HTMLResponse, key: str) -> HTMLResponse:
    """`response`, sending the browser to the artist page `key` without `find`,
    so the finder that asked closes, as an album's goes once its release is
    confirmed (#938). Whether or not anything was written: the artist is
    identified either way (#1021). The Inbox, at `/`, stays where it is."""
    current = urlsplit(request.headers.get("HX-Current-URL", ""))
    if current.path != "/":
        query = urlencode(
            [(k, v) for k, v in parse_qsl(current.query, keep_blank_values=True) if k != "find"]
        )
        response.headers["HX-Redirect"] = f"/artist/{key}" + (f"?{query}" if query else "")
    return response


def _identify_problem(message: str) -> HTMLResponse:
    """Why an NFO write wasn't made, for the finder to show above its rows."""
    return HTMLResponse(
        f'<p role="alert" class="text-xs text-danger px-2 py-1 break-words">'
        f"{html.escape(message)}</p>"
    )


def _relative_path(path: Path, root: Path) -> str:
    return str(path.relative_to(root)) if path.is_relative_to(root) else str(path)


def _quiet_response(*, tasks_changed: bool = True, oob: str = "") -> HTMLResponse:
    """`_flash_response` without the report: no Activity entry, no status flash.

    For a control whose own state is the report — a warning's "Don't warn me"
    box (#911). The tick already says where the setting stands, so a flash only
    repeats it, and the feed would fill with toggles. The sidecar write beneath
    is still audited. Refusals keep using `_flash_response`: the box flips back
    on them, and the user needs to know why.
    """
    triggers = {"tasks-changed": True} if tasks_changed else {}
    return HTMLResponse(oob, headers={"HX-Trigger": json.dumps(triggers)})


def _render_release_picker(
    request: Request,
    album: Album,
    results: list[dict[str, Any]],
    total: int,
    *,
    heading: str | None,
    retarget: bool = False,
    on_album_page: bool = False,
    barcode: str | None = None,
    disc_id: str | None = None,
    store_url: str | None = None,
    mb_query: str | None = None,
    suggested: str | None = None,
) -> Response:
    """Render the shared candidate-release list (store-URL picker or name
    search). `retarget` rewrites the swap to the card's preserved results box.

    `on_album_page` is what the *rows* need (#150). Every other action block is
    an include, so it inherits that flag from the template around it; this one
    is a response, rendered with no such surroundings, and its **Review** opens
    the review a confirm then answers on the page it was opened from.

    `suggested` is the release the search's evidence points to, if one: it
    leads the list, marked as the suggestion, and is stored no more than the
    rest (#933). A suggestion already stored on the album outranks it: a row
    for that release is that suggestion, not a second one.
    """
    headers: dict[str, str] = {}
    if retarget:
        headers["HX-Retarget"] = f"#mbid-results-{album.id}"
        # Rows must be initialized before their visible Review buttons can be
        # pressed; the default settle delay leaves a race.
        headers["HX-Reswap"] = "innerHTML settle:0ms"
    rows = _waiting_rows(album)
    suggested = rows["waiting"] or suggested
    if suggested:
        results = sorted(results, key=lambda r: r.get("id") != suggested)
    return _templates(request).TemplateResponse(
        request,
        "partials/manual_search_results.html",
        {
            "request": request,
            "results": results,
            "album_id": album.id,
            "heading": heading,
            "more_count": total,
            # Local facts so the rows can flag obvious mismatches inline.
            "local_track_count": album.track_count,
            "local_artist": album.artist,
            "on_album_page": on_album_page,
            "barcode": barcode,
            "disc_id": disc_id,
            "store_url": store_url,
            # The search a truncated list hands over to musicbrainz.org (#878).
            "mb_query": mb_query,
            "suggested": suggested,
            **rows,
            # How a row's release was found, carried by its Review (#639).
            "found_by": (
                FoundBy.BARCODE
                if barcode
                else FoundBy.DISC_ID
                if disc_id
                else FoundBy.STORE_URL
                if store_url
                else FoundBy.NAME_SEARCH
            ),
        },
        headers=headers,
    )


# The ASGI app is created lazily on attribute access (PEP 562) rather than at
# import. Merely importing this module — which the test suite does — must NOT
# run create_app() with ambient config: in demo mode that would monkeypatch the
# global MB/Bandcamp services at import time and leak into unrelated tests.
# `uvicorn harmonist.web.main:app` triggers creation on first access; the
# `--factory` form (`...:create_app --factory`) works too.
#
# Memoized: uvicorn accesses `.app` more than once during startup, and an
# unmemoized factory would build (and run startup for) a second app — doubling
# every startup log and, once scanning moves to a startup task, kicking two
# scans. Tests never touch `.app` (they call create_app() directly), so the
# import-time-safety note above still holds.
_app_singleton: FastAPI | None = None


def __getattr__(name: str) -> Any:
    if name == "app":
        global _app_singleton
        if _app_singleton is None:
            _app_singleton = create_app()
        return _app_singleton
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

"""Subclass of bandcampsync.Syncer that captures Bandcamp URLs into sidecars.

Two added behaviours on top of the parent:
  1. Hard cap on per-sync download count, checked BEFORE any download starts.
  2. After each successful download, write a `.harmonist.json` sidecar in the
     album directory capturing the public Bandcamp album URL.

The cap is a safety mechanism (docs/design/bandcamp.md) — it protects the user from
a misconfigured ignores file accidentally re-downloading their whole
collection.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import unicodedata
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

import bandcampsync.sync as _bcsync
from bandcampsync.media import LocalMedia
from bandcampsync.options import BandcampSyncOptions
from bandcampsync.sync import Syncer as _BCSyncer

from . import (
    activity,
    activity_store,
    album_writes,
    audit,
    background,
    formats,
    id_registry,
    library_index,
    mb_cache,
    mb_lookup,
    pending_downloads,
)
from . import sidecar as sidecar_mod
from .library_index import LinkCandidate, PurchaseMatches
from .models import BandcampInfo, Sidecar, is_bandcamp_url, title_words, titles_match
from .pending_downloads import PendingPurchase
from .url_recovery import album_slug as album_slug  # noqa: PLC0414 (explicit re-export)
from .url_recovery import store_host

log = logging.getLogger(__name__)


class _LinkChangedError(Exception):
    """The evidence that selected this link is no longer current."""


type _Survey = tuple[dict[str, list[LinkCandidate]], list[LinkCandidate], set[int]]
type _AdoptIndex = dict[str, list[tuple[str, LinkCandidate]]]


@dataclass(frozen=True)
class _PreparedPurchase:
    matches: PurchaseMatches
    urls: dict[str, list[str] | mb_lookup.MBError]


class _SkippedSidecars:
    """Counts sidecars a library pass couldn't read, and says so in the log.

    Skipping one silently is not cosmetic. The album drops out of the index being
    built, so its purchase matches nothing and becomes a *potential download* —
    re-downloading audio the user already owns is the exact harm the adoption
    design exists to prevent, and a bare `continue` is how it used to happen
    without a trace (#104).

    First failure carries the traceback, the rest are counted: one unreadable
    file must not bury the log under N identical stacks (skill §3). Callers pass
    over the whole library, so `done()` at the end is what makes a partial index
    diagnosable after the fact.
    """

    def __init__(self, pass_name: str) -> None:
        self._pass_name = pass_name
        self.count = 0

    def skip(self, path: Path) -> None:
        """Call from inside the `except` — it reads the live exception."""
        self.count += 1
        if self.count == 1:
            log.exception("%s: skipping unreadable sidecar %s", self._pass_name, path)

    def done(self) -> None:
        if self.count:
            log.error(
                "%s: %d sidecar(s) unreadable and skipped — those albums are missing "
                "from this pass, so their purchases may be offered as new downloads",
                self._pass_name,
                self.count,
            )


# Capture bandcampsync's per-file extract moves in the audit log — every file
# written/overwritten into the library is then recorded (transparency: the data-
# safety concern). bandcampsync's own "Moving extracted file …" lines ride its
# silenced `sync` logger, so we wrap the `move_file` it calls. Patched once (the
# wrapper just records then delegates); guarded against a module reload.
if not getattr(_bcsync.move_file, "__harmonist_audited__", False):
    _orig_move_file = _bcsync.move_file

    def _audited_move_file(src: Any, dst: Any) -> Any:
        with contextlib.suppress(Exception):
            # Coerced to Path so the audit formatter can make them relative
            # to the library (#98); bandcampsync hands us str or Path.
            audit.record("move", src=Path(src), dst=Path(dst), overwrite=Path(dst).exists())
        return _orig_move_file(src, dst)

    _audited_move_file.__harmonist_audited__ = True  # type: ignore[attr-defined]
    _bcsync.move_file = _audited_move_file


def _loosely(name: str) -> str:
    """A name without its case or accents. Only the accents of Latin, Greek and
    Cyrillic letters: in other scripts a mark can make a different letter, as it
    does between the Japanese か and が."""
    split = unicodedata.normalize("NFKD", name)
    return "".join(c for c in split if not "\u0300" <= c <= "\u036f").lower()


def _near_folders(artist_dir: Path) -> list[str]:
    """The folders beside `artist_dir`, itself included, whose names differ from
    its name by case or accents at most. Only those are looked at, so one that
    can't be read elsewhere in the library doesn't matter."""
    wanted = _loosely(artist_dir.name)
    return [
        d.name for d in artist_dir.parent.iterdir() if _loosely(d.name) == wanted and d.is_dir()
    ]


def _artist_folder(wanted: str, near: Sequence[str]) -> str:
    """Which of the `near` folders a download for `wanted` goes in, or the name
    for a new one (#213).

    A folder of exactly that name comes first, then the only one that differs by
    case or accents alone. Several such say nothing about which is meant.

    `wanted` is bandcampsync's name for the folder, whose accents are split from
    their letters. A new folder has them together, as tags do: Navidrome's artist
    NFO plugin finds a folder by the name in the tags, comparing them as stored.
    """
    composed = unicodedata.normalize("NFC", wanted)
    for exact in (composed, wanted):
        if exact in near:
            return exact
    return near[0] if len(near) == 1 else composed


def _case_collision(band_dir: Path) -> Path | None:
    """If `band_dir` doesn't exist but a sibling differs only by case or accents,
    return that sibling: a download about to start another folder for a name that
    already has several (`_artist_folder`). Read-only: callers only log it. We
    don't consolidate (the user tidies folders by hand)."""
    try:
        if band_dir.exists() or not band_dir.parent.is_dir():
            return None
        near = _near_folders(band_dir)
    except OSError:
        return None
    return band_dir.with_name(near[0]) if near else None


def _item_id(item: Any) -> int:
    """A purchase's Bandcamp item_id as an int, 0 if it has none."""
    try:
        return int(getattr(item, "item_id", 0) or 0)
    except TypeError, ValueError:
        return 0


def _is_preorder(item: Any) -> bool:
    """True if this purchase is a Bandcamp pre-order.

    An item without the key isn't one: a payload that drops it must not take
    the sync down at the exact moment there is least to go on.
    """
    try:
        return bool(item.is_preorder)
    except KeyError, AttributeError:
        return False


def construct_bandcamp_url(item: Any) -> str | None:
    """Construct the public Bandcamp album URL from a BandcampItem.

    Tries direct `item_url` first, then composes from `url_hints` (which is
    documented in the bandcampsync source — see bandcamp.py). Returns None if
    we can't determine the URL.
    """
    if direct := getattr(item, "_data", {}).get("item_url"):
        return str(direct)

    hints = getattr(item, "_data", {}).get("url_hints")
    if not isinstance(hints, dict):
        return None

    slug = hints.get("slug")
    if not slug:
        return None
    item_type = hints.get("item_type", "album")

    if custom := hints.get("custom_domain"):
        return f"https://{custom}/{item_type}/{slug}"
    if subdomain := hints.get("subdomain"):
        return f"https://{subdomain}.bandcamp.com/{item_type}/{slug}"
    return None


@album_writes.protect("album_dir")
def write_sidecar_for_item(
    item: Any, album_dir: Path, *, prefer_item_url: bool = False, downloaded: bool = False
) -> bool:
    """Write or update the sidecar for a Bandcamp item at album_dir.

    If a sidecar already exists (typical after reconciliation has run), fills
    in the missing `bandcamp.item_id` / `band_id`. Otherwise creates a fresh
    sidecar for a brand-new download.

    `downloaded` records file provenance and is true only after the parent
    downloader succeeds. Linking an existing album must leave it false.

    `prefer_item_url`: normally we keep an existing sidecar's `store_url`
    (it's the canonical MB-derived URL). But when we matched the item to this
    album by *slug* — i.e. the existing URL and the item URL point at the same
    release under different subdomains — the item's URL is where the user
    actually purchased it, so we adopt it as the authoritative store_url.

    Returns True on success, False if the URL couldn't be reconstructed.
    """
    url = construct_bandcamp_url(item)
    if not url:
        log.warning(
            "could not construct Bandcamp URL for item %s — skipping sidecar",
            getattr(item, "item_id", "?"),
        )
        return False

    band_id_raw = getattr(item, "_data", {}).get("band_id")
    band_id = int(band_id_raw) if band_id_raw is not None else None
    item_id = int(item.item_id)
    is_private = bool(getattr(item, "_data", {}).get("is_private"))

    existing = sidecar_mod.read(album_dir)
    if existing is not None:
        # Reconciliation produced a sidecar earlier; fill in what's missing.
        merged_bandcamp = BandcampInfo(
            item_id=item_id,
            band_id=band_id
            if band_id is not None
            else (existing.bandcamp.band_id if existing.bandcamp else None),
            is_private=is_private,
        )
        # `replace`, not a fresh `Sidecar(...)` — anything not named here carries
        # through BY CONSTRUCTION (#263). Naming the fields to keep dropped the
        # two surrenders and `video_media` on every linked purchase.
        merged = replace(
            existing,
            # Keep the existing canonical URL, unless a slug match told us to
            # adopt the item's (purchase-authoritative) URL instead.
            store_url=url if prefer_item_url else (existing.store_url or url),
            bandcamp=merged_bandcamp,
            downloaded_at=existing.downloaded_at or datetime.now(UTC),
            bandcamp_downloaded=existing.bandcamp_downloaded or downloaded,
        )
        sidecar_mod.write(album_dir, merged)
        return True

    sc = Sidecar(
        store_url=url,
        bandcamp=BandcampInfo(item_id=item_id, band_id=band_id, is_private=is_private),
        downloaded_at=datetime.now(UTC),
        added_at=datetime.now(UTC),
        bandcamp_downloaded=downloaded,
    )
    sidecar_mod.write(album_dir, sc)
    return True


def _ambiguous_update(existing: Sidecar, item_ids: list[int]) -> Sidecar | None:
    """Propose the set of purchase ids this album *could* be — when several
    editions share one store URL and a title tiebreak couldn't separate them.

    Leaves `item_id` unset (we don't know which) but stores the candidates, so
    the scanner treats the album as resolved-enough (out of NEEDS_SYNC) rather
    than nagging forever. Only annotates an existing (reconciled) sidecar.
    """
    bc = existing.bandcamp
    if bc is not None and bc.item_id is not None:
        return None  # A completed link supersedes the backfill's earlier survey.
    merged_bc = BandcampInfo(
        item_id=None,
        band_id=bc.band_id if bc else None,
        is_private=bc.is_private if bc else False,
        candidate_item_ids=sorted({int(i) for i in item_ids}),
    )
    return replace(existing, bandcamp=merged_bc) if bc != merged_bc else None


def _norm_title(s: str) -> str:
    """Lowercase + keep only alphanumerics — for an EXACT compare between an
    album's title and a purchase title (the backfill's edition tiebreak, where a
    near-but-not-equal title must stay ambiguous rather than risk a mis-link).
    The looser subsequence match (`titles_match`) is used for the adoption
    auto-link + render-time suggestion instead."""
    return "".join(ch for ch in s.lower() if ch.isalnum())


def _album_title(album_dir: Path) -> str:
    """The album's tagged title (©alb) — the reliable title-match key for a
    tagged NEEDS_SYNC album. The enclosing folder name is deliberately ignored
    (arbitrary user naming, e.g. "Artist - Album"). Empty when there's no audio
    or no title tag, which simply matches no purchase."""
    for f in sorted(album_dir.iterdir()):
        if formats.is_supported(f):
            return formats.read_album_title(f) or ""
    return ""


def survey_album_links(music_dir: Path) -> _Survey:
    """One pass over music_dir → `({release slug: [unlinked albums]},
    [unlinked Bandcamp albums with no slug], {item_ids already linked})`.

    Built once per sync so the ignored-purchase backfill is O(albums + ignored)
    rather than re-scanning the whole library for every purchase.

    - The slug map holds only *unlinked* albums, so a backfill can only ever
      *fill in* a missing id — never hijack a correctly-linked album.
    - The slug-less list holds unlinked albums whose `store_url` is a Bandcamp
      URL but carries no `/album/` slug (an artist-root placeholder, e.g. a
      manual download with no precise URL anywhere). They can't match by slug,
      so the backfill links them in the title-fallback pass only.
    - The linked-id set lets the backfill skip a purchase that's already tied to
      a different album: two editions can share a store_url slug (a standard +
      a long-form edition whose MB release only carries the public page URL), so
      slug alone would otherwise attach the standard edition's purchase to the
      still-unlinked long-form album. Skipping already-linked purchases prevents
      that mis-link.
    """
    by_slug: dict[str, list[LinkCandidate]] = {}
    slugless: list[LinkCandidate] = []
    linked_ids: set[int] = set()
    skipped = _SkippedSidecars("backfill index")
    for f in music_dir.rglob(".harmonist.json"):
        try:
            sc = sidecar_mod.read(f.parent)
        except OSError, sidecar_mod.InvalidSidecarError:
            skipped.skip(f)
            continue
        if sc is None or not sc.store_url:
            continue
        if sc.bandcamp is not None and sc.bandcamp.item_id is not None:
            linked_ids.add(int(sc.bandcamp.item_id))
            continue  # already linked
        if slug := album_slug(sc.store_url):
            by_slug.setdefault(slug, []).append(LinkCandidate(f.parent, sc))
        elif is_bandcamp_url(sc.store_url):
            slugless.append(LinkCandidate(f.parent, sc))
    skipped.done()
    return by_slug, slugless, linked_ids


# bandcampsync ships no types, so _BCSyncer is Any; subclassing it is the
# whole point of this module.
class HarmonistSyncer(_BCSyncer):  # type: ignore[misc]
    """bandcampsync.Syncer subclass with download cap + sidecar capture.

    NOTE: when ``auto_run`` is true (the default), __init__ runs the sync
    eagerly (calls asyncio.run(self.sync_items()) before returning), as
    bandcampsync's own does. Our overrides hook into that flow: sync_items()
    pre-checks the cap, sync_item() post-writes the sidecar after each
    successful download.

    This is the adapter layer over bandcampsync: it takes our flat keyword
    args and assembles the ``BandcampSyncOptions`` the 0.8 ``Syncer`` wants,
    so the rest of Harmonist never imports bandcampsync's option model.
    ``dir_path`` is foolproofed (str or Path → Path) because bandcampsync's
    ``LocalMedia`` uses Path-only operations (`.iterdir()`, `/`).
    """

    show_id_file_warning: bool  # initialised by bandcampsync

    def __init__(
        self,
        *,
        cookies: str,
        dir_path: Path | str,
        media_format: str,
        max_downloads_per_sync: int,
        temp_dir_root: Path | None = None,
        ign_file_path: str | Path | None = None,
        ign_patterns: str = "",
        notify_url: str | None = None,
        progress_callback: Callable[[str], None] | None = None,
        position_callback: Callable[[int, int], None] | None = None,
        post_download_callback: Callable[[Path], None] | None = None,
        link_only: bool = False,
        auto_run: bool = True,
    ):
        self._max_downloads_per_sync = max_downloads_per_sync
        # Adopt mode: link on-disk matches + surrender the rest, download NOTHING.
        # Set while any album is still Needs Linking, so we never re-download a copy
        # of an album already on disk; downloads resume next sync (Needs Linking 0).
        self._link_only = link_only
        self._progress_callback = progress_callback
        # How far along the run is (#1260): the place of the purchase being
        # synced among this run's, then (0, 0) once they are all through.
        self._position_callback = position_callback
        self._position: tuple[int, int] | None = None
        # Called with the album dir after each successful download + sidecar
        # write. Used to auto-resolve the store URL against MusicBrainz so an
        # in-MB release skips NEEDS_MBID. Must never abort the sync.
        self._post_download_callback = post_download_callback
        # Count of albums actually downloaded this run (the sync runner reports
        # it). Set first because the whole sync can run inside __init__.
        self.new_items = 0
        # Genuinely-new albums NOT downloaded this run because the per-sync
        # download limit was reached — i.e. how many remain for the next sync.
        self.skipped_for_limit = 0
        # Pre-orders Bandcamp won't serve yet (reported by the sync runner, so a
        # skip that used to be silent is visible in the feed).
        self.deferred_preorders = 0
        # item_ids this run SAW but did not finish with — a skipped pre-order, a
        # purchase deferred by the download cap. The collection checkpoint must
        # not advance past any of them (#351); see _save_collection_checkpoint.
        self._unfinished: set[int] = set()
        # A deferred link is inconclusive even on a full sync. Keep both
        # sides out of later matching and surrender until a fresh pass.
        self._deferred_purchases: set[int] = set()
        self.deferred_albums: set[Path] = set()
        # Potential downloads accumulated this run (link mode: purchases we
        # couldn't confidently match and so didn't download). Swapped into the
        # module-level in-memory store at the end of the sync.
        self._pending_this_run: list[PendingPurchase] = []
        # Approved purchases this run took up (#1221), whose approval ends with
        # it, and the ones whose download it attempted and didn't get, which
        # stay approved for the next sync.
        self._settled: set[int] = set()
        self._not_downloaded: set[int] = set()
        # Adoption auto-link (link-only): unlinked artist-root albums indexed by
        # (bandcamp host, normalized title), + the ones consumed this run. Built
        # in sync_items; read in sync_item before a purchase is recorded pending.
        self._adopt_index: _AdoptIndex = {}
        self._adopt_consumed: set[Path] = set()
        self._prepared: _PreparedPurchase | None = None
        # The artist folder settled on for each purchase; see _path_for_purchase.
        self._artist_folders: dict[tuple[int, str], str] = {}
        options = BandcampSyncOptions(
            cookies=cookies,
            dir_path=Path(dir_path),
            media_format=media_format,
            temp_dir_root=temp_dir_root,
            ign_file_path=Path(ign_file_path) if ign_file_path is not None else None,
            ign_patterns=ign_patterns,
            notify_url=notify_url,
        )
        self._write_owner = album_writes.current()
        super().__init__(options, auto_run=False)
        # The parent asks its own LocalMedia where each purchase goes. Answer for
        # this one object, before the first sync, and leave the class alone.
        self._bandcampsync_path = self.local_media.get_path_for_purchase
        self.local_media.get_path_for_purchase = self._path_for_purchase
        if auto_run:
            asyncio.run(self.sync_items())
            self.notify()

    def _path_for_purchase(self, item: Any) -> Path:
        """bandcampsync's folder for a purchase, inside the artist's existing
        folder where there is one (#213).

        Settled once per purchase. The path is asked for again after the download,
        and has to be the one that was checked, reserved and written to even if
        the library's folders have changed since. Not once per name: an earlier
        purchase in this run can have created the folder.
        """
        path = Path(self._bandcampsync_path(item))
        wanted = path.parent.name
        key = (_item_id(item), wanted)
        if key not in self._artist_folders:
            self._artist_folders[key] = _artist_folder(wanted, _near_folders(path.parent))
        return path.parent.with_name(self._artist_folders[key]) / path.name

    def _save_collection_checkpoint(self) -> None:
        # A link-only sync downloads NOTHING, so it must not advance bandcampsync's
        # collection checkpoint. That checkpoint is the newest item's token, saved
        # regardless of what was downloaded — advancing it past purchases this sync
        # only *saw* (e.g. a brand-new purchase that arrived while the library
        # still had Needs-Sync links) makes the next full sync start past them and
        # skip them forever. Leave the state file as-is so the next sync starts
        # afresh and downloads them (obeying the per-sync cap).
        if self._link_only:
            log.info("link-only sync: not advancing the collection checkpoint")
            return
        if not self._unfinished:
            super()._save_collection_checkpoint()
            return
        # The parent checkpoints the newest purchase it paged, holding back only
        # for unreleased pre-orders — and the next sync stops paginating there.
        # A purchase this run deferred or blocked would drop below that line and
        # never be offered again (#351).
        #
        # Hand the parent a collection truncated to just past the OLDEST
        # unfinished purchase, so the checkpoint only ever covers finished work.
        # Truncate rather than write our own state file: dry-run, sync-error and
        # atomic-write handling stay the parent's, as does the file format.
        items = list(getattr(self.bandcamp, "collection_items", None) or [])
        if not items:
            items = list(getattr(self.bandcamp, "purchases", None) or [])
        # Bandcamp pages the collection newest → oldest, so the safe checkpoint
        # is the first purchase OLDER than the oldest unfinished one.
        cut = max(
            (i for i, it in enumerate(items) if _item_id(it) in self._unfinished),
            default=-1,
        )
        if cut < 0:
            super()._save_collection_checkpoint()  # unfinished, but none of them paged
            return
        safe = items[cut + 1 :]
        if not safe:
            # Nothing paged this run is safe to checkpoint. Leave the existing
            # one alone — it is older still, so it can only be conservative.
            log.info(
                "holding the collection checkpoint: %d purchase(s) left unfinished, "
                "the oldest of them being the oldest purchase paged this sync",
                len(self._unfinished),
            )
            audit.record("checkpoint.hold", held_for=_item_id(items[cut]), covers="-")
            return
        original = self.bandcamp.collection_items
        self.bandcamp.collection_items = safe
        try:
            super()._save_collection_checkpoint()
        finally:
            self.bandcamp.collection_items = original
        log.info(
            "holding the collection checkpoint at purchase %s: %d newer purchase(s) "
            "left unfinished this sync and must stay re-pageable",
            _item_id(safe[0]),
            len(self._unfinished),
        )
        audit.record("checkpoint.hold", held_for=_item_id(items[cut]), covers=_item_id(safe[0]))

    async def sync_items(self) -> None:
        if background.stopping():
            self._unfinished.update(_item_id(item) for item in self.bandcamp.purchases)
            return
        # Seed dedup from the in-memory library index FIRST: any purchase whose
        # item_id is already recorded on disk has been downloaded, so never
        # re-fetch it — even if ignores.txt is stale/lost. Exact id match, no disk
        # reads (the scan already read every sidecar). In-memory only.
        self.ignores.ids |= library_index.item_ids()
        # One disk pass → (slug map, artist-root/slugless albums, linked ids),
        # shared by the ignored-backfill and the adoption auto-link below.
        media_dir = getattr(self.local_media, "media_dir", None)
        survey = survey_album_links(Path(media_dir)) if media_dir else ({}, [], set())
        # Link already-downloaded (ignored) purchases to their on-disk albums
        # BEFORE the parent loop — bandcampsync skips ignored items, so their
        # sidecar would otherwise never get its item_id filled in.
        self._adopt_consumed.clear()
        self._backfill_ignored_purchases(survey)
        # Adoption (link-only): index unlinked artist-root albums so sync_item can
        # confidently auto-link a purchase (same Bandcamp subdomain + title) rather
        # than surfacing it as a potential download.
        self._adopt_index = self._build_adopt_index(survey[1]) if self._link_only else {}
        # The download limit is enforced per item in sync_item (download up to
        # the cap, defer the rest to the next sync) rather than aborting here.
        await super().sync_items()
        self._publish_pending()

    def _publish_pending(self) -> None:
        # Swap this run's potential downloads into the in-memory store atomically.
        # Full syncs can also leave purchases pending when a destination is blocked.
        # The approvals this run took up end in the same swap.
        pending_downloads.replace_all(self._pending_this_run, settled=self._settled)

    async def run_async(self, jobs: background.Jobs) -> None:
        """Bound bandcampsync's blocking hooks without its private event loop.

        The dependency's constructor and sync_item are synchronous even though
        sync_items is async. The application owns this loop and awaits native
        provider evidence before each bounded item hook. Its synchronous
        post-download hook joins an async continuation while retaining the
        item's reservation: this is the intentional dependency adapter boundary.
        """
        if background.stopping():
            self._unfinished.update(_item_id(item) for item in self.bandcamp.purchases)
            return
        self.ignores.ids |= library_index.item_ids()

        def prepare() -> None:
            media_dir = getattr(self.local_media, "media_dir", None)
            survey = survey_album_links(Path(media_dir)) if media_dir else ({}, [], set())
            self._adopt_consumed.clear()
            self._backfill_ignored_purchases(survey)
            self._adopt_index = self._build_adopt_index(survey[1]) if self._link_only else {}

        await jobs.io.run(prepare)
        items = await jobs.io.run(self._select_items_to_sync)
        for position, item in enumerate(items):
            if background.stopping():
                self._unfinished.update(_item_id(value) for value in items[position:])
                break
            prepared: dict[str, list[str] | mb_lookup.MBError] = {}
            url = construct_bandcamp_url(item)
            if url:
                matches = library_index.purchase_matches(url)
                for copy in matches.copies:
                    mbid = copy.mb_release_id
                    if copy.same_host or mbid is None or mbid in prepared:
                        continue
                    try:
                        prepared[mbid] = await jobs.read(
                            partial(mb_cache.fetch_release_urls_async, mbid, jobs.store)
                        )
                    except mb_lookup.MBError as error:
                        prepared[mbid] = error
                self._prepared = _PreparedPurchase(matches, prepared)

            self._position = (position + 1, len(items))

            async def process(item: Any = item) -> None:
                await jobs.io.run(partial(self.sync_item, item))

            try:
                operation = asyncio.create_task(jobs.complete(process))
                cancelled = False
                while True:
                    try:
                        await asyncio.shield(operation)
                        break
                    except asyncio.CancelledError:
                        if operation.cancelled():
                            raise
                        # A synchronous upstream callback still owns this item.
                        # Keep its evidence and sync status until it has returned.
                        cancelled = True
                if cancelled:
                    raise asyncio.CancelledError
            finally:
                self._prepared = None
        self._position = None
        if self._position_callback:
            with contextlib.suppress(Exception):
                self._position_callback(0, 0)
        # On a worker: ending an approval writes to activity.db (#1243).
        await jobs.io.run(self._publish_pending)

        def finish() -> None:
            if self.show_id_file_warning and not self.sync_ignore_file:
                log.warning(
                    "Some downloads use bandcamp_item_id.txt while %s tracks purchases",
                    self.ign_file_path,
                )
            self._log_sync_error_summary()
            self._save_collection_checkpoint()
            self.notify()

        await jobs.io.run(finish)

    def _defer_links(self, *items: Any) -> None:
        ids = {_item_id(item) for item in items}
        self._unfinished.update(ids)
        self._deferred_purchases.update(ids)

    def _check_matches(self, expected: PurchaseMatches) -> None:
        # A disappearing candidate is just as significant as a new one.
        # A URL correction during the lookup must not trigger a download.
        current = library_index.purchase_matches(expected.url)
        if current != expected:
            self.deferred_albums.update(expected.folders() | current.folders())
            raise _LinkChangedError("library changed while checking cross-listings")

    def _check_link(self, album: LinkCandidate, title: str | None = None) -> None:
        path = album.album_dir
        if (
            path in self.deferred_albums
            or sidecar_mod.read(path) != album.sidecar
            or (title is not None and _album_title(path) != title)
        ):
            self.deferred_albums.add(path)
            raise _LinkChangedError(f"{path} changed before linking")

    @contextlib.contextmanager
    def _link_action(self, album: LinkCandidate, title: str | None = None) -> Iterator[None]:
        # Discard stale proposals before excluding an editor. Check again
        # under admission, including the tag when it decided the match.
        self._check_link(album)
        try:
            reservation = self._write_owner.reserve([album.album_dir], interactive=False)
        except album_writes.Busy:
            self.deferred_albums.add(album.album_dir)
            raise
        with reservation.executing(), activity_store.action():
            self._check_link(album, title)
            yield

    def _backfill_ignored_purchases(self, survey: _Survey) -> None:
        """Link already-downloaded (ignored) purchases to their on-disk albums.

        bandcampsync's loop skips ignored items before `sync_item` runs, so an
        album downloaded once (now ignored) can otherwise never get its item_id
        — it stays stuck in NEEDS_SYNC forever. Linking metadata is independent
        of downloading, so we do it here.

        Two phases:
          1. per store-URL slug (`_resolve_slug_group`): a clean 1:1 links
             directly; several editions sharing one store URL are separated by a
             title tiebreak; an unbreakable tie is recorded as an *ambiguous*
             link (candidate ids) so it leaves NEEDS_SYNC rather than nagging.
          2. title fallback: an album still unlinked (its store_url matched no
             purchase, e.g. the long-form edition whose MB-recorded URL is the
             *public* page but whose actual purchase has its own URL) is linked
             by a unique exact-title match against the remaining unmatched
             purchases — across the URL mismatch.
        """
        by_slug, slugless, linked_ids = survey
        stuck_total = sum(len(v) for v in by_slug.values()) + len(slugless)
        if not by_slug and not slugless:
            return

        # Candidate purchases: ignored (so sync_item skips them) and not already
        # linked to some album (the guard against attaching a standard edition's
        # purchase to an unlinked sibling that shares a slug).
        candidates: list[Any] = []
        ignored_total = 0
        for item in self.bandcamp.purchases:
            if not self.ignores.is_ignored(item):
                continue  # non-ignored items are handled by sync_item's own path
            ignored_total += 1
            item_id_raw = getattr(item, "item_id", None)
            if item_id_raw is not None and int(item_id_raw) in linked_ids:
                continue
            candidates.append(item)

        purchases_by_slug: dict[str, list[Any]] = {}
        for item in candidates:
            slug = album_slug(construct_bandcamp_url(item))
            if slug:
                purchases_by_slug.setdefault(slug, []).append(item)

        # Phase 1: per store-URL slug.
        consumed: set[int] = set()
        linked = 0
        ambiguous = 0
        unlinked: list[LinkCandidate] = []  # albums to try by title in phase 2
        for slug, albums in background.items(by_slug.items()):
            purchases = purchases_by_slug.get(slug, [])
            if not purchases:
                unlinked.extend(albums)  # slug matched no purchase
                continue
            g_linked, g_ambiguous, g_unlinked = self._resolve_slug_group(
                albums, purchases, consumed
            )
            linked += g_linked
            ambiguous += g_ambiguous
            unlinked.extend(g_unlinked)

        # Slug-less albums (artist-root placeholder store_url) can't match by
        # slug — they only ever link by title, so add them straight to phase 2.
        unlinked.extend(slugless)

        # Phase 2: title fallback across the URL mismatch. Index the still-
        # unmatched purchases by normalized title; link an album to the one
        # whose title uniquely matches its tagged ©alb title (not the folder).
        title_index: dict[str, list[Any]] = {}
        for p in candidates:
            if int(p.item_id) in consumed:
                continue
            title_index.setdefault(_norm_title(getattr(p, "item_title", "")), []).append(p)
        title_linked = 0
        for album in background.items(unlinked):
            album_dir = album.album_dir
            title = _album_title(album_dir)
            avail = [
                p for p in title_index.get(_norm_title(title), []) if int(p.item_id) not in consumed
            ]
            # Dropping a deferred purchase could turn a tie into a false
            # unique title match. Reconsider the whole tie together.
            if any(_item_id(p) in self._deferred_purchases for p in avail):
                self._defer_links(*avail)
                self.deferred_albums.add(album_dir)
                continue
            if len(avail) == 1:
                # Capture the album's store_url (its tagged release's URL) BEFORE
                # linking — _link adopts the purchase URL (prefer_item_url=True).
                store_url = album.sidecar.store_url
                purchase_url = construct_bandcamp_url(avail[0])
                if not self._link(album, avail[0], title):
                    continue
                self._adopt_consumed.add(album_dir)
                consumed.add(int(avail[0].item_id))
                title_linked += 1
                # A slug-bearing store_url that fell to the title pass had a real
                # /album/ URL that didn't match the purchase — a possible mis-tag
                # (or a correctly-tagged edition whose MB URL is the shared public
                # page; we can't tell without comparing tracklists). Warn so it's
                # reviewable. A slug-LESS store_url (artist-root placeholder) has
                # no precise URL to disagree with, so there's nothing to flag.
                if store_url and album_slug(store_url):
                    log.warning(
                        "Linked %r to a purchase by title (item_id=%s). Possible mis-tag: "
                        "the tagged release's store URL (%s) differs from the matched "
                        "purchase URL (%s) — this can be a correctly-tagged release whose "
                        "MB URL is the shared public page, or the wrong release.",
                        album_dir.name,
                        getattr(avail[0], "item_id", "?"),
                        store_url or "?",
                        purchase_url or "?",
                    )

        log.info(
            "Backfill: %d purchase(s) loaded (%d ignored); %d unlinked album(s) on disk; "
            "linked %d by URL + %d by title, marked %d ambiguous",
            len(self.bandcamp.purchases),
            ignored_total,
            stuck_total,
            linked,
            title_linked,
            ambiguous,
        )

    def _resolve_slug_group(
        self, albums: list[LinkCandidate], purchases: list[Any], consumed: set[int]
    ) -> tuple[int, int, list[LinkCandidate]]:
        """Link the on-disk `albums` and `purchases` that all share one store-URL
        slug. Records linked purchase ids into `consumed`. Returns
        (linked, ambiguous, still_unlinked) — the last being albums that couldn't
        be resolved AND had no leftover purchase to mark ambiguous, so the caller
        retries them by title.

        - 1 album + 1 purchase → link directly (unambiguous).
        - otherwise → pair by an exact normalized title match (the album's
          tagged ©alb title vs the purchase title); link unique winners, then a
          final 1-album/1-purchase remainder by elimination.
        - leftover purchases the title couldn't separate → ambiguous (store the
          candidate ids). No leftover purchase → return the album for phase 2.
        """
        purchases = list(purchases)

        def _take(album: LinkCandidate, item: Any, title: str | None = None) -> bool:
            if not self._link(album, item, title):
                # Neither elimination nor the later title pass can spend a
                # purchase on the assumption this pairing succeeded.
                self._defer_links(*purchases)
                self.deferred_albums.update(a.album_dir for a in albums)
                return False
            consumed.add(int(item.item_id))
            purchases.remove(item)
            return True

        if len(albums) == 1 and len(purchases) == 1:
            return (int(_take(albums[0], purchases[0])), 0, [])

        linked = 0
        unpaired: list[tuple[LinkCandidate, str]] = []
        for album in albums:
            title = _album_title(album.album_dir)
            key = _norm_title(title)
            matches = [p for p in purchases if _norm_title(getattr(p, "item_title", "")) == key]
            if len(matches) == 1:
                if not _take(album, matches[0], title):
                    return (linked, 0, [])
                linked += 1
            else:
                unpaired.append((album, title))

        # Elimination: a lone album + lone purchase left over must be each other.
        if len(unpaired) == 1 and len(purchases) == 1:
            album, title = unpaired[0]
            return (linked + _take(album, purchases[0], title), 0, [])

        # No purchase left for this slug → hand the unpaired albums to phase 2.
        candidates = [p for p in purchases if getattr(p, "item_id", None) is not None]
        cand_ids = [int(p.item_id) for p in candidates]
        if not cand_ids:
            return (linked, 0, [album for album, _ in unpaired])

        # Leftover purchases the title couldn't separate → ambiguous.
        cand_desc = ", ".join(
            f"{int(p.item_id)} ({getattr(p, 'item_title', '?')})" for p in candidates
        )
        ambiguous = 0
        for album, title in unpaired:
            album_dir = album.album_dir
            try:
                updated = _ambiguous_update(album.sidecar, cand_ids)
                if updated is None:
                    self._check_link(album, title)
                    continue  # The same candidates may recur on every full sync.
                with self._link_action(album, title):
                    sidecar_mod.write(album_dir, updated)
                    ambiguous += 1
                    log.warning(
                        "Ambiguous Bandcamp link for %r: could be item_id %s — "
                        "%d releases share this store URL and the title didn't "
                        "single one out. Stored all candidates; left out of Needs Linking.",
                        album_dir.name,
                        cand_desc,
                        len(cand_ids),
                    )
            except album_writes.Busy, _LinkChangedError:
                self._defer_links(*candidates)
            except Exception:
                # Per-album boundary: report the failure and continue the pass.
                log.exception("could not mark %s ambiguous", album_dir.name)
        return (linked, ambiguous, [])

    def _build_adopt_index(self, slugless: list[LinkCandidate]) -> _AdoptIndex:
        """Index unlinked artist-root albums by Bandcamp host → [(title, album)].
        These have a Bandcamp store_url but no `/album/` slug — MB's release lacked
        a Bandcamp URL, so reconcile kept the `©cmt` artist page — so they can't
        match a purchase by slug. But the host IS the artist page, so within it we
        match the `©alb` title against the purchase title by word-subsequence
        (`titles_match`). Reading titles for just this (small) set is cheap."""
        index: _AdoptIndex = {}
        for album in slugless:
            host = (urlparse(album.sidecar.store_url or "").hostname or "").lower()
            if not host:
                continue
            index.setdefault(host, []).append((_album_title(album.album_dir), album))
        return index

    def _adopt_link(self, item: Any, url: str) -> bool:
        """Confidently auto-link a purchase to an unlinked artist-root album: same
        Bandcamp subdomain (its store_url host) AND a matching title, uniquely.
        Title match is word-subsequence (`titles_match`) — loose is fine, since
        we're only comparing within one artist's page. Links it (adopting the full
        purchase URL) so it never becomes a potential download; the manual fallback
        handles anything less certain. Returns True if linked."""
        host = (urlparse(url).hostname or "").lower()
        ptitle = title_words(getattr(item, "item_title", ""))
        if not host or not ptitle:
            return False
        avail = [
            (title, album)
            for title, album in self._adopt_index.get(host, [])
            if album.album_dir not in self._adopt_consumed
            and titles_match(ptitle, title_words(title))
        ]
        if len(avail) != 1:
            return False  # 0 = no confident match; ≥2 = ambiguous → manual review
        title, album = avail[0]
        return self._adopt_link_at(album, title, item)

    def _adopt_link_at(self, album: LinkCandidate, disk_title: str, item: Any) -> bool:
        album_dir = album.album_dir
        # One action scope, so the sidecar audit this write produces (which
        # records item_id=None->N — the Bandcamp id) attaches to the entry below
        # as its "what changed" (#97). Without it that row has no action_id and
        # can only be found via the Technical detail toggle.
        with self._link_action(album, disk_title):
            if write_sidecar_for_item(item, album_dir, prefer_item_url=True):
                self._adopt_consumed.add(album_dir)
                # Show BOTH titles when they differ (the match was by
                # word-subsequence, e.g. MB "…" vs Bandcamp "… EP") so a loose
                # auto-link is auditable.
                purchase_title = str(getattr(item, "item_title", "?"))
                matched = (
                    f" → on-disk “{disk_title}”"
                    if disk_title and disk_title != purchase_title
                    else ""
                )
                activity.record(
                    f"Needs Linking → Library (auto-linked to Bandcamp purchase "
                    f"{getattr(item, 'item_id', '?')} by artist + title{matched})",
                    album_id=sidecar_mod.album_id_for(album_dir),
                    album_label=f"{getattr(item, 'band_name', '?')} — {purchase_title}",
                )
            if not self.ignores.is_ignored(item):
                self.ignores.add(item)
        return True

    def _link(self, album: LinkCandidate, item: Any, title: str | None) -> bool:
        album_dir = album.album_dir
        try:
            # Scoped so the sidecar audit (item_id=None->N, i.e. the Bandcamp id)
            # attaches to the activity entry as its "what changed" (#97).
            with self._link_action(album, title):
                if write_sidecar_for_item(item, album_dir, prefer_item_url=True):
                    # A linked album leaves Needs Linking for the Library. Record the
                    # transition in the Activity feed (and server log).
                    activity.record(
                        f"Needs Linking → Library (linked to Bandcamp purchase "
                        f"{getattr(item, 'item_id', '?')})",
                        album_id=sidecar_mod.album_id_for(album_dir),
                        album_label=(
                            f"{getattr(item, 'band_name', '?')} — "
                            f"{getattr(item, 'item_title', '?')}"
                        ),
                    )
                    return True
        except (album_writes.Busy, _LinkChangedError) as error:
            log.info("Deferring backfill for purchase %s: %s", _item_id(item), error)
        except Exception as e:
            log.warning(
                "could not backfill ignored purchase %s: %s",
                getattr(item, "item_id", "?"),
                e,
            )
        self._defer_links(item)
        self.deferred_albums.add(album_dir)
        return False

    def _copies_of_release(
        self, url: str, copies: tuple[library_index.SlugCopy, ...]
    ) -> tuple[list[library_index.SlugCopy], list[library_index.SlugCopy]]:
        """Split the albums sharing `url`'s slug into `(this release, lookalikes)`.

        A Bandcamp slug is minted per release *within one page*, so on the same
        host a shared slug IS shared identity. Across hosts it is not, and it
        used to be treated as though it were: Zero 7's `/album/home` and The
        Gathering's `/album/home` are different records by different artists, and
        owning one made Harmonist skip the other's purchase — never downloading
        an album the user had paid for, and saying nothing (#425).

        Cross-listings are real, though — one release under both a label page and
        an artist page is common enough that dropping the match would re-download
        dozens of albums — so a cross-host resemblance is *confirmed*, not
        guessed: MusicBrainz has to say the album's release carries the
        purchase's URL too. That is the same authority `_link_unmatched_by_
        release_urls` already links on, and unlike a slug it distinguishes two
        artists who chose the same title.

        One MB call per unconfirmed cross-host candidate, served from the cache
        when it is fresh, and paid at most once per purchase: a confirmed copy
        ends with the purchase in `ignores.txt`, which short-circuits this
        before the next sync gets here.
        """
        this_release: list[library_index.SlugCopy] = []
        lookalikes: list[library_index.SlugCopy] = []
        for copy in copies:
            if copy.same_host or self._is_cross_listing(copy, url):
                this_release.append(copy)
            else:
                lookalikes.append(copy)
        return this_release, lookalikes

    def _is_cross_listing(self, copy: library_index.SlugCopy, url: str) -> bool:
        """Whether MusicBrainz says `copy`'s release is also sold at `url`.

        Compared as host AND slug, because the slug alone is what could not be
        trusted in the first place. An album with no release, or a lookup that
        fails, is not confirmed — the honest answer when the authority cannot be
        reached is "I don't know", which sends the purchase to the user rather
        than acting on a resemblance.
        """
        if copy.mb_release_id is None:
            return False
        try:
            if self._prepared is None:
                known = mb_cache.fetch_release_urls(copy.mb_release_id)
            else:
                answer = self._prepared.urls[copy.mb_release_id]
                if isinstance(answer, mb_lookup.MBError):
                    raise answer
                known = answer
        except mb_lookup.MBError as e:
            log.warning(
                "could not ask MusicBrainz whether %s is also sold at %s: %s",
                copy.mb_release_id,
                url,
                e,
            )
            return False
        slug, host = album_slug(url), store_host(url)
        return any(album_slug(u) == slug and store_host(u) == host for u in known)

    def sync_item(self, item: Any, encoding: str | None = None) -> bool:
        # Upstream's concurrent mode uses run_in_executor, which does not copy
        # contextvars. Bind the app's owner explicitly on that worker too.
        with album_writes.using(self._write_owner):
            item_id = _item_id(item)
            # Read once, for the whole of this purchase: a Download pressed
            # once it is under way is for the next sync (#1221).
            approved = pending_downloads.is_approved(item_id)
            try:
                synced = self._sync_purchase(item, encoding, approved=approved)
            except (album_writes.Busy, _LinkChangedError) as error:
                self._defer_links(item)
                log.info("Deferring purchase %s: %s", item_id, error)
                return False
            if approved and self._took_up(item_id, synced=synced):
                self._settled.add(item_id)
            return synced

    def _took_up(self, item_id: int, *, synced: bool) -> bool:
        """Whether this run is done with an approved purchase, so its approval
        ends (#1221): it downloaded it, or found there was nothing to download —
        already on disk, ignored, or its folder taken by other files, which
        lists it again to be decided. One it deferred (a pre-order, a busy
        folder, a stop) or failed to download is still to be fetched."""
        if synced:
            return True
        blocked = any(p.item_id == item_id for p in self._pending_this_run)
        deferred = item_id in self._unfinished and not blocked
        return not deferred and item_id not in self._not_downloaded

    def _sync_purchase(self, item: Any, encoding: str | None, *, approved: bool) -> bool:
        if background.stopping():
            # Leave the collection checkpoint behind every unaccepted purchase,
            # just as for a download deferred by the cap. The next sync retries.
            self._unfinished.add(_item_id(item))
            return False
        # Never let a progress callback failure abort the sync.
        if self._position_callback and self._position:
            with contextlib.suppress(Exception):
                self._position_callback(*self._position)
        if self._progress_callback:
            label = f"{getattr(item, 'band_name', '?')} / {getattr(item, 'item_title', '?')}"
            with contextlib.suppress(Exception):
                self._progress_callback(label)

        # Select from the in-memory index. Only open the selected sidecar
        # when checking a concrete match.
        url = construct_bandcamp_url(item)
        # Albums that share this purchase's slug, split into the ones that really
        # are its release and the ones that only look like it (#425). Computed
        # once — both the link short-circuit and the dedup backstop below ask the
        # same question, and the answer can cost a MusicBrainz call.
        this_release: list[library_index.SlugCopy] = []
        lookalikes: list[library_index.SlugCopy] = []
        matches = None
        if url:
            # Exact-URL match first; fall back to a slug match on another
            # subdomain, which is the same release only where MusicBrainz
            # confirms the cross-listing. The fallback adopts the item's URL as
            # the new store_url.
            if self._prepared is None:
                matches = library_index.purchase_matches(url)
            else:
                matches = self._prepared.matches
                self._check_matches(matches)
            existing = matches.exact
            if existing is None:
                this_release, lookalikes = self._copies_of_release(url, matches.copies)
                unlinked = [c for c in this_release if not c.linked]
                # 0 = nothing to link; 2+ = which one is the user's call.
                existing = unlinked[0] if len(unlinked) == 1 else None
            if existing is not None:
                return self._sync_existing(existing, item, matches)

        return self._sync_new(item, encoding, matches, this_release, lookalikes, approved=approved)

    def _sync_existing(self, album: LinkCandidate, item: Any, matches: PurchaseMatches) -> bool:
        # A full sync revisits already-linked purchases. Reserving a folder
        # just to discover that fact excludes Apply through publication (#1226).
        try:
            if album.linked:
                self._check_link(album)
            else:
                self._link_existing(album, item, matches)
        except OSError, sidecar_mod.InvalidSidecarError:
            # An unreadable sidecar is never evidence of a missing link (#104).
            log.exception(
                "could not read the sidecar at %s while linking Bandcamp "
                "purchase %s — leaving it untouched",
                album.album_dir,
                getattr(item, "item_id", "?"),
            )
            self.deferred_albums.add(album.album_dir)
            self._defer_links(item)
            return False
        # The ignore file belongs to the sync. Its append has no deduplication.
        if not self.ignores.is_ignored(item):
            self.ignores.add(item)
        return False  # didn't download (already on disk)

    def _link_existing(self, album: LinkCandidate, item: Any, matches: PurchaseMatches) -> None:
        existing_dir = album.album_dir
        with self._link_action(album):
            # The selected folder can be unchanged while a second copy
            # makes the slug match ambiguous.
            self._check_matches(matches)
            by_slug = matches.exact is None
            try:
                if write_sidecar_for_item(item, existing_dir, prefer_item_url=by_slug):
                    activity.record(
                        f"{getattr(item, 'band_name', '?')} — "
                        f"{getattr(item, 'item_title', '?')}: Needs Linking → Library "
                        f"(linked to Bandcamp purchase {getattr(item, 'item_id', '?')}"
                        f"{' by slug' if by_slug else ''})"
                    )
            except Exception:
                log.exception(
                    "could not fill in pre-existing sidecar for %s",
                    getattr(item, "item_id", "?"),
                )

    def _sync_new(
        self,
        item: Any,
        encoding: str | None,
        matches: PurchaseMatches | None,
        this_release: list[library_index.SlugCopy],
        lookalikes: list[library_index.SlugCopy],
        *,
        approved: bool,
    ) -> bool:
        # Dedup backstop (BOTH modes): this item wasn't matched by the narrow
        # short-circuit (exact-URL, or a unique unlinked copy), but the release may
        # still be on disk under a different subdomain (label vs artist page, same
        # slug, confirmed on MusicBrainz) or linked to a different purchase-id (a
        # cross-listing). If it is, do NOT re-download — ignore so it doesn't churn.
        url = matches.url if matches else None
        if matches and this_release and not self.ignores.is_ignored(item):
            self._check_matches(matches)
            for copy in this_release:
                log.info(
                    "already on disk: item_id=%s url=%s at %s (linked=%s) — skipping download",
                    getattr(item, "item_id", "?"),
                    url,
                    copy.album_dir,
                    copy.linked,
                )
            self.ignores.add(item)
            return False

        item_id_int = int(getattr(item, "item_id", 0) or 0)

        # Adopt mode: this purchase is genuinely unmatched (none of item_id / exact
        # URL / slug found it on disk). Don't auto-download — that's the duplicate
        # risk by construction. Record it as a POTENTIAL DOWNLOAD for the user to
        # resolve (Download / Match to an existing album / Don't download), and
        # download nothing this run — UNLESS the user already chose Download for it
        # (approved), in which case fall through and fetch it.
        # Adoption auto-link: before surfacing a potential download, try a
        # confident match to an unlinked artist-root album (same Bandcamp
        # subdomain + title). If it links, the album leaves Needs Linking for the
        # Library and this purchase is done — no download, no card.
        if self._link_only and not approved and url and self._adopt_link(item, url):
            return False

        # Something on disk shares this purchase's slug on another Bandcamp page,
        # and MusicBrainz did not confirm the two are one release (#425). Both
        # automatic answers are wrong here: downloading risks a duplicate of an
        # album already owned, and skipping is how an unrelated purchase went
        # missing without a word. So neither — ignores.txt is left alone (a
        # decision recorded there would be permanent and invisible) and the
        # purchase goes to the inbox as a potential download, where Download /
        # Match to an existing album / Don't download are all one press away.
        if url and lookalikes and not approved and not self.ignores.is_ignored(item):
            log.warning(
                "%s — %s (purchase %s) shares a Bandcamp slug with %s, which is on a "
                "different Bandcamp page and is not the same MusicBrainz release: "
                "not downloading it and not skipping it — decide from the inbox",
                getattr(item, "band_name", "?"),
                getattr(item, "item_title", "?"),
                getattr(item, "item_id", "?"),
                ", ".join(str(c.album_dir.name) for c in lookalikes),
            )
            # Undecided, so the checkpoint must stay behind it or the next sync
            # stops before it and the decision can never be acted on (#988).
            self._unfinished.add(item_id_int)
            self._pending_this_run.append(
                PendingPurchase(
                    item_id=item_id_int,
                    band=str(getattr(item, "band_name", "") or "?"),
                    title=str(getattr(item, "item_title", "") or "?"),
                    url=url,
                    fmt=encoding or str(getattr(self, "media_format", "?")),
                )
            )
            return False

        if self._link_only and not approved:
            self._pending_this_run.append(
                PendingPurchase(
                    item_id=int(getattr(item, "item_id", 0) or 0),
                    band=str(getattr(item, "band_name", "") or "?"),
                    title=str(getattr(item, "item_title", "") or "?"),
                    url=url or "",
                    fmt=encoding or str(getattr(self, "media_format", "?")),
                )
            )
            return False

        # Preserve the downloader's skip decisions without reserving a folder
        # for a purchase that cannot download (#1226).
        if getattr(item, "hidden", False) and self.skip_hidden:
            return False
        ignored = self.ignores.is_ignored(item)
        preorder = _is_preorder(item)
        eligible = not ignored and not preorder
        if eligible and item_id_int in self.local_media.media:
            return False

        # Check before even the cap's upstream is_locally_downloaded call: it
        # treats a DIFFERENT purchase's marker as already downloaded (#703).
        # Neither an explicit Download nor an upstream duplicate-name suffix
        # authorises writing into an occupied destination.
        local_path = self.local_media.get_path_for_purchase(item)
        if eligible and not self._can_download_to(item, local_path, encoding):
            return False

        # Per-sync download limit: once we've downloaded the cap this run, defer
        # the rest to the next sync (don't mark them ignored, so they retry).
        # Only a genuinely new item counts as deferred. An explicitly approved
        # (user clicked Download) item bypasses the cap.
        if (
            eligible
            and not approved
            and self.new_items >= self._max_downloads_per_sync
            and not self.local_media.is_locally_downloaded(item, local_path)
        ):
            self.skipped_for_limit += 1
            # Deferred, not declined — the checkpoint must stay behind it or
            # "run Sync again" can never reach it (#351).
            self._unfinished.add(item_id_int)
            return False

        destinations = [local_path]
        if self.local_media.is_path_used_by_other_item(item, local_path):
            separate = SimpleNamespace(
                item_id=item.item_id,
                band_name=item.band_name,
                item_title=item.item_title,
                folder_suffix=f" [{item.item_id}]",
            )
            destinations.append(self.local_media.get_path_for_purchase(separate))

        # Both checks need the path bandcampsync would have used.
        if ignored:
            if not self.show_id_file_warning and self.local_media.is_locally_downloaded(
                item, destinations[-1]
            ):
                self.show_id_file_warning = True
            return False
        if preorder:
            self._note_preorder_deferral(item, destinations[-1])
            return False

        try:
            return album_writes.run(
                destinations,
                lambda: self._download(item, encoding, destinations),
                interactive=False,
            )
        except album_writes.Busy as error:
            self._unfinished.add(item_id_int)
            log.info("Deferring purchase %s: %s", item_id_int, error)
            return False

    def _download(self, item: Any, encoding: str | None, destinations: list[Path]) -> bool:
        with activity_store.action():
            result, linked = self._download_complete(item, encoding, destinations)
        if linked:
            # Tagging remains its own History action, while the same resource
            # reservation spans both outcomes and their inventory publication.
            self._run_post_download(self.local_media.get_path_for_purchase(item))
        return result

    def _download_complete(
        self, item: Any, encoding: str | None, destinations: list[Path]
    ) -> tuple[bool, bool]:
        # Recheck after waiting for capacity; a newly occupied destination may
        # not be overwritten under the earlier empty-folder observation.
        if (
            not self.ignores.is_ignored(item)
            and not _is_preorder(item)
            and _item_id(item) not in self.local_media.media
            and not all(self._can_download_to(item, path, encoding) for path in destinations)
        ):
            return False, False
        # Detect a case-collision BEFORE the download creates the folder (after,
        # the dir exists and the check can't see it). Only logged if we actually
        # download — see below.
        collided = _case_collision(destinations[-1].parent)
        result = bool(super().sync_item(item, encoding))
        linked = False
        # The parent gives the item a "Title [id]" folder during this call when
        # the ignore file lists another purchase under its name (#983).
        local_path = self.local_media.get_path_for_purchase(item)
        if not result:
            self._not_downloaded.add(_item_id(item))
            self._note_preorder_deferral(item, local_path)
        if result:
            self.new_items += 1
            # Mint the album's id NOW, before the sidecar exists, so these audit
            # rows can be attached to it. `write_sidecar_for_item` below writes a
            # sidecar with no MBID, and sidecar.write's identity normalisation
            # adopts this same registry UUID as `temp_uid` — so the download rows
            # and the album's later history share one id (#33).
            album_id = id_registry.get_or_mint(local_path)
            if collided is not None:
                audit.record(
                    "case_collision",
                    album_id=album_id,
                    item_id=getattr(item, "item_id", "?"),
                    created=local_path.parent,
                    existing=collided,
                )
            audit.record(
                "download",
                album_id=album_id,
                item_id=getattr(item, "item_id", "?"),
                fmt=encoding or getattr(self, "media_format", "?"),
                # Bandcamp's spelling, which the folder needn't have (#213).
                artist=getattr(item, "band_name", "?"),
                path=local_path,
            )
            try:
                linked = write_sidecar_for_item(item, local_path, downloaded=True)
            except Exception as e:
                log.warning(
                    "post-download sidecar write failed for item %s: %s",
                    getattr(item, "item_id", "?"),
                    e,
                )
        return result, linked

    def _can_download_to(self, item: Any, destination: Path, encoding: str | None) -> bool:
        """Allow only an absent or empty destination; skip an exact owned copy.

        Everything else is deferred visibly, before bandcampsync can mistake a
        different purchase for a local copy or overwrite unmarked files. Check
        both ownership records: disagreement or an unreadable record cannot
        establish identity. This reads only the destination, never the library.
        """
        item_id = _item_id(item)
        failure: Exception | None = None
        reason = "the folder contains files with no confirmed Bandcamp purchase"
        try:
            try:
                destination.lstat()
            except FileNotFoundError:
                return True
            entries = set(destination.iterdir())
            if not entries:
                return True
            owned_ids: set[int] = set()
            marker = destination / LocalMedia.ITEM_INDEX_FILENAME
            if marker in entries:
                owned_ids.add(int(marker.read_text(encoding="utf-8").strip()))
            existing = sidecar_mod.read(destination)
            if existing and existing.bandcamp and existing.bandcamp.item_id is not None:
                owned_ids.add(existing.bandcamp.item_id)
            if owned_ids == {item_id}:
                return False  # Already owned; do not rewrite files or the sidecar.
            if owned_ids:
                reason = "the folder identifies another Bandcamp purchase: " + ", ".join(
                    str(i) for i in sorted(owned_ids)
                )
        except (
            OSError,
            ValueError,
            sidecar_mod.InvalidSidecarError,
            sidecar_mod.UnsupportedSchemaVersionError,
        ) as e:
            failure = e
            reason = f"the destination could not be checked: {e}"

        # ERROR is mirrored into Activity. Keep the purchase above the collection
        # checkpoint and in the Inbox; a later approval still runs this guard.
        log.error(
            "Download blocked for %s — %s (purchase %s) at %s: %s. "
            "Resolve the destination conflict, then retry Download from the Inbox.",
            item.band_name,
            item.item_title,
            item_id,
            destination,
            reason,
            exc_info=failure,
        )
        self._unfinished.add(item_id)
        self._pending_this_run.append(
            PendingPurchase(
                item_id=item_id,
                band=str(item.band_name),
                title=str(item.item_title),
                url=construct_bandcamp_url(item) or "",
                fmt=encoding or str(self.media_format),
            )
        )
        return False

    def _note_preorder_deferral(self, item: Any, local_path: Path) -> None:
        """Record a purchase the parent skipped because it is an unreleased
        pre-order — the one skip that is genuinely *owed* rather than declined.

        bandcampsync returns a bare False for it (`sync.py`: `if item.is_preorder`)
        and says so at INFO on the `sync` logger, which `_configure_logging` pins
        to WARNING — so today the skip reaches neither the log nor the feed. Mark
        it unfinished so the collection checkpoint stays behind it and the next
        sync can retry (#351), and count it so the sync's closing line can say a
        purchase is still owed.

        Guarded against the parent's *earlier* exits: an ignored, hidden or
        already-downloaded purchase also returns False, for its own good reasons,
        and is finished business — holding the checkpoint for one would pin it
        there for good.
        """
        if not _is_preorder(item):
            return
        if (
            self.ignores.is_ignored(item)
            or getattr(item, "hidden", False)
            or self.local_media.is_locally_downloaded(item, local_path)
        ):
            return
        self._unfinished.add(_item_id(item))
        self.deferred_preorders += 1
        log.info(
            "pre-order not downloadable yet: %s / %s (item_id=%s) — the next sync retries it",
            getattr(item, "band_name", "?"),
            getattr(item, "item_title", "?"),
            _item_id(item),
        )

    def _run_post_download(self, album_dir: Path) -> None:
        """Invoke the post-download hook (MB auto-resolve). Never aborts sync."""
        if self._post_download_callback is None:
            return
        # One action scope PER ITEM, not per sync run (#84): a sync that fetches
        # ten albums must yield ten separately revertible actions, not one blob.
        with contextlib.suppress(Exception), activity_store.action():
            self._post_download_callback(album_dir)

    def unmatched_purchases(self) -> list[tuple[int, str, str]]:
        """Purchases that linked to NO on-disk album this sync — their item_id
        appears in no sidecar. Returns ``(item_id, url, label)`` triples; callers
        cross-reference these against unlinked on-disk albums (to link via a
        release's MB Bandcamp URLs, or spot mis-tags by release group).
        Best-effort: returns [] on any trouble."""
        media_dir = getattr(self.local_media, "media_dir", None)
        if not media_dir:
            return []
        linked: set[int] = set()
        # A skip here INFLATES the unmatched set (the album's item_id is missing
        # from `linked`), so its purchase looks unlinked to mis-tag detection and
        # relink — the opposite direction to the index passes, same root cause.
        skipped = _SkippedSidecars("unmatched-purchase scan")
        for f in Path(media_dir).rglob(".harmonist.json"):
            try:
                sc = sidecar_mod.read(f.parent)
            except OSError, sidecar_mod.InvalidSidecarError:
                skipped.skip(f)
                continue
            if sc and sc.bandcamp and sc.bandcamp.item_id is not None:
                linked.add(int(sc.bandcamp.item_id))
        skipped.done()
        out: list[tuple[int, str, str]] = []
        for item in self.bandcamp.purchases:
            try:
                iid = int(item.item_id)
            except TypeError, ValueError:
                continue
            if iid in linked or iid in self._deferred_purchases:
                continue
            url = construct_bandcamp_url(item)
            if url:
                label = f"{getattr(item, 'band_name', '?')} / {getattr(item, 'item_title', '?')}"
                out.append((iid, url, label))
        return out

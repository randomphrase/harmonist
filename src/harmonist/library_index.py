"""Authoritative in-memory index of the library's sidecars + the dedup indexes
derived from them: ``item_id``, exact ``store_url``, and release ``slug``.

This is the single source for sync-time dedup / linking WITHOUT re-reading sidecars
from disk — the library scan already read every ``.harmonist.json``, so a paged
sync should never sweep the disk again per purchase.

**Kept current in ONE place, not sprinkled through the codebase:**
  - ``reset_from(albums)`` — authoritative full rebuild after each scan
    (self-healing: any drift from a missed update is corrected here);
  - ``upsert`` / ``remove`` — hooked into the sidecar **write / delete choke
    point**, so every link, demote, tag, download and reconcile keeps the indexes
    current with no per-call-site bookkeeping.

Module-global (same pattern as ``live_counts``), guarded by a lock because the
sync runs on a background thread.
"""

from __future__ import annotations

import threading
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from . import library_titles
from .models import Album, Sidecar
from .url_recovery import album_slug, store_host

_lock = threading.Lock()
_sidecars: dict[Path, Sidecar] = {}
_by_item_id: dict[int, Path] = {}
_by_url: dict[str, Path] = {}
_by_slug: dict[str, set[Path]] = {}


@dataclass(frozen=True)
class LinkCandidate:
    """Keep the sidecar that matched with its path until the write (#1233)."""

    album_dir: Path
    sidecar: Sidecar

    @property
    def linked(self) -> bool:
        bc = self.sidecar.bandcamp
        return bc is not None and bc.item_id is not None


@dataclass(frozen=True)
class SlugCopy(LinkCandidate):
    """An on-disk album sharing a purchase URL's release slug."""

    #: On the same Bandcamp host as the URL asked about — the case where the
    #: shared slug IS shared identity.
    same_host: bool

    @property
    def mb_release_id(self) -> str | None:
        return self.sidecar.mb_release_id


@dataclass(frozen=True)
class PurchaseMatches:
    """One exact URL or the copies to check for cross-listing, from one lookup."""

    url: str
    exact: LinkCandidate | None = None
    copies: tuple[SlugCopy, ...] = ()

    def folders(self) -> set[Path]:
        return {self.exact.album_dir} if self.exact else {c.album_dir for c in self.copies}


def _index(album_dir: Path, sc: Sidecar) -> None:
    """Add sc's index entries. Caller holds the lock and has stored the sidecar."""
    if sc.bandcamp is not None and sc.bandcamp.item_id is not None:
        _by_item_id[int(sc.bandcamp.item_id)] = album_dir
    if sc.store_url:
        _by_url[sc.store_url] = album_dir
        if slug := album_slug(sc.store_url):
            _by_slug.setdefault(slug, set()).add(album_dir)


def _deindex(album_dir: Path, sc: Sidecar) -> None:
    """Remove sc's index entries. Caller holds the lock."""
    if (
        sc.bandcamp is not None
        and sc.bandcamp.item_id is not None
        and _by_item_id.get(int(sc.bandcamp.item_id)) == album_dir
    ):
        _by_item_id.pop(int(sc.bandcamp.item_id), None)
    if sc.store_url:
        if _by_url.get(sc.store_url) == album_dir:
            _by_url.pop(sc.store_url, None)
        if (slug := album_slug(sc.store_url)) and slug in _by_slug:
            _by_slug[slug].discard(album_dir)
            if not _by_slug[slug]:
                del _by_slug[slug]


def _clear_locked() -> None:
    _sidecars.clear()
    _by_item_id.clear()
    _by_url.clear()
    _by_slug.clear()


# ----- the single update points -----


def reset_from(albums: Iterable[Album]) -> None:
    """Rebuild the whole index from a fresh scan — authoritative + self-healing."""
    with _lock:
        _clear_locked()
        for a in albums:
            if a.sidecar is not None:
                _sidecars[a.path] = a.sidecar
                _index(a.path, a.sidecar)


def upsert(album_dir: Path, sc: Sidecar) -> None:
    """Index a written sidecar (hooked at ``sidecar.write`` — the one write point)."""
    with _lock:
        old = _sidecars.get(album_dir)
        if old is not None:
            _deindex(album_dir, old)
        _sidecars[album_dir] = sc
        _index(album_dir, sc)
    library_titles.upsert(album_dir, sc)


def remove(album_dir: Path) -> None:
    """Drop a deleted sidecar (hooked at the sidecar delete point)."""
    with _lock:
        old = _sidecars.pop(album_dir, None)
        if old is not None:
            _deindex(album_dir, old)
    library_titles.upsert(album_dir, None)


def clear() -> None:
    """Drop everything (e.g. erase-sidecars before the rescan refills it)."""
    with _lock:
        _clear_locked()
    library_titles.reset_from([])


# ----- lookups (zero disk) -----


def item_ids() -> set[int]:
    """Every linked purchase id on disk — the dedup seed."""
    with _lock:
        return set(_by_item_id)


def purchase_matches(url: str) -> PurchaseMatches:
    """Keep the path and the evidence that selected it together (#1233).

    A path alone would let a later read silently substitute a different
    release during an awaited MusicBrainz lookup.
    """
    with _lock:
        folder = _by_url.get(url)
        if folder is not None:
            return PurchaseMatches(url, exact=LinkCandidate(folder, _sidecars[folder]))
        return PurchaseMatches(url, copies=tuple(_slug_copies(url)))


def _slug_copies(url: str) -> list[SlugCopy]:
    """Every on-disk album sharing the slug. Caller holds the index lock.

    Facts, not a verdict (#425). A shared slug on the SAME Bandcamp host is the
    same release — that is what a slug is. On a different host it is only a
    lookalike until something authoritative says otherwise, and this index holds
    nothing that could say so, so it reports the host and the release id and
    leaves the judgement to the caller (`bandcamp_hook` makes it).
    """
    slug = album_slug(url)
    if slug is None:
        return []
    host = store_host(url)
    out: list[SlugCopy] = []
    for folder in sorted(_by_slug.get(slug, set())):
        sc = _sidecars[folder]
        out.append(SlugCopy(folder, sc, same_host=bool(host and store_host(sc.store_url) == host)))
    return out

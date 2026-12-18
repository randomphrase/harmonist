"""Authoritative in-memory index of the library's sidecars + the dedup indexes
derived from them: ``item_id``, exact ``store_url``, and release ``slug``.

This is the single source for sync-time dedup / linking WITHOUT re-reading sidecars
from disk — the library scan already read every ``.harmonist.json``, so a paged
sync should never sweep the disk again per purchase.

**Kept current in ONE place, not sprinkled through the codebase:**
  - ``prepare`` and ``publish`` — authoritative full rebuild after each scan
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
from dataclasses import dataclass, field
from pathlib import Path

from . import library_titles
from .models import Album, Sidecar
from .url_recovery import album_slug, store_host

_lock = threading.Lock()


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


@dataclass
class Index:
    """A detached scan result until published, then mutable under the index lock."""

    sidecars: dict[Path, Sidecar] = field(default_factory=dict)
    by_item_id: dict[int, Path] = field(default_factory=dict)
    by_url: dict[str, Path] = field(default_factory=dict)
    by_slug: dict[str, set[Path]] = field(default_factory=dict)

    def add(self, album_dir: Path, sc: Sidecar) -> None:
        self.sidecars[album_dir] = sc
        if sc.bandcamp is not None and sc.bandcamp.item_id is not None:
            self.by_item_id[int(sc.bandcamp.item_id)] = album_dir
        if sc.store_url:
            self.by_url[sc.store_url] = album_dir
            if slug := album_slug(sc.store_url):
                self.by_slug.setdefault(slug, set()).add(album_dir)

    def remove(self, album_dir: Path) -> None:
        sc = self.sidecars.pop(album_dir, None)
        if sc is None:
            return
        if (
            sc.bandcamp is not None
            and sc.bandcamp.item_id is not None
            and self.by_item_id.get(int(sc.bandcamp.item_id)) == album_dir
        ):
            self.by_item_id.pop(int(sc.bandcamp.item_id))
        if sc.store_url:
            if self.by_url.get(sc.store_url) == album_dir:
                self.by_url.pop(sc.store_url)
            if (slug := album_slug(sc.store_url)) and slug in self.by_slug:
                self.by_slug[slug].discard(album_dir)
                if not self.by_slug[slug]:
                    del self.by_slug[slug]


_current = Index()


def prepare(albums: Iterable[Album]) -> Index:
    """Build without excluding lookups or writes to the current index."""
    index = Index()
    for album in albums:
        if album.sidecar is not None:
            index.add(album.path, album.sidecar)
    return index


def publish(index: Index) -> Index:
    """Return the previous tables so the caller can release them outside its lock."""
    global _current
    with _lock:
        previous, _current = _current, index
        return previous


def reset_from(albums: Iterable[Album]) -> None:
    """Rebuild the whole index from a fresh scan — authoritative + self-healing."""
    publish(prepare(albums))


def upsert(album_dir: Path, sc: Sidecar) -> None:
    """Index a written sidecar (hooked at ``sidecar.write`` — the one write point)."""
    with _lock:
        _current.remove(album_dir)
        _current.add(album_dir, sc)
    library_titles.upsert(album_dir, sc)


def remove(album_dir: Path) -> None:
    """Drop a deleted sidecar (hooked at the sidecar delete point)."""
    with _lock:
        _current.remove(album_dir)
    library_titles.upsert(album_dir, None)


def clear() -> None:
    """Drop everything (e.g. erase-sidecars before the rescan refills it)."""
    reset_from(())
    library_titles.reset_from([])


# ----- lookups (zero disk) -----


def item_ids() -> set[int]:
    """Every linked purchase id on disk — the dedup seed."""
    with _lock:
        return set(_current.by_item_id)


def purchase_matches(url: str) -> PurchaseMatches:
    """Keep the path and the evidence that selected it together (#1233).

    A path alone would let a later read silently substitute a different
    release during an awaited MusicBrainz lookup.
    """
    with _lock:
        folder = _current.by_url.get(url)
        if folder is not None:
            return PurchaseMatches(url, exact=LinkCandidate(folder, _current.sidecars[folder]))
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
    for folder in sorted(_current.by_slug.get(slug, set())):
        sc = _current.sidecars[folder]
        out.append(SlugCopy(folder, sc, same_host=bool(host and store_host(sc.store_url) == host)))
    return out

"""Predict Navidrome's local artist picture lookup from one library scan.

See navidrome v0.66.0 core/artwork/{resolve,folders_artist}.go. The scan
records directory entries, including links. Only the NFO identifies the
intended picture. Testing a search with or without an album needs no I/O.
"""

from __future__ import annotations

import hashlib
import logging
import os
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path
from stat import S_ISLNK, S_ISREG
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from .artist_nfo import Inventory, Profile
    from .artists import Artist
    from .models import Album

log = logging.getLogger(__name__)
INACCESSIBLE = "Inaccessible artwork"
AMBIGUOUS = "Ambiguous artwork"
DISRUPTS = "Disrupts artist artwork"
Source = Literal["artist.*", "album/artist.*", "image-folder", "external"]
IMAGE_TYPES = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".avif")


@dataclass(frozen=True)
class Lookup:
    artist_image_folder: Path | None = None
    artist_art_priority: tuple[Source, ...] = ("artist.*", "album/artist.*", "external")

    def __post_init__(self) -> None:
        folder = self.artist_image_folder
        if folder is not None and (folder.anchor or ".." in folder.parts):
            raise ValueError("artist_image_folder must be relative to the music library")
        if "image-folder" in self.artist_art_priority and folder is None:
            raise ValueError("image-folder needs an artist_image_folder")
        if not self.artist_art_priority:
            raise ValueError("artist_art_priority needs at least one source")

    def candidate(self, folder: Path, name: str) -> bool:
        """Only artist patterns and the configured image folder need indexing."""
        named = folder == self.artist_image_folder and "image-folder" in self.artist_art_priority
        return (named or name.lower().startswith("artist.")) and name.lower().endswith(IMAGE_TYPES)


DEFAULT = Lookup()


@dataclass(frozen=True)
class Pictures:
    """Library-relative entries and their file identities. A link and its
    target are the same picture, even when their names have nothing in common."""

    lookup: Lookup = DEFAULT
    root: Path = Path(".")
    files: dict[Path, tuple[int, int] | None] = field(default_factory=dict)
    links: dict[Path, Path] = field(default_factory=dict)

    def refresh(self, changed: Iterable[Path]) -> Pictures:
        changed = set(changed)
        entries = {p for p in changed if self.lookup.candidate(p.parent, p.name)}
        entries.update(link for link, target in self.links.items() if target in changed)
        if not entries:
            return self
        files, links = self.files.copy(), self.links.copy()
        for entry in entries:
            files.pop(entry, None)
            links.pop(entry, None)
            try:
                path = self.root / entry
                info = path.lstat()
                if S_ISLNK(info.st_mode):
                    target = path.resolve()
                    if not target.is_relative_to(self.root):
                        files[entry] = None  # Never inspect an out-of-library target.
                        continue
                    links[entry] = target.relative_to(self.root)
                    info = target.stat()
            except FileNotFoundError:
                continue  # Removed, or a dangling link whose target may turn up later.
            except OSError as exc:
                log.warning("Could not check Navidrome artist picture %s: %s", entry, exc)
                files[entry] = None
                continue
            if S_ISREG(info.st_mode):
                files[entry] = (info.st_dev, info.st_ino)
        return Pictures(self.lookup, self.root, files, links)

    @cached_property
    def folders(self) -> dict[Path, list[Path]]:
        result: dict[Path, list[Path]] = defaultdict(list)
        for path in sorted(self.files):
            if path.name.lower().startswith("artist."):
                result[path.parent].append(path)
        return result

    @cached_property
    def named(self) -> dict[str, list[Path]]:
        result: dict[str, list[Path]] = defaultdict(list)
        for path in sorted(self.files):
            if path.parent == self.lookup.artist_image_folder:
                result[path.stem.casefold()].append(path)
        return result


@dataclass(frozen=True)
class Finding:
    label: str
    reason: str
    pictures: tuple[Path, ...]
    search: tuple[Path, ...]
    albums: tuple[tuple[Album, Path], ...]
    # Only an album whose exclusion restores the picture earns a badge.
    restored: dict[str, Path] = field(default_factory=dict)
    # Where Navidrome finds the picture, possibly above the search start.
    destinations: dict[str, Path] = field(default_factory=dict)
    ignored: bool = False

    def evidence(self, key: str, inventory: Inventory) -> str:
        """Scope a dismissal to this search, independent of album sort order,
        unrelated tags, display names and edits to the explanation."""
        pictures = inventory.pictures
        inputs = (
            key,
            pictures.lookup.artist_art_priority,
            pictures.lookup.artist_image_folder,
            sorted((p.path, p.image_version) for p in inventory.by_key[key]),
            self.label == AMBIGUOUS,
            sorted((path, pictures.files.get(path)) for path in self.pictures),
            self.search,
            sorted((path, sorted(a.folders)) for a, path in self.albums),
            sorted((path, self.restored[a.id]) for a, path in self.albums if a.id in self.restored),
        )
        return hashlib.sha256(repr(inputs).encode()).hexdigest()


def _search(roots: Sequence[Path]) -> tuple[Path, ...]:
    if not roots:
        return ()
    start = Path(os.path.commonpath(roots))
    if all(root == start for root in roots):
        if not start.parts:
            return ()  # A single root at the library top has no parent inside it.
        start = start.parent
    return (start, *start.parents[:2])


def _names(artist: Artist) -> set[str]:
    # Navidrome reads names from tags, which can differ from the NFO.
    return {
        c.name.casefold()
        for album in artist.albums
        for c in album.artist_credits
        if c.mbid == artist.key
    }


@dataclass(frozen=True)
class _Hit:
    paths: tuple[Path, ...] = ()
    ambiguous_name: bool = False

    def matches(self, pictures: Pictures, profile: Profile) -> bool:
        return (
            bool(self.paths)
            and not self.ambiguous_name
            and all(pictures.files[path] == profile.image_identity for path in self.paths)
        )


def _hit(
    pictures: Pictures,
    artist: Artist,
    albums: Sequence[Album],
    search: Sequence[Path],
    root: Path,
    shared: set[str],
) -> _Hit:
    """First local source with evidence. Never pick between competing pictures."""
    for source in pictures.lookup.artist_art_priority:
        if source == "artist.*":
            for directory in search:
                # The artist-folder glob is literal about case. The album
                # fallback, by contrast, lowercases the scanned filenames.
                matches = tuple(
                    p for p in pictures.folders.get(directory, ()) if p.name.startswith("artist.")
                )
                if matches:
                    return _Hit(matches)
        elif source == "album/artist.*":
            paths = tuple(
                path
                for album in albums
                for folder in album.folders
                for path in pictures.folders.get(folder.relative_to(root), ())
            )
            if paths:
                return _Hit(paths)
        elif source == "image-folder":
            if ids := pictures.named.get(artist.key):
                return _Hit(tuple(ids))
            names = _names(artist)
            if paths := tuple(p for name in sorted(names) for p in pictures.named.get(name, ())):
                return _Hit(paths, len(names) != 1 or bool(names & shared))
    return _Hit()


def findings(
    index: Collection[Artist],
    inventory: Inventory,
    root: Path,
    *,
    only: str | None = None,
    ignored: Mapping[str, str] | None = None,
) -> dict[str, Finding]:
    """Use the whole Library even on a page for one artist or album."""
    if not inventory.identities_complete:
        return {}
    shared: set[str] = set()
    if "image-folder" in inventory.pictures.lookup.artist_art_priority:
        counts = Counter(name for a in index for name in _names(a))
        shared = {name for name, count in counts.items() if count > 1}
    results = {}
    for artist in index:
        key = artist.key
        if only is not None and only != key:
            continue
        if result := _finding(artist, inventory, root, shared):
            if ignored and key in ignored and ignored[key] == result.evidence(key, inventory):
                result = replace(result, ignored=True)
            results[key] = result
    return results


def _finding(artist: Artist, inventory: Inventory, root: Path, shared: set[str]) -> Finding | None:
    profiles = inventory.by_key.get(artist.key, ())
    if not profiles or any(p.image_error for p in profiles):
        return None
    pictures = inventory.pictures
    intended = tuple(
        p.image_path.relative_to(pictures.root) for p in profiles if p.image_path is not None
    )
    if not intended:
        return None
    if not artist.mbid:
        return Finding(AMBIGUOUS, "The NFO has no MusicBrainz artist ID.", intended, (), ())
    if len(profiles) != 1:
        return Finding(
            AMBIGUOUS, "Several NFOs share this MusicBrainz artist ID.", intended, (), ()
        )
    if not artist.albums:
        return None  # No credited artist for Navidrome to look up.
    profile = profiles[0]
    albums = [a for a in artist.albums if len(a.artist_credits) == 1]
    roots = tuple((a, Path(os.path.commonpath(a.folders)).relative_to(root)) for a in albums)
    priority = pictures.lookup.artist_art_priority
    search = _search([folder for _, folder in roots]) if "artist.*" in priority else ()
    hit = _hit(pictures, artist, albums, search, root, shared)
    if hit.matches(pictures, profile):
        return None

    def ambiguous(reason: str, paths: Sequence[Path]) -> Finding:
        return Finding(AMBIGUOUS, reason, tuple(dict.fromkeys((*intended, *paths))), search, roots)

    if hit.ambiguous_name:
        return ambiguous(
            "The image filename does not identify a unique artist in the tags.", hit.paths
        )
    if hit.paths:
        if any(pictures.files[p] is None for p in hit.paths):
            return ambiguous(
                "A matching picture could not be verified inside the library.", hit.paths
            )
        return ambiguous("The first matching location contains different artwork.", hit.paths)
    # An explicit thumb chooses a picture. Without one, the order in which
    # Harmonist displays several artist.* files cannot settle the user's intent.
    if not profile.image_ref:
        beside = pictures.folders.get(profile.path.parent.relative_to(root), [])
        if len(beside) > 1 and not _Hit(tuple(beside)).matches(pictures, profile):
            return ambiguous("Several artist pictures sit beside the NFO.", beside)
    if not albums:
        return Finding(
            INACCESSIBLE,
            "Navidrome skips collaborations when looking for artist artwork. "
            "This artist has no solo albums.",
            intended,
            (),
            (),
        )

    # Only removing an extreme in path-component order can change the
    # common ancestor (or leave a single distinct root). At most two retries
    # even for a discography of thousands. With no hit, removing an album
    # cannot add an album-folder or image-folder match.
    restored: dict[str, Path] = {}
    destinations: dict[str, Path] = {}
    if len(roots) > 1 and "artist.*" in priority:
        ordered = sorted(roots, key=lambda pair: pair[1].parts)
        for omitted, source in (ordered[0], ordered[-1]):
            remaining = [(a, path) for a, path in roots if a is not omitted]
            start = _search([path for _, path in remaining])
            if start and start != search:
                retry = _hit(pictures, artist, [a for a, _ in remaining], start, root, shared)
                if retry.matches(pictures, profile):
                    restored[omitted.id] = start[0]
                    # Only artist.* can become a new hit here. All files in
                    # this hit are in one folder and identify the same picture.
                    target = retry.paths[0].parent
                    if not target.is_relative_to(source):
                        destinations[omitted.id] = target
    elif len(roots) == 1 and "artist.*" in priority:
        # A lone album cannot disrupt another album's lookup. Check whether
        # placing it directly below the picture would let Navidrome find it.
        album, source = roots[0]
        target = intended[0].parent
        if not target.is_relative_to(source):
            retry = _hit(pictures, artist, albums, (target,), root, shared)
            if retry.matches(pictures, profile):
                destinations[album.id] = target

    if "artist.*" not in priority:
        reason = "Navidrome’s configured search skips the artist folder."
    elif not intended[0].name.startswith("artist."):
        reason = "The picture’s filename does not match artist.*."
    elif len(roots) > 1:
        reason = "Navidrome can’t find the artist artwork with the albums in their current folders."
    elif not search:
        reason = "The album is at the library root. Its parent is outside the library."
    else:
        reason = "The picture is outside the folders Navidrome checks for this album."
    return Finding(INACCESSIBLE, reason, intended, search, roots, restored, destinations)

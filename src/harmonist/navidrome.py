"""Predict Navidrome's local artist picture lookup from one library scan.

See navidrome v0.66.0 core/artwork/{resolve,folders_artist}.go. The scan
records directory entries, including links. Only the NFO identifies the
intended picture. Testing a search with or without a group of albums needs no I/O.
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
MISSING = "Missing artwork"
DISRUPTS = "Disrupts artist artwork"
_JOINT_ONLY = (
    "Navidrome skips collaborations when looking for artist artwork. "
    "This artist has no solo albums."
)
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
                log.warning("Could not check Navidrome artist artwork %s: %s", entry, exc)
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
class Placement:
    """These albums belong together under the folder with the picture.

    A search start records where the remaining albums find it. A lone album
    can have a suggested folder but no remaining search and hence no badge.
    """

    albums: tuple[Album, ...]
    folder: Path | None
    start: Path | None = None


@dataclass(frozen=True)
class Finding:
    label: str
    reason: str
    pictures: tuple[Path, ...]
    search: tuple[Path, ...]
    albums: tuple[tuple[Album, Path], ...]
    placements: tuple[Placement, ...] = ()
    ignored: bool = False

    @cached_property
    def restored(self) -> dict[str, Path]:
        """Badge one verified group. Combining alternatives would badge
        albums that need to stay in place for the other solution to work."""
        if len(self.placements) != 1:
            return {}
        (group,) = self.placements
        if group.start is None:
            return {}
        return {album.id: group.start for album in group.albums}

    def evidence(self, key: str, inventory: Inventory, root: Path) -> str:
        """Scope a dismissal to this search, independent of album sort order,
        unrelated tags, display names and where the library is mounted.

        The picture paths below are already library-relative. Use the scan's
        file stamp since the browser's image_version includes the full path.
        """
        pictures = inventory.pictures
        inputs = (
            key,
            pictures.lookup.artist_art_priority,
            pictures.lookup.artist_image_folder,
            sorted(p.image_stamp for p in inventory.by_key.get(key, ())),
            self.label == AMBIGUOUS,
            sorted((path, pictures.files.get(path)) for path in self.pictures),
            self.search,
            sorted(
                (path, sorted(f.relative_to(root) for f in a.folders)) for a, path in self.albums
            ),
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


def _artist_hit(pictures: Pictures, search: Sequence[Path]) -> _Hit:
    for directory in search:
        # The artist-folder glob is literal about case. The album fallback,
        # by contrast, lowercases the scanned filenames.
        matches = tuple(
            p for p in pictures.folders.get(directory, ()) if p.name.startswith("artist.")
        )
        if matches:
            return _Hit(matches)
    return _Hit()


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
            hit = _artist_hit(pictures, search)
            if hit.paths:
                return hit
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
    include_missing: bool = False,
) -> dict[str, Finding]:
    """Use the whole Library even on a page for one artist or album.
    Only the artist page explains the absence of optional local artwork.
    """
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
        if result := _finding(artist, inventory, root, shared, include_missing=include_missing):
            if ignored and key in ignored and ignored[key] == result.evidence(key, inventory, root):
                result = replace(result, ignored=True)
            results[key] = result
    return results


def _placements(
    roots: tuple[tuple[Album, Path], ...],
    pictures: Pictures,
    profile: Profile,
) -> tuple[Placement, ...]:
    """Only artist.* can become a new hit by excluding albums. Keep every
    album under each possible picture folder and test that group together.
    This also covers links to the picture, without trying subsets of albums.
    """
    if "artist.*" not in pictures.lookup.artist_art_priority:
        return ()
    if len(roots) == 1:
        album, source = roots[0]
        assert profile.image_path is not None
        target = profile.image_path.relative_to(pictures.root).parent
        if not target.is_relative_to(source) and _artist_hit(pictures, (target,)).matches(
            pictures, profile
        ):
            return (Placement((album,), target),)
        return ()

    inside: dict[Path, list[Path]] = defaultdict(list)
    for _, path in roots:
        for folder in (path, *path.parents):
            if folder in pictures.folders:
                inside[folder].append(path)

    # Prefer the solution that leaves the most albums in place. In a tie
    # between different groups there's no unique set to badge. Two albums
    # with a link on each side can still offer either single move.
    choices: list[Placement] = []
    for folder, kept in sorted(inside.items(), key=lambda pair: -len(pair[1])):
        count = len(roots) - len(kept)
        if not count:
            continue
        if choices and count > len(choices[0].albums):
            break
        search = _search(kept)
        retry = _artist_hit(pictures, search)
        if not retry.matches(pictures, profile) or retry.paths[0].parent != folder:
            continue
        if choices and count > 1:
            return ()
        outside = [(a, path) for a, path in roots if not path.is_relative_to(folder)]
        # An album folder can contain other albums. Omitting it still
        # explains the miss, but it cannot be moved inside itself.
        destination = None if any(folder.is_relative_to(path) for _, path in outside) else folder
        choices.append(Placement(tuple(a for a, _ in outside), destination, search[0]))
    return tuple(choices)


def _missing_reason(
    lookup: Lookup, search: tuple[Path, ...], albums: Sequence[Album]
) -> str | None:
    """Describe the actual lookup. A parent directory needn't be named after the artist."""
    priority = lookup.artist_art_priority
    if albums and "artist.*" in priority:
        if search and search[0].parts:
            return f"Navidrome can’t find artist artwork such as artist.jpg in “{search[0]}”."
        if len(albums) == 1:
            return (
                "This album has no artist folder above it in the library. "
                "Navidrome can’t find local artist artwork."
            )
        return (
            "These albums have no shared folder below the library root. "
            "Navidrome can’t find local artist artwork."
        )
    if "image-folder" in priority:
        return (
            "Navidrome can’t find artist artwork named for this artist or their MusicBrainz ID "
            f"in “{lookup.artist_image_folder}”."
        )
    if "album/artist.*" in priority or "artist.*" in priority:
        if not albums:
            return _JOINT_ONLY
        return "Navidrome can’t find artist artwork such as artist.jpg in the album folders."
    return None  # External-only configurations have no local lookup to diagnose.


def _finding(
    artist: Artist, inventory: Inventory, root: Path, shared: set[str], *, include_missing: bool
) -> Finding | None:
    profiles = inventory.by_key.get(artist.key, ())
    if any(p.image_error for p in profiles):
        return None
    pictures = inventory.pictures
    intended = tuple(
        p.image_path.relative_to(pictures.root) for p in profiles if p.image_path is not None
    )
    if not intended and (not include_missing or not artist.mbid or len(profiles) > 1):
        return None
    if not artist.mbid:
        return Finding(AMBIGUOUS, "The NFO has no MusicBrainz artist ID.", intended, (), ())
    if len(profiles) > 1:
        return Finding(
            AMBIGUOUS, "Several NFOs share this MusicBrainz artist ID.", intended, (), ()
        )
    if not artist.albums:
        return None  # No credited artist for Navidrome to look up.
    albums = [a for a in artist.albums if len(a.artist_credits) == 1]
    roots = tuple((a, Path(os.path.commonpath(a.folders)).relative_to(root)) for a in albums)
    priority = pictures.lookup.artist_art_priority
    search = _search([folder for _, folder in roots]) if "artist.*" in priority else ()
    hit = _hit(pictures, artist, albums, search, root, shared)
    if not intended:
        # Without an identified picture we can establish a miss, never
        # ownership of a file or responsibility for moving the search.
        if hit.paths:
            return None
        reason = _missing_reason(pictures.lookup, search, albums)
        return Finding(MISSING, reason, (), search, roots) if reason else None
    profile = profiles[0]
    if hit.matches(pictures, profile):
        return None

    def ambiguous(reason: str, paths: Sequence[Path]) -> Finding:
        return Finding(AMBIGUOUS, reason, tuple(dict.fromkeys((*intended, *paths))), search, roots)

    if hit.ambiguous_name:
        return ambiguous(
            "The artist artwork filename does not identify a unique artist in the tags.", hit.paths
        )
    if hit.paths:
        if any(pictures.files[p] is None for p in hit.paths):
            return ambiguous(
                "Harmonist couldn’t verify the matching artist artwork inside the library.",
                hit.paths,
            )
        return ambiguous(
            "The first matching location contains different artist artwork.", hit.paths
        )
    # An explicit thumb chooses a picture. Without one, the order in which
    # Harmonist displays several artist.* files cannot settle the user's intent.
    if not profile.image_ref:
        beside = pictures.folders.get(profile.path.parent.relative_to(root), [])
        if len(beside) > 1 and not _Hit(tuple(beside)).matches(pictures, profile):
            return ambiguous("Several artist artwork files sit beside the NFO.", beside)
    if not albums:
        return Finding(INACCESSIBLE, _JOINT_ONLY, intended, (), ())

    placements = _placements(roots, pictures, profile)
    if "artist.*" not in priority:
        reason = "Navidrome’s configured search skips the artist folder."
    elif not intended[0].name.startswith("artist."):
        reason = "The artist artwork filename does not match artist.*."
    elif len(roots) > 1:
        reason = "Navidrome can’t find the artist artwork with the albums in their current folders."
    elif not search:
        reason = "The album is at the library root. Its parent is outside the library."
    else:
        reason = "The artist artwork is outside the folders Navidrome checks for this album."
    return Finding(INACCESSIBLE, reason, intended, search, roots, placements)

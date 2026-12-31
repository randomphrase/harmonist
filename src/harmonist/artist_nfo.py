"""Read-only Kodi/Jellyfin artist enrichment, associated by confirmed artist ID.

The scanner discovers files throughout the library. Names and placement never
establish identity; only the artist ID inside the file can associate metadata.
A file without one describes no artist yet, so where it is serves as its handle
until it's identified (#936).
"""

from __future__ import annotations

import codecs
import hashlib
import html
import logging
import os
import re
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field, replace
from functools import cached_property, lru_cache
from html.parser import HTMLParser
from pathlib import Path
from stat import S_ISREG
from threading import Lock
from typing import Literal
from xml.etree import ElementTree as ET

from . import id_registry, images, navidrome, nfo_writer
from .artists import mbid
from .models import Album

log = logging.getLogger(__name__)
_MAX_BYTES = 1024 * 1024
# UTF-32 LE's mark begins with UTF-16 LE's, so the longer marks are tried first.
_BOMS = (
    codecs.BOM_UTF32_LE,
    codecs.BOM_UTF32_BE,
    codecs.BOM_UTF8,
    codecs.BOM_UTF16_LE,
    codecs.BOM_UTF16_BE,
)
_IMAGES = {".jpg", ".jpeg", ".png", ".webp"}
#: The names that say a picture is the artist's, in the order one is shown.
_EXPLICIT = ("artist.jpg", "artist.png", "artist.jpeg", "artist.webp")
#: The largest artist picture Harmonist shows or writes (#1020): Navidrome's
#: default `MaxImageSize`, the largest image a player is known to read.
IMAGE_LIMIT = 20 * 1024 * 1024
#: The names some player reads as an artist's picture in their folder (#1020):
#: Navidrome's `artist.*`, Plex's `artist`, `folder`, `poster` and `cover`, and
#: Kodi's `folder`, `cover` and `thumb`. A folder holding any of them, whatever
#: Harmonist itself shows, already has a picture someone chose.
_PICTURE_NAMES = frozenset({"artist", "folder", "cover", "poster", "thumb"})
_PICTURE_TYPES = frozenset(
    {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".avif"}
)
# The dates a file gives, as the pair each begins and ends and what the two
# together are called: a person's, then a group's. Kodi's scraper writes one
# pair or the other by the artist's type.
_SPANS = (("Born", "Died", "Lived"), ("Formed", "Disbanded", "Active"))


class NfoError(ValueError):
    """Metadata exists but could not be read safely; distinct from absence."""


def biography_html(text: str) -> str:
    """Plain text, one paragraph to a line, as a biography for the file: HTML,
    with a blank line's worth of break between paragraphs (#1018).

    The players that read the file show a biography as HTML. Navidrome turns
    every newline into a space before it does, and Jellyfin reads the text as
    Markdown, where a lone newline is a space too, so only markup keeps the
    paragraphs apart. Breaks rather than `<p>`: Navidrome sets the biography
    inside a paragraph of its own, where a paragraph's margin would push the
    first line down its three-line preview."""
    paragraphs = (line.strip() for line in text.splitlines())
    return "<br><br>".join(html.escape(p, quote=False) for p in paragraphs if p)


def biography_text(value: str) -> str:
    """A file's biography as text to show, read as the players read it: as
    HTML, with a line break for `<br>`, a blank line around a paragraph, and
    any other markup left out (#1018). Its newlines are kept as well, since a
    biography Kodi or a person wrote is plain text with a paragraph to a line."""
    reader = _BiographyReader()
    reader.feed(value)
    reader.close()
    return re.sub(r"\n{3,}", "\n\n", "".join(reader.parts)).strip()


def biography_digest(value: str) -> bytes:
    """Compare the exact field text, including its markup, before rendering it."""
    return hashlib.sha256(value.encode()).digest()


class _BiographyReader(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "br":
            self.parts.append("\n")
        elif tag == "p":
            self.parts.append("\n\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "p":
            self.parts.append("\n\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _span(said: dict[str, str], begin: str, end: str, both: str) -> tuple[str, str]:
    """A pair of dates as one row: "1999 – 2004" under the name for the span,
    since neither date's own label covers the other, or whichever one the
    file gives under its own."""
    began, ended = said.get(begin, ""), said.get(end, "")
    if began and ended:
        return both, f"{began} – {ended}"
    return (begin, began) if began else (end, ended)


def _period(text: str) -> str:
    """A span of years with its spacing, dashes and open end folded away, so
    "2001–present" reads as the "2001" of a group formed then and not
    disbanded, and "1999 - 2004" as "1999 – 2004"."""
    folded = "".join(text.casefold().split()).replace("–", "-").replace("—", "-")
    return folded.removesuffix("present").rstrip("-")


@dataclass(frozen=True)
class Profile:
    path: Path
    mbid: str | None
    name: str
    sort_name: str
    biography_digest: bytes | None
    facts: tuple[tuple[str, str], ...]
    image_ref: str
    modified_ns: int
    # Resolved by discovery, separately from the cached XML parse. A picture
    # can change while the NFO remains byte-for-byte identical.
    image_path: Path | None = None
    image_stamp: tuple[int, ...] = ()
    genres: tuple[str, ...] = ()
    image_error: str = ""
    #: With no `image_path`, what serves as the picture all the same
    #: (`picture_in`), or "" for nothing (#1316).
    other_picture: str = ""
    # Include missing preferred files and symlink entries. Canonical strings
    # keep the invalidation index compact even with many missing pictures. With
    # no picture at all, the folder too, where one of many names may appear.
    image_candidates: frozenset[str] = frozenset()
    #: What the writer found, except the biography (compared by digest).
    #: None where the writer couldn't write the file: an element it
    #: decides is repeated, or holds others.
    held: tuple[tuple[str, str | None], ...] | None = None
    #: The digest of the file's bytes, which says whether it's still the one
    #: Harmonist created (#1186) without reading it again.
    digest: str = ""
    #: Only the artist page's private copy has the text. Neither the parse
    #: cache nor the inventory should keep a library's biographies (#15).
    biography: str = ""

    @property
    def key(self) -> str:
        """The artist page this file belongs to: its artist ID, or a hash of its
        path for a file that names no artist yet, as for an album without a
        sidecar. Moving such a file changes the handle, not an artist's identity:
        it has none to change."""
        return self.mbid or id_registry.get_or_mint(self.path)

    @property
    def lacks_picture(self) -> bool:
        """The scan found nothing any player would show as the artist, which is
        the only case a picture is filled in. One it couldn't read isn't that."""
        return self.image_path is None and not self.image_error and not self.other_picture

    @property
    def image_identity(self) -> tuple[int, int]:
        """Device and inode of the chosen local picture, including through a link."""
        return self.image_stamp[-2], self.image_stamp[-1]

    @property
    def image_version(self) -> str:
        """Which picture the scan observed: another whenever it changes, and
        "none" without one.

        A browser can reuse a decoded image within one document without an
        HTTP request at all, so its address carries this, and is otherwise
        stable, with normal ETag revalidation on the route."""
        if self.image_path is None:
            return "none"
        return hashlib.sha256(repr((self.image_path, self.image_stamp)).encode()).hexdigest()[:16]

    @property
    def names_own_image(self) -> bool:
        """Whether a `<thumb>` names a local file, the NFO's own choice of
        image. An address doesn't: it says nothing of the files beside it."""
        return names_local(self.image_ref)

    @property
    def offers_pictures(self) -> bool:
        """Whether its page offers pictures to choose from (#1400): it says who
        the artist is, and one put there as `artist.*` would be shown, which
        isn't so where it names its own. Nor is one replaced that the scan
        couldn't read, which the page says."""
        return self.mbid is not None and not self.names_own_image and not self.image_error

    @property
    def disambiguation(self) -> str:
        return dict(self.facts).get("Disambiguation", "")

    # The two columns of an artist page's Artist info (#938): who the artist
    # is, then what they sound like, which `genres` leads. Grouped here, beside
    # the reading of the fields, so no caller picks them out by their labels.

    def about(self, changing: Collection[str] = ()) -> tuple[tuple[str, str], ...]:
        """Who the file says the artist is. Each pair of dates shares a row,
        and the years active are listed only where they say more than those
        dates do: a second spell, or an end the file gives no date for.

        Each field labelled in `changing` has a row of its own, so an update
        has somewhere to show its difference (#1185): one the file lacks, with
        no value; the name and the ID, which the page otherwise shows
        elsewhere; and both of a pair of dates, where either is changing."""
        said = dict(self.facts)
        spans = [_span(said, begin, end, both) for begin, end, both in _SPANS]
        rows = [
            *(
                (label, value)
                for label, value in (("Name", self.name), ("MusicBrainz ID", self.mbid or ""))
                if label in changing
            ),
            ("Sort name", self.sort_name),
            *((label, said.get(label, "")) for label in ("Disambiguation", "Type", "Gender")),
        ]
        for span, (begin, end, _both) in zip(spans, _SPANS, strict=True):
            if begin in changing or end in changing:
                rows += [(label, said.get(label, "")) for label in (begin, end)]
            else:
                rows.append(span)
        active = said.get("Years active", "")
        if _period(active) not in {_period(value) for _label, value in spans}:
            rows.append(("Years active", active))
        return tuple((label, value) for label, value in rows if value or label in changing)

    @property
    def sound(self) -> tuple[tuple[str, str], ...]:
        said = dict(self.facts)
        return tuple(
            (label, said[label]) for label in ("Style", "Mood", "Instruments") if label in said
        )


@dataclass(frozen=True)
class Result:
    profile: Profile | None = None
    errors: tuple[str, ...] = ()
    candidates: tuple[Path, ...] = ()


@dataclass(frozen=True)
class Failure:
    operation: Literal["walk", "read", "image"]
    path: Path
    cause: str


def report_failures(failures: Sequence[Failure]) -> None:
    """Expected filesystem/XML conditions need a diagnosis, not a traceback.

    Unexpected exceptions still propagate to the scanner's exception boundary.
    WARNING+ is mirrored to Activity there by the existing log handler.
    """
    labels = {
        "walk": "discover artist NFOs in",
        "read": "read artist NFO",
        "image": "read artist artwork for",
    }
    for failure in failures:
        log.error("Could not %s %s: %s", labels[failure.operation], failure.path, failure.cause)


class Diagnostics:
    """Active conditions owned by one scanner, never a process-global cache."""

    def __init__(self) -> None:
        self._active: dict[tuple[str, Path], str] = {}
        self._lock = Lock()

    def changes(self, inventory: Inventory) -> tuple[Failure, ...]:
        """Observe only accepted snapshots; emitting the result does no scan I/O."""
        with self._lock:
            if not self._active and not inventory.failures:
                return ()  # No recoveries to look up across the inventory.
            profiles = {p.path: p for p in inventory.profiles}
            paths = set(inventory.paths)
            failed = {(f.operation, f.path) for f in inventory.failures}
            # An unvisited subtree cannot prove that its previous errors ended.
            # A successful read can, even while another folder remains blocked.
            for key in tuple(self._active):
                if key in failed:
                    continue
                operation, path = key
                recovered = (
                    (not inventory.walk_errors or path in inventory.walked_dirs)
                    if operation == "walk"
                    else (
                        (not inventory.walk_errors and path not in paths)
                        or (
                            path in profiles
                            and (operation == "read" or not profiles[path].image_error)
                        )
                    )
                )
                if recovered:
                    del self._active[key]
            changed = []
            for failure in inventory.failures:
                key = (failure.operation, failure.path)
                if self._active.get(key) != failure.cause:
                    changed.append(failure)
                self._active[key] = failure.cause
            return tuple(changed)


def read(path: Path) -> Profile:
    """Cache successful parses; file identity and timestamps detect external edits."""
    try:
        info = path.stat()
        if not S_ISREG(info.st_mode):
            raise NfoError(f"{path}: not a regular file")
        return _read(path, info.st_mtime_ns, info.st_size, info.st_ctime_ns, info.st_ino)
    except OSError as exc:
        raise NfoError(f"{path}: {exc.strerror}") from exc


def read_document(path: Path) -> bytes:
    """Bound even a file that grew since the stat or the last scan."""
    with path.open("rb") as stream:
        data = stream.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise NfoError(f"{path}: artist.nfo exceeds 1 MiB")
    return data


def with_biography(
    profile: Profile, root: Path, *, read_bytes: Callable[[Path], bytes] = read_document
) -> Profile:
    """Read one page's text only from the file the scan actually saw.

    A file or a symlink can change between the scan and the page. Never
    attach another artist's text to the old identity, update or credit.
    """
    if profile.biography_digest is None:
        return profile
    path = profile.path
    try:
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(root.resolve()) or not resolved.is_file():
            raise NfoError(f"{path}: no longer a file in the library")
        data = read_bytes(resolved)
    except OSError as exc:
        raise NfoError(f"{path}: {exc.strerror}") from exc
    if images.digest(data) != profile.digest:
        raise NfoError(f"{path}: artist.nfo has changed since the scan")
    return replace(profile, biography=_biography(_xml(path, data)))


def _xml(path: Path, data: bytes) -> ET.Element:
    # Also cover UTF-16/32 XML: ASCII declarations are interleaved with NULs.
    declarations = data.replace(b"\0", b"").upper()
    if b"<!DOCTYPE" in declarations or b"<!ENTITY" in declarations:
        raise NfoError(f"{path}: DTD and entity declarations are not supported")
    try:
        root = ET.fromstring(data)
    except (ET.ParseError, LookupError, ValueError) as exc:
        raise NfoError(f"{path}: invalid artist XML ({exc})") from exc
    if root.tag != "artist":
        raise NfoError(f"{path}: expected an <artist> root")
    return root


def _values(root: ET.Element, *tags: str) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            text
            for tag in tags
            for node in root.findall(tag)
            if (text := "".join(node.itertext()).strip())
        )
    )


def _biography(root: ET.Element) -> str:
    return " · ".join(_values(root, "biography"))


@lru_cache(maxsize=1024)
def _read(path: Path, modified_ns: int, size: int, _ctime_ns: int, _inode: int) -> Profile:
    if size > _MAX_BYTES:
        raise NfoError(f"{path}: artist.nfo exceeds 1 MiB")
    data = read_document(path)
    if _blank(data):
        # An empty file is how a user asks for an artist to be filled in
        # (#813, step 1), so it's waiting for identification, not broken.
        return Profile(path, None, "", "", None, (), "", modified_ns)
    root = _xml(path, data)

    def text(*tags: str) -> str:
        return " · ".join(_values(root, *tags))

    # Only the spelling Jellyfin, Lidarr and the Navidrome plugin share. Kodi's
    # musicBrainzArtistID is left alone like any other unmapped element: reading
    # both would make the spelling something a write has to change and undo (#971).
    # The sort name likewise, as `sortname`, which Kodi and Jellyfin both read (#981).
    ids = _values(root, "musicbrainzartistid")
    identified = {mbid(value) for value in ids}
    if ids and (None in identified or len(identified) != 1):
        raise NfoError(f"{path}: invalid or conflicting MusicBrainz artist IDs")
    facts = tuple(
        (label, value)
        for label, tags in (
            ("Disambiguation", ("disambiguation",)),
            ("Type", ("type",)),
            ("Gender", ("gender",)),
            ("Born", ("born",)),
            ("Formed", ("formed",)),
            ("Died", ("died",)),
            ("Disbanded", ("disbanded",)),
            ("Years active", ("yearsactive",)),
            ("Genre", ("genre",)),
            ("Style", ("style",)),
            ("Mood", ("mood",)),
            ("Instruments", ("instruments",)),
        )
        if (value := text(*tags))
    )
    biography = _biography(root)
    return Profile(
        path,
        next(iter(identified)) if identified else None,
        text("name"),
        text("sortname"),
        biography_digest(biography) if biography else None,
        facts,
        _image_ref(
            "".join(node.itertext()).strip()
            for node in root.findall("thumb")
            if nfo_writer.is_portrait(node)
        ),
        modified_ns,
        genres=_values(root, "genre"),
        held=_held(data),
        digest=images.digest(data),
    )


def cache_size() -> int:
    """Number of recent parses, including older versions of changed files."""
    return _read.cache_info().currsize


def _held(data: bytes) -> tuple[tuple[str, str | None], ...] | None:
    """What a write would find in each element it may change (`Profile.held`)."""
    try:
        values = nfo_writer.values(data, dict.fromkeys(nfo_writer.ELEMENTS))
        # Still validate repeated/nested biographies just as a write would.
        values.pop("biography")
        return tuple(values.items())
    except nfo_writer.NfoWriteError:
        return None


def _blank(data: bytes) -> bool:
    """Nothing but a byte-order mark and whitespace, in any encoding XML allows.

    Exact marks only: stripping any byte that could begin one would also call
    a file of stray 0xFF bytes empty, and that file is broken, not blank."""
    for mark in _BOMS:
        if data.startswith(mark):
            data = data[len(mark) :]
            break
    # UTF-16 and UTF-32 whitespace is ASCII whitespace padded with NULs.
    return not data.replace(b"\0", b"").strip()


def local_image(
    profile: Profile,
    *,
    root: Path | None = None,
    artist_dirs: frozenset[Path] = frozenset(),
    candidates: set[str] | None = None,
) -> Path | None:
    """Prefer declared local artwork; generic names need artist-folder evidence."""
    base = profile.path.parent.resolve()
    allowed = root.resolve() if root is not None else base
    generic = (
        (
            "thumb.jpg",
            "thumb.png",
            "thumb.jpeg",
            "thumb.webp",
            "folder.jpg",
            "folder.png",
            "folder.jpeg",
            "folder.webp",
        )
        if base in artist_dirs
        else ()
    )
    refs: tuple[str, ...] = (profile.image_ref, *_EXPLICIT, *generic)
    for reference in refs:
        if not reference or ":" in reference or reference.startswith("\\"):
            continue
        declared = base / reference
        # Keep the directory entry as well as a final symlink's destination:
        # either can change, including while the preferred picture is missing.
        entry = (declared.parent.resolve() / declared.name) if declared.parent != base else declared
        if candidates is not None and entry.is_relative_to(allowed):
            candidates.add(_path_key(entry))
        path = entry.resolve()
        if not path.is_relative_to(allowed) or path.suffix.lower() not in _IMAGES:
            continue
        if candidates is not None:
            candidates.add(_path_key(path))
        if _present(path) and S_ISREG(path.stat().st_mode):
            return path
    return None


def picture_in(folder: Path, image_ref: str = "") -> str | None:
    """What already serves as the artist's picture in an NFO's `folder`, if
    anything does (#1020): the file the NFO's `<thumb>` names, when it names a
    local one, or else any file there with a name a player reads as the
    artist's picture. None when there is no such thing, which is the only
    case a picture is filled in.

    A `<thumb>` counts whether or not its file is there: it is the NFO's
    choice, and the element is the file's. Raises `OSError` when the folder
    can't be listed, since "couldn't look" isn't "nothing there"."""
    if names_local(image_ref):
        return image_ref
    with os.scandir(folder) as entries:
        for entry in sorted(entries, key=lambda e: e.name):
            if _names_picture(Path(entry.name)) and not entry.is_dir():
                return entry.name
    return None


def names_local(image_ref: str) -> bool:
    """Whether a `<thumb>` names a file rather than an address."""
    return bool(image_ref) and ":" not in image_ref and not image_ref.startswith("\\")


def image_ref(data: bytes) -> str:
    """`Profile.image_ref` of the NFO `data`, for a write to judge by the bytes
    it's about to change. Raises `nfo_writer.NfoWriteError` as a write does."""
    return _image_ref(p.address for p in nfo_writer.portraits(data))


def _image_ref(portraits: Iterable[str]) -> str:
    """What an NFO with these portrait `<thumb>`s says the artist's image is,
    or "" for nothing. A file beside it comes before any address, since that's
    the one Harmonist shows."""
    held = [text for text in portraits if text]
    return next(filter(names_local, held), held[0] if held else "")


def names_artist(path: Path) -> bool:
    """Whether a file's name says it's the artist's picture and nothing else:
    `artist.*`, of a type Harmonist shows. The only names it replaces a
    picture under (#1400)."""
    return str(path) in _EXPLICIT


def artist_pictures(folder: Path) -> list[Path]:
    """The `artist.*` pictures in `folder`, in the order `local_image` shows
    one. Raises `OSError` when one can't be looked at."""
    named = [folder / name for name in _EXPLICIT]
    return [path for path in named if _present(path) and S_ISREG(path.stat().st_mode)]


def _names_picture(path: Path) -> bool:
    """Whether some player reads a file of this name as the artist's picture."""
    return path.stem.lower() in _PICTURE_NAMES and path.suffix.lower() in _PICTURE_TYPES


def _path_key(path: Path) -> str:
    """Compact filesystem keys, preserving Windows' case-insensitive lookup."""
    return os.path.normcase(str(path))


def _resolve_image(
    profile: Profile, root: Path, artist_dirs: frozenset[tuple[str, str]], failures: list[Failure]
) -> Profile:
    """Re-evaluate artwork without re-reading XML or rebuilding album context."""
    profile = replace(profile, image_path=None, image_stamp=(), image_error="", other_picture="")
    candidates: set[str] = set()
    try:
        base = profile.path.parent.resolve()
        generic = (
            frozenset({base})
            if profile.mbid and (_path_key(base), profile.mbid) in artist_dirs
            else frozenset()
        )
        image = local_image(profile, root=root, artist_dirs=generic, candidates=candidates)
        if image is not None:
            info = image.stat()
            if info.st_size > IMAGE_LIMIT:
                raise NfoError(f"{image}: artist artwork exceeds 20 MiB")
            profile = replace(
                profile,
                image_path=image,
                image_stamp=(
                    info.st_mtime_ns,
                    info.st_size,
                    info.st_ctime_ns,
                    info.st_dev,
                    info.st_ino,
                ),
            )
        else:
            candidates.add(_path_key(base))
            profile = replace(profile, other_picture=picture_in(base, profile.image_ref) or "")
    except (NfoError, OSError) as exc:
        failures.append(Failure("image", profile.path, str(exc)))
        profile = replace(profile, image_error=f"{profile.path}: {exc}")
    return replace(profile, image_candidates=frozenset(candidates))


def _present(path: Path) -> bool:
    """Absence is normal; permission and filesystem failures must propagate."""
    try:
        path.stat()
    except FileNotFoundError:
        # No metadata/art is a legitimate result, unlike an unreadable file.
        return False
    return True


@dataclass(frozen=True)
class Inventory:
    """One completed scan's local NFO evidence, including unreadable files."""

    paths: tuple[Path, ...] = ()
    profiles: tuple[Profile, ...] = ()
    errors: tuple[str, ...] = ()
    walk_errors: tuple[str, ...] = ()
    album_dirs: frozenset[Path] = frozenset()
    failures: tuple[Failure, ...] = ()
    # Coverage evidence for diagnostics only; an empty directory changing does
    # not change artist metadata or need a browser refresh.
    walked_dirs: frozenset[Path] = field(default_factory=frozenset, compare=False, repr=False)
    # Directory/MBID pairs verified against every album beneath them.
    artist_dirs: frozenset[tuple[str, str]] = frozenset()
    pictures: navidrome.Pictures = field(default_factory=navidrome.Pictures)

    def credits_folder(self, resolved: Path, mbid: str) -> bool:
        """The same ownership test for generic pictures and folder renames."""
        return (_path_key(resolved), mbid) in self.artist_dirs

    @cached_property
    def image_dependencies(self) -> dict[str, tuple[Path, ...]]:
        dependents: dict[str, list[Path]] = {}
        for profile in self.profiles:
            for path in profile.image_candidates:
                dependents.setdefault(path, []).append(profile.path)
        return {path: tuple(nfos) for path, nfos in dependents.items()}

    def refresh_images(self, root: Path, paths: set[Path]) -> Inventory:
        resolved_root = root.resolve()
        affected: set[Path] = set()
        for path in paths:
            # Rebase watcher paths when the configured library root is itself
            # a symlink, without resolving every changed album cover on disk.
            actual = resolved_root / path.relative_to(root) if path.is_relative_to(root) else path
            affected.update(self.image_dependencies.get(_path_key(actual), ()))
            if _names_picture(actual):
                affected.update(self.image_dependencies.get(_path_key(actual.parent), ()))
        pictures = self.pictures.refresh(
            p.relative_to(root) for p in paths if p.is_relative_to(root)
        )
        if not affected:
            return self if pictures is self.pictures else replace(self, pictures=pictures)
        failures = [f for f in self.failures if f.operation != "image" or f.path not in affected]
        profiles = tuple(
            _resolve_image(p, resolved_root, self.artist_dirs, failures)
            if p.path in affected
            else p
            for p in self.profiles
        )
        return replace(self, profiles=profiles, failures=tuple(failures), pictures=pictures)

    @property
    def identities_complete(self) -> bool:
        """Absence and uniqueness require a complete walk and readable XML."""
        return not self.walk_errors and not self.errors

    @property
    def image_errors(self) -> tuple[str, ...]:
        return tuple(p.image_error for p in self.profiles if p.image_error)

    def image_for(self, identity: str | None) -> Path | None:
        profile = self.for_artist(identity).profile
        return profile.image_path if profile else None

    def image_url(self, identity: str | None) -> str | None:
        profile = self.for_artist(identity).profile
        if profile is None or profile.image_path is None:
            return None
        return f"/artist/{profile.key}/image?v={profile.image_version}"

    @cached_property
    def by_key(self) -> dict[str, tuple[Profile, ...]]:
        """Readable files by artist page. Only an artist ID can be shared, so a
        group of several is a conflict; a file without an ID is on its own."""
        groups: dict[str, list[Profile]] = {}
        for profile in self.profiles:
            groups.setdefault(profile.key, []).append(profile)
        return {key: tuple(values) for key, values in groups.items()}

    def for_artist(self, identity: str | None) -> Result:
        errors = (
            (
                "NFO scan incomplete; other matching files may be unreadable.",
                *self.walk_errors,
                *self.errors,
            )
            if not self.identities_complete
            else ()
        )
        profiles = self.by_key.get(identity or "", ())
        paths = tuple(p.path for p in profiles)
        if len(profiles) > 1:
            return Result(
                errors=(*errors, "Conflicting artist.nfo files have the same artist ID."),
                candidates=paths,
            )
        profile = profiles[0] if profiles else None
        if profile and profile.image_error:
            errors = (*errors, profile.image_error)
        return Result(profile, errors=errors, candidates=paths)


@dataclass
class Discovery:
    """NFO names collected by the album walk, including non-album directories."""

    root: Path
    paths: list[Path] = field(default_factory=list)
    walk_errors: list[str] = field(default_factory=list)
    album_dirs: set[Path] = field(default_factory=set)
    walked_dirs: set[Path] = field(default_factory=set)
    failures: list[Failure] = field(default_factory=list)
    lookup: navidrome.Lookup = navidrome.DEFAULT
    picture_paths: set[Path] = field(default_factory=set)
    known_pictures: navidrome.Pictures | None = None

    def on_error(self, error: OSError) -> None:
        self.walk_errors.append(str(error))
        self.failures.append(
            Failure("walk", Path(error.filename) if error.filename else self.root, str(error))
        )

    def finish(self, albums: Sequence[Album] = ()) -> Inventory:
        profiles: list[Profile] = []
        errors: list[str] = []
        paths: list[Path] = []
        failures = list(self.failures)
        album_dirs = frozenset(self.album_dirs)
        root = self.root.resolve()
        blocked = set(album_dirs)
        directory_credits: dict[Path, set[str]] = {}
        for album in albums:
            credits = {c.mbid for c in album.artist_credits if c.mbid}
            for folder in album.folders:
                if not folder.is_relative_to(self.root):
                    continue
                # The walk never follows nested directory symlinks. Rebase its
                # known paths onto the resolved root without a filesystem lookup
                # per album during every settled picture/NFO event on a NAS.
                folder = root / folder.relative_to(self.root)
                blocked.add(folder)
                # A directory containing a tagged disc of a larger release can
                # be the album container even without audio or album.nfo of its own.
                if album.disc_total and album.disc_total > 1 and album.absent_media:
                    blocked.add(folder.parent)
                parent = folder.parent
                while parent.is_relative_to(root):
                    if parent in directory_credits:
                        directory_credits[parent].intersection_update(credits)
                    else:
                        directory_credits[parent] = set(credits)
                    if parent == root:
                        break
                    parent = parent.parent
        artist_dirs = frozenset(
            (_path_key(directory), identity)
            for directory, credits in directory_credits.items()
            if directory not in blocked and not self.walk_errors
            for identity in credits
        )
        for path in sorted(set(self.paths)):
            try:
                if not path.resolve().is_relative_to(root):
                    raise NfoError(f"{path}: NFO points outside the music library")
                # A deletion between discovery and reading is normal. Other I/O
                # errors remain visible and must not masquerade as absence.
                if not _present(path):
                    continue
                paths.append(path)
                profile = read(path)
            except (NfoError, OSError) as exc:
                failures.append(Failure("read", path, str(exc)))
                if path not in paths:
                    paths.append(path)
                errors.append(str(exc) if isinstance(exc, NfoError) else f"{path}: {exc}")
                continue
            profiles.append(_resolve_image(profile, root, artist_dirs, failures))
        return Inventory(
            tuple(paths),
            tuple(profiles),
            tuple(errors),
            walk_errors=tuple(self.walk_errors),
            album_dirs=album_dirs,
            failures=tuple(failures),
            walked_dirs=frozenset(self.walked_dirs),
            artist_dirs=artist_dirs,
            pictures=(self.known_pictures or navidrome.Pictures(self.lookup, root)).refresh(
                self.picture_paths
            ),
        )


def scan(
    root: Path,
    *,
    diagnostics: Diagnostics | None = None,
    lookup: navidrome.Lookup = navidrome.DEFAULT,
) -> Inventory:
    """Synchronous fallback when no background scanner is engaged (TestClient)."""
    # The scanner imports the NFO collector, so this fallback imports it only
    # at call time. Production supplies the already-read albums to finish().
    from . import scanner

    discovery = Discovery(root, lookup=lookup)
    entries = scanner.scan_dirs(root, nfos=discovery)
    inventory = discovery.finish([entry.album for entry in entries])
    report_failures((diagnostics or Diagnostics()).changes(inventory))
    return inventory

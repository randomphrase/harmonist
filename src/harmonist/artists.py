"""Artist browsing derived from the scanner snapshot, never a second catalogue.

Consistent, aligned album credits establish identity. Missing IDs can inherit
that identity only within one identified release and with agreeing names.
Spelling alone cannot create an artist page or bind an NFO. An artist.nfo no
album credits is an artist all the same (#936): under its artist ID, or under
its path while it has none.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Container, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from . import navidrome
from .formats.owned import Significance
from .formats.types import ScanFields
from .models import Album, AlbumArtist, AlbumState

if TYPE_CHECKING:
    from .artist_nfo import Inventory, Profile

_MBID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
# `id_registry`'s path hashes, the handle of an NFO that names no artist yet.
_PATH_KEY = re.compile(r"[0-9a-f]{32}")
VIEWS = ("list", "cards")
NOT_IDENTIFIED = "Not identified"
FOLDER_MISMATCH = "Folder name mismatch"
#: The levels an artist's update can reach, furthest first (#1054): no
#: spelling setting reaches an NFO, and an artist has no tracklist.
UPDATE_LEVELS = (Significance.IDENTITY, Significance.ENRICHMENT, Significance.COSMETIC)

# Official special-purpose artists, identified by MBID rather than display name.
# https://musicbrainz.org/doc/Style/Unknown_and_untitled/Special_purpose_artist
SPECIAL_ARTIST_IDS = frozenset(
    {
        "89ad4ac3-39f7-470e-963a-56509c546377",  # Various Artists
        "125ec42a-7229-4250-afc5-e057484327fe",  # [unknown]
        "f731ccc4-e22a-43af-a747-64213329e088",  # [anonymous]
        "33cf029c-63b0-41a0-9855-be2a3665fb3b",  # [data]
        "314e1c25-dde7-4e4d-b2f4-0a7b9f7c56dc",  # [dialogue]
        "eec63d3c-3b81-4ad4-b1e4-7c147d4d2b61",  # [no artist]
        "9be7f096-97ec-4615-8957-8d40b5dcbc41",  # [traditional]
        "7e84f845-ac16-41fe-9ff8-df12eb32af55",  # MusicBrainz Test Artist
    }
)


def mbid(value: str) -> str | None:
    """Accept an actual identifier, not a name or an inferred MusicBrainz URL."""
    value = value.strip()
    return value.lower() if _MBID.fullmatch(value) else None


def page_key(value: str) -> str | None:
    """An artist page's key from a URL: an artist ID, or an NFO's path hash."""
    return mbid(value) or (value if _PATH_KEY.fullmatch(value) else None)


def album_credits(fields: Sequence[ScanFields]) -> tuple[AlbumArtist, ...]:
    """Only agreement across every readable track can identify album artists."""
    if not fields or any(f.unreadable for f in fields):
        return ()
    observed_names = {
        tuple(n.strip() for n in f.album_artist_names) or ((f.album_artist or "").strip(),)
        for f in fields
    }
    if len(observed_names) != 1:
        return ()
    names = observed_names.pop()
    if not names or any(not n for n in names):
        return ()
    observed_ids = {
        tuple(mbid(i) for i in f.album_artist_ids) for f in fields if f.album_artist_ids
    }
    ids = next(iter(observed_ids)) if len(observed_ids) == 1 else ()
    aligned = len(ids) == len(names) and all(ids)
    if aligned and not all(f.album_artist_ids for f in fields):
        # Absence is not disagreement. Scope the available artist IDs to one
        # release carried by EVERY file; never attach a name-only album to an
        # artist identified somewhere else in the library.
        releases = {mbid(f.album_id or "") for f in fields}
        aligned = len(releases) == 1 and None not in releases
    sorts = {f.album_artist_sort for f in fields}
    sort = next(iter(sorts)) if len(sorts) == 1 and len(names) == 1 else None
    return tuple(
        AlbumArtist(name, ids[i] if aligned else None, sort) for i, name in enumerate(names)
    )


def alphabetical(value: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFKD", value.casefold()) if not unicodedata.combining(c)
    )


def credit_parts(album: Album) -> tuple[tuple[str, str | None], ...]:
    """Link exact, unique credit names without reconstructing ALBUMARTIST.

    Separate names can be standardised independently of the displayed credit.
    Missing, repeated or out-of-order matches leave the original text intact;
    a substring inside another word cannot identify the credited artist.
    """
    plain = ((album.artist, None),)
    parts: list[tuple[str, str | None]] = []
    offset = 0
    for credit in album.artist_credits:
        if not credit.name:
            return plain
        matches = list(re.finditer(r"(?<!\w)" + re.escape(credit.name) + r"(?!\w)", album.artist))
        if len(matches) != 1 or matches[0].start() < offset:
            return plain
        match = matches[0]
        if match.start() > offset:
            parts.append((album.artist[offset : match.start()], None))
        parts.append((match.group(), mbid(credit.mbid or "")))
        offset = match.end()
    if not parts:
        return plain
    if offset < len(album.artist):
        parts.append((album.artist[offset:], None))
    return tuple(parts)


@dataclass(frozen=True)
class Artist:
    key: str
    name: str
    mbid: str | None
    sort_name: str | None
    albums: tuple[Album, ...]

    # Derived from NFO contents on the detail page, never persisted.
    nfo_paths: tuple[Path, ...] = ()
    artwork_path: Path | None = None
    # Derived on every page that names the artist, never persisted: what tells
    # them apart from another artist of the same name (#982).
    disambiguation: str = ""

    @property
    def label(self) -> str:
        """The name with its disambiguation, as plain text for a tooltip."""
        return f"{self.name} ({self.disambiguation})" if self.disambiguation else self.name


def build_index(albums: Sequence[Album], inventory: Inventory | None = None) -> list[Artist]:
    """Share identified collaborations without coalescing homonymous artists.

    With an inventory, its NFOs that no album credits are artists too, with no
    albums. Each artist has its canonical name (#1001): a credited artist is
    named by their NFOs where those agree on a name, and by the tags'
    credit otherwise; one known only from NFOs takes the first name they give,
    or the folder's when none gives one. That name is only shown: the key is
    the ID, or the path of a file without one.
    """
    credits: dict[str, AlbumArtist] = {}
    groups: dict[str, dict[str, Album]] = {}
    for album in sorted(albums, key=lambda a: a.id):
        for credit in album.artist_credits:
            key = mbid(credit.mbid or "")
            if key is None or key in SPECIAL_ARTIST_IDS:
                continue
            credits.setdefault(key, credit)
            groups.setdefault(key, {})[album.id] = album
    result = [
        Artist(
            key,
            c.name,
            key,
            c.sort_name,
            tuple(sorted(groups[key].values(), key=lambda a: (alphabetical(a.title), a.id))),
        )
        for key, c in credits.items()
    ]
    if inventory is not None:
        result = [_named(a, inventory.by_key.get(a.key, ())) for a in result]
        for key, profiles in inventory.by_key.items():
            if key in credits or key in SPECIAL_ARTIST_IDS:
                continue
            name = next((p.name for p in profiles if p.name), profiles[0].path.parent.name)
            sort_name = next((p.sort_name for p in profiles if p.sort_name), None)
            result.append(Artist(key, name, profiles[0].mbid, sort_name, ()))
    return sorted(result, key=lambda a: (alphabetical(a.name), a.key))


def _nfo_says(profiles: Sequence[Profile], read: Callable[[Profile], str]) -> str:
    """What every NFO for an artist gives for one field: "" where none gives
    one, or where they disagree. Choosing between conflicting files is the
    user's call, made on the artist's page."""
    said = {read(p) for p in profiles}
    return said.pop() if len(said) == 1 else ""


def _named(artist: Artist, profiles: Sequence[Profile]) -> Artist:
    """A credited artist as their NFOs name them. The sort name comes from the
    same place as the name, so an NFO without one gives none rather than the
    tags' sort for a name the tags don't use."""
    name = _nfo_says(profiles, lambda p: p.name)
    if not name:
        return artist
    return replace(artist, name=name, sort_name=_nfo_says(profiles, lambda p: p.sort_name) or None)


@dataclass(frozen=True)
class Hint:
    """An artist the albums beneath an NFO's folder credit, and how many do.
    Named as MusicBrainz names it, with its disambiguation, when one of those
    albums' releases is stored; by the tag's credit otherwise."""

    mbid: str
    name: str
    credited: int
    disambiguation: str = ""


@dataclass(frozen=True)
class Hints:
    """What an NFO's folder says about whom it describes (#996): the albums
    beneath it, and the artists they credit, most credited first."""

    albums: int
    artists: tuple[Hint, ...]

    @property
    def suggestion(self) -> Hint | None:
        """The one artist every album there credits. Two who share every album
        are a pair, and the folder can't say which of them the file is about."""
        every = [h for h in self.artists if h.credited == self.albums]
        return every[0] if len(every) == 1 else None

    @property
    def token(self) -> str:
        """Changes when what the folder offers does. A page keeps its finder
        across redraws, so that a search being read survives them; it keeps
        it only while this is the same, so an album reaching the Library shows
        up in the list."""
        return hashlib.sha256(repr((self.albums, self.artists)).encode()).hexdigest()[:12]


# What MusicBrainz last said about a release, from the store and never the
# network: `mb_cache.stored_release`.
StoredRelease = Callable[[str], Mapping[str, Any] | None]


def _musicbrainz_artist(release: Mapping[str, Any] | None, artist_id: str) -> Hint | None:
    """The artist's own name and disambiguation, from a release crediting it.
    A credit's `name` is how the release credits it, which can differ."""
    for credit in (release or {}).get("artist-credit") or ():
        artist = credit.get("artist") if isinstance(credit, Mapping) else None
        if isinstance(artist, Mapping) and mbid(str(artist.get("id") or "")) == artist_id:
            name = str(artist.get("name") or "")
            if not name:
                return None
            return Hint(artist_id, name, 0, str(artist.get("disambiguation") or ""))
    return None


def _hints(beneath: Sequence[Album], stored: StoredRelease) -> Hints:
    """The hints the albums beneath one NFO's folder give.

    Worked out afresh from the scan each time, never stored. Credits count
    only by their IDs, as in the index. An album crediting no one identified
    still counts, so that a suggestion is true of every album there. Naming an
    artist reads stored releases only, so drawing the hints asks MusicBrainz
    nothing; with none stored, the tag's credit names it."""
    tagged: dict[str, str] = {}
    credited: dict[str, int] = {}
    releases: dict[str, list[str]] = {}
    for album in beneath:
        keys: dict[str, str] = {}
        for credit in album.artist_credits:
            key = mbid(credit.mbid or "")
            if key is not None and key not in SPECIAL_ARTIST_IDS:
                keys.setdefault(key, credit.name)
        release = album.sidecar.mb_release_id if album.sidecar else None
        for key, name in keys.items():
            tagged.setdefault(key, name)
            credited[key] = credited.get(key, 0) + 1
            if release:
                releases.setdefault(key, []).append(release)
    read: dict[str, Mapping[str, Any] | None] = {}

    def named(key: str) -> Hint:
        for release in releases.get(key, ()):
            if release not in read:
                read[release] = stored(release)
            if found := _musicbrainz_artist(read[release], key):
                return replace(found, credited=credited[key])
        return Hint(key, tagged[key], credited[key])

    hints = [named(key) for key in credited]
    return Hints(
        len(beneath),
        tuple(sorted(hints, key=lambda h: (-h.credited, alphabetical(h.name), h.mbid))),
    )


@dataclass(frozen=True)
class Unidentified:
    """An NFO without an artist ID, as its Inbox card shows it (#996)."""

    profile: Profile
    hints: Hints

    @property
    def key(self) -> str:
        return self.profile.key

    @property
    def name(self) -> str:
        """The file's own name for its artist, or its folder's, as the index
        names an artist known only from an NFO."""
        return self.profile.name or self.profile.path.parent.name


def _beneath(albums: Sequence[Album], root: Path) -> dict[Path, list[Album]]:
    """Each folder in the library holding an album at any depth, with those
    albums, so that a file's hints are one lookup however many files there are:
    a Kodi library can have an NFO without our ID for every artist (#971).
    The top of the library is left out. It holds every album, so it says
    nothing about one artist."""
    folders: dict[Path, list[Album]] = {}
    for album in sorted(albums, key=lambda a: a.id):
        if not album.path.is_relative_to(root):
            continue
        for folder in (album.path, *album.path.parents):
            if folder == root:
                break
            folders.setdefault(folder, []).append(album)
    return folders


def folder_hints(
    profiles: Sequence[Profile], albums: Sequence[Album], root: Path, stored: StoredRelease
) -> dict[Path, Hints]:
    """What the albums beneath each NFO's folder suggest, by the NFO's path:
    the finder's **From contained albums**, wherever it is drawn."""
    beneath = _beneath(albums, root)
    return {p.path: _hints(beneath.get(p.path.parent, ()), stored) for p in profiles}


# A folder holding one disc of an album, so the folder above it is the album's.
_DISC_FOLDER = re.compile(r"(?:cd|dis[ck]|dvd|medium)[\W_]*\d+(?!\d)", re.IGNORECASE)


@dataclass(frozen=True)
class NfoPlace:
    """The folder an artist's NFO would be created in (#1181), or why there is
    none, as the tooltip of the button that can't be pressed."""

    folder: Path | None = None
    why_not: str = ""


def nfo_places(index: Sequence[Artist], inventory: Inventory, root: Path) -> dict[str, NfoPlace]:
    """Where each credited artist without an NFO could have one created, by
    key: the one folder named as the artist is, whatever its case, above an
    album that credits them, and with no artist.nfo yet.

    A name alone is no evidence of whose a folder is, hence the album, and the
    folder of a self-titled album has the artist's name too, hence "above".
    Worked out from the scan whenever it's shown and never stored, so it
    follows the folders. `index` is every artist listed, since another of the
    same name with an album there makes the name say nothing.

    Every page about artists works this out for the whole library, so folders
    are compared as the names that make up their paths below the root: with
    `Path` arithmetic, a large library took several times as long."""
    blocked = album_folders(inventory, root)
    taken = {_below(path.parent, root) for path in inventory.paths}
    albums = {
        a.key: [parts for album in a.albums for f in album.folders if (parts := _below(f, root))]
        for a in index
        if a.albums
    }
    above: dict[str, set[tuple[str, ...]]] = {}
    sharing: dict[str, list[str]] = {}
    for artist in index:
        if artist.albums:
            above[artist.key] = _folders_named(artist.name, albums[artist.key], blocked)
            sharing.setdefault(_caseless(artist.name), []).append(artist.key)

    def place(artist: Artist) -> NfoPlace:
        name = unicodedata.normalize("NFC", artist.name)
        folders = above[artist.key]
        if not inventory.identities_complete:
            return NfoPlace(why_not="An NFO or folder couldn't be read, and may be this artist's")
        if "/" in name or name in {".", ".."}:
            return NfoPlace(why_not=f"“{name}” can't be a folder's name")
        if not folders:
            wanted = _caseless(name)
            own = (p for parts in albums[artist.key] for p in parts if _caseless(p) == wanted)
            if album_folder := next(own, None):
                return NfoPlace(
                    why_not=f"The folder “{album_folder}” is an album's, not the artist's"
                )
            return NfoPlace(why_not=f"None of this artist's albums is in a folder named “{name}”")
        if len(folders) > 1:
            return NfoPlace(
                why_not=f"This artist's albums are in {len(folders)} folders named “{name}”"
            )
        folder = next(iter(folders))
        if folder in taken:
            return NfoPlace(
                why_not=f"The folder “{folder[-1]}” has an NFO that isn't identified as this artist"
            )
        if any(folder in above[key] for key in sharing[_caseless(name)] if key != artist.key):
            return NfoPlace(
                why_not=f"The folder “{folder[-1]}” has albums by another artist of that name"
            )
        return NfoPlace(root.joinpath(*folder))

    return {a.key: place(a) for a in index if a.albums and not inventory.by_key.get(a.key)}


class NfoUpdate(StrEnum):
    """What Settings routes for an artist's NFO (#1381), as it does each level
    of a tag update."""

    NEW = "new"


@dataclass(frozen=True)
class NfoToCreate:
    """An artist who could have an NFO created (#1186): who, the folder it
    would go in, and their Library albums beneath it."""

    artist: Artist
    folder: Path
    albums: tuple[Album, ...]
    #: Why Harmonist, which may create it without asking, hasn't (#1381).
    held: str | None = None

    @property
    def token(self) -> str:
        """What a card says about the folder it showed, so a selection writes
        there or nowhere: the folder may have changed by the time it's created.
        A digest, since the request names no folder (#1181)."""
        return place_token(self.folder)


def place_token(folder: Path) -> str:
    return hashlib.sha256(str(folder).encode("utf-8", "surrogateescape")).hexdigest()[:16]


def to_create(
    index: Sequence[Artist], inventory: Inventory, root: Path, left: Container[str]
) -> list[NfoToCreate]:
    """The artists the Inbox offers to create an NFO for: those `nfo_places`
    finds a folder for, identified, and not `left` without one, by MBID.

    One with no such folder isn't offered, as nothing in the Inbox could clear
    the card; their page says why."""
    places = nfo_places(index, inventory, root)
    found: list[NfoToCreate] = []
    for artist in index:
        place = places.get(artist.key)
        if place is None or place.folder is None or artist.mbid is None or artist.mbid in left:
            continue
        folder = place.folder
        beneath = tuple(
            album
            for album in artist.albums
            if any(f == folder or folder in f.parents for f in album.folders)
        )
        found.append(NfoToCreate(artist, folder, beneath))
    return sorted(found, key=lambda c: (alphabetical(c.artist.name), str(c.folder)))


def without_nfo(
    albums: Sequence[Album], inventory: Inventory, root: Path, left: Container[str]
) -> list[NfoToCreate]:
    """`to_create` over the Library's albums, which are the ones an artist page
    lists. What the Inbox offers, what's created without asking and what's
    logged as newly found (#1381) are all these artists.

    Not told apart by disambiguation, which would read stored releases on
    every status poll: a card shows its folder, which tells two artists of one
    name apart anyway."""
    eligible = [a for a in albums if a.state in {AlbumState.COMPLETE, AlbumState.INCOMPLETE}]
    return to_create(build_index(eligible, inventory), inventory, root, left)


def _below(folder: Path, root: Path) -> tuple[str, ...]:
    """The names leading from `root` down to `folder`: none for the root
    itself, or for a folder outside it."""
    parts, top = folder.parts, root.parts
    return parts[len(top) :] if parts[: len(top)] == top else ()


def album_folders(inventory: Inventory, root: Path) -> set[tuple[str, ...]]:
    """Every folder that is an album's, Library or Inbox: those holding audio,
    and those holding its discs' folders. The top of the library isn't one,
    whatever is loose in it."""
    # The walk resolves these, while album and NFO paths are as configured.
    resolved = root.resolve()
    folders = {_below(d, resolved) for d in inventory.album_dirs} - {()}
    folders |= {parts[:-1] for parts in folders if _DISC_FOLDER.match(parts[-1])}
    return folders - {()}


def _folders_named(
    name: str, albums: Sequence[tuple[str, ...]], blocked: set[tuple[str, ...]]
) -> set[tuple[str, ...]]:
    """The folders called `name` above any of the `albums` folders, leaving out
    an album's own and any inside one. Case doesn't count, but a folder with
    exactly the name is taken over one without: Navidrome's artist NFO plugin
    looks in that order, and is who reads a folder by its name."""
    wanted = _caseless(name)
    found: set[tuple[str, ...]] = set()
    for parts in albums:
        # From the top down, stopping at the first that is an album's.
        for depth in range(1, len(parts)):
            folder = parts[:depth]
            if folder in blocked:
                break
            if _caseless(folder[-1]) == wanted:
                found.add(folder)
    exact = unicodedata.normalize("NFC", name)
    return {f for f in found if unicodedata.normalize("NFC", f[-1]) == exact} or found


def _caseless(name: str) -> str:
    """A name without its case, or the way its accents are encoded. Lowered
    rather than case-folded, which would also take "ss" for "ß": that is
    another spelling, and the plugin doesn't take it either."""
    return unicodedata.normalize("NFC", name).lower()


def unidentified(
    inventory: Inventory, albums: Sequence[Album], root: Path, stored: StoredRelease
) -> list[Unidentified]:
    """The readable NFOs naming no artist yet, each with what the albums
    beneath its folder suggest."""
    profiles = [p for p in inventory.profiles if p.mbid is None]
    hints = folder_hints(profiles, albums, root, stored)
    return sorted(
        (Unidentified(p, hints[p.path]) for p in profiles),
        key=lambda u: (alphabetical(u.name), str(u.profile.path)),
    )


def disambiguate(
    index: Sequence[Artist], stored: StoredRelease | None, inventory: Inventory | None = None
) -> list[Artist]:
    """The index with each artist who shares a name told apart (#982).

    Only where canonical names fold to one, as MusicBrainz adds its comment
    only where a name needs one, so the common case reads nothing. Worked out
    afresh for each page and never stored. Homonyms already sit together;
    their comments put them in order."""
    shared = Counter(alphabetical(a.name) for a in index)
    told = [
        replace(a, disambiguation=_comment(a, stored, inventory))
        if shared[alphabetical(a.name)] > 1
        else a
        for a in index
    ]
    return sorted(told, key=lambda a: (alphabetical(a.name), alphabetical(a.disambiguation), a.key))


def naming_releases(
    index: Sequence[Artist],
    inventory: Inventory,
    *,
    artist_key: str | None = None,
    hints: Sequence[Profile] = (),
    albums: Sequence[Album] = (),
    root: Path,
) -> set[str]:
    """Release evidence needed for names on one surface, before rendering it.

    Ordinary names need no release payload. Only homonyms without an NFO,
    the selected artist's MusicBrainz name and explicitly requested folder
    hints consult releases; status counts never call this.
    """
    shared = Counter(alphabetical(a.name) for a in index)
    selected = [
        album
        for artist in index
        if artist.key == artist_key
        or (shared[alphabetical(artist.name)] > 1 and not inventory.by_key.get(artist.key))
        for album in artist.albums
    ]
    if hints:
        beneath = _beneath(albums, root)
        selected.extend(a for p in hints for a in beneath.get(p.path.parent, ()))
    return {a.sidecar.mb_release_id for a in selected if a.sidecar and a.sidecar.mb_release_id}


def _comment(artist: Artist, stored: StoredRelease | None, inventory: Inventory | None) -> str:
    """The comment from the same source as the canonical name (#1001). An
    artist with NFOs has the one they agree on, or none, whatever MusicBrainz
    says: an NFO behind MusicBrainz is for updating, not for the page to
    override. One without has MusicBrainz's."""
    profiles = inventory.by_key.get(artist.key, ()) if inventory is not None else ()
    if profiles:
        return _nfo_says(profiles, lambda p: p.disambiguation)
    found = musicbrainz_name(artist, stored) if stored is not None else None
    return found.disambiguation if found else ""


def musicbrainz_name(
    artist: Artist, stored: StoredRelease, answer: Mapping[str, Any] | None = None
) -> Hint | None:
    """The artist as MusicBrainz names them, with its disambiguation: from
    `answer`, what it last said about the artist themselves, else the first
    stored release of their albums that credits them, and never from the
    network. None for an artist with neither."""
    if artist.mbid is None:
        return None
    if answer and answer.get("name"):
        # Kept under the ID asked about too, so a merged artist has the name of
        # the one they became, which is where their link leads.
        return Hint(artist.mbid, str(answer["name"]), 0, str(answer.get("disambiguation") or ""))
    for album in artist.albums:
        release = album.sidecar.mb_release_id if album.sidecar else None
        if release and (found := _musicbrainz_artist(stored(release), artist.mbid)):
            return found
    return None


def badges(
    artist: Artist, finding: navidrome.Finding | None = None, *, mismatch: bool = False
) -> tuple[str, ...]:
    """Shared warnings for the card and the artist page."""
    labels: tuple[str, ...] = (
        (finding.label,)
        if finding and finding.label != navidrome.MISSING and not finding.ignored
        else ()
    )
    if mismatch:
        labels = (*labels, FOLDER_MISMATCH)
    if artist.mbid is None:
        return (NOT_IDENTIFIED, *labels)
    return ("NFO conflict", *labels) if len(artist.nfo_paths) > 1 else labels


def library_count(albums: Sequence[Album], inventory: Inventory | None = None) -> int:
    """Global count for the consolidated status poll, without sorting or I/O."""
    return len(library_ids(albums, inventory))


def library_ids(albums: Sequence[Album], inventory: Inventory | None = None) -> frozenset[str]:
    """Eligible identities, without constructing or sorting artist groups."""
    credited = frozenset(
        identity
        for album in albums
        if album.state in {AlbumState.COMPLETE, AlbumState.INCOMPLETE}
        for credit in album.artist_credits
        if (identity := mbid(credit.mbid or "")) and identity not in SPECIAL_ARTIST_IDS
    )
    return (credited | nfo_keys(inventory)) if inventory is not None else credited


def nfo_keys(inventory: Inventory) -> frozenset[str]:
    """The artist pages an inventory's NFOs give, credited or not."""
    return frozenset(key for key in inventory.by_key if key not in SPECIAL_ARTIST_IDS)


def index_url(
    page: int = 1,
    q: str = "",
    *,
    nfo: str | None = None,
    artwork: str | None = None,
    albums: str | None = None,
    updates: str | None = None,
    new: bool = False,
    view: str | None = None,
) -> str:
    params = {"artist_page": str(page), "artist_q": q}
    if nfo:
        params["nfo"] = nfo
    if artwork:
        params["artwork"] = artwork
    if albums:
        params["albums"] = albums
    if updates:
        params["updates"] = updates
    if new:
        params["new"] = "true"
    if view is not None and view in VIEWS:
        params["view"] = view
    return "/artists?" + urlencode(params)


def detail_url(
    key: str,
    *,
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
) -> str:
    """An artist's page, in the list it was opened from. `find` names the NFO
    whose finder is open there (#938)."""
    params = {"page": str(page), "artist_page": str(artist_page), "artist_q": artist_q}
    if artist_nfo:
        params["artist_nfo"] = artist_nfo
    if artist_artwork:
        params["artist_artwork"] = artist_artwork
    if artist_albums:
        params["artist_albums"] = artist_albums
    if artist_updates:
        params["artist_updates"] = artist_updates
    if artist_new:
        params["artist_new"] = "true"
    if artist_view is not None and artist_view in VIEWS:
        params["artist_view"] = artist_view
    if find:
        params["find"] = find
    return f"/artist/{key}?{urlencode(params)}"


def page_vars(
    albums: Sequence[Album],
    page: int = 1,
    q: str | None = None,
    *,
    inventory: Inventory | None = None,
    stored: StoredRelease | None = None,
    nfo: str | None = None,
    artwork: str | None = None,
    album_filter: str | None = None,
    updates: str | None = None,
    update_levels: Mapping[str, Significance | None] | None = None,
    ignored_updates: frozenset[str] = frozenset(),
    ignored_artwork: Mapping[str, str] | None = None,
    queued_images: frozenset[str] | None = None,
    mismatches: frozenset[str] | None = None,
    new: bool = False,
    now: datetime | None = None,
    view: str = "list",
    root: Path | None = None,
) -> dict[str, object]:
    """The Artists page. `root` is the library's top folder, which **Can create
    NFO** works out its places under (#1181). `update_levels` holds each artist with an update and
    how far it reaches (`artist_updates.by_artist`, #1054), or None when the
    stored answers couldn't be read, which leaves that filter unavailable
    rather than empty. `ignored_updates` are the artists among them whose
    update the user has ignored (#1078): each keeps its badge, since the
    difference is still real, and the filter leaves it out, as the Library's
    does. `queued_images` are the artists waiting for an image (#1303), or None
    likewise when that couldn't be read."""
    # Across the whole library, not the page: a filter showing one Air still
    # shows an artist another Air shares a name with.
    all_artists = disambiguate(build_index(albums, inventory), stored, inventory)
    view = view if view in VIEWS else "list"
    if inventory is not None:
        all_artists = [
            replace(
                a,
                nfo_paths=inventory.for_artist(a.key).candidates,
                artwork_path=inventory.image_for(a.key),
            )
            for a in all_artists
        ]
    nfo = (
        nfo
        if nfo in {"with", "missing", "creatable", "conflict", "unidentified", "mismatch"}
        else None
    )
    creatable = (
        {k for k, place in nfo_places(all_artists, inventory, root).items() if place.folder}
        if inventory is not None and root is not None
        else set()
    )
    diagnoses = {"inaccessible": navidrome.INACCESSIBLE, "ambiguous": navidrome.AMBIGUOUS}
    artwork = artwork if artwork in {"with", "missing", "queued", *diagnoses} else None
    findings = (
        navidrome.findings(all_artists, inventory, root, ignored=ignored_artwork)
        if inventory is not None and root is not None
        else {}
    )
    queued = frozenset() if queued_images is None else queued_images
    album_filter = album_filter if album_filter in {"with", "none"} else None
    leveled = {} if update_levels is None else update_levels
    updates = updates if updates in {"any", *(s.value for s in UPDATE_LEVELS)} else None
    if update_levels is None:
        updates = None
    now = now or datetime.now(UTC)
    recent = {
        a.key
        for a in all_artists
        if any(
            album.sidecar
            and album.sidecar.added_at is not None
            and timedelta(0) <= now - album.sidecar.added_at < timedelta(days=7)
            for album in a.albums
        )
    }
    complete_inventory = inventory is not None and inventory.identities_complete
    complete_artwork = complete_inventory and inventory is not None and not inventory.image_errors
    # Preserve positive observations. An unavailable filter must not yield a
    # misleading empty result, including when it arrived via a bookmarked URL.
    if nfo == "mismatch" and (not complete_inventory or mismatches is None):
        nfo = None
    if nfo in {"missing", "creatable", "conflict"} and not complete_inventory:
        nfo = None
    if (
        (artwork == "missing" and not complete_artwork)
        or (artwork in diagnoses and not complete_inventory)
        or (artwork == "queued" and queued_images is None)
    ):
        artwork = None
    selected = {"nfo": nfo, "artwork": artwork, "albums": album_filter, "updates": updates}
    query = (q or "").strip()[:100]
    searched = [a for a in all_artists if alphabetical(query) in alphabetical(a.name)]

    def updated(a: Artist, wanted: str | None) -> bool:
        if not wanted:
            return True
        if a.key not in leveled or a.key in ignored_updates:
            return False
        level = leveled[a.key]
        return wanted == "any" or (level is not None and level.value == wanted)

    def matches(a: Artist, chosen: dict[str, str | None], fresh: bool) -> bool:
        nf, art, owned = chosen["nfo"], chosen["artwork"], chosen["albums"]
        return updated(a, chosen["updates"]) and (
            (
                not nf
                or (nf == "with" and bool(a.nfo_paths))
                or (nf == "missing" and not a.nfo_paths)
                or (nf == "creatable" and a.key in creatable)
                or (nf == "mismatch" and mismatches is not None and a.key in mismatches)
                or (nf == "conflict" and len(a.nfo_paths) > 1)
                or (nf == "unidentified" and a.mbid is None)
            )
            and (
                not art
                or (art == "with" and a.artwork_path is not None)
                or (art == "missing" and a.artwork_path is None and a.key not in findings)
                or (art == "queued" and a.key in queued)
                or (
                    art in diagnoses
                    and a.key in findings
                    and not findings[a.key].ignored
                    and findings[a.key].label == diagnoses[art]
                )
            )
            and (not owned or bool(a.albums) == (owned == "with"))
            and (not fresh or a.key in recent)
        )

    rows = [a for a in searched if matches(a, selected, new)]
    pages = max(1, (len(rows) + 29) // 30)
    page = min(max(1, page), pages)

    def location(
        number: int = 1, *, fresh: bool = new, change: tuple[str, str | None] | None = None
    ) -> str:
        """This page's URL, with one filter set to another value if asked."""
        chosen = dict(selected)
        if change is not None:
            chosen[change[0]] = change[1]
        return index_url(
            number,
            query,
            nfo=chosen["nfo"],
            artwork=chosen["artwork"],
            albums=chosen["albums"],
            updates=chosen["updates"],
            new=fresh,
            view=view,
        )

    def unavailable(key: str, value: str) -> bool:
        return (
            (
                key == "nfo"
                and value in {"missing", "creatable", "conflict"}
                and not complete_inventory
            )
            or (
                key == "nfo"
                and value == "mismatch"
                and (not complete_inventory or mismatches is None)
            )
            or (key == "artwork" and value == "missing" and not complete_artwork)
            or (key == "artwork" and value in diagnoses and not complete_inventory)
            or (key == "artwork" and value == "queued" and queued_images is None)
            or (key == "updates" and update_levels is None)
        )

    def partial(key: str, value: str) -> bool:
        # A count from an incomplete inventory is a lower bound. Albums come
        # from tags, so only the artists known from their NFOs alone are unsure.
        if key == "artwork":
            return not complete_artwork
        if key == "albums":
            return value == "none" and not complete_inventory
        return not complete_inventory

    facets = [
        {
            "key": key,
            "title": title,
            "clear_label": clear_label,
            "selected": selected[key],
            "clear_url": location(change=(key, None)),
            "choices": [
                {
                    "value": value,
                    "label": label,
                    "active": selected[key] == value,
                    "count": None
                    if unavailable(key, value)
                    else sum(matches(a, {**selected, key: value}, new) for a in searched),
                    "partial": partial(key, value),
                    "url": location(change=(key, value)),
                }
                for value, label in choices
            ],
        }
        for key, title, clear_label, choices in (
            (
                "nfo",
                "NFO",
                "Any NFO status",
                (
                    ("with", "With NFO"),
                    ("missing", "Without NFO"),
                    ("creatable", "Can create NFO"),
                    ("mismatch", FOLDER_MISMATCH),
                    ("conflict", "Conflicting NFOs"),
                    ("unidentified", NOT_IDENTIFIED),
                ),
            ),
            (
                "artwork",
                "Artwork",
                "Any Artwork status",
                (
                    ("with", "With artwork"),
                    ("missing", "Missing artwork"),
                    # As the label on their tiles says (#1303).
                    ("queued", "Image queued"),
                    *diagnoses.items(),
                ),
            ),
            (
                "albums",
                "Albums",
                "With or without albums",
                (("with", "With albums"), ("none", "No albums")),
            ),
            # As the Library's updates menu: all of them, then by how far
            # they reach, furthest first.
            (
                "updates",
                "Updates",
                "Any update status",
                (
                    ("any", "All updates"),
                    *((level.value, level.value.capitalize()) for level in UPDATE_LEVELS),
                ),
            ),
        )
    ]
    return {
        "rows": rows[(page - 1) * 30 : page * 30],
        "q": query,
        "page": page,
        "pages": pages,
        "total": len(rows),
        "count": len(all_artists),
        "view": view,
        "view_urls": {
            choice: index_url(
                page,
                query,
                nfo=nfo,
                artwork=artwork,
                albums=album_filter,
                updates=updates,
                new=new,
                view=choice,
            )
            for choice in VIEWS
        },
        "badges": {
            a.key: badges(
                a, findings.get(a.key), mismatch=mismatches is not None and a.key in mismatches
            )
            for a in all_artists
        },
        # The update's chip on a card, as an album's tile carries one (#1054).
        "update_levels": leveled,
        "queued_images": queued,
        "nfo": nfo,
        "artwork": artwork,
        "albums": album_filter,
        "updates": updates,
        "new": new,
        "facets": facets,
        "new_count": sum(matches(a, selected, True) for a in searched),
        "new_url": location(fresh=not new),
        "clear_url": index_url(1, query, view=view),
        "filtered": bool(nfo or artwork or album_filter or updates or new),
        "new_ids": recent,
        "detail_urls": {
            a.key: detail_url(
                a.key,
                artist_page=page,
                artist_q=query,
                artist_nfo=nfo,
                artist_artwork=artwork,
                artist_albums=album_filter,
                artist_updates=updates,
                artist_new=new,
                artist_view=view,
            )
            for a in rows[(page - 1) * 30 : page * 30]
        },
        "image_urls": {a.key: inventory.image_url(a.key) for a in rows[(page - 1) * 30 : page * 30]}
        if inventory is not None
        else {},
        "url": location(page),
        "previous": location(page - 1) if page > 1 else None,
        "next": location(page + 1) if page < pages else None,
    }

"""An explicit spelling correction within one artist folder's parent (#1420).

Only credits establish ownership. Punctuation and accents find a candidate
among the ancestors of those albums, never an artist for an unknown album.
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import re
import stat
import sys
import unicodedata
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path

from . import artist_nfo, artists, scanner
from .job_store import FolderMove
from .models import Album, is_bandcamp_url

_DEVICE = re.compile(r"(?:con|prn|aux|nul|conin\$|conout\$|(?:lpt|com)[1-9¹²³])", re.IGNORECASE)
_UNSAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f-\x9f]')
_SYMBOL, _FLAGS = {
    "darwin": ("renameatx_np", 0x4),  # RENAME_EXCL
    "linux": ("renameat2", 1),  # RENAME_NOREPLACE
}.get(sys.platform, ("", 0))
_RENAME = getattr(ctypes.CDLL(None, use_errno=True), _SYMBOL, None) if _SYMBOL else None


def _safe(name: str) -> bool:
    return bool(
        name
        and not _UNSAFE.search(name)
        and not name.endswith((".", " "))
        and not _DEVICE.fullmatch(name.partition(".")[0].rstrip())
        and len(os.fsencode(name)) <= 255
    )


def _letters(name: str) -> str:
    # Keep symbols (including emoji) and non-accent marks. They are part
    # of the spelling. A punctuation-only name supplies no evidence.
    if not any(c.isalnum() for c in name):
        return ""
    return "".join(
        c
        for c in unicodedata.normalize("NFD", name.lower())
        if not (
            unicodedata.combining(c)
            or unicodedata.category(c).startswith("P")
            or c.isspace()
            or _UNSAFE.match(c)
        )
    )


def _digest(*values: object) -> str:
    return hashlib.sha256(repr(values).encode()).hexdigest()


@dataclass(frozen=True)
class Folder:
    path: Path  # relative to the library
    credit: str
    albums: tuple[Album, ...]

    @property
    def mismatch(self) -> bool:
        # The plugin ignores case, but compares the actual Unicode sequences.
        return self.path.name.lower() != self.credit.lower()

    @property
    def evidence(self) -> str:
        return _digest(str(self.path), self.credit)


def owned(
    albums: Sequence[Album], inventory: artist_nfo.Inventory, root: Path
) -> dict[str, Folder]:
    """Use the full scan, including albums still waiting in the Inbox."""
    if not inventory.identities_complete:
        return {}
    blocked = artists.album_folders(inventory, root)
    names: dict[str, set[str]] = defaultdict(set)
    candidates: dict[str, set[Path]] = defaultdict(set)
    beneath: dict[Path, list[Album]] = defaultdict(list)
    matches: dict[Path, set[str]] = defaultdict(set)
    known: set[tuple[str, ...]] = set()
    for album in albums:
        for credit in album.artist_credits:
            if (key := artists.mbid(credit.mbid or "")) and key not in artists.SPECIAL_ARTIST_IDS:
                names[key].add(credit.name)
        for folder in album.folders:
            if folder.is_relative_to(root):
                parts = folder.relative_to(root).parts
                known.add(parts)
                blocked.add(parts)
    # A sidecar, album.nfo or audio directory that could not be resolved
    # can't attest to whose albums would move.
    resolved = root.resolve()
    unknown = {
        folder.relative_to(resolved).parts
        for folder in inventory.album_dirs
        if folder.is_relative_to(resolved)
    } - known
    uncertain = {p[:i] for p in unknown for i in range(1, len(p))}
    for album in albums:
        parents: set[Path] = set()
        for folder in album.folders:
            if not folder.is_relative_to(root):
                continue
            parts = folder.relative_to(root).parts
            for i in range(1, len(parts)):
                if parts[:i] in blocked:
                    break
                parents.add(Path(*parts[:i]))
        for parent in parents:
            beneath[parent].append(album)
            letters = _letters(parent.name)
            if letters:
                for credit in album.artist_credits:
                    key = credit.mbid or ""
                    if key in names and _letters(credit.name) == letters:
                        candidates[key].add(parent)
                        matches[parent].add(key)

    result: dict[str, Folder] = {}
    for key, choices in candidates.items():
        if len(names[key]) != 1 or len(choices) != 1:
            continue
        path = next(iter(choices))
        if path.parts in uncertain or not inventory.credits_folder(resolved / path, key):
            continue
        # Two collaborators whose names reduce to the same spelling are
        # indistinguishable here, even if they share every album.
        if len(matches[path]) != 1:
            continue
        result[key] = Folder(path, next(iter(names[key])), tuple(beneath[path]))
    return result


def changes(before: str, after: str) -> list[tuple[str, str]]:
    """A legible description even for a combining mark or lookalike dash."""

    def describe(value: str) -> str:
        return (
            ", ".join(f"{c} (U+{ord(c):04X} {unicodedata.name(c, 'unnamed')})" for c in value)
            or "—"
        )

    return [
        (describe(before[i:j]), describe(after[k:l]))
        for op, i, j, k, l in SequenceMatcher(None, before, after, autojunk=False).get_opcodes()
        if op != "equal"
    ]


@dataclass(frozen=True)
class Plan:
    source: Path
    target: Path
    nfo: Path
    identity: str
    albums: int
    tracks: int
    bandcamp: bool
    token: str
    aliases: tuple[tuple[str, str], ...]
    undo: int | None


class Unavailable(ValueError):
    """The folder or its destination cannot safely take this spelling."""


def _identity(info: os.stat_result) -> str:
    if not stat.S_ISDIR(info.st_mode) or not info.st_ino:
        raise Unavailable("The artist folder can’t be identified safely.")
    return f"{info.st_dev}:{info.st_ino}"


def _check_names(names: list[str], source: str, target: str) -> None:
    wanted = unicodedata.normalize("NFC", target).casefold()
    if source not in names:
        raise Unavailable("The artist folder has changed. Check it again.")
    if any(n != source and unicodedata.normalize("NFC", n).casefold() == wanted for n in names):
        raise Unavailable("An entry with the proposed name already exists in this folder.")


def plan(
    root: Path,
    key: str,
    folder: Folder,
    inventory: artist_nfo.Inventory,
    undo: FolderMove | None = None,
) -> Plan:
    """The page, review and final check all use the same rules. No path
    comes from the request, including on Undo."""
    source = folder.path
    current = root / source
    target = folder.credit
    if undo:
        original = Path(undo.before)
        if (
            str(source) != undo.after
            or original.parent != source.parent
            or source.name != folder.credit
            or _letters(original.name) != _letters(folder.credit)
            or original.name.lower() == source.name.lower()
        ):
            raise Unavailable("This folder no longer matches that rename.")
        target = original.name
    elif not folder.mismatch:
        raise Unavailable("The folder already matches the credited name.")
    if _RENAME is None:
        raise Unavailable("This system can’t guarantee a rename without replacement.")
    if not _safe(target):
        raise Unavailable("This spelling isn’t a safe folder name on all systems.")
    profiles = [p for p in inventory.profiles if p.path.is_relative_to(current)]
    if len(inventory.by_key.get(key, ())) > 1 or any(
        p.mbid != key or p.path.parent != current for p in profiles
    ):
        raise Unavailable("A conflicting or unidentified artist NFO prevents this rename.")
    nfo = profiles[0].path if profiles else current / "artist.nfo"
    if any(not p.is_relative_to(current) for a in folder.albums for p in a.folders):
        raise Unavailable("Part of an album is outside this folder.")
    if current.resolve(strict=True) != root.resolve(strict=True) / source:
        raise Unavailable("The artist folder is reached through a link.")
    identity = _identity(current.lstat())
    if undo and identity != undo.identity:
        raise Unavailable("The artist folder has been replaced.")
    _check_names(os.listdir(current.parent), source.name, target)
    destination = source.with_name(target)
    bandcamp = any(
        a.bandcamp_comment_urls
        or (
            a.sidecar
            and (
                a.sidecar.bandcamp
                or a.sidecar.bandcamp_downloaded
                or is_bandcamp_url(a.sidecar.store_url)
            )
        )
        for a in folder.albums
    )
    aliases = []
    for a in folder.albums:
        new_id = scanner.moved_id(a, root / destination / a.path.relative_to(current))
        if a.id != new_id:
            aliases.append((a.id, new_id))
    members = sorted(
        (a.id, tuple(str(p.relative_to(current)) for p in a.folders), a.track_count)
        for a in folder.albums
    )
    event = undo.event_id if undo else None
    token = _digest(key, str(source), target, nfo.name, identity, members, bandcamp, event)
    return Plan(
        source,
        destination,
        nfo,
        identity,
        len(members),
        sum(a.track_count for a in folder.albums),
        bandcamp,
        token,
        tuple(aliases),
        event,
    )


def rename(root: Path, move: Plan) -> None:
    """Pin the parent, list its real entries, then forbid replacement even
    if another process creates the exact destination after the listing.
    APFS may resolve both spellings to the same directory."""
    parent = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in move.source.parent.parts:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            os.close(parent)
            parent = child
        src, dst = move.source.name, move.target.name
        _check_names(os.listdir(parent), src, dst)
        if _identity(os.stat(src, dir_fd=parent, follow_symlinks=False)) != move.identity:
            raise Unavailable("The artist folder has been replaced.")
        _exclusive(parent, src, dst)
    finally:
        os.close(parent)


def _exclusive(parent: int, src: str, dst: str) -> None:
    # Plain POSIX rename would silently remove an empty destination.
    assert _RENAME is not None  # checked before a plan is offered
    if _RENAME(parent, os.fsencode(src), parent, os.fsencode(dst), _FLAGS) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), dst)

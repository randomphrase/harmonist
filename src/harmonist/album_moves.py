"""Move whole, uniquely identified album folders for one artwork finding.

The request names the artist and a token for the displayed move, never a path. A fresh walk
has to produce the same move under reservation, whether for a single Inbox
album or the whole group shown on the artist page. Undo takes its destinations
only from the completed move, and checks the albums and directories again.
"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Sequence
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from . import activity_store, audit, folder_ops, navidrome
from .folder_ops import Unavailable

if TYPE_CHECKING:
    from .artist_nfo import Inventory
    from .background import Jobs
    from .models import Album


@dataclass(frozen=True)
class Folder:
    album_id: str
    source: Path
    target: Path
    identity: str
    origin: str
    destination: str

    def reverse(self) -> Folder:
        return replace(
            self,
            source=self.target,
            target=self.source,
            origin=self.destination,
            destination=self.origin,
        )


@dataclass(frozen=True)
class Recorded:
    event_id: int
    action_id: str
    # Album ID, former path, current path and directory identity.
    folders: tuple[tuple[str, str, str, str], ...]


@dataclass(frozen=True)
class Plan:
    folders: tuple[Folder, ...]
    nfo: Path
    artist: str
    token: str
    undo: int | None


def _vacant(names: Sequence[str], target: Path) -> None:
    wanted = folder_ops.name_key(target.name)
    if any(folder_ops.name_key(name) == wanted for name in names):
        raise Unavailable(f"“{target}” already exists. Harmonist won’t merge or replace folders.")


def rename(root: Path, move: Folder) -> None:
    """A normal POSIX rename can silently replace even an empty directory."""
    with (
        folder_ops.directory(root, move.source.parent) as src,
        folder_ops.directory(root, move.target.parent) as dst,
    ):
        if (
            folder_ops.identity(os.fstat(src)) != move.origin
            or folder_ops.identity(os.fstat(dst)) != move.destination
        ):
            raise Unavailable("A parent folder has changed. Reload the page and try again.")
        _vacant(os.listdir(dst), move.target)
        name = move.source.name
        if folder_ops.identity(os.stat(name, dir_fd=src, follow_symlinks=False)) != move.identity:
            raise Unavailable("An album folder has been replaced.")
        folder_ops.rename(src, name, dst, move.target.name)


def _contents(folder: int) -> list[tuple[str, int, int, int]]:
    """Include accompanying files in the move. A relative link could
    change its meaning and a mounted tree cannot move with its parent."""
    files = []
    device = os.fstat(folder).st_dev
    for name in os.listdir(folder):
        info = os.stat(name, dir_fd=folder, follow_symlinks=False)
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise Unavailable("An album folder contains a link or special file.")
        if info.st_dev != device:
            raise Unavailable("An album folder contains a separate filesystem.")
        files.append((name, info.st_ino, info.st_size, info.st_mtime_ns))
        if stat.S_ISDIR(info.st_mode):
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
            try:
                files.extend(
                    (f"{name}/{path}", ino, size, stamp)
                    for path, ino, size, stamp in _contents(child)
                )
            finally:
                os.close(child)
    return sorted(files)


def plan(
    root: Path,
    key: str,
    albums: Sequence[Album],
    inventory: Inventory,
    finding: navidrome.Finding | None,
    undo: Recorded | None = None,
    *,
    album_id: str | None = None,
) -> Plan:
    """Only a whole album with an unchanged release ID can move. A common
    ancestor of separate folders is not evidence that it belongs to them."""
    if not folder_ops.supported():
        raise Unavailable("This system can’t guarantee a move without replacing files.")
    if not inventory.identities_complete:
        raise Unavailable("The library scan is incomplete.")
    resolved = root.resolve(strict=True)
    markers = inventory.album_dirs
    indexed = {a.id: a for a in albums}
    evidence: object = None
    if undo:
        requests = [
            (aid, Path(after), Path(before), stamp) for aid, before, after, stamp in undo.folders
        ]
    else:
        if not finding or len(finding.placements) != 1:
            raise Unavailable("There isn’t a single destination for these albums.")
        (placement,) = finding.placements
        if placement.folder is None:
            raise Unavailable("An album folder can’t move inside itself.")
        destination = resolved / placement.folder
        if any(
            p.path.parent == root / placement.folder and p.mbid != key for p in inventory.profiles
        ) or (
            any(d.is_relative_to(destination) for d in markers)
            and not inventory.credits_folder(destination, key)
        ):
            raise Unavailable(
                "The destination may belong to another artist. Check its albums and NFO."
            )
        requests = [
            (a.id, a.path.relative_to(root), placement.folder / a.path.name, "")
            for a in placement.albums
        ]
        if album_id is not None:
            # The whole search must still identify this album and one clear
            # destination. A sibling moving first changes the search, but
            # doesn't change this album's reviewed paths, files or artist artwork.
            selected = [r for r in requests if r[0] == album_id]
            if len(selected) != 1:
                raise Unavailable("This album is no longer a suggested move.")
            name = folder_ops.name_key(selected[0][2].name)
            if sum(folder_ops.name_key(r[2].name) == name for r in requests) != 1:
                raise Unavailable("Two albums would have the same destination folder.")
            requests = selected
            evidence = (
                inventory.pictures.lookup,
                tuple(p.image_stamp for p in inventory.by_key.get(key, ())),
                tuple((p, inventory.pictures.files.get(p)) for p in finding.pictures),
            )
        else:
            evidence = finding.evidence(key, inventory, root)

    folders = []
    targets: set[tuple[Path, str]] = set()
    members = []
    for aid, source, target, previous in sorted(requests):
        album = indexed.get(aid)
        if (
            not album
            or not album.sidecar
            or album.sidecar.mb_release_id != aid
            or len(album.artist_credits) != 1
            or album.artist_credits[0].mbid != key
            or album.path != root / source
        ):
            raise Unavailable("Each album must have a unique release ID and the same artist.")
        if len(album.folders) != 1:
            raise Unavailable(
                "This album spans several folders. Only a single album folder can move intact."
            )
        if (
            not source.parts
            or source.name != target.name
            or target.is_relative_to(source)
            or source.is_relative_to(target)
        ):
            raise Unavailable("The album can’t move to that folder.")
        current = root / source
        if (
            any(d != resolved / source and d.is_relative_to(resolved / source) for d in markers)
            or any(p.is_relative_to(current) for p in inventory.paths)
            or any(p in markers for p in (resolved / target).parents)
            or any(p in markers for p in (resolved / source).parents)
        ):
            raise Unavailable(
                "The move would include another album, an artist NFO or a shared folder."
            )
        if any(p.is_relative_to(source) for p in inventory.pictures.links.values()):
            raise Unavailable("An artist artwork link points inside this album folder.")
        dest = (target.parent, folder_ops.name_key(target.name))
        if dest in targets:
            raise Unavailable("Two albums would have the same destination folder.")
        targets.add(dest)
        with (
            folder_ops.directory(root, source.parent) as src,
            folder_ops.directory(root, target.parent) as dst,
        ):
            info = os.stat(source.name, dir_fd=src, follow_symlinks=False)
            stamp = folder_ops.identity(info)
            if previous and previous != stamp:
                raise Unavailable("An album folder has been replaced.")
            if info.st_dev != os.fstat(dst).st_dev:
                raise Unavailable("The folders are on different filesystems.")
            _vacant(os.listdir(dst), target)
            folders.append(
                Folder(
                    aid,
                    source,
                    target,
                    stamp,
                    folder_ops.identity(os.fstat(src)),
                    folder_ops.identity(os.fstat(dst)),
                )
            )
        with folder_ops.directory(root, source) as fd:
            members.append((album.title, album.track_count, _contents(fd)))
    event = undo.event_id if undo else None
    profile = inventory.for_artist(key).profile
    nfo = profile.path if profile else root / folders[0].source.parent / "artist.nfo"
    token = hashlib.sha256(
        repr((key, evidence, event, folders, members, nfo.relative_to(root))).encode()
    ).hexdigest()
    return Plan(tuple(folders), nfo, indexed[folders[0].album_id].artist, token, event)


@dataclass(frozen=True)
class Offer:
    move: Plan | None = None
    reason: str = ""


def offer(
    root: Path,
    key: str,
    albums: Sequence[Album],
    inventory: Inventory,
    finding: navidrome.Finding | None,
    *,
    available: bool,
) -> Offer:
    """Both pages offer the same immediate action for the displayed evidence."""
    if not finding or not finding.placements:
        return Offer()
    if not available:
        return Offer(reason="A move needs saved preferences and History for Undo.")
    try:
        return Offer(plan(root, key, albums, inventory, finding))
    except Unavailable as exc:
        return Offer(reason=str(exc))
    except OSError:
        return Offer(
            reason="Harmonist couldn’t verify the album folders. Check the paths and permissions."
        )


def undo_button(
    root: Path,
    key: str,
    albums: Sequence[Album],
    inventory: Inventory,
    history: Sequence[activity_store.StoredEvent],
    last: Recorded | None,
    *,
    album_id: str | None = None,
) -> dict[int, Plan]:
    """The artist sees one Activity outcome. An album sees its own
    audit line from that action. Either button restores the entire group."""
    if not last or not last.action_id:
        return {}
    if album_id and not any(row[0] == album_id for row in last.folders):
        return {}
    row = next(
        (
            e
            for e in history
            if e.action_id == last.action_id
            and (e.album_id == album_id if album_id else e.source == activity_store.Source.ACTIVITY)
        ),
        None,
    )
    if not row:
        return {}
    try:
        return {row.id: plan(root, key, albums, inventory, None, last)}
    except Unavailable, OSError:
        # Keep the history visible even when the folders can't go back.
        return {}


async def apply(jobs: Jobs, root: Path, key: str, move: Plan) -> None:
    """Record intent before the first rename and each completed step.
    A failed group goes back in reverse order, still without replacement."""
    event = await audit.record_async(
        jobs.store.events,
        "album.folder.move",
        artist_id=key,
        undo=move.undo,
        paths=[(str(f.source), str(f.target)) for f in move.folders],
    )
    if event is None:
        raise Unavailable("Couldn’t record this move in History.")
    done: list[Folder] = []
    try:
        for folder in move.folders:
            await jobs.write_io.run(partial(rename, root, folder))
            done.append(folder)
            if (
                await audit.record_async(
                    jobs.store.events,
                    "album.folder.moved",
                    artist_id=key,
                    album_id=folder.album_id,
                    source=folder.source,
                    destination=folder.target,
                )
                is None
            ):
                raise Unavailable("Couldn’t record the album move.")
        await jobs.store.record_album_move(event, move)
    except (Unavailable, OSError, activity_store.StoreUnavailableError) as exc:
        remaining = []
        for folder in reversed(done):
            try:
                await jobs.write_io.run(partial(rename, root, folder.reverse()))
            except OSError, Unavailable:
                remaining.append(str(folder.target))
                continue
            await audit.record_async(
                jobs.store.events,
                "album.folder.restored",
                artist_id=key,
                album_id=folder.album_id,
                source=folder.target,
                destination=folder.source,
            )
        if remaining:
            raise Unavailable(
                "The move stopped. Check the folders still at " + ", ".join(remaining)
            ) from exc
        if isinstance(exc, OSError):
            raise Unavailable(
                "Couldn’t move the folders. Check permissions and available space."
            ) from exc
        raise

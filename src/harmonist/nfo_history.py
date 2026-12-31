"""Artist NFO writes as Harmonist records them, and Undo (#917, #981).

Each write records every field it changed, before and after, as a tagging does
(`docs/design/history.md`), and nothing else: no copy of the file. That is what
lets an Undo work after another program has rewritten the file around it. Undo
puts back the fields still holding what the write put there and leaves anything
changed since alone, and is itself a write, recorded the same way.

A write can also put a picture beside the file (#1020), recorded by its name
and digest. Undo removes it while it is still that file, as it puts back a
field still holding what was written, and leaves one replaced since alone. One
a person chose takes the place of what was there (#1400): a copy of that is
kept in `artwork_store` first, as album artwork's is, and Undo puts it back.

`create` makes an NFO where there was none (#1181), recorded as a write whose
fields were all empty before, with the digest of the file it made. Undoing that
one removes the file, and only while it is still that file: changed since, it
holds something Harmonist didn't put there. A file created with no more than a
name and an ID is filled in later (`unfilled`, #1186), and that write is
recorded with the digest of the whole file too. So there's one Undo for the
file at any time, on the newer of the two, and it removes the file: undoing the
filling in alone would leave a file waiting to be filled in again.

A write is recorded under the page key the file has afterwards, its artist ID
or the hash of its path, with the key it had before beside it, so the History
of both pages shows it (see the 12->13 migration in `activity_store`).
"""

from __future__ import annotations

import logging
import os
import threading
import weakref
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from . import (
    activity_store,
    artist_nfo,
    artists,
    artwork_store,
    audit,
    id_registry,
    images,
    nfo_writer,
)
from .activity_store import Source, StoredEvent
from .tag_history import IdRef

log = logging.getLogger(__name__)

#: The audit event an NFO write records, and that its change detail hangs off.
WRITE_EVENT = "nfo.write"
#: What a write that replaces an artist's image records before it does (#1400).
REPLACE_EVENT = "artist.image.replace"

#: Keeps a failure's detail out of the Activity feed, for one already reported
#: there, or one that drawing a page would report on every redraw.
_LOG_ONLY = {"_activity": True}

_locks_guard = threading.Lock()
_locks: weakref.WeakValueDictionary[Path, threading.RLock] = weakref.WeakValueDictionary()


@contextmanager
def serialized(path: Path) -> Iterator[None]:
    """Check, mutate and record one NFO under the same process-local lock.

    Undo also holds this while planning, and the app holds it through Activity
    and inventory publication. Resolve aliases off the event loop. Other apps
    do not share the lock, so the expected-byte and picture checks still apply.
    """
    canonical = path.resolve()
    with _locks_guard:
        lock = _locks.setdefault(canonical, threading.RLock())
    with lock:
        yield


class UndoUnavailableError(Exception):
    """The write can't be undone: its file has gone, or can't be read."""


class PictureWriteError(nfo_writer.NfoWriteError):
    """A picture couldn't be put beside the NFO, and nothing else was written."""


class PictureChangedError(PictureWriteError):
    """The folder's picture isn't the one the page showed (#1400), so the
    choice made there was between other images."""


@dataclass(frozen=True)
class Shown:
    """The artist's picture as a page showed it (#1400), which one chosen there
    replaces: the file, or None for no picture, and its digest."""

    path: Path | None = None
    digest: str = ""

    def check(self, held: Sequence[tuple[Path, bytes]]) -> None:
        """Raise `PictureChangedError` unless it's still what the folder shows,
        where `held` is its `artist.*`, the one shown first. With none of
        those, it's one under another name, such as `folder.jpg`."""
        now = ""
        if held:
            now = images.digest(held[0][1])
        elif self.path is not None and self.path.exists():
            now = images.digest(self.path.read_bytes())
        if now != self.digest:
            raise PictureChangedError("The artist's image has just changed, so nothing was written")


@dataclass(frozen=True)
class Written:
    """What one write did: the page the file is on now, and the artist's name
    there, for the Activity feed, and the picture it put beside the file or
    took away, by name."""

    key: str
    label: str
    changes: dict[str, tuple[str | None, str | None]]
    picture: str | None = None
    #: Why a picture the write was given couldn't be put there, when its
    #: fields were written all the same.
    picture_error: str | None = None
    #: The files changed, but their durable Undo record could not be completed.
    history_error: str | None = None


@dataclass(frozen=True)
class Credit:
    """Where a field a write filled in came from (#1018): the article, and the
    revision of it whose text was written, and the Wikidata item MusicBrainz
    linked the artist to when it was found (#1074). Once MusicBrainz links
    another item, the text may describe someone else, and an update offers
    the new item's in its place. None for a write before the item was
    recorded, which has nothing to compare."""

    url: str
    revision: str
    item: str | None = None


@dataclass(frozen=True)
class CreditedBiography:
    """The text of a matching History entry, for a replacement's before value."""

    text: str
    credit: Credit


@dataclass(frozen=True)
class PictureCredit:
    """Where a picture a write put beside the file came from (#1020): the
    service, the page to credit it to, and what else its terms ask for.
    fanart.tv's images credit fanart.tv, and the copyright holder where it has
    one recorded; a Commons picture is CC BY or CC BY-SA, which ask for the
    author and the licence."""

    source: str
    url: str
    author: str = ""
    licence: str = ""
    licence_url: str = ""

    @classmethod
    def of(cls, stored: Mapping[str, Any]) -> PictureCredit | None:
        """The credit a stored picture record carries, or None for one that
        names no source, such as a picture an Undo took away."""
        if not stored.get("source") or not stored.get("url"):
            return None
        return cls(
            str(stored["source"]),
            str(stored["url"]),
            str(stored.get("author") or ""),
            str(stored.get("licence") or ""),
            str(stored.get("licence_url") or ""),
        )


@dataclass(frozen=True)
class NewPicture:
    """A picture to put beside an NFO that has none: a JPEG or a PNG, named
    for what it is."""

    data: bytes
    credit: PictureCredit

    @property
    def name(self) -> str:
        return picture_name(images.mime_of(self.data))


def picture_name(mime: str | None) -> str:
    """The name a picture of this type is written under: Navidrome's, and Plex
    reads it too."""
    return "artist.png" if mime == "image/png" else "artist.jpg"


@dataclass(frozen=True)
class KeptPicture:
    """A picture a write took the place of (#1400): the name it had, and the
    digest its copy in `artwork_store` is found by."""

    file: str
    digest: str


@dataclass(frozen=True)
class PictureChange:
    """A picture one write put beside the file or took away, as History shows
    it."""

    file: str
    digest: str
    added: bool
    credit: PictureCredit | None = None
    #: What it took the place of, the one that was shown first.
    replaced: tuple[KeptPicture, ...] = ()

    #: Drawn through the same before-and-after pair as a field's change,
    #: which asks whether a row holds IDs.
    is_id = False


@dataclass(frozen=True)
class Change:
    """One field of a write, before and after, as History shows it."""

    field: str
    before: str | None
    after: str | None
    #: The names known for the IDs in this row.
    names: tuple[tuple[str, str], ...] = ()
    #: Where `after` came from, for a field filled in from elsewhere.
    credit: Credit | None = None

    @property
    def label(self) -> str:
        return nfo_writer.LABELS.get(self.field, self.field)

    @property
    def is_id(self) -> bool:
        return self.field == "musicbrainzartistid"

    @property
    def is_filled(self) -> bool:
        """A field filled in from elsewhere, which runs to paragraphs."""
        return self.field in nfo_writer.FILLED

    def parts(self, value: str | None) -> tuple[IdRef | str, ...]:
        """The ID in an ID row's value, named where the name is known."""
        if not value:
            return ()
        return (IdRef(value, dict(self.names).get(value), "artist"),)


@dataclass(frozen=True)
class UndoPlan:
    path: Path
    expected: bytes
    #: What each field still holding what the write put there goes back to.
    revert: dict[str, str | None]
    #: The fields changed since the write, and a picture replaced since, by its
    #: file's name: each is left alone.
    kept: tuple[str, ...]
    #: The picture the write put there, while it is still that file, to
    #: remove, and its digest, which the removal checks again.
    picture: tuple[Path, str] | None = None
    #: What that picture took the place of (#1400), to put back in its place.
    restore: tuple[KeptPicture, ...] = ()
    #: The page the write created the file from (#1181), which undoing it goes
    #: back to: the whole file is removed, by `remove`. None for a write into
    #: a file that was already there.
    created_from: str | None = None


@dataclass(frozen=True)
class HistoryWrite:
    """One write as the artist page's History shows it."""

    event_id: int
    file: str
    changes: tuple[Change, ...]
    undoable: bool
    picture: PictureChange | None = None
    #: The write made the file (#1181), or filled in one only just created
    #: (#1186), so its Undo removes it.
    created: bool = False


def page_key(path: Path, data: bytes) -> str:
    """The artist page a file holding `data` belongs to, as `Profile.key` says."""
    return _artist_id(data) or id_registry.get_or_mint(path)


def _artist_id(data: bytes) -> str | None:
    found = nfo_writer.values(data, {"musicbrainzartistid": None})["musicbrainzartistid"]
    return artists.mbid(found or "")


def label(path: Path, data: bytes) -> str:
    """The artist's name in the file, or its folder's, as the artist list uses."""
    return nfo_writer.values(data, {"name": None})["name"] or path.parent.name


def write(
    path: Path,
    *,
    root: Path,
    expected: bytes,
    wanted: Mapping[str, str | None],
    credits: Mapping[str, Credit] | None = None,
    picture: NewPicture | None = None,
    replacing: Shown | None = None,
    remove_picture: tuple[Path, str] | None = None,
    restore: Sequence[KeptPicture] = (),
    filling: bool = False,
) -> Written | None:
    with serialized(path):
        return _write(
            path,
            root=root,
            expected=expected,
            wanted=wanted,
            credits=credits,
            picture=picture,
            replacing=replacing,
            remove_picture=remove_picture,
            restore=restore,
            filling=filling,
        )


def _write(
    path: Path,
    *,
    root: Path,
    expected: bytes,
    wanted: Mapping[str, str | None],
    credits: Mapping[str, Credit] | None,
    picture: NewPicture | None,
    replacing: Shown | None,
    remove_picture: tuple[Path, str] | None,
    restore: Sequence[KeptPicture],
    filling: bool,
) -> Written | None:
    """Write `wanted` into the NFO at `path`, which holds `expected`, and record
    each field it changed, with where `credits` says any of them came from.

    `filling` is for a file `unfilled` said Harmonist has only created (#1186):
    the two writes make one file, so this one is recorded with its digest as
    the creation was, and its Undo removes the file.

    `picture` goes beside the file as an addition (#1020): only while its
    folder still has no picture, looked at again just before, so one that has
    appeared since stands. With `replacing`, someone chose it on a page that
    showed that (#1400): it takes the place of what is there, a copy of which
    is kept first, unless that has changed since.
    `remove_picture`, an Undo's file and the digest it planned on, is removed
    only while it is still that file, and `restore`, what it had taken the
    place of, is put back. Either is recorded with the fields.

    None when nothing would change, and then nothing is written or recorded: a
    write that changed nothing has nothing to undo.

    Raises `nfo_writer.NfoWriteError` (and its `NfoChangedError`) from the
    writer, before anything is recorded, and `PictureWriteError` when the
    picture couldn't be written and nothing else was. A picture that couldn't
    be written beside fields that were is in the result's `picture_error`.
    """
    # Picture-only writes and Undo must validate the NFO too: the picture was
    # gathered for the identity in these bytes, not merely for this directory.
    nfo_writer.check_expected(path, expected)
    changes = nfo_writer.plan(expected, wanted)
    if not changes and picture is None and remove_picture is None:
        return None
    before = page_key(path, expected)
    after = (
        nfo_writer.write(path, expected=expected, wanted={f: wanted[f] for f in changes})
        if changes
        else expected
    )
    placed: dict[str, Any] | None = None
    error: str | None = None
    try:
        if picture is not None and replacing is not None:
            placed, error = _replace(path.parent, before, picture, replacing)
        elif picture is not None:
            placed = _place(path.parent, picture)
        elif remove_picture is not None and restore:
            placed, error = _restore(path.parent, before, *remove_picture, restore)
        elif remove_picture is not None:
            placed = _remove(path.parent, *remove_picture)
    except PictureWriteError as exc:
        if not changes:
            raise
        error = str(exc)
    except OSError as exc:
        verb = "write" if picture is not None else "remove"
        name = (
            picture.name
            if picture is not None
            else remove_picture[0].name
            if remove_picture
            else ""
        )
        log.exception("could not %s %s", verb, path.parent / name)
        error = f"couldn't {verb} {name}: {exc.strerror or exc}"
        if not changes:
            raise PictureWriteError(error) from exc
    if not changes and placed is None:
        return None
    return _record(
        path,
        root=root,
        key=page_key(path, after),
        key_before=before,
        name=label(path, after),
        changes=changes,
        credits=credits,
        placed=placed,
        error=error,
        whole="filled" if filling else None,
        made=images.digest(after) if filling else None,
    )


def create(
    path: Path,
    *,
    root: Path,
    key: str,
    wanted: Mapping[str, str | None],
    credits: Mapping[str, Credit] | None = None,
    picture: NewPicture | None = None,
) -> Written:
    """Create the NFO at `path` from the artist page `key`, holding `wanted`,
    with `picture` beside it as `write` puts one, and record it (#1181).

    Raises `nfo_writer.NfoExistsError` when one has appeared since the page
    offered this, and `nfo_writer.NfoWriteError` when it can't be written; then
    nothing is recorded, the picture included."""
    with serialized(path):
        data = nfo_writer.create(path, wanted)
        placed: dict[str, Any] | None = None
        error: str | None = None
        if picture is not None:
            try:
                placed = _place(path.parent, picture)
            except OSError as exc:
                log.exception("could not write %s", path.parent / picture.name)
                error = f"couldn't write {picture.name}: {exc.strerror or exc}"
        return _record(
            path,
            root=root,
            key=page_key(path, data),
            key_before=key,
            name=label(path, data),
            changes=nfo_writer.plan(b"", wanted),
            credits=credits,
            placed=placed,
            error=error,
            whole="created",
            made=images.digest(data),
        )


def bare(profile: artist_nfo.Profile) -> bool:
    """Whether an identified file holds no more than a name and an ID, of what
    Harmonist writes. Only such a file can be `unfilled`, and few are, so
    History need only be read for those."""
    if profile.mbid is None or profile.held is None or profile.biography_digest is not None:
        return False
    return not any(
        value for field, value in profile.held if field not in {"name", "musicbrainzartistid"}
    )


def unfilled(profile: artist_nfo.Profile, last: activity_store.NfoChanges) -> bool:
    """Whether a `bare` file waits to be filled in (#1186): Harmonist created
    it, and it's still exactly what was created. `last` is the newest write
    recorded for it.

    Newest, so a file already filled in doesn't count, even where that left no
    more than a name and an ID, nor one put back as it was by undoing a later
    write: the user has had a say in it since. Filling one in is recorded with
    a digest too, and is told apart by the ID, which was there before it. A
    picture means the artist's page created it, and fetched all there was."""
    made = last.changes.get("musicbrainzartistid")
    return (
        last.created == profile.digest
        and made is not None
        and made[0] is None
        and last.picture is None
    )


def remove(plan: UndoPlan, *, root: Path) -> Written:
    """Undo a creation (#1181): remove the file `plan` was worked out from, and
    the picture that came with it, and record it under the page it was created
    from. The file is read again just before, and one changed since stands:
    raises `nfo_writer.NfoChangedError`, and nothing is removed."""
    assert plan.created_from is not None
    path = plan.path
    with serialized(path):
        nfo_writer.check_expected(path, plan.expected)
        left = page_key(path, plan.expected)
        name = label(path, plan.expected)
        changes = nfo_writer.plan(plan.expected, plan.revert)
        try:
            path.unlink()
        except OSError as exc:
            raise nfo_writer.NfoWriteError(f"Could not remove {path}: {exc.strerror}") from exc
        placed: dict[str, Any] | None = None
        error: str | None = None
        if plan.picture is not None:
            try:
                placed = _remove(path.parent, *plan.picture)
            except OSError as exc:
                log.exception("could not remove %s", plan.picture[0])
                error = f"couldn't remove {plan.picture[0].name}: {exc.strerror or exc}"
        return _record(
            path,
            root=root,
            key=plan.created_from,
            key_before=left,
            name=name,
            changes=changes,
            credits=None,
            placed=placed,
            error=error,
            whole="removed",
        )


def _record(
    path: Path,
    *,
    root: Path,
    key: str,
    key_before: str,
    name: str,
    changes: dict[str, tuple[str | None, str | None]],
    credits: Mapping[str, Credit] | None,
    placed: dict[str, Any] | None,
    error: str | None,
    whole: Literal["created", "filled", "removed"] | None = None,
    made: str | None = None,
) -> Written:
    """Record what has just been done to the NFO at `path` and its picture,
    and say it. `whole` is what was done to the file itself rather than to its
    fields: created or removed (#1181), or filled in once created (#1186).
    `made` is the digest of a file Harmonist alone has made, by either of the
    first and last."""
    pictured = (
        {"picture": placed["file"], "digest": placed["digest"], "added": placed["added"]}
        if placed
        else {}
    )
    if placed and placed.get("replaced"):
        pictured["replaced"] = _named((r["file"], r["digest"]) for r in placed["replaced"])
    done: dict[str, Any] = {whole: True} if whole else {}
    event = audit.record(
        WRITE_EVENT, artist_id=key, file=path, fields=",".join(changes), **done, **pictured
    )
    recorded = False
    if event is not None:
        recorded = activity_store.record_nfo_changes(
            event,
            file=_relative(path, root),
            key_before=key_before,
            changes=changes,
            sources={
                field: {"url": credit.url, "revision": credit.revision}
                | ({"item": credit.item} if credit.item else {})
                for field, credit in (credits or {}).items()
                if field in changes
            },
            picture=placed,
            created=made,
        )
    return Written(
        key,
        name,
        changes,
        picture=placed["file"] if placed else None,
        picture_error=error,
        history_error=None if recorded else "couldn't save Undo history for the changed files",
    )


def _place(folder: Path, picture: NewPicture) -> dict[str, Any] | None:
    """Put `picture` in `folder` if it still has none, and return its record:
    None when one has appeared since the lookup, which then stands. The file is
    written whole under another name and moved into place, so a player never
    reads half of it."""
    if artist_nfo.picture_in(folder) is not None:
        return None
    _put([(folder / picture.name, picture.data)])
    return _placed(picture)


def _replace(
    folder: Path, key: str, picture: NewPicture, shown: Shown
) -> tuple[dict[str, Any] | None, str | None]:
    """Put the `picture` someone chose in `folder` in place of whatever is
    there as `artist.*`, and return its record, and what went wrong if it was
    only partly done (#1400). None when it's what is there already.

    All of those go, so it's the one every player shows. A picture under
    another name, such as `folder.jpg`, isn't one Harmonist writes, and stays:
    `artist.*` is shown before it."""
    held = [(path, path.read_bytes()) for path in artist_nfo.artist_pictures(folder)]
    shown.check(held)
    wanted = [(picture.name, images.digest(picture.data))]
    if [(path.name, images.digest(data)) for path, data in held] == wanted:
        return None, None
    if not held:
        _put([(folder / picture.name, picture.data)])
        return _placed(picture), None
    replaced, error = _swap(folder, key, [(picture.name, picture.data)], held)
    return _placed(picture) | _replaced(replaced), error


def _restore(
    folder: Path, key: str, target: Path, digest: str, back: Sequence[KeptPicture]
) -> tuple[dict[str, Any] | None, str | None]:
    """Undo a replacement (#1400): put `back` what the picture at `target` took
    the place of, and return the record as `_replace` does, so this can be
    undone in turn. None when either has changed since it was planned, as for
    `_remove`."""
    data = _still(folder, target, digest)
    if data is None or _standing_in(folder, target, back) is not None:
        return None, None
    put = []
    for kept in back:
        copy = artwork_store.path_for(kept.digest)
        if copy is None:
            raise PictureWriteError(f"the copy of {kept.file} is no longer kept")
        put.append((kept.file, copy.read_bytes()))
    replaced, error = _swap(folder, key, put, [(target, data)])
    shown = {"file": back[0].file, "digest": back[0].digest, "added": True}
    return shown | _replaced(replaced), error


def _named(pictures: Iterable[tuple[str, str]]) -> str:
    """Pictures in an audit line, each with the digest its kept copy goes by,
    so it can be found by hand."""
    return ",".join(f"{name}@{digest}" for name, digest in pictures)


def _swap(
    folder: Path, key: str, put: Sequence[tuple[str, bytes]], held: Sequence[tuple[Path, bytes]]
) -> tuple[list[KeptPicture], str | None]:
    """Write `put` into `folder`, by name, and take away `held`. Returns what
    was taken away, and why any of it couldn't be.

    A copy of each is kept first, and with no copy nothing is written, as for
    album artwork (#470)."""
    kept = artwork_store.keep_all((data, images.mime_of(data)) for _path, data in held)
    lost = [path.name for path, data in held if images.digest(data) not in kept]
    if lost:
        raise PictureWriteError(f"couldn't keep a copy of {', '.join(lost)}")
    # Said before the folder is touched: `_record` says what came of it, and a
    # write cut short never gets that far.
    audit.record(
        REPLACE_EVENT,
        artist_id=key,
        folder=folder,
        replaces=_named((path.name, images.digest(data)) for path, data in held),
        writes=_named((name, images.digest(data)) for name, data in put),
    )
    # The one that is shown goes last, so until then the folder shows what it did.
    _put([(folder / name, data) for name, data in reversed(put)])
    replaced: list[KeptPicture] = []
    error: str | None = None
    for path, data in held:
        try:
            if path.name not in dict(put):
                path.unlink()
        except OSError as exc:
            log.exception("could not remove %s", path)
            error = f"couldn't remove {path.name}: {exc.strerror or exc}"
            continue
        replaced.append(KeptPicture(path.name, images.digest(data)))
    return replaced, error


def _put(files: Sequence[tuple[Path, bytes]]) -> None:
    """Write `files`, each whole under another name and then moved into place.
    None is moved until all are written, so running out of room part-way leaves
    the folder as it was."""
    written: list[tuple[Path, Path]] = []
    try:
        for target, data in files:
            temporary = nfo_writer.temporary_for(target)
            with open(temporary, "wb") as stream:
                written.append((temporary, target))
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        for temporary, target in written:
            os.replace(temporary, target)
    except OSError:
        for temporary, _target in written:
            temporary.unlink(missing_ok=True)
        raise


def _replaced(pictures: Sequence[KeptPicture]) -> dict[str, Any]:
    """The part of a picture's record that says what it took the place of. A
    release before #1400 reads the rest and leaves this alone: its Undo takes
    the picture away without putting the other back, whose copy is still kept."""
    if not pictures:
        return {}
    return {"replaced": [{"file": p.file, "digest": p.digest} for p in pictures]}


def _placed(picture: NewPicture) -> dict[str, Any]:
    """The record of `picture` as a write that put it there keeps it."""
    credit = picture.credit
    return {
        "file": picture.name,
        "digest": images.digest(picture.data),
        "added": True,
        "source": credit.source,
        "url": credit.url,
        **{
            name: value
            for name, value in (
                ("author", credit.author),
                ("licence", credit.licence),
                ("licence_url", credit.licence_url),
            )
            if value
        },
    }


def _remove(folder: Path, target: Path, digest: str) -> dict[str, Any] | None:
    """Remove the picture an Undo planned to, if it is still the file it
    planned on, read again just before: one replaced or removed since stands,
    as a field changed since does. None when there is nothing to remove."""
    if _still(folder, target, digest) is None:
        return None
    target.unlink()
    return {"file": target.name, "digest": digest, "added": False}


def _still(folder: Path, target: Path, digest: str) -> bytes | None:
    """The picture at `target` while it is still the file `digest` names."""
    if target.parent != folder or not artist_nfo.names_artist(Path(target.name)):
        raise UndoUnavailableError(f"{target.name} isn't a picture Harmonist writes")
    try:
        data = target.read_bytes()
    except FileNotFoundError:
        return None
    return data if images.digest(data) == digest else None


def _standing_in(folder: Path, target: Path, back: Sequence[KeptPicture]) -> str | None:
    """A picture someone has put since where one of `back` would go, by name.
    The one at `target` isn't: it's what goes."""
    return next(
        (k.file for k in back if k.file != target.name and (folder / k.file).exists()), None
    )


def undo_path(
    record: activity_store.NfoChanges, *, root: Path, inventory: artist_nfo.Inventory
) -> Path:
    """The file `undo_plan` would work from, to reserve before planning. Raises
    as that does."""
    return _find(record, root, inventory, Path.read_bytes)[0]


def undo_plan(
    record: activity_store.NfoChanges, *, root: Path, inventory: artist_nfo.Inventory
) -> UndoPlan:
    """What undoing the write `record` describes would put back, from the file
    as it is now. Raises `UndoUnavailableError` when the file has gone or can't
    be read, and `nfo_writer.NfoWriteError` when it can't be written safely."""
    return _plan(record, root, inventory, Path.read_bytes)


def _find(
    record: activity_store.NfoChanges,
    root: Path,
    inventory: artist_nfo.Inventory,
    read_bytes: Callable[[Path], bytes],
) -> tuple[Path, bytes]:
    """The file `record` is about, and what it holds now (#1425).

    The file at the recorded path, while it carries the artist ID the write left
    it with. Once that path is empty, as when the folder was renamed, the one
    NFO in the library with that ID. A write that left the file without an ID
    has only the path to go by, and that includes one that removed the file.

    Where another NFO has the ID and the file at the recorded path doesn't,
    neither can be told from the other: the recorded one may have been
    identified again since, as after a mistake, or be another artist's in a
    folder that took the name. So Undo touches neither."""
    path = _within(root, record.file)
    wanted = _left_with(record)
    profiles = inventory.by_key.get(wanted, ()) if wanted else ()
    others = [_relative(p.path, root) for p in profiles if p.path != path]

    data = _read(path, root, read_bytes)
    if data is not None:
        if others and _artist_id(data) != wanted:
            raise UndoUnavailableError(
                f"{record.file} no longer has this artist's MusicBrainz ID, and {others[0]} has"
            )
        return path, data

    gone = f"{record.file} isn't there any more"
    if len(others) > 1:
        raise UndoUnavailableError(
            f"{gone}, and more than one NFO has this artist's MusicBrainz ID"
        )
    if others and not inventory.identities_complete:
        raise UndoUnavailableError(
            f"{gone}, and an NFO or folder that couldn't be read may have it instead"
        )
    if others:
        path = _within(root, others[0])
        data = _read(path, root, read_bytes)
        # The scan that found it there may be some time ago.
        if data is not None and _artist_id(data) == wanted:
            return path, data
    raise UndoUnavailableError(gone)


def _left_with(record: activity_store.NfoChanges) -> str | None:
    """The artist ID the write left its file with: what it put there, or else
    what the file already had, which its page was named after."""
    if "musicbrainzartistid" in record.changes:
        _, after = record.changes["musicbrainzartistid"]
        return artists.mbid(after or "")
    return artists.mbid(record.key_before)


def _read(path: Path, root: Path, read_bytes: Callable[[Path], bytes]) -> bytes | None:
    """What the NFO at `path` holds, or None when there isn't one."""
    try:
        return read_bytes(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise UndoUnavailableError(
            f"Could not read {_relative(path, root)}: {exc.strerror}"
        ) from exc


def _plan(
    record: activity_store.NfoChanges,
    root: Path,
    inventory: artist_nfo.Inventory,
    read_bytes: Callable[[Path], bytes],
) -> UndoPlan:
    path, data = _find(record, root, inventory, read_bytes)
    revert: dict[str, str | None] = {}
    kept: list[str] = []
    if record.created is not None:
        if images.digest(data) != record.created:
            raise UndoUnavailableError(f"{_relative(path, root)} has changed since it was created")
        # The whole file goes, with what its creation wrote as well where this
        # write filled it in (#1186).
        held = nfo_writer.values(data, dict.fromkeys(nfo_writer.ELEMENTS))
        revert = {field: None for field, value in held.items() if value is not None}
    else:
        now = nfo_writer.values(data, record.changes)
        for field, (before, after) in record.changes.items():
            if now[field] == after:
                revert[field] = before
            elif now[field] != before:
                kept.append(field)
    picture = _picture_to_remove(record.picture, path.parent, kept)
    restore = _kept_pictures(record.picture) if picture else ()
    if picture and (since := _standing_in(path.parent, picture[0], restore)):
        kept.append(since)
        picture, restore = None, ()
    if restore and not (
        artwork_store.can_keep() and all(artwork_store.path_for(k.digest) for k in restore)
    ):
        raise UndoUnavailableError(
            f"the copy of {', '.join(k.file for k in restore)} is no longer kept"
        )
    return UndoPlan(
        path,
        data,
        revert,
        tuple(kept),
        picture,
        restore,
        created_from=record.key_before if record.created is not None else None,
    )


def _kept_pictures(recorded: Mapping[str, Any] | None) -> tuple[KeptPicture, ...]:
    """What a recorded picture took the place of (#1400). One under a name
    that isn't an artist's picture could only be a damaged record, and a name
    from one never reaches a path."""
    return tuple(
        KeptPicture(file, digest)
        for file, digest in activity_store.replaced_pictures(recorded)
        if artist_nfo.names_artist(Path(file))
    )


def _picture_to_remove(
    recorded: Mapping[str, Any] | None, folder: Path, kept: list[str]
) -> tuple[Path, str] | None:
    """The picture a write added, while its folder still holds that file, by
    digest. One replaced since is added to `kept` and left alone. A picture an
    Undo took away isn't put back: nothing kept a copy of it, and the page's
    Image section offers it again."""
    if not recorded or not recorded.get("added"):
        return None
    name, digest = str(recorded["file"]), str(recorded["digest"])
    if not artist_nfo.names_artist(Path(name)):
        return None
    target = folder / name
    try:
        data = target.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise UndoUnavailableError(f"Could not read {name}: {exc.strerror}") from exc
    if images.digest(data) != digest:
        kept.append(name)
        return None
    return target, digest


def history_writes(
    events: Sequence[StoredEvent],
    detail: Mapping[int, activity_store.NfoChanges],
    *,
    root: Path,
    inventory: artist_nfo.Inventory,
    read_bytes: Callable[[Path], bytes] = Path.read_bytes,
) -> dict[int, HistoryWrite]:
    """Present already-read history, checking Undo availability on disk.

    A write's changes hang off the Activity entry of the same action, as a
    tagging's do, so they survive hiding the audit rows; a write with no such
    entry keeps them on its own audit row. This file adapter runs off the event loop.
    """
    entries = {e.action_id: e for e in events if e.source is Source.ACTIVITY and e.action_id}
    writes: dict[int, HistoryWrite] = {}
    for event in events:
        record = detail.get(event.id)
        if record is None:
            continue
        entry = entries.get(event.action_id or "")
        writes[entry.id if entry else event.id] = HistoryWrite(
            event_id=event.id,
            file=record.file,
            changes=changes_of(
                record.changes,
                names=_names(record.changes, entry.artist_label if entry else None),
                credits=_credits(record),
            ),
            undoable=_undoable(record, root, inventory, read_bytes),
            picture=(
                PictureChange(
                    str(record.picture["file"]),
                    str(record.picture["digest"]),
                    bool(record.picture.get("added")),
                    PictureCredit.of(record.picture),
                    _kept_pictures(record.picture),
                )
                if record.picture
                else None
            ),
            created=record.created is not None,
        )
    return writes


def picture_credit_for(
    writes: Mapping[int, HistoryWrite], picture: Path | None
) -> PictureCredit | None:
    """Where the artist's picture at `picture` came from (#1020): the credit
    of the newest write that put exactly that file there, by name and digest.
    None once it has been replaced since, since it is then no longer the
    picture that was credited, or when it can't be read to tell."""
    added = sorted(
        (w for w in writes.values() if w.picture and w.picture.added and w.picture.credit),
        key=lambda w: w.event_id,
        reverse=True,
    )
    if picture is None or not added:
        return None
    named = [w for w in added if w.picture and w.picture.file == picture.name]
    if not named:
        return None
    try:
        digest = images.digest(picture.read_bytes())
    except OSError:
        # Drawing a page, which the scan has already reported an unreadable
        # picture for: kept out of the Activity feed, or every redraw adds a
        # line to it.
        log.warning("could not read %s to credit it", picture, exc_info=True, extra=_LOG_ONLY)
        return None
    for write in named:
        if write.picture and write.picture.digest == digest:
            return write.picture.credit
    return None


def recorded_picture_credit(
    detail: Mapping[int, activity_store.NfoChanges], file: str, digest: str
) -> PictureCredit | None:
    """`picture_credit_for` a picture already read, from the stored writes
    alone: the artist page's Image section draws no History (#1400)."""
    for event_id in sorted(detail, reverse=True):
        picture = detail[event_id].picture or {}
        if (
            picture.get("added")
            and (picture.get("file"), picture.get("digest")) == (file, digest)
            and (credit := PictureCredit.of(picture)) is not None
        ):
            return credit
    return None


def credit_for(writes: Mapping[int, HistoryWrite], field: str, value: str | None) -> Credit | None:
    """Where the text `value` in `field` came from (#1018): the credit of the
    newest write that put exactly that text there. None once the text has
    changed since, by hand or by another program, since it is then no longer
    the text that was credited."""
    return _credited(((w.event_id, w.changes) for w in writes.values()), field, value)


def biography_credit(key: str, value: str | None) -> Credit | None:
    """`credit_for` the biography `value` in a file on the artist page `key`,
    from the store, for a reader with no History drawn (#1074): the update
    check's read and Apply, which replace Harmonist's biography once
    MusicBrainz links the artist to another item, and only while the file
    still holds it. The page's credit and this are one test over the same
    writes, so a biography is replaced only where the page credits it.

    Raises `StoreUnavailableError`, as the artist page's history read does."""
    if not (value or "").strip():
        return None
    events = activity_store.artist_history(key)
    detail = activity_store.nfo_changes_for([e.id for e in events if e.source is Source.AUDIT])
    return biography_credit_from(detail, value)


def biography_credit_from(
    detail: Mapping[int, activity_store.NfoChanges], value: str | None
) -> Credit | None:
    """Judge the same stored writes after either a synchronous or async read."""
    return _credited(_recorded_changes(detail), "biography", value)


def _recorded_changes(
    detail: Mapping[int, activity_store.NfoChanges],
) -> Iterator[tuple[int, Sequence[Change]]]:
    for event_id, record in detail.items():
        yield event_id, changes_of(record.changes, credits=_credits(record))


def scanned_biography(
    detail: Mapping[int, activity_store.NfoChanges], digest: bytes
) -> CreditedBiography | None:
    """Recover an exact before value without opening an NFO for each poll."""
    return _matching_write(_recorded_changes(detail), "biography", digest)


def _credited(
    writes: Iterable[tuple[int, Sequence[Change]]], field: str, value: str | None
) -> Credit | None:
    """The credit of the newest of `writes`, each an event and its changes,
    that put exactly `value` in `field`."""
    wanted = (value or "").strip()
    if not wanted:
        return None
    matched = _matching_write(writes, field, wanted)
    return matched.credit if matched else None


def _matching_write(
    writes: Iterable[tuple[int, Sequence[Change]]], field: str, wanted: str | bytes
) -> CreditedBiography | None:
    """The scan has a digest. A writer still compares the actual text."""
    for _event, changes in sorted(writes, key=lambda write: write[0], reverse=True):
        for change in changes:
            if change.field != field or not change.after or not change.credit:
                continue
            value = change.after
            if (
                artist_nfo.biography_digest(value) if isinstance(wanted, bytes) else value
            ) == wanted:
                return CreditedBiography(value, change.credit)
    return None


def _credits(record: activity_store.NfoChanges) -> dict[str, Credit]:
    """Where each field a write filled in came from, as it recorded it: the
    article and revision, and from #1074 on, the item."""
    return {
        field: Credit(source["url"], source["revision"], source.get("item"))
        for field, source in record.sources.items()
        if "url" in source and "revision" in source
    }


def _names(changes: Mapping[str, Sequence[str | None]], label: str | None) -> dict[str, str]:
    """The names the write itself gives its IDs: the name it wrote beside each,
    or for the ID it left, the name its entry was recorded under."""
    before_id, after_id = changes.get("musicbrainzartistid") or (None, None)
    before_name, after_name = changes.get("name") or (None, None)
    names = {
        id_: name
        for id_, name in ((before_id, before_name), (after_id, after_name or label))
        if id_ and name
    }
    return names


def changes_of(
    changes: Mapping[str, Sequence[str | None]],
    *,
    names: Mapping[str, str] | None = None,
    credits: Mapping[str, Credit] | None = None,
) -> tuple[Change, ...]:
    """Each field's change, in the order the elements are written."""
    order = {field: index for index, field in enumerate(nfo_writer.ELEMENTS)}
    return tuple(
        Change(
            field,
            before,
            after,
            tuple(sorted((names or {}).items())),
            (credits or {}).get(field),
        )
        for field, (before, after) in sorted(
            changes.items(), key=lambda item: order.get(item[0], len(order))
        )
    )


def _undoable(
    record: activity_store.NfoChanges,
    root: Path,
    inventory: artist_nfo.Inventory,
    read_bytes: Callable[[Path], bytes],
) -> bool:
    """Whether Undo would put anything back. A file that has gone or can't be
    written safely offers none: a button that would only fail is worse than
    no button."""
    try:
        plan = _plan(record, root, inventory, read_bytes)
    except UndoUnavailableError, nfo_writer.NfoWriteError, artist_nfo.NfoError:
        return False
    return bool(plan.revert or plan.picture)


def _relative(path: Path, root: Path) -> str:
    return str(path.relative_to(root))


def _within(root: Path, file: str) -> Path:
    """The recorded file, refused if it isn't an artist NFO inside the library."""
    path = root / file
    if path.name.lower() != "artist.nfo" or not path.resolve().is_relative_to(root.resolve()):
        raise UndoUnavailableError(f"{file} isn't an artist NFO in the library")
    return path

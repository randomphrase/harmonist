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

A fanart.tv picture's own address goes into the NFO with it (#1433), for a
player that reads `<thumb>` rather than the file, and an address already there
goes when its picture does. The two are one write with one Undo.

`create` makes an NFO where there was none (#1181), recorded as a write whose
fields were all empty before, with the digest of the file it made. Undoing that
one removes the file, and only while it is still that file: changed since, it
holds something Harmonist didn't put there. A file created with no more than a
name and an ID is filled in later (`unfilled`, #1186), and that write is
recorded with the digest of the whole file too. So there's one Undo for the
file at any time, on the newer of the two, and it removes the file: undoing the
filling in alone would leave a file waiting to be filled in again. An address
added to it since is Harmonist's too, and doesn't take that Undo away (`_made`).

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
from dataclasses import asdict, dataclass, replace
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
from .nfo_writer import Portrait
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
    #: The change of its image's address, by itself where `picture` is None.
    address: Change | None = None
    #: Why a picture the write was given, or its address, couldn't be put
    #: there, when the rest was written all the same.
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
    #: The picture's own address, for the NFO to give too (#1433). "" for one
    #: from Wikimedia Commons, where an address can come to serve another.
    address: str = ""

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
class AddressChange:
    """The change one write made to the address an NFO gives for the artist's
    image (#1433): the portraits it had and has."""

    before: tuple[Portrait, ...]
    after: tuple[Portrait, ...]
    #: The file's digest before and after, where nothing else in it changed.
    nfo: tuple[str, str] | None = None

    @classmethod
    def between(cls, before: bytes, after: bytes, *, alone: bool) -> AddressChange | None:
        """What changed from one content of the file to the other, or None.
        `alone` says that nothing else did."""
        was, now = nfo_writer.portraits(before), nfo_writer.portraits(after)
        if was == now:
            return None
        return cls(was, now, (images.digest(before), images.digest(after)) if alone else None)

    @classmethod
    def of(cls, stored: Mapping[str, Any] | None) -> AddressChange | None:
        """The change a write's record carries (`activity_store.NfoChanges`)."""
        if stored is None:
            return None
        before, after = (
            tuple(Portrait(p["after"], p["xml"], p["address"]) for p in stored[side])
            for side in ("before", "after")
        )
        nfo = stored.get("nfo")
        return cls(before, after, (nfo[0], nfo[1]) if nfo else None)

    def stored(self) -> dict[str, Any]:
        sides = {"before": self.before, "after": self.after}
        kept: dict[str, Any] = {side: [asdict(p) for p in held] for side, held in sides.items()}
        return kept | ({"nfo": list(self.nfo)} if self.nfo else {})

    @property
    def shown(self) -> Change | None:
        """As a row beside the fields a write changed. None where the address
        stayed the same and only its element moved."""
        before, after = (", ".join(_addresses(held)) or None for held in (self.before, self.after))
        return Change("thumb", before, after) if before != after else None

    def __str__(self) -> str:
        """In an audit line."""
        before, after = (",".join(_addresses(held)) or "-" for held in (self.before, self.after))
        return f"{before}->{after}"


def _addresses(portraits: Iterable[Portrait]) -> list[str]:
    """What these say, without the blank ones: they name no image."""
    return list(dict.fromkeys(p.address for p in portraits if p.address))


@dataclass(frozen=True)
class UndoPlan:
    path: Path
    expected: bytes
    #: What each field still holding what the write put there goes back to.
    revert: dict[str, str | None]
    #: The fields changed since the write, "thumb" for the image's address, and
    #: a picture replaced since, by its file's name: each is left alone.
    kept: tuple[str, ...]
    #: The picture the write put there, while it is still that file, to
    #: remove, and its digest, which the removal checks again.
    picture: tuple[Path, str] | None = None
    #: What that picture took the place of (#1400), to put back in its place.
    restore: tuple[KeptPicture, ...] = ()
    #: The portraits the NFO goes back to (#1433), or None to leave them.
    portraits: tuple[Portrait, ...] | None = None
    #: The page the write created the file from (#1181), which undoing it goes
    #: back to: the whole file is removed, by `remove`. None for a write into
    #: a file that was already there.
    created_from: str | None = None

    @property
    def empty(self) -> bool:
        """Whether there's nothing left to put back."""
        return not self.revert and self.picture is None and self.portraits is None


@dataclass(frozen=True)
class HistoryWrite:
    """One write as the artist page's History shows it."""

    event_id: int
    file: str
    changes: tuple[Change, ...]
    undoable: bool
    picture: PictureChange | None = None
    #: What it did to the image's address in the file (#1433).
    address: Change | None = None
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
    portraits: Sequence[Portrait] | None = None,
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
            portraits=portraits,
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
    portraits: Sequence[Portrait] | None,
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

    The picture's address goes into the NFO with it (#1433): where the file
    gives none yet for one filled in, and in place of any for one `replacing`
    another. `portraits` is what an Undo puts back.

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
    if not changes and picture is None and remove_picture is None and portraits is None:
        return None
    before = page_key(path, expected)
    fields = {field: wanted[field] for field in changes}
    if picture is not None and replacing is None:
        data = nfo_writer.write(path, expected=expected, wanted=fields)
        try:
            done = _fill(path, data, picture, alone=not changes)
        except PictureWriteError as exc:
            if not changes:
                raise
            done = _Done(data, error=str(exc))
    else:
        swap: _Swap | None = None
        error: str | None = None
        try:
            if picture is not None and replacing is not None:
                swap, portraits = _choose(path, expected, picture, replacing)
            elif remove_picture is not None:
                swap = _give_back(path.parent, *remove_picture, restore)
                if swap is None:
                    portraits = None  # The address was to go back with it.
        except PictureWriteError as exc:
            if not changes:
                raise
            portraits, error = None, str(exc)
        done = _exchange(path, expected, before, fields, swap, portraits)
        done = replace(done, error=done.error or error)
    if not changes and done.placed is None and done.address is None:
        return None
    return _record(
        path,
        root=root,
        key=page_key(path, done.nfo),
        key_before=before,
        name=label(path, done.nfo),
        changes=changes,
        credits=credits,
        done=done,
        whole="filled" if filling else None,
        made=images.digest(done.nfo) if filling else None,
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
        done = _Done(data)
        if picture is not None:
            try:
                done = _fill(path, data, picture, alone=False)
            except PictureWriteError as exc:
                done = _Done(data, error=str(exc))
        return _record(
            path,
            root=root,
            key=page_key(path, data),
            key_before=key,
            name=label(path, data),
            changes=nfo_writer.plan(b"", wanted),
            credits=credits,
            done=done,
            whole="created",
            made=images.digest(done.nfo),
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
        done = _Done(b"")
        if plan.picture is not None:
            try:
                if swap := _give_back(path.parent, *plan.picture, ()):
                    done = replace(done, placed=_carry_out(path.parent, swap)[0])
            except PictureWriteError as exc:
                done = replace(done, error=str(exc))
        return _record(
            path,
            root=root,
            key=plan.created_from,
            key_before=left,
            name=name,
            changes=changes,
            credits=None,
            done=done,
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
    done: _Done,
    whole: Literal["created", "filled", "removed"] | None = None,
    made: str | None = None,
) -> Written:
    """Record what has just been done to the NFO at `path` and its picture,
    and say it. `whole` is what was done to the file itself rather than to its
    fields: created or removed (#1181), or filled in once created (#1186).
    `made` is the digest of a file Harmonist alone has made, by either of the
    first and last."""
    placed, address = done.placed, done.address
    said: dict[str, Any] = {whole: True} if whole else {}
    if placed:
        said |= {"picture": placed["file"], "digest": placed["digest"], "added": placed["added"]}
        if placed.get("replaced"):
            said["replaced"] = _named((r["file"], r["digest"]) for r in placed["replaced"])
    if address:
        said["address"] = address
    event = audit.record(WRITE_EVENT, artist_id=key, file=path, fields=",".join(changes), **said)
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
            thumb=address.stored() if address else None,
        )
    return Written(
        key,
        name,
        changes,
        picture=placed["file"] if placed else None,
        address=address.shown if address else None,
        picture_error=done.error,
        history_error=None if recorded else "couldn't save Undo history for the changed files",
    )


@dataclass(frozen=True)
class _Done:
    """What became of the artist's image in one write."""

    #: What the NFO holds after it.
    nfo: bytes
    #: The record of the picture put in the folder or taken away.
    placed: dict[str, Any] | None = None
    address: AddressChange | None = None
    error: str | None = None


@dataclass(frozen=True)
class _Swap:
    """Pictures to write into a folder, by name, the one shown first, and those
    to take away. A copy of each of those is kept already where any is put."""

    put: tuple[tuple[str, bytes], ...]
    held: tuple[tuple[Path, bytes], ...]
    #: The write's record of it, but for what it took the place of.
    record: dict[str, Any]


@contextmanager
def _failing(verb: str, picture: Path) -> Iterator[None]:
    """Raise a failure to read or write in the folder as `PictureWriteError`,
    which says what couldn't be done to which picture."""
    try:
        yield
    except OSError as exc:
        log.exception("could not %s %s", verb, picture)
        raise PictureWriteError(f"couldn't {verb} {picture.name}: {exc.strerror or exc}") from exc


def _fill(path: Path, data: bytes, picture: NewPicture, *, alone: bool) -> _Done:
    """Put `picture` beside the NFO at `path`, which holds `data`, if its
    folder still has none, and then its address in the NFO if that gives none
    (#1433). Raises `PictureWriteError` when the picture can't be written.
    `alone` says that this write changed nothing else in the file.

    The address goes last because it's only right once the picture is there,
    and the picture is worth having without it: one that can't be added is
    said, and the picture stays."""
    with _failing("write", path.parent / picture.name):
        placed = _place(path.parent, picture)
    if placed is None or not picture.address:
        return _Done(data, placed)
    try:
        if artist_nfo.image_ref(data):
            return _Done(data, placed)
        after = nfo_writer.write(
            path,
            expected=data,
            wanted={},
            portraits=nfo_writer.only_portrait(data, picture.address),
        )
    except nfo_writer.NfoWriteError:
        log.exception("could not add its image's address to %s", path, extra=_LOG_ONLY)
        return _Done(data, placed, error="couldn't add its image URL")
    return _Done(after, placed, AddressChange.between(data, after, alone=alone))


def _exchange(
    path: Path,
    expected: bytes,
    key: str,
    fields: Mapping[str, str | None],
    swap: _Swap | None,
    portraits: Sequence[Portrait] | None,
) -> _Done:
    """Write `fields` and `portraits` into the NFO at `path`, and make `swap`
    in its folder. The address and the picture stand or fall together (#1433):
    where the picture can't be written, the address goes back, and
    `PictureWriteError` is raised unless there were fields to keep.

    The NFO goes first. A write cut short after it leaves the page showing the
    old picture, so the one chosen can be applied again. After the picture, the
    page would show the chosen one, with nothing to apply, over the old
    address."""
    after = nfo_writer.apply(expected, fields, portraits=portraits)
    address = (
        AddressChange.between(expected, after, alone=not fields) if portraits is not None else None
    )
    if swap and (address or (swap.put and swap.held)):
        # Said before either is touched: `_record` says what came of it, and a
        # write cut short never gets that far.
        intent: dict[str, Any] = {"folder": path.parent}
        going = _named((p.name, images.digest(d)) for p, d in swap.held) or None
        if swap.put:
            intent["replaces"] = going
            intent["writes"] = _named((name, images.digest(d)) for name, d in swap.put)
        else:
            intent["removes"] = going  # With no copy to look for.
        if address:
            intent["address"] = address
        audit.record(REPLACE_EVENT, artist_id=key, **intent)
    nfo_writer.write(path, expected=expected, wanted=fields, portraits=portraits)
    if swap is None:
        return _Done(after, address=address)
    try:
        placed, error = _carry_out(path.parent, swap)
    except PictureWriteError as exc:
        without = nfo_writer.apply(expected, fields)
        if without != after:
            try:
                nfo_writer.put_back(path, expected=after, original=without)
            except nfo_writer.NfoWriteError:
                # So it's recorded, with an Undo, rather than left unsaid.
                log.exception("could not put back the image's address in %s", path)
                return _Done(after, address=address, error=f"{exc}; couldn't put its URL back")
        if not fields:
            raise
        return _Done(without, error=str(exc))
    return _Done(after, placed, address, error)


def _place(folder: Path, picture: NewPicture) -> dict[str, Any] | None:
    """Put `picture` in `folder` if it still has none, and return its record:
    None when one has appeared since the lookup, which then stands. The file is
    written whole under another name and moved into place, so a player never
    reads half of it."""
    if artist_nfo.picture_in(folder) is not None:
        return None
    _put([(folder / picture.name, picture.data)])
    return _placed(picture)


def _choose(
    path: Path, data: bytes, picture: NewPicture, shown: Shown
) -> tuple[_Swap | None, Sequence[Portrait] | None]:
    """What putting the `picture` someone chose beside the NFO at `path`, which
    holds `data`, takes (#1400): the change to its folder, and the portraits
    the NFO should have. None for either that stays as it is. Raises
    `PictureWriteError` where it can't be done, with nothing written.

    Every `artist.*` there goes, so it's the one every player shows. A picture
    under another name, such as `folder.jpg`, isn't one Harmonist writes, and
    stays: `artist.*` is shown before it.

    Where it's the picture the page shows already, only its address can be
    missing (#1433), and one that's there stands: it may be someone's choice."""
    folder = path.parent
    named = artist_nfo.image_ref(data)
    if artist_nfo.names_local(named):
        # The page offers no choice for one, but the file can change under it.
        raise PictureWriteError(f"the NFO names {named} as the artist's image")
    with _failing("write", folder / picture.name):
        held = tuple((p, p.read_bytes()) for p in artist_nfo.artist_pictures(folder))
        shown.check(held)
    if images.digest(picture.data) == shown.digest:
        missing = bool(picture.address) and not named
        return None, nfo_writer.only_portrait(data, picture.address) if missing else None
    _keep(held)
    swap = _Swap(((picture.name, picture.data),), held, _placed(picture))
    return swap, nfo_writer.only_portrait(data, picture.address)


def _give_back(
    folder: Path, target: Path, digest: str, back: Sequence[KeptPicture]
) -> _Swap | None:
    """What undoing a picture takes: removing the one at `target`, and putting
    `back` what it took the place of (#1400), as a swap whose record lets this
    be undone in turn.

    None when it isn't the file `digest` names any more, or something stands
    where one would go back: changed since the Undo was planned, it's left
    alone, as a field is."""
    with _failing("remove", target):
        data = _still(folder, target, digest)
        if data is None or _standing_in(folder, target, back) is not None:
            return None
        held = ((target, data),)
        if not back:
            return _Swap((), held, {"file": target.name, "digest": digest, "added": False})
        put = []
        for kept in back:
            copy = artwork_store.path_for(kept.digest)
            if copy is None:
                raise PictureWriteError(f"the copy of {kept.file} is no longer kept")
            put.append((kept.file, copy.read_bytes()))
    _keep(held)
    shown = {"file": back[0].file, "digest": back[0].digest, "added": True}
    return _Swap(tuple(put), held, shown)


def _keep(held: Sequence[tuple[Path, bytes]]) -> None:
    """Keep a copy of each picture that's about to go. With no copy nothing is
    written, as for album artwork (#470)."""
    kept = artwork_store.keep_all((data, images.mime_of(data)) for _path, data in held)
    lost = [path.name for path, data in held if images.digest(data) not in kept]
    if lost:
        raise PictureWriteError(f"couldn't keep a copy of {', '.join(lost)}")


def _named(pictures: Iterable[tuple[str, str]]) -> str:
    """Pictures in an audit line, each with the digest its kept copy goes by,
    so it can be found by hand."""
    return ",".join(f"{name}@{digest}" for name, digest in pictures)


def _carry_out(folder: Path, swap: _Swap) -> tuple[dict[str, Any], str | None]:
    """Make `swap` in `folder`, and return its record, and what went wrong if
    it was only partly done. Raises `PictureWriteError` when none of it was."""
    if not swap.put:
        ((target, _data),) = swap.held
        with _failing("remove", target):
            target.unlink()
        return swap.record, None
    with _failing("write", folder / swap.put[0][0]):
        # The one that is shown goes last, so until then the folder shows what it did.
        _put([(folder / name, data) for name, data in reversed(swap.put)])
    replaced: list[KeptPicture] = []
    error: str | None = None
    for path, data in swap.held:
        try:
            if path.name not in dict(swap.put):
                path.unlink()
        except OSError as exc:
            log.exception("could not remove %s", path)
            error = f"couldn't remove {path.name}: {exc.strerror or exc}"
            continue
        replaced.append(KeptPicture(path.name, images.digest(data)))
    return swap.record | _replaced(replaced), error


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
    record: activity_store.NfoChanges,
    *,
    root: Path,
    inventory: artist_nfo.Inventory,
    since: Sequence[activity_store.NfoChanges] = (),
) -> UndoPlan:
    """What undoing the write `record` describes would put back, from the file
    as it is now, where `since` is the artist's `later_writes`. Raises
    `UndoUnavailableError` when the file has gone or can't be read, and
    `nfo_writer.NfoWriteError` when it can't be written safely."""
    return _plan(record, root, inventory, Path.read_bytes, since)


def later_writes(
    detail: Mapping[int, activity_store.NfoChanges], event_id: int
) -> list[activity_store.NfoChanges]:
    """An artist's writes after the one `event_id` names, oldest first."""
    return [write for id_, write in sorted(detail.items()) if id_ > event_id]


def _made(created: str, since: Sequence[activity_store.NfoChanges]) -> set[str]:
    """The digests of every content Harmonist alone has given a file it created
    with the digest `created`: that one, and each a later write went to from
    one of these by changing the image's address and nothing else (#1433).

    What a person chose or the background pass filled in is Harmonist's own
    text, so removing the file loses nothing of anyone else's. Someone else's
    edit breaks the chain, since the next write then starts from a content
    that isn't here."""
    known = {created}
    for write in since:
        change = AddressChange.of(write.thumb)
        if change and change.nfo and change.nfo[0] in known:
            known.add(change.nfo[1])
    return known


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
    since: Sequence[activity_store.NfoChanges],
) -> UndoPlan:
    path, data = _find(record, root, inventory, read_bytes)
    revert: dict[str, str | None] = {}
    kept: list[str] = []
    if record.created is not None:
        if images.digest(data) not in _made(record.created, since):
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
    if picture and (standing := _standing_in(path.parent, picture[0], restore)):
        kept.append(standing)
        picture, restore = None, ()
    if restore and not (
        artwork_store.can_keep() and all(artwork_store.path_for(k.digest) for k in restore)
    ):
        raise UndoUnavailableError(
            f"the copy of {', '.join(k.file for k in restore)} is no longer kept"
        )
    portraits = None
    if record.created is None:  # Else it goes with the file.
        portraits = _portraits_back(record, data, kept, pictured=picture is not None)
    return UndoPlan(
        path,
        data,
        revert,
        tuple(kept),
        picture,
        restore,
        portraits,
        created_from=record.key_before if record.created is not None else None,
    )


def _portraits_back(
    record: activity_store.NfoChanges, data: bytes, kept: list[str], *, pictured: bool
) -> tuple[Portrait, ...] | None:
    """The portraits undoing a write puts back in the NFO holding `data`
    (#1433), or None to leave them, while it still gives the address the write
    left. Judged by what they say, as a field is, so another program can have
    written the file again since. An address changed since is added to `kept`.

    One the write took out comes back only where the folder goes back too,
    `pictured`. Undoing an Undo doesn't put back a picture nothing kept a copy
    of, and that one's address would then be over whatever is there now. The
    page's Image section offers both again."""
    change = AddressChange.of(record.thumb)
    if change is None:
        return None
    before, after = _addresses(change.before), _addresses(change.after)
    if not after and not pictured:
        return None
    here = nfo_writer.portraits(data)
    if here == change.before:
        return None
    if _addresses(here) == after:
        return change.before
    if _addresses(here) != before:
        kept.append("thumb")
    return None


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
        address = AddressChange.of(record.thumb)
        writes[entry.id if entry else event.id] = HistoryWrite(
            event_id=event.id,
            file=record.file,
            changes=changes_of(
                record.changes,
                names=_names(record.changes, entry.artist_label if entry else None),
                credits=_credits(record),
            ),
            undoable=_undoable(record, root, inventory, read_bytes, later_writes(detail, event.id)),
            address=address.shown if address else None,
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
    since: Sequence[activity_store.NfoChanges],
) -> bool:
    """Whether Undo would put anything back. A file that has gone or can't be
    written safely offers none: a button that would only fail is worse than
    no button."""
    try:
        plan = _plan(record, root, inventory, read_bytes, since)
    except UndoUnavailableError, nfo_writer.NfoWriteError, artist_nfo.NfoError:
        return False
    return not plan.empty


def _relative(path: Path, root: Path) -> str:
    return str(path.relative_to(root))


def _within(root: Path, file: str) -> Path:
    """The recorded file, refused if it isn't an artist NFO inside the library."""
    path = root / file
    if path.name.lower() != "artist.nfo" or not path.resolve().is_relative_to(root.resolve()):
        raise UndoUnavailableError(f"{file} isn't an artist NFO in the library")
    return path

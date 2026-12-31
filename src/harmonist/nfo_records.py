"""What History says of the NFO an artist has now (#1425).

Each write is recorded with the path it was made at, but a folder can be
renamed, and its name taken by another artist's. What lasts is the artist's
MBID, and a write records the ID it found in the file as well as the one it
left there, so a file is followed from one ID to the next.

An artist can have had several files, one after another or by mistake, and
nothing recorded names a file itself. The paths tell them apart where they can.
Where they can't, an image removed beside one counts as removed beside any of
them: a person can still ask for one that was never looked up, but one brought
back undoes what they did.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Write:
    """One write into an NFO, as `nfo_changes` and its event hold it."""

    event_id: int
    at: str
    file: str
    #: The artist page the file was on before the write, and the one after: its
    #: artist's MBID, or for a file with no ID a key made from its path.
    key_before: str
    key: str
    pictured: bool
    #: The whole file was Harmonist's: it was created, or then filled in.
    whole: bool
    #: The ID the file had and was given, where the write changed it.
    ids: tuple[str | None, str | None] | None

    @property
    def created(self) -> bool:
        return self.whole and self.ids is not None and self.ids[0] is None

    @property
    def took_id(self) -> bool:
        """An Undo left the file with no ID, or removed it. What came before
        says nothing of whichever file has that artist's ID next."""
        return self.ids is not None and self.ids[1] is None


@dataclass(frozen=True)
class Recorded:
    """What History says of one NFO since it was last created."""

    #: The write that created it, or None for a file Harmonist didn't create.
    created: int | None = None
    #: Harmonist has put an image beside it. With none there now, someone took
    #: it away, and it isn't to be brought back without asking.
    had_image: bool = False
    newest: Write | None = None


@dataclass(frozen=True)
class _File:
    """One NFO, as far as the writes tell."""

    #: Each path a write was made at. More than one is taken for a rename.
    paths: frozenset[str] = frozenset()
    recorded: Recorded = Recorded()
    #: It could be any of several, and what is known of each is kept.
    several: bool = False


def of(files: Mapping[str, str], writes: Iterable[Write]) -> dict[str, Recorded]:
    """What `writes`, oldest first, say of each artist's NFO: `files` has its
    path by MBID. An artist they say nothing of is left out.

    `writes` are all those to any file that has been one of these artists',
    whatever ID it had at the time."""
    held: defaultdict[str, list[_File]] = defaultdict(list)
    for write in writes:
        if write.created:
            # What was here has gone. One elsewhere may only have been out of
            # sight, on a disk that wasn't mounted, so it keeps its history.
            _take_at(held[write.key], write.file)
            file = _File(recorded=Recorded(created=write.event_id))
        else:
            file = _written(held[write.key_before], write)
        if write.took_id:
            continue
        recorded = replace(
            file.recorded,
            had_image=file.recorded.had_image or write.pictured,
            newest=write,
        )
        held[write.key].append(replace(file, paths=file.paths | {write.file}, recorded=recorded))
    return {
        mbid: _any_of(_take_at(here, path) or here).recorded
        for mbid, path in files.items()
        if (here := held.get(mbid))
    }


def _written(here: list[_File], write: Write) -> _File:
    """Take the file `write` was made to out of `here`, an artist's files.

    One with no write at that path yet is one renamed since, or one Harmonist
    hadn't written to. The writes are the same either way."""
    found = _take_at(here, write.file)
    if not found:
        found = here[:]
        here.clear()
    file = _any_of(found)
    left = write.key != write.key_before or write.took_id
    settled = not file.several and (write.took_id or file.paths == {write.file})
    if left and not settled and file.recorded.had_image:
        # The artist may still have the one whose image was removed.
        here.append(_File(file.paths, Recorded(had_image=True)))
    return file


def _take_at(here: list[_File], path: str) -> list[_File]:
    found = [file for file in here if path in file.paths]
    here[:] = [file for file in here if path not in file.paths]
    return found


def _any_of(files: list[_File]) -> _File:
    """What is known of a file that could be any of `files`."""
    if len(files) == 1:
        return files[0]
    records = [file.recorded for file in files]
    return _File(
        paths=frozenset(path for file in files for path in file.paths),
        recorded=Recorded(
            created=max((r.created for r in records if r.created is not None), default=None),
            had_image=any(r.had_image for r in records),
            newest=max(
                (r.newest for r in records if r.newest is not None),
                key=lambda write: write.event_id,
                default=None,
            ),
        ),
        several=len(files) > 1,
    )

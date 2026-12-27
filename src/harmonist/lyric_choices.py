"""Verify Next and preference changes together before an album write."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, TypeAdapter

from . import background, lrclib, lyric_languages, lyrics, sidecar
from .models import Album, LyricVersion, Sidecar, TrackLyrics


class Stale(Exception):
    """The files, decisions or reviewed words have changed under the chooser."""


class Change(BaseModel):
    """One track’s Next selection and changes to its suggestion preferences."""

    model_config = ConfigDict(strict=True, extra="forbid")
    track: str = Field(pattern="^[0-9a-f]{64}$")
    pick: PositiveInt | Literal["no-lyrics"] | None = None
    languages: list[str] | None = Field(default=None, min_length=1)
    remove: list[PositiveInt] = Field(default_factory=list, max_length=100)
    word_upgrade: bool = False
    reject: list[PositiveInt] = Field(default_factory=list, max_length=100)
    allow: list[PositiveInt] = Field(default_factory=list, max_length=100)
    seen: dict[str, str] = Field(default_factory=dict)
    clear: bool = False


changes = TypeAdapter(Annotated[list[Change], Field(min_length=1, max_length=500)])


@dataclass(frozen=True)
class Prepared:
    rejected: tuple[LyricVersion, ...]
    pick: lrclib.Preview | Literal["no-lyrics"] | None = None
    remove: frozenset[int] = frozenset()
    languages: tuple[str, ...] = ()


async def prepare(
    jobs: background.Jobs, provider: lrclib.Client, album: Album, edits: list[Change]
) -> dict[str, Prepared]:
    # Validate the entire selection before the first provider request.
    rows = {
        t.key: t
        for t in await jobs.io.run(lambda: lyrics.read_album(album, external=False))
        if t.release_track_id
    }
    if len({e.track for e in edits}) != len(edits) or any(
        e.track not in rows
        or (not e.clear and not rows[e.track].searchable)
        or (e.pick and (e.clear or not rows[e.track].can_replace))
        for e in edits
    ):
        raise Stale("Tracks, lyrics or preferences changed. Reload the album and try again.")
    selections = {}
    for edit in edits:
        if edit.languages is not None:
            codes = tuple(edit.languages)
            keep_marker = codes == ("mul",) and rows[edit.track].current_languages == codes
            selected = (
                codes if keep_marker or codes == ("und",) else lyric_languages.canonical(codes)
            )
            if not isinstance(edit.pick, int) or len(selected) != len(codes):
                raise Stale("Invalid lyric languages. Review the selection and try again.")
            selections[edit.track] = selected
        if not edit.remove:
            continue
        field = rows[edit.track].lyric_field
        if (
            edit.pick
            or edit.clear
            or not field
            or len(set(edit.remove)) != len(edit.remove)
            or len(edit.remove) >= len(field.copies)
            or max(edit.remove) > len(field.copies)
        ):
            raise Stale("Invalid lyric removal. Review the copies and keep at least one.")

    previews: dict[int, lrclib.Preview] = {}
    decisions = {}
    for edit in edits:
        if edit.clear:
            decisions[edit.track] = Prepared(())
            continue
        # A choice can be made from the metadata alone. If a preview was
        # opened, never silently substitute a later revision for that one.
        verify = edit.reject.copy()
        if isinstance(edit.pick, int):
            verify.append(edit.pick)
        for record in verify:
            if record not in previews:
                previews[record] = await provider.preview(jobs, record)
            seen = edit.seen.get(str(record))
            if seen is not None and seen != previews[record].version.digest:
                raise Stale("Lyrics changed since the preview. Search again to review them.")
        rejected = dict.fromkeys(rows[edit.track].rejected)
        for record in edit.allow:
            rejected.pop(LyricVersion(record, edit.seen.get(str(record), "")), None)
        for record in edit.reject:
            rejected[previews[record].version] = None
        pick = previews[edit.pick] if isinstance(edit.pick, int) else edit.pick
        # Apply can overtake the preview queue. Never write a line or plain
        # fallback for an automatic word upgrade, even without a seen digest.
        if (
            edit.word_upgrade
            and isinstance(pick, lrclib.Preview)
            and pick.source.timing != "Word-synced"
        ):
            raise Stale("The suggested lyrics lack word timing. Review Next and try again.")
        decisions[edit.track] = Prepared(
            tuple(rejected), pick, frozenset(edit.remove), selections.get(edit.track, ())
        )
    return decisions


def save(album: Album, changes: Iterable[tuple[lyrics.Track, TrackLyrics]]) -> bool:
    """Save sources and preferences once per owning folder. Read it after
    embedding so even unrelated edits during a slow file write survive."""
    pending: dict[Path, Sidecar] = {}
    for track, choices in changes:
        if track.lrclib == choices:
            continue
        track_id = track.release_track_id
        folder = track.folder
        owner = pending.get(folder) or sidecar.read(folder)
        if (
            not track_id
            or not owner
            or not album.sidecar
            or owner.mb_release_id != album.sidecar.mb_release_id
            or owner.lrclib.get(track_id, TrackLyrics()) != track.lrclib
        ):
            raise OSError("The album changed. Couldn’t save lyrics sources or preferences.")
        saved = owner.lrclib.copy()
        if choices.source or choices.rejected:
            saved[track_id] = choices
        else:
            saved.pop(track_id)
        pending[folder] = replace(owner, lrclib=saved)
    for folder, updated in pending.items():
        sidecar.write(folder, updated)
    return bool(pending)

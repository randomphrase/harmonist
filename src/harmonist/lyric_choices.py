"""Save listener decisions, independently of the lifecycle of a search result."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, TypeAdapter

from . import background, lrclib, lyrics, sidecar
from .models import Album, LyricDecision, LyricVersion, Sidecar


class Stale(Exception):
    """The files, decisions or reviewed words have changed under the chooser."""


class Change(BaseModel):
    """Only changed controls. A search may have omitted earlier decisions."""

    model_config = ConfigDict(strict=True, extra="forbid")
    track: str = Field(pattern="^[0-9a-f]{64}$")
    pick: int | None = Field(None, ge=0)  # omitted keeps Next, zero removes it
    reject: list[PositiveInt] = Field(default_factory=list, max_length=100)
    allow: list[PositiveInt] = Field(default_factory=list, max_length=100)
    seen: dict[str, str] = Field(default_factory=dict)
    clear: bool = False


changes = TypeAdapter(Annotated[list[Change], Field(min_length=1, max_length=500)])


async def prepare(
    jobs: background.Jobs, provider: lrclib.Client, album: Album, edits: list[Change]
) -> dict[str, LyricDecision]:
    # Validate the entire selection before the first provider request.
    rows = {
        t.key: t
        for t in await jobs.io.run(lambda: lyrics.read_album(album, external=False))
        if t.release_track_id
    }
    if len({e.track for e in edits}) != len(edits) or any(
        e.track not in rows or (not e.clear and not rows[e.track].searchable) for e in edits
    ):
        raise Stale("Tracks or saved choices changed. Reload the album and try again.")

    versions: dict[int, LyricVersion] = {}
    decisions = {}
    for edit in edits:
        previous = rows[edit.track].decision or LyricDecision()
        if edit.clear:
            decisions[edit.track] = LyricDecision()
            continue
        # A choice can be made from the metadata alone. If a preview was
        # opened, never silently substitute a later revision for that one.
        verify = edit.reject.copy()
        if edit.pick:
            verify.append(edit.pick)
        for record in verify:
            if record not in versions:
                versions[record] = (await provider.preview(jobs, record)).version
            seen = edit.seen.get(str(record))
            if seen is not None and seen != versions[record].digest:
                raise Stale("Lyrics changed since the preview. Search again to review them.")
        choice = previous.choice
        if edit.pick is not None:
            choice = versions[edit.pick] if edit.pick else None
        rejected = dict.fromkeys(previous.rejected)
        for record in edit.allow:
            rejected.pop(LyricVersion(record, edit.seen.get(str(record), "")), None)
        for record in edit.reject:
            rejected[versions[record]] = None
        decisions[edit.track] = LyricDecision(choice, tuple(rejected))
    return decisions


def save(album: Album, decisions: dict[str, LyricDecision]) -> bool:
    """Under the album reservation. Verify the full batch before writing any
    part, and never write a merged album sidecar back to its member folders."""
    pending: dict[Path, Sidecar] = {}
    rows = {t.key: t for t in lyrics.read_album(album, external=False) if t.release_track_id}
    for key, decision in decisions.items():
        track = rows.get(key)
        if not track or not track.release_track_id:
            raise Stale("Tracks or saved choices changed. Reload the album and try again.")
        folder = track.folder
        owner = pending.get(folder) or sidecar.read(folder)
        if (
            not owner
            or not album.sidecar
            or owner.mb_release_id != album.sidecar.mb_release_id
            or owner.lrclib.get(track.release_track_id) != track.decision
        ):
            raise Stale("The album changed. Reload it and try again.")
        saved = owner.lrclib.copy()
        if decision == LyricDecision():
            saved.pop(track.release_track_id, None)
        else:
            saved[track.release_track_id] = decision
        if saved != owner.lrclib:
            pending[folder] = replace(owner, lrclib=saved)
    for folder, updated in pending.items():
        sidecar.write(folder, updated)
    return bool(pending)

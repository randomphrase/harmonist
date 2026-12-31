"""Verify Next and preference changes together before an album write."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, TypeAdapter

from . import background, lrclib, lyric_coverage, lyric_languages, lyrics, sidecar
from .models import Album, LyricVersion, Sidecar, TrackLyrics


class Stale(Exception):
    """The files, decisions or reviewed words have changed under the chooser."""


class Replacement(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    position: PositiveInt = Field(alias="copy")
    pick: PositiveInt
    timing_upgrade: bool = False
    languages: list[str] | None = Field(default=None, min_length=1)


class Change(BaseModel):
    """One track’s Next selection and changes to its suggestion preferences."""

    model_config = ConfigDict(strict=True, extra="forbid")
    track: str = Field(pattern="^[0-9a-f]{64}$")
    pick: PositiveInt | Literal["no-lyrics"] | None = None
    languages: list[str] | None = Field(default=None, min_length=1)
    replacements: list[Replacement] = Field(default_factory=list, max_length=100)
    remove: list[PositiveInt] = Field(default_factory=list, max_length=100)
    word_upgrade: bool = False
    require_timing: bool = False
    reject: list[PositiveInt] = Field(default_factory=list, max_length=100)
    allow: list[PositiveInt] = Field(default_factory=list, max_length=100)
    seen: dict[str, str] = Field(default_factory=dict)
    clear: bool = False


changes = TypeAdapter(Annotated[list[Change], Field(min_length=1, max_length=500)])


@dataclass(frozen=True)
class Selection:
    preview: lrclib.Preview
    languages: tuple[str, ...]


@dataclass(frozen=True)
class Prepared:
    rejected: tuple[LyricVersion, ...]
    pick: lrclib.Preview | Literal["no-lyrics"] | None = None
    remove: frozenset[int] = frozenset()
    languages: tuple[str, ...] = ()
    replacements: dict[int, Selection] = field(default_factory=dict)


def timing_results(
    tracks: Iterable[lyrics.Track],
    plan: lyric_coverage.LyricsPlan,
    previews: dict[int, lrclib.Preview],
) -> list[lrclib.Result]:
    """Use the same local and remote evidence for the chooser and bulk Apply."""
    rows = {t.content_key: t for t in tracks if t.release_track_id}
    results: dict[str, lrclib.Result] = {}
    for match in plan.timing:
        row = rows.get(match.content_key)
        preview = previews[match.record]
        if (
            not row
            or row.release_track_id != match.track_id
            or preview.version.digest != match.digest
            or preview.version in row.rejected
            or row.upgrade(preview.source) != lyrics.Upgrade(match.position, "Timing")
            or preview.source.timing != match.after
        ):
            raise Stale("Tracks, lyrics or preferences changed. Check the album again.")
        result = results.setdefault(match.track_id, lrclib.Result(row, []))
        result.candidates.append(match.candidate)
        result.checked[match.record] = preview
    return list(results.values())


def _languages(codes: list[str] | None, current: tuple[str, ...]) -> tuple[str, ...]:
    if codes is None:
        return current or ("und",)
    chosen = tuple(codes)
    if chosen in {("und",), ("mul",)}:
        return chosen
    selected = lyric_languages.canonical(chosen)
    if len(selected) != len(chosen):
        raise Stale("Invalid lyric languages. Review the selection and try again.")
    # Preserve an original ID3 alias when the listener accepts the default.
    return current if selected == lyric_languages.canonical(current) else selected


def _copy_languages(row: lyrics.Track, edit: Change) -> dict[int, tuple[str, ...]]:
    """Validate the complete target set, including simultaneous ID3 language changes."""
    if not edit.replacements and not edit.remove:
        return {}
    target = row.lyric_field
    positions = [*edit.remove, *(r.position for r in edit.replacements)]
    if (
        not row.can_edit_copies
        or not target
        or edit.pick
        or edit.clear
        or edit.word_upgrade
        or edit.require_timing
        or len(set(positions)) != len(positions)
        or max(positions) > len(target.copies)
        or len(edit.remove) >= len(target.copies)
    ):
        raise Stale("Choose one action per embedded lyric and keep at least one copy.")
    choices = {
        r.position: _languages(r.languages, row.languages_for(r.position))
        for r in edit.replacements
    }
    if target.tag == "USLT":
        keys = set()
        for i, copy in enumerate(target.copies, 1):
            if i in edit.remove:
                continue
            codes = choices.get(i, (copy.language,))
            key = (codes[0] if len(codes) == 1 else "mul", copy.description)
            if key in keys:
                raise Stale(
                    "Two MP3 lyrics would have the same language and description. Choose a different language or remove one copy."
                )
            keys.add(key)
    return choices


async def prepare(
    jobs: background.Jobs, provider: lrclib.Client, album: Album, edits: list[Change]
) -> dict[str, Prepared]:
    # Validate the entire selection before the first provider request.
    check_neighbours = any(
        e.word_upgrade or e.require_timing or any(r.timing_upgrade for r in e.replacements)
        for e in edits
    )
    rows = {
        t.key: t
        for t in await jobs.io.run(lambda: lyrics.read_album(album, external=check_neighbours))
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
    copy_languages = {}
    for edit in edits:
        row = rows[edit.track]
        if edit.languages is not None:
            if not isinstance(edit.pick, int):
                raise Stale("Invalid lyric languages. Review the selection and try again.")
            selections[edit.track] = _languages(edit.languages, row.current_languages)
        copy_languages[edit.track] = _copy_languages(row, edit)

    previews: dict[int, lrclib.Preview] = {}
    decisions = {}
    for edit in edits:
        if edit.clear:
            decisions[edit.track] = Prepared(())
            continue
        # A choice can be made from the metadata alone. If a preview was
        # opened, never silently substitute a later revision for that one.
        verify = [*edit.reject, *(r.pick for r in edit.replacements)]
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
        row = rows[edit.track]
        if (edit.require_timing or edit.word_upgrade) and (
            not isinstance(pick, lrclib.Preview) or not row.upgrade(pick.source)
        ):
            raise Stale("The suggested timing changed. Review Next and try again.")
        for replacement in edit.replacements:
            if not replacement.timing_upgrade:
                continue
            preview = previews[replacement.pick]
            if (
                str(replacement.pick) not in edit.seen
                or preview.version in rejected
                or row.upgrade(preview.source) != lyrics.Upgrade(replacement.position, "Timing")
            ):
                raise Stale("The suggested timing no longer matches this copy. Search again.")
        decisions[edit.track] = Prepared(
            tuple(rejected),
            pick,
            frozenset(edit.remove),
            selections.get(edit.track, ()),
            {
                r.position: Selection(previews[r.pick], copy_languages[edit.track][r.position])
                for r in edit.replacements
            },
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
        if choices.source or choices.copy_sources or choices.rejected:
            saved[track_id] = choices
        else:
            saved.pop(track_id)
        pending[folder] = replace(owner, lrclib=saved)
    for folder, updated in pending.items():
        sidecar.write(folder, updated)
    return bool(pending)

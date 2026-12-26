"""Write reviewed lyrics and undo only those writes, independently of MusicBrainz.

The original field goes in private history detail before any file is touched.
A separate completion record makes only successful writes appear as changes.
Both use objects rather than the [before, after] pairs of owned tags, so even
older builds skip them when displaying or undoing MusicBrainz changes.
"""

from __future__ import annotations

import logging
import stat
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from pydantic import BaseModel, ConfigDict, PositiveInt

from . import (
    activity_store,
    album_files,
    audit,
    formats,
    lyric_choices,
    lyrics,
    sidecar,
    tag_history,
    tagger,
)
from .formats.lyrics import Field, digest
from .job_store import AlbumHistory
from .lyric_choices import Stale
from .models import Album, LyricSource, TrackLyrics

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Edit:
    track: lyrics.Track
    before: Field
    after: Field
    record_id: int | None = None


class Change(BaseModel):
    """Private detail for a completed change. The backup belongs to this action."""

    model_config = ConfigDict(frozen=True)
    release: str
    before: Field
    after: str
    timing: str
    previous_record: PositiveInt | None = None


@dataclass(frozen=True)
class Restore:
    track_id: str
    file: str
    change: Change
    position: str | None


def history_rows(history: AlbumHistory) -> dict[int, list[Restore]]:
    """Group by the same user-facing History entries as tags and artwork."""
    result = {}
    for anchor, records in tag_history.group_records(history.events, history.detail).items():
        backups = {r.track_ref: r.changes for r in records if "lyric_backup" in r.changes}
        rows = []
        for record in records:
            if "lyrics" not in record.changes:
                continue
            try:
                backup = backups[record.track_ref]
                change = Change.model_validate(
                    dict(
                        record.changes["lyrics"],
                        before=backup["lyric_backup"],
                        previous_record=backup.get("lyric_record"),
                    )
                )
            except KeyError, TypeError, ValueError:
                log.warning(
                    "Missing or unreadable lyrics backup for history entry %s",
                    anchor,
                    extra={"_activity": True},
                )
                break
            rows.append(Restore(record.track_ref, record.file, change, record.position))
        else:
            if rows:
                result[anchor] = rows
    return result


def history_summary(history: AlbumHistory) -> dict[int, tuple[tag_history.FieldChange]]:
    """Show only the timings of completed writes. Keep the backups private to Undo."""
    result = {}
    for anchor, rows in history_rows(history).items():
        entries = [(r.file, r.position, r.change.before.timing, r.change.timing) for r in rows]
        result[anchor] = (tag_history.field_change("Lyrics", entries, total=None),)
    return result


def apply(album: Album, decisions: dict[str, lyric_choices.Prepared]) -> tuple[int, bool]:
    """Verify the batch under one reservation. A failed backup or file write
    leaves the suggestion preferences intact."""
    rows = {t.key: t for t in lyrics.read_album(album, external=False) if t.release_track_id}
    if not decisions.keys() <= rows.keys():
        raise Stale("Tracks, lyrics or preferences changed. Reload the album and try again.")
    batch = [(rows[key], decision) for key, decision in decisions.items()]
    edits = []
    for row, decision in batch:
        if not (preview := decision.pick):
            continue
        before = row.lyric_field
        assert before is not None  # checked before lookup, fingerprint is part of the key
        if preview == "no-lyrics":
            if not row.can_mark_no_lyrics:
                raise Stale("Lyrics changed. Reload the album and try again.")
            marked = before.with_no_lyrics()
            if before != marked:
                edits.append(Edit(row, before, marked))
            continue
        if (
            not row.marked_no_lyrics
            and before.text is not None
            and digest(before.text) == preview.version.digest
        ):
            continue
        edits.append(
            Edit(row, before, before.with_text(preview.content), preview.version.record_id)
        )
    return _write(album, edits, undo=False, batch=batch)


def restore(album: Album, plan: Sequence[Restore]) -> tuple[int, list[str]]:
    """A rename is fine. A different release, ambiguous track or later edit is not."""
    rows = {
        t.release_track_id: t
        for t in lyrics.read_album(album, external=False)
        if t.release_track_id
    }
    edits = []
    skipped = []
    for item in plan:
        row = rows.get(item.track_id)
        if not (
            row
            and album.sidecar
            and item.change.release == album.sidecar.mb_release_id
            and row.lyric_field
            and (target := row.lyric_field.restore(item.change.before, item.change.after))
        ):
            skipped.append(item.file)
            continue
        edits.append(Edit(row, row.lyric_field, target, item.change.previous_record))
    count, _ = _write(album, edits, undo=True)
    return count, skipped


def _write(
    album: Album,
    edits: Sequence[Edit],
    *,
    undo: bool,
    batch: Sequence[tuple[lyrics.Track, lyric_choices.Prepared]] = (),
) -> tuple[int, bool]:
    # Keep the source of every completed write, even if a later file fails.
    # Preference changes still wait for the whole batch to succeed.
    pending: dict[Path, tuple[lyrics.Track, TrackLyrics]] = {}
    try:
        for edit in _write_tags(album, edits, undo=undo):
            row = edit.track
            source = None
            if edit.record_id and edit.after.text:
                assert album.sidecar and album.sidecar.mb_release_id
                source = LyricSource(
                    edit.record_id, digest(edit.after.text), album.sidecar.mb_release_id
                )
            pending[row.path] = (row, replace(row.lrclib, source=source))
    finally:
        if pending and len(pending) < len(edits):
            try:
                lyric_choices.save(album, pending.values())
            except OSError, sidecar.InvalidSidecarError, sidecar.UnsupportedSchemaVersionError:
                # The file failure still needs to reach the caller.
                log.exception("Couldn’t save sources after a partial lyrics write for %s", album.id)

    count = len(edits)
    for row, decision in batch:
        if row.rejected != decision.rejected:
            _, choices = pending.get(row.path, (row, row.lrclib))
            pending[row.path] = (row, replace(choices, rejected=decision.rejected))
    try:
        saved = lyric_choices.save(album, pending.values())
    except (OSError, sidecar.InvalidSidecarError, sidecar.UnsupportedSchemaVersionError) as error:
        if not count:
            raise
        outcome = "Restored lyrics" if undo else "Embedded lyrics"
        if not undo and any(d.pick == "no-lyrics" for _, d in batch):
            outcome = "Updated lyrics tags"
        raise OSError(
            f"{outcome} in {count} track{'s' if count != 1 else ''}. "
            "Couldn’t finish saving lyrics sources or preferences. "
            "The file changes can be undone in History."
        ) from error
    return count, saved


def _write_tags(album: Album, edits: Sequence[Edit], *, undo: bool) -> Iterator[Edit]:
    if not edits:
        return
    assert album.sidecar and album.sidecar.mb_release_id
    signatures = {}
    for edit in edits:
        current = edit.track.path.lstat()
        if not stat.S_ISREG(current.st_mode):
            raise Stale(
                f"Cannot change lyrics on {edit.track.filename}. A regular audio file is required."
            )
        signatures[edit.track.path] = album_files.signature(current)
    audit.record("lyrics.restore" if undo else "lyrics.embed", album_id=album.id, tracks=len(edits))
    # A failed backup on the last file must not cost the first file its lyrics.
    for edit in edits:
        row = edit.track
        event = audit.record(
            "lyrics.backup",
            album_id=album.id,
            file=row.filename,
            track=row.release_track_id,
            digest=edit.before.fingerprint,
        )
        if event is None or not activity_store.record_tag_changes(
            event,
            file=row.filename,
            track_ref=row.release_track_id,
            changes={"lyric_backup": asdict(edit.before), "lyric_record": row.embedded_record},
        ):
            raise OSError("Couldn’t keep the lyrics for Undo. No files changed.")

    for edit in edits:
        row = edit.track
        # A path may now name a different file with the same lyrics (or none).
        # The album reservation serialises Harmonist, not other file editors.
        if album_files.signature(row.path.lstat()) != signatures[row.path]:
            raise OSError(f"{row.filename} changed during backup. Stopped writing lyrics.")
        with tagger.metadata_write(row.path):
            formats.write_lyrics(row.path, edit.before, edit.after)
        # Undoing a marker can restore another language. Reversing that
        # restoration must protect the exact restored language as well.
        after = (
            edit.after.review_fingerprint
            if edit.before.track_language == "zxx"
            else edit.after.fingerprint
        )
        event = audit.record(
            "lyrics.track",
            album_id=album.id,
            file=row.filename,
            track=row.release_track_id,
            lrclib=edit.record_id,
            before=edit.before.timing,
            after=edit.after.timing,
            digest=after,
        )
        position = str(row.number) if row.number is not None else None
        if position and row.disc and row.disc > 1:
            position = f"{row.disc}-{position}"
        if event is None or not activity_store.record_tag_changes(
            event,
            file=row.filename,
            track_ref=row.release_track_id,
            position=position,
            changes={
                "lyrics": {
                    "release": album.sidecar.mb_release_id,
                    "after": after,
                    "timing": edit.after.timing,
                }
            },
        ):
            raise OSError(
                f"Lyrics changed on {row.filename}, but recording Undo failed. Stopped writing."
            )
        yield edit

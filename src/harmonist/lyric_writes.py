"""Write reviewed lyrics and undo only those writes, independently of MusicBrainz.

The original field goes in private history detail before any file is touched.
A separate completion record makes only successful writes appear as changes.
Both use objects rather than the [before, after] pairs of owned tags, so even
older builds skip them when displaying or undoing MusicBrainz changes.
"""

from __future__ import annotations

import logging
import stat
from collections.abc import Sequence
from dataclasses import asdict, dataclass

from pydantic import BaseModel, ConfigDict

from . import (
    activity_store,
    album_files,
    audit,
    background,
    formats,
    lrclib,
    lyrics,
    tag_history,
    tagger,
)
from .formats.lyrics import Field
from .job_store import AlbumHistory
from .lyric_choices import Stale
from .models import Album

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Edit:
    track: lyrics.Track
    before: Field
    after: Field


class Change(BaseModel):
    """Private detail for a completed change. The backup belongs to this action."""

    model_config = ConfigDict(frozen=True)
    release: str
    before: Field
    after: str
    timing: str


@dataclass(frozen=True)
class Restore:
    track_id: str
    file: str
    change: Change


def history_rows(history: AlbumHistory) -> dict[int, list[Restore]]:
    """Group by the same user-facing History entries as tags and artwork."""
    result = {}
    for anchor, records in tag_history.group_records(history.events, history.detail).items():
        backups = {
            r.track_ref: r.changes["lyric_backup"] for r in records if "lyric_backup" in r.changes
        }
        rows = []
        for record in records:
            if "lyrics" not in record.changes:
                continue
            try:
                change = Change.model_validate(
                    dict(record.changes["lyrics"], before=backups[record.track_ref])
                )
            except KeyError, TypeError, ValueError:
                log.warning(
                    "Missing or unreadable lyrics backup for history entry %s",
                    anchor,
                    extra={"_activity": True},
                )
                break
            rows.append(Restore(record.track_ref, record.file, change))
        else:
            if rows:
                result[anchor] = rows
    return result


def _selection(album: Album, keys: Sequence[str]) -> list[lyrics.Track]:
    selected = set(keys)
    rows = [t for t in lyrics.read_album(album, external=False) if t.embed_key in selected]
    if not keys or len(rows) != len(keys) or len(selected) != len(keys):
        raise Stale("Tracks, lyrics or saved choices changed. Reload the album and try again.")
    return rows


async def prepare(
    jobs: background.Jobs, provider: lrclib.Client, album: Album, keys: list[str]
) -> dict[str, str]:
    """Check every saved version once, outside the write reservation."""
    rows = await jobs.io.run(lambda: _selection(album, keys))
    verified: dict[int, lrclib.Preview] = {}
    result = {}
    for row in rows:
        assert row.decision and row.decision.choice and row.embed_key
        choice = row.decision.choice
        if choice.record_id not in verified:
            verified[choice.record_id] = await provider.preview(jobs, choice.record_id)
        preview = verified[choice.record_id]
        if preview.version != choice:
            raise Stale(
                f"Lyrics changed for {row.filename}. Search again to review the new version."
            )
        result[row.embed_key] = preview.content
    return result


def embed(album: Album, verified: dict[str, str]) -> int:
    """Recheck local inputs, including timestamps and saved decisions, under ownership."""
    edits = []
    for row in _selection(album, list(verified)):
        assert row.lyric_field and row.embed_key
        edits.append(Edit(row, row.lyric_field, row.lyric_field.with_text(verified[row.embed_key])))
    return _write(album, edits, undo=False)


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
            and row.lyric_field.fingerprint == item.change.after
        ):
            skipped.append(item.file)
            continue
        edits.append(Edit(row, row.lyric_field, item.change.before))
    return _write(album, edits, undo=True), skipped


def _write(album: Album, edits: Sequence[Edit], *, undo: bool) -> int:
    if not edits:
        return 0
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
            changes={"lyric_backup": asdict(edit.before)},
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
        event = audit.record(
            "lyrics.track",
            album_id=album.id,
            file=row.filename,
            track=row.release_track_id,
            lrclib=row.decision.choice.record_id
            if not undo and row.decision and row.decision.choice
            else None,
            before=edit.before.timing,
            after=edit.after.timing,
            digest=edit.after.fingerprint,
        )
        if event is None or not activity_store.record_tag_changes(
            event,
            file=row.filename,
            track_ref=row.release_track_id,
            changes={
                "lyrics": {
                    "release": album.sidecar.mb_release_id,
                    "after": edit.after.fingerprint,
                    "timing": edit.after.timing,
                }
            },
        ):
            raise OSError(
                f"Lyrics changed on {row.filename}, but recording Undo failed. Stopped writing."
            )
    return len(edits)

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
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from pydantic import BaseModel, ConfigDict, PositiveInt

from . import (
    activity_store,
    album_files,
    audit,
    formats,
    lrclib,
    lyric_choices,
    lyric_coverage,
    lyric_languages,
    lyrics,
    sidecar,
    tag_history,
    tagger,
)
from .formats.lyrics import Copy, Field, digest
from .job_store import AlbumHistory
from .lyric_choices import Stale
from .models import Album, LyricSource, Sidecar, TrackLyrics

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Edit:
    track: lyrics.Track
    before: Field
    after: Field
    source: LyricSource | None = None
    removed: frozenset[int] = frozenset()
    copy_sources: dict[str, LyricSource] = field(default_factory=dict)
    replaced: bool = False

    @property
    def choices(self) -> TrackLyrics:
        return replace(self.track.lrclib, source=self.source, copy_sources=self.copy_sources)


class Change(BaseModel):
    """Private detail for a completed change. The backup belongs to this action."""

    model_config = ConfigDict(frozen=True)
    release: str
    before: Field
    after: str
    timing: str
    previous_record: PositiveInt | None = None
    previous_digest: str | None = None
    previous_languages: tuple[str, ...] = ()
    source_languages: tuple[str, ...] | None = None
    frame_language: str = ""
    previous_copies: dict[str, LyricSource] = {}
    copy_sources: dict[str, LyricSource] = {}
    copy_details: tuple[tuple[str, tuple[str, ...]], ...] = ()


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
                # Older backups stored only the record and digest, at the top level.
                source = dict(backup.get("lyric_source", {}))
                change = Change.model_validate(
                    dict(
                        record.changes["lyrics"],
                        before=backup["lyric_backup"],
                        previous_record=source.get("record_id", backup.get("lyric_record")),
                        previous_digest=source.get("digest", backup.get("lyric_digest")),
                        previous_languages=source.get("languages", ()),
                        previous_copies=source.get("copies", {}),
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


def _copy_details(
    target: Field, credits: dict[str, LyricSource]
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    return tuple(
        (
            copy.source.timing,
            lyric_languages.for_copy(
                copy.tag, copy.language, credits[key].languages if key in credits else ()
            ),
        )
        for copy, key in zip(target.copies, target.source_keys, strict=True)
    )


def _summary(details: tuple[tuple[str, tuple[str, ...]], ...]) -> str:
    labels = [
        " · ".join(filter(None, (timing, ", ".join(map(lyric_languages.name, codes)))))
        for timing, codes in details
    ]
    return f"{len(labels)} copies · " + " / ".join(labels)


def history_summary(history: AlbumHistory) -> dict[int, tuple[tag_history.FieldChange]]:
    """Show timings or copy counts for completed writes. Keep backups private to Undo."""
    result = {}
    for anchor, rows in history_rows(history).items():
        entries = []
        for row in rows:
            change = row.change
            before, after = change.before.timing, change.timing
            if change.copy_details:
                after = _summary(change.copy_details)
                if change.before.additional:
                    before = _summary(_copy_details(change.before, change.previous_copies))
            elif before == after and change.source_languages is not None:
                old = lyric_languages.for_copy(
                    change.before.tag, change.before.language, change.previous_languages
                ) or ("und",)
                new = lyric_languages.for_copy(
                    change.before.tag, change.frame_language, change.source_languages
                ) or ("und",)
                if old != new:
                    before = ", ".join(map(lyric_languages.name, old))
                    after = ", ".join(map(lyric_languages.name, new))
            entries.append((row.file, row.position, before, after))
        result[anchor] = (tag_history.field_change("Lyrics", entries, total=None),)
    return result


def apply(album: Album, decisions: dict[str, lyric_choices.Prepared]) -> tuple[int, bool]:
    """Verify the batch under one reservation. A failed backup or file write
    leaves the suggestion preferences intact."""
    rows = {t.key: t for t in lyrics.read_album(album, external=False) if t.release_track_id}
    if not decisions.keys() <= rows.keys():
        raise Stale("Tracks, lyrics or preferences changed. Reload the album and try again.")
    batch = [(rows[key], decision) for key, decision in decisions.items()]
    return _apply_batch(album, batch)


def apply_timing(
    album: Album,
    plan: lyric_coverage.LyricsPlan,
    previews: dict[int, lrclib.Preview],
    *,
    decline: bool,
) -> int:
    """Recheck all copies after the network wait, before any write or rejection."""
    batch = []
    for result in lyric_choices.timing_results(lyrics.read_album(album), plan, previews):
        row = result.track
        rejected = list(row.rejected)
        replacements = {}
        pick = None
        for match in plan.timing:
            if match.track_id != row.release_track_id:
                continue
            preview = previews[match.record]
            if decline:
                rejected.append(preview.version)
            elif row.can_edit_copies:
                replacements[match.position] = lyric_choices.Selection(
                    preview, row.languages_for(match.position) or ("und",)
                )
            else:
                pick = preview
        batch.append(
            (row, lyric_choices.Prepared(tuple(rejected), pick, replacements=replacements))
        )
    _apply_batch(album, batch)
    return len(batch)


def cleanup(album: Album, fingerprint: str, *, keep: bool) -> int:
    """Rebuild the entire reviewed album under its reservation, without LRCLIB."""
    release = album.sidecar.mb_release_id if album.sidecar else None
    if not release:
        raise Stale("The album match changed after review.")
    rows = lyrics.read_album(album, external=False)
    proposals = {
        row.release_track_id: proposal
        for row in rows
        if row.release_track_id and (proposal := row.cleanup)
    }
    reviewed = lyric_coverage.plan(release, proposals)
    if not reviewed or reviewed.fingerprint != fingerprint:
        raise Stale("The lyrics or album match changed after review.")
    targets = [row for row in rows if row.release_track_id in proposals]
    audit.record(
        "lyrics.keep" if keep else "lyrics.cleanup",
        album_id=album.id,
        tracks=reviewed.tracks,
        copies=reviewed.copies,
        plan=reviewed.fingerprint,
    )
    if keep:
        _save_kept(album, targets, keep=True)
        return len(targets)
    batch = [
        (
            row,
            lyric_choices.Prepared(
                row.rejected, remove=frozenset(i for i, _ in proposals[row.release_track_id].pairs)
            ),
        )
        for row in targets
        if row.release_track_id
    ]
    count, _ = _apply_batch(album, batch)
    return count


def resume_cleanup(album: Album, key: str) -> None:
    for row in lyrics.read_album(album, external=False):
        if row.key == key and row.keeping_copies:
            _save_kept(album, [row], keep=False)
            return
    raise Stale("The track or its lyrics changed. Reload the album and try again.")


def _save_kept(album: Album, rows: Sequence[lyrics.Track], *, keep: bool) -> None:
    pending: dict[Path, Sidecar] = {}
    for row in rows:
        owner = pending.get(row.folder) or sidecar.read(row.folder)
        track = row.release_track_id
        if (
            not owner
            or not track
            or not album.sidecar
            or not row.lyric_field
            or owner.mb_release_id != album.sidecar.mb_release_id
            or owner.kept_lyric_copies.get(track) != row.kept_copies
        ):
            raise Stale("The lyrics preferences changed after review.")
        kept = owner.kept_lyric_copies.copy()
        if keep:
            kept[track] = row.lyric_field.review_fingerprint
        else:
            del kept[track]
        pending[row.folder] = replace(owner, kept_lyric_copies=kept)
    for path, updated in pending.items():
        sidecar.write(path, updated)


def _replacement(
    before: Field, selection: lyric_choices.Selection, release: str
) -> tuple[Field, LyricSource]:
    preview = selection.preview
    languages = selection.languages
    language = languages[0] if len(languages) == 1 else "mul"
    source = LyricSource(
        preview.version.record_id,
        preview.version.digest,
        release,
        languages if len(languages) > 1 or (before.tag != "USLT" and language != "und") else (),
    )
    # Preserve the exact text, encoding and line endings for a language-only change.
    if (
        before.track_language != "zxx"
        and before.text is not None
        and digest(before.text) == source.digest
    ):
        after = replace(before, language=language) if before.tag == "USLT" else before
    else:
        after = before.with_text(preview.content, language=language)
    return after, source


def _copy_edit(row: lyrics.Track, decision: lyric_choices.Prepared, release: str) -> Edit | None:
    before = row.lyric_field
    assert before and before.additional
    kept: list[tuple[Copy, LyricSource | None]] = []
    for i, (copy, credit) in enumerate(zip(before.copies, row.embedded_sources, strict=True), 1):
        if i in decision.remove:
            continue
        if selection := decision.replacements.get(i):
            updated, source = _replacement(Field.from_copies([copy], ""), selection, release)
            copy = updated.copies[0]
            credit = source
        kept.append((copy, credit))
    if decision.replacements:
        # Carry credits with their own values through ID3 reordering and Vorbis tag moves.
        kept.sort(key=lambda pair: pair[0].order)
        language = "" if before.track_language == "zxx" else before.track_language
        after = Field.from_copies([c for c, _ in kept], language)
    else:
        after = before.without(decision.remove)
    if after == before and tuple(s for _, s in kept) == row.embedded_sources:
        return None
    if not after.additional:
        return Edit(
            row, before, after, kept[0][1], decision.remove, replaced=bool(decision.replacements)
        )
    sources = {key: s for key, (_, s) in zip(after.source_keys, kept, strict=True) if s}
    return Edit(
        row,
        before,
        after,
        removed=decision.remove,
        copy_sources=sources,
        replaced=bool(decision.replacements),
    )


def _apply_batch(
    album: Album, batch: Sequence[tuple[lyrics.Track, lyric_choices.Prepared]]
) -> tuple[int, bool]:
    edits = []
    for row, decision in batch:
        if decision.remove or decision.replacements:
            assert album.sidecar and album.sidecar.mb_release_id
            if edit := _copy_edit(row, decision, album.sidecar.mb_release_id):
                edits.append(edit)
            continue
        if not (preview := decision.pick):
            continue
        before = row.lyric_field
        assert before is not None  # checked before lookup, fingerprint is part of the key
        if preview == "no-lyrics":
            if not row.can_replace:
                raise Stale("Lyrics changed. Reload the album and try again.")
            marked = before.with_no_lyrics()
            if before != marked:
                edits.append(Edit(row, before, marked))
            continue
        current = row.current_languages or ("und",)
        languages = decision.languages or current
        assert album.sidecar and album.sidecar.mb_release_id
        after, source = _replacement(
            before, lyric_choices.Selection(preview, languages), album.sidecar.mb_release_id
        )
        if after == before and languages == current:
            continue
        edits.append(Edit(row, before, after, source))
    return _write(album, edits, undo=False, batch=batch)


def restore(
    album: Album, plan: Sequence[Restore], *, keep_duplicates: bool = False
) -> tuple[int, list[str]]:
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
            # Changing the named languages behind a "mul" frame or any lyric
            # without a language field can leave the entire audio file untouched.
            and (
                not row.embedded_source
                or row.embedded_source.languages == (item.change.source_languages or ())
            )
            # A file write can succeed before its sidecar fails. Missing
            # credits are safe to restore over, later language choices aren't.
            and all(
                item.change.copy_sources.get(key) == credit
                for key, credit in row.copy_sources.items()
            )
            and (target := row.lyric_field.restore(item.change.before, item.change.after))
        ):
            skipped.append(item.file)
            continue
        source = None
        if item.change.previous_record:
            # Older backups have just one value and need no separate digest.
            previous = item.change.previous_digest or digest(target.text or "")
            source = LyricSource(
                item.change.previous_record,
                previous,
                item.change.release,
                item.change.previous_languages,
            )
        edits.append(
            Edit(row, row.lyric_field, target, source, copy_sources=item.change.previous_copies)
        )
    count, _ = _write(album, edits, undo=True, keep_duplicates=keep_duplicates)
    return count, skipped


def _write(
    album: Album,
    edits: Sequence[Edit],
    *,
    undo: bool,
    keep_duplicates: bool = False,
    batch: Sequence[tuple[lyrics.Track, lyric_choices.Prepared]] = (),
) -> tuple[int, bool]:
    # Keep the source and Undo decisions of every completed write, even if a
    # later file fails. LRCLIB rejections wait for the whole batch to succeed.
    pending: dict[Path, tuple[lyrics.Track, TrackLyrics]] = {}

    def save_completed() -> bool:
        if keep_duplicates:
            # An explicit Undo must survive the next unattended pass, even if
            # another track failed. Protect only the exact copies restored.
            restored = [
                edit.track._replace(lyric_field=edit.after)
                for edit in edits
                if edit.track.path in pending and edit.after.cleanup
            ]
            _save_kept(album, restored, keep=True)
        return lyric_choices.save(album, pending.values())

    try:
        for edit in _write_tags(album, edits, undo=undo):
            row = edit.track
            choices = edit.choices
            if edit.before == edit.after:
                # A sidecar-only edit has already committed before its completion event.
                row = row._replace(lrclib=choices)
            pending[row.path] = (row, choices)
    finally:
        if pending and len(pending) < len(edits):
            try:
                save_completed()
            except (
                Stale,
                OSError,
                sidecar.InvalidSidecarError,
                sidecar.UnsupportedSchemaVersionError,
            ):
                # The file failure still needs to reach the caller.
                log.exception("Couldn’t save sources after a partial lyrics write for %s", album.id)

    count = len(edits)
    for row, decision in batch:
        if row.rejected != decision.rejected:
            owner, choices = pending.get(row.path, (row, row.lrclib))
            pending[row.path] = (owner, replace(choices, rejected=decision.rejected))
    try:
        saved = save_completed()
    except (
        Stale,
        OSError,
        sidecar.InvalidSidecarError,
        sidecar.UnsupportedSchemaVersionError,
    ) as error:
        if not count:
            raise
        outcome = "Restored lyrics" if undo else "Embedded lyrics"
        if not undo and any(d.pick == "no-lyrics" or d.remove or d.replacements for _, d in batch):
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
    if replacements := sum(not edit.removed or edit.replaced for edit in edits):
        audit.record(
            "lyrics.restore" if undo else "lyrics.embed", album_id=album.id, tracks=replacements
        )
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
            changes={
                "lyric_backup": asdict(edit.before),
                # A top-level pair of languages would look like an owned tag change.
                "lyric_source": asdict(row.embedded_source)
                if row.embedded_source
                else {"copies": {k: asdict(s) for k, s in row.copy_sources.items()}},
            },
        ):
            raise OSError("Couldn’t keep the lyrics for Undo. No files changed.")

    for edit in edits:
        row = edit.track
        # A path may now name a different file with the same lyrics (or none).
        # The album reservation serialises Harmonist, not other file editors.
        if album_files.signature(row.path.lstat()) != signatures[row.path]:
            raise OSError(f"{row.filename} changed during backup. Stopped writing lyrics.")
        if edit.removed:
            audit.record(
                "lyrics.remove",
                album_id=album.id,
                file=row.filename,
                track=row.release_track_id,
                copies=",".join(map(str, sorted(edit.removed))),
            )
        if edit.before == edit.after:
            # Only the source's language changed. Require a successful save
            # before claiming the change in History and leave the audio alone.
            lyric_choices.save(album, [(row, edit.choices)])
        else:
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
            lrclib=edit.source.record_id
            if edit.source
            else ",".join(str(s.record_id) for s in edit.copy_sources.values()) or None,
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
                    "frame_language": edit.after.language,
                    "source_languages": edit.source.languages if edit.source else (),
                    "copy_sources": {k: asdict(s) for k, s in edit.copy_sources.items()},
                    "copy_details": _copy_details(edit.after, edit.copy_sources)
                    if edit.after.additional
                    else (),
                }
            },
        ):
            raise OSError(
                f"Lyrics changed on {row.filename}, but recording Undo failed. Stopped writing."
            )
        yield edit

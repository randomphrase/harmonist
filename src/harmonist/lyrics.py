"""Local lyric sources for an album, in the same order as its audio files."""

from __future__ import annotations

import hashlib
import logging
import os
import stat
from collections import Counter, defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Literal, NamedTuple

from . import album_files, formats, lyric_coverage, lyric_languages, sidecar
from .formats.lyrics import Cleanup, Field, Local, Source, digest, parse
from .formats.owned import Owned
from .models import Album, LyricSource, LyricVersion, Sidecar, TrackLyrics

log = logging.getLogger(__name__)
EXTENSIONS = {".lrc", ".elrc"}


class Upgrade(NamedTuple):
    """One-based embedded copy and the effect of using a full transcription."""

    position: int
    kind: Literal["Timing", "Replacement"]


class CopyRow(NamedTuple):
    source: Source
    duplicate: bool
    # One-based position of the single language-specific match for XXX.
    keeper: int | None
    record: int | None
    languages: tuple[str, ...] = ()


class Track(NamedTuple):
    filename: str
    title: str | None
    disc: int | None
    number: int | None
    sources: tuple[Source, ...]
    errors: tuple[str, ...]
    artist: str
    album: str
    duration_ms: int | None
    folder: Path
    release_track_id: str | None
    lrclib: TrackLyrics
    lyric_field: Field | None
    path: Path
    no_lyrics_work: str | None = None
    embedded_sources: tuple[LyricSource | None, ...] = ()
    has_adjacent_lyrics: bool = False
    kept_copies: str | None = None
    work_languages: tuple[str, ...] = ()

    @property
    def embedded_source(self) -> LyricSource | None:
        """Retain the original single credit in backups if its words are still unique."""
        if len(self.embedded_sources) == 1:
            return self.embedded_sources[0]
        return self.lrclib.source if self.lrclib.source in self.embedded_sources else None

    @property
    def copy_sources(self) -> dict[str, LyricSource]:
        if not self.lyric_field or not self.lyric_field.additional or self.embedded_source:
            return {}
        return {
            key: source
            for key, source in zip(self.lyric_field.source_keys, self.embedded_sources, strict=True)
            if source
        }

    def languages_for(self, index: int) -> tuple[str, ...]:
        assert self.lyric_field
        copy = self.lyric_field.copies[index - 1]
        credit = self.embedded_sources[index - 1]
        return lyric_languages.for_copy(copy.tag, copy.language, credit.languages if credit else ())

    @property
    def current_languages(self) -> tuple[str, ...]:
        """The language default for a whole-track selection."""
        field = self.lyric_field
        if not field or field.additional or not field.text:
            return ()
        return self.languages_for(1)

    @property
    def next_languages(self) -> tuple[str, ...]:
        return self.suggest_languages(self.current_languages)

    def suggest_languages(self, current: tuple[str, ...]) -> tuple[str, ...]:
        if named := lyric_languages.canonical(current):
            return named
        if current == ("mul",) and len(self.work_languages) < 2:
            return current
        return self.work_languages or ("und",)

    @property
    def rejected(self) -> tuple[LyricVersion, ...]:
        return self.lrclib.rejected

    @property
    def key(self) -> str:
        # Reordering files or editing tags between opening the chooser and
        # submitting it must never send another track's details.
        fields = (self.folder, self.filename, self.content_key)
        return hashlib.sha256(repr(fields).encode()).hexdigest()

    @property
    def content_key(self) -> str:
        """What `key` holds a request to, without saying where the file is: for
        an answer that is kept, and outlives its folder's name (#1425)."""
        fields = (
            self.title,
            self.artist,
            self.album,
            self.duration_ms,
            self.release_track_id,
            self.lrclib,
            self.kept_copies,
            # A timestamp-only edit can leave the entire excerpt identical.
            self.lyric_field.review_fingerprint if self.lyric_field else None,
        )
        return hashlib.sha256(repr(fields).encode()).hexdigest()

    @property
    def searchable(self) -> bool:
        return bool(self.release_track_id and self.title and self.title.strip() and self.artist)

    @property
    def marked_no_lyrics(self) -> bool:
        return bool(self.lyric_field and self.lyric_field.track_language == "zxx")

    @property
    def can_replace(self) -> bool:
        """Whole-track choices are only safe with a single target."""
        return self.searchable and self.lyric_field is not None and not self.lyric_field.additional

    @property
    def can_edit_copies(self) -> bool:
        return bool(self.searchable and self.lyric_field and self.lyric_field.additional)

    @property
    def cleanup(self) -> Cleanup | None:
        if self.can_edit_copies and self.lyric_field:
            proposal = self.lyric_field.cleanup
            if proposal and proposal.fingerprint != self.kept_copies:
                return proposal
        return None

    @property
    def keeping_copies(self) -> bool:
        return bool(
            self.kept_copies
            and self.can_edit_copies
            and self.lyric_field
            and self.kept_copies == self.lyric_field.review_fingerprint
        )

    @property
    def copy_rows(self) -> list[CopyRow]:
        """Use complete tag values, including cues the display parser strips."""

        def credited(
            source: Source, duplicate: bool, keeper: int | None, credit: LyricSource | None
        ) -> CopyRow:
            languages = lyric_languages.for_copy(
                source.tag, source.language, credit.languages if credit else ()
            )
            return CopyRow(
                source, duplicate, keeper, credit.record_id if credit else None, languages
            )

        if not self.lyric_field or not self.lyric_field.additional:
            return [
                credited(
                    s, False, None, None if s.tag.lower() in EXTENSIONS else self.embedded_source
                )
                for s in self.sources
            ]
        copies = self.lyric_field.copies
        counts = Counter((c.text, c.description) for c in copies)
        cleanup = self.cleanup
        keepers = dict(cleanup.pairs) if cleanup else {}
        rows = []
        for index, copy in enumerate(copies, 1):
            source = copy.source
            content = (copy.text, copy.description)
            duplicate = bool(source.text and counts[content] > 1)
            rows.append(
                credited(source, duplicate, keepers.get(index), self.embedded_sources[index - 1])
            )
        rows.extend(
            CopyRow(s, False, None, None) for s in self.sources if s.tag.lower() in EXTENSIONS
        )
        return rows

    @property
    def suggest_no_lyrics(self) -> bool:
        """MusicBrainz can fill an empty track, never propose deleting local tags."""
        return (
            self.no_lyrics_work is not None
            and self.searchable
            and not self.sources
            and not self.errors
            and self.lyric_field is not None
            and self.lyric_field.text is None
            and not self.lyric_field.track_language
        )

    @property
    def single_line_synced_copy(self) -> bool:
        return (
            len(self.sources) == 1
            and self.sources[0].timing == "Line-synced"
            and not self.has_adjacent_lyrics
        )

    @property
    def can_suggest(self) -> bool:
        return (
            self.searchable
            and self.lyric_field is not None
            and not self.errors
            and not self.has_adjacent_lyrics
            and not self.no_lyrics_work
            and not self.marked_no_lyrics
        )

    def upgrade_targets(self) -> dict[int, Source]:
        """Count matches before excluding timed copies or staged duplicate removals."""
        if not self.can_suggest or not self.lyric_field:
            return {}
        sources = [copy.source for copy in self.lyric_field.copies]
        counts = Counter(source.words for source in sources)
        return {
            position: source
            for position, source in enumerate(sources, 1)
            if source.better_timings and counts[source.words] == 1
        }

    def upgrade(self, preview: Source) -> Upgrade | None:
        """Only a single embedded copy can be offered changed words."""
        for position, current in self.upgrade_targets().items():
            if preview.timing not in current.better_timings:
                continue
            if current.words == preview.words:
                return Upgrade(position, "Timing")
            if self.can_replace:
                return Upgrade(position, "Replacement")
        return None

    @property
    def timing(self) -> str:
        found = {source.timing for source in self.sources}
        for timing in ("Word-synced", "Line-synced", "Plain text"):
            if timing in found:
                return timing
        return ""


def all_no_lyrics(tracks: Sequence[Track]) -> bool:
    """Every work explicitly says No lyrics and no local file contradicts it."""
    return bool(tracks) and all(
        track.no_lyrics_work
        and not track.sources
        and not track.errors
        and not track.has_adjacent_lyrics
        and track.lyric_field is not None
        and track.lyric_field.text is None
        and track.lyric_field.track_language in ("", "zxx")
        for track in tracks
    )


# Navidrome's limit. A neighbouring file may also be a symlink or a pipe.
_MAX_BYTES = 1024 * 1024


def _open_local(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


def _read(path: Path) -> str:
    with open(path, "rb", opener=_open_local) as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError("Not a regular file")
        data = stream.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise OSError("Over 1 MiB")
    return data.decode("utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")


def _adjacent(files: Sequence[Path]) -> tuple[list[Source], list[str]]:
    sources = []
    errors = []
    for file in sorted(files):
        try:
            source = parse(file.suffix, _read(file))
        except OSError, UnicodeError:
            log.exception("Could not read lyrics file %s", file)
            errors.append(f"Couldn’t read {file.name}")
            continue
        if source:
            sources.append(source)
    return sources, errors


def scan_adjacent(tags: formats.ScanFields, files: Sequence[Path]) -> formats.ScanFields:
    """Keep cached audio facts independent of changes to neighbouring files."""
    if not files:
        return tags
    sources, errors = _adjacent(files)
    local = tags.lyrics | Local.of(sources) | Local.ADJACENT
    return tags._replace(lyrics=local | Local.UNREADABLE if errors else local)


def read_album(album: Album, *, external: bool = True) -> list[Track]:
    """Check the actual owner of each file before a lookup or decision."""
    audio = [(p, formats.read_tags(p)) for p in album_files.for_paths(album.folders)]
    owners = {folder: sidecar.read(folder) for folder in album.folders}
    return tracks(album, audio, owners=owners, external=external)


def _credits(
    field: Field, choices: TrackLyrics, release: str | None
) -> tuple[LyricSource | None, ...]:
    """A legacy single credit can follow its words only if the match is unique."""
    hashes = [digest(copy.text or "") for copy in field.copies]
    if source := choices.source:
        if source.release == release and hashes.count(source.digest) == 1:
            return tuple(source if h == source.digest else None for h in hashes)
        return (None,) * len(hashes)
    return tuple(
        credit
        if (credit := choices.copy_sources.get(key))
        and credit.release == release
        and credit.digest == h
        else None
        for key, h in zip(field.source_keys, hashes, strict=True)
    )


def tracks(
    album: Album,
    audio: Sequence[tuple[Path, formats.TrackTags]],
    *,
    owners: dict[Path, Sidecar | None] | None = None,
    external: bool = True,
) -> list[Track]:
    """Keep external lyrics independent of the audio tag cache. One directory
    listing per folder avoids two failed file opens per track on a NAS."""
    names = album_files.Naming(album.path, [path for path, _ in audio])
    matched = album.sidecar
    evidence = lyric_coverage.for_album(album)
    no_lyrics = {track: (recording, work) for track, recording, work in evidence.no_lyrics}
    languages = {track: (recording, codes) for track, recording, codes in evidence.languages}
    adjacent: dict[Path, list[Path]] = defaultdict(list)
    unavailable = set()
    # Neighbouring lyrics inform the display and automatic suggestions.
    # Manual choices only change embedded fields.
    directories = {path.parent for path, _ in audio} if external else set()
    for directory in directories:
        try:
            for entry in directory.iterdir():
                if entry.suffix.lower() in EXTENSIONS:
                    adjacent[entry.with_suffix("")].append(entry)
        except OSError:
            unavailable.add(directory)

    counts = Counter(tags.release_track_id for _, tags in audio)
    rows = []
    for path, tags in audio:
        sources = list(tags.lyrics)
        errors = []
        if tags.unreadable:
            errors.append("Couldn’t read embedded tags")
        if path.parent in unavailable:
            errors.append("Couldn’t check for lyrics files")
        # A neighbouring file can take precedence even if it has no readable lines.
        files = adjacent.get(path.with_suffix(""), [])
        neighbours, failures = _adjacent(files)
        sources.extend(neighbours)
        errors.extend(failures)
        owner = owners[path.parent] if owners is not None else matched
        track_id = tags.release_track_id
        if not (
            track_id
            and track_id.strip()
            and counts[track_id] == 1
            and not tags.unreadable
            and matched
            and matched.mb_release_id
            and owner
            and owner.mb_release_id == matched.mb_release_id == tags.owned.get(Owned.MB_ALBUM_ID)
        ):
            track_id = None
        no_lyrics_work = None
        work_languages: tuple[str, ...] = ()
        carried = tags.owned.get(Owned.MB_TRACK_ID)
        if track_id and track_id in languages:
            recording, codes = languages[track_id]
            if not carried or carried == recording:
                work_languages = codes
        if track_id and not errors and track_id in no_lyrics:
            recording, work = no_lyrics[track_id]
            if not carried or carried == recording:
                no_lyrics_work = work
        choices = owner.lrclib.get(track_id, TrackLyrics()) if owner and track_id else TrackLyrics()
        embedded_sources: tuple[LyricSource | None, ...] = ()
        if matched and tags.lyric_field and (choices.source or choices.copy_sources):
            embedded_sources = _credits(tags.lyric_field, choices, matched.mb_release_id)
        elif tags.lyric_field:
            embedded_sources = (None,) * len(tags.lyric_field.copies)
        rows.append(
            Track(
                names.name_of(path),
                tags.title,
                tags.disc_num,
                tags.track_num,
                tuple(sources),
                tuple(errors),
                (tags.artist or "").strip(),
                (tags.album or "").strip(),
                tags.duration_ms,
                path.parent,
                track_id,
                choices,
                tags.lyric_field,
                path,
                no_lyrics_work,
                embedded_sources,
                has_adjacent_lyrics=bool(files),
                kept_copies=owner.kept_lyric_copies.get(track_id) if owner and track_id else None,
                work_languages=work_languages,
            )
        )
    return rows

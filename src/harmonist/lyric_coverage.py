"""Work evidence for the Library and album page, from the same release snapshot."""

import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from . import album_files, credits, lrclib, lyric_languages, mb_tracks
from .formats.lyrics import Cleanup, Local
from .formats.types import ScanFields
from .models import Album, AlbumState, Release, Track


class Finding(StrEnum):
    PRESENT = "has-lyrics"
    MISSING = "likely-missing-lyrics"
    UPGRADE = "can-upgrade-lyrics"
    CLEANUP = "duplicate-lyrics"


class Significance(StrEnum):
    """The kind of lyrics change, independent of where it is routed."""

    TIMING = "timing"
    CLEANUP = "cleanup"


@dataclass(frozen=True)
class Timing:
    """One reviewed copy. No transcriptions are retained outside the file."""

    track_id: str
    # `lyrics.Track.content_key`: this is stored, and a folder can be renamed.
    content_key: str
    title: str
    position: int
    multiple: bool
    before: str
    after: str
    candidate: lrclib.Candidate
    digest: str

    @property
    def record(self) -> int:
        return self.candidate.id


@dataclass(frozen=True)
class LyricsPlan:
    """What a single album card authorises, independent of scan order."""

    significance: Significance
    fingerprint: str
    track_ids: frozenset[str]
    copies: int
    timing: tuple[Timing, ...] = ()
    checked_at: datetime | None = None

    @property
    def tracks(self) -> int:
        return len(self.track_ids)

    def rows(self, album: Album) -> list[tuple[str, ScanFields]]:
        """Only the reviewed tracks, in disc order. Resolve names for visible cards only."""
        names = album_files.Naming(album.path, [path for path, _, _ in album.scanned_audio])
        return sorted(
            [
                (names.name_of(path), tags)
                for path, _, tags in album.scanned_audio
                if tags.release_track_id in self.track_ids
            ],
            key=lambda row: (row[1].disc_num or 1, row[1].track_num or 0, row[0]),
        )


def plan(release: str, proposals: dict[str, Cleanup]) -> LyricsPlan | None:
    if not proposals:
        return None
    reviewed = [(key, p.fingerprint, p.pairs) for key, p in sorted(proposals.items())]
    level = Significance.CLEANUP
    fingerprint = hashlib.sha256(json.dumps([release, level, reviewed]).encode()).hexdigest()
    return LyricsPlan(
        level, fingerprint, frozenset(proposals), sum(len(p.pairs) for p in proposals.values())
    )


def cleanup(album: Album) -> LyricsPlan | None:
    """Only reviewed local copies on uniquely matched Library tracks."""
    sc = album.sidecar
    if (
        not sc
        or not sc.mb_release_id
        or album.state not in (AlbumState.COMPLETE, AlbumState.INCOMPLETE)
    ):
        return None
    if not any(tags.lyric_cleanup for _, _, tags in album.scanned_audio):
        return None
    counts = Counter(tags.release_track_id for _, _, tags in album.scanned_audio)
    return plan(
        sc.mb_release_id,
        {
            track: proposal
            for _, _, tags in album.scanned_audio
            if (proposal := tags.lyric_cleanup)
            and not tags.unreadable
            and tags.album_id == sc.mb_release_id
            and (track := tags.release_track_id)
            and track.strip()
            and counts[track] == 1
            and (tags.artist or "").strip()
            and sc.kept_lyric_copies.get(track) != proposal.fingerprint
        },
    )


@dataclass(frozen=True)
class WorkEvidence:
    # Release track and recording, plus the work ID for the album's source link.
    expected: frozenset[tuple[str, str]] = frozenset()
    no_lyrics: frozenset[tuple[str, str, str]] = frozenset()
    languages: frozenset[tuple[str, str, tuple[str, ...]]] = frozenset()


def _words(recording: Track) -> tuple[bool, str | None, tuple[str, ...]]:
    """Return evidence of words, a No lyrics work ID or a clear set of languages.

    An instrumental performance can be of a song with words, and one
    wordless work in a medley says nothing about the rest.
    """
    performances = [
        rel for rel in recording.get("work-relation-list") or [] if rel.get("type") == "performance"
    ]
    positive = False
    default: tuple[str, ...] = ()
    for rel in performances:
        work = rel.get("work") or {}
        if not work.get("id"):
            continue
        listed = set(work.get("languages") or [])
        language = work.get("language")
        languages = listed | {language} if language else listed
        credited = any(
            credit.get("type") in {"lyricist", "librettist"}
            for credit in work.get("artist-relation-list") or []
        )
        if len(performances) == 1 and languages == {"zxx"} and not credited:
            return False, work["id"], ()
        if "zxx" in languages or "instrumental" in (rel.get("attribute-list") or []):
            return False, None, ()
        if (
            len(performances) == 1
            and (not listed or not language or language == "mul" or language in listed)
            and all(isinstance(c, str) for c in languages)
        ):
            # Only MusicBrainz's private qaa means Artificial (Other) here.
            named = lyric_languages.canonical(
                "art" if code == "qaa" else code for code in languages - {"mul"}
            )
            # MusicBrainz can return language=mul alongside the named languages.
            if languages == {"mul"}:
                default = ("mul",)
            elif "mul" not in languages or len(named) > 1:
                default = named
        if languages - {"und", "", None} or credited:
            positive = True
    return positive, None, default


def work_evidence(release: Release) -> WorkEvidence:
    """Keep only unambiguous release-track and recording IDs from the snapshot."""
    if not credits.relationships_answered(release):
        return WorkEvidence()
    tracks = [
        track
        for medium in release.get("medium-list") or []
        for track in mb_tracks.tracks_of(medium)
    ]
    counts = Counter(track.get("id") for track in tracks)
    expected = set()
    no_lyrics = set()
    languages = set()
    for track in tracks:
        track_id = track.get("id")
        recording = track.get("recording") or {}
        if not track_id or counts[track_id] != 1 or not recording.get("id"):
            continue
        words, work_id, codes = _words(recording)
        if codes:
            languages.add((track_id, recording["id"], codes))
        if words:
            expected.add((track_id, recording["id"]))
        elif work_id:
            no_lyrics.add((track_id, recording["id"], work_id))
    return WorkEvidence(frozenset(expected), frozenset(no_lyrics), frozenset(languages))


def for_album(album: Album) -> WorkEvidence:
    observation = album.contribution_observation
    if observation and album.sidecar and observation.mbid == album.sidecar.mb_release_id:
        return observation.lyrics
    return WorkEvidence()


def findings(album: Album) -> frozenset[Finding]:
    """A single qualifying file suffices. Check identity across all folders of this copy."""
    release_id = album.sidecar.mb_release_id if album.sidecar else None
    expected = dict(for_album(album).expected)
    counts = Counter(tags.release_track_id for _, _, tags in album.scanned_audio)
    found: set[Finding] = set()
    if cleanup(album):
        found.add(Finding.CLEANUP)
    for _, _, tags in album.scanned_audio:
        local = tags.lyrics
        if local & Local.TEXT:
            found.add(Finding.PRESENT)
        track_id = tags.release_track_id
        if (
            tags.unreadable
            or local & Local.UNREADABLE
            or not release_id
            or tags.album_id != release_id
            or not track_id
            or not track_id.strip()
            or counts[track_id] != 1
            or not tags.lyric_target
            or not (tags.artist or "").strip()
        ):
            continue
        if local & Local.TEXT and not local & Local.WORD_SYNCED:
            found.add(Finding.UPGRADE)
        if (
            not local
            and track_id in expected
            and (not tags.recording_id or tags.recording_id == expected[track_id])
        ):
            found.add(Finding.MISSING)
    return frozenset(found)

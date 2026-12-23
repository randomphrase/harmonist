"""Work evidence for the Library and album page, from the same release snapshot."""

from collections import Counter
from dataclasses import dataclass
from enum import StrEnum

from . import credits, mb_tracks
from .formats.lyrics import Local
from .models import Album, Release, Track


class Finding(StrEnum):
    PRESENT = "has-lyrics"
    MISSING = "likely-missing-lyrics"
    UPGRADE = "can-upgrade-lyrics"


@dataclass(frozen=True)
class WorkEvidence:
    # Release track and recording, plus the work ID for the album's source link.
    expected: frozenset[tuple[str, str]] = frozenset()
    no_lyrics: frozenset[tuple[str, str, str]] = frozenset()


def _words(recording: Track) -> tuple[bool, str | None]:
    """Do we expect words? Is there a single work explicitly marked No lyrics?

    An instrumental performance can be of a song with words, and one
    wordless work in a medley says nothing about the rest.
    """
    performances = [
        rel for rel in recording.get("work-relation-list") or [] if rel.get("type") == "performance"
    ]
    positive = False
    for rel in performances:
        work = rel.get("work") or {}
        if not work.get("id"):
            continue
        languages = set(work.get("languages") or [])
        if language := work.get("language"):
            languages.add(language)
        credited = any(
            credit.get("type") in {"lyricist", "librettist"}
            for credit in work.get("artist-relation-list") or []
        )
        if len(performances) == 1 and languages == {"zxx"} and not credited:
            return False, work["id"]
        if "zxx" in languages or "instrumental" in (rel.get("attribute-list") or []):
            return False, None
        if languages - {"und", "", None} or credited:
            positive = True
    return positive, None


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
    for track in tracks:
        track_id = track.get("id")
        recording = track.get("recording") or {}
        if not track_id or counts[track_id] != 1 or not recording.get("id"):
            continue
        words, work_id = _words(recording)
        if words:
            expected.add((track_id, recording["id"]))
        elif work_id:
            no_lyrics.add((track_id, recording["id"], work_id))
    return WorkEvidence(frozenset(expected), frozenset(no_lyrics))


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

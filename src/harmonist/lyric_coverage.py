"""Track-level evidence for the Library. No lookups or lyric text on this path."""

from collections import Counter
from enum import StrEnum

from . import credits, mb_tracks
from .formats.lyrics import Local
from .models import Album, Release, Track


class Finding(StrEnum):
    PRESENT = "has-lyrics"
    MISSING = "likely-missing-lyrics"
    UPGRADE = "can-upgrade-lyrics"


def _expects_words(recording: Track) -> bool:
    """Require positive evidence, and leave conflicting performances undecided."""
    positive = False
    for rel in recording.get("work-relation-list") or []:
        work = rel.get("work") or {}
        if rel.get("type") != "performance" or not work.get("id"):
            continue
        if "instrumental" in (rel.get("attribute-list") or []):
            return False
        languages = set(work.get("languages") or [])
        if language := work.get("language"):
            languages.add(language)
        if "zxx" in languages:
            return False
        if languages - {"und", "", None} or any(
            credit.get("type") in {"lyricist", "librettist"}
            for credit in work.get("artist-relation-list") or []
        ):
            positive = True
    return positive


def expected_tracks(release: Release) -> frozenset[tuple[str, str]]:
    """Keep only unambiguous release-track and recording IDs from the snapshot."""
    if not credits.relationships_answered(release):
        return frozenset()
    tracks = [
        track
        for medium in release.get("medium-list") or []
        for track in mb_tracks.tracks_of(medium)
    ]
    counts = Counter(track.get("id") for track in tracks)
    return frozenset(
        (track_id, recording["id"])
        for track in tracks
        if (track_id := track.get("id"))
        and counts[track_id] == 1
        and (recording := track.get("recording"))
        and recording.get("id")
        and _expects_words(recording)
    )


def findings(album: Album) -> frozenset[Finding]:
    """A single qualifying file suffices. Check identity across all folders of this copy."""
    release_id = album.sidecar.mb_release_id if album.sidecar else None
    observation = album.contribution_observation
    expected = (
        dict(observation.expected_lyrics) if observation and observation.mbid == release_id else {}
    )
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

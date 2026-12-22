"""FLAC tag reader + writer.

FLAC uses Vorbis comments (shared logic in `_vorbis`) plus a native
embedded-picture API for cover art.
"""

from __future__ import annotations

from pathlib import Path

from mutagen.flac import FLAC

from . import _vorbis
from .types import ScanFields, TrackTags

EXTENSIONS = (".flac",)


def _open(path: Path) -> FLAC | None:
    try:
        return FLAC(path)
    except Exception:
        return None


def _set_cover(audio: FLAC, cover: bytes) -> None:
    """Replace the first picture — the one Harmonist reads as the album's image
    — and put the file's other pictures back as they were (#489). FLAC has no
    way to replace one block in place, so the rest are re-added in order."""
    rest = list(audio.pictures[1:])
    audio.clear_pictures()
    audio.add_picture(_vorbis.make_picture(cover))
    for picture in rest:
        audio.add_picture(picture)


def describe(path: Path) -> str:
    return "FLAC"


_impl = _vorbis.VorbisTagger(_open, _set_cover)

read_album_id = _impl.read_album_id
read_album_title = _impl.read_album_title
read_artist = _impl.read_artist
read_track_title = _impl.read_track_title
read_comment = _impl.read_comment
read_duration_ms = _impl.read_duration_ms
write_tags = _impl.write_tags
write_owned = _impl.write_owned
read_owned = _impl.read_owned
has_superseded_tags = _impl.has_superseded_tags
write_lyrics = _impl.write_lyrics
write_cover = _impl.write_cover
remove_cover = _impl.remove_cover
read_cover = _impl.read_cover


def read_scan_fields(path: Path) -> ScanFields:
    return _impl.read_scan_fields(path, "FLAC", lossless=True)


def read_tags(path: Path) -> TrackTags:
    return _impl.read_tags(path, "FLAC", lossless=True)

"""Local lyric sources for an album, in the same order as its audio files."""

from __future__ import annotations

import hashlib
import os
import stat
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import NamedTuple

from . import album_files, formats
from .formats.lyrics import Source, parse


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

    @property
    def key(self) -> str:
        # Reordering files or editing tags between opening the chooser and
        # submitting it must never send another track's details.
        fields = (self.filename, self.title, self.artist, self.album, self.duration_ms)
        return hashlib.sha256(repr(fields).encode()).hexdigest()

    @property
    def searchable(self) -> bool:
        return bool(self.title and self.title.strip() and self.artist)

    @property
    def timing(self) -> str:
        found = {source.timing for source in self.sources}
        for timing in ("Word-synced", "Line-synced", "Plain text"):
            if timing in found:
                return timing
        return ""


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


def tracks(
    folder: Path, audio: Sequence[tuple[Path, formats.TrackTags]], *, include_empty: bool = False
) -> list[Track]:
    """Keep external lyrics independent of the audio tag cache. One directory
    listing per folder avoids two failed file opens per track on a NAS."""
    names = album_files.Naming(folder, [path for path, _ in audio])
    adjacent: dict[Path, list[Path]] = defaultdict(list)
    unavailable = set()
    for directory in {path.parent for path, _ in audio}:
        try:
            for entry in directory.iterdir():
                if entry.suffix.lower() in {".lrc", ".elrc"}:
                    adjacent[entry.with_suffix("")].append(entry)
        except OSError:
            unavailable.add(directory)

    rows = []
    for path, tags in audio:
        sources = list(tags.lyrics)
        errors = []
        if tags.unreadable:
            errors.append("Couldn’t read embedded tags")
        if path.parent in unavailable:
            errors.append("Couldn’t check for lyrics files")
        for file in sorted(adjacent.get(path.with_suffix(""), [])):
            try:
                source = parse(file.suffix, _read(file))
            except OSError, UnicodeError:
                errors.append(f"Couldn’t read {file.name}")
                continue
            if source:
                sources.append(source)
        if include_empty or sources or errors:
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
                )
            )
    return rows

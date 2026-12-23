"""Timed failures of the local decoder, independent of any recording match.

A timestamp discontinuity alone may be intentional. Only a rejected packet
of known, positive duration in a stream we could otherwise decode is useful
listening evidence. Never infer damage from an AcoustID or filesystem error.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, Field, TypeAdapter

from .models import Album


class Gap(BaseModel):
    start_ms: int = Field(ge=0)
    duration_ms: int = Field(gt=0)

    @property
    def stamp(self) -> str:
        minutes, rest = divmod(self.start_ms, 60000)
        return f"{minutes}:{rest // 1000:02}.{rest % 1000:03}"


SPANS = TypeAdapter(list[Gap])


def intervals(packets: Iterable[tuple[float, float]]) -> list[Gap]:
    """Combine adjacent frames before rounding to milliseconds."""
    merged: list[tuple[float, float]] = []
    for start, duration in packets:
        if start < 0 or duration <= 0:
            continue
        if merged:
            begin, length = merged[-1]
            if abs(start - (begin + length)) < 0.000001:
                merged[-1] = (begin, length + duration)
                continue
        merged.append((start, duration))
    return [
        Gap(start_ms=round(start * 1000), duration_ms=round(length * 1000))
        for start, length in merged
        if round(length * 1000) > 0
    ]


def _decode(path: Path) -> list[Gap]:
    import av

    # Only allow local input. A file with a misleading extension must not
    # cause the decoder to follow a playlist or open another resource.
    with (
        path.open("rb") as file,
        av.open(file, mode="r", options={"protocol_whitelist": ""}) as source,
    ):
        stream = source.streams.audio[0]
        rejected: list[tuple[float, float]] = []
        decoded = False
        for packet in source.demux(stream):
            try:
                if packet.decode():
                    decoded = True
            except av.error.InvalidDataError:
                if packet.pts is not None and packet.time_base and packet.duration:
                    rejected.append(
                        (
                            float(packet.pts * packet.time_base),
                            float(packet.duration * packet.time_base),
                        )
                    )
        return intervals(rejected) if decoded else []


async def inspect(path: Path) -> list[Gap]:
    """Isolate native decoding of suspect files and bound it even on a stalled NAS."""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "harmonist.audio_damage",
        str(path.absolute()),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(120):
            output, _ = await process.communicate()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode:
        raise OSError(f"Audio diagnosis exited with code {process.returncode}")
    return SPANS.validate_json(output)


@dataclass(frozen=True)
class Track:
    path: Path
    signature: str
    filename: str
    gaps: list[Gap]
    muted: bool


@dataclass(frozen=True)
class Finding:
    album: Album
    tracks: list[Track]

    @property
    def muted(self) -> bool:
        return all(t.muted for t in self.tracks)

    @property
    def evidence(self) -> str:
        # Only the file versions shown can be dismissed, even from an old tab.
        return hashlib.sha256(
            repr([(str(t.path), t.signature) for t in self.tracks]).encode()
        ).hexdigest()


type Observations = Mapping[Path, tuple[str, str, bool]]


def finding(album: Album, observations: Observations) -> Finding | None:
    if not observations:
        return None
    tracks = []
    for path, signature, _ in album.scanned_audio:
        row = observations.get(path)
        if row and row[0] == signature:
            name = os.path.relpath(path, os.path.commonpath(album.folders))
            spans = SPANS.validate_json(row[1])
            if spans:
                tracks.append(Track(path, signature, name, spans, row[2]))
    return Finding(album, tracks) if tracks else None


if __name__ == "__main__":
    sys.stdout.buffer.write(SPANS.dump_json(_decode(Path(sys.argv[1]))))

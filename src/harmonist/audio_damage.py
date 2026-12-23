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


def _stamp(ms: int) -> str:
    minutes, rest = divmod(ms, 60000)
    return f"{minutes}:{rest // 1000:02}.{rest % 1000:03}"


class Gap(BaseModel):
    start_ms: int = Field(ge=0)
    duration_ms: int = Field(gt=0)

    @property
    def stamp(self) -> str:
        return _stamp(self.start_ms)

    @property
    def end_stamp(self) -> str:
        return _stamp(self.start_ms + self.duration_ms)

    @property
    def duration_label(self) -> str:
        if self.duration_ms < 1000:
            return f"{self.duration_ms} ms"
        minutes, seconds = divmod((self.duration_ms + 500) // 1000, 60)
        prefix = "≈" if self.duration_ms % 1000 else ""
        if not minutes:
            return f"{prefix}{seconds} s"
        remainder = f" {seconds} s" if seconds else ""
        return f"{prefix}{minutes} min{remainder}"


SPANS = TypeAdapter(list[Gap])


class CompleteAudio(BaseModel):
    """Every ALAC sample decoded before a single rejected, untimed trailer."""

    duration: float = Field(gt=0, allow_inf_nan=False)


# An empty gap list is inconclusive. Only the decoder subprocess can certify
# complete audio, and that evidence is never stored as a damage finding.
type Diagnosis = list[Gap] | CompleteAudio
_DIAGNOSIS = TypeAdapter(Diagnosis)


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


def _decode(path: Path) -> Diagnosis:
    import av

    # Only allow local input. A file with a misleading extension must not
    # cause the decoder to follow a playlist or open another resource.
    with (
        path.open("rb") as file,
        av.open(file, mode="r", options={"protocol_whitelist": ""}) as source,
    ):
        stream = source.streams.audio[0]
        alac = stream.name == "alac"
        # ALAC has one frame per packet. Require exact sample accounting,
        # independent of whether a failure qualifies as a timed gap below.
        next_sample: int | None = None
        trailer = False
        if (
            alac
            and len(source.streams.audio) == 1
            and stream.start_time == 0
            and stream.duration
            and stream.duration > 0
            and stream.time_base
            and stream.time_base * stream.codec_context.sample_rate == 1
        ):
            next_sample = 0
        rejected: list[tuple[float, float]] = []
        decoded = False
        failed_until: int | None = None
        for packet in source.demux(stream):
            invalid = False
            try:
                frames = packet.decode()
            except av.error.InvalidDataError:
                invalid = True
                frames = []
            except av.error.PatchWelcomeError:
                # A misaligned ALAC packet can look like an unsupported feature.
                # Unsupported features alone are not evidence of corruption.
                frames = []
            else:
                # PyAV sends an empty packet to flush the decoder at EOF.
                if not packet.size and packet.pts is None and not frames:
                    continue

            if next_sample is not None:
                if (
                    trailer
                    or packet.is_corrupt
                    or packet.is_discard
                    or packet.pts != next_sample
                    or packet.time_base != stream.time_base
                ):
                    next_sample = None
                elif (
                    len(frames) == 1
                    and not frames[0].is_corrupt
                    and frames[0].pts == next_sample
                    and frames[0].time_base == stream.time_base
                    and 0 < frames[0].samples == packet.duration
                ):
                    next_sample += frames[0].samples
                elif (
                    invalid
                    and packet.size
                    and packet.duration == 0
                    and next_sample == stream.duration
                ):
                    trailer = True
                else:
                    next_sample = None

            if frames:
                decoded = True
                failed_until = None
                continue

            duration = packet.duration or 0
            if packet.pts is None or packet.pts < 0 or not packet.time_base or duration <= 0:
                failed_until = None
                continue
            # ALAC packets each carry one frame. An empty or unsupported packet
            # can continue a confirmed run, never start one. Other codecs can
            # legitimately buffer several packets before returning a frame.
            if not invalid and not (alac and packet.pts == failed_until):
                continue
            failed_until = packet.pts + duration
            start = float(packet.pts * packet.time_base)
            length = float(duration * packet.time_base)
            # A truncated packet at physical EOF also cuts off the rest of
            # the indexed audio. A duration mismatch alone proves nothing.
            if (
                alac
                and packet.is_corrupt
                and packet.pos is not None
                and packet.pos + packet.size == source.size
                and stream.duration
                and stream.time_base
            ):
                end = float(((stream.start_time or 0) + stream.duration) * stream.time_base)
                length = max(length, end - start)
            rejected.append((start, length))
        if trailer and next_sample is not None and stream.time_base:
            return CompleteAudio(duration=float(next_sample * stream.time_base))
        return intervals(rejected) if decoded else []


async def inspect(path: Path) -> Diagnosis:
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
    return _DIAGNOSIS.validate_json(output)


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
    sys.stdout.buffer.write(_DIAGNOSIS.dump_json(_decode(Path(sys.argv[1]))))

"""Shared fixture builders for the test suite.

A module rather than `conftest.py` so plain helper functions can be imported by
name — conftest is loaded by pytest, not importable as `conftest` from a test.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

# Provenance tags as real files carry them (#632), for `write_provenance_tags`.
# As dBpoweramp writes them on a secure rip.
ACCURATERIP_TAGS = {
    "AccurateRipResult": ("AccurateRip: Accurate (confidence 28)   [C9E5238D]",),
    "AccurateRipDiscID": ("009-0015505c-009bc4be-790e0b09-1",),
}
# XLD writes this on a TRANSCODE too, built from the files' own lengths.
TOC_TAGS = {"iTunes_CDDB_1": ("7C0C470A+235943+10+150+23565+42357+63165+86250+114193",)}
QOBUZ_TAGS = {"QBZ:TID": ("79173707",)}
AMAZON_TAGS = {"comment": ("Amazon.com Song ID: 207119654",)}
# Beatport's genre comment comes first; the purchase note is a second frame.
BEATPORT_TAGS = {"comment": ("Techno - Techno", "Purchased at Beatport.com")}


def finish_writes(app: Any) -> None:
    """Wait for the writes `app` accepted in the background, such as a
    confirmed review's (#1053), so a test can read what they did."""
    asyncio.run(app.state.scan_runner.jobs.wait_idle())


async def settle_startup(app: Any) -> None:
    """Wait for the initial scan, reconciliation, and any follow-up scans and jobs."""
    runner = app.state.scan_runner

    async def quiet() -> None:
        while True:
            task = runner._task
            if task is not None and not task.done():
                await asyncio.shield(task)
                continue
            await runner.jobs.wait_idle()
            # A job may have asked for another scan on its way out.
            task = runner._task
            if task is None or task.done():
                return

    await asyncio.wait_for(quiet(), 10)


async def start_file_write(
    jobs: Any, folders: Iterable[Path], fn: Callable[[], object]
) -> str | None:
    """Submit a fixture's blocking file step through native write ownership."""
    return await jobs.start_write_async(folders, lambda: jobs.write_io.run(fn))


def refresh_changed(runner: Any, paths: set[Path]) -> bool:
    """Exercise async watcher routing against a synchronously seeded snapshot.

    These fixtures intentionally have no full-scan task: their assertions count
    targeted file reads. Supply only its bounded worker for this operation.
    """
    from harmonist.async_workers import Workers

    async def run() -> bool:
        assert runner._io is None
        io = Workers(1, "test-scan-refresh")
        runner._io = io
        try:
            return bool(await runner._refresh_changed(paths))
        finally:
            await io.close()
            runner._io = None

    return asyncio.run(run())


def before_the_nfos_are_read_again(client: Any, monkeypatch: Any, write: Callable[[], Any]) -> None:
    """Do `write`, leaving `client`'s list of artist NFOs as it was before (#1389).

    What a page has when it's drawn once a file and its History are written, and
    before the list has been read again.
    """
    runner = client.app.state.scan_runner
    runner.refresh_now()
    before = runner.nfo_inventory()
    write()
    monkeypatch.setattr(runner, "is_engaged", lambda: True)
    monkeypatch.setattr(runner, "nfo_inventory", lambda: before)


def run_album_pass[T](fn: Callable[..., Coroutine[Any, Any, T]], *args: Any, **kwargs: Any) -> T:
    """Run a domain pass with bounded file workers and drain them before return."""
    from harmonist.async_workers import Workers

    async def run() -> T:
        io = Workers(2, "test-apply")
        write_io = Workers(2, "test-apply-write")
        try:
            return await fn(*args, io=io, write_io=write_io, **kwargs)
        finally:
            await write_io.close()
            await io.close()

    return asyncio.run(run())


def finished_message() -> str:
    """The status bar's actual completion message, after an explicit drain."""
    from harmonist import progress

    finished = progress.status()["finished"]
    assert finished is not None, "the accepted write did not publish an outcome"
    return f"{finished['label']} — {finished['message']}"


def keep_one(data: bytes, *, mime: str | None = None) -> str | None:
    """Keep one image in the artwork store, returning its digest if it was
    retained — the one-image case of `artwork_store.keep_all`, for tests that
    are about the store rather than about an operation overwriting images."""
    from harmonist import artwork_store

    key = artwork_store.digest(data)
    return key if key in artwork_store.keep_all([(data, mime)]) else None


def write_track_totals(
    album_dir: Path,
    *,
    track_total: int,
    disc_num: int = 1,
    disc_total: int = 1,
    pattern: str = "*.m4a",
) -> None:
    """Write the `trkn` / `disk` totals onto an album's files.

    This is how an album is made INCOMPLETE in a test since #195: the expected
    track count is read from the files' own tags, exactly as a real tagging (or
    Picard) leaves them, so a fixture that wants "MusicBrainz says 4 tracks and
    only 1 is here" says so in the tags rather than in a sidecar field.
    """
    from mutagen.mp4 import MP4

    for i, f in enumerate(sorted(album_dir.glob(pattern)), start=1):
        audio = MP4(f)
        audio["trkn"] = [(i, track_total)]
        audio["disk"] = [(disc_num, disc_total)]
        audio.save()


def write_picard_video(
    path: Path,
    *,
    album_id: str,
    release_track_id: str,
    disc: int,
    track: int,
    track_total: int,
    disc_total: int,
) -> Path:
    """An `.m4v` at `path`, tagged as Picard leaves a ripped video: its disc,
    its position and the MusicBrainz ids that place it on the release.

    Harmonist reads these and never writes them (#66), so a test can only get
    one onto disk this way.
    """
    import shutil

    from mutagen.mp4 import MP4

    shutil.copy(Path(__file__).parent / "fixtures" / "sine.m4a", path)
    video = MP4(path)
    video["trkn"] = [(track, track_total)]
    video["disk"] = [(disc, disc_total)]
    video["----:com.apple.iTunes:MusicBrainz Album Id"] = [album_id.encode()]
    video["----:com.apple.iTunes:MusicBrainz Release Track Id"] = [release_track_id.encode()]
    video.save()
    return path


def write_provenance_tags(album_dir: Path, ext: str, tags: Mapping[str, Sequence[str]]) -> None:
    """Add tags to every track the way each format's own tools store them:
    an MP4 freeform atom, an ID3 `TXXX` (or `COMM`, one frame per comment), a
    Vorbis comment. The key "comment" means the format's comment tag, and `{n}`
    in a value is the track's position, for a tag that varies per track."""
    from mutagen import File
    from mutagen.id3 import COMM, TXXX

    for n, path in enumerate(sorted(album_dir.glob(f"*{ext}")), 1):
        audio = File(path)
        for key, template in tags.items():
            values = [v.replace("{n}", str(n)) for v in template]
            if key == "comment" and ext == ".m4a":
                audio["©cmt"] = list(values)
            elif key == "comment" and ext == ".mp3":
                for lang, value in zip(("XXX", "eng"), values, strict=False):
                    audio.tags.add(COMM(encoding=3, lang=lang, desc="", text=[value]))
            elif key == "comment":
                audio["COMMENT"] = list(values)
            elif ext == ".m4a":
                audio[f"----:com.apple.iTunes:{key}"] = [v.encode() for v in values]
            elif ext == ".mp3":
                audio.tags.add(TXXX(encoding=3, desc=key, text=list(values)))
            else:
                audio[key] = list(values)
        audio.save()


def write_ripper_tags(
    album_dir: Path,
    *,
    album_id: str,
    recording_ids: Sequence[str] | None = None,
    pattern: str = "*.m4a",
) -> None:
    """Tag files the way a CD ripper that isn't Picard does (#538).

    XLD — and most rippers — write the album MBID and the *recording* MBID, and
    no `MusicBrainz Release Track Id` at all. That pairing of ids is what tells
    third-party tags apart from a file Harmonist deliberately left unassigned,
    which carries neither id.

    The default recording ids match `test_web._release_for_match`, so a fixture
    album and a fixture release line up without either naming the other.
    """
    from mutagen.mp4 import MP4

    from harmonist.formats.m4a import ATOM_MB_ALBUM_ID, ATOM_MB_TRACK_ID

    for i, f in enumerate(sorted(album_dir.glob(pattern)), start=1):
        audio = MP4(f)
        audio[ATOM_MB_ALBUM_ID] = [album_id.encode("utf-8")]
        recording = recording_ids[i - 1] if recording_ids is not None else f"rec-{i}"
        audio[ATOM_MB_TRACK_ID] = [recording.encode("utf-8")]
        audio.save()

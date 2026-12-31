"""Walk the music dir, build Album objects from sidecar + filesystem state.

Audio-file I/O goes through `harmonist.formats` so this module is
format-agnostic — adding MP3/FLAC/Ogg/Opus only requires registering a
new submodule in `formats/__init__.py`.
"""

from __future__ import annotations

import logging
import os
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from stat import S_ISREG
from typing import TYPE_CHECKING, NamedTuple

from . import (
    album_files,
    artist_nfo,
    artists,
    artwork_updates,
    barcodes,
    compare,
    contributions,
    disc_ids,
    formats,
    id_registry,
    lyrics,
    pregaps,
    provenance,
    url_recovery,
)
from .formats import quality
from .models import Album, AlbumState, IncludedPregap, InconsistentTrack, Sidecar, is_bandcamp_url
from .sidecar import InvalidSidecarError, UnsupportedSchemaVersionError
from .sidecar import read as read_sidecar

if TYPE_CHECKING:
    from .async_workers import Workers
    from .job_store import JobStore

log = logging.getLogger(__name__)


class FileStamp(NamedTuple):
    name: str
    mtime_ns: int
    size: int
    signature: str


# A cheap per-album fingerprint: (audio file identities, sidecar
# mtime_ns, each folder cover's name+mtime_ns). Changes whenever anything that
# affects an album's derived state could change, so it drives the re-scan cache
# below. The FIRST element (the audio tuples) is the "audio signature": it
# changes only when the tracks themselves change — used to skip the expensive
# tag reads when just the sidecar/cover moved (see resolve_album / the scan
# runner). The covers go by name as well as mtime because a rename keeps the
# mtime (#907), and the name is which file the album's cover is.
# Neighbouring lyrics change the Library findings without invalidating audio tags.
AlbumSignature = tuple[
    tuple[FileStamp, ...], int | None, tuple[tuple[str, int], ...], tuple[tuple[str, str], ...]
]
# Persistent {album_dir: (full_signature, Album, fields)} threaded across scans.
# Two-level: a FULL-signature hit returns the cached Album with zero I/O; when
# only the sidecar/cover changed (audio signature == cached audio signature) the
# cached `fields` (the mutagen tag reads) are REUSED and only the cheap sidecar +
# cover are re-read. So a sidecar-only change (a sync link, a reconcile) no longer
# forces a full tag re-read of the album.
# The third element is the whole `AlbumIO`, not just the tag fields: merging by
# identity (#197) rebuilds an album from its parts' combined reads, and that needs
# the cover and the video fields too.
CachedDir = tuple[AlbumSignature, Album, "AlbumIO"]
AlbumCache = dict[Path, CachedDir]


def scan(music_dir: Path, *, album_cache: AlbumCache | None = None) -> list[Album]:
    """Return one Album for every album directory under music_dir.

    An "album directory" is any directory that contains at least one audio
    file in a supported format — plus, per `album_files`, a sidecar'd parent
    whose audio lives in per-disc subdirectories (#16). State is derived from
    the sidecar (if present) plus a file-tag check for confirming "tagged"
    status.

    Pass a persistent ``album_cache`` dict to skip re-reading tags for
    albums whose on-disk fingerprint (file mtimes/sizes + sidecar + cover)
    is unchanged since the last scan — the big win on slow filesystems.
    Omit it (the default) for a full, uncached scan.
    """
    return merge_by_identity(scan_dirs(music_dir, album_cache=album_cache))


def scan_dirs(
    music_dir: Path,
    *,
    album_cache: AlbumCache | None = None,
    nfos: artist_nfo.Discovery | None = None,
) -> list[ScannedDir]:
    """The per-DIRECTORY half of `scan`: walk, resolve, prune — but stop before
    folding directories into albums.

    Exposed because a caller that wants to refresh ONE album later needs the
    per-directory entries this produced (`merge_by_identity` is not reversible —
    a merged Album no longer knows which of its parts came from where). The
    scan runner retains them for exactly that (#151); everyone else wants
    `scan`.
    """
    scanned: list[ScannedDir] = []
    walk = iter_album_dirs(music_dir) if nfos is None else iter_album_dirs(music_dir, nfos=nfos)
    for album_dir, audio, videos, signature in walk:
        entry = resolve_dir(album_dir, audio, videos, signature, album_cache)
        if entry is not None:
            scanned.append(entry)
    if album_cache is not None:
        prune_cache(album_cache, {e.album.path for e in scanned})
    return scanned


def iter_album_dirs(
    root: Path,
    *,
    nfos: artist_nfo.Discovery | None = None,
) -> Iterator[tuple[Path, list[Path], list[Path], AlbumSignature]]:
    """Yield (album_dir, audio_files, video_files, signature) for every album
    directory under `root`, ONE DIRECTORY AT A TIME.

    Video files are yielded separately because Harmonist reads them but never
    writes them (#193, #66): they count toward whether an album is complete, and
    must stay out of everything that tags.

    An album directory is simply one containing supported audio. Which
    directories belong to the SAME album is not decided here — that is
    `merge_by_identity`, afterwards, from the release ids in the tags (#197).
    Keeping the walk per-directory is what lets the cache stay per-directory too.

    Uses ``os.walk`` (not ``rglob`` + groupby) so a caller can interleave work
    between directories — the async scan runner yields to the event loop here.
    The signature is built from the same stat calls, so re-scans can skip
    unchanged albums (see ``resolve_album``).
    """
    if not root.exists():
        return
    for dirpath, _dirnames, filenames in os.walk(root, onerror=nfos.on_error if nfos else None):
        d = Path(dirpath)
        if nfos is not None:
            nfos.walked_dirs.add(d)
            relative = d.relative_to(root)
            nfos.picture_paths.update(
                relative / name for name in filenames if nfos.lookup.candidate(relative, name)
            )
            nfos.paths.extend(d / name for name in filenames if name.lower() == "artist.nfo")
            if any(name.lower() in {"album.nfo", ".harmonist.json"} for name in filenames):
                nfos.album_dirs.add(d.resolve())
        contents = read_dir(d, filenames)
        if contents is None:
            # A track whose stat failed can't establish credits. Keep the
            # directory among the album markers so it can't be silently
            # swept along by a rename of an ancestor (#1420).
            if nfos is not None and any(formats.is_supported(d / name) for name in filenames):
                nfos.album_dirs.add(d.resolve())
            continue  # not an album directory
        if nfos is not None:
            nfos.album_dirs.add(d.resolve())
        yield d, contents.files, contents.videos, contents.signature


def as_walked(root: Path, paths: Iterable[Path]) -> set[Path]:
    """The `paths` a file watcher reports, as `iter_album_dirs` would name them.

    The walk follows no link to a folder, but a watcher does. It reports a file
    in a linked folder under its own path, the link's, or both, and Linux's
    native watcher may give the link's alone (#1421). So a path through a link
    becomes the file's own, and one that leads out of the library is left out.
    A file that is itself a link keeps its name, which is how the walk lists it.

    Only the folders of `paths` are looked up, however large the library is."""
    resolved = root.resolve()
    folders: dict[Path, Path] = {}
    walked: set[Path] = set()
    for path in paths:
        folder = folders.get(path.parent)
        if folder is None:
            folder = folders[path.parent] = path.parent.resolve()
        if folder.is_relative_to(resolved):
            walked.add(root / folder.relative_to(resolved) / path.name)
        elif path == root or not path.is_relative_to(root):
            walked.add(path)  # Not through a link: the caller's to judge.
    return walked


class DirContents(NamedTuple):
    """One directory's audio, video and fingerprint, from `stat` alone."""

    files: list[Path]
    videos: list[Path]
    signature: AlbumSignature


def read_dir(album_dir: Path, names: Sequence[str] | None = None) -> DirContents | None:
    """`stat` one directory's files and return what an album is built from, or
    None when it holds no audio (so it is not an album directory).

    `names` is the directory listing when the caller already has one — `os.walk`
    hands `iter_album_dirs` a listing per directory, and re-reading it would
    double the walk's syscalls. Omit it to list the directory here, which is
    what refreshing a SINGLE album does (#151): one album's directories can be
    fingerprinted without walking the library root.

    An unreadable directory raises `OSError` rather than answering None — "no
    audio here" and "couldn't look" must not be the same answer, because a
    caller acting on the first would drop a whole album from the snapshot over a
    momentarily unavailable network mount.
    """
    entries = list(names) if names is not None else os.listdir(album_dir)
    audio: list[tuple[Path, FileStamp]] = []
    video: list[tuple[Path, FileStamp]] = []
    sidecar_mtime: int | None = None
    covers: list[tuple[str, int]] = []
    adjacent: list[tuple[str, str]] = []
    for name in entries:
        f = album_dir / name
        if f.suffix.lower() in lyrics.EXTENSIONS:
            # Never follow links. A failed stat still leaves a named source
            # for the bounded reader to report, instead of a false gap.
            try:
                version = album_files.signature(f.lstat())
            except OSError:
                version = "unavailable"
            adjacent.append((name, version))
            continue
        try:
            st = f.stat()
        except OSError:
            continue
        if not S_ISREG(st.st_mode):
            continue
        if formats.is_supported(f):
            audio.append(
                (f, FileStamp(name, st.st_mtime_ns, st.st_size, album_files.signature(st)))
            )
        elif formats.is_video(f):
            # Not audio, but tracks all the same — see `album_files.video_files`.
            video.append(
                (f, FileStamp(name, st.st_mtime_ns, st.st_size, album_files.signature(st)))
            )
        elif name == ".harmonist.json":
            sidecar_mtime = st.st_mtime_ns
        elif name in ("cover.jpg", "cover.png"):
            covers.append((name, st.st_mtime_ns))
    if not audio:
        return None
    audio.sort(key=lambda e: album_files.sort_key(Path(e[0].name)))
    video.sort(key=lambda e: album_files.sort_key(Path(e[0].name)))
    signature: AlbumSignature = (
        # Video files ride in the SAME tuple as the audio. They are read for
        # completeness (#193), so a video appearing or vanishing changes what
        # the album derives — and a signature blind to them would serve a
        # stale Album from the cache after a DVD rip landed.
        #
        # Bare names, because everything here is in `album_dir`: the walk is
        # per-directory again since #197, so nothing can collide. It briefly
        # keyed on the relative path, when one entry could span disc
        # subdirectories.
        tuple(stamp for _, stamp in [*audio, *video]),
        sidecar_mtime,
        tuple(sorted(covers)),
        tuple(sorted(adjacent)),
    )
    return DirContents([e[0] for e in audio], [e[0] for e in video], signature)


def _audio_bytes(signature: AlbumSignature, audio_files: list[Path]) -> int:
    """The audio files' combined size, from the sizes the walk has already
    stat'ed. The signature holds the video files too, so it's summed by name."""
    names = {f.name for f in audio_files}
    return sum(stamp.size for stamp in signature[0] if stamp.name in names)


def _written_at(signature: AlbumSignature) -> datetime | None:
    """When this album's files were last written, from the mtimes the walk has
    already stat'ed. None for an album with no files.

    Compared against `sidecar.tagged_at` to notice a re-tag done outside
    Harmonist (#220) — so it costs nothing beyond what the signature already
    holds.
    """
    entries = signature[0]
    if not entries:
        return None
    return datetime.fromtimestamp(max(e.mtime_ns for e in entries) / 1e9, tz=UTC)


# Directories already complained about, and the signature they held when we did.
# One entry per directory that has ever failed to BUILD, which is a set most
# libraries never add to at all — so it is deliberately not pruned with the album
# cache. It can't be: a directory that fails to build never reaches `seen`, so
# pruning against that set would drop every entry on the next scan and undo the
# whole point.
_warned: dict[Path, AlbumSignature] = {}


def _warn_once(album_dir: Path, signature: AlbumSignature, fmt: str, e: Exception) -> None:
    """Log a directory we couldn't build an album from — but only the first time
    it looks this way.

    A skipped album is invisible in the UI, so the warning is the only signal
    that it exists, and it has to be said. Saying it on *every* scan is a
    different matter: WARNING and above is mirrored into the user's Activity
    feed, and since #151 the library is scanned hourly whether or not anything
    happened — so one corrupt sidecar would post an identical entry to the feed
    every hour, forever.

    Keyed on the signature, so it speaks up again the moment the directory
    actually changes and is still broken: that is a new fact ("I tried to fix
    it and it's still wrong"), not a repeat of the old one.
    """
    if _warned.get(album_dir) == signature:
        log.debug(fmt, album_dir, e)
        return
    _warned[album_dir] = signature
    log.warning(fmt, album_dir, e)


class ScannedDir(NamedTuple):
    """One directory's worth of scan output, before identity grouping.

    The files and fields ride along with the Album because `merge_by_identity`
    has to REBUILD a merged album from the combined tags — state, the expected
    track count and the partial-tag count are all derived from the whole album's
    files, and re-reading them to merge would undo the caching this scan exists
    to preserve.
    """

    album: Album
    files: list[Path]
    io: AlbumIO


def resolve_dir(
    album_dir: Path,
    audio_files: list[Path],
    video_files: list[Path],
    signature: AlbumSignature,
    album_cache: AlbumCache | None,
) -> ScannedDir | None:
    """Return one directory's scan output: from the cache when its signature is
    unchanged, else freshly built (reading tags). Returns None — logging a
    warning — when it can't be built (bad sidecar, I/O error).

    One DIRECTORY, not one album: since #197 an album can span several, and
    which ones go together is decided afterwards by `merge_by_identity`. The
    walk and the cache stay per-directory precisely so that decision costs no
    extra I/O.
    """
    cached = album_cache.get(album_dir) if album_cache is not None else None
    entry = _read_dir(album_dir, audio_files, video_files, signature, cached)
    if entry is None or (cached is not None and entry.album is cached[1]):
        return entry
    try:
        # Only a retained scan supplies Library filters. One-off scans also
        # locate files on request paths that must await their own cache reads.
        album = contributions.warm(entry.album, include_lyrics=album_cache is not None)
    except Exception as e:
        # The same per-directory boundary as file preparation: one malformed
        # provider answer must not prevent the rest of the library being read.
        _warn_once(album_dir, signature, "error scanning %s: %s", e)
        return None
    return _remember_dir(entry, album, signature, cached, album_cache)


async def resolve_dir_async(
    album_dir: Path,
    audio_files: list[Path],
    video_files: list[Path],
    signature: AlbumSignature,
    album_cache: AlbumCache,
    *,
    io: Workers,
    store: JobStore,
    startup: bool = False,
) -> ScannedDir | None:
    """Share file preparation with sync scans, then await stored observations.

    Cache only the completed directory. Cancellation during SQL leaves a miss
    retryable, and a concurrent refresh can replace the cache while we await.
    """
    cached = album_cache.get(album_dir)
    entry = await io.run(
        partial(_read_dir, album_dir, audio_files, video_files, signature, cached, startup)
    )
    if entry is None or (cached is not None and entry.album is cached[1]):
        return entry
    try:
        album = await contributions.warm_async(entry.album, store)
    except Exception as e:
        # Preserve the synchronous resolver's per-directory failure boundary,
        # including off-loop diagnostics (which can write to Activity).
        await io.run(partial(_warn_once, album_dir, signature, "error scanning %s: %s", e))
        return None
    return _remember_dir(entry, album, signature, cached, album_cache)


def _remember_dir(
    entry: ScannedDir,
    album: Album,
    signature: AlbumSignature,
    cached: CachedDir | None,
    album_cache: AlbumCache | None,
) -> ScannedDir:
    if album_cache is not None and album_cache.get(album.path) is cached:
        album_cache[album.path] = (signature, album, entry.io)
    return ScannedDir(album, entry.files, entry.io)


def _read_dir(
    album_dir: Path,
    audio_files: list[Path],
    video_files: list[Path],
    signature: AlbumSignature,
    cached: CachedDir | None,
    startup: bool = False,
) -> ScannedDir | None:
    """The common file/cache resolver; neither async nor sync scans duplicate it."""
    if cached is not None and cached[0] == signature:
        # Nothing changed → cached Album, zero I/O.
        return ScannedDir(cached[1], audio_files, cached[2])
    # Audio unchanged (only the sidecar/cover moved)? Reuse the cached tag fields
    # so we skip the per-track mutagen reads — only the cheap sidecar + cover are
    # re-read below.
    reuse = cached[2].fields if (cached is not None and cached[0][0] == signature[0]) else None
    try:
        io = read_album_io(
            album_dir,
            audio_files,
            video_files,
            reuse,
            audio_bytes=_audio_bytes(signature, audio_files),
            startup=startup,
        )
        album = build_album(album_dir, audio_files, io, _written_at(signature))
        neighbours: dict[str, list[Path]] = defaultdict(list)
        for name, _ in signature[3]:
            neighbours[Path(name).stem].append(album_dir / name)
        album = replace(
            album,
            scanned_audio=tuple(
                (path, stamp.signature, lyrics.scan_adjacent(tags, neighbours.get(path.stem, ())))
                for path, stamp, tags in zip(
                    audio_files, signature[0][: len(audio_files)], io.fields, strict=True
                )
            ),
        )
    except (InvalidSidecarError, UnsupportedSchemaVersionError) as e:
        _warn_once(album_dir, signature, "skipping %s: %s", e)
        return None
    except Exception as e:
        _warn_once(album_dir, signature, "error scanning %s: %s", e)
        return None
    return ScannedDir(album, audio_files, io)


def _merged_audio_bytes(parts: list[artwork_updates.LocalArtwork | None]) -> int | None:
    """One album's size from its folders' sizes. Unknown if any part's is."""
    sizes = [p.audio_bytes if p is not None else None for p in parts]
    return None if any(s is None for s in sizes) else sum(s for s in sizes if s is not None)


def merge_by_identity(scanned: list[ScannedDir]) -> list[Album]:
    """Fold directories that hold parts of ONE MusicBrainz release into one album.

    An album is the files that name its release, wherever they sit (#197). The
    directory is where they happen to live; the `MusicBrainz Album Id` in the
    tags is what the album IS, and the scan has already read it for every file.

    Two real layouts this exists for, both from a dogfooded library and both
    refused by the directory-based rule it replaces:

    * `Hybrid/Wide Angle` (disc 1) + `Hybrid/Live Angle_ Sydney` (disc 2), with
      two OTHER Hybrid albums alongside them;
    * eleven folders of Autechre EPs that are one compilation, under an
      `Autechre/` directory holding unrelated albums too.

    In both cases the old rule refused because the parent had "leftovers" — which
    were simply other albums, which is what an artist directory contains.

    **No containment.** Files claiming release X are that album wherever they
    are, because a boundary would rule out `Hybrid/Wide Angle` +
    `Live Albums/Hybrid/Live Angle`, which is a perfectly reasonable way to
    organise a library, to prevent merges that are correct anyway.

    **Duplicates do not merge**, and that is what makes dropping the boundary
    safe: two copies of one release share release-track ids, so they are not
    disjoint — see `_holds_different_tracks`. A backup copy, a second rip, the
    same album in a FLAC tree and an ALAC tree all stay separate.

    Clearing a match shares the album's temporary ID across its parts. That
    identity keeps them together during review, with the same disjointness
    checks as confirmed releases. Unidentified directories stay separate.
    """
    by_release: dict[tuple[str | None, str | None], list[ScannedDir]] = {}
    singles: list[Album] = []
    for entry in scanned:
        sc = entry.album.sidecar
        mbid = sc.mb_release_id if sc else None
        uid = sc.temp_uid if sc and not mbid else None
        if mbid is None and uid is None:
            singles.append(entry.album)  # no identity to group on
        else:
            by_release.setdefault((mbid, uid), []).append(entry)

    merged: list[Album] = []
    for (mbid, uid), parts in by_release.items():
        copies = [
            group[0].album if len(group) == 1 else _combine(mbid, group)
            for group in _disjoint_groups(parts)
        ]
        # A release on disk more than once: each copy needs an address of its
        # own, or both tiles open the same album and an action taken from either
        # reaches whichever copy was scanned first (#424). The release id stays
        # on the sidecar, where a lookup or a re-tag reads it — it is what these
        # albums ARE, and it is exactly what cannot address one of them.
        if len(copies) > 1:
            identity = mbid or uid
            assert identity is not None
            copies = [replace(a, id=_copy_id(identity, a.path)) for a in copies]
        merged.extend(copies)
    return singles + merged


def moved_id(album: Album, path: Path) -> str:
    """The ID the next walk will see after moving the containing folder."""
    if "~" in album.id:
        return _copy_id(album.id.partition("~")[0], path)
    return _album_id(path, album.sidecar)


def _copy_id(mbid: str, album_dir: Path) -> str:
    """One copy's id: the release, qualified by where this copy lives.

    Derived rather than allocated, so it is the same on every scan and does not
    depend on the order the copies were found in — a number handed out in scan
    order would move between copies as folders come and go, and take their links
    and their history with it.

    The release stays visible in the id because that is what the album is, and
    because a link written before the second copy appeared holds the bare id:
    `_find_album` can still say which release was meant, and offer the copies.
    """
    return f"{mbid}~{id_registry.get_or_mint(album_dir)[:8]}"


def _disjoint_groups(parts: list[ScannedDir]) -> list[list[ScannedDir]]:
    """Partition parts naming one release into groups that can merge.

    Greedy and order-independent in the case that matters: a part joins the
    first group none of whose members it overlaps. Two copies of a release
    therefore end up in different groups, and three folders that are its three
    discs end up in one.
    """
    groups: list[list[ScannedDir]] = []
    for part in sorted(parts, key=lambda p: p.album.path):
        for group in groups:
            if all(_holds_different_tracks(part, other) for other in group):
                group.append(part)
                break
        else:
            groups.append([part])
    return groups


def _holds_different_tracks(a: ScannedDir, b: ScannedDir) -> bool:
    """True when two directories hold different tracks of the same release.

    Release-track ids when the files carry them: every track of a release has
    its own, so different discs have DISJOINT sets and two copies of one disc
    have identical ones. This reads the thing in question rather than a proxy
    for it — it establishes not that the parts *claim* to be different but that
    they *are*.

    Falls back to distinct disc numbers when neither side carries track ids (a
    pre-2011 rip). A MIXTURE is refused: with ids on one side and not the other
    there is nothing to compare, and answering with the weaker evidence a
    question the better evidence could settle is how a duplicate gets merged.
    """
    ids_a, ids_b = _release_track_ids(a), _release_track_ids(b)
    if ids_a and ids_b:
        return not (ids_a & ids_b)
    if ids_a or ids_b:
        return False
    discs_a, discs_b = _disc_numbers(a), _disc_numbers(b)
    if not discs_a or not discs_b:
        return False  # no evidence either way, so no merge
    return not (discs_a & discs_b)


def _release_track_ids(entry: ScannedDir) -> frozenset[str]:
    """Every file's release-track id, or empty if ANY file lacks one.

    All-or-nothing: a partial set makes disjointness meaningless, since two
    copies of a disc with half their files untagged would compare as disjoint
    on the tagged half.
    """
    ids = {f.release_track_id for f in entry.io.fields}
    if not ids or None in ids:
        return frozenset()
    return frozenset(i for i in ids if i is not None)


def _disc_numbers(entry: ScannedDir) -> frozenset[int]:
    """The disc numbers this directory's files carry, or empty if any lacks one."""
    discs = {f.disc_num for f in entry.io.fields}
    if not discs or None in discs:
        return frozenset()
    return frozenset(d for d in discs if d is not None)


def _combine(mbid: str | None, group: list[ScannedDir]) -> Album:
    """Rebuild one album from the directories that hold its parts.

    Rebuilt rather than patched: state, the expected track count and the
    partial-tag count are all derived from the WHOLE album's tags, and a merged
    album whose state was copied from one of its parts would report that part's
    answer — a two-disc release assembled from two "incomplete" halves has to
    come out complete.

    The primary directory (the one that becomes `Album.path`) is whichever holds
    the most tracks, ties broken by path so the choice is stable across scans.
    Something has to answer "where is this album" in one line; `paths` carries
    the truth and the album page lists all of them (#198).
    """
    ordered = sorted(group, key=lambda e: (-len(e.files), e.album.path))
    primary = ordered[0]
    files = sorted(
        (f for e in group for f in e.files),
        key=lambda f: (str(f.parent), album_files.sort_key(Path(f.name))),
    )
    io = AlbumIO(
        sidecar=_merge_sidecars([e.album.sidecar for e in group], mbid),
        fields=[f for e in ordered for f in e.io.fields],
        cover_path=next((e.io.cover_path for e in ordered if e.io.cover_path), None),
        video_fields=tuple(f for e in ordered for f in e.io.video_fields),
        artwork_local=artwork_updates.LocalArtwork(
            tuple(
                pair for e in ordered if e.io.artwork_local for pair in e.io.artwork_local.tracks
            ),
            next(
                (
                    e.io.artwork_local.cover
                    for e in ordered
                    if e.io.artwork_local and e.io.cover_path
                ),
                None,
            ),
            any(e.io.artwork_local.unreadable for e in ordered if e.io.artwork_local),
            all(e.io.artwork_local is not None and e.io.artwork_local.lossless for e in ordered),
            _merged_audio_bytes([e.io.artwork_local for e in ordered]),
            pending=any(e.io.artwork_local.pending for e in ordered if e.io.artwork_local),
        ),
    )
    written = [e.album.files_written_at for e in group if e.album.files_written_at]
    album = build_album(primary.album.path, files, io, max(written) if written else None)
    conflict = (
        len(
            {
                e.album.sidecar.origin_override
                for e in group
                if e.album.sidecar is not None and e.album.sidecar.origin_override is not None
            }
        )
        > 1
    )
    observations = [
        e.album.contribution_observation
        for e in group
        if e.album.contribution_observation is not None
    ]
    observation = max(
        observations,
        key=lambda o: o.checked_at or datetime.min.replace(tzinfo=UTC),
        default=None,
    )
    return replace(
        album,
        origin_override_conflict=conflict,
        contribution_observation=observation,
        scanned_audio=tuple(track for entry in ordered for track in entry.album.scanned_audio),
    )


def _merge_sidecars(sidecars: list[Sidecar | None], mbid: str | None) -> Sidecar:
    """One sidecar describing the whole album, from its parts'.

    Every part keeps its own file on disk — none is a shard, none is primary, and
    a folder moved out of the group is still a complete album on its own (#197).
    This is only the album's VIEW of them.

    The rules follow from each field being a fact about the album rather than
    about a folder: it has existed since the first of its parts did, it was last
    tagged when the last of them was, and a decision recorded on any part (a
    surrender, an accepted incompleteness) was made about the album.

    **Every field is named, and that is enforced** (#263). A merge needs a rule
    per field — first / earliest / latest / any — so unlike the rest of the
    codebase this cannot be a `replace()` off some arbitrary part. The price is
    that a field added to the model and forgotten here would be reset to its
    default on every multi-folder album, silently, which is exactly what happened
    to `video_media` and the two surrender flags. `test_sidecar_carries` holds
    this call total so the next field cannot repeat it.
    """
    present = [s for s in sidecars if s is not None]
    choices = {s.origin_override for s in present if s.origin_override is not None}
    return Sidecar(
        # A choice is about the whole album; conflicting choices settle nothing.
        origin_override=(
            next(iter(choices))
            if len(choices) == 1
            else provenance.Origin.UNKNOWN
            if choices
            else None
        ),
        store_url=next((s.store_url for s in present if s.store_url), None),
        bandcamp=next((s.bandcamp for s in present if s.bandcamp), None),
        downloaded_at=min((s.downloaded_at for s in present if s.downloaded_at), default=None),
        # Do not turn one downloaded part into provenance for an adopted part.
        bandcamp_downloaded=bool(sidecars)
        and all(s is not None and s.bandcamp_downloaded for s in sidecars),
        added_at=min((s.added_at for s in present if s.added_at), default=None),
        mb_release_id=mbid,
        # Clearing a multi-folder match gives every part the same temporary
        # album identity. Keep that identity until a release is confirmed.
        temp_uid=None if mbid else present[0].temp_uid,
        # A suggestion recorded against any part is a suggestion about the album,
        # by the same reasoning as the surrenders below. It cannot change the
        # merged album's state when it still has a confirmed release.
        mb_match_candidate=next(
            (s.mb_match_candidate for s in present if s.mb_match_candidate), None
        ),
        tagged_at=max((s.tagged_at for s in present if s.tagged_at), default=None),
        notes=next((s.notes for s in present if s.notes), None),
        purchase_unavailable=any(s.purchase_unavailable for s in present),
        tracks_unavailable=any(s.tracks_unavailable for s in present),
        included_pregaps=tuple(
            dict.fromkeys(p for s in present for p in s.included_pregaps if p.release == mbid)
        ),
        # "Not asked" is None and "asked, none are video" is `()`, so the first
        # part that ASKED wins — `any`/`or` would collapse those two into each
        # other and re-ask MusicBrainz forever on a release with no video (#206).
        video_media=next((s.video_media for s in present if s.video_media is not None), None),
        # Acceptance of THIS release by any part, like the surrenders: the parts
        # are one album. A part that accepted some other release says nothing.
        accepted_release_id=next(
            (s.accepted_release_id for s in present if s.accepted_release_id == mbid), None
        ),
        # Controls write all parts. Conflicting or partial decisions cannot
        # silence the whole album: no union of independently dismissed evidence.
        mismatch_dismissal=present[0].mismatch_dismissal
        if present[0].mismatch_dismissal
        and present[0].mismatch_dismissal.release == mbid
        and all(
            s is not None and s.mismatch_dismissal == present[0].mismatch_dismissal
            for s in sidecars
        )
        else None,
        # Every part's stand-ins for THIS release, once each (#663): a cover
        # borrowed onto one disc's folder is the album's.
        borrowed_artwork=tuple(
            dict.fromkeys(b for s in present for b in s.borrowed_artwork if b.release == mbid)
        ),
        # A watch on any part is about the album. Its controls write all parts.
        artwork_watch=next(
            (
                s.artwork_watch
                for s in present
                if s.artwork_watch and s.artwork_watch.release == mbid
            ),
            None,
        ),
        artwork_rejected=tuple(dict.fromkeys(i for s in present for i in s.artwork_rejected)),
        kept_lyric_copies={
            track: digest
            for s in present
            if s.mb_release_id == mbid
            for track, digest in s.kept_lyric_copies.items()
        },
        lrclib={
            track: d for s in present if s.mb_release_id == mbid for track, d in s.lrclib.items()
        },
    )


def prune_cache(album_cache: AlbumCache, seen: set[Path]) -> None:
    """Drop cache entries for album dirs not present in `seen` (removed dirs).

    `pop`, not `del`: the cache is shared with whatever the scan runner is doing
    on another thread, and a per-album refresh dropping the same vanished
    directory in the gap between listing and deleting would otherwise abort the
    whole scan with a KeyError.
    """
    for stale in album_cache.keys() - seen:
        album_cache.pop(stale, None)


class AlbumIO(NamedTuple):
    """Everything for one album that requires blocking filesystem I/O —
    sidecar JSON, each track's tags, and the cover lookup. Produced by
    `read_album_io` and consumed by `build_album` — both safe in a worker
    thread, neither touching shared mutable state."""

    sidecar: Sidecar | None
    fields: list[formats.ScanFields]
    cover_path: Path | None
    # Read from the album's video files, which Harmonist never tags. Kept apart
    # from `fields` so nothing that writes can reach them, and consulted only by
    # the completeness derivation (#193).
    # A tuple, not a list: `AlbumIO` is a NamedTuple, so a mutable default
    # would be shared by every instance that omits it.
    video_fields: tuple[formats.ScanFields, ...] = ()
    artwork_local: artwork_updates.LocalArtwork | None = None


def read_album_io(
    album_dir: Path,
    audio_files: list[Path],
    video_files: list[Path] | None = None,
    reuse_fields: list[formats.ScanFields] | None = None,
    *,
    audio_bytes: int | None,
    startup: bool = False,
) -> AlbumIO:
    """Do an album's blocking reads in one place: the sidecar, each track's tags
    (one open per file), and the cover lookup. Touches no shared state, so the
    async scan runner can hand this to a worker thread.

    `reuse_fields`: when the audio files are unchanged since the last scan, the
    caller passes the previously-read tag fields so we SKIP the per-track mutagen
    reads (the expensive part) and only re-read the cheap sidecar + cover.

    `audio_bytes`: the audio files' combined size, which the walk already has.
    """
    read = formats.read_startup_fields if startup else formats.read_scan_fields
    fields = reuse_fields if reuse_fields is not None else [read(f) for f in audio_files]
    cover_path = _find_cover(album_dir)
    return AlbumIO(
        sidecar=read_sidecar(album_dir),
        fields=fields,
        cover_path=cover_path,
        artwork_local=artwork_updates.read_local(audio_files, fields, cover_path, audio_bytes),
        video_fields=tuple(formats.read_video_scan_fields(f) for f in (video_files or [])),
    )


def _display_artist(fields: list[formats.ScanFields]) -> str:
    """The album-level artist to show. Prefer the album-artist tag (aART / TPE2 /
    ALBUMARTIST — authoritative, and "Various Artists" on a Picard-tagged
    compilation). When it's absent, fall back to "Various Artists" if the tracks
    disagree on artist (an untagged compilation), else the single track artist."""
    if not fields:
        return ""
    album_artist = (fields[0].album_artist or "").strip()
    if album_artist:
        return album_artist
    distinct = {(f.artist or "").strip() for f in fields if (f.artist or "").strip()}
    if len(distinct) > 1:
        return "Various Artists"
    return (fields[0].artist or "").strip()


def _bandcamp_comment_urls(fields: list[formats.ScanFields]) -> tuple[str, ...]:
    """Every distinct Bandcamp URL in the files' first comments — the one a
    Bandcamp download writes."""
    firsts = (f.provenance.comments[0] for f in fields if f.provenance.comments)
    return tuple(sorted({url for c in firsts if (url := url_recovery.extract_bandcamp_url(c))}))


def build_album(
    album_dir: Path,
    audio_files: list[Path],
    io: AlbumIO,
    files_written_at: datetime | None = None,
) -> Album:
    """Assemble the Album from pre-read I/O — CPU only, no file I/O.

    Thread-agnostic: it touches no shared mutable state (an album's id is a hash
    of its path since #114), so the background scan can build on its worker
    thread alongside the reads, rather than hopping back to the event loop."""
    sidecar = io.sidecar
    fields = io.fields
    title = (fields[0].album_title if fields else None) or album_dir.name
    artist = _display_artist(fields)
    barcode_evidence = barcodes.evidence(fields)
    source_evidence = barcodes.evidence(fields, source_only=True)

    # Inconsistency trumps sidecar-driven state — see docs/design/model.md.
    # The sidecar is kept on disk; once the user fixes the on-disk tags
    # via Picard, the next scan re-derives state from the sidecar.
    inconsistent_tracks = _check_consistency(audio_files, fields)
    included = (
        pregaps.effective(fields, sidecar.included_pregaps, sidecar.mb_release_id)
        if sidecar
        else ()
    )
    expected = expected_tracks(
        fields, io.video_fields, sidecar.video_media if sidecar else None, included
    )
    state = (
        AlbumState.INCONSISTENT
        if inconsistent_tracks
        else _derive_state(sidecar, fields, album_dir, io.video_fields)
    )

    identities = {(f.album_id, f.release_group_id) for f in fields if not f.unreadable}
    tagged_group = next(iter(identities)) if len(identities) == 1 else (None, None)
    return Album(
        id=_album_id(album_dir, sidecar),
        path=album_dir,
        title=title,
        artist=artist,
        artist_credits=artists.album_credits(fields),
        track_count=len(audio_files),
        state=state,
        sidecar=sidecar,
        bandcamp_comment_urls=_bandcamp_comment_urls(fields),
        download_stores=frozenset().union(*(provenance.stores(f.provenance) for f in fields)),
        ripped=any(f.provenance.accuraterip for f in fields),
        file_provenance=tuple(zip(audio_files, (f.provenance for f in fields), strict=True)),
        cover_path=io.cover_path,
        inconsistent_tracks=inconsistent_tracks,
        partial_tag_count=_partial_tag_count(sidecar, fields),
        unassigned_track_count=sum(
            1
            for f in fields
            if sidecar
            and sidecar.mb_release_id
            and f.album_id == sidecar.mb_release_id
            and not f.unreadable
            and compare.is_unassigned(f.release_track_id, f.recording_id)
        ),
        audio_format=_audio_format(fields),
        audio_codecs=frozenset(f.codec for f in fields if f.codec is not None),
        audio_quality=_audio_quality(audio_files, fields),
        format_consensus=_format_consensus(audio_files, fields),
        # A cover exists if there's a folder cover.* OR the first track has
        # embedded art (album art is on every track; first is representative).
        has_cover=io.cover_path is not None or (bool(fields) and fields[0].has_cover),
        artwork_local=io.artwork_local,
        # Keep the tag evidence used by reconciliation in the snapshot, so the
        # Inbox can consider an existing release ID without reopening audio.
        has_tag_mbid=any(sf.album_id for sf in fields),
        tagged_release_group=(tagged_group[0], tagged_group[1])
        if tagged_group[0] and tagged_group[1]
        else None,
        barcode=barcode_evidence.barcode if barcode_evidence else None,
        source_upc=source_evidence.barcode if source_evidence else None,
        disc_id=disc_ids.evidence(fields),
        expected_track_count=expected.total,
        included_pregap_count=len(included),
        absent_media=expected.absent_media,
        disc_total=_consistent(f.disc_total for f in fields if not f.unreadable),
        paths=tuple(sorted({f.parent for f in audio_files})) or (album_dir,),
        files_written_at=files_written_at,
    )


def _consistent(values: Iterable[int | None]) -> int | None:
    """The single value every file agrees on, or None when they disagree or any
    lacks it. Files that disagree about the album's own shape are not evidence
    of anything, so they get no answer rather than a majority one."""
    seen = set(values)
    return next(iter(seen)) if len(seen) == 1 and None not in seen else None


class ExpectedTracks(NamedTuple):
    """What the files themselves say the release holds, and whether it's all here.

    `total` is the release's track count, or None when it cannot be known from
    the files present — which happens when an entire medium is absent, so
    nothing on disk can say how long it was. (`total` rather than `count`
    because `count` is already a tuple method.)

    `complete` is the answer that actually drives state, and it is deliberately
    separate: an album missing a whole disc is knowably INCOMPLETE even though
    its exact total is unknowable. Reporting an unknown total as "no
    information" would derive COMPLETE for what is visibly half a box set.
    """

    total: int | None
    complete: bool
    # Medium positions with no files of any kind on disk. Knowable from the tags
    # alone (`disc_total` says how many there are, the discs present say which),
    # and the input to #206: whether an absent medium MATTERS depends on whether
    # it was video, which only MusicBrainz can say.
    absent_media: frozenset[int] = frozenset()


# What an album says when its files carry no counts at all. Complete, because
# "we have no idea" must not read as "tracks are missing" — that is the
# pre-#195 behaviour for an untagged album and it stays.
UNKNOWN_EXPECTED = ExpectedTracks(total=None, complete=True)


def expected_tracks(
    fields: list[formats.ScanFields],
    video_fields: Sequence[formats.ScanFields] = (),
    video_media: tuple[int, ...] | None = None,
    included_pregaps: Sequence[IncludedPregap] = (),
) -> ExpectedTracks:
    """How many tracks the release has, read from the files' own tags (#195).

    MusicBrainz told us this at tagging time and the tagger wrote it into every
    file — `trkn`'s total per medium, `disk`'s total for the release (Picard
    writes the same). So the number is already on disk, from the same source and
    the same moment as the sidecar field this replaces, and reading it costs
    nothing where re-fetching it costs one rate-limited request per album.

    Three shapes:

    * **Single medium** — every file agrees on `track_total`; that is the total.
    * **Every medium present** — sum each disc's own `track_total`. A 2-disc
      release of 11 + 10 gives 21 without asking anyone.
    * **A medium entirely absent** — `disc_total` says there are 2 discs and
      only disc 1 has files. The total is unknowable (nothing on disk describes
      disc 2), but the album is certainly incomplete.

    Files carrying no totals give `UNKNOWN_EXPECTED`, so an album Harmonist has
    never tagged is not accused of missing tracks.

    `video_fields` are counted as present tracks (#193). Harmonist cannot tag a
    video file, but the user HAS it, and a release whose second medium is a DVD
    otherwise reads as missing every track on it — *Barking* is nine CD tracks
    and nine DVD ones, all on disk, reported as "missing 9 of 18". They are
    tracks for the purpose of "do you have this album", and for no other purpose.
    """
    # Unassigned files keep their original totals, which may disagree with MB.
    # Once there are known assignments in a confirmed album, only those files
    # account for published track positions; extras cannot fill a missing slot.
    album_ids = {f.album_id for f in fields}
    if len(album_ids) == 1 and None not in album_ids and any(f.release_track_id for f in fields):
        fields = [f for f in fields if f.release_track_id or f.unreadable]
    present = [f for f in [*fields, *video_fields] if not f.unreadable]
    if not present:
        return UNKNOWN_EXPECTED
    # Per disc, the track_total its files agree on. A disc whose files disagree
    # contributes None — a mid-retag album, and not something to average.
    by_disc: dict[int, set[int | None]] = {}
    for f in present:
        by_disc.setdefault(f.disc_num or 1, set()).add(f.track_total)
    totals = {disc: next(iter(v)) if len(v) == 1 else None for disc, v in by_disc.items()}
    if all(t is None for t in totals.values()):
        return UNKNOWN_EXPECTED

    disc_totals = {f.disc_total for f in present if f.disc_total is not None}
    expected_media = next(iter(disc_totals)) if len(disc_totals) == 1 else len(totals)
    absent = frozenset(range(1, expected_media + 1)) - set(totals)
    if absent:
        # A whole medium has no files of any kind. Whether that matters depends
        # on what was ON it, and nothing on disk can say — the files that would
        # have carried its length are precisely the missing ones (#206).
        if video_media is not None and absent <= set(video_media):
            # Every absent medium was video-only. Harmonist cannot tag video
            # (#66), so a CD the user ripped in full is not "missing 44 tracks"
            # because they declined the bonus DVD. The album is complete on the
            # media it has, and its page lists the ones it hasn't.
            pass
        else:
            # An absent medium that is not known to be video — or not asked
            # about yet. The total is unknowable either way: the absent disc's
            # length was only ever recorded in the files that are missing.
            return ExpectedTracks(total=None, complete=False, absent_media=absent)
    if any(t is None for t in totals.values()):
        return UNKNOWN_EXPECTED  # a disc we can't size — don't guess the album's total

    total = sum(t for t in totals.values() if t is not None)
    return ExpectedTracks(
        total=total, complete=len(present) + len(included_pregaps) >= total, absent_media=absent
    )


#: What `Album.audio_format` reads when the album's files don't agree on a codec.
#: Both a display label and a sentinel — the Library's mixed-format filter (#316)
#: asks the question by comparing against it, so it is named here rather than
#: spelled out at the comparison, where a wording change would silently empty the
#: filter instead of failing.
MIXED_FORMAT = "Mixed"


def _audio_format(fields: list[formats.ScanFields]) -> str | None:
    """Distinct codec label across the album's files. A single value when
    consistent (the norm), `MIXED_FORMAT` when files differ."""
    labels = {sf.codec for sf in fields}
    labels.discard(None)
    if not labels:
        return None
    if len(labels) == 1:
        return next(iter(labels))
    return MIXED_FORMAT


def _audio_quality(audio_files: list[Path], fields: list[formats.ScanFields]) -> str | None:
    """What the album's audio actually IS, beside the codec label (#130).

    "ALAC" doesn't say whether a download is the quality that was paid for, or
    whether two copies of an album are the same files; "44.1 kHz · 16 bit"
    does.

    What MOST tracks say, and only that. An album that is half 16-bit and half
    24-bit is worth knowing about, but the count of the odd ones used to be
    appended here — "44.1 kHz · 16 bit · 2 tracks differ" — which named a
    disagreement the row could not then explain. That half is `format_consensus`
    now (#541), and the page renders it as a pill that names the files.

    The codec is deliberately NOT part of the value compared here. A folder
    holding one ALAC and one FLAC track, both 44.1/16, is a mixed *codec* — the
    label beside this already says so — but its audio is uniform, and reporting
    two disagreements for one fact would overstate it.
    """
    # No file reports anything — every one unreadable, or a format whose
    # container records none of this — leaves `value` None, and the row is
    # dropped rather than rendered empty.
    return _quality_consensus(audio_files, fields, with_codec=False).value


def _format_consensus(
    audio_files: list[Path], fields: list[formats.ScanFields]
) -> compare.Consensus:
    """Which files are not like the others, and what they are instead (#541).

    `audio_format` and `audio_quality` beside this each answer for the ALBUM and
    so cannot name a file: the first collapses to `MIXED_FORMAT` the moment two
    codecs meet, the second reports a majority. The album page needs the file,
    because "Mixed" prompts exactly one question and then declines to answer it.

    ONE value per file, codec and quality together, rather than a consensus
    each. A lone MP3 among the ALACs is almost always a different bitrate as
    well as a different codec, and two pills each reporting "1 track differs"
    about the same file say less than one pill naming it.

    A file whose codec is unknown contributes the quality alone, and one that
    reports neither contributes nothing — `consensus` counts it in `total` and
    lists it as an outlier carrying no value, which is the honest reading: the
    file is there and we cannot say what it is.
    """
    return _quality_consensus(audio_files, fields, with_codec=True)


def _quality_consensus(
    audio_files: list[Path], fields: list[formats.ScanFields], *, with_codec: bool
) -> compare.Consensus:
    """The consensus behind both `_audio_quality` and `_format_consensus`.

    Files are compared on `AudioQuality.key`, which leaves out a VBR bitrate
    that differs on every track (#582). What gets SHOWN is the label: the
    majority's with its bitrate averaged, and each outlier's own in full, since
    a file named as different should say exactly what it is.
    """

    def label(sf: formats.ScanFields, text: str | None) -> str | None:
        parts = [part for part in (sf.codec if with_codec else None, text) if part]
        return " · ".join(parts) if parts else None

    pairs = list(zip(audio_files, fields, strict=True))
    keys = [(p.name, label(sf, sf.quality.key)) for p, sf in pairs]
    c = compare.consensus(keys)
    if c.value is None:
        return c
    agreeing = [sf for (_, key), sf in zip(keys, fields, strict=True) if key == c.value]
    return replace(
        c,
        value=label(agreeing[0], quality.average([sf.quality for sf in agreeing]).label),
        outliers=tuple(
            (p.name, label(sf, sf.quality.label))
            for (p, sf), (_, key) in zip(pairs, keys, strict=True)
            if key != c.value
        ),
    )


def _partial_tag_count(
    sidecar: Sidecar | None,
    fields: list[formats.ScanFields],
) -> tuple[int, int] | None:
    """Return `(tagged, total)` when only some files carry the matching
    MB Album Id atom (0 < tagged < total). None when fully tagged, none
    tagged, or when there's no MBID to compare against. Quality indicator
    only — does not affect state.
    """
    if not sidecar or not sidecar.mb_release_id or not fields:
        return None
    tagged = _count_files_tagged_with(fields, sidecar.mb_release_id)
    total = len(fields)
    if 0 < tagged < total:
        return (tagged, total)
    return None


def _count_files_tagged_with(fields: list[formats.ScanFields], mbid: str) -> int:
    """Return how many files carry an MB Album Id matching `mbid`."""
    return sum(1 for sf in fields if sf.album_id == mbid)


def _album_id(album_dir: Path, sidecar: Sidecar | None) -> str:
    """Canonical id: sidecar.mb_release_id (preferred), else sidecar.temp_uid,
    else a registry-minted UUID for NEW albums.
    """
    if sidecar:
        if sidecar.mb_release_id:
            return sidecar.mb_release_id
        if sidecar.temp_uid:
            return sidecar.temp_uid
    return id_registry.get_or_mint(album_dir)


def _derive_state(
    sidecar: Sidecar | None,
    fields: list[formats.ScanFields],
    album_dir: Path,
    video_fields: Sequence[formats.ScanFields] = (),
) -> AlbumState:
    if sidecar is None:
        return AlbumState.NEW
    if sidecar.mb_release_id is None:
        # Single "no confirmed MB release yet" state. The card adapts on
        # whether a suggestion (mb_match_candidate) and/or store_url is
        # present — but it's all one state, so the user never round-trips
        # between "review" and "assign".
        return AlbumState.NEEDS_MBID
    unreadable = sum(1 for sf in fields if sf.unreadable)
    if unreadable:
        # A track Harmonist can't open is, for every purpose the user cares
        # about, a track they don't have — so it lands in the same state as one
        # that's absent (#112). Checked BEFORE the tagged/untagged branch,
        # because a correctly tagged album with one corrupt file would otherwise
        # come out COMPLETE and the corruption would never be shown.
        #
        # It also must not read as TAGGING, which is what it did: that invites a
        # re-tag, i.e. a WRITE to the drive that just failed a read.
        log.warning(
            "%d of %d file(s) in %s could not be read — treating the album as incomplete",
            unreadable,
            len(fields),
            album_dir,
        )
        return AlbumState.INCOMPLETE
    if _files_tagged_with(fields, sidecar.mb_release_id):
        # INCOMPLETE wins over NEEDS_SYNC: a defect the user can act on should
        # be visible even on a bandcamp album missing an item_id.
        #
        # Read from the FILES (#195), not from a sidecar field holding the same
        # number. `complete` rather than a count comparison, because an album
        # missing an entire medium is knowably incomplete with no total to
        # compare against — see `expected_tracks`.
        included = pregaps.effective(fields, sidecar.included_pregaps, sidecar.mb_release_id)
        if not expected_tracks(fields, video_fields, sidecar.video_media, included).complete:
            return AlbumState.INCOMPLETE
        # NEEDS_SYNC: Bandcamp-sourced album, MB release known, files tagged,
        # but Bandcamp item_id not yet linked (a Sync run resolves this).
        # An *ambiguous* link (candidate_item_ids set — several editions share a
        # store URL and a title tiebreak couldn't separate them) is as resolved
        # as we can get, so it's NOT NEEDS_SYNC: fall through to COMPLETE.
        bc = sidecar.bandcamp
        if (
            is_bandcamp_url(sidecar.store_url)
            and (bc is None or bc.item_id is None)
            and not (bc is not None and bc.candidate_item_ids)
            # The user accepted "no purchase available" (withdrawn/ripped/elsewhere):
            # it's a terminal Library album, not something a sync can resolve.
            and not sidecar.purchase_unavailable
        ):
            return AlbumState.NEEDS_SYNC
        return AlbumState.COMPLETE
    return AlbumState.TAGGING


def _check_consistency(
    audio_files: list[Path], fields: list[formats.ScanFields]
) -> list[InconsistentTrack]:
    """Detect mixed-album dirs: files disagreeing on album title or MB
    Album Id. Compilations (varying artist, consistent album + MBID) are
    NOT inconsistent and produce an empty list.

    Files missing either field don't vote — partial tagging is handled
    separately. Returns one row per file when inconsistent,
    empty list when consistent.

    A release id every file agrees on settles the question on its own, and the
    titles are not consulted at all: the MBID *is* the release identity,
    while the album title is a display string each ripper derives its own way —
    XLD folds a named medium into it, so disc 2 of U.F.Orb says "U.F.Orb - bonus
    disc" and the dir was accused of holding two albums (#381). One file without
    an MBID is enough to put the titles back in charge: nothing vouches for a
    stray dropped into the dir, so its own title has to.
    """
    if len(audio_files) < 2:
        return []  # single-file album can't be inconsistent

    rows = [
        InconsistentTrack(file_name=f.name, album_title=sf.album_title, mb_album_id=sf.album_id)
        for f, sf in zip(audio_files, fields, strict=True)
    ]

    mbids = {r.mb_album_id for r in rows if r.mb_album_id is not None}
    if len(mbids) > 1:
        return rows
    if len(mbids) == 1 and all(r.mb_album_id is not None for r in rows):
        return []  # one release id, on every file: whatever the titles say

    titles = {r.album_title for r in rows if r.album_title is not None}
    if len(titles) > 1:
        return rows
    return []


def _files_tagged_with(fields: list[formats.ScanFields], mbid: str) -> bool:
    """True iff at least one file carries an MB Album Id matching mbid."""
    return _count_files_tagged_with(fields, mbid) > 0


def _find_cover(album_dir: Path) -> Path | None:
    for ext in (".jpg", ".png"):
        p = album_dir / f"cover{ext}"
        if p.exists():
            return p
    return None

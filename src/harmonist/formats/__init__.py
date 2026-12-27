"""Per-format audio tag dispatch.

Scanner, reconcile, url_recovery, match, and the orchestrating tagger
all go through this module; mutagen itself stays inside the per-format
submodules (`m4a`, eventually `mp3`, `flac`, `vorbis`).

Adding a new format: implement a submodule exposing `EXTENSIONS` and the
read/write functions used here, then register it in `_MODULES`.
"""

from __future__ import annotations

import copy
import logging
import os
import threading
from collections import OrderedDict
from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import Any

from . import flac, lyrics, m4a, mp3, ogg, opus, owned
from ._vorbis import history_changes, history_value, legacy_number

# `READ_ERRORS` and `WRITE_ERRORS` are re-exported (redundant aliases) rather
# than used here: this package is where mutagen stops, so `formats.READ_ERRORS`
# is how the rest of the codebase names an unreadable file — and
# `formats.WRITE_ERRORS` an unwritable one — without importing mutagen to do it.
from .types import READ_ERRORS as READ_ERRORS
from .types import WRITE_ERRORS as WRITE_ERRORS
from .types import (
    EmbeddedArt,
    ProvenanceTags,
    ScanFields,
    TagSet,
    TrackTags,
    UnsupportedFormatError,
)

_MODULES: tuple[ModuleType, ...] = (m4a, mp3, flac, ogg, opus)
log = logging.getLogger(__name__)
_STARTUP_READ_ERRORS: tuple[type[Exception], ...] = (*READ_ERRORS, ValueError)


def supported_extensions() -> tuple[str, ...]:
    """All extensions (lowercase, leading dot) any audio module handles."""
    out: list[str] = []
    for mod in _MODULES:
        out.extend(mod.EXTENSIONS)
    return tuple(out)


def _module_for(path: Path) -> ModuleType | None:
    suffix = path.suffix.lower()
    for mod in _MODULES:
        if suffix in mod.EXTENSIONS:
            return mod
    return None


def is_supported(path: Path) -> bool:
    return _module_for(path) is not None


# Video containers that carry the same MP4 tag atoms as `.m4a`, so a Picard-
# tagged video track states its disc, its position and its release exactly as an
# audio one does. Harmonist cannot TAG these (that is #66), which is why they are
# not `is_supported` — but it can read them, and refusing to look means an album
# whose second disc is a DVD reads as missing every one of its tracks (#193).
#
# Narrow on purpose: `.mp4` is left out because it is routinely audio, and
# guessing wrong there would feed a music file into the wrong half of the scan.
VIDEO_EXTENSIONS = frozenset({".m4v"})


def is_video(path: Path) -> bool:
    """True for a video file whose tags Harmonist can read but not write."""
    return path.suffix.lower() in VIDEO_EXTENSIONS


def read_video_scan_fields(path: Path) -> ScanFields:
    """`read_scan_fields` for a video container.

    Routed through the MP4 reader explicitly rather than through
    `_module_for`, which is keyed on the extensions Harmonist will WRITE. Adding
    `.m4v` there would let the tagger try to tag it.
    """
    from . import m4a

    return m4a.read_scan_fields(path)


def read_video_tags(path: Path) -> TrackTags:
    """`read_tags` for a video container (#226).

    Routed through the MP4 reader explicitly, for the same reason
    `read_video_scan_fields` is: `_module_for` is keyed on what Harmonist
    WRITES, and `.m4v` must stay out of it.

    A Picard-tagged video carries the whole album-level set — title, artist,
    label, catalogue number, `media`, its position and its length — so an album
    whose second disc is a DVD has 26 perfectly readable tracks that
    `read_tags` was answering None to. The `video` flag rides along so the
    comparison can report them as present without comparing them.
    """
    from . import m4a

    return replace(m4a.read_tags(path), video=True)


def read_album_id(path: Path) -> str | None:
    mod = _module_for(path)
    return mod.read_album_id(path) if mod else None


def read_album_title(path: Path) -> str | None:
    mod = _module_for(path)
    return mod.read_album_title(path) if mod else None


def read_artist(path: Path) -> str | None:
    mod = _module_for(path)
    return mod.read_artist(path) if mod else None


def read_track_title(path: Path) -> str | None:
    mod = _module_for(path)
    return mod.read_track_title(path) if mod else None


def read_comment(path: Path) -> str | None:
    mod = _module_for(path)
    return mod.read_comment(path) if mod else None


def read_duration_ms(path: Path) -> int | None:
    mod = _module_for(path)
    return mod.read_duration_ms(path) if mod else None


def describe(path: Path) -> str | None:
    """Short human label for the file's codec/format (e.g. "ALAC", "MP3",
    "FLAC"). None if no module handles the extension."""
    mod = _module_for(path)
    return mod.describe(path) if mod else None


#: The `describe` labels, and `ScanFields.codec` / `TrackTags.codec` values, of
#: lossless audio.
LOSSLESS_CODECS = frozenset({"ALAC", "FLAC"})


def all_lossless(codecs: Iterable[str | None]) -> bool:
    """Whether every file of an album is lossless (#872). False for no files,
    and for a file whose codec couldn't be read: unknown isn't lossless."""
    seen = list(codecs)
    return bool(seen) and all(c in LOSSLESS_CODECS for c in seen)


def read_scan_fields(path: Path) -> ScanFields:
    """Read the scanner's per-file fields (album title, MB album id, artist,
    codec) in a SINGLE file open. None-filled when no module handles the
    extension. Replaces N separate read_*() opens per file during a scan."""
    mod = _module_for(path)
    if mod is None:
        return ScanFields(None, None, None, None)
    fields: ScanFields = mod.read_scan_fields(path)
    return fields


def read_startup_fields(path: Path) -> ScanFields:
    """Only the initial library scan has a warm-up to finish these reads."""
    # Keep ordinary MP4 files on their usual path, even though the same
    # module handles both extensions.
    suffix = path.suffix.lower()
    if suffix in (".m4a", ".flac"):
        read = m4a.read_startup_fields if suffix == ".m4a" else flac.read_startup_fields
        try:
            return read(path)
        except _STARTUP_READ_ERRORS as error:
            log.warning("Reading %s with full Mutagen after selective read failed: %s", path, error)
        except Exception:
            # Compatibility boundary around Mutagen internals. A changed
            # parser must never make a readable track disappear from a scan.
            log.exception("Selective read failed for %s, retrying with full Mutagen", path)
    return read_scan_fields(path)


def read_tags(path: Path) -> TrackTags:
    """Everything the album comparison needs from one file, in a single open
    (#106). Unlike `read_scan_fields` this reads the album-level metadata a user
    would recognise — label, catalogue number, date — not just what the scanner
    needs to derive state.

    An unsupported extension is not a read failure, so it comes back empty
    rather than flagged: nothing was wrong, there is simply nothing to read.

    Served from memory while the file is unchanged (#904) — see `_read_cache`.
    """
    mod = _module_for(path)
    if mod is None:
        return TrackTags()
    stamp = _stamp(path)
    if stamp is not None:
        with _read_lock:
            hit = _read_cache.get(path)
            if hit is not None and hit[0] == stamp:
                _read_cache.move_to_end(path)
                return copy.deepcopy(hit[1])
    tags: TrackTags = mod.read_tags(path)
    # A file that couldn't be opened is asked again next time: on a network
    # mount that is a blink, and remembering it would make the blink last.
    if (
        stamp is not None
        and not tags.unreadable
        and (
            not tags.lyric_field
            or sum(len(c.text or "") for c in tags.lyric_field.copies) <= _CACHE_LYRIC_CHARS
        )
        and sum(len(source.text) for source in tags.lyrics) <= _CACHE_LYRIC_CHARS
    ):
        with _read_lock:
            _read_cache[path] = (stamp, copy.deepcopy(tags))
            _read_cache.move_to_end(path)
            while len(_read_cache) > _READ_CACHE_SIZE:
                _read_cache.popitem(last=False)
    return tags


# What `read_tags` last found in each file, and the stat it found it under
# (#904). An album page reads every file for the comparison and again for the
# update plan, and every visit read them all over again: with large embedded
# art, mutagen pulls the whole image off disk on each open, and on a NAS that
# was seconds per view for tags that had not changed.
#
# The stat is the whole test of "unchanged", so it is stricter than the
# scanner's mtime and size. ctime is in it because an editor can restore the
# mtime it rewrote (Mp3tag offers to), and nothing in userspace can set ctime;
# the inode, because a file replaced by a rename is a different file. Harmonist's
# own writes don't rely on it at all — every writer below drops the entry —
# since a filesystem with coarse timestamps can't tell a read from a write
# made in the same tick.
#
# Copies in and out: `TrackTags` is frozen, but its lists and `owned` are not,
# and a caller adjusting what it was handed must not change the next caller's
# read. Never image bytes — `TrackTags` describes the art rather than holding
# it — so an entry is a few kilobytes and the bound holds a few hundred albums.
_READ_CACHE_SIZE = 2048
# Keep typical lyrics with the rest of the tags, but never let a large text
# attachment occupy a cache slot for the lifetime of the server.
_CACHE_LYRIC_CHARS = 8192
_read_cache: OrderedDict[Path, tuple[tuple[int, ...], TrackTags]] = OrderedDict()
_read_lock = threading.Lock()


def _stamp(path: Path) -> tuple[int, ...] | None:
    """What `path`'s stat says about whether its contents could have changed,
    or None when it can't be stat'ed — which reads the file, so the read
    reports the failure as it always has."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _forget(path: Path) -> None:
    """Drop `path`'s remembered read; every writer here calls it."""
    with _read_lock:
        _read_cache.pop(path, None)


def read_cover(path: Path) -> tuple[bytes, str] | None:
    """Extract the file's embedded cover art as (image_bytes, mime_type), or
    None when there's no cover / no module for the extension."""
    mod = _module_for(path)
    if mod is None:
        return None
    result: tuple[bytes, str] | None = mod.read_cover(path)
    return result


def write_lyrics(path: Path, before: lyrics.Field, after: lyrics.Field) -> None:
    """Change just the reviewed field. The writer compares the live tag again."""
    mod = _module_for(path)
    if mod is None:
        raise UnsupportedFormatError(f"no audio module handles {path.suffix}")
    try:
        mod.write_lyrics(path, before, after)
    finally:
        _forget(path)


def write_cover(path: Path, cover: bytes) -> None:
    """Replace `path`'s embedded image, leaving every tag alone.

    Separate from `write_tags` because restoring artwork (#131) must not rewrite
    tags as a side effect: the user is undoing an artwork change, and silently
    re-applying a TagSet at the same time would make the undo do more than it
    says.

    **One image, not the file's whole collection** (#489). A track may carry a
    back cover or a booklet page behind its front cover; `read_cover` describes
    the first, the artwork store keeps the first, and this replaces the first.
    The others are untouched — they are the user's, no backup holds them, and
    an outcome that said "1 file changed" would not mention losing them.
    """
    mod = _module_for(path)
    if mod is None:
        raise UnsupportedFormatError(f"no audio module handles {path.suffix}")
    try:
        mod.write_cover(path, cover)
    finally:
        _forget(path)


def remove_cover(path: Path) -> None:
    """Take `path`'s embedded image off, leaving every tag alone.

    The undo of an ADDITION (#471): a track that had no image before a change
    gave it one goes back to having none. Separate from `write_tags` for the
    reason `write_cover` is — undoing artwork must not rewrite tags.

    Takes off the image the change added and stops there: a picture appended
    behind it since is left in place, for the reason `write_cover` leaves it
    (#489).
    """
    mod = _module_for(path)
    if mod is None:
        raise UnsupportedFormatError(f"no audio module handles {path.suffix}")
    try:
        mod.remove_cover(path)
    finally:
        _forget(path)


def read_owned(path: Path, *, history: bool = False) -> dict[str, Any]:
    """Every field Harmonist owns, as `path` currently carries it.

    Shaped like the matching `TagSet` attribute, so the result can be diffed
    against a stored record or handed straight back to `write_owned`.
    With `history=True`, Vorbis numbers also keep their individual comments.
    Use `history_value` for the logical value used in comparisons.

    The read-side counterpart to `write_owned`, and distinct from `read_tags`:
    that returns `TrackTags`, which is deliberately narrower — no MusicBrainz
    ids, no sort names — because it exists to be shown to a person. A revert
    needs every field it might have to put back.
    """
    mod = _module_for(path)
    if mod is None:
        raise UnsupportedFormatError(f"no audio module handles {path.suffix}")
    # History also needs to distinguish two Vorbis spellings of one total.
    if history and mod in (flac, ogg, opus):
        values: dict[str, Any] = mod.read_owned(path, history=True)
    else:
        values = mod.read_owned(path)
    return values


def has_superseded_tags(path: Path) -> bool:
    """Whether `path` carries a tag a write would remove and not write back.

    A backend may retire an older spelling of an owned field — MP4's legacy
    `MUSICBRAINZ_RELEASEID` — by clearing it on every write without ever
    reading it back. `read_owned` therefore cannot report it, so a file can
    match a `TagSet` on all thirty owned fields and still have something for a
    write to clean up. That is the one thing `tagger.plan_album` cannot see, and
    it has to be asked separately before deciding a file needs no write (#266).

    Not the same as "carries a tag `read_owned` skips": `ORIGINALYEAR` is also
    unread, but a write re-derives it from `ORIGINALDATE`, so its presence is
    the normal state of a correctly tagged file rather than residue. Answering
    True for it would mean re-writing every album with an original date, on
    every pass, forever — which is the failure this whole change exists to end.

    An unsupported extension answers False: nothing here writes it either.
    """
    mod = _module_for(path)
    if mod is None:
        return False
    superseded: bool = mod.has_superseded_tags(path)
    return superseded


def write_owned(path: Path, values: dict[str, Any]) -> dict[str, Any]:
    """Set every owned field on `path` to `values`, removing those absent.

    `values` is a COMPLETE owned snapshot — read one with `read_owned`, change
    what you mean to change, and pass the whole thing back. Not a patch: ID3
    packs track number and total into one TRCK frame and MP4 packs them into one
    `trkn` atom, so a writer handed half a pair would drop the other half.

    Separate from `write_tags` because a `TagSet` cannot express absence — its
    `title`, `album` and `artist` are required and written unconditionally — and
    restoring absence is exactly what undoing a first tagging has to do (#157).
    Nothing outside the owned set is touched, so the comment field and embedded
    artwork survive, as they do in `write_tags`.

    Returns the owned fields as they were BEFORE the write, so the caller can
    record what it changed without a second read.
    """
    mod = _module_for(path)
    if mod is None:
        raise UnsupportedFormatError(f"no audio module handles {path.suffix}")
    try:
        before: dict[str, Any] = mod.write_owned(path, values)
    finally:
        _forget(path)
    return before


def write_tags(path: Path, tagset: TagSet, cover: bytes | None) -> dict[str, Any]:
    """Write `tagset` to `path` in its native format. `cover` is raw image
    bytes (jpeg/png) or None to leave existing cover untouched.

    Returns the owned fields (`formats.owned.Owned`) as they were BEFORE the
    write, each shaped like the matching `TagSet` attribute. The backend reads
    them from the handle it already has open, so the tagging audit (#86) gets
    its before state without a second pass over every file — which was the
    original objection to recording per-field diffs at all.
    """
    mod = _module_for(path)
    if mod is None:
        raise UnsupportedFormatError(f"no audio module handles {path.suffix}")
    if unstated(tagset):
        # Only for a release that could not answer, so the extra read is rare.
        tagset = settled(tagset, mod.read_owned(path))
    try:
        before: dict[str, Any] = mod.write_tags(path, tagset, cover)
    finally:
        _forget(path)
    return before


def unstated(tagset: TagSet) -> frozenset[owned.Owned]:
    """The relationship credits `tagset` holds no answer for (#680)."""
    return frozenset(f for f in owned.RELATIONSHIP_CREDITS if getattr(tagset, f.value) is None)


def settled(tagset: TagSet, before: Mapping[str, Any]) -> TagSet:
    """`tagset`, with each credit MusicBrainz did not answer for kept as the
    file has it (#680).

    A backend writes `None` as absence, and absence is a removal. So every write
    passes through here, and so does every diff a tagging plans: the record of
    what changed and the write itself must agree that an unanswered credit was
    left alone.
    """
    keep: dict[str, Any] = {f.value: list(before.get(f.value) or []) for f in unstated(tagset)}
    return replace(tagset, **keep) if keep else tagset


__all__ = [
    "LOSSLESS_CODECS",
    "EmbeddedArt",
    "ProvenanceTags",
    "ScanFields",
    "TagSet",
    "TrackTags",
    "UnsupportedFormatError",
    "all_lossless",
    "describe",
    "has_superseded_tags",
    "history_changes",
    "history_value",
    "is_supported",
    "legacy_number",
    "read_album_id",
    "read_album_title",
    "read_artist",
    "read_comment",
    "read_cover",
    "read_duration_ms",
    "read_owned",
    "read_scan_fields",
    "read_startup_fields",
    "read_tags",
    "read_track_title",
    "settled",
    "supported_extensions",
    "unstated",
    "write_cover",
    "write_lyrics",
    "write_owned",
    "write_tags",
]

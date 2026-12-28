"""Read/write .harmonist.json sidecars atomically."""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import activity_store, audit, id_registry, library_index

# Re-exported so existing `from harmonist.sidecar import CURRENT_SCHEMA_VERSION`
# keeps working; it's defined in models.py so Sidecar can default to it.
from .models import (
    CURRENT_SCHEMA_VERSION,
    SIDECAR_FILENAME,
    ArtworkWatch,
    BandcampInfo,
    BorrowedArtwork,
    FoundBy,
    IncludedPregap,
    LyricSource,
    LyricVersion,
    MatchCandidate,
    MismatchDismissal,
    Sidecar,
    TrackComparison,
    TrackLyrics,
)
from .provenance import Origin

log = logging.getLogger(__name__)


class UnsupportedSchemaVersionError(Exception):
    pass


class InvalidSidecarError(Exception):
    pass


def sidecar_path(album_dir: Path) -> Path:
    return album_dir / SIDECAR_FILENAME


def has_sidecar(album_dir: Path) -> bool:
    return sidecar_path(album_dir).exists()


def count_all(music_dir: Path) -> int:
    """Number of `.harmonist.json` sidecars under music_dir."""
    if not music_dir.exists():
        return 0
    return sum(1 for _ in music_dir.rglob(SIDECAR_FILENAME))


def delete_all(music_dir: Path) -> int:
    """Delete every `.harmonist.json` sidecar under music_dir; return the count
    removed. ONLY touches sidecar files — audio and cover art are left alone.
    Albums revert to their tag-derived state on the next scan.
    """
    if not music_dir.exists():
        return 0
    # The most destructive thing Harmonist does — every album's identity, match
    # candidate and purchase link goes at once — and it had NO audit record.
    # One line per sidecar, so the record names exactly which albums lost one;
    # a bare count would say a nuke happened but not what it took.
    removed = 0
    failed = 0
    for p in music_dir.rglob(SIDECAR_FILENAME):
        try:
            existing = None
            try:
                existing = read(p.parent)
            except OSError, InvalidSidecarError:
                # Only costs us the identity FIELDS on the audit line below; the
                # delete itself still proceeds and is still recorded against the
                # path. Loud because a `sidecar.delete` row that can't say which
                # album lost its identity is the one thing that line is for.
                log.exception(
                    "could not read %s before deleting it — its audit record will "
                    "not name the album's identity",
                    p,
                )
            p.unlink()
            removed += 1
            audit.record(
                "sidecar.delete",
                album_id=None if existing is None else _album_id_of(existing),
                album=p.parent,
                mbid=None if existing is None else existing.mb_release_id,
            )
        except OSError:
            # A sidecar that survived the nuke. Counted and reported, or "Erased N
            # sidecar(s)" would over-claim and the user would believe albums were
            # reset that still carry their identity (#104).
            failed += 1
            log.exception("could not delete sidecar %s", p)
            continue
    if failed:
        log.error("%d sidecar(s) could not be deleted and are still on disk", failed)
    # No music_dir field: every path in the log is already relative to it (#98).
    audit.record("sidecar.delete_all", removed=removed, failed=failed)
    library_index.clear()  # the sidecars are gone; the rescan refills the index
    return removed


def read(album_dir: Path) -> Sidecar | None:
    p = sidecar_path(album_dir)
    if not p.exists():
        return None
    with open(p, encoding="utf-8") as f:
        try:
            data = json.load(f)
        except json.JSONDecodeError as e:
            raise InvalidSidecarError(f"sidecar at {p} is not valid JSON: {e}") from e
    return _from_dict(data, source_path=p)


def write(album_dir: Path, sidecar: Sidecar) -> None:
    """Atomic: write to temp, fsync, rename.

    Normalises identity at the persistence boundary so callers don't have
    to remember: if `mb_release_id` is set, drop any stale `temp_uid`;
    otherwise reuse the registry UUID for this path (if any) or mint a
    fresh one. Result: exactly one of `(mb_release_id, temp_uid)` is
    non-null on disk, and the URL stays the same across the NEW →
    sidecar'd transition.
    """
    try:
        old = read(album_dir)  # for the audit diff — best-effort, never blocks the write
    except OSError, InvalidSidecarError, UnsupportedSchemaVersionError:
        # Still doesn't block the write — but it is NOT free, so it can't be
        # silent. `old` feeds _record_identity_alias, which returns early on None,
        # and that alias is only knowable right now: _normalise_identity is about
        # to erase the superseded id from disk. Losing it orphans the album's
        # pre-tag history and 404s every old link to it, permanently. It also
        # makes the audit below record a `sidecar.create` for what is really a
        # modification (#104).
        old = None
        log.exception(
            "could not read the existing sidecar at %s before rewriting it — if this "
            "write changes the album's identity, the link from its old id is lost",
            album_dir,
        )
    sidecar = _normalise_identity(sidecar, album_dir)
    assert bool(sidecar.mb_release_id) ^ bool(sidecar.temp_uid), (
        f"sidecar identity invariant violated: mb_release_id="
        f"{sidecar.mb_release_id!r}, temp_uid={sidecar.temp_uid!r}"
    )
    target = sidecar_path(album_dir)
    tmp = target.with_suffix(target.suffix + ".tmp")
    payload = _to_dict(sidecar)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, target)
    _audit_sidecar_change(album_dir, old, sidecar)
    _record_identity_alias(old, sidecar)
    # The ONE place the in-memory index learns of a sidecar change (link, demote,
    # tag, download, reconcile all land here) — so sync-time dedup never re-reads.
    library_index.upsert(album_dir, sidecar)


def unlink(album_dir: Path, sidecar: Sidecar, *, candidate: MatchCandidate | None = None) -> None:
    """Drop the album's MusicBrainz release, sending it back to NEEDS_MBID.

    The one definition of what "unlinked" means, because two paths reach it and
    they disagreed about it before this existed (#166):

    * the **"wrong match" pencil** — this release is wrong, help me pick another;
      the on-disk tags are deliberately left alone until the user re-tags;
    * **undoing the tagging that linked the album** (#158) — the tags have just
      been put back, so the sidecar follows them.

    Everything that describes the release goes: `mb_release_id` and `tagged_at`.
    A `track_count_expected` used to go with them — it once survived a pencil,
    leaving a track count describing a release the sidecar no longer named. That
    whole hazard is gone since #195: the expected count is read from the files'
    own tags, so there is no stored copy to fall out of step with anything.

    The store link (`store_url`, `bandcamp`) stays: which shop it came from is
    not a claim about which MusicBrainz release it is.

    `candidate` is the caller's, because it is the one thing the two paths must
    NOT share. The pencil passes None — re-offering a release the user just
    rejected would undo their own judgement. The undo passes the release it
    unlinked, so Confirm is the one-click way back.

    Writes through `write()`, so identity is normalised to the path-derived
    `temp_uid` and the MBID -> temp_uid alias is recorded — which is what keeps
    the album's history reachable from its new id (#33).
    """
    write(
        album_dir,
        replace(
            sidecar,
            mb_release_id=None,
            tagged_at=None,
            mb_match_candidate=candidate,
        ),
    )


def album_id_for(album_dir: Path) -> str | None:
    """The album's canonical id as recorded ON DISK right now, or None if it has
    no sidecar yet.

    Read this AFTER a mutation, never before: tagging drops the sidecar's
    `temp_uid` in favour of the MBID, so an id captured beforehand is frequently
    already dead (#65). Callers that want to tie a log entry to an album need the
    id that will still resolve afterwards.

    Lives here because identity is the sidecar's business, and callers outside
    the web layer (the reconcile runner) need it too."""
    try:
        sc = read(album_dir)
    except OSError, InvalidSidecarError, UnsupportedSchemaVersionError:
        # None is also "no sidecar yet", so a caller can't tell these apart —
        # but every caller uses this to stamp `album_id=` on a log entry, and
        # neither propagating (a failed read must not abort the tagging run it
        # is describing) nor guessing an id is better. So: keep the None, make
        # the reason findable. A None here means the entry won't appear on that
        # album's history page (#104).
        log.exception(
            "could not read the sidecar at %s to identify the album — records "
            "written for it now won't appear in its history",
            album_dir,
        )
        return None
    return None if sc is None else _album_id_of(sc)


def _album_id_of(sc: Sidecar) -> str | None:
    """The album's canonical id for this sidecar — mirrors `scanner._album_id`
    (MBID preferred, else temp_uid). `write()` normalises identity before this is
    called, so exactly one is set. Defined locally: scanner imports sidecar, so
    importing it back would be circular."""
    return sc.mb_release_id or sc.temp_uid


def _record_identity_alias(old: Sidecar | None, new: Sidecar) -> None:
    """Durably link an album's superseded id to its new one (#33).

    This write is the ONLY moment the pair is knowable: `_normalise_identity`
    drops `temp_uid` once an MBID lands, so a second later there is nothing on
    disk connecting the two. Without the alias, everything recorded under the old
    id — the album's whole pre-tag history, and any deep link already written into
    the activity feed — is orphaned the instant it's tagged.

    Covers every direction, since it compares canonical ids rather than fields:
    temp_uid -> MBID (tag/reconcile), MBID -> MBID (re-match), MBID -> temp_uid
    (unlink). A create (`old is None`) supersedes nothing.

    The audit trail already notes the change, but only as a message string —
    unqueryable, so it can't answer "what is this album's id now?".
    """
    if old is None:
        return
    old_id, new_id = _album_id_of(old), _album_id_of(new)
    if old_id and new_id and old_id != new_id:
        activity_store.record_alias(old_id, new_id)


def _audit_sidecar_change(album_dir: Path, old: Sidecar | None, new: Sidecar) -> None:
    """Audit a sidecar write that creates a sidecar or changes a LOAD-BEARING
    field. No-op re-writes don't log.

    Load-bearing means "changes what the scanner derives, or records a decision
    the user can't easily undo":

      * identity — MBID / Bandcamp item_id / store_url
      * Bandcamp `candidate_item_ids` — an ambiguous purchase takes the album
        out of Needs Linking even while its item_id remains unset.
      * `bandcamp_downloaded` — actual download provenance, which enables
        contribution checks independently of purchase linkage or file comments.
      * `origin_override` — the owner's decision about where the audio came from,
        shared by its display and contribution checks.
      * `video_media` — which media are video-only, so an album missing just
        those derives COMPLETE rather than INCOMPLETE. Reclassifies the album.
      * `included_pregaps` — the owner's scoped combined-rip decisions, which
        credit pregaps toward completeness without changing track assignments.
      * `tracks_unavailable` — accepting an incomplete album as finished. Takes
        it out of the Library's Incomplete filter, so changing it reclassifies
        what the user is shown as needing attention.
      * `purchase_unavailable` — a surrender. Permanent: the scanner then treats
        the album as terminal despite having no purchase link, and no future sync
        re-surrenders it. Named in the review gate; it moved silently until #88.
      * `accepted_release_id` — the user's word that this is the release they
        bought (#618). Moves the album between the Possible release mismatch and MB
        contributions filters, and nothing on disk could reconstruct it.
      * `mismatch_dismissal` — the candidate evidence the user set aside (#779).
        New evidence renews the warning; the earlier decision is not derivable.
      * `borrowed_artwork` — which images stand in for a release with no front
        of its own (#663). Provenance nothing else records, and it decides what
        the album page suggests once the release gets its own front.
      * `artwork_watch` / `artwork_rejected` — the request for alternatives and
        excluded uploads, neither recoverable from the current cover.
      * `lrclib` — source and declined versions for each release track.
      * `kept_lyric_copies` — local cleanup declined for specific copies.

    Deliberately NOT audited, so the narrowness here is a choice rather than an
    oversight:

      * `mb_match_candidate` — a suggestion, not a decision, and it is rewritten
        on every search. Auditing it would bury real changes in churn.
      * `tagged_at` / `added_at` / `downloaded_at` — bookkeeping timestamps; the
        events they date are audited in their own right (see tagger.tag_album).
      * `notes` — free text with no derived consequence.

    Rows carry the album's id AFTER the write; when the id itself changes (an MBID
    rewrite), the `mbid` field records both sides so the two ids can be linked."""
    new_item = new.bandcamp.item_id if new.bandcamp else None
    new_candidates = new.bandcamp.candidate_item_ids if new.bandcamp else None
    album_id = _album_id_of(new)
    if old is None:
        audit.record(
            "sidecar.create",
            album_id=album_id,
            album=album_dir,
            mbid=new.mb_release_id,
            item_id=new_item,
            store_url=new.store_url,
            bandcamp_downloaded=new.bandcamp_downloaded,
            origin_override=new.origin_override,
            **({"included_pregaps": str(new.included_pregaps)} if new.included_pregaps else {}),
            **({"candidate_item_ids": str(new_candidates)} if new_candidates else {}),
        )
        return
    old_item = old.bandcamp.item_id if old.bandcamp else None
    old_candidates = old.bandcamp.candidate_item_ids if old.bandcamp else None
    # str-valued (not object) so it splats cleanly into audit.record's typed
    # keyword-only params.
    changes: dict[str, str] = {}
    if old.mb_release_id != new.mb_release_id:
        changes["mbid"] = f"{old.mb_release_id}->{new.mb_release_id}"
    if old_item != new_item:
        changes["item_id"] = f"{old_item}->{new_item}"
    if old_candidates != new_candidates:
        changes["candidate_item_ids"] = f"{old_candidates}->{new_candidates}"
    if old.store_url != new.store_url:
        changes["store_url"] = f"{old.store_url}->{new.store_url}"
    if old.bandcamp_downloaded != new.bandcamp_downloaded:
        changes["bandcamp_downloaded"] = f"{old.bandcamp_downloaded}->{new.bandcamp_downloaded}"
    if old.origin_override != new.origin_override:
        changes["origin_override"] = f"{old.origin_override}->{new.origin_override}"
    if old.purchase_unavailable != new.purchase_unavailable:
        changes["purchase_unavailable"] = f"{old.purchase_unavailable}->{new.purchase_unavailable}"
    if old.tracks_unavailable != new.tracks_unavailable:
        changes["tracks_unavailable"] = f"{old.tracks_unavailable}->{new.tracks_unavailable}"
    if old.included_pregaps != new.included_pregaps:
        changes["included_pregaps"] = f"{old.included_pregaps}->{new.included_pregaps}"
    if old.video_media != new.video_media:
        changes["video_media"] = f"{old.video_media}->{new.video_media}"
    if old.accepted_release_id != new.accepted_release_id:
        changes["accepted_release_id"] = f"{old.accepted_release_id}->{new.accepted_release_id}"
    if old.mismatch_dismissal != new.mismatch_dismissal:
        changes["mismatch_dismissal"] = f"{old.mismatch_dismissal}->{new.mismatch_dismissal}"
    if old.borrowed_artwork != new.borrowed_artwork:

        def short(records: tuple[BorrowedArtwork, ...]) -> str:
            return "[" + ",".join(f"{b.digest[:12]}@{b.source}" for b in records) + "]"

        changes["borrowed_artwork"] = (
            f"{short(old.borrowed_artwork)}->{short(new.borrowed_artwork)}"
        )
    if old.artwork_watch != new.artwork_watch:
        changes["artwork_watch"] = f"{old.artwork_watch}->{new.artwork_watch}"
    if old.artwork_rejected != new.artwork_rejected:
        changes["artwork_rejected"] = f"{old.artwork_rejected}->{new.artwork_rejected}"
    if old.kept_lyric_copies != new.kept_lyric_copies:
        changes["kept_lyric_copies"] = ", ".join(
            f"{track} {old.kept_lyric_copies.get(track)}->{new.kept_lyric_copies.get(track)}"
            for track in sorted(old.kept_lyric_copies.keys() | new.kept_lyric_copies.keys())
            if old.kept_lyric_copies.get(track) != new.kept_lyric_copies.get(track)
        )
    if old.lrclib != new.lrclib:
        changes["lrclib"] = ", ".join(
            f"{track} {old.lrclib.get(track)}->{new.lrclib.get(track)}"
            for track in sorted(old.lrclib.keys() | new.lrclib.keys())
            if old.lrclib.get(track) != new.lrclib.get(track)
        )
    if changes:
        audit.record("sidecar.update", album_id=album_id, album=album_dir, **changes)


def _int_tuple(raw: object) -> tuple[int, ...] | None:
    """A stored list of medium positions, or None when the key is absent.

    Absent and empty mean different things here — "never asked" against "asked,
    none are video" — so a malformed value is treated as absent rather than
    empty: re-asking is cheap and wrong-but-plausible is not.
    """
    if not isinstance(raw, list):
        return None
    try:
        return tuple(int(x) for x in raw)
    except TypeError, ValueError:
        return None


def _normalise_identity(s: Sidecar, album_dir: Path) -> Sidecar:
    """Enforce identity invariant: exactly one of (mb_release_id, temp_uid)
    is non-null. MBID always wins; temp_uid is minted iff there's no MBID.

    The id comes from `id_registry`, which derives it from the album's path —
    so the inbox URL the user interacted with before any sidecar existed stays
    valid across the first write, and stays valid across restarts.

    Nothing is randomly minted here any more. There used to be a
    `or uuid.uuid4().hex` fallback for a registry that could miss, from when
    ids were random UUIDs in a per-process dict; ids became a hash of the path
    in #114 and the branch has been unreachable ever since. A fallback that
    cannot run is worse than none: it suggests an id may be arbitrary when in
    fact it is always derived, which is the property the alias chain leans on.
    """
    if s.mismatch_dismissal and s.mismatch_dismissal.release != s.mb_release_id:
        s = replace(s, mismatch_dismissal=None)
    if s.mb_release_id:
        if s.temp_uid is None:
            return s
        return replace(s, temp_uid=None)
    if s.temp_uid is None:
        return replace(s, temp_uid=id_registry.peek(album_dir))
    return s


def _to_dict(s: Sidecar) -> dict[str, Any]:
    d: dict[str, Any] = {"schema_version": s.schema_version}
    if s.store_url:
        d["store_url"] = s.store_url
    if s.bandcamp:
        bd: dict[str, Any] = {}
        if s.bandcamp.item_id is not None:
            bd["item_id"] = s.bandcamp.item_id
        if s.bandcamp.band_id is not None:
            bd["band_id"] = s.bandcamp.band_id
        if s.bandcamp.is_private:  # omit the default (False) to keep sidecars lean
            bd["is_private"] = True
        if s.bandcamp.candidate_item_ids:
            bd["candidate_item_ids"] = list(s.bandcamp.candidate_item_ids)
        if bd:  # only include the block when it has content
            d["bandcamp"] = bd
    if s.downloaded_at:
        d["downloaded_at"] = _iso(s.downloaded_at)
    if s.bandcamp_downloaded:
        d["bandcamp_downloaded"] = True
    if s.origin_override is not None:
        d["origin_override"] = s.origin_override.value
    if s.added_at:
        d["added_at"] = _iso(s.added_at)
    if s.mb_release_id:
        d["mb_release_id"] = s.mb_release_id
    if s.temp_uid:
        d["temp_uid"] = s.temp_uid
    if s.mb_match_candidate:
        d["mb_match_candidate"] = _candidate_to_dict(s.mb_match_candidate)
    if s.tagged_at:
        d["tagged_at"] = _iso(s.tagged_at)
    if s.notes is not None:
        d["notes"] = s.notes
    if s.purchase_unavailable:
        d["purchase_unavailable"] = True
    if s.tracks_unavailable:
        d["tracks_unavailable"] = True
    if s.included_pregaps:
        d["included_pregaps"] = [asdict(p) for p in s.included_pregaps]
    if s.video_media is not None:
        # `[]` is meaningful — "asked, none are video" — so it is written, while
        # the None default (never asked) is omitted like every other default.
        d["video_media"] = list(s.video_media)
    if s.accepted_release_id:
        d["accepted_release_id"] = s.accepted_release_id
    if s.mismatch_dismissal is not None:
        d["mismatch_dismissal"] = asdict(s.mismatch_dismissal)
    if s.borrowed_artwork:
        d["borrowed_artwork"] = [_borrowed_to_dict(b) for b in s.borrowed_artwork]
    if s.artwork_watch:
        d["artwork_watch"] = {
            "release": s.artwork_watch.release,
        }
    if s.artwork_rejected:
        d["artwork_rejected"] = list(s.artwork_rejected)
    if s.kept_lyric_copies:
        d["kept_lyric_copies"] = s.kept_lyric_copies
    if s.lrclib:
        entries = {}
        for track, entry in s.lrclib.items():
            item: dict[str, object] = {}
            if entry.source:
                item["source"] = _source_dict(entry.source)
            if entry.copy_sources:
                item["copy_sources"] = {
                    key: _source_dict(source) for key, source in entry.copy_sources.items()
                }
            if entry.rejected:
                item["rejected"] = [asdict(v) for v in entry.rejected]
            if item:
                entries[track] = item
        if entries:
            d["lrclib"] = entries
    return d


def _included_pregaps_from(raw: object) -> tuple[IncludedPregap, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise InvalidSidecarError("invalid included_pregaps")
    result = []
    for p in raw:
        if (
            not isinstance(p, dict)
            or any(
                not isinstance(p.get(k), str) or not p[k] for k in ("release", "pregap", "track")
            )
            or any(type(p.get(k)) is not int or p[k] <= 0 for k in ("duration_ms", "track_total"))
        ):
            raise InvalidSidecarError("invalid included_pregaps entry")
        result.append(
            IncludedPregap(
                p["release"], p["pregap"], p["track"], p["duration_ms"], p["track_total"]
            )
        )
    return tuple(dict.fromkeys(result))


def _artwork_watch_from(raw: object) -> ArtworkWatch | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("release"), str) or not raw["release"]:
        raise InvalidSidecarError("invalid artwork_watch")
    return ArtworkWatch(raw["release"])


def _lyric_version(raw: object) -> LyricVersion:
    if isinstance(raw, dict):
        record = raw.get("record_id")
        digest = raw.get("digest")
        if (
            type(record) is int
            and record > 0
            and isinstance(digest, str)
            and re.fullmatch("[0-9a-f]{64}", digest)
        ):
            return LyricVersion(record, digest)
    raise InvalidSidecarError("invalid LRCLIB version")


def _kept_lyric_copies(raw: object) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or any(
        not isinstance(track, str)
        or not track.strip()
        or not isinstance(value, str)
        or not re.fullmatch("[0-9a-f]{64}", value)
        for track, value in raw.items()
    ):
        raise InvalidSidecarError("invalid kept_lyric_copies")
    return raw


def _source_dict(source: LyricSource) -> dict[str, Any]:
    result = asdict(source)
    if not source.languages:
        del result["languages"]
    return result


def _lyric_source(raw: object) -> LyricSource:
    version = _lyric_version(raw)
    assert isinstance(raw, dict)
    release = raw.get("release")
    if not isinstance(release, str) or not release.strip():
        raise InvalidSidecarError("invalid LRCLIB source release")
    languages = raw.get("languages", [])
    if (
        not isinstance(languages, list)
        or any(not isinstance(c, str) or not re.fullmatch("[a-zA-Z]{3}", c) for c in languages)
        or len(set(languages)) != len(languages)
    ):
        raise InvalidSidecarError("invalid LRCLIB source languages")
    return LyricSource(version.record_id, version.digest, release, tuple(languages))


def _lrclib_from(raw: object) -> dict[str, TrackLyrics]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise InvalidSidecarError("invalid lrclib")
    decisions = {}
    for track, value in raw.items():
        if not isinstance(track, str) or not track.strip() or not isinstance(value, dict):
            raise InvalidSidecarError("invalid LRCLIB track")
        rejected = value.get("rejected", [])
        if not isinstance(rejected, list):
            raise InvalidSidecarError("invalid LRCLIB rejections")
        source = _lyric_source(value["source"]) if "source" in value else None
        copies = value.get("copy_sources", {})
        if (
            not isinstance(copies, dict)
            or (source and copies)
            or any(not isinstance(k, str) or not re.fullmatch("[0-9a-f]{64}", k) for k in copies)
        ):
            raise InvalidSidecarError("invalid LRCLIB copy sources")
        if rejected or source or copies:
            decisions[track] = TrackLyrics(
                tuple(dict.fromkeys(map(_lyric_version, rejected))),
                source,
                {k: _lyric_source(v) for k, v in copies.items()},
            )
    return decisions


def _artwork_rejected_from(raw: object) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or any(not isinstance(i, str) or not i for i in raw):
        raise InvalidSidecarError("invalid artwork_rejected")
    return tuple(dict.fromkeys(raw))


def _borrowed_to_dict(b: BorrowedArtwork) -> dict[str, str]:
    out = {
        "digest": b.digest,
        "source": b.source,
        "source_mbid": b.source_mbid,
        "release": b.release,
    }
    if b.image_id:
        out["image_id"] = b.image_id
    return out


def _borrowed_from(raw: object) -> tuple[BorrowedArtwork, ...]:
    """The recorded stand-in covers (#663), or none.

    An entry missing a part is dropped rather than refusing the sidecar: the
    record only ever suggests artwork, and losing one costs a suggestion, while
    an InvalidSidecarError would hide the whole album."""
    if not isinstance(raw, list):
        return ()
    found: list[BorrowedArtwork] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        parts = [entry.get(k) for k in ("digest", "source", "source_mbid", "release")]
        if not all(isinstance(p, str) and p for p in parts):
            continue
        digest, source, source_mbid, release = (str(p) for p in parts)
        image_id = entry.get("image_id")
        found.append(
            BorrowedArtwork(
                digest=digest,
                source=source,
                source_mbid=source_mbid,
                release=release,
                image_id=image_id if isinstance(image_id, str) and image_id else None,
            )
        )
    return tuple(found)


def _candidate_to_dict(c: MatchCandidate) -> dict[str, Any]:
    out: dict[str, Any] = {
        "mb_release_id": c.mb_release_id,
        "confidence": c.confidence,
        "file_count": c.file_count,
        "track_count": c.track_count,
    }
    if c.track_comparisons:
        out["track_comparisons"] = [_comparison_to_dict(tc) for tc in c.track_comparisons]
    if c.proposed_at:
        out["proposed_at"] = _iso(c.proposed_at)
    if c.notes:
        out["notes"] = list(c.notes)
    if c.mistag_owned_url:
        out["mistag_owned_url"] = c.mistag_owned_url
    if c.mistag_owned_label:
        out["mistag_owned_label"] = c.mistag_owned_label
    if c.mistag_owned_disambig:
        out["mistag_owned_disambig"] = c.mistag_owned_disambig
    if c.mistag_tagged_mbid:
        out["mistag_tagged_mbid"] = c.mistag_tagged_mbid
    if c.mistag_tagged_label:
        out["mistag_tagged_label"] = c.mistag_tagged_label
    if c.mistag_tagged_disambig:
        out["mistag_tagged_disambig"] = c.mistag_tagged_disambig
    if c.mistag_release_group_mbid:
        out["mistag_release_group_mbid"] = c.mistag_release_group_mbid
    if c.unmatched_purchase:
        out["unmatched_purchase"] = True
    if c.found_by is not None:
        out["found_by"] = c.found_by.value
    return out


def _comparison_to_dict(tc: TrackComparison) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if tc.file_name is not None:
        out["file_name"] = tc.file_name
    if tc.file_duration_ms is not None:
        out["file_duration_ms"] = tc.file_duration_ms
    if tc.file_title is not None:
        out["file_title"] = tc.file_title
    if tc.mb_track_title is not None:
        out["mb_track_title"] = tc.mb_track_title
    if tc.mb_track_length_ms is not None:
        out["mb_track_length_ms"] = tc.mb_track_length_ms
    if tc.delta_ms is not None:
        out["delta_ms"] = tc.delta_ms
    return out


def _candidate_from_dict(d: dict[str, Any]) -> MatchCandidate:
    return MatchCandidate(
        mb_release_id=d["mb_release_id"],
        confidence=d["confidence"],
        file_count=int(d["file_count"]),
        track_count=int(d["track_count"]),
        track_comparisons=[
            TrackComparison(
                file_name=tc.get("file_name"),
                file_duration_ms=tc.get("file_duration_ms"),
                file_title=tc.get("file_title"),
                mb_track_title=tc.get("mb_track_title"),
                mb_track_length_ms=tc.get("mb_track_length_ms"),
                delta_ms=tc.get("delta_ms"),
            )
            for tc in d.get("track_comparisons", [])
        ],
        proposed_at=_parse_iso(d.get("proposed_at")),
        notes=list(d.get("notes", [])),
        mistag_owned_url=d.get("mistag_owned_url"),
        mistag_owned_label=d.get("mistag_owned_label"),
        mistag_owned_disambig=d.get("mistag_owned_disambig"),
        mistag_tagged_mbid=d.get("mistag_tagged_mbid"),
        mistag_tagged_label=d.get("mistag_tagged_label"),
        mistag_tagged_disambig=d.get("mistag_tagged_disambig"),
        mistag_release_group_mbid=d.get("mistag_release_group_mbid"),
        unmatched_purchase=bool(d.get("unmatched_purchase", False)),
        found_by=_found_by(d.get("found_by")),
    )


def _found_by(value: str | None) -> FoundBy | None:
    """A candidate's `found_by`, or None for one this build doesn't know.

    A sidecar written by a newer build may name a way of finding a release this
    one has never heard of. It is a description of the suggestion, never what
    the suggestion IS, so reading it as absent loses a phrase in History rather
    than the album (sidecar skill, rule 2)."""
    try:
        return FoundBy(value) if value is not None else None
    except ValueError:
        return None


def _from_dict(d: dict[str, Any], source_path: Path) -> Sidecar:
    sv = d.get("schema_version")
    if sv != CURRENT_SCHEMA_VERSION:
        raise UnsupportedSchemaVersionError(
            f"sidecar at {source_path} has schema_version={sv}, expected "
            f"{CURRENT_SCHEMA_VERSION}. Delete the sidecar and re-reconcile."
        )

    bandcamp = None
    if "bandcamp" in d:
        bd = d["bandcamp"]
        try:
            item_id_raw = bd.get("item_id")
            item_id = int(item_id_raw) if item_id_raw is not None else None
            cand_raw = bd.get("candidate_item_ids")
            candidate_item_ids = [int(x) for x in cand_raw] if cand_raw else None
            bandcamp = BandcampInfo(
                item_id=item_id,
                band_id=bd.get("band_id"),
                is_private=bool(bd.get("is_private", False)),
                candidate_item_ids=candidate_item_ids,
            )
        except (KeyError, TypeError, ValueError) as e:
            raise InvalidSidecarError(
                f"sidecar at {source_path} has malformed bandcamp block: {e}"
            ) from e

    candidate = None
    if "mb_match_candidate" in d:
        try:
            candidate = _candidate_from_dict(d["mb_match_candidate"])
        except (KeyError, TypeError, ValueError) as e:
            raise InvalidSidecarError(
                f"sidecar at {source_path} has malformed mb_match_candidate: {e}"
            ) from e

    mb_release_id = d.get("mb_release_id")
    temp_uid = d.get("temp_uid")
    if mb_release_id and temp_uid:
        raise InvalidSidecarError(
            f"sidecar at {source_path} has both mb_release_id and temp_uid "
            f"set; these are mutually exclusive."
        )

    raw_origin = d.get("origin_override")
    if raw_origin is not None and (
        not isinstance(raw_origin, str) or raw_origin not in {o.value for o in Origin}
    ):
        raise InvalidSidecarError(f"sidecar at {source_path} has invalid origin_override")

    dismissal = d.get("mismatch_dismissal")
    if dismissal is not None and (
        not isinstance(dismissal, dict)
        or not isinstance(dismissal.get("release"), str)
        or not dismissal["release"]
        or not isinstance(dismissal.get("evidence"), list)
        or not all(isinstance(e, str) for e in dismissal["evidence"])
    ):
        raise InvalidSidecarError(f"sidecar at {source_path} has invalid mismatch_dismissal")

    return Sidecar(
        schema_version=sv,
        origin_override=Origin(raw_origin) if raw_origin is not None else None,
        store_url=d.get("store_url"),
        bandcamp=bandcamp,
        downloaded_at=_parse_iso(d.get("downloaded_at")),
        bandcamp_downloaded=bool(d.get("bandcamp_downloaded", False)),
        added_at=_parse_iso(d.get("added_at")),
        mb_release_id=mb_release_id,
        temp_uid=temp_uid,
        mb_match_candidate=candidate,
        tagged_at=_parse_iso(d.get("tagged_at")),
        notes=d.get("notes"),
        purchase_unavailable=bool(d.get("purchase_unavailable", False)),
        tracks_unavailable=bool(d.get("tracks_unavailable", False)),
        included_pregaps=_included_pregaps_from(d.get("included_pregaps")),
        video_media=_int_tuple(d.get("video_media")),
        accepted_release_id=d.get("accepted_release_id") or None,
        mismatch_dismissal=MismatchDismissal(dismissal["release"], tuple(dismissal["evidence"]))
        if dismissal is not None
        else None,
        borrowed_artwork=_borrowed_from(d.get("borrowed_artwork")),
        artwork_watch=_artwork_watch_from(d.get("artwork_watch")),
        artwork_rejected=_artwork_rejected_from(d.get("artwork_rejected")),
        lrclib=_lrclib_from(d.get("lrclib")),
        kept_lyric_copies=_kept_lyric_copies(d.get("kept_lyric_copies")),
    )


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(s: str | None) -> datetime | None:
    if s is None:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    return datetime.fromisoformat(s)

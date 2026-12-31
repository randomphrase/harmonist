"""Durable, append-only event store (SQLite) behind the activity feed and audit log.

Both `activity.record()` and `audit.record()` append here, tagged by `source`
("activity" | "audit"), so what Harmonist did survives a restart — the point of
issue #33. The activity feed reads recent `source="activity"` rows directly (no
in-memory buffer): a bounded `ORDER BY id DESC LIMIT n` on an indexed table is
cheap, and dropping the ring buffer trims memory.

A *separate* store, not sidecar fields — consistent with sidecar-minimalism.

Thread-safe: the sync / reconcile / scan runners append from worker threads while
request handlers read. Synchronous callers share a locked connection; the artist
runtime and async provider caches own aiosqlite connections to the same database.
File-backed stores use WAL mode so a reader never blocks a writer at the SQLite level.

Until `init()` points it at a file (done once at app start), the store falls back to
an in-memory database so `record()` still works in unit tests and non-web contexts —
ephemeral, exactly like the old ring buffer.
"""

from __future__ import annotations

import contextvars
import json
import logging
import sqlite3
import threading
import uuid
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from .formats.owned import ARTWORK

log = logging.getLogger(__name__)


# Every failure logged from THIS module carries `_activity`, which tells the
# feed's log mirror (activity._ActivityLogHandler) not to turn it into a feed
# entry. Two reasons: writing "the store is broken" INTO the broken store is
# self-defeating, and the mirror's own append would fail and log again. The
# guard makes that terminate, but the pointless round trip is worth skipping.
_QUIET_MIRROR = {"_activity": True}


class StoreUnavailableError(RuntimeError):
    """A required store operation failed, rather than returning a legitimate result.

    Every read here used to swallow `sqlite3.Error` and return `[]` / `{}` /
    `None`, which the caller cannot tell from a genuine empty result. The album
    page then renders "Nothing recorded for this album yet" over a locked or
    corrupt database, stating as fact that Harmonist has never touched the album
    — at the moment the user is trying to find out what it did (#104).

    So reads raise this instead, and the routes turn it into a visible "history
    unavailable" rather than a confident lie. Bookmark changes also raise: their
    success is the action being requested. Incidental recording writes still log
    at ERROR and continue, so they cannot abort the operation being recorded.
    See the error-handling skill §1 and §5.
    """


class Source(StrEnum):
    """Which log a stored event belongs to. The feed shows ACTIVITY; AUDIT is the
    durable forensic trail (both share this store, distinguished by this column)."""

    ACTIVITY = "activity"
    AUDIT = "audit"


class Level(StrEnum):
    """Severity of a stored event — drives the status-pill colour and the mirrored
    log level. A str at heart (StrEnum), so it stores/compares as its value."""

    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


_LOCK = threading.Lock()
_conn: sqlite3.Connection | None = None
# A distinct, RAM-only database per initialization, shareable with aiosqlite.
# The memdb VFS has ordinary SQLite locking, without shared-cache table locks.
_database = f"file:/harmonist-{uuid.uuid4().hex}?vfs=memdb"
# Bumped by each init, for connections that outlive one (#1054).
_generation = 0

# Tables keyed by a file's path until the 25->26 migration. Releases up to 1.39.0
# still fill the first three in, and nothing here reads them but the move below.
_KEYED_BY_PATH = ("acoustid_cache", "acoustid_failures", "audio_gaps", "lyric_checks")

# Moves what those tables hold to the ones keyed by the version of the file. Part
# of the 25->26 migration, so as fixed as that is, and run again by `_migrate` on
# rows an older build wrote after someone went back to it.
#
# Several paths can have recorded the same version of a file, as when a folder
# was renamed and its album checked again. The newest answer stands, a failure
# only until something later answered, and a warning dismissed under any of them
# is dismissed.
_MOVE_FROM_PATHS = (
    """INSERT INTO audio_fingerprints (signature, fingerprint, duration, response, fetched_at)
        SELECT signature, fingerprint, duration, response, fetched_at
        FROM acoustid_cache WHERE true
        ON CONFLICT(signature) DO UPDATE SET
            fingerprint = excluded.fingerprint, duration = excluded.duration,
            response = excluded.response, fetched_at = excluded.fetched_at
        WHERE excluded.fetched_at > coalesce(audio_fingerprints.fetched_at, '')""",
    """INSERT INTO fingerprint_failures (signature, message, failed_at)
        SELECT signature, message, failed_at FROM acoustid_failures WHERE true
        ON CONFLICT(signature) DO UPDATE SET
            message = excluded.message, failed_at = excluded.failed_at
        WHERE excluded.failed_at > coalesce(fingerprint_failures.failed_at, '')""",
    """DELETE FROM fingerprint_failures WHERE failed_at < (
        SELECT fetched_at FROM audio_fingerprints
        WHERE audio_fingerprints.signature = fingerprint_failures.signature
    )""",
    """INSERT INTO decoding_gaps (signature, spans, muted)
        SELECT signature, spans, muted FROM audio_gaps WHERE true
        ON CONFLICT(signature) DO UPDATE SET muted = max(decoding_gaps.muted, excluded.muted)""",
    # A proposal held here names its track by a key that includes the folder, so
    # it couldn't be applied once that is renamed. LRCLIB is asked again instead.
    """INSERT INTO timing_checks (signature, checked_at, failed_at)
        SELECT signature, checked_at, failed_at FROM lyric_checks WHERE matches IS NULL
        ON CONFLICT(signature) DO UPDATE SET
            checked_at = excluded.checked_at, matches = NULL, failed_at = excluded.failed_at
        WHERE coalesce(excluded.failed_at, excluded.checked_at)
            > coalesce(timing_checks.failed_at, timing_checks.checked_at, '')""",
    *(f"DELETE FROM {table}" for table in _KEYED_BY_PATH),
)

# Forward-only schema migrations. Entry i takes the DB from version i to i+1. On
# open, every migration the file hasn't had is applied in order, so an
# `activity.db` created by an older Harmonist upgrades in place. RULES: never edit
# or reorder a shipped entry — a schema change is always a NEW appended migration,
# and one that does more than add raises OLDEST_USABLE. Keep each migration's
# statements idempotent-free (they run exactly once, tracked by `schema_version`).
# This is the responsible, dependency-free equivalent of Rails migrations for a
# small SQLite store.
_MIGRATIONS: tuple[tuple[str, ...], ...] = (
    # 0 -> 1: initial events table (durable activity + audit feed, issue #33).
    (
        """CREATE TABLE events (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            ts      TEXT NOT NULL,
            level   TEXT NOT NULL,
            source  TEXT NOT NULL,
            message TEXT NOT NULL
        )""",
        "CREATE INDEX idx_events_source_id ON events (source, id)",
    ),
    # 1 -> 2: per-album reference (an album's `Album.id`) so events can be filtered
    # by album — the foundation for per-album history (#14) and the gardener (#32).
    # Nullable: events not about one album (sync started, settings updated) have
    # none. Set on BOTH sources, so one query returns an album's activity + audit.
    (
        "ALTER TABLE events ADD COLUMN album_id TEXT",
        "CREATE INDEX idx_events_album_id ON events (album_id, id)",
    ),
    # 2 -> 3: human label for the album an event is about ("Artist — Title"),
    # frozen at write time (#65). An id alone is not enough to render history:
    # album ids MOVE (tagging drops the sidecar's temp_uid for the MBID; unlink
    # reverses it), so an older row's album_id often no longer resolves — and an
    # album can leave the library entirely. The label keeps the entry readable
    # regardless; the id is only used to decide whether to LINK it. Nullable:
    # events not about one album, and rows written before this migration, have
    # none. No index — it's display-only, never a query key.
    ("ALTER TABLE events ADD COLUMN album_label TEXT",),
    # 3 -> 4: album identity aliases (#33). Album ids MOVE: tagging drops the
    # sidecar's temp_uid in favour of the MBID, a re-match rewrites the MBID, an
    # unlink reverses it. Crucially the superseded id is ERASED from disk, so the
    # link between an album's past and present identity is observable ONLY at the
    # instant it changes — after that, nothing can reconstruct it. Recording the
    # pair keeps an album's history joinable across the flip (#14) and lets a
    # deep link written under the old id still resolve.
    # old_id is the PK: an id is superseded exactly once, so it maps forward to at
    # most one successor. new_id is indexed for the reverse walk (#14's union).
    (
        """CREATE TABLE album_aliases (
            old_id TEXT PRIMARY KEY,
            new_id TEXT NOT NULL,
            ts     TEXT NOT NULL
        )""",
        "CREATE INDEX idx_album_aliases_new_id ON album_aliases (new_id)",
    ),
    # 4 -> 5: correlation id tying one user-visible ACTION to every row it
    # produced — the activity entry AND the audit records underneath it (#84).
    # album_id (migration 1->2) joins at album granularity, which answers "what
    # happened to this album?" but not "what did THIS action do?" — the finer
    # question Revert (#32) must answer, since reverting the wrong change is
    # worse than not offering it. Nullable: bookkeeping outside any action
    # scope, and every row written before this migration, have none.
    (
        "ALTER TABLE events ADD COLUMN action_id TEXT",
        "CREATE INDEX idx_events_action_id ON events (action_id, id)",
    ),
    # 5 -> 6: per-field before/after detail for one tagged file (#86). A side
    # table rather than a column on `events`, because `events` is scanned on
    # every feed poll and SQLite stores rows contiguously — a multi-KB JSON
    # payload would inflate the pages the feed walks past even though the feed
    # never selects it. Here it costs the feed nothing and joins only when an
    # album page asks.
    #
    # ONE ROW PER FILE, not per album. An album-level field (label, barcode)
    # changes identically across every track, so it looks wasteful — but the
    # BEFORE values need not be identical: an album tagged unevenly over the
    # years is exactly why `compare.consensus` exists. Recording the album's
    # "before" once would have to pick one, and a revert would then write that
    # guess over the tracks it didn't come from. Aggregation to "album" vs
    # "all 18 tracks" happens at render time from `owned.Scope`, where being
    # approximate is free.
    #
    # event_id is the PK: it details exactly one `tag.track` audit row, which
    # also gives the join its index. `changes` is JSON {field: [before, after]},
    # keyed by `owned.Owned` values.
    #
    # FOUR WAYS TO NAME THE SAME TRACK, because each fails differently and this
    # table is append-only — a row cannot gain a better identifier later, and
    # which file carried which MusicBrainz identity is observable only at the
    # instant it is written (the same argument the 3->4 album_aliases migration
    # makes, one level down):
    #
    #   file       — breaks on a rename (#13 renames files deliberately)
    #   track_ref  — mb_release_track_id: breaks when re-matched to another release
    #   rec_ref    — mb_track_id (recording): usually survives that re-match, but
    #                can repeat within one release, so it can't identify alone
    #   position   — breaks on a renumber
    #
    # No two fail together. Only `file` has a reader today (the per-track
    # expansion displays it); the rest are what will let Revert (#32) find the
    # file a record belongs to, and without them every row written before that
    # lands would be permanently unrevertable. All nullable — a release where
    # MusicBrainz carries no track ids legitimately has neither ref.
    #
    # Identity lives in columns, not in `changes`: the JSON keys are the owned-
    # field vocabulary, and mixing identity into them would corrupt it.
    (
        """CREATE TABLE tag_changes (
            event_id  INTEGER PRIMARY KEY REFERENCES events (id),
            file      TEXT NOT NULL,
            track_ref TEXT,
            rec_ref   TEXT,
            position  TEXT,
            changes   TEXT NOT NULL
        )""",
    ),
    # 6 -> 7: cached MusicBrainz release payloads with a fetch timestamp (#127).
    # MusicBrainz rate-limits at one request per second, PER REQUEST rather than
    # per byte, so the only thing that saves the budget is not asking. The album
    # page's disk-vs-MB comparison wants a release on every view, and the
    # gardener (#32) wants one per album per pass; neither is affordable live.
    #
    # KEYED ON (mbid, inc), not mbid alone. Harmonist fetches releases with
    # different `inc=` parameters in different places — the full tracklist for
    # the tagger, `url-rels` alone for reconciliation — and those are different
    # payloads for the same release. Serving one to a caller expecting the other
    # is wrong data that still parses, which is worse than a miss. The composite
    # PK is also the lookup index, so no separate index is needed.
    #
    # `fetched_at` is load-bearing BEYOND the TTL, which is why it is a column
    # rather than an expiry stamp. It answers "how current is what I'm looking
    # at?" on the album page, which is the affordance that makes a cached
    # comparison honest — and it is the clock the gardener's incremental
    # scheduling reads to decide which albums are due. That last reader is what
    # dissolves the derived-state problem #32 had: the "when was this last
    # checked" fact lives here, keyed by MBID, and needs no sidecar field.
    #
    # `payload` is the response JSON as fetched. Stored whole rather than
    # normalised because the gardener's change detection compares it against a
    # fresh fetch, and a normalisation that dropped a field would make a real
    # MusicBrainz change invisible.
    (
        """CREATE TABLE mb_release_cache (
            mbid       TEXT NOT NULL,
            inc        TEXT NOT NULL,
            fetched_at TEXT NOT NULL,
            payload    TEXT NOT NULL,
            PRIMARY KEY (mbid, inc)
        )""",
    ),
    # 7 -> 8: updates the user has asked not to be shown again yet (#271).
    #
    # A BOOKMARK, NOT A DECISION, and the distinction is the whole design. An
    # earlier draft of this table stored a *dismissal* — the user rejecting a
    # particular set of changes — and it could not be keyed. Key a rejection to
    # the release version and any unrelated later edit invalidates it, so what
    # was rejected comes back attached to a change nobody has seen; key it to
    # the fields instead and it stops being a decision and becomes a local
    # override list ("never apply MusicBrainz's album title here"), which is a
    # permanent per-album exception to the canonical source this whole project
    # is built on (`docs/design/principles.md`). There is no third key, because a
    # divergence is not a thing — it is a diff between two moving sides, and
    # diffs merge and split.
    #
    # Ignoring is a different object and keys cleanly. It says *mute this album
    # until MusicBrainz moves*, because the answer to disliking what MusicBrainz
    # says is to go and edit MusicBrainz. So the version below is what the user
    # is waiting to see change, and an unrelated edit lapsing the ignore is the
    # FEATURE: something landed upstream, which may well be their own edit, and
    # nothing here can tell whether it was.
    #
    # HERE RATHER THAN IN THE SIDECAR. Ignoring fifty albums would otherwise be
    # fifty writes into the user's music directory, each an audited
    # `sidecar.update`, each invalidating a scan-cache entry and kicking the file
    # watcher's settle timer; and every new sidecar field needs a merge rule for
    # multi-directory albums (#197). None of this conflicts with review-gate item
    # 3: the album's STATE stays derived, and what is stored is a decision only
    # the user could have made.
    #
    # NOTHING ELSE IS STORED — not the diff, not its significance, not a label.
    # All of those are recomputed from the cached release (migration 6->7) plus
    # the files on disk, which costs no MusicBrainz request and cannot drift out
    # of step with what the album page shows.
    #
    # Keyed by `Album.id`, which for a linked album IS its release MBID
    # (`scanner._album_id`), so two copies of one release (#243) share a row
    # exactly as they already share a history and a URL.
    #
    # A row whose version MusicBrainz has moved past is inert rather than
    # deleted: it suppresses nothing, and ignoring again REPLACEs it. Collecting
    # them would be a scan of the table to save a few dozen bytes.
    #
    # No index. One row per ignored album — tens, not thousands.
    (
        """CREATE TABLE gardener_ignores (
            album_id        TEXT PRIMARY KEY,
            release_version TEXT NOT NULL,
            ignored_at      TEXT NOT NULL
        )""",
    ),
    # 8 -> 9: what the Cover Art Archive holds for a release, and when we asked
    # (#276).
    #
    # A cache of an ANSWER, not of an image. The listing carries no dimensions,
    # so "is theirs bigger than mine" costs a ranged read of the image itself —
    # a question worth asking once and remembering, rather than on every album
    # page view. What is kept is the measurement: how large their front cover
    # is, and how to fetch it when a re-tag decides it wins.
    #
    # `fetched_at` is load-bearing beyond caching: it is the "CAA checked N ago"
    # the album panel shows beside the MusicBrainz one, which is what makes a
    # stale answer visible and gives the user something to press. Same reasoning
    # as `mb_release_cache.fetched_at` (#127) — an answer served from a store
    # has to say how old it is.
    #
    # `etag` is what makes re-asking nearly free: coverartarchive.org serves one
    # on the listing and honours `If-None-Match` with a 304 and no body.
    #
    # NULLABLE image columns are the "CAA has nothing for this release" answer,
    # which is a real answer and the commonest one for a private Bandcamp
    # release. Storing it is what stops the next check asking again — the
    # timestamp says when we established it.
    #
    # No index: one row per release, looked up by primary key.
    (
        """CREATE TABLE caa_cache (
            mbid       TEXT PRIMARY KEY,
            fetched_at TEXT NOT NULL,
            etag       TEXT,
            image_url  TEXT,
            width      INTEGER,
            height     INTEGER,
            length     INTEGER,
            mime       TEXT
        )""",
    ),
    # 9 -> 10: WHICH listing the answer came from (#434).
    #
    # The archive attaches a cover to a release or to its release group, and
    # `cover_art` asks both — so an answer's etag belongs to one listing or the
    # other, and revalidating the wrong one would return a 304 for a resource
    # nobody asked about and quietly keep a stale measurement. The etag alone
    # cannot say which; this says it.
    #
    # It is also what lets the album page report a group-level cover as the
    # group's rather than this edition's, which is a real distinction to someone
    # choosing between editions.
    #
    # NULL on every row written before this, which reads as "release" — the only
    # listing that was ever asked.
    ("ALTER TABLE caa_cache ADD COLUMN source TEXT",),
    # 10 -> 11: the front a refresh replaced, and the current front's digest
    # (#886).
    #
    # A front that changes is an editor saying the old one was not the cover,
    # and an album carrying the old one should be offered the new one whatever
    # its size. Seeing that needs the old front after the refresh that retired
    # it, and the plan is rebuilt from the current answer each time — so the
    # change has to be stored, as a fact about the release. The digest is how
    # an album is matched against it exactly; the image cache's bytes may be
    # evicted long before the front changes, so it is kept as soon as known.
    # Without one, length and dimensions are the fallback fingerprint.
    #
    # All nullable: rows before this knew neither, and most releases never
    # change their front.
    (
        "ALTER TABLE caa_cache ADD COLUMN digest TEXT",
        "ALTER TABLE caa_cache ADD COLUMN replaced_url TEXT",
        "ALTER TABLE caa_cache ADD COLUMN replaced_digest TEXT",
        "ALTER TABLE caa_cache ADD COLUMN replaced_width INTEGER",
        "ALTER TABLE caa_cache ADD COLUMN replaced_height INTEGER",
        "ALTER TABLE caa_cache ADD COLUMN replaced_length INTEGER",
    ),
    # 11 -> 12: which images Harmonist squished to fit the image size limit,
    # and from what (#888).
    #
    # A squished copy is a different file from the image that was picked, so
    # everything that asks "does the album carry this image?" would answer no:
    # #886's match on a replaced front, a choice already honoured, a stand-in,
    # a watch's proposal. The pair is knowable only at the write; recorded here,
    # the copy answers as its original.
    #
    # Keyed by the squished image, not the album: one front squished into a
    # set's every disc is one row. Harmonist's record of its own act, so not
    # the sidecar (docs/design/storage.md). No index beyond the key: it's read
    # whole, once, into memory (`derived`).
    (
        """CREATE TABLE derived_images (
            digest   TEXT PRIMARY KEY,
            original TEXT NOT NULL
        )""",
    ),
    # 12 -> 13: what Harmonist writes into artist NFOs, and what MusicBrainz
    # said about the artist it wrote (#981).
    #
    # `artist_id` and `artist_label` are `album_id` and `album_label` for an
    # artist page: the artist an event is about, as the page key it had once the
    # event was over, and its name at the time. The feed links an entry by them,
    # and the artist page's History reads by `artist_id`.
    #
    # `nfo_changes` is `tag_changes` for one NFO: the fields one write changed,
    # as {field: [before, after]}, hanging off its `nfo.write` audit row. The
    # file is named relative to the library root, which is how Undo finds it.
    #
    # `key_before` is what stands in for an alias. An album's ID is the album's
    # alone, so its old ID can be aliased to its new one; an artist's MBID is
    # the artist's, not the file's, so undoing an identification can't alias
    # the MBID back to the file's path hash without sending every link to the
    # artist to that one file. So a write records the page key it moved the
    # file away from, and an artist's History is the writes that left a file at
    # its key (`artist_id`) or took one away from it (`key_before`). An old link
    # to a path hash is followed by the newest write away from it.
    (
        "ALTER TABLE events ADD COLUMN artist_id TEXT",
        "ALTER TABLE events ADD COLUMN artist_label TEXT",
        "CREATE INDEX idx_events_artist_id ON events (artist_id, id)",
        """CREATE TABLE nfo_changes (
            event_id   INTEGER PRIMARY KEY REFERENCES events (id),
            file       TEXT NOT NULL,
            key_before TEXT NOT NULL,
            changes    TEXT NOT NULL
        )""",
        "CREATE INDEX idx_nfo_changes_key_before ON nfo_changes (key_before)",
    ),
    # 13 -> 14: where a field an NFO write filled in came from (#1018), as
    # {field: {"url": ..., "revision": ...}}. A biography is Wikipedia's text,
    # so the artist page credits the article beside it while the file still
    # holds what was written. Kept with the write rather than per artist: it
    # names where this text came from, which MusicBrainz's link may have moved
    # on from since. NULL for a write that took nothing from elsewhere, and for
    # every write before this.
    ("ALTER TABLE nfo_changes ADD COLUMN sources TEXT",),
    # 14 -> 15: each artist's answer from MusicBrainz, and when it was read
    # (#1022). The artist page's "MB checked" is `fetched_at`, and why an
    # identified NFO has no biography is read from `payload`'s links and from
    # `biography`: what the last biography lookup found, as JSON
    # {"item", "languages", "status"}, NULL until one is made. Written whenever
    # Harmonist reads an artist and never served in place of reading it, so it
    # is a dated record of the last answer, not a cache a request falls back
    # on. #981 had a store like this and dropped it with the review it served;
    # this one has readers on the page, and is the baseline step 2's updater
    # compares a fresh read against.
    (
        """CREATE TABLE mb_artist_cache (
            mbid       TEXT PRIMARY KEY,
            fetched_at TEXT NOT NULL,
            payload    TEXT NOT NULL,
            biography  TEXT
        )""",
    ),
    # 15 -> 16: an artist's picture (#1020).
    #
    # `nfo_changes.picture` is the picture a write put beside the NFO, or the
    # one an Undo took away, as JSON {"file", "digest", "added", and where an
    # added one came from}. A picture is a file, not one of the NFO's elements,
    # so it isn't in `changes`, whose keys every reader takes for elements; but
    # it is part of the write that fetched it, so undoing a wrong
    # identification takes the wrong artist's picture with it. The digest is
    # what Undo and the artist page's credit check the file against, since a
    # picture replaced since isn't the one written. NULL for a write with no
    # picture, and for every write before this.
    #
    # `mb_artist_cache.picture` is what the last picture lookup found, as
    # `biography` is for the biography: JSON {"status", and "service" for a
    # failure or "item" for none found}, NULL until one is made. The artist
    # page reads it to say why an identified artist has no picture.
    (
        "ALTER TABLE nfo_changes ADD COLUMN picture TEXT",
        "ALTER TABLE mb_artist_cache ADD COLUMN picture TEXT",
    ),
    # 16 -> 17: artist updates the user has asked not to be shown again yet
    # (#1078), as `gardener_ignores` holds albums' (7 -> 8), and for the same
    # reasons: a bookmark against the answer the user is waiting to see change,
    # not a rejection of particular changes, kept here rather than in the
    # user's files, with nothing else about the update stored.
    #
    # Keyed by the artist's MBID, which is what every file identified as that
    # artist carries, so one bookmark mutes them all. `answer_version` names
    # the stored MusicBrainz answer alone (`artist_updates.answer_version`),
    # not the biography lookup kept beside it: Wikipedia's next revision isn't
    # MusicBrainz moving.
    #
    # A table of its own rather than rows in `gardener_ignores`, whose key is an
    # album's ID: sharing it would need a mark on every artist row that every
    # album reader filtered out. No index; tens of rows, not thousands.
    (
        """CREATE TABLE artist_ignores (
            mbid           TEXT PRIMARY KEY,
            answer_version TEXT NOT NULL,
            ignored_at     TEXT NOT NULL
        )""",
    ),
    # 17 -> 18: the NFO a write created (#1181), as the digest of the file it
    # wrote. Undo of such a write removes the file, where any other Undo edits
    # it, and only while it is still byte for byte what Harmonist wrote: the
    # fields alone can't say that, since a media server may have added its own
    # beside them. NULL for a write into a file that was already there, for an
    # Undo's, and for every write by an older build, none of which creates one.
    # Filling in a file Harmonist had only just created records the digest it
    # left too (#1186): the whole file is still Harmonist's.
    #
    # An older build given a row with it offers the Undo it knows, which empties
    # the fields and leaves the file, so it can still use the database.
    ("ALTER TABLE nfo_changes ADD COLUMN created TEXT",),
    # 18 -> 19: artists the user has chosen to leave without an NFO (#1186),
    # with the box beside Create NFO on their page. Kept here rather than in the
    # user's files, as the ignores are: it's Harmonist's own decision about
    # what to offer, and there's no file to keep it in.
    #
    # Keyed by the artist's MBID, which is what the NFO would carry. Only when
    # it was left, for the page that takes it back; unlike `artist_ignores`,
    # there's no answer to wait for, so it never lapses. No index; a row per
    # artist left, not per album.
    #
    # A table an older build never names, so it can still use the database.
    (
        """CREATE TABLE artists_left (
            mbid    TEXT PRIMARY KEY,
            left_at TEXT NOT NULL
        )""",
    ),
    # 19 -> 20: the purchases the user chose to Download (#1243), until a sync
    # takes them up. Download is the one purchase decision with no other home:
    # Match goes to the sidecar and `ignores.txt`, Don't download to
    # `ignores.txt`, and a Download held only in memory was forgotten by a
    # restart before the next sync, while Activity went on promising it.
    #
    # The purchase as its card listed it, so after a restart the Inbox lists it
    # again with its Undo, before any sync has seen it. All four NULL for a
    # re-download's, which has no card. No date: nothing would read it.
    #
    # A row ends when the approval does: undone, or taken up by a sync. No
    # index; a row per purchase waiting for a sync, not per purchase owned.
    #
    # A table an older build never names, so it can still use the database.
    (
        """CREATE TABLE approved_downloads (
            item_id INTEGER PRIMARY KEY,
            band    TEXT,
            title   TEXT,
            url     TEXT,
            fmt     TEXT
        )""",
    ),
    # A fingerprint survives an unsuccessful lookup. Only the observation is
    # stored, never a judgment about the current MusicBrainz assignment.
    # Older releases don't read or write this cache.
    (
        """CREATE TABLE acoustid_cache (
            path TEXT PRIMARY KEY,
            signature TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            duration INTEGER NOT NULL,
            response TEXT,
            fetched_at TEXT
        )""",
    ),
    # 21 -> 22: fingerprinting can fail before there is a cache row. Keep
    # the last safe error separately so a retry never destroys a dated answer.
    # Older releases never touch this table and can still use the database.
    (
        """CREATE TABLE acoustid_failures (
            path TEXT PRIMARY KEY,
            signature TEXT NOT NULL,
            message TEXT NOT NULL
        )""",
    ),
    # 22 -> 23: an unsuccessful check should not be retried on every pass
    # or restart. Undated errors from older builds are eligible for retry.
    ("ALTER TABLE acoustid_failures ADD COLUMN failed_at TEXT",),
    # 23 -> 24: evidence of rejected audio packets and the owner's choice
    # for that version of the file. Older builds never touch this table.
    (
        """CREATE TABLE audio_gaps (
            path TEXT PRIMARY KEY,
            signature TEXT NOT NULL,
            spans TEXT NOT NULL,
            muted INTEGER NOT NULL DEFAULT 0
        )""",
    ),
    # 24 -> 25. A disposable LRCLIB observation per file. Older builds ignore it.
    (
        """CREATE TABLE lyric_checks (
            path TEXT PRIMARY KEY,
            signature TEXT NOT NULL,
            checked_at TEXT,
            matches TEXT,
            failed_at TEXT
        )""",
        "CREATE INDEX lyric_matches ON lyric_checks(path) WHERE matches IS NOT NULL",
    ),
    # 25 -> 26: what is known about a file's audio and lyrics, by the version of
    # the file rather than by its path, which renaming a folder changes (#1425).
    # SQLite can't change a primary key in place, and 1.39.0 reads and writes the
    # tables this replaces, so they stay, emptied, for a build gone back to.
    #
    # `timing_checks.signature` also covers the release, track and choices the
    # answer depends on, so `file` holds the file's own version beside it. It is
    # NULL for a moved row, which never recorded it, until it is checked again.
    (
        """CREATE TABLE audio_fingerprints (
            signature TEXT PRIMARY KEY,
            fingerprint TEXT NOT NULL,
            duration INTEGER NOT NULL,
            response TEXT,
            fetched_at TEXT
        )""",
        """CREATE TABLE fingerprint_failures (
            signature TEXT PRIMARY KEY,
            message TEXT NOT NULL,
            failed_at TEXT
        )""",
        """CREATE TABLE decoding_gaps (
            signature TEXT PRIMARY KEY,
            spans TEXT NOT NULL,
            muted INTEGER NOT NULL DEFAULT 0
        )""",
        """CREATE TABLE timing_checks (
            signature TEXT PRIMARY KEY,
            file TEXT,
            checked_at TEXT,
            matches TEXT,
            failed_at TEXT
        )""",
        "CREATE INDEX timing_files ON timing_checks(file)",
        "CREATE INDEX timing_matches ON timing_checks(signature) WHERE matches IS NOT NULL",
        *_MOVE_FROM_PATHS,
    ),
    # 26 -> 27. One dismissal per artist, shared by all affected albums.
    # The key is the artist MBID. Only an unidentified NFO has no ID, so
    # its key is a hash of its library-relative path. Older builds ignore it.
    (
        """CREATE TABLE navidrome_ignores (
            artist_key TEXT PRIMARY KEY,
            evidence TEXT NOT NULL
        )""",
    ),
    # 27 -> 28. A user's choice for one exact folder/credit pair, and the two relative
    # paths and directory identity that let History offer a safe Undo (#1420).
    # Both are additive. Older writers can still append events without either.
    (
        """CREATE TABLE artist_folder_ignores (
            mbid TEXT PRIMARY KEY,
            evidence TEXT NOT NULL
        )""",
        """CREATE TABLE artist_folder_moves (
            event_id INTEGER PRIMARY KEY REFERENCES events(id),
            old_path TEXT NOT NULL,
            new_path TEXT NOT NULL,
            identity TEXT NOT NULL
        )""",
    ),
    # 28 -> 29. One move can cover several albums (#1430).
    # The paths are the before/after evidence for Undo, relative to the
    # library, never the keys. Older writers can still append events.
    (
        """CREATE TABLE album_folder_moves (
            event_id INTEGER NOT NULL REFERENCES events(id),
            album_id TEXT NOT NULL,
            old_path TEXT NOT NULL,
            new_path TEXT NOT NULL,
            identity TEXT NOT NULL,
            undo_of INTEGER REFERENCES events(id),
            PRIMARY KEY(event_id, album_id)
        )""",
        "CREATE INDEX album_move_undo ON album_folder_moves(undo_of)",
    ),
    # 29 -> 30: the address of the artist's image a write put in the NFO or
    # took out (#1433), as JSON {"before", "after", and "nfo" where nothing
    # else in the file changed}. The first two are its portrait `<thumb>`s, as
    # `nfo_writer.Portrait` has them; "nfo" is the file's digest before and after.
    #
    # History shows it, and Undo puts back what was there. Undo of an NFO that
    # Harmonist created also reads "nfo", to tell an address it added since
    # from someone else's edit. It isn't in `changes`, whose keys are all
    # taken for MusicBrainz's fields, nor in `picture`, which every reader
    # takes for a file put in the folder. An address can change without one.
    #
    # NULL for a write that left the address alone, and for every write by an
    # older build, which never reads this and can still use the database.
    ("ALTER TABLE nfo_changes ADD COLUMN thumb TEXT",),
)

SCHEMA_VERSION = len(_MIGRATIONS)  # the version this build expects/creates

#: The oldest schema whose build can still use a file at SCHEMA_VERSION (#1178).
#: It is what `user_version` is set to, since that is the number every release
#: checks before opening the file, so someone who goes back to an older Harmonist
#: keeps their history. A migration that only adds things leaves this alone. One
#: an older build couldn't work with raises it to its own version, and takes the
#: file away from everyone on those builds; they get the copy `_keep_copy` makes.
#:
#: 15 is 1.35.0's schema. Nothing lower would do: a release up to 1.36.0 applies
#: every migration between `user_version` and its own, so it can only use a file
#: stamped with exactly its own number. For the same reason 1.36.0 (17) can't
#: open one, and falls back to memory.
OLDEST_USABLE = 15


# The action currently in scope, if any. A ContextVar rather than a parameter
# because audit.record() is called from deep inside sidecar.py / bandcamp_hook.py,
# far from anything that knows which user action is running — threading an id
# through those signatures would touch every layer in between.
#
# Thread semantics are exactly what's wanted here, and are load-bearing:
#   * Starlette copies the context into its threadpool, so a scope opened in HTTP
#     middleware IS visible to a sync route handler.
#   * A plain threading.Thread does NOT inherit it, so the sync/reconcile runners
#     can't pick up a stale request's id. They open their own scope.
_current_action: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "harmonist_action_id", default=None
)


@contextmanager
def action() -> Iterator[str]:
    """Scope one user-visible action: every event appended inside it — the
    activity entry AND the audit records underneath — shares one `action_id`.

    Scope per OUTCOME, not per run: a sync downloading ten albums should open ten
    scopes, so each is separately revertible (#32), not one blob covering all ten.

    Nesting keeps the outermost id, so a helper that opens its own scope inside a
    request doesn't fragment that request's records.
    """
    existing = _current_action.get()
    if existing is not None:
        yield existing
        return
    action_id = uuid.uuid4().hex
    token = _current_action.set(action_id)
    try:
        yield action_id
    finally:
        _current_action.reset(token)


@contextmanager
def continued(action_id: str | None) -> Iterator[str]:
    """Finish on this thread an action a request began (#1053).

    A request that accepts a write and hands it to a background job ends before
    the write does, and the job starts with no action of its own. Continuing the
    request's keeps the outcome with whatever the request recorded, and the
    audit lines with both. With no id to continue, the job's own action is
    opened, as `action()` opens one.
    """
    if action_id is None:
        with action() as fresh:
            yield fresh
        return
    token = _current_action.set(action_id)
    try:
        yield action_id
    finally:
        _current_action.reset(token)


@contextmanager
def outside_action() -> Iterator[None]:
    """Record something that happened during an action but isn't part of its
    outcome, such as an update the artist page's ↻ reads (#1072). It changed
    nothing, so there's nothing to correlate or revert, and History hangs a
    write's changes off the Activity entry sharing its action: inside the
    action, the observation could take the write's row."""
    token = _current_action.set(None)
    try:
        yield
    finally:
        _current_action.reset(token)


def current_action() -> str | None:
    """The action id in scope, or None outside one."""
    return _current_action.get()


#: The columns every event query selects, in the order `event_from_row` unpacks them.
#: One definition rather than four copies of the same list: the id was added
#: for #86's history join, and adding it to three of four call sites would have
#: been an unpleasant way to find out which one was missed.
_EVENT_COLUMNS = (
    "id, ts, level, source, message, album_id, album_label, action_id, artist_id, artist_label"
)


@dataclass(frozen=True)
class StoredEvent:
    #: This row's id. Load-bearing for #86: the per-field tag detail is keyed by
    #: it, so the album page joins its history rows to their detail in one query
    #: rather than parsing the audit message text back apart.
    id: int
    ts: datetime
    level: Level
    source: Source
    message: str
    album_id: str | None = None
    # Display label for `album_id`'s album, frozen at write time (#65) — ids move,
    # so this is what keeps an old entry readable after its link goes stale.
    album_label: str | None = None
    # The action that produced this row — shared with every other row from the
    # same user-visible outcome (#84). None outside an action scope.
    action_id: str | None = None
    # The artist page this row is about, and the artist's name when it was
    # written: `album_id` and `album_label` for artists (#981).
    artist_id: str | None = None
    artist_label: str | None = None


def event_from_row(row: tuple[Any, ...] | sqlite3.Row) -> StoredEvent:
    """One `_EVENT_COLUMNS` row as a StoredEvent."""
    row_id, ts, level, src, msg, album_id, label, action_id, artist_id, artist_label = row
    return StoredEvent(
        id=int(row_id),
        ts=datetime.fromisoformat(ts),
        level=Level(level),
        source=Source(src),
        message=msg,
        album_id=album_id,
        album_label=label,
        action_id=action_id,
        artist_id=artist_id,
        artist_label=artist_label,
    )


def _migrate(conn: sqlite3.Connection) -> None:
    """Bring `conn` up to SCHEMA_VERSION by applying pending forward migrations.
    Each step (its DDL + both version numbers) commits atomically. Refuses a DB
    this build can't use, so a downgrade never writes a schema it can't honour.

    The file carries two numbers (#1178): how many migrations it has had, in
    `schema_version`, and the oldest schema whose build can use it, in
    `user_version`. They part where a migration only adds things."""
    (stamped,) = conn.execute("PRAGMA user_version").fetchone()
    if stamped > SCHEMA_VERSION:
        raise RuntimeError(
            f"activity.db needs schema v{stamped}, newer than this build supports "
            f"(v{SCHEMA_VERSION}) — refusing to open it"
        )
    recorded = _recorded_version(conn)
    if recorded is None or recorded < stamped:
        # Last migrated by a release up to 1.36.0, which kept one number, how
        # many migrations it had applied, and kept it in `user_version`. Such a
        # release can also have carried on where a later build's upgrade failed,
        # leaving that build's record behind.
        applied, usable = stamped, min(stamped, OLDEST_USABLE)
    else:
        applied, usable = recorded, stamped

    if 0 < stamped < min(SCHEMA_VERSION, OLDEST_USABLE):
        _keep_copy(conn, stamped)
    if (recorded, stamped) != (applied, usable):
        with _transaction(conn):
            conn.execute("CREATE TABLE IF NOT EXISTS schema_version (applied INTEGER NOT NULL)")
            _stamp(conn, applied, usable)
    for target in range(applied, SCHEMA_VERSION):
        with _transaction(conn):
            for stmt in _MIGRATIONS[target]:
                conn.execute(stmt)
            _stamp(conn, target + 1, min(target + 1, OLDEST_USABLE))
    # A build gone back to since the 25->26 migration records checks, and
    # warnings dismissed, by path again (#1425).
    if any(conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() for table in _KEYED_BY_PATH):
        with _transaction(conn):
            for stmt in _MOVE_FROM_PATHS:
                conn.execute(stmt)


def _recorded_version(conn: sqlite3.Connection) -> int | None:
    """How many migrations the file says it has had, or None if it doesn't say."""
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'"
    ).fetchone():
        return None
    row = conn.execute("SELECT applied FROM schema_version").fetchone()
    return int(row[0]) if row else None


def _stamp(conn: sqlite3.Connection, applied: int, usable: int) -> None:
    conn.execute("DELETE FROM schema_version")
    conn.execute("INSERT INTO schema_version (applied) VALUES (?)", (applied,))
    # PRAGMA can't take a bind param; `usable` is a controlled int.
    conn.execute(f"PRAGMA user_version = {usable}")


@contextmanager
def _transaction(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN")
    try:
        yield
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _keep_copy(conn: sqlite3.Connection, schema: int) -> None:
    """Keep the file as it is before an upgrade the builds that use it now can't
    follow, beside it as `activity.db.schema-N`: what someone going back to one
    of them puts in its place (#1178).

    Named for the schema, so an upgrade that stops part-way and is tried again
    doesn't replace the copy of where it began. Incidental to the upgrade, so a
    failure is reported and the upgrade goes on: refusing it would cost the
    history this is meant to protect."""
    (_, _, file) = conn.execute("PRAGMA database_list").fetchone()
    copy = Path(f"{file}.schema-{schema}")
    partial = Path(f"{copy}.partial")
    try:
        partial.unlink(missing_ok=True)
        with closing(sqlite3.connect(partial)) as target:
            conn.backup(target)
        partial.replace(copy)
    except OSError, sqlite3.Error:
        log.exception(
            "activity store: could not keep %s, a copy of the history from before this "
            "upgrade — upgrading without it, so the version upgraded from can't be gone "
            "back to with its history",
            copy,
        )
        # Moot if this fails too: the next attempt clears it first.
        with suppress(OSError):
            partial.unlink(missing_ok=True)
    else:
        log.info("activity store: kept the history from before this upgrade as %s", copy)


def _open(db: str) -> sqlite3.Connection:
    # autocommit (isolation_level=None) so single appends persist immediately and
    # _migrate can drive its own BEGIN/COMMIT explicitly.
    conn = sqlite3.connect(db, uri=True, check_same_thread=False, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    _migrate(conn)
    return conn


def init_memory() -> None:
    """Use a throwaway in-memory store, touching no file. For demo mode: demo
    sandboxes the music dir but shares the real config dir, so opening the
    on-disk DB there would append demo events to the user's genuine history —
    the same reason demo never writes to the configured music_dir."""
    global _conn, _database, _generation
    database = f"file:/harmonist-{uuid.uuid4().hex}?vfs=memdb"
    conn = _open(database)
    with _LOCK:
        old, _conn = _conn, conn
        _database = database
        _generation += 1
        _close_quietly(old)


def _close_quietly(conn: sqlite3.Connection | None) -> None:
    if conn is None:
        return
    try:
        conn.close()
    except sqlite3.Error:
        pass


def init(db_path: Path | str) -> None:
    """Point the store at a file (call once at app start): create the parent dir,
    open the DB, and run migrations. Replaces any prior connection. If the DB can't
    be opened/migrated (e.g. a newer schema after a downgrade), degrade to an
    in-memory store and log loudly — the app still starts, just without durable
    history — rather than crash or corrupt the file."""
    global _conn, _database, _generation
    if str(db_path) == ":memory:":
        init_memory()
        return
    try:
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        # An absolute path cannot be mistaken for a SQLite file: URI.
        database = str(path.absolute())
        conn = _open(database)
    except Exception:
        log.exception(
            "activity store: could not open %s — falling back to in-memory (history "
            "will not persist)",
            db_path,
        )
        database = f"file:/harmonist-{uuid.uuid4().hex}?vfs=memdb"
        conn = _open(database)
    with _LOCK:
        old, _conn = _conn, conn
        _database = database
        _generation += 1
        _close_quietly(old)


def _ensure() -> sqlite3.Connection:
    """Return the shared connection; caller must hold _LOCK through its use."""
    global _conn
    if _conn is None:
        # No app has initialised a file-backed store — fall back to an ephemeral
        # in-memory DB so record() never fails (matches the old ring buffer).
        _conn = _open(_database)
    return _conn


def persistent() -> bool:
    """A fallback in-memory history cannot protect a permanent replacement."""
    return not _database.startswith("file:")


def generation() -> int:
    """How many times the store has been replaced. A new file at the old one's
    path is a new store, as after Reset demo keeping history, so a path can't
    say whether a connection is stale. Reading one module global needs no lock,
    so the event loop can ask without waiting on a synchronous writer."""
    return _generation


def open_async_connection() -> sqlite3.Connection:
    """Connect on aiosqlite's worker to the already-initialized store (#1045).

    Initialization owns migrations and downgrade fallback. Using its actual
    target keeps async observations in that same store even in demo mode or after
    a failed disk open. Each async owner drains and closes its own connection,
    and reconnects when Reset demo replaces the store under a running app;
    it never owns the synchronous connection.
    """
    with _LOCK:
        _ensure()
        return sqlite3.connect(_database, uri=True, isolation_level=None)


EVENT_INSERT = (
    "INSERT INTO events "
    "(ts, level, source, message, album_id, album_label, action_id, artist_id, artist_label) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


@dataclass(frozen=True)
class EventWrite:
    """An event's evidence, frozen before waiting for database admission."""

    message: str
    level: Level
    source: Source
    album_id: str | None = None
    album_label: str | None = None
    artist_id: str | None = None
    artist_label: str | None = None
    ts: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    action_id: str | None = field(default_factory=current_action)

    def values(self) -> tuple[str | None, ...]:
        return (
            self.ts,
            self.level.value,
            self.source.value,
            self.message.strip(),
            self.album_id,
            self.album_label,
            self.action_id,
            self.artist_id,
            self.artist_label,
        )


# Only the metadata writer knows it preserved the audio, so it alone names the
# version whose evidence this is. OR REPLACE: a check can have recorded the file
# as just written before its evidence got here, which knows of no dismissal.
AUDIO_RETAG = (
    "UPDATE OR REPLACE audio_fingerprints SET signature = ? WHERE signature = ?",
    "UPDATE OR REPLACE fingerprint_failures SET signature = ? WHERE signature = ?",
    "UPDATE OR REPLACE decoding_gaps SET signature = ? WHERE signature = ?",
)


def retag_audio(path: Path, before: str, after: str) -> None:
    """Carry the evidence and its retry date together across an in-place write
    of `path`, which only a failure here needs to name."""
    from . import background

    values = (after, before)
    try:
        if jobs := background.current():
            jobs.sync(lambda: jobs.store.retag_audio(values), completing=True)
        else:
            with _LOCK, _transaction(conn := _ensure()):
                for statement in AUDIO_RETAG:
                    conn.execute(statement, values)
    except sqlite3.Error:
        # A cache miss can cost another decode. It must never lose the
        # successful tag write's audit record or prevent undo.
        log.exception("Could not retain AcoustID evidence for %s", path, extra=_QUIET_MIRROR)


def append(
    *,
    message: str,
    level: Level,
    source: Source,
    album_id: str | None = None,
    album_label: str | None = None,
    artist_id: str | None = None,
    artist_label: str | None = None,
) -> int | None:
    """Append one event, returning its row id — or None when nothing was written.

    `album_id` (an album's `Album.id`) ties the event to an
    album so per-album history spans both sources; None when it isn't about one
    album. `album_label` is that album's human name, stored alongside because the
    id can stop resolving later (see the 2->3 migration). `artist_id` and
    `artist_label` do the same for an artist page (see the 12->13 migration).
    Best-effort: a failure here (e.g. a teardown race in tests) must never
    crash the caller or the logging path.

    The row id exists so a caller can attach structured detail to the row it
    just wrote (`record_tag_changes`, #86). None is therefore not just "nothing
    happened" — it means there is no row to hang detail off, and the caller must
    not treat the write as having succeeded.
    """
    message = (message or "").strip()
    if not message:
        return None
    event = EventWrite(message, level, source, album_id, album_label, artist_id, artist_label)
    # Import at the boundary: Jobs owns the async store, which also imports this
    # module for the shared schema and representation. Standalone tools retain
    # their synchronous connection; application workers join owned completion.
    from . import background

    if jobs := background.current():
        return jobs.sync(lambda: jobs.store.events.append(event), completing=True)
    try:
        with _LOCK:
            conn = _ensure()
            cur = conn.execute(EVENT_INSERT, event.values())
            conn.commit()
            return int(cur.lastrowid) if cur.lastrowid else None
    except sqlite3.Error:
        # ERROR, not debug: this is the single sink for BOTH activity and audit,
        # so a dropped row here can be the only record that Harmonist rewrote the
        # user's tags. The audit log's whole value is "if it isn't here, it didn't
        # happen" — dropping rows quietly makes every remaining row untrustworthy
        # (skill §5). Still swallowed: recording must not abort what it records.
        #
        # `extra={"_activity": True}` is load-bearing — it stops the feed's log
        # mirror re-entering record() and looping (activity._ActivityLogHandler).
        log.exception("activity_store append failed", extra=_QUIET_MIRROR)
    return None


@dataclass(frozen=True)
class TagChanges:
    """One file's per-field before/after detail, and four ways to find that file
    again (see the 5->6 migration for why four)."""

    file: str
    changes: dict[str, Any]
    track_ref: str | None = None
    rec_ref: str | None = None
    position: str | None = None


TAG_CHANGE_INSERT = (
    "INSERT INTO tag_changes "
    "(event_id, file, track_ref, rec_ref, position, changes) VALUES (?, ?, ?, ?, ?, ?)"
)


@dataclass(frozen=True)
class TagChangeWrite:
    """Serialized Undo evidence, captured before waiting for storage."""

    event_id: int
    file: str
    changes: str
    track_ref: str | None
    rec_ref: str | None
    position: str | None

    def values(self) -> tuple[int | str | None, ...]:
        return (self.event_id, self.file, self.track_ref, self.rec_ref, self.position, self.changes)


def record_tag_changes(
    event_id: int,
    *,
    file: str,
    changes: Mapping[str, object],
    track_ref: str | None = None,
    rec_ref: str | None = None,
    position: str | None = None,
) -> bool:
    """Attach one file's per-field before/after detail to the `tag.track` row
    `event_id` (#86).

    `changes` is `{owned_field: [before, after]}` and must be non-empty — a file
    whose tags didn't change writes no audit row at all, so there is nothing for
    a diff to hang off. Values are whatever the field holds: a string, None for
    absent, or a list for the multi-valued fields (`artists`, `isrcs`).

    The three refs identify the file as it stands *after* the write, which is
    what a later revert has to match against.

    Returns whether the detail was kept. Ordinary tag recording follows a
    completed write. Lyrics also use this private detail for a backup before
    replacing text, so they must be able to refuse if storage failed.
    """
    if not changes:
        return False
    detail = TagChangeWrite(
        event_id,
        file,
        json.dumps(changes, ensure_ascii=False, sort_keys=True),
        track_ref,
        rec_ref,
        position,
    )
    from . import background

    if jobs := background.current():
        return jobs.sync(lambda: jobs.store.events.record_tag_changes(detail), completing=True)
    try:
        with _LOCK:
            conn = _ensure()
            conn.execute(TAG_CHANGE_INSERT, detail.values())
            conn.commit()
        return True
    except sqlite3.Error:
        log.exception("activity_store record_tag_changes failed", extra=_QUIET_MIRROR)
        return False


def tag_changes_query(event_ids: Sequence[int]) -> str:
    """Fetch the detail for a whole history page together."""
    placeholders = ",".join("?" * len(event_ids))
    return (
        "SELECT event_id, file, track_ref, rec_ref, position, changes "
        f"FROM tag_changes WHERE event_id IN ({placeholders})"
    )


def tag_changes_for(event_ids: Sequence[int]) -> dict[int, TagChanges]:
    """The stored detail for `event_ids`, keyed by event id.

    Takes the ids in one call rather than one query per row: an album's history
    can carry a `tag.track` row per file per tagging, and the page renders them
    together. Rows with no detail — every event that isn't a tagged file — are
    simply absent from the result.

    A payload that won't parse is skipped with a warning rather than raised: the
    records are permanent and unversioned, so one malformed row from a future or
    corrupted write must not take a whole album page down with it.
    """
    if not event_ids:
        return {}
    try:
        with _LOCK:
            conn = _ensure()
            rows = conn.execute(
                tag_changes_query(event_ids),
                list(event_ids),
            ).fetchall()
    except sqlite3.Error:
        log.exception("activity_store tag_changes_for failed", extra=_QUIET_MIRROR)
        return {}
    return tag_changes_from_rows(rows)


def tag_changes_from_rows(rows: Iterable[Sequence[Any]]) -> dict[int, TagChanges]:
    """Decode stored detail for synchronous inspection and async History/Undo."""
    out: dict[int, TagChanges] = {}
    for event_id, file, track_ref, rec_ref, position, payload in rows:
        try:
            parsed = json.loads(payload)
        except TypeError, ValueError:
            # Async readers must not re-enter synchronous SQLite via log mirroring.
            log.warning(
                "tag_changes row %s has unreadable JSON — skipping", event_id, extra=_QUIET_MIRROR
            )
            continue
        if isinstance(parsed, dict):
            out[int(event_id)] = TagChanges(
                file=str(file),
                changes=parsed,
                track_ref=track_ref,
                rec_ref=rec_ref,
                position=position,
            )
    return out


@dataclass(frozen=True)
class NfoChanges:
    """One NFO write's per-field before/after, the file it went into, relative
    to the library root, and the page key the write moved the file away from
    (see the 12->13 migration), and where any field it filled in came from (see
    the 13->14 migration). A source records the Wikidata item too since #1074,
    as `item`, which says when MusicBrainz has linked the artist to another."""

    file: str
    key_before: str
    changes: dict[str, list[str | None]]
    sources: dict[str, dict[str, str]] = field(default_factory=dict)
    #: The picture the write put beside the file or took away (#1020), as the
    #: 15->16 migration describes it, or None.
    picture: dict[str, Any] | None = None
    #: The digest of the file the write created (#1181), or that it left by
    #: filling in one Harmonist had only just created (#1186): either way the
    #: whole file is Harmonist's. None for a write into any other.
    created: str | None = None
    #: The change of the image's address in the file (#1433), as the 29->30
    #: migration describes it, or None.
    thumb: dict[str, Any] | None = None


NFO_CHANGE_INSERT = (
    "INSERT INTO nfo_changes "
    "(event_id, file, key_before, changes, sources, picture, created, thumb) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
)


@dataclass(frozen=True)
class NfoChangeWrite:
    """An NFO write's serialized fields, attribution and picture evidence."""

    event_id: int
    file: str
    key_before: str
    changes: str
    sources: str | None
    picture: str | None
    created: str | None = None
    thumb: str | None = None

    def values(self) -> tuple[int | str | None, ...]:
        return (
            self.event_id,
            self.file,
            self.key_before,
            self.changes,
            self.sources,
            self.picture,
            self.created,
            self.thumb,
        )


def record_nfo_changes(
    event_id: int,
    *,
    file: str,
    key_before: str,
    changes: Mapping[str, Sequence[str | None]],
    sources: Mapping[str, Mapping[str, str]] | None = None,
    picture: Mapping[str, Any] | None = None,
    created: str | None = None,
    thumb: Mapping[str, Any] | None = None,
) -> bool:
    """Attach one NFO write's per-field before/after to its `nfo.write` audit
    row `event_id` (#981), with where any field came from (#1018), the
    picture it put beside the file or took away (#1020), the digest of a
    file it created (#1181), and the change of its image's address (#1433).

    The file has already changed. Return whether its Undo detail was saved,
    so the write can report a partial outcome instead of claiming success.
    """
    if not changes and not picture and not thumb:
        return True
    detail = NfoChangeWrite(
        event_id,
        file,
        key_before,
        json.dumps(
            {name: list(pair) for name, pair in changes.items()},
            ensure_ascii=False,
            sort_keys=True,
        ),
        json.dumps(
            {name: dict(source) for name, source in sources.items()},
            ensure_ascii=False,
            sort_keys=True,
        )
        if sources
        else None,
        json.dumps(dict(picture), ensure_ascii=False, sort_keys=True) if picture else None,
        created,
        json.dumps(dict(thumb), ensure_ascii=False, sort_keys=True) if thumb else None,
    )
    from . import background

    if jobs := background.current():
        return jobs.sync(lambda: jobs.store.events.record_nfo_changes(detail), completing=True)
    try:
        with _LOCK:
            conn = _ensure()
            conn.execute(NFO_CHANGE_INSERT, detail.values())
            conn.commit()
        return True
    except sqlite3.Error:
        log.exception("activity_store record_nfo_changes failed", extra=_QUIET_MIRROR)
        return False


def nfo_changes_query(event_ids: Sequence[int]) -> str:
    placeholders = ",".join("?" * len(event_ids))
    return (
        "SELECT event_id, file, key_before, changes, sources, picture, created, thumb "
        f"FROM nfo_changes WHERE event_id IN ({placeholders})"
    )


def nfo_changes_for(event_ids: Sequence[int]) -> dict[int, NfoChanges]:
    """The stored NFO write detail for `event_ids`, keyed by event id.

    Raises `StoreUnavailableError` rather than returning `{}`: the artist page
    offers Undo from what this returns, so a read failure must say "unavailable"
    rather than show a History whose writes look as if they changed nothing.
    A row that won't parse is skipped, as in `tag_changes_for`.
    """
    if not event_ids:
        return {}
    try:
        with _LOCK:
            conn = _ensure()
            rows = conn.execute(
                nfo_changes_query(event_ids),
                list(event_ids),
            ).fetchall()
    except sqlite3.Error as exc:
        log.exception("activity_store nfo_changes_for failed", extra=_QUIET_MIRROR)
        raise StoreUnavailableError("could not read the artist NFO changes") from exc
    return nfo_changes_from_rows(rows)


def nfo_changes_from_rows(rows: Iterable[Sequence[Any]]) -> dict[int, NfoChanges]:
    """One representation for synchronous history and async provenance reads."""
    out: dict[int, NfoChanges] = {}
    for event_id, file, key_before, payload, sourced, pictured, created, thumb in rows:
        try:
            parsed = json.loads(payload)
        except TypeError, ValueError:
            # Also decoded by async readers: a read diagnostic must not write
            # synchronously through the Activity mirror, or recur on every poll.
            log.warning(
                "nfo_changes row %s has unreadable JSON — skipping", event_id, extra=_QUIET_MIRROR
            )
            continue
        if isinstance(parsed, dict):
            out[int(event_id)] = NfoChanges(
                file=str(file),
                key_before=str(key_before),
                changes={str(k): list(v) for k, v in parsed.items() if isinstance(v, list)},
                sources=_nfo_sources(event_id, sourced),
                picture=_nfo_picture(event_id, pictured),
                created=str(created) if created else None,
                thumb=_nfo_thumb(event_id, thumb),
            )
    return out


def _nfo_thumb(event_id: int, stored: str | None) -> dict[str, Any] | None:
    """A write's change of address as stored (#1433). One that won't read costs
    that address's History line and Undo and nothing else, so it is skipped
    and said."""
    if stored is None:
        return None
    try:
        parsed = json.loads(stored)
        for side in ("before", "after"):
            for portrait in parsed[side]:
                if not (
                    isinstance(portrait["after"], int)
                    and isinstance(portrait["xml"], str)
                    and isinstance(portrait["address"], str)
                ):
                    raise TypeError(side)
        if "nfo" in parsed:
            before, after = parsed["nfo"]
            if not (isinstance(before, str) and isinstance(after, str)):
                raise TypeError("nfo")
    except KeyError, TypeError, ValueError:
        log.warning(
            "nfo_changes row %s has an unreadable image address — skipping it",
            event_id,
            extra=_QUIET_MIRROR,
        )
        return None
    return dict(parsed)


def _nfo_picture(event_id: int, pictured: str | None) -> dict[str, Any] | None:
    """A write's picture as stored. One that won't parse costs that picture's
    History line, credit and Undo, not the write's fields, so it is skipped
    and said."""
    if pictured is None:
        return None
    try:
        parsed = json.loads(pictured)
    except ValueError:
        log.warning(
            "nfo_changes row %s has an unreadable picture — skipping it",
            event_id,
            extra=_QUIET_MIRROR,
        )
        return None
    if not isinstance(parsed, dict) or not parsed.get("file") or not parsed.get("digest"):
        log.warning(
            "nfo_changes row %s has an incomplete picture — skipping it",
            event_id,
            extra=_QUIET_MIRROR,
        )
        return None
    return parsed


def _nfo_sources(event_id: int, sourced: str | None) -> dict[str, dict[str, str]]:
    """A write's sources as stored. One that won't parse costs the credit on the
    page, not the write's History or its Undo, so it is skipped and said."""
    if sourced is None:
        return {}
    try:
        parsed = json.loads(sourced)
    except ValueError:
        log.warning(
            "nfo_changes row %s has unreadable sources — skipping them",
            event_id,
            extra=_QUIET_MIRROR,
        )
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {
        str(name): {str(k): str(v) for k, v in source.items()}
        for name, source in parsed.items()
        if isinstance(source, dict)
    }


ARTIST_HISTORY_SELECT = (
    f"SELECT {_EVENT_COLUMNS} FROM events WHERE artist_id = ? OR action_id IN ("
    "SELECT e.action_id FROM nfo_changes n JOIN events e ON e.id = n.event_id "
    "WHERE n.key_before = ? AND e.action_id IS NOT NULL"
    ") ORDER BY id DESC LIMIT ?"
)


def artist_history(key: str, limit: int = 200) -> list[StoredEvent]:
    """Everything recorded about one artist page, newest first (#981).

    The rows recorded under `key`, and every row of an action whose NFO write
    moved a file away from it: identifying a file takes it off its path-hash
    page, and undoing that takes it off the artist's. Both pages show the write.

    Raises `StoreUnavailableError`, as `album_history` does, so the page can say
    "unavailable" rather than "nothing recorded".
    """
    try:
        with _LOCK:
            conn = _ensure()
            rows = conn.execute(ARTIST_HISTORY_SELECT, (key, key, limit)).fetchall()
    except sqlite3.Error as exc:
        log.exception("activity_store artist_history(%s) failed", key, extra=_QUIET_MIRROR)
        raise StoreUnavailableError("could not read this artist's history") from exc
    return [event_from_row(row) for row in rows]


ARTIST_SUCCESSOR_SELECT = (
    "SELECT e.artist_id FROM nfo_changes n JOIN events e ON e.id = n.event_id "
    "WHERE n.key_before = ? AND e.artist_id IS NOT NULL "
    "ORDER BY n.event_id DESC LIMIT 1"
)


def artist_successors(key: str, *, max_hops: int = 20) -> list[str]:
    """The page keys a file left `key` for, newest write first at each step.

    What an old link to an artist page follows once nothing is listed under it:
    the file identified from a path-hash page is now under its MBID. Returned
    as the chain rather than its end, because a later write can move a file
    back to a key it once had, and the caller wants the first key still listed.

    Raises `StoreUnavailableError`: an empty chain sends the caller on to a
    404, which a store failure must not turn into.
    """
    chain: list[str] = []
    seen = {key}
    current = key
    try:
        with _LOCK:
            conn = _ensure()
            for _ in range(max_hops):
                row = conn.execute(ARTIST_SUCCESSOR_SELECT, (current,)).fetchone()
                if row is None or row[0] in seen:
                    break
                current = str(row[0])
                seen.add(current)
                chain.append(current)
    except sqlite3.Error as exc:
        log.exception("activity_store artist_successors(%s) failed", key, extra=_QUIET_MIRROR)
        raise StoreUnavailableError("could not follow this artist page's history") from exc
    return chain


def recent_query(
    limit: int = 100,
    *,
    source: Source | None = None,
    album_id: str | None = None,
    offset: int = 0,
) -> tuple[str, list[object]]:
    """The same event selection for synchronous and owned asynchronous readers."""
    q = f"SELECT {_EVENT_COLUMNS} FROM events"
    where: list[str] = []
    args: list[object] = []
    if source is not None:
        where.append("source = ?")
        args.append(source.value)
    if album_id is not None:
        where.append("album_id = ?")
        args.append(album_id)
    if where:
        q += " WHERE " + " AND ".join(where)
    q += " ORDER BY id DESC LIMIT ? OFFSET ?"
    args.append(limit)
    args.append(max(0, offset))
    return q, args


def recent(
    limit: int = 100,
    *,
    source: Source | None = None,
    album_id: str | None = None,
    offset: int = 0,
) -> list[StoredEvent]:
    """Most-recent-first events, optionally filtered by source and/or album.
    Filtering by `album_id` alone returns that album's whole history — activity
    AND audit.

    `offset` pages backwards through history. Callers wanting to know whether
    more exist should ask for `limit + 1` and check the length rather than
    issuing a COUNT: this table grows without bound and is re-read every couple
    of seconds, so a full count per page would be the expensive part."""
    q, args = recent_query(limit, source=source, album_id=album_id, offset=offset)
    try:
        with _LOCK:
            conn = _ensure()
            rows = conn.execute(q, args).fetchall()
    except sqlite3.Error as exc:
        log.exception(
            "activity_store recent() failed — the feed cannot be read", extra=_QUIET_MIRROR
        )
        raise StoreUnavailableError("could not read the activity store") from exc
    return [event_from_row(row) for row in rows]


# The feed keeps the append-only store's MAX/count token. The async owner adds
# its connection generation so a replacement database cannot reuse that token.
EVENT_VERSION_SELECT = "SELECT MAX(id), COUNT(*) FROM events"


#: The audit type written when the scanner first meets an album (#107). Also
#: serves as the "have we met?" marker — see `already_discovered`.
DISCOVERY_EVENT = "album.discovered"


@dataclass(frozen=True)
class ArtworkBackup:
    """One artwork change on one album, and the images it replaced.

    The unit is the ALBUM ACTION, not the file: a compilation whose four
    per-track covers are overwritten in one go is one thing the user would undo,
    History offers it as one row, and retention counts it once (#408, #492).

    `event_id` is the NEWEST event of that action — an anchor for ordering
    rather than an identity, since an action writes one event per file.
    """

    album_id: str
    event_id: int
    digests: frozenset[str]


#: The search for `"replaced"` only spares reading every image ever filled in:
#: what a row it finds really replaced is read from its JSON.
ARTWORK_BACKUPS_SELECT = (
    "SELECT e.album_id, c.event_id, e.action_id, c.changes, NULL "
    "FROM tag_changes c JOIN events e ON e.id = c.event_id "
    "WHERE e.album_id IS NOT NULL "
    "UNION ALL "
    "SELECT e.artist_id, n.event_id, e.action_id, NULL, n.picture "
    "FROM nfo_changes n JOIN events e ON e.id = n.event_id "
    "WHERE e.artist_id IS NOT NULL AND instr(n.picture, '\"replaced\"') "
    "ORDER BY 2 DESC"
)


def artwork_backups() -> list[ArtworkBackup]:
    """Every tagging that replaced artwork, and every write that replaced an
    artist's image (#1400), newest first. An artist's are counted as an
    album's are, under the artist page the write was recorded for.

    Facts, not policy: how many an album keeps is `artwork_store`'s decision.
    This answers only "which images were replaced by which tagging, on which
    album", which is the same question `_restorable_anchors` asks per album — so
    retention protects exactly what the UI offers an Undo for, rather than a
    second opinion about it that could disagree.

    Grouped by ACTION, because both `events` and `tag_changes` hold a row per
    FILE: one artwork change writes a `tag.track` event for every file it wrote,
    and all of them are the one thing the user would undo. Grouping by event
    counted them separately, so a ten-track album spent an entire five-change
    allowance on a single action — protecting the first few of its own
    before-images, and dropping every earlier action of that album at the same
    moment (#492). `tag_history.group_by_action` groups History the same way, by
    the same id, which is what keeps the promise and the offer in step.

    Rows with NO action id are each their own unit. That is the honest reading
    of a record written before actions were correlated (#84): nothing says which
    of them belonged together, and collapsing them per album would protect an
    album's whole history under one slot — the opposite mistake, and one that
    would hold images the store is entitled to spend.

    Keyed by album AND action, so an action that somehow spanned two albums is
    still counted once against each. The promise is per album.

    Album id is the one stored on the event, NOT resolved through the alias
    chain. That is correct here and worth stating: an album re-identified since
    the tagging has its old id on these rows and its new one today, and both
    sets are still its own backups — they are protected under whichever id they
    were written with, so a re-identification cannot orphan them.
    """
    from . import background

    if jobs := background.current():
        try:
            # Only a write keeping what it's about to replace asks this, and
            # an accepted write, an album's or an artist's, is drained by
            # `close()` before the store is.
            rows = jobs.sync(jobs.store.artwork_backup_rows, completing=True)
        except StoreUnavailableError:
            # Already logged by the async reader. Preserve retention's existing
            # oldest-first fallback: a broken read must not disable the cap.
            return []
    else:
        try:
            with _LOCK:
                rows = _ensure().execute(ARTWORK_BACKUPS_SELECT).fetchall()
        except sqlite3.Error:
            log.exception("activity_store artwork_backups failed", extra=_QUIET_MIRROR)
            return []

    # Parsing the whole library's History can be substantial. Stay in this
    # caller's bounded file worker after the owned SQL operation has finished.
    #: (album id, action) -> the action's newest event, and every image it
    #: replaced. Rows arrive newest first, so the first event seen for a unit is
    #: the one that orders it.
    by_unit: dict[tuple[str, str], tuple[int, set[str]]] = {}
    order: list[tuple[str, str]] = []
    for album_id, event_id, action_id, payload, pictured in rows:
        replaced = (
            [digest for _file, digest in replaced_pictures(_nfo_picture(event_id, pictured))]
            if payload is None
            else _replaced_artwork(event_id, payload)
        )
        if not replaced:
            continue
        # The `event:` prefix cannot collide with an action id, which is a uuid4
        # hex — so a record from before correlation stands alone rather than
        # joining whatever action happens to be keyed nearby.
        unit = (str(album_id), str(action_id) if action_id else f"event:{int(event_id)}")
        if unit not in by_unit:
            by_unit[unit] = (int(event_id), set())
            order.append(unit)
        by_unit[unit][1].update(replaced)
    return [
        ArtworkBackup(album_id=u[0], event_id=by_unit[u][0], digests=frozenset(by_unit[u][1]))
        for u in order
    ]


def _replaced_artwork(event_id: int, payload: str) -> list[str]:
    """The digest of the image one file's tagging replaced, if it replaced one."""
    try:
        parsed = json.loads(payload)
    except ValueError:
        log.warning("tag_changes row %s has unreadable JSON — skipping", event_id)
        return []
    pair = parsed.get(ARTWORK) if isinstance(parsed, dict) else None
    # `[before, after]`, and only a real `before` is a backup: a track that
    # GAINED art it never had has nothing kept for it — its Undo takes the
    # image off rather than putting anything back (#471).
    if not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[0], str):
        return []
    # Nor is an image a rename kept where it was (#907): nothing was kept.
    return [pair[0]] if pair[0] and pair[0] != pair[1] else []


def replaced_pictures(picture: Mapping[str, Any] | None) -> list[tuple[str, str]]:
    """What a recorded artist's image took the place of (#1400), as the name
    and digest of each file that had been there, the one shown first."""
    listed = (picture or {}).get("replaced")
    return [
        (str(one["file"]), str(one["digest"]))
        for one in (listed if isinstance(listed, list) else [])
        if isinstance(one, dict) and one.get("file") and one.get("digest")
    ]


@dataclass(frozen=True)
class ReplacedFront:
    """The front a later answer replaced (#886): what an album may still carry
    after the archive changed its mind.

    `digest` when the old image's bytes were in hand; otherwise `length` and
    the dimensions are the fingerprint the plan falls back to.
    """

    image_url: str
    digest: str | None = None
    width: int | None = None
    height: int | None = None
    length: int | None = None


@dataclass(frozen=True)
class CachedCoverArt:
    """What the Cover Art Archive said about one release, and when (#276).

    `image_url` is None when the archive has nothing for the release — a real
    answer, and the commonest one for a private Bandcamp release. The timestamp
    is what makes it usable: it says when that was established, so the check is
    not repeated on every album page view and the user can see how old it is.
    """

    fetched_at: datetime
    etag: str | None = None
    image_url: str | None = None
    width: int | None = None
    height: int | None = None
    length: int | None = None
    mime: str | None = None
    #: Which listing answered: "release" or "release-group" (#434). None on rows
    #: written before that existed, which can only have been the release.
    source: str | None = None
    #: The front's content digest, when Harmonist has held its bytes (#886).
    #: Kept because the image cache may evict them before the front changes.
    digest: str | None = None
    #: The front the most recent change replaced, until the next change (#886).
    replaced: ReplacedFront | None = None

    @property
    def from_release_group(self) -> bool:
        """Whether this cover belongs to the release GROUP rather than to this
        edition — worth saying to someone choosing between editions."""
        return self.source == "release-group"

    @property
    def has_art(self) -> bool:
        return self.image_url is not None


COVER_ART_COLUMNS = (
    "fetched_at, etag, image_url, width, height, length, mime, source, "
    "digest, replaced_url, replaced_digest, replaced_width, replaced_height, "
    "replaced_length"
)
COVER_ART_SELECT = f"SELECT {COVER_ART_COLUMNS} FROM caa_cache WHERE mbid = ?"
COVER_ART_UPSERT = (
    "INSERT OR REPLACE INTO caa_cache "
    "(mbid, fetched_at, etag, image_url, width, height, length, mime, source, "
    "digest, replaced_url, replaced_digest, replaced_width, replaced_height, "
    "replaced_length) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


def cached_cover_art(mbid: str) -> CachedCoverArt | None:
    """The stored Cover Art Archive answer for `mbid`, or None if never asked.

    Swallows a store failure and returns None, like `cached_release` and for the
    same reason: a miss has a perfect fallback, which is to go and ask. Raising
    would turn a degraded cache into a broken album page.
    """
    try:
        with _LOCK:
            conn = _ensure()
            row = conn.execute(COVER_ART_SELECT, (mbid,)).fetchone()
    except sqlite3.Error:
        log.exception("activity_store cached_cover_art failed", extra=_QUIET_MIRROR)
        return None
    return cover_art_from_row(row)


def cover_art_from_row(row: tuple[Any, ...] | sqlite3.Row | None) -> CachedCoverArt | None:
    """One representation for synchronous and aiosqlite cache readers."""
    if row is None:
        return None
    (
        fetched_at,
        etag,
        image_url,
        width,
        height,
        length,
        mime,
        source,
        digest,
        replaced_url,
        replaced_digest,
        replaced_width,
        replaced_height,
        replaced_length,
    ) = row
    replaced = (
        ReplacedFront(
            image_url=replaced_url,
            digest=replaced_digest,
            width=replaced_width,
            height=replaced_height,
            length=replaced_length,
        )
        if replaced_url is not None
        else None
    )
    return CachedCoverArt(
        fetched_at=datetime.fromisoformat(fetched_at),
        etag=etag,
        image_url=image_url,
        width=width,
        height=height,
        length=length,
        mime=mime,
        source=source,
        digest=digest,
        replaced=replaced,
    )


def store_cover_art(mbid: str, answer: CachedCoverArt) -> None:
    """Remember what the archive said. REPLACEs, so re-asking overwrites —
    which is why the caller carries `replaced` forward (`caa_cache.front`)."""
    try:
        with _LOCK:
            conn = _ensure()
            conn.execute(COVER_ART_UPSERT, cover_art_parameters(mbid, answer))
            conn.commit()
    except sqlite3.Error:
        log.exception("activity_store store_cover_art failed", extra=_QUIET_MIRROR)


def cover_art_parameters(mbid: str, answer: CachedCoverArt) -> tuple[Any, ...]:
    replaced = answer.replaced
    return (
        mbid,
        answer.fetched_at.isoformat(),
        answer.etag,
        answer.image_url,
        answer.width,
        answer.height,
        answer.length,
        answer.mime,
        answer.source,
        answer.digest,
        replaced.image_url if replaced else None,
        replaced.digest if replaced else None,
        replaced.width if replaced else None,
        replaced.height if replaced else None,
        replaced.length if replaced else None,
    )


def already_discovered(album_ids: list[str]) -> set[str]:
    """Which of `album_ids` already have a discovery record.

    The record IS the ledger, so there is no separate table to keep in step: an
    album has been met iff a row says so. That only works because a sidecar-less
    album's id is now derived from its path and so is stable across restarts
    (#114) — with the old per-process UUIDs this question was unanswerable.

    One indexed query per scan regardless of library size; the scan runs
    constantly, so a per-album lookup would be the expensive part.
    """
    if not album_ids:
        return set()
    placeholders = ",".join("?" * len(album_ids))
    q = (
        f"SELECT DISTINCT album_id FROM events WHERE album_id IN ({placeholders}) "
        "AND source = ? AND message LIKE ?"
    )
    try:
        with _LOCK:
            conn = _ensure()
            rows = conn.execute(
                q, [*album_ids, Source.AUDIT.value, f"{DISCOVERY_EVENT} %"]
            ).fetchall()
    except sqlite3.Error as exc:
        log.exception("activity_store already_discovered() failed", extra=_QUIET_MIRROR)
        raise StoreUnavailableError("could not read the discovery records") from exc
    return {r[0] for r in rows}


def audit_by_action_query(action_ids: list[str]) -> str:
    """Select a page's technical detail together, in recording order."""
    placeholders = ",".join("?" * len(action_ids))
    return (
        f"SELECT {_EVENT_COLUMNS} "
        f"FROM events WHERE source = ? AND action_id IN ({placeholders}) ORDER BY id"
    )


def audit_by_action_from_rows(
    rows: Iterable[tuple[Any, ...] | sqlite3.Row],
) -> dict[str, list[StoredEvent]]:
    """Group a detail query without either reader losing event attribution."""
    out: dict[str, list[StoredEvent]] = {}
    for row in rows:
        event = event_from_row(row)
        # The WHERE clause matched a supplied action ID, so it cannot be None.
        assert event.action_id is not None
        out.setdefault(event.action_id, []).append(event)
    return out


def audit_by_action(action_ids: list[str]) -> dict[str, list[StoredEvent]]:
    """Audit rows for each of `action_ids`, grouped — the "what changed" detail
    under an activity entry (#84).

    Takes a LIST and returns the whole grouping in ONE query: the feed renders up
    to 100 entries and re-polls every couple of seconds, so a per-entry lookup
    would be an N+1 against a table that grows without bound.
    """
    if not action_ids:
        return {}
    q = audit_by_action_query(action_ids)
    try:
        with _LOCK:
            conn = _ensure()
            rows = conn.execute(q, [Source.AUDIT.value, *action_ids]).fetchall()
    except sqlite3.Error as exc:
        log.exception("activity_store audit_by_action() failed", extra=_QUIET_MIRROR)
        raise StoreUnavailableError("could not read the audit detail") from exc
    return audit_by_action_from_rows(rows)


# Rows outside any action have no outcome to hang off. Bound them by the oldest
# outcome on this page so an ancient orphan cannot surface on page one forever.
UNSCOPED_AUDIT_SELECT = (
    f"SELECT {_EVENT_COLUMNS} "
    "FROM events WHERE source = ? AND action_id IS NULL AND ts >= ? "
    "ORDER BY id DESC LIMIT ?"
)


ALIAS_INSERT = "INSERT OR REPLACE INTO album_aliases (old_id, new_id, ts) VALUES (?, ?, ?)"
ALIAS_FAILURE = (
    "record_alias failed — %s -> %s; this album's history "
    "before the change is now unreachable and old links to it will 404"
)


@dataclass(frozen=True)
class AliasWrite:
    """The writer's observed identity transition and time, captured before admission."""

    old_id: str
    new_id: str
    ts: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def values(self) -> tuple[str, str, str]:
        return self.old_id, self.new_id, self.ts


def record_alias(old_id: str, new_id: str) -> None:
    """Remember that `old_id` became `new_id` (#33).

    Called at the moment an album's identity changes, which is the only time the
    pair is knowable — the superseded id is erased from the sidecar, so this is
    not reconstructible after the fact. Best-effort: identity changes must not
    fail because the log is unavailable.

    Idempotent via REPLACE: re-writing the same sidecar re-asserts the same pair
    rather than erroring on the primary key.
    """
    if not old_id or not new_id or old_id == new_id:
        return
    alias = AliasWrite(old_id, new_id)
    from . import background

    if jobs := background.current():
        jobs.sync(lambda: jobs.store.events.record_alias(alias), completing=True)
        return
    try:
        with _LOCK:
            conn = _ensure()
            conn.execute(ALIAS_INSERT, alias.values())
            conn.commit()
    except sqlite3.Error:
        # ERROR and unrecoverable: this insert is the ONLY moment the old->new
        # pair is knowable (the superseded id is erased from the sidecar straight
        # afterwards), so losing it orphans the album's entire pre-tag history and
        # 404s every deep link written under the old id, permanently. Still
        # swallowed — an identity change must not fail because the log is down.
        log.exception(
            "activity_store " + ALIAS_FAILURE,
            old_id,
            new_id,
            extra=_QUIET_MIRROR,
        )


def resolve_alias(album_id: str, *, max_hops: int = 20) -> str | None:
    """Follow the alias chain forward to the album's CURRENT id, or None if this
    id was never superseded.

    Walks transitively (temp_uid -> mbid -> corrected mbid). `max_hops` and the
    seen-set bound the walk: a cycle would otherwise spin forever, and while the
    schema shouldn't permit one, a log is not worth hanging a request over.

    Raises `StoreUnavailableError` rather than returning None on a read failure:
    None here means "never superseded", which sends the only caller on to a 404
    — so one transient DB error would tell the user an album that is sitting on
    disk, intact, does not exist (#104, skill §1).
    """
    seen = {album_id}
    current = album_id
    try:
        with _LOCK:
            conn = _ensure()
            for _ in range(max_hops):
                row = conn.execute(
                    "SELECT new_id FROM album_aliases WHERE old_id = ?", (current,)
                ).fetchone()
                if row is None or row[0] in seen:
                    break
                current = row[0]
                seen.add(current)
    except sqlite3.Error as exc:
        log.exception("activity_store resolve_alias(%s) failed", album_id, extra=_QUIET_MIRROR)
        raise StoreUnavailableError("could not follow the album alias chain") from exc
    return None if current == album_id else current


def album_history_query(ids: Sequence[str]) -> str:
    """Select events for the resolved identity chain, retaining pagination order."""
    placeholders = ",".join("?" * len(ids))
    return (
        f"SELECT {_EVENT_COLUMNS} "
        f"FROM events WHERE album_id IN ({placeholders}) "
        "ORDER BY id DESC LIMIT ? OFFSET ?"
    )


def history_with_actions_query(ids: Sequence[str]) -> str:
    """Keep the change and its backups together across the History page boundary.

    The latest 200 events can end halfway through one or more interleaved
    actions. Only include earlier records of the same album and action.
    """
    return f"""
        WITH page AS ({album_history_query(ids)})
        SELECT * FROM page
        UNION ALL
        SELECT {_EVENT_COLUMNS} FROM events AS earlier
        WHERE earlier.id < (SELECT min(id) FROM page)
          AND (earlier.action_id, earlier.album_id) IN
              (SELECT action_id, album_id FROM page WHERE action_id IS NOT NULL)
        ORDER BY id DESC
    """


def alias_ancestors_query(frontier: Sequence[str]) -> str:
    """One breadth-first step towards the album's older identities."""
    placeholders = ",".join("?" * len(frontier))
    return f"SELECT old_id FROM album_aliases WHERE new_id IN ({placeholders})"


def album_history(
    album_id: str, limit: int = 200, *, offset: int = 0, also: Sequence[str] = ()
) -> list[StoredEvent]:
    """Everything recorded about one album — activity AND audit — newest first.

    Unions over the album's ALIAS CHAIN, which is the whole point: an album's
    records are spread across every id it has ever had. Tagging replaces a
    sidecar's temp_uid with the MBID, so querying the current id alone silently
    drops the album's entire pre-tag history — the records most likely to explain
    how it got into its current state.

    This is the consumer the alias capture (#73) was built for.

    `also` names further ids the album's records may sit under, with their own
    chains: the copies of a release that is on disk twice have ids of their own,
    while every writer still derives its id from the sidecar and so records
    under the release (`Album.shared_history_ids`, #424).
    """
    ids: list[str] = []
    for known in dict.fromkeys([album_id, *also]):
        for i in [known, *_alias_ancestors(known)]:
            if i not in ids:
                ids.append(i)
    q = album_history_query(ids)
    # Deliberately NOT swallowed: an empty list here renders as "Nothing recorded
    # for this album yet", so hiding a read failure would have the page state, as
    # fact, that Harmonist has never touched the album — at the moment the user is
    # trying to find out what it did. Raised as StoreUnavailableError so the route
    # can say "history unavailable" instead. See the error-handling skill §1.
    try:
        with _LOCK:
            conn = _ensure()
            rows = conn.execute(q, [*ids, limit, max(0, offset)]).fetchall()
    except sqlite3.Error as exc:
        log.exception("activity_store album_history(%s) failed", album_id, extra=_QUIET_MIRROR)
        raise StoreUnavailableError("could not read this album's history") from exc
    return [event_from_row(row) for row in rows]


def _alias_ancestors(album_id: str, *, max_hops: int = 20) -> list[str]:
    """Every id this album used to have, walking the alias chain BACKWARDS.

    `resolve_alias` walks forward (old -> current) to rescue a stale link; this
    walks the other way (current -> everything it superseded) to gather history.
    Breadth-first, because an id can have several predecessors — an album
    re-matched twice leaves two supplanted ids pointing at the same current one.

    Bounded by `max_hops` and a seen-set: a cycle would otherwise spin, and a log
    query is not worth hanging a request over.
    """
    found: list[str] = []
    seen = {album_id}
    frontier = [album_id]
    # Not swallowed: a partial chain silently narrows the history to a subset of
    # the album's ids, which looks exactly like a complete answer — and the old
    # code discarded the ids it HAD already walked on the way out. Propagate to
    # album_history's caller instead. See the error-handling skill §1.
    try:
        with _LOCK:
            conn = _ensure()
            for _ in range(max_hops):
                if not frontier:
                    break
                rows = conn.execute(
                    alias_ancestors_query(frontier),
                    frontier,
                ).fetchall()
                frontier = [r[0] for r in rows if r[0] not in seen]
                seen.update(frontier)
                found.extend(frontier)
    except sqlite3.Error as exc:
        log.exception("activity_store _alias_ancestors(%s) failed", album_id, extra=_QUIET_MIRROR)
        raise StoreUnavailableError("could not read this album's identity history") from exc
    return found


@dataclass(frozen=True)
class CachedRelease:
    """One cached MusicBrainz payload and when it was read (#127)."""

    payload: dict[str, Any]
    fetched_at: datetime


RELEASE_SELECT = "SELECT payload, fetched_at FROM mb_release_cache WHERE mbid = ? AND inc = ?"
RELEASE_UPSERT = (
    "INSERT OR REPLACE INTO mb_release_cache (mbid, inc, fetched_at, payload) VALUES (?, ?, ?, ?)"
)


def cached_release(mbid: str, inc: str) -> CachedRelease | None:
    """The cached payload for this (release, includes) pair, or None if there
    isn't one.

    **None means "not cached", never "MusicBrainz has no such release".** The
    only caller is `mb_cache`, which answers a None by fetching — so a miss
    costs a request and is always safe. That is why this read SWALLOWS a store
    failure and returns None instead of raising `StoreUnavailableError` the way
    the history reads do: the two are different questions. A failed history read
    has no truthful fallback, so the page must say "unavailable"; a failed cache
    read has a perfect one, which is to go and ask MusicBrainz. Raising here
    would turn a degraded cache into a broken album page.

    Loud anyway. A cache that never reads back is invisible — every request still
    succeeds, and the only symptom is the rate-limited budget quietly being spent
    at full price, which is the thing this table exists to stop.
    """
    try:
        with _LOCK:
            conn = _ensure()
            row = conn.execute(RELEASE_SELECT, (mbid, inc)).fetchone()
    except sqlite3.Error:
        log.exception(
            "activity_store cached_release(%s) failed — falling back to a live "
            "MusicBrainz request; the call budget is being spent unnecessarily",
            mbid,
            extra=_QUIET_MIRROR,
        )
        return None
    return release_from_row(mbid, row)


def release_from_row(mbid: str, row: tuple[Any, ...] | sqlite3.Row | None) -> CachedRelease | None:
    """Decode a cache answer with the same loud fallback for either connection."""
    if row is None:
        return None
    blob, stamp = row
    try:
        payload = json.loads(blob)
        fetched_at = datetime.fromisoformat(stamp)
    except ValueError, TypeError:
        # A row that cannot be parsed is a row that cannot be served. Same
        # answer as a miss — go and ask — rather than handing the tagger half a
        # release. `store_release` will overwrite it on the way back.
        log.exception(
            "activity_store cached_release(%s) holds an unreadable row — re-fetching",
            mbid,
            extra=_QUIET_MIRROR,
        )
        return None
    if not isinstance(payload, dict):
        return None
    return CachedRelease(payload=payload, fetched_at=fetched_at)


def store_release(
    mbid: str, inc: str, payload: Mapping[str, Any], *, generation: int | None = None
) -> None:
    """Remember a freshly fetched MusicBrainz payload under (mbid, inc).

    Best-effort, like every write here: a cache that cannot be written must not
    fail the fetch it was meant to make cheaper.

    REPLACE rather than INSERT, so a re-fetch refreshes both the payload and the
    clock in one statement. That is also what makes the gardener's detector
    work: it compares a fresh fetch against the stored row and then overwrites
    it, so the row is always "what MusicBrainz last said", not "what it said
    first".
    """
    try:
        blob = json.dumps(payload, sort_keys=True)
    except TypeError, ValueError:
        log.exception(
            "activity_store store_release(%s) could not serialise the payload",
            mbid,
            extra=_QUIET_MIRROR,
        )
        return
    try:
        with _LOCK:
            if generation is not None and generation != _generation:
                return
            conn = _ensure()
            conn.execute(RELEASE_UPSERT, (mbid, inc, datetime.now(UTC).isoformat(), blob))
            conn.commit()
    except sqlite3.Error:
        log.exception(
            "activity_store store_release(%s) failed — the next read will re-fetch",
            mbid,
            extra=_QUIET_MIRROR,
        )


@dataclass(frozen=True)
class CachedArtist:
    """An artist's last answer from MusicBrainz, when it was read, and what the
    last biography lookup (#1022) and picture lookup (#1020) for it found.

    `biography` is the JSON the 14->15 migration describes, and since #1074
    holds a biography found as well, as `text`, `url` and `revision`: what an
    update offers and Apply writes, without asking Wikipedia again. An older
    build reads only the keys it knows. `picture` likewise gained `at`, when
    the lookup was made (#1303)."""

    payload: dict[str, Any]
    fetched_at: datetime
    biography: dict[str, Any] | None
    picture: dict[str, Any] | None = None


ARTIST_SELECT = "SELECT payload, fetched_at, biography, picture FROM mb_artist_cache WHERE mbid = ?"


def cached_artist(mbid: str) -> CachedArtist | None:
    """The stored answer for the artist `mbid`, or None if it was never read.

    Raises `StoreUnavailableError` rather than returning None, unlike
    `cached_release`: nothing here falls back on asking MusicBrainz, and the
    page would read a None as "not yet checked" for an artist checked
    yesterday. A row that can't be parsed is reported and read as never read,
    since the next read replaces it.
    """
    try:
        with _LOCK:
            conn = _ensure()
            row = conn.execute(ARTIST_SELECT, (mbid,)).fetchone()
    except sqlite3.Error as exc:
        log.exception("activity_store cached_artist(%s) failed", mbid, extra=_QUIET_MIRROR)
        raise StoreUnavailableError("could not read the stored artist") from exc
    return artist_from_row(mbid, row)


def artist_from_row(mbid: str, row: Sequence[Any] | None) -> CachedArtist | None:
    """Decode a stored artist identically for sync and async readers."""
    if row is None:
        return None
    blob, stamp, lookup, pictured = row
    try:
        payload = json.loads(blob)
        fetched_at = datetime.fromisoformat(stamp)
        biography = json.loads(lookup) if lookup is not None else None
        picture = json.loads(pictured) if pictured is not None else None
    except ValueError, TypeError:
        log.warning(
            "mb_artist_cache row %s is unreadable — reading it as never read",
            mbid,
            extra=_QUIET_MIRROR,
        )
        return None
    if not isinstance(payload, dict):
        return None
    return CachedArtist(
        payload=payload,
        fetched_at=fetched_at,
        biography=biography if isinstance(biography, dict) else None,
        picture=picture if isinstance(picture, dict) else None,
    )


ARTIST_UPSERT = (
    "INSERT INTO mb_artist_cache (mbid, fetched_at, payload) VALUES (?, ?, ?) "
    "ON CONFLICT (mbid) DO UPDATE SET "
    "fetched_at = excluded.fetched_at, payload = excluded.payload"
)
ARTIST_BIOGRAPHY_UPDATE = "UPDATE mb_artist_cache SET biography = ? WHERE mbid = ?"
ARTIST_PICTURE_UPDATE = "UPDATE mb_artist_cache SET picture = ? WHERE mbid = ?"


def store_artist(mbid: str, payload: Mapping[str, Any]) -> None:
    """Keep a freshly read MusicBrainz artist, and when it was read (#1022).

    What the last biography lookup found is kept as it was: it says which
    Wikidata item it was about, so a reader can tell when it no longer applies.
    Best-effort, like every write here: failing to remember the answer must not
    fail the work it was read for.
    """
    try:
        blob = json.dumps(payload, sort_keys=True)
    except TypeError, ValueError:
        log.exception(
            "activity_store store_artist(%s) could not serialise", mbid, extra=_QUIET_MIRROR
        )
        return
    try:
        with _LOCK:
            conn = _ensure()
            conn.execute(
                ARTIST_UPSERT,
                (mbid, datetime.now(UTC).isoformat(), blob),
            )
            conn.commit()
    except sqlite3.Error:
        log.exception("activity_store store_artist(%s) failed", mbid, extra=_QUIET_MIRROR)


def store_artist_biography(mbid: str, lookup: Mapping[str, Any]) -> None:
    """Keep what a biography lookup for the stored artist `mbid` found (#1022).
    Best-effort, as `store_artist` is; the artist has been stored first."""
    try:
        with _LOCK:
            conn = _ensure()
            conn.execute(
                ARTIST_BIOGRAPHY_UPDATE,
                (json.dumps(dict(lookup), sort_keys=True), mbid),
            )
            conn.commit()
    except sqlite3.Error, TypeError, ValueError:
        log.exception("activity_store store_artist_biography(%s) failed", mbid, extra=_QUIET_MIRROR)


def store_artist_picture(mbid: str, lookup: Mapping[str, Any]) -> None:
    """Keep what a picture lookup for the stored artist `mbid` found (#1020).
    Best-effort, as `store_artist` is; the artist has been stored first."""
    try:
        with _LOCK:
            conn = _ensure()
            conn.execute(
                ARTIST_PICTURE_UPDATE,
                (json.dumps(dict(lookup), sort_keys=True), mbid),
            )
            conn.commit()
    except sqlite3.Error, TypeError, ValueError:
        log.exception("activity_store store_artist_picture(%s) failed", mbid, extra=_QUIET_MIRROR)


RELEASE_FETCH_TIMES_SELECT = "SELECT mbid, fetched_at FROM mb_release_cache WHERE inc = ?"
ARTIST_FETCH_TIMES_SELECT = "SELECT mbid, fetched_at FROM mb_artist_cache"


def fetch_times_from_rows(rows: Iterable[Sequence[Any]], *, kind: str) -> dict[str, datetime]:
    """Unreadable timestamps are unknown, so the scheduler treats them as due."""
    times: dict[str, datetime] = {}
    for mbid, stamp in rows:
        try:
            times[mbid] = datetime.fromisoformat(stamp)
        except ValueError, TypeError:
            # The cache-miss direction: ask again, and expose the extra cost.
            log.warning(
                "activity_store: unreadable fetched_at for %s %s", kind, mbid, extra=_QUIET_MIRROR
            )
    return times


def release_fetch_times(inc: str) -> dict[str, datetime]:
    """When each cached release under `inc` was last read from MusicBrainz.

    The gardener's scheduling clock (#270): a pass asks about the albums whose
    payload is stalest, which means reading every row's timestamp and none of
    their payloads. `cached_release` in a loop would answer the same question
    and `json.loads` a whole release per album to do it — the one cost this
    query exists to avoid, even though the answer is identical either way.

    An unindexed scan of `WHERE inc = ?` on purpose. The table has one row per
    release the install has ever fetched, this runs once per pass rather than
    once per album, and an index on `inc` would be an index over a handful of
    distinct values — all cost, no selectivity.

    **An empty dict on failure, like `cached_release`'s None.** It means "no
    row is known to be recent", so every album reads as due and the pass spends
    requests it might not have needed — the same safe direction a cache miss
    takes. It can never mean "nothing to do", which is the answer that would be
    wrong to guess at. Loud anyway: a pass silently re-asking about the whole
    library every night is exactly the budget leak the cache exists to stop.
    """
    try:
        with _LOCK:
            conn = _ensure()
            rows = conn.execute(RELEASE_FETCH_TIMES_SELECT, (inc,)).fetchall()
    except sqlite3.Error:
        log.exception(
            "activity_store release_fetch_times() failed — the background update "
            "check will treat every album as due and re-ask MusicBrainz about all "
            "of them",
            extra=_QUIET_MIRROR,
        )
        return {}
    return fetch_times_from_rows(rows, kind="release")


# There is deliberately no `forget_release`. Three things would want one and
# none of them survives contact:
#
#   * tidying up after a merge — but rows are keyed by the id the release
#     ACTUALLY has (`mb_cache.fetch_release`), so a merged-away MBID never had a
#     row to drop;
#   * forcing a re-read — that is `max_age=FRESH`, which REPLACEs the row rather
#     than leaving a gap, so the album page's "read again" never needs a delete;
#   * eviction — which #271 argues directly against: a row is what the review
#     list recomputes an album's pending changes from, and what an ignore's
#     version is compared against, so dropping one silently un-ignores the album
#     and empties its review of any explanation.
#
# `clear()` below is the whole of the deletion surface, and it is a teardown.


@dataclass(frozen=True)
class IgnoredUpdate:
    """An album the user has asked not to be shown an update for yet (#271).

    Three fields and no verdict, because ignoring is a bookmark rather than a
    judgement: it says *stop showing me this until MusicBrainz moves*, and the
    version is what "moves" is measured against. Everything about the change
    itself is recomputed when someone looks.
    """

    album_id: str
    #: The version of the release payload that was on offer when they ignored
    #: it — `gardener.release_version`. The ignore lapses the moment the cached
    #: payload stops matching this, which is how an upstream edit gets noticed.
    release_version: str
    ignored_at: datetime


def ignore_update(album_id: str, *, release_version: str) -> None:
    """Stop showing `album_id`'s update until MusicBrainz moves past this version.

    REPLACE rather than INSERT, because an album is ignored at one version at a
    time: ignoring again after an upstream edit supersedes the earlier bookmark
    rather than queueing behind it.

    Raises StoreUnavailableError on failure: the caller must not confirm a
    bookmark that wasn't saved.
    """
    try:
        with _LOCK:
            conn = _ensure()
            conn.execute(
                "INSERT OR REPLACE INTO gardener_ignores "
                "(album_id, release_version, ignored_at) VALUES (?, ?, ?)",
                (album_id, release_version, datetime.now(UTC).isoformat()),
            )
            conn.commit()
    except sqlite3.Error as exc:
        log.exception(
            "activity_store ignore_update(%s) failed — the album will keep being listed",
            album_id,
            extra=_QUIET_MIRROR,
        )
        raise StoreUnavailableError("could not change Ignore bookmark") from exc


def unignore_update(album_id: str, *aliases: str) -> bool:
    """Stop ignoring `album_id`'s update. True if it was being ignored.

    The undo half, and also what a re-tag uses: once the files carry what
    MusicBrainz says there is nothing left to be waiting for, and a row left
    behind would mute the NEXT divergence if MusicBrainz happened not to have
    moved in between.

    Clears merged identities together. False means no bookmark existed;
    StoreUnavailableError means the change failed.
    """
    try:
        with _LOCK:
            conn = _ensure()
            ids = (album_id, *aliases)
            cur = conn.execute(
                "DELETE FROM gardener_ignores WHERE album_id IN ("
                + ",".join("?" for _ in ids)
                + ")",
                ids,
            )
            conn.commit()
            return cur.rowcount > 0
    except sqlite3.Error as exc:
        log.exception("activity_store unignore_update(%s) failed", album_id, extra=_QUIET_MIRROR)
        raise StoreUnavailableError("could not change Ignore bookmark") from exc


IGNORED_UPDATES_SELECT = "SELECT album_id, release_version, ignored_at FROM gardener_ignores"


def ignored_updates() -> dict[str, IgnoredUpdate]:
    """Every ignored album, keyed by album id.

    A dict because the caller is joining it to the live library rather than
    iterating it in order: the review list has the albums and needs to know
    which of them to leave out.

    RAISES `StoreUnavailableError` on failure rather than returning `{}`. An
    empty dict here does not hide anything — it shows MORE than it should,
    listing albums the user has asked to be left alone — but it states "nothing
    is ignored" as a fact, which is the confident lie #104 is about. Raising puts
    the choice at the surface, which is where the safe direction is known:
    `web.main._ignored_updates` falls open, and says so in the log rather than in
    a banner, because being listed again is a visible symptom the user can act on
    while a missing album is not.
    """
    try:
        with _LOCK:
            conn = _ensure()
            rows = conn.execute(IGNORED_UPDATES_SELECT).fetchall()
    except sqlite3.Error as exc:
        log.exception("activity_store ignored_updates() failed", extra=_QUIET_MIRROR)
        raise StoreUnavailableError("could not read ignored updates") from exc
    return ignored_updates_from_rows(rows)


def ignored_updates_from_rows(rows: Iterable[Sequence[Any]]) -> dict[str, IgnoredUpdate]:
    """Keep the user's bookmark even when its informational timestamp is unreadable."""
    out: dict[str, IgnoredUpdate] = {}
    for album_id, version, stamp in rows:
        try:
            ignored_at = datetime.fromisoformat(stamp)
        except TypeError, ValueError:
            # An unreadable timestamp: the row still says WHICH version was
            # ignored, which is the load-bearing half, so it is kept with the
            # epoch rather than dropped — dropping it would silently un-ignore
            # an album the user asked to be left alone.
            # Shared with async readers: never mirror a database-read diagnostic
            # into a synchronous database write on the application loop.
            log.warning(
                "gardener_ignores row %s has an unreadable stamp", album_id, extra=_QUIET_MIRROR
            )
            ignored_at = datetime.fromtimestamp(0, UTC)
        out[album_id] = IgnoredUpdate(
            album_id=album_id, release_version=version, ignored_at=ignored_at
        )
    return out


@dataclass(frozen=True)
class IgnoredArtistUpdate:
    """An artist whose update the user has asked not to be shown yet (#1078),
    as `IgnoredUpdate` is for an album: a bookmark, with no verdict."""

    mbid: str
    #: The stored MusicBrainz answer on offer when they ignored it
    #: (`artist_updates.answer_version`). The ignore lapses once the stored
    #: answer stops matching it.
    answer_version: str
    ignored_at: datetime


def ignore_artist_update(mbid: str, *, answer_version: str) -> None:
    """Stop showing the update of the artist `mbid` until MusicBrainz moves
    past this answer. Replaces an earlier bookmark; raises StoreUnavailableError
    on failure, as `ignore_update` does."""
    try:
        with _LOCK:
            conn = _ensure()
            conn.execute(
                "INSERT OR REPLACE INTO artist_ignores "
                "(mbid, answer_version, ignored_at) VALUES (?, ?, ?)",
                (mbid, answer_version, datetime.now(UTC).isoformat()),
            )
            conn.commit()
    except sqlite3.Error as exc:
        log.exception(
            "activity_store ignore_artist_update(%s) failed — the artist will keep being listed",
            mbid,
            extra=_QUIET_MIRROR,
        )
        raise StoreUnavailableError("could not change Ignore bookmark") from exc


def unignore_artist_update(mbid: str) -> bool:
    """Stop ignoring the update of the artist `mbid`. True if it was being
    ignored; raises StoreUnavailableError on failure, as `unignore_update` does."""
    try:
        with _LOCK:
            conn = _ensure()
            cur = conn.execute("DELETE FROM artist_ignores WHERE mbid = ?", (mbid,))
            conn.commit()
            return cur.rowcount > 0
    except sqlite3.Error as exc:
        log.exception("activity_store unignore_artist_update(%s) failed", mbid, extra=_QUIET_MIRROR)
        raise StoreUnavailableError("could not change Ignore bookmark") from exc


def take_back_left(mbid: str) -> bool:
    """Take back leaving the artist `mbid` without an NFO (#1186), as creating
    one does, from the worker that created it. True where they had been left;
    raises StoreUnavailableError on failure."""
    try:
        with _LOCK:
            conn = _ensure()
            cur = conn.execute("DELETE FROM artists_left WHERE mbid = ?", (mbid,))
            conn.commit()
            return cur.rowcount > 0
    except sqlite3.Error as exc:
        log.exception("activity_store take_back_left(%s) failed", mbid, extra=_QUIET_MIRROR)
        raise StoreUnavailableError("could not change NFO creation") from exc


def left_without_nfo() -> frozenset[str]:
    """The artists left without an NFO, by MBID, for the scan that would say one
    was newly found (#1381). `job_store.artists_left` is the async reader, and
    says when; this raises StoreUnavailableError on failure, as it does."""
    try:
        with _LOCK:
            rows = _ensure().execute("SELECT mbid FROM artists_left").fetchall()
    except sqlite3.Error as exc:
        log.exception("activity_store left_without_nfo() failed", extra=_QUIET_MIRROR)
        raise StoreUnavailableError("could not read the artists left without an NFO") from exc
    return frozenset(str(mbid) for (mbid,) in rows)


IGNORED_ARTIST_UPDATES_SELECT = "SELECT mbid, answer_version, ignored_at FROM artist_ignores"


def ignored_artist_updates() -> dict[str, IgnoredArtistUpdate]:
    """Every ignored artist update, keyed by MBID. Raises
    `StoreUnavailableError` on failure rather than returning `{}`, for the
    reason `ignored_updates` gives."""
    try:
        with _LOCK:
            conn = _ensure()
            rows = conn.execute(IGNORED_ARTIST_UPDATES_SELECT).fetchall()
    except sqlite3.Error as exc:
        log.exception("activity_store ignored_artist_updates() failed", extra=_QUIET_MIRROR)
        raise StoreUnavailableError("could not read ignored artist updates") from exc
    return ignored_artist_updates_from_rows(rows)


def ignored_artist_updates_from_rows(
    rows: Iterable[Sequence[Any]],
) -> dict[str, IgnoredArtistUpdate]:
    """Share bookmark interpretation with async readers, without database logging."""
    out: dict[str, IgnoredArtistUpdate] = {}
    for mbid, version, stamp in rows:
        try:
            ignored_at = datetime.fromisoformat(stamp)
        except TypeError, ValueError:
            # Kept, with the epoch, for the reason `ignored_updates` keeps one.
            log.warning("artist_ignores row %s has an unreadable stamp", mbid, extra=_QUIET_MIRROR)
            ignored_at = datetime.fromtimestamp(0, UTC)
        out[mbid] = IgnoredArtistUpdate(mbid=mbid, answer_version=version, ignored_at=ignored_at)
    return out


#: A purchase as its potential-download card listed it: band, title, URL and
#: the format it downloads as (`pending_downloads.PendingPurchase`).
Listing = tuple[str, str, str, str]


def approve_download(item_id: int, listing: Listing | None) -> None:
    """Keep the user's Download of a purchase until a sync takes it up (#1243),
    with the listing its card showed, or None for a re-download's. Choosing it
    again replaces the listing.

    Raises StoreUnavailableError on failure: the caller must not confirm a
    Download that a restart would forget.
    """
    try:
        with _LOCK:
            conn = _ensure()
            conn.execute(
                "INSERT OR REPLACE INTO approved_downloads (item_id, band, title, url, fmt) "
                "VALUES (?, ?, ?, ?, ?)",
                (item_id, *(listing or (None, None, None, None))),
            )
            conn.commit()
    except sqlite3.Error as exc:
        log.exception(
            "activity_store approve_download(%s) failed — it is not chosen to download",
            item_id,
            extra=_QUIET_MIRROR,
        )
        raise StoreUnavailableError("could not keep the Download") from exc


def end_download_approvals(item_ids: Sequence[int]) -> None:
    """Forget the Downloads of these purchases: undone, or taken up by a sync.

    Raises StoreUnavailableError on failure, leaving them chosen as far as the
    next start is concerned.
    """
    try:
        with _LOCK:
            conn = _ensure()
            conn.execute(
                "DELETE FROM approved_downloads WHERE item_id IN ("
                + ",".join("?" for _ in item_ids)
                + ")",
                tuple(item_ids),
            )
            conn.commit()
    except sqlite3.Error as exc:
        log.exception(
            "activity_store end_download_approvals(%s) failed — still chosen after a restart",
            list(item_ids),
            extra=_QUIET_MIRROR,
        )
        raise StoreUnavailableError("could not forget the Download") from exc


def approved_downloads() -> dict[int, Listing | None]:
    """Every purchase chosen to download, with its listing, or None for one
    that had no card. Raises StoreUnavailableError rather than answering that
    none are, for the reason `ignored_updates` gives."""
    try:
        with _LOCK:
            conn = _ensure()
            rows = conn.execute(
                "SELECT item_id, band, title, url, fmt FROM approved_downloads"
            ).fetchall()
    except sqlite3.Error as exc:
        log.exception("activity_store approved_downloads() failed", extra=_QUIET_MIRROR)
        raise StoreUnavailableError("could not read the purchases chosen to download") from exc
    out: dict[int, Listing | None] = {}
    for item_id, band, title, url, fmt in rows:
        listing = (band, title, url, fmt)
        # Written whole or not at all, so one NULL means a re-download's.
        out[int(item_id)] = None if None in listing else listing
    return out


DERIVED_IMAGE_INSERT = "INSERT OR REPLACE INTO derived_images (digest, original) VALUES (?, ?)"
DERIVED_IMAGE_FAILURE = (
    "record_derived_image failed — %s squished from %s; the copy will read as an image of its own"
)


def record_derived_image(digest: str, *, original: str) -> None:
    """Remember that the image `digest` was squished from `original` (#888).

    Called as the squished copy is written, the only time the pair is known
    for certain. Idempotent: the same squish recorded again replaces itself.

    Swallowed on failure, as an alias is: an artwork write must not fail
    because the log is down. Loud, because what's lost is real: the copy then
    reads as an image of its own, so a replaced front it was made from is no
    longer recognised, and a choice it honoured shows as still to apply."""
    if not digest or not original or digest == original:
        return
    from . import background

    if jobs := background.current():
        jobs.sync(
            lambda: jobs.store.events.record_derived_image(digest, original=original),
            completing=True,
        )
        return
    try:
        with _LOCK:
            conn = _ensure()
            conn.execute(DERIVED_IMAGE_INSERT, (digest, original))
            conn.commit()
    except sqlite3.Error:
        log.exception(
            "activity_store " + DERIVED_IMAGE_FAILURE,
            digest,
            original,
            extra=_QUIET_MIRROR,
        )


def derived_images() -> dict[str, str]:
    """Every squished image's digest, mapped to the original it was made from.

    Raises `StoreUnavailableError` rather than returning `{}`, which would
    state that nothing was ever squished."""
    try:
        with _LOCK:
            conn = _ensure()
            rows = conn.execute("SELECT digest, original FROM derived_images").fetchall()
    except sqlite3.Error as exc:
        log.exception("activity_store derived_images() failed", extra=_QUIET_MIRROR)
        raise StoreUnavailableError("could not read which images were squished") from exc
    return {digest: original for digest, original in rows}


def clear() -> None:
    """Drop all stored state — events, their tag detail, AND aliases (tests /
    demo reset).

    Aliases go too: they describe albums in the library this store was recording,
    so after a demo re-seed (or between tests) they'd point at identities that no
    longer exist, and could mis-resolve a deep link to the wrong album.

    `tag_changes` goes too, and used not to. Its rows hang off an event id, so
    clearing the events without them left detail attached to nothing: invisible,
    because every reader reaches it by joining from an event that no longer
    exists, but never collected either — and these are the widest rows in the
    store, a whole owned-field snapshot per file per tagging. A demo reset a few
    times over is a slow leak of the one table that grows fastest (#165).

    Child first, so the declared `REFERENCES events (id)` would hold even if the
    store ever turns on `PRAGMA foreign_keys` — which it does not today, and is
    why the orphans were possible at all.

    Cached MusicBrainz payloads (#127) go too. They are keyed by MBID rather
    than by album, so nothing about them is invalidated by the library changing
    underneath — which is exactly the hazard: a demo re-seed or the next test
    would be served a payload fetched for a different catalogue, and be right to
    trust it. Re-fetching costs a request the tests never make anyway, since
    they patch the fetch.

    Ignored updates (#271) go too, and for the sharper version of that reason:
    they name albums by id in the library being torn down, so one left behind
    would mute an update on an album that no longer exists — or, after a
    re-seed, on a different one.

    Squished images (#888) go too. Keyed by content, a row stays true anywhere,
    but it's a record of writes into the library being torn down, and a reset
    leaves none of that library's history behind.

    NFO changes and stored artists (#981, #1022) go for the reasons tag changes
    and cached releases do, and ignored artist updates (#1078) for the reason
    ignored album updates do.

    Downloads waiting for a sync (#1243) go too: one left behind would have
    the next test, or a re-seeded library, fetch a purchase nobody chose there.
    """
    try:
        with _LOCK:
            conn = _ensure()
            conn.execute("DELETE FROM tag_changes")
            conn.execute("DELETE FROM artist_folder_moves")
            conn.execute("DELETE FROM artist_folder_ignores")
            conn.execute("DELETE FROM album_folder_moves")
            conn.execute("DELETE FROM nfo_changes")
            conn.execute("DELETE FROM events")
            conn.execute("DELETE FROM album_aliases")
            conn.execute("DELETE FROM mb_release_cache")
            conn.execute("DELETE FROM mb_artist_cache")
            conn.execute("DELETE FROM gardener_ignores")
            conn.execute("DELETE FROM artist_ignores")
            conn.execute("DELETE FROM navidrome_ignores")
            conn.execute("DELETE FROM derived_images")
            conn.execute("DELETE FROM approved_downloads")
            conn.commit()
    except sqlite3.Error:
        # Swallowed rather than raised: the callers are teardown paths (test
        # fixtures, the demo reset) where failing to wipe is not the user's work
        # and a raise would mask the real failure under a cleanup error. Loud,
        # though — a reset that didn't reset leaves stale aliases that can
        # mis-resolve a deep link to the wrong album.
        log.exception(
            "activity_store clear() failed — stored events may be stale", extra=_QUIET_MIRROR
        )

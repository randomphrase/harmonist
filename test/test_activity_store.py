"""Tests for the durable activity/audit store (issue #33)."""

from __future__ import annotations

import itertools
import logging
import sqlite3
from datetime import UTC, datetime

import pytest

from harmonist import activity, activity_store, audit
from harmonist.activity_store import Level, Source


@pytest.fixture(autouse=True)
def _fresh_store(tmp_path):
    """Point the store at a fresh file per test and reset it afterwards."""
    activity_store.init(tmp_path / "activity.db")
    activity_store.clear()
    yield
    activity_store.clear()


def test_append_and_recent_roundtrip():
    activity_store.append(message="hello", level=Level.INFO, source=Source.ACTIVITY)
    events = activity_store.recent()
    assert [e.message for e in events] == ["hello"]
    assert events[0].level == "info"
    assert events[0].source == "activity"


def test_recent_is_most_recent_first_and_respects_limit():
    for i in range(5):
        activity_store.append(message=f"e{i}", level=Level.INFO, source=Source.ACTIVITY)
    msgs = [e.message for e in activity_store.recent(limit=3)]
    assert msgs == ["e4", "e3", "e2"]  # newest first, capped at 3


def test_source_filter_separates_activity_and_audit():
    activity_store.append(message="user action", level=Level.INFO, source=Source.ACTIVITY)
    activity_store.append(message="download url=x", level=Level.INFO, source=Source.AUDIT)
    assert [e.message for e in activity_store.recent(source=Source.ACTIVITY)] == ["user action"]
    assert [e.message for e in activity_store.recent(source=Source.AUDIT)] == ["download url=x"]
    assert {e.message for e in activity_store.recent()} == {"user action", "download url=x"}


def test_blank_messages_are_dropped():
    activity_store.append(message="   ", level=Level.INFO, source=Source.ACTIVITY)
    activity_store.append(message="", level=Level.INFO, source=Source.ACTIVITY)
    assert activity_store.recent() == []


def test_survives_reopen(tmp_path):
    """The whole point of #33: events persist across a restart (a fresh
    connection to the same file still sees them)."""
    db = tmp_path / "persist.db"
    activity_store.init(db)
    activity_store.clear()
    activity_store.append(message="before restart", level=Level.WARNING, source=Source.AUDIT)

    activity_store.init(db)  # simulate a restart: new connection, same file
    events = activity_store.recent()
    assert [e.message for e in events] == ["before restart"]
    assert events[0].level == "warning"


def test_activity_record_stores_as_activity_source():
    activity.record("did a thing")
    assert [e.message for e in activity_store.recent(source=Source.ACTIVITY)] == ["did a thing"]
    # The user feed reads it back.
    assert [e.message for e in activity.recent()] == ["did a thing"]


def test_audit_record_stores_as_audit_and_is_absent_from_the_feed():
    audit.record("tagged", album="/music/The Album", mbid="rel-1")
    stored = activity_store.recent(source=Source.AUDIT)
    assert len(stored) == 1
    # key=value; a path with whitespace is quoted so the line stays parseable.
    assert stored[0].message == 'tagged album="/music/The Album" mbid=rel-1'
    # The user-facing activity feed does NOT surface audit rows.
    assert activity.recent() == []


def test_audit_paths_are_recorded_relative_to_the_library(tmp_path):
    """#98: an absolute path is mostly noise — under Docker the prefix is a
    container path that means nothing to the user, and the part identifying the
    album is the tail. Relativised centrally in `_fmt`, so the writers (sidecar,
    tagger, cover_art, bandcamp_hook) never need to know where the library is."""
    from pathlib import Path

    music = tmp_path / "music"
    audit.set_library_root(music)

    audit.record("tag.album", album=music / "Artist" / "Album")
    assert (
        activity_store.recent(1, source=Source.AUDIT)[0].message == "tag.album album=Artist/Album"
    )

    # Outside the library, absolute is the honest rendering.
    audit.record("checkpoint.clear", path=Path("/etc/elsewhere.json"))
    assert (
        activity_store.recent(1, source=Source.AUDIT)[0].message
        == "checkpoint.clear path=/etc/elsewhere.json"
    )

    # The root itself has no meaningful relative form, so it stays absolute
    # rather than rendering as a bare ".".
    audit.record("scan", dir=music)
    assert str(music) in activity_store.recent(1, source=Source.AUDIT)[0].message

    # Strings are left alone — guessing which ones are paths would risk
    # mangling ordinary field values.
    audit.record("note", detail="/music/not-a-path-field")
    assert "/music/not-a-path-field" in activity_store.recent(1, source=Source.AUDIT)[0].message


def test_audit_paths_stay_absolute_before_a_library_root_is_set():
    """Default is unset, so anything recorded before startup wiring — or in a
    test — renders exactly as it always did."""
    from pathlib import Path

    audit.set_library_root(None)
    audit.record("move", src=Path("/music/a.m4a"))
    assert activity_store.recent(1, source=Source.AUDIT)[0].message == "move src=/music/a.m4a"


def test_level_roundtrips_as_enum():
    activity_store.append(message="boom", level=Level.ERROR, source=Source.ACTIVITY)
    e = activity_store.recent()[0]
    assert e.level is Level.ERROR
    # StrEnum stays a str, so the template's `e.level == 'error'` still matches
    # (checked via a str-typed alias — mypy rejects the literal comparison as
    # non-overlapping, but the runtime behaviour is what the template relies on).
    as_str: str = e.level
    assert as_str == "error"


def test_activity_level_wrappers_record_the_right_level():
    activity.info("fyi")
    activity.warning("careful")
    activity.error("broke")
    got = {(e.message, e.level) for e in activity_store.recent(source=Source.ACTIVITY)}
    assert ("fyi", Level.INFO) in got
    assert ("careful", Level.WARNING) in got
    assert ("broke", Level.ERROR) in got


def test_album_id_filter_spans_both_sources():
    """The point of album_id (#33): one query returns an album's whole history —
    the user-facing activity AND the forensic audit rows — and excludes other
    albums plus events not tied to any album."""
    activity.info("Re-tagged Album A", album_id="rel-a")
    audit.record("sidecar.update", album_id="rel-a", mbid="x->y")
    activity.info("Re-tagged Album B", album_id="rel-b")
    activity.info("Bandcamp sync started")  # not about one album

    mine = activity_store.recent(album_id="rel-a")
    assert {e.message for e in mine} == {"Re-tagged Album A", "sidecar.update mbid=x->y"}
    assert {e.source for e in mine} == {Source.ACTIVITY, Source.AUDIT}


def test_album_id_is_none_when_not_supplied():
    activity.info("Bandcamp sync started")
    assert activity_store.recent()[0].album_id is None


def test_album_id_not_embedded_in_the_audit_message():
    """album_id is a structured column, not part of the `key=value` line."""
    audit.record("download", album_id="rel-x", item_id=7)
    e = activity_store.recent(source=Source.AUDIT)[0]
    assert e.message == "download item_id=7"
    assert e.album_id == "rel-x"


def test_clear_empties_the_store():
    activity_store.append(message="x", level=Level.INFO, source=Source.ACTIVITY)
    activity_store.clear()
    assert activity_store.recent() == []


def _applied(db) -> int:
    """How many migrations the file has had."""
    conn = sqlite3.connect(db, isolation_level=None)
    try:
        (v,) = conn.execute("SELECT applied FROM schema_version").fetchone()
        return int(v)
    finally:
        conn.close()


def test_fresh_db_is_migrated_to_current_schema_version(tmp_path):
    db = tmp_path / "ver.db"
    activity_store.init(db)
    activity_store.append(message="x", level=Level.INFO, source=Source.ACTIVITY)
    assert activity_store.SCHEMA_VERSION >= 1
    assert _applied(db) == activity_store.SCHEMA_VERSION


def test_migrates_a_v1_database_in_place_keeping_its_rows(tmp_path):
    """A v1 activity.db (no album_id column) written by an older Harmonist must
    upgrade in place on open — schema bumped, existing rows preserved and readable
    with album_id NULL. This is the migration machinery doing its job."""
    db = tmp_path / "v1.db"
    conn = sqlite3.connect(db, isolation_level=None)
    conn.executescript(
        """
        CREATE TABLE events (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            ts      TEXT NOT NULL,
            level   TEXT NOT NULL,
            source  TEXT NOT NULL,
            message TEXT NOT NULL
        );
        CREATE INDEX idx_events_source_id ON events (source, id);
        """
    )
    conn.execute(
        "INSERT INTO events (ts, level, source, message) VALUES (?, ?, ?, ?)",
        ("2026-07-01T00:00:00+00:00", "info", "activity", "written by v1"),
    )
    conn.execute("PRAGMA user_version = 1")
    conn.close()

    activity_store.init(db)  # should migrate 1 -> current

    assert _applied(db) == activity_store.SCHEMA_VERSION
    events = activity_store.recent()
    assert [e.message for e in events] == ["written by v1"]
    assert events[0].album_id is None  # the new column defaults to NULL
    # ...and the upgraded DB accepts album-tagged rows.
    activity.info("after migration", album_id="rel-new")
    assert [e.message for e in activity_store.recent(album_id="rel-new")] == ["after migration"]


def test_migrates_a_v2_database_in_place_keeping_its_rows(tmp_path):
    """The 2 -> 3 upgrade (album_label, #65): a v2 activity.db must gain the
    column in place, keep every existing row, and read the new column as NULL —
    those rows predate it, so there is nothing to back-fill them with.

    Built by applying a PREFIX of the real _MIGRATIONS rather than hand-written
    DDL, so this test can't drift from what shipped.
    """
    db = tmp_path / "v2.db"
    conn = sqlite3.connect(db, isolation_level=None)
    for step in activity_store._MIGRATIONS[:2]:
        for stmt in step:
            conn.execute(stmt)
    conn.execute(
        "INSERT INTO events (ts, level, source, message, album_id) VALUES (?, ?, ?, ?, ?)",
        ("2026-07-01T00:00:00+00:00", "info", "activity", "written by v2", "rel-old"),
    )
    conn.execute("PRAGMA user_version = 2")
    conn.close()

    activity_store.init(db)  # should migrate 2 -> current

    assert _applied(db) == activity_store.SCHEMA_VERSION
    events = activity_store.recent()
    assert [e.message for e in events] == ["written by v2"]
    assert events[0].album_id == "rel-old"  # pre-existing data intact
    assert events[0].album_label is None  # nothing to back-fill it with
    # ...and the upgraded DB round-trips the new column.
    activity.info("after 2->3", album_id="rel-x", album_label="Boards of Canada — Geogaddi")
    got = activity_store.recent(album_id="rel-x")
    assert [e.album_label for e in got] == ["Boards of Canada — Geogaddi"]


def test_reopening_a_current_db_applies_nothing(tmp_path):
    """Idempotent re-open: opening an already-current DB must not re-run
    migrations or disturb existing rows."""
    db = tmp_path / "current.db"
    activity_store.init(db)
    activity.info("first run", album_id="rel-1", album_label="A — B")
    before = _applied(db)

    activity_store.init(db)  # second open, same file

    assert _applied(db) == before == activity_store.SCHEMA_VERSION
    events = activity_store.recent()
    assert [e.message for e in events] == ["first run"]
    assert events[0].album_label == "A — B"


def test_downgrade_guard_falls_back_to_memory_without_crashing(tmp_path):
    """A DB stamped newer than this build understands (a Harmonist downgrade) must
    not be written to or crash startup — the store degrades to in-memory."""
    db = tmp_path / "future.db"
    conn = sqlite3.connect(db, isolation_level=None)
    conn.execute(f"PRAGMA user_version = {activity_store.SCHEMA_VERSION + 5}")
    conn.close()

    activity_store.init(db)  # must not raise
    activity_store.append(message="still works", level=Level.INFO, source=Source.ACTIVITY)
    assert [e.message for e in activity_store.recent()] == ["still works"]

    # The future-versioned file was left untouched — no events table written to it.
    conn = sqlite3.connect(db)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    assert "events" not in tables


def test_demo_mode_uses_an_in_memory_store_and_writes_no_file(tmp_path, monkeypatch):
    """#69: demo mode shares the REAL config dir (only the music dir is
    sandboxed), so a file-backed store would append demo events to the user's
    genuine history — and re-open a DB the demo has no business touching. It
    must stay in memory and leave no file behind."""
    from harmonist.config import BandcampConfig, Config, PathsConfig, ServerConfig, TestConfig
    from harmonist.web.main import create_app

    cfg = Config(
        paths=PathsConfig(config_dir=tmp_path / "config", music_dir=tmp_path / "music"),
        bandcamp=BandcampConfig(),
        server=ServerConfig(),
        test=TestConfig(mode="fixture"),
        demo_mode=True,
    )
    cfg.paths.config_dir.mkdir(parents=True)
    cfg.paths.music_dir.mkdir(parents=True)

    create_app(cfg)
    activity.record("demo-only event")

    assert not (cfg.paths.config_dir / "activity.db").exists()
    # ...but the feed still works in-process.
    assert "demo-only event" in [e.message for e in activity_store.recent()]


def test_non_demo_mode_still_writes_the_file(tmp_path):
    """The counterpart: a normal run must still persist to activity.db."""
    from harmonist.config import BandcampConfig, Config, PathsConfig, ServerConfig, TestConfig
    from harmonist.web.main import create_app

    cfg = Config(
        paths=PathsConfig(config_dir=tmp_path / "config", music_dir=tmp_path / "music"),
        bandcamp=BandcampConfig(),
        server=ServerConfig(),
        test=TestConfig(mode="fixture"),
    )
    cfg.paths.config_dir.mkdir(parents=True)
    cfg.paths.music_dir.mkdir(parents=True)

    create_app(cfg)
    activity.record("persisted event")

    assert (cfg.paths.config_dir / "activity.db").exists()


# ---------- album identity aliases (#33) ----------


def test_migrates_a_v3_database_in_place_keeping_its_rows(tmp_path):
    """The 3 -> 4 upgrade (album_aliases): a v3 activity.db gains the table in
    place, keeps every existing row, and starts empty of aliases. Built from a
    PREFIX of the real _MIGRATIONS so it can't drift from what shipped."""
    db = tmp_path / "v3.db"
    conn = sqlite3.connect(db, isolation_level=None)
    for step in activity_store._MIGRATIONS[:3]:
        for stmt in step:
            conn.execute(stmt)
    conn.execute(
        "INSERT INTO events (ts, level, source, message, album_id) VALUES (?, ?, ?, ?, ?)",
        ("2026-07-01T00:00:00+00:00", "info", "activity", "written by v3", "rel-old"),
    )
    conn.execute("PRAGMA user_version = 3")
    conn.close()

    activity_store.init(db)

    assert _applied(db) == activity_store.SCHEMA_VERSION
    assert [e.message for e in activity_store.recent()] == ["written by v3"]
    assert activity_store.resolve_alias("rel-old") is None  # no aliases yet
    # ...and the upgraded DB accepts them.
    activity_store.record_alias("rel-old", "rel-new")
    assert activity_store.resolve_alias("rel-old") == "rel-new"


def test_resolve_alias_follows_a_chain_and_survives_a_cycle(tmp_path):
    """Identity can move more than once (temp_uid -> mbid -> corrected mbid), so
    resolution is transitive. A cycle must terminate rather than hang a request."""
    activity_store.init(tmp_path / "a.db")
    activity_store.record_alias("uid-1", "mbid-a")
    activity_store.record_alias("mbid-a", "mbid-b")
    assert activity_store.resolve_alias("uid-1") == "mbid-b"
    assert activity_store.resolve_alias("mbid-a") == "mbid-b"
    assert activity_store.resolve_alias("mbid-b") is None  # current; nothing beyond
    assert activity_store.resolve_alias("never-seen") is None

    # A -> B -> A must not spin.
    activity_store.record_alias("mbid-b", "uid-1")
    assert activity_store.resolve_alias("uid-1") is not None  # terminates


def test_clear_drops_aliases_too(tmp_path):
    """A demo re-seed (or the next test) must not inherit aliases pointing at
    albums that no longer exist — they could mis-resolve a deep link."""
    activity_store.init(tmp_path / "a.db")
    activity_store.record_alias("old", "new")
    activity_store.clear()
    assert activity_store.resolve_alias("old") is None


def test_clear_drops_tag_change_detail_too(tmp_path):
    """Detail hangs off an event id, so clearing the events without it leaves
    rows attached to nothing — invisible, since every reader joins from an event
    that no longer exists, and never collected either (#165).

    These are the widest rows in the store: a whole owned-field snapshot per
    file per tagging. A demo reset a few times over leaks the fastest-growing
    table in it.
    """
    from harmonist import audit

    activity_store.init(tmp_path / "a.db")
    event_id = audit.record("tag.track", album_id="alb-1", file="01 a.m4a")
    assert event_id is not None
    activity_store.record_tag_changes(
        event_id, file="01 a.m4a", changes={"album": [None, "Something"]}
    )
    assert activity_store.tag_changes_for([event_id])

    activity_store.clear()

    # Asked of the table directly, not through the join: the join would report
    # these gone whether they were deleted or merely orphaned, which is the
    # distinction under test.
    conn = activity_store._ensure()
    assert conn.execute("SELECT COUNT(*) FROM tag_changes").fetchone()[0] == 0


def test_sidecar_write_records_the_identity_change(tmp_path):
    """Capture happens at the sidecar write — the only moment the pair is
    knowable, since normalisation erases temp_uid once an MBID lands."""
    from harmonist import sidecar as sc
    from harmonist.models import Sidecar

    activity_store.init(tmp_path / "a.db")
    album = tmp_path / "album"
    album.mkdir()

    sc.write(album, Sidecar(store_url="https://x.bandcamp.com/album/y"))
    uid = sc.read(album).temp_uid
    assert uid

    # Tagging moves the identity to the MBID and erases temp_uid...
    sc.write(album, Sidecar(store_url="https://x.bandcamp.com/album/y", mb_release_id="rel-1"))
    assert sc.read(album).temp_uid is None
    # ...but the link survives in the alias table.
    assert activity_store.resolve_alias(uid) == "rel-1"

    # A re-match (MBID -> MBID) is captured too, and chains.
    sc.write(album, Sidecar(store_url="https://x.bandcamp.com/album/y", mb_release_id="rel-2"))
    assert activity_store.resolve_alias("rel-1") == "rel-2"
    assert activity_store.resolve_alias(uid) == "rel-2"


def test_sidecar_create_and_noop_rewrite_record_no_alias(tmp_path):
    """A create supersedes nothing, and re-writing an unchanged identity must not
    manufacture a self-alias."""
    from harmonist import sidecar as sc
    from harmonist.models import Sidecar

    activity_store.init(tmp_path / "a.db")
    album = tmp_path / "album"
    album.mkdir()

    sc.write(album, Sidecar(mb_release_id="rel-1"))
    assert activity_store.resolve_alias("rel-1") is None
    sc.write(album, Sidecar(mb_release_id="rel-1", notes="changed something else"))
    assert activity_store.resolve_alias("rel-1") is None


# ---------- action correlation (#84) ----------


def test_migrates_a_v4_database_in_place_keeping_its_rows(tmp_path):
    """4 -> 5 (action_id): gains the column in place, keeps existing rows, and
    reads NULL for them — they predate it, so there is nothing to back-fill.
    Built from a PREFIX of the real _MIGRATIONS so it can't drift from what
    shipped."""
    db = tmp_path / "v4.db"
    conn = sqlite3.connect(db, isolation_level=None)
    for step in activity_store._MIGRATIONS[:4]:
        for stmt in step:
            conn.execute(stmt)
    conn.execute(
        "INSERT INTO events (ts, level, source, message, album_id) VALUES (?, ?, ?, ?, ?)",
        ("2026-07-01T00:00:00+00:00", "info", "activity", "written by v4", "rel-old"),
    )
    conn.execute("PRAGMA user_version = 4")
    conn.close()

    activity_store.init(db)

    assert _applied(db) == activity_store.SCHEMA_VERSION
    events = activity_store.recent()
    assert [e.message for e in events] == ["written by v4"]
    assert events[0].album_id == "rel-old"  # pre-existing data intact
    assert events[0].action_id is None


def test_migrates_a_v5_database_in_place_keeping_its_rows(tmp_path):
    """5 -> 6 (tag_changes): gains the side table in place and keeps existing
    rows. Nothing is back-filled — records written before this migration have no
    per-field detail, and inventing one would be worse than admitting that."""
    db = tmp_path / "v5.db"
    conn = sqlite3.connect(db, isolation_level=None)
    for step in activity_store._MIGRATIONS[:5]:
        for stmt in step:
            conn.execute(stmt)
    conn.execute(
        "INSERT INTO events (ts, level, source, message, album_id) VALUES (?, ?, ?, ?, ?)",
        ("2026-07-01T00:00:00+00:00", "info", "audit", "tag.track file=01.flac", "rel-old"),
    )
    conn.execute("PRAGMA user_version = 5")
    conn.close()

    activity_store.init(db)

    assert _applied(db) == activity_store.SCHEMA_VERSION
    events = activity_store.recent()
    assert [e.message for e in events] == ["tag.track file=01.flac"]
    assert events[0].album_id == "rel-old"  # pre-existing data intact
    # The old row has no detail, and asking for it is not an error.
    assert activity_store.tag_changes_for([1]) == {}


def test_a_failing_migration_leaves_the_database_exactly_as_it_was(tmp_path, monkeypatch):
    """No half-migrated databases. This runs on someone's NAS with no way to
    fix it remotely, so a step that dies part-way must leave nothing behind.

    Three things make it hold, two of which are easy to break by accident:
    SQLite has transactional DDL; `_open` uses isolation_level=None, WITHOUT
    which Python's sqlite3 runs DDL outside the surrounding BEGIN and it would
    survive the ROLLBACK; and `PRAGMA user_version` lives in the database header
    and rolls back too, so the schema and its version can't disagree.
    """
    db = tmp_path / "v5.db"
    conn = sqlite3.connect(db, isolation_level=None)
    for step in activity_store._MIGRATIONS[:5]:
        for stmt in step:
            conn.execute(stmt)
    conn.execute(
        "INSERT INTO events (ts, level, source, message) VALUES (?, ?, ?, ?)",
        ("2026-07-01T00:00:00+00:00", "info", "activity", "precious user data"),
    )
    conn.execute("PRAGMA user_version = 5")
    conn.close()

    # A step whose SECOND statement fails, after the first has already run.
    broken = (
        "CREATE TABLE half_built (id INTEGER PRIMARY KEY)",
        "CREATE INDEX idx_boom ON no_such_table (nope)",
    )
    monkeypatch.setattr(activity_store, "_MIGRATIONS", (*activity_store._MIGRATIONS[:5], broken))
    monkeypatch.setattr(activity_store, "SCHEMA_VERSION", 6)

    conn = sqlite3.connect(db, check_same_thread=False, isolation_level=None)
    with pytest.raises(sqlite3.OperationalError):
        activity_store._migrate(conn)
    conn.close()

    check = sqlite3.connect(db)
    tables = {r[0] for r in check.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    rows = [r[0] for r in check.execute("SELECT message FROM events")]
    (version,) = check.execute("PRAGMA user_version").fetchone()
    check.close()

    assert version == 5, "version advanced past a step that failed"
    assert "half_built" not in tables, "the failed step's first statement survived"
    assert rows == ["precious user data"]


def test_a_database_left_by_a_failed_migration_still_upgrades_later(tmp_path, monkeypatch):
    """The other half of the guarantee: rolling back must leave the database
    upgradeable, not merely intact. A user who hits a bad build should be fixed
    by the next one, with their history still there."""
    db = tmp_path / "v5.db"
    conn = sqlite3.connect(db, isolation_level=None)
    for step in activity_store._MIGRATIONS[:5]:
        for stmt in step:
            conn.execute(stmt)
    conn.execute(
        "INSERT INTO events (ts, level, source, message) VALUES (?, ?, ?, ?)",
        ("2026-07-01T00:00:00+00:00", "info", "activity", "survives a bad build"),
    )
    conn.execute("PRAGMA user_version = 5")
    conn.close()

    broken = ("CREATE INDEX idx_boom ON no_such_table (nope)",)
    with monkeypatch.context() as m:
        m.setattr(activity_store, "_MIGRATIONS", (*activity_store._MIGRATIONS[:5], broken))
        m.setattr(activity_store, "SCHEMA_VERSION", 6)
        bad = sqlite3.connect(db, check_same_thread=False, isolation_level=None)
        with pytest.raises(sqlite3.OperationalError):
            activity_store._migrate(bad)
        bad.close()

    # The real migrations, as a later build would apply them.
    activity_store.init(db)
    assert _applied(db) == activity_store.SCHEMA_VERSION
    assert [e.message for e in activity_store.recent()] == ["survives a bad build"]


def test_append_returns_the_row_id_it_wrote(tmp_path):
    """The id is what lets a caller attach detail to the row it just wrote. A
    write that produced no row returns None, so the caller can tell."""
    activity_store.init(tmp_path / "a.db")
    first = activity_store.append(
        message="tag.track file=01.flac",
        level=activity_store.Level.INFO,
        source=activity_store.Source.AUDIT,
    )
    second = activity_store.append(
        message="tag.track file=02.flac",
        level=activity_store.Level.INFO,
        source=activity_store.Source.AUDIT,
    )
    assert isinstance(first, int) and isinstance(second, int)
    assert second > first
    # An empty message is not recorded, so there is no row to hang detail off.
    assert (
        activity_store.append(
            message="   ",
            level=activity_store.Level.INFO,
            source=activity_store.Source.AUDIT,
        )
        is None
    )


def test_stored_events_carry_the_row_id_every_query_returns_it(tmp_path):
    """The album page joins history rows to their per-field tag detail by id, so
    every path that returns events has to carry it — not just `recent()`. Reading
    the id off the row beats parsing it back out of the audit message text."""
    activity_store.init(tmp_path / "a.db")
    written = activity_store.append(
        message="tag.track file=01.flac",
        level=Level.INFO,
        source=Source.AUDIT,
        album_id="rel-1",
    )

    assert activity_store.recent()[0].id == written
    assert activity_store.album_history("rel-1")[0].id == written


def test_tag_changes_round_trip_with_every_identifier(tmp_path):
    """All four ways of naming the track survive the round trip — each fails
    under a different future edit (rename, re-match, renumber), so a record that
    kept only one would be unrevertable after that edit."""
    activity_store.init(tmp_path / "a.db")
    event_id = activity_store.append(
        message="tag.track file=01.flac",
        level=activity_store.Level.INFO,
        source=activity_store.Source.AUDIT,
        album_id="rel-1",
    )
    assert event_id is not None
    activity_store.record_tag_changes(
        event_id,
        file="01 Wildlife Analysis.flac",
        changes={
            "artist": ["Boards Of Canada", "Boards of Canada"],
            "label": [None, "Warp Records"],
            "isrcs": [[], ["GBAAA9800001"]],
        },
        track_ref="rt-1",
        rec_ref="rec-1",
        position="1",
    )

    got = activity_store.tag_changes_for([event_id])[event_id]
    assert got.file == "01 Wildlife Analysis.flac"
    assert got.track_ref == "rt-1"
    assert got.rec_ref == "rec-1"
    assert got.position == "1"
    assert got.changes["artist"] == ["Boards Of Canada", "Boards of Canada"]
    # Absent-before round-trips as null, distinct from an empty string.
    assert got.changes["label"] == [None, "Warp Records"]
    # Multi-valued fields stay lists rather than being flattened at write time.
    assert got.changes["isrcs"] == [[], ["GBAAA9800001"]]


def test_tag_changes_records_nothing_when_nothing_changed(tmp_path):
    """A file whose tags are identical writes no row. Otherwise a nightly
    gardener run (#32) fills history with empty entries."""
    activity_store.init(tmp_path / "a.db")
    event_id = activity_store.append(
        message="tag.track file=01.flac",
        level=activity_store.Level.INFO,
        source=activity_store.Source.AUDIT,
    )
    assert event_id is not None
    activity_store.record_tag_changes(event_id, file="01.flac", changes={})
    assert activity_store.tag_changes_for([event_id]) == {}


def test_tag_changes_skips_an_unreadable_payload_without_losing_the_rest(tmp_path):
    """These records are permanent and unversioned, so one row written by a
    future (or corrupted) build must not take a whole album page down."""
    db = tmp_path / "a.db"
    activity_store.init(db)
    good = activity_store.append(
        message="tag.track file=01.flac",
        level=activity_store.Level.INFO,
        source=activity_store.Source.AUDIT,
    )
    bad = activity_store.append(
        message="tag.track file=02.flac",
        level=activity_store.Level.INFO,
        source=activity_store.Source.AUDIT,
    )
    assert good is not None and bad is not None
    activity_store.record_tag_changes(good, file="01.flac", changes={"title": ["a", "b"]})

    conn = activity_store._ensure()
    conn.execute(
        "INSERT INTO tag_changes (event_id, file, changes) VALUES (?, ?, ?)",
        (bad, "02.flac", "{not json"),
    )
    conn.commit()

    out = activity_store.tag_changes_for([good, bad])
    assert set(out) == {good}
    assert out[good].changes == {"title": ["a", "b"]}


def test_action_scope_correlates_activity_with_its_audit_records(tmp_path):
    """The whole point: one action's activity entry and the audit records
    underneath it share an id, and unscoped events stay uncorrelated."""
    from harmonist import audit

    activity_store.init(tmp_path / "a.db")
    with activity_store.action() as aid:
        activity.record("Re-tagged", album_id="rel-1")
        audit.record("sidecar.update", album_id="rel-1", mbid="old->new")
        audit.record("move", src="/a", dst="/b")
    activity.record("Unrelated, outside any action")

    detail = activity_store.audit_by_action([aid])
    # album_id is a structured column, not part of the message (see audit.record).
    assert [e.message for e in detail[aid]] == [
        "sidecar.update mbid=old->new",
        "move src=/a dst=/b",
    ]
    assert [e.album_id for e in detail[aid]] == ["rel-1", None]
    outside = next(e for e in activity_store.recent() if "Unrelated" in e.message)
    assert outside.action_id is None


def test_audit_by_action_groups_and_ignores_activity_rows(tmp_path):
    """Grouping is by action, and only AUDIT rows come back — the activity entry
    is the thing being annotated, not part of the annotation."""
    from harmonist import audit

    activity_store.init(tmp_path / "a.db")
    with activity_store.action() as a1:
        activity.record("first")
        audit.record("one")
    with activity_store.action() as a2:
        activity.record("second")
        audit.record("two")

    got = activity_store.audit_by_action([a1, a2])
    assert {k: [e.message for e in v] for k, v in got.items()} == {a1: ["one"], a2: ["two"]}
    assert activity_store.audit_by_action([]) == {}


def test_action_scopes_are_isolated_between_threads(tmp_path):
    """The sync and reconcile runners are plain Threads. They must NOT inherit a
    request's action id — each opens its own — or a background write would be
    filed under whatever request happened to be in flight."""
    import threading

    activity_store.init(tmp_path / "a.db")
    seen: dict[str, str | None] = {}

    def worker() -> None:
        seen["inherited"] = activity_store.current_action()
        with activity_store.action() as own:
            seen["own"] = own

    with activity_store.action() as outer:
        t = threading.Thread(target=worker)
        t.start()
        t.join()

    assert seen["inherited"] is None  # no leakage into the thread
    assert seen["own"] != outer  # it minted its own


def test_nested_action_scopes_keep_the_outermost_id(tmp_path):
    """A helper that opens its own scope inside a request must not fragment that
    request's records across two ids."""
    activity_store.init(tmp_path / "a.db")
    with activity_store.action() as outer:
        with activity_store.action() as inner:
            assert inner == outer
        assert activity_store.current_action() == outer
    assert activity_store.current_action() is None


# ---------- A broken store must not look like an empty one (#104) ----------


@pytest.fixture
def broken_store(monkeypatch):
    """Make every store operation fail the way a locked/corrupt DB would.

    Patching `_ensure` is enough: every read and write calls it from inside the
    same `try`, so the error surfaces exactly where a real sqlite failure would.
    """

    def boom():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(activity_store, "_ensure", boom)


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda: activity_store.recent(), id="recent"),
        pytest.param(lambda: activity_store.audit_by_action(["a"]), id="audit_by_action"),
        pytest.param(lambda: activity_store.resolve_alias("some-id"), id="resolve_alias"),
        pytest.param(lambda: activity_store.album_history("some-id"), id="album_history"),
    ],
)
def test_reads_raise_rather_than_returning_an_empty_result(broken_store, call):
    """Every read used to swallow sqlite3.Error and return []/{}/None, which the
    caller cannot tell from a genuine empty answer — the album page then claims
    "Nothing recorded for this album yet" over a broken database (#104)."""
    with pytest.raises(activity_store.StoreUnavailableError):
        call()


def test_resolve_alias_failure_is_not_reported_as_never_superseded(broken_store):
    """The sharpest case: None from resolve_alias means "this id was never
    superseded", which sends its only caller on to a 404. A DB error must not be
    able to say that about an album sitting on disk."""
    with pytest.raises(activity_store.StoreUnavailableError):
        activity_store.resolve_alias("old-id")


def test_writes_stay_best_effort_but_log_at_error(broken_store, caplog):
    """Recording must never abort the operation being recorded — but a dropped
    audit row makes every remaining row untrustworthy, so it can't be quiet.
    These were log.debug, i.e. invisible at default level AND below the feed
    mirror's WARNING threshold (#104, skill §5)."""
    caplog.set_level("DEBUG")
    activity_store.append(message="x", level=Level.INFO, source=Source.AUDIT)
    activity_store.record_alias("old", "new")
    activity_store.clear()  # teardown path — swallows too, but must be loud

    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 3, [r.message for r in caplog.records]
    assert all(r.exc_info for r in errors), "no traceback — the thing you want in 3 weeks"


def test_append_failure_does_not_re_enter_the_feed_mirror(broken_store, caplog):
    """The `_activity` flag on the failure log is load-bearing: without it the
    feed's WARNING+ mirror would call record() again, which fails again..."""
    caplog.set_level("DEBUG")
    activity_store.append(message="x", level=Level.INFO, source=Source.ACTIVITY)
    failures = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(failures) == 1
    assert getattr(failures[0], "_activity", False) is True


def test_mirrored_log_record_carries_the_album_it_names(caplog):
    """#260: a WARNING mirrored into the feed reaches the album's history when
    the call site says which album it is about.

    Without this the mirror called `record(msg, level)` and nothing else, so
    every mirrored line landed with `album_id=None` — present in the global feed,
    invisible to `album_history`, which selects by id.
    """
    activity.install_log_handler()
    logging.getLogger("harmonist.tagger").warning(
        "kept the existing per-track artwork",
        extra={"album_id": "rel-260", "album_label": "Some Artist — Some Album"},
    )

    history = activity_store.album_history("rel-260")
    assert [e.message for e in history] == ["kept the existing per-track artwork"]
    assert history[0].level == "warning"
    # The label rides along so the feed can render (and link) the album's name.
    assert history[0].album_label == "Some Artist — Some Album"


def test_mirrored_log_record_names_an_artist_in_words_of_its_own(caplog):
    """A log line identifies an artist by ID, which the feed's words mustn't:
    the entry says `activity_message`, against the artist the record names."""
    activity.install_log_handler()
    logging.getLogger("harmonist.web").warning(
        "could not read artist %s",
        "artist-1",
        extra={
            "artist_id": "artist-1",
            "artist_label": "Some Artist",
            "activity_message": "Couldn't read MusicBrainz",
        },
    )

    (entry,) = activity_store.artist_history("artist-1")
    assert (entry.message, entry.artist_label) == ("Couldn't read MusicBrainz", "Some Artist")
    assert entry.level == "warning"


def test_mirrored_log_record_without_an_album_still_reaches_the_feed():
    """The opt-in must not become a requirement: the overwhelming majority of
    WARNING+ records name no album, and they go on mirroring unattributed."""
    activity.install_log_handler()
    logging.getLogger("harmonist.sync").warning("sync could not reach Bandcamp")

    entry = next(e for e in activity.recent() if "reach Bandcamp" in e.message)
    assert (entry.album_id, entry.album_label) == (None, None)


def test_migrates_a_v6_database_in_place_keeping_its_rows(tmp_path):
    """The 6 -> 7 upgrade (mb_release_cache, #127): a v6 activity.db must gain
    the table in place and keep every existing row.

    A new TABLE rather than a new column, so there is nothing to back-fill and
    nothing to read as NULL — the check that matters is that the events written
    before the upgrade survive it, and that the new table works afterwards.

    Built by applying a PREFIX of the real _MIGRATIONS rather than hand-written
    DDL, so this test can't drift from what shipped.
    """
    db = tmp_path / "v6.db"
    conn = sqlite3.connect(db, isolation_level=None)
    for step in activity_store._MIGRATIONS[:6]:
        for stmt in step:
            conn.execute(stmt)
    conn.execute(
        "INSERT INTO events (ts, level, source, message, album_id) VALUES (?, ?, ?, ?, ?)",
        ("2026-08-01T00:00:00+00:00", "info", "activity", "written by v6", "rel-old"),
    )
    conn.execute("PRAGMA user_version = 6")
    conn.close()

    activity_store.init(db)  # should migrate 6 -> current

    assert _applied(db) == activity_store.SCHEMA_VERSION
    events = activity_store.recent()
    assert [e.message for e in events] == ["written by v6"]
    assert events[0].album_id == "rel-old"  # pre-existing data intact
    # ...and the upgraded DB round-trips the new table.
    activity_store.store_release("rel-x", "media", {"id": "rel-x", "title": "Geogaddi"})
    cached = activity_store.cached_release("rel-x", "media")
    assert cached is not None
    assert cached.payload["title"] == "Geogaddi"


def test_a_cached_release_is_keyed_on_the_includes_as_well_as_the_mbid():
    """One release fetched two ways is two rows. Harmonist asks for the full
    tracklist in one place and `url-rels` alone in another; serving one to a
    caller expecting the other is wrong data that still parses, which is worse
    than a miss."""
    activity_store.store_release("rel-1", "media+recordings", {"id": "rel-1", "shape": "full"})
    activity_store.store_release("rel-1", "url-rels", {"id": "rel-1", "shape": "urls"})

    full = activity_store.cached_release("rel-1", "media+recordings")
    urls = activity_store.cached_release("rel-1", "url-rels")
    assert full is not None and full.payload["shape"] == "full"
    assert urls is not None and urls.payload["shape"] == "urls"


def test_storing_a_release_again_refreshes_the_payload_and_the_clock():
    """The gardener compares a fresh fetch against the stored row and then
    overwrites it, so the row must always be "what MusicBrainz last said" rather
    than what it said first."""
    activity_store.store_release("rel-2", "media", {"id": "rel-2", "title": "Old"})
    first = activity_store.cached_release("rel-2", "media")
    activity_store.store_release("rel-2", "media", {"id": "rel-2", "title": "New"})
    second = activity_store.cached_release("rel-2", "media")

    assert first is not None and second is not None
    assert second.payload["title"] == "New"
    assert second.fetched_at >= first.fetched_at


def test_an_uncached_release_reads_as_none_not_as_an_empty_release():
    """None here means "not cached", and the caller answers it by fetching. It
    must never be confusable with "MusicBrainz has no such release"."""
    assert activity_store.cached_release("never-fetched", "media") is None


def test_an_unreadable_cache_row_reads_as_a_miss(tmp_path):
    """A row whose payload won't parse is a row that can't be served. The answer
    is the same as a miss — go and ask — rather than handing the tagger half a
    release."""
    activity_store.init(tmp_path / "corrupt.db")
    conn = activity_store._ensure()
    conn.execute(
        "INSERT INTO mb_release_cache (mbid, inc, fetched_at, payload) VALUES (?, ?, ?, ?)",
        ("rel-3", "media", "2026-08-01T00:00:00+00:00", "{not json"),
    )
    conn.commit()

    assert activity_store.cached_release("rel-3", "media") is None


def test_clear_empties_the_release_cache_too():
    """A demo re-seed or the next test would otherwise be served a payload
    fetched for a different catalogue — and be right to trust it, since rows are
    keyed by MBID and nothing about them is invalidated by the library changing
    underneath."""
    activity_store.store_release("rel-4", "media", {"id": "rel-4"})
    activity_store.store_release("rel-4", "url-rels", {"id": "rel-4"})

    activity_store.clear()

    assert activity_store.cached_release("rel-4", "media") is None
    assert activity_store.cached_release("rel-4", "url-rels") is None


# ---------------------------------------------------------------------------
# Ignored updates (#271)
# ---------------------------------------------------------------------------


def test_an_ignored_update_reads_back_with_the_version_it_was_ignored_at():
    """The version is the whole of the record. Without it an ignore could never
    lapse, and muting an album forever is precisely what this must not do."""
    activity_store.ignore_update("rel-1", release_version="v1")

    stored = activity_store.ignored_updates()["rel-1"]

    assert stored.album_id == "rel-1"
    assert stored.release_version == "v1"
    assert stored.ignored_at is not None


def test_ignoring_again_moves_the_bookmark_rather_than_adding_one():
    """MusicBrainz moved and the user ignored the new state of things too. One
    album is ignored at one version — a second row would leave the older
    bookmark able to mute an update that has already been superseded."""
    activity_store.ignore_update("rel-1", release_version="v1")

    activity_store.ignore_update("rel-1", release_version="v2")

    stored = activity_store.ignored_updates()
    assert list(stored) == ["rel-1"]
    assert stored["rel-1"].release_version == "v2"


def test_un_ignoring_removes_the_bookmark():
    """Both the undo and what a re-tag uses: once the files carry what
    MusicBrainz says there is nothing left to be waiting for."""
    activity_store.ignore_update("rel-1", release_version="v1")

    assert activity_store.unignore_update("rel-1") is True
    assert activity_store.ignored_updates() == {}
    assert activity_store.unignore_update("rel-1") is False


def test_a_failed_read_says_so_rather_than_reporting_nothing_ignored():
    """It would show more than it should rather than less — but it would state
    "nothing is ignored" as a fact, which is the confident lie #104 is about.
    The surface can say it doesn't know instead."""
    activity_store.ignore_update("rel-1", release_version="v1")
    activity_store._conn.close()  # as a locked or corrupt database presents

    with pytest.raises(activity_store.StoreUnavailableError):
        activity_store.ignored_updates()


def test_clear_drops_ignored_updates_too():
    """They name albums by id in the library being torn down, so one left
    behind would mute an update on an album that no longer exists — or, after a
    re-seed, on a different one."""
    activity_store.ignore_update("rel-1", release_version="v1")

    activity_store.clear()

    assert activity_store.ignored_updates() == {}


def test_migrates_a_v7_database_in_place_keeping_its_rows(tmp_path):
    """7 -> 8 (gardener_ignores): gains the table in place and keeps existing
    rows. Nothing is back-filled — nobody could have ignored an update before
    there was a button for it, and a library upgrading into this simply has
    none until someone presses one."""
    db = tmp_path / "v7.db"
    conn = sqlite3.connect(db, isolation_level=None)
    for step in activity_store._MIGRATIONS[:7]:
        for stmt in step:
            conn.execute(stmt)
    conn.execute(
        "INSERT INTO events (ts, level, source, message, album_id) VALUES (?, ?, ?, ?, ?)",
        ("2026-07-01T00:00:00+00:00", "info", "activity", "written by v7", "rel-old"),
    )
    conn.execute(
        "INSERT INTO mb_release_cache (mbid, inc, fetched_at, payload) VALUES (?, ?, ?, ?)",
        ("rel-old", "media", "2026-07-01T00:00:00+00:00", '{"id": "rel-old"}'),
    )
    conn.execute("PRAGMA user_version = 7")
    conn.close()

    activity_store.init(db)

    assert _applied(db) == activity_store.SCHEMA_VERSION
    events = activity_store.recent()
    assert [e.message for e in events] == ["written by v7"]  # pre-existing data intact
    assert activity_store.cached_release("rel-old", "media") is not None
    assert activity_store.ignored_updates() == {}


# ---------- the Cover Art Archive cache (#276) ----------


def test_migrates_a_v8_database_in_place_keeping_its_rows(tmp_path):
    """The 8 -> 9 upgrade, run the way a user's database meets it: an
    activity.db written by the previous build, opened by this one."""
    db = tmp_path / "v8.db"
    conn = sqlite3.connect(db, isolation_level=None)
    # Every migration up to 8, applied as that build would have left them.
    for statements in activity_store._MIGRATIONS[:8]:
        for sql in statements:
            conn.execute(sql)
    conn.execute(
        "INSERT INTO events (ts, level, source, message) VALUES (?, ?, ?, ?)",
        ("2026-07-01T00:00:00+00:00", "info", "activity", "written by v8"),
    )
    conn.execute("PRAGMA user_version = 8")
    conn.close()

    activity_store.init(db)

    assert _applied(db) == activity_store.SCHEMA_VERSION
    assert [e.message for e in activity_store.recent()] == ["written by v8"]
    # …and the new table is usable, having not existed a moment ago.
    assert activity_store.cached_cover_art("rel-1") is None


def test_an_unasked_release_has_no_stored_answer(tmp_path):
    activity_store.init(tmp_path / "a.db")
    assert activity_store.cached_cover_art("never-asked") is None


def test_storing_and_reading_back_an_answer(tmp_path):
    activity_store.init(tmp_path / "a.db")
    now = datetime.now(UTC)

    activity_store.store_cover_art(
        "rel-1",
        activity_store.CachedCoverArt(
            fetched_at=now,
            etag='"abc"',
            image_url="https://coverartarchive.org/release/rel-1/1.jpg",
            width=1400,
            height=1400,
            length=718000,
            mime="image/jpeg",
        ),
    )

    got = activity_store.cached_cover_art("rel-1")
    assert got is not None
    assert (got.width, got.height, got.length) == (1400, 1400, 718000)
    assert got.etag == '"abc"'
    assert got.has_art is True
    assert got.fetched_at == now


def test_the_archive_having_nothing_is_a_stored_answer(tmp_path):
    """ "Asked, and there is none" must be remembered, or every check asks
    again — and it is the commonest answer for a private Bandcamp release."""
    activity_store.init(tmp_path / "a.db")

    activity_store.store_cover_art(
        "rel-2", activity_store.CachedCoverArt(fetched_at=datetime.now(UTC))
    )

    got = activity_store.cached_cover_art("rel-2")
    assert got is not None
    assert got.has_art is False


def test_re_asking_replaces_the_stored_answer(tmp_path):
    activity_store.init(tmp_path / "a.db")
    first = datetime(2026, 1, 1, tzinfo=UTC)
    second = datetime(2026, 6, 1, tzinfo=UTC)
    activity_store.store_cover_art(
        "rel-3", activity_store.CachedCoverArt(fetched_at=first, width=500, height=500)
    )

    activity_store.store_cover_art(
        "rel-3", activity_store.CachedCoverArt(fetched_at=second, width=1400, height=1400)
    )

    got = activity_store.cached_cover_art("rel-3")
    assert got is not None
    assert (got.fetched_at, got.width) == (second, 1400)


def test_migrates_a_v9_database_in_place_keeping_its_answers(tmp_path):
    """The 9 -> 10 upgrade: a stored Cover Art Archive answer written before
    `source` existed survives, and reads as the release's, which is the only
    listing that build ever asked (#434)."""
    db = tmp_path / "v9.db"
    conn = sqlite3.connect(db, isolation_level=None)
    for statements in activity_store._MIGRATIONS[:9]:
        for sql in statements:
            conn.execute(sql)
    conn.execute(
        "INSERT INTO caa_cache (mbid, fetched_at, etag, image_url, width, height, length, mime) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "rel-old",
            "2026-07-01T00:00:00+00:00",
            '"e"',
            "http://x/1.jpg",
            500,
            500,
            1024,
            "image/jpeg",
        ),
    )
    conn.execute("PRAGMA user_version = 9")
    conn.close()

    activity_store.init(db)

    assert _applied(db) == activity_store.SCHEMA_VERSION
    got = activity_store.cached_cover_art("rel-old")
    assert got is not None
    assert (got.width, got.etag) == (500, '"e"')
    assert got.source is None
    assert got.from_release_group is False  # NULL reads as the release's


@pytest.mark.parametrize("replace", ["file", "memory"])
@pytest.mark.parametrize("operation", ["append", "store_release", "recent", "cached_release"])
def test_queued_operation_uses_replacement_connection(tmp_path, monkeypatch, replace, operation):
    """A caller waiting for the store lock must not retain the retired DB."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    queued = threading.Event()
    resume = threading.Event()
    lock = activity_store._LOCK

    class GateLock:
        def __enter__(self):
            if threading.current_thread().name.startswith("queued-store"):
                queued.set()
                assert resume.wait(5)
            lock.acquire()

        def __exit__(self, *args):
            lock.release()

    monkeypatch.setattr(activity_store, "_LOCK", GateLock())
    payload = {"id": "release"}

    def run():
        if operation == "append":
            return activity_store.append(message="queued", level=Level.INFO, source=Source.ACTIVITY)
        if operation == "store_release":
            return activity_store.store_release("release", "urls", payload)
        if operation == "recent":
            return [e.message for e in activity_store.recent()]
        return activity_store.cached_release("release", "urls")

    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="queued-store") as pool:
        future = pool.submit(run)
        try:
            assert queued.wait(5)
            if replace == "file":
                activity_store.init(tmp_path / "replacement.db")
            else:
                activity_store.init_memory()
            activity_store.append(message="replacement", level=Level.INFO, source=Source.ACTIVITY)
            activity_store.store_release("release", "urls", {"id": "before"})
        finally:
            resume.set()
        result = future.result(timeout=5)
    if operation == "append":
        assert result is not None
        assert [e.message for e in activity_store.recent()] == ["queued", "replacement"]
    elif operation == "store_release":
        # The write must succeed, not just leave the row seeded above unchanged.
        assert activity_store.cached_release("release", "urls").payload == payload
    elif operation == "recent":
        assert result == ["replacement"]
    else:
        assert result is not None
        assert result.payload == {"id": "before"}


@pytest.mark.parametrize("replace", ["file", "memory"])
def test_connection_close_excludes_other_store_operations(tmp_path, monkeypatch, replace):
    """Closing a retired connection belongs to the same critical section."""
    from concurrent.futures import ThreadPoolExecutor

    close = activity_store._close_quietly
    acquired = []

    def probe_lock():
        available = activity_store._LOCK.acquire(blocking=False)
        if available:
            activity_store._LOCK.release()
        return available

    def observed_close(conn):
        with ThreadPoolExecutor(max_workers=1) as pool:
            acquired.append(pool.submit(probe_lock).result(timeout=5))
        close(conn)

    monkeypatch.setattr(activity_store, "_close_quietly", observed_close)
    if replace == "file":
        activity_store.init(tmp_path / "replacement.db")
    else:
        activity_store.init_memory()
    assert acquired == [False], "another operation could enter while close was running"


def test_migrates_a_v10_database_in_place_keeping_its_answers(tmp_path):
    """The 10 -> 11 upgrade (#886): a stored Cover Art Archive answer survives,
    with no digest and no replaced front, which is what it knew."""
    db = tmp_path / "v10.db"
    conn = sqlite3.connect(db, isolation_level=None)
    for statements in activity_store._MIGRATIONS[:10]:
        for sql in statements:
            conn.execute(sql)
    conn.execute(
        "INSERT INTO caa_cache (mbid, fetched_at, etag, image_url, width, height, length, mime, "
        "source) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "rel-old",
            "2026-07-01T00:00:00+00:00",
            '"e"',
            "http://x/1.jpg",
            500,
            500,
            1024,
            "image/jpeg",
            "release",
        ),
    )
    conn.execute("PRAGMA user_version = 10")
    conn.close()

    activity_store.init(db)

    assert _applied(db) == activity_store.SCHEMA_VERSION
    got = activity_store.cached_cover_art("rel-old")
    assert got is not None
    assert (got.image_url, got.width, got.source) == ("http://x/1.jpg", 500, "release")
    assert got.digest is None
    assert got.replaced is None


def test_a_replaced_front_reads_back_as_it_was_stored():
    replaced = activity_store.ReplacedFront(
        image_url="http://x/old.jpg", digest="d", width=1200, height=1200, length=240690
    )
    activity_store.store_cover_art(
        "rel",
        activity_store.CachedCoverArt(
            fetched_at=datetime.now(UTC),
            image_url="http://x/new.jpg",
            digest="n",
            replaced=replaced,
        ),
    )

    got = activity_store.cached_cover_art("rel")
    assert got is not None
    assert (got.digest, got.replaced) == ("n", replaced)


def test_migrates_a_v11_database_in_place_keeping_its_answers(tmp_path):
    """The 11 -> 12 upgrade (#888): a stored answer survives, and the new table
    of squished images starts empty, since nothing was squished before it."""
    db = tmp_path / "v11.db"
    conn = sqlite3.connect(db, isolation_level=None)
    for statements in activity_store._MIGRATIONS[:11]:
        for sql in statements:
            conn.execute(sql)
    conn.execute(
        "INSERT INTO caa_cache (mbid, fetched_at, image_url, digest) VALUES (?, ?, ?, ?)",
        ("rel-old", "2026-10-01T00:00:00+00:00", "http://x/1.jpg", "d1"),
    )
    conn.execute("PRAGMA user_version = 11")
    conn.close()

    activity_store.init(db)

    assert _applied(db) == activity_store.SCHEMA_VERSION
    got = activity_store.cached_cover_art("rel-old")
    assert got is not None and got.digest == "d1"
    assert activity_store.derived_images() == {}


def test_a_squished_image_reads_back_as_its_original():
    activity_store.record_derived_image("squished", original="original")
    activity_store.record_derived_image("other", original="original")

    assert activity_store.derived_images() == {"squished": "original", "other": "original"}

    # Recording the same squish again changes nothing.
    activity_store.record_derived_image("squished", original="original")
    assert activity_store.derived_images() == {"squished": "original", "other": "original"}


def test_clear_forgets_squished_images():
    activity_store.record_derived_image("squished", original="original")
    activity_store.clear()
    assert activity_store.derived_images() == {}


def test_reading_squished_images_from_a_broken_store_is_an_error(monkeypatch):
    def broken() -> sqlite3.Connection:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(activity_store, "_ensure", broken)
    with pytest.raises(activity_store.StoreUnavailableError):
        activity_store.derived_images()


def test_migrates_a_v12_database_in_place_keeping_its_rows(tmp_path):
    """The 12 -> 13 upgrade (#981): an album's events survive with no artist,
    and the NFO and artist tables start empty and work."""
    db = tmp_path / "v12.db"
    conn = sqlite3.connect(db, isolation_level=None)
    for statements in activity_store._MIGRATIONS[:12]:
        for sql in statements:
            conn.execute(sql)
    conn.execute(
        "INSERT INTO events (ts, level, source, message, album_id) VALUES (?, ?, ?, ?, ?)",
        ("2026-11-01T00:00:00+00:00", "info", "activity", "written by v12", "rel-old"),
    )
    conn.execute("PRAGMA user_version = 12")
    conn.close()

    activity_store.init(db)

    assert _applied(db) == activity_store.SCHEMA_VERSION
    (event,) = activity_store.recent()
    assert (event.message, event.album_id) == ("written by v12", "rel-old")
    assert (event.artist_id, event.artist_label) == (None, None)
    assert activity_store.artist_history("rel-old") == []


def _nfo_write(key_before: str, key_after: str, changes: dict[str, list[str | None]]) -> int:
    with activity_store.action():
        activity.record("Identified", artist_id=key_after, artist_label="Carol")
        event = audit.record("nfo.write", artist_id=key_after, file="Carol/artist.nfo")
        assert event is not None
        activity_store.record_nfo_changes(
            event, file="Carol/artist.nfo", key_before=key_before, changes=changes
        )
    return event


def test_an_nfo_write_shows_on_the_page_it_left_and_the_page_it_reached():
    event = _nfo_write("path-hash", "art-1", {"musicbrainzartistid": [None, "art-1"]})
    for key in ("path-hash", "art-1"):
        assert sorted(e.message for e in activity_store.artist_history(key)) == [
            "Identified",
            "nfo.write file=Carol/artist.nfo",
        ]
    detail = activity_store.nfo_changes_for([event])[event]
    assert (detail.file, detail.key_before, detail.changes) == (
        "Carol/artist.nfo",
        "path-hash",
        {"musicbrainzartistid": [None, "art-1"]},
    )
    assert activity_store.artist_history("art-2") == []


def test_a_page_key_leads_to_where_its_file_went_newest_write_first():
    _nfo_write("path-hash", "art-1", {"musicbrainzartistid": [None, "art-1"]})
    _nfo_write("art-1", "path-hash", {"musicbrainzartistid": ["art-1", None]})
    _nfo_write("path-hash", "art-2", {"musicbrainzartistid": [None, "art-2"]})
    assert activity_store.artist_successors("path-hash") == ["art-2"]
    # Back where it started is where the walk stops, rather than going round.
    assert activity_store.artist_successors("art-1") == ["path-hash", "art-2"]
    assert activity_store.artist_successors("never-written") == []


def test_migrates_a_v13_database_in_place_keeping_its_nfo_writes(tmp_path):
    """The 13 -> 14 upgrade (#1018): a write recorded before sources were kept
    survives, with none."""
    db = tmp_path / "v13.db"
    conn = sqlite3.connect(db, isolation_level=None)
    for statements in activity_store._MIGRATIONS[:13]:
        for sql in statements:
            conn.execute(sql)
    conn.execute(
        "INSERT INTO events (id, ts, level, source, message, artist_id) VALUES (?, ?, ?, ?, ?, ?)",
        (7, "2026-11-01T00:00:00+00:00", "info", "audit", "nfo.write", "art-1"),
    )
    conn.execute(
        "INSERT INTO nfo_changes (event_id, file, key_before, changes) VALUES (?, ?, ?, ?)",
        (7, "Carol/artist.nfo", "path-hash", '{"name": [null, "Carol"]}'),
    )
    conn.execute("PRAGMA user_version = 13")
    conn.close()

    activity_store.init(db)

    assert _applied(db) == activity_store.SCHEMA_VERSION
    detail = activity_store.nfo_changes_for([7])[7]
    assert (detail.file, detail.changes, detail.sources) == (
        "Carol/artist.nfo",
        {"name": [None, "Carol"]},
        {},
    )


def test_an_nfo_write_keeps_where_each_sourced_field_came_from():
    with activity_store.action():
        event = audit.record("nfo.write", artist_id="art-1", file="Carol/artist.nfo")
        assert event is not None
        activity_store.record_nfo_changes(
            event,
            file="Carol/artist.nfo",
            key_before="path-hash",
            changes={"biography": [None, "Bio"], "name": [None, "Carol"]},
            sources={"biography": {"url": "https://en.wikipedia.org/wiki/Carol", "revision": "42"}},
        )
    assert activity_store.nfo_changes_for([event])[event].sources == {
        "biography": {"url": "https://en.wikipedia.org/wiki/Carol", "revision": "42"}
    }


def test_clear_drops_nfo_changes():
    event = _nfo_write("path-hash", "art-1", {"name": [None, "Carol"]})
    activity_store.clear()
    assert activity_store.nfo_changes_for([event]) == {}


def test_migrates_a_v14_database_in_place_with_no_artists_stored(tmp_path):
    """The 14 -> 15 upgrade (#1022): the artist store starts empty and works,
    and what was there before is kept."""
    db = tmp_path / "v14.db"
    conn = sqlite3.connect(db, isolation_level=None)
    for statements in activity_store._MIGRATIONS[:14]:
        for sql in statements:
            conn.execute(sql)
    conn.execute(
        "INSERT INTO events (ts, level, source, message, artist_id) VALUES (?, ?, ?, ?, ?)",
        ("2026-11-01T00:00:00+00:00", "info", "activity", "written by v14", "art-1"),
    )
    conn.execute("PRAGMA user_version = 14")
    conn.close()

    activity_store.init(db)

    assert _applied(db) == activity_store.SCHEMA_VERSION
    assert [e.message for e in activity_store.artist_history("art-1")] == ["written by v14"]
    assert activity_store.cached_artist("art-1") is None
    activity_store.store_artist("art-1", {"id": "art-1", "name": "Carol"})
    stored = activity_store.cached_artist("art-1")
    assert stored is not None and stored.payload == {"id": "art-1", "name": "Carol"}


def test_migrates_a_v15_database_in_place_keeping_its_nfo_writes_and_artists(tmp_path):
    """The 15 -> 16 upgrade (#1020): a write and an artist stored before it
    read back as they were, with no picture, and a picture is kept after."""
    db = tmp_path / "v15.db"
    conn = sqlite3.connect(db, isolation_level=None)
    for statements in activity_store._MIGRATIONS[:15]:
        for sql in statements:
            conn.execute(sql)
    conn.execute(
        "INSERT INTO events (ts, level, source, message, artist_id) VALUES (?, ?, ?, ?, ?)",
        ("2026-11-01T00:00:00+00:00", "info", "audit", "nfo.write", "art-1"),
    )
    (event,) = conn.execute("SELECT max(id) FROM events").fetchone()
    conn.execute(
        "INSERT INTO nfo_changes (event_id, file, key_before, changes, sources) "
        "VALUES (?, ?, ?, ?, NULL)",
        (event, "Carol/artist.nfo", "path-1", '{"name": [null, "Carol"]}'),
    )
    conn.execute(
        "INSERT INTO mb_artist_cache (mbid, fetched_at, payload, biography) VALUES (?, ?, ?, NULL)",
        ("art-1", "2026-11-01T00:00:00+00:00", '{"id": "art-1"}'),
    )
    conn.execute("PRAGMA user_version = 15")
    conn.close()

    activity_store.init(db)

    assert _applied(db) == activity_store.SCHEMA_VERSION
    record = activity_store.nfo_changes_for([event])[event]
    assert record.changes == {"name": [None, "Carol"]}
    assert record.picture is None
    stored = activity_store.cached_artist("art-1")
    assert stored is not None and stored.payload == {"id": "art-1"} and stored.picture is None
    activity_store.store_artist_picture("art-1", {"status": "missing", "item": None})
    stored = activity_store.cached_artist("art-1")
    assert stored is not None and stored.picture == {"status": "missing", "item": None}


def test_a_write_that_only_put_a_picture_beside_the_file_is_recorded():
    """A picture is part of the write that fetched it (#1020), and recorded
    with it even when no field of the file changed."""
    picture = {
        "file": "artist.jpg",
        "digest": "abc",
        "added": True,
        "source": "fanart.tv",
        "url": "https://fanart.tv/artist/art-1/",
    }
    with activity_store.action():
        event = audit.record("nfo.write", artist_id="art-1", file="Carol/artist.nfo")
        assert event is not None
        activity_store.record_nfo_changes(
            event, file="Carol/artist.nfo", key_before="art-1", changes={}, picture=picture
        )
    record = activity_store.nfo_changes_for([event])[event]
    assert record.changes == {}
    assert record.picture == picture


#: What the NFO's `<thumb>` held around a write that gave it an address (#1433).
THUMB = {
    "before": [],
    "after": [{"after": 2, "xml": "\n  <thumb>https://a/1</thumb>", "address": "https://a/1"}],
    "nfo": ["digest-before", "digest-after"],
}


def test_a_write_that_only_changed_the_images_address_is_recorded():
    """Nothing else says it happened: no field or picture changed with it."""
    event = audit.record("nfo.write", artist_id="art-1", file="Carol/artist.nfo")
    assert event is not None
    assert activity_store.record_nfo_changes(
        event, file="Carol/artist.nfo", key_before="art-1", changes={}, thumb=THUMB
    )
    record = activity_store.nfo_changes_for([event])[event]
    assert (record.changes, record.picture, record.thumb) == ({}, None, THUMB)


@pytest.mark.parametrize(
    "stored",
    [
        "{",
        "[]",
        '{"before": []}',
        '{"before": [], "after": ["https://a/1"]}',
        '{"before": [], "after": [{"after": "2", "xml": "<thumb/>", "address": ""}]}',
        '{"before": [], "after": [], "nfo": ["only one"]}',
    ],
)
def test_an_address_that_wont_read_costs_only_itself(caplog, stored):
    event = _nfo_write("path-hash", "art-1", {"name": [None, "Carol"]})
    store = activity_store._ensure()
    store.execute("UPDATE nfo_changes SET thumb = ? WHERE event_id = ?", (stored, event))
    store.commit()
    record = activity_store.nfo_changes_for([event])[event]
    assert (record.changes, record.thumb) == ({"name": [None, "Carol"]}, None)
    (said,) = [r for r in caplog.records if r.name == "harmonist.activity_store"]
    assert said.levelno == logging.WARNING and said._activity  # Not in the Activity feed.


def test_upgrades_in_place_to_keep_an_images_address(tmp_path):
    """A row without the column is a write that left the address alone: one from
    before the upgrade, or by an older build gone back to since."""
    steps = activity_store._MIGRATIONS
    before = next(i for i, step in enumerate(steps) if any("COLUMN thumb" in sql for sql in step))
    db = tmp_path / "before.db"
    older = (
        "INSERT INTO nfo_changes (event_id, file, key_before, changes, sources, picture, created) "
        "VALUES (?, 'Carol/artist.nfo', 'art-1', '{\"name\": [null, \"Carol\"]}', NULL, NULL, 'd')"
    )
    with sqlite3.connect(db) as conn:
        for sql in itertools.chain.from_iterable(steps[:before]):
            conn.execute(sql)
        conn.execute("CREATE TABLE schema_version (applied INTEGER NOT NULL)")
        conn.execute("INSERT INTO schema_version VALUES (?)", (before,))
        conn.execute(f"PRAGMA user_version = {activity_store.OLDEST_USABLE}")
        conn.executemany(
            "INSERT INTO events (ts, level, source, message, artist_id) "
            "VALUES ('2026-12-30T00:00:00+00:00', 'info', 'audit', ?, 'art-1')",
            [("before the upgrade",), ("by an older build since",)],
        )
        conn.execute(older, (1,))

    for _ in ("upgrade", "open again"):
        activity_store.init(db)
        assert _applied(db) == activity_store.SCHEMA_VERSION
    with sqlite3.connect(db) as conn:
        conn.execute(older, (2,))

    for record in activity_store.nfo_changes_for([1, 2]).values():
        assert (record.changes, record.created) == ({"name": [None, "Carol"]}, "d")
        assert record.thumb is None
    assert len(activity_store.artist_history("art-1")) == 2


def test_an_artist_is_stored_with_when_it_was_read_and_what_its_biography_lookup_found():
    activity_store.store_artist("art-1", {"id": "art-1", "name": "Carol"})
    first = activity_store.cached_artist("art-1")
    assert first is not None and first.biography is None
    lookup = {"item": "Q1", "languages": ["en"], "status": "missing"}
    activity_store.store_artist_biography("art-1", lookup)
    # A later read of the artist keeps what the lookup found, and the clock moves.
    activity_store.store_artist("art-1", {"id": "art-1", "name": "Carol (renamed)"})
    again = activity_store.cached_artist("art-1")
    assert again is not None
    assert again.payload["name"] == "Carol (renamed)"
    assert again.biography == lookup
    assert again.fetched_at >= first.fetched_at


def test_an_artist_store_that_cant_be_read_says_so(monkeypatch):
    """The page would otherwise say "not yet" for an artist read yesterday."""
    activity_store.store_artist("art-1", {"id": "art-1"})

    def broken():
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(activity_store, "_ensure", broken)
    with pytest.raises(activity_store.StoreUnavailableError):
        activity_store.cached_artist("art-1")


def test_clear_drops_stored_artists():
    activity_store.store_artist("art-1", {"id": "art-1"})
    activity_store.clear()
    assert activity_store.cached_artist("art-1") is None


@pytest.mark.parametrize(
    "read",
    [
        lambda: activity_store.artist_history("art-1"),
        lambda: activity_store.artist_successors("art-1"),
        lambda: activity_store.nfo_changes_for([1]),
    ],
    ids=["history", "successors", "changes"],
)
def test_reading_artist_history_from_a_broken_store_is_an_error(monkeypatch, read):
    def broken() -> sqlite3.Connection:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(activity_store, "_ensure", broken)
    with pytest.raises(activity_store.StoreUnavailableError):
        read()


# ---------- ignored artist updates (#1078) ----------


def test_an_ignored_artist_update_reads_back_with_the_answer_it_was_ignored_at():
    """Keyed by MBID, beside the albums' ignores, and moved rather than added
    to when the user ignores a newer answer."""
    activity_store.ignore_artist_update("art-1", answer_version="v1")
    activity_store.ignore_artist_update("art-1", answer_version="v2")

    stored = activity_store.ignored_artist_updates()

    assert list(stored) == ["art-1"]
    assert (stored["art-1"].mbid, stored["art-1"].answer_version) == ("art-1", "v2")
    # An album's ignores are a list of their own.
    assert activity_store.ignored_updates() == {}


def test_un_ignoring_an_artist_update_removes_the_bookmark():
    activity_store.ignore_artist_update("art-1", answer_version="v1")

    assert activity_store.unignore_artist_update("art-1") is True
    assert activity_store.ignored_artist_updates() == {}
    assert activity_store.unignore_artist_update("art-1") is False


def test_a_failed_read_of_ignored_artist_updates_says_so():
    activity_store.ignore_artist_update("art-1", answer_version="v1")
    activity_store._conn.close()  # as a locked or corrupt database presents

    with pytest.raises(activity_store.StoreUnavailableError):
        activity_store.ignored_artist_updates()


def test_clear_drops_ignored_artist_updates_too():
    activity_store.ignore_artist_update("art-1", answer_version="v1")
    activity_store.clear()
    assert activity_store.ignored_artist_updates() == {}


def test_migrates_a_v16_database_in_place_with_no_artist_ignores(tmp_path):
    """The 16 -> 17 upgrade (#1078): nothing ignored yet, an album's ignore and
    a stored artist kept, and ignoring an artist's update works."""
    db = tmp_path / "v16.db"
    conn = sqlite3.connect(db, isolation_level=None)
    for statements in activity_store._MIGRATIONS[:16]:
        for sql in statements:
            conn.execute(sql)
    conn.execute(
        "INSERT INTO gardener_ignores (album_id, release_version, ignored_at) VALUES (?, ?, ?)",
        ("rel-1", "v1", "2026-11-01T00:00:00+00:00"),
    )
    conn.execute(
        "INSERT INTO mb_artist_cache (mbid, fetched_at, payload) VALUES (?, ?, ?)",
        ("art-1", "2026-11-01T00:00:00+00:00", '{"id": "art-1"}'),
    )
    conn.execute("PRAGMA user_version = 16")
    conn.close()

    activity_store.init(db)

    assert _applied(db) == activity_store.SCHEMA_VERSION
    assert activity_store.ignored_updates()["rel-1"].release_version == "v1"
    assert activity_store.cached_artist("art-1") is not None
    assert activity_store.ignored_artist_updates() == {}
    activity_store.ignore_artist_update("art-1", answer_version="a1")
    assert activity_store.ignored_artist_updates()["art-1"].answer_version == "a1"

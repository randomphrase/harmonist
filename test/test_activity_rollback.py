"""Going back to an older Harmonist keeps its history (#1178).

An upgrade migrates `activity.db` in place, so what an older build does with the
file afterwards is decided by the newer one. `_open_as_released` stands in for
the older build: it is the rule every release up to 1.36.0 opens the file by.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from harmonist import activity_store
from harmonist.activity_store import Level, Source

#: The schema each of these releases shipped with.
V1_34, V1_35, V1_36 = 13, 15, 17


@pytest.fixture(autouse=True)
def _reset_store():
    yield
    activity_store.init_memory()


def _open_as_released(db: Path, schema: int) -> sqlite3.Connection:
    """Open `db` as a release up to 1.36.0 does, whose own schema is `schema`:
    refuse a higher `user_version`, and apply every migration above a lower one."""
    conn = sqlite3.connect(db, isolation_level=None)
    (version,) = conn.execute("PRAGMA user_version").fetchone()
    if version > schema:
        conn.close()
        raise RuntimeError(f"schema is at v{version}, newer than v{schema}")
    for target in range(version, schema):
        for statement in activity_store._MIGRATIONS[target]:
            conn.execute(statement)
        conn.execute(f"PRAGMA user_version = {target + 1}")
    return conn


def _record_as_released(db: Path, schema: int, message: str) -> None:
    conn = _open_as_released(db, schema)
    conn.execute(
        "INSERT INTO events (ts, level, source, message) VALUES (?, ?, ?, ?)",
        ("2026-12-01T00:00:00+00:00", "info", "activity", message),
    )
    conn.close()


def _messages_as_released(db: Path, schema: int) -> list[str]:
    conn = _open_as_released(db, schema)
    try:
        return [m for (m,) in conn.execute("SELECT message FROM events ORDER BY id")]
    finally:
        conn.close()


def _record(message: str) -> None:
    activity_store.append(message=message, level=Level.INFO, source=Source.ACTIVITY)


def _messages() -> list[str]:
    return [e.message for e in reversed(activity_store.recent())]


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "activity.db"


def test_1_35_0_opens_the_history_after_an_upgrade(db):
    _record_as_released(db, V1_35, "before")
    activity_store.init(db)
    _record("after the upgrade")

    assert _messages_as_released(db, V1_35) == ["before", "after the upgrade"]


def test_upgrading_again_after_going_back_keeps_everything(db):
    """The half a lowered version number alone gets wrong: the second upgrade
    must not apply migrations the file has already had."""
    _record_as_released(db, V1_35, "before")
    activity_store.init(db)
    activity_store.ignore_artist_update("art-1", answer_version="a1")
    _record_as_released(db, V1_35, "after going back")

    activity_store.init(db)

    assert _messages() == ["before", "after going back"]
    assert list(activity_store.ignored_artist_updates()) == ["art-1"]


def test_upgrading_from_1_37_keeps_history_and_the_new_audio_cache(db):
    # v1.37.0 knew 20 migrations and kept the compatibility floor separately.
    with sqlite3.connect(db) as conn:
        for step in activity_store._MIGRATIONS[:20]:
            for statement in step:
                conn.execute(statement)
        conn.execute("CREATE TABLE schema_version (applied INTEGER NOT NULL)")
        conn.execute("INSERT INTO schema_version VALUES (20)")
        conn.execute("PRAGMA user_version = 15")
    _record_as_released(db, V1_35, "before")
    activity_store.init(db)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT applied FROM schema_version").fetchone() == (
            activity_store.SCHEMA_VERSION,
        )
        conn.execute(
            "INSERT INTO acoustid_cache (path, signature, fingerprint, duration) VALUES ('a','s','AQAB',182)"
        )
    _record_as_released(db, V1_35, "older reader")
    activity_store.init(db)
    assert _messages() == ["before", "older reader"]
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT fingerprint, response FROM acoustid_cache").fetchone() == (
            "AQAB",
            None,
        )


def test_a_database_1_36_0_opened_can_go_back_to_1_35_0(db):
    _record_as_released(db, V1_36, "on 1.36.0")
    with pytest.raises(RuntimeError):
        _open_as_released(db, V1_35)

    activity_store.init(db)

    assert _messages() == ["on 1.36.0"]
    assert _messages_as_released(db, V1_35) == ["on 1.36.0"]


def test_a_migration_an_older_build_finished_is_not_applied_again(db, monkeypatch):
    """An upgrade from 1.34.0 that fails part-way leaves a file 1.35.0 can
    still migrate by itself, without knowing to record that it did."""
    _record_as_released(db, V1_34, "on 1.34.0")
    with monkeypatch.context() as broken:
        broken.setattr(
            activity_store,
            "_MIGRATIONS",
            (*activity_store._MIGRATIONS[:V1_34], ("CREATE INDEX i ON no_such_table (x)",)),
        )
        broken.setattr(activity_store, "SCHEMA_VERSION", V1_34 + 1)
        conn = sqlite3.connect(db, isolation_level=None)
        with pytest.raises(sqlite3.OperationalError):
            activity_store._migrate(conn)
        conn.close()
    _record_as_released(db, V1_35, "on 1.35.0")

    activity_store.init(db)

    assert _messages() == ["on 1.34.0", "on 1.35.0"]
    assert _messages_as_released(db, V1_35) == ["on 1.34.0", "on 1.35.0"]


@contextmanager
def _a_newer_build(
    monkeypatch: pytest.MonkeyPatch, migration: str, *, usable: int | None = None
) -> Iterator[None]:
    """Run as the build after this one, whose schema has `migration` added."""
    with monkeypatch.context() as m:
        m.setattr(activity_store, "_MIGRATIONS", (*activity_store._MIGRATIONS, (migration,)))
        m.setattr(activity_store, "SCHEMA_VERSION", activity_store.SCHEMA_VERSION + 1)
        if usable is not None:
            m.setattr(activity_store, "OLDEST_USABLE", usable)
        yield


def test_this_build_opens_a_newer_database_that_only_had_things_added(db, monkeypatch):
    adds = "ALTER TABLE events ADD COLUMN extra TEXT"
    with _a_newer_build(monkeypatch, adds):
        activity_store.init(db)
        _record("on the newer build")

    activity_store.init(db)
    _record("on this build")
    assert _messages() == ["on the newer build", "on this build"]

    with _a_newer_build(monkeypatch, adds):
        activity_store.init(db)
        assert _messages() == ["on the newer build", "on this build"]


def test_this_build_refuses_a_newer_database_it_cannot_use(db, monkeypatch):
    """A newer build that had to raise the oldest usable version is refused,
    and its file left alone."""
    renames = "ALTER TABLE events RENAME COLUMN message TO text"
    newer = activity_store.SCHEMA_VERSION + 1
    with _a_newer_build(monkeypatch, renames, usable=newer):
        activity_store.init(db)
        activity_store.init_memory()
    before = db.read_bytes()

    activity_store.init(db)
    _record("kept in memory")

    assert _messages() == ["kept in memory"]
    assert db.read_bytes() == before


def _schema_after(migrations: int) -> dict[str, tuple[dict[str, tuple], set[tuple[str, ...]]]]:
    """Each table's columns, and the column sets it holds unique, after that
    many migrations."""
    conn = sqlite3.connect(":memory:", isolation_level=None)
    for step in activity_store._MIGRATIONS[:migrations]:
        for statement in step:
            conn.execute(statement)
    tables = [
        name
        for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
    ]
    schema = {}
    for table in tables:
        columns = {row[1]: row[2:] for row in conn.execute(f"PRAGMA table_info({table})")}
        unique = {
            tuple(col[2] for col in conn.execute(f"PRAGMA index_info({index[1]})"))
            for index in conn.execute(f"PRAGMA index_list({table})")
            if index[2]
        }
        schema[table] = (columns, unique)
    conn.close()
    return schema


def test_migrations_past_the_oldest_usable_version_only_add():
    """What lets an older build keep using the file. A migration that fails this
    has to raise `OLDEST_USABLE` to its own version, which costs everyone on an
    older build their way back: see the schema-migration skill first."""
    old = _schema_after(activity_store.OLDEST_USABLE)
    new = _schema_after(activity_store.SCHEMA_VERSION)

    for table, (columns, unique) in old.items():
        assert table in new, f"{table} was dropped or renamed"
        new_columns, new_unique = new[table]
        for name, definition in columns.items():
            assert new_columns.get(name) == definition, f"{table}.{name} changed"
        assert new_unique == unique, f"what {table} holds unique changed"
        for name in new_columns.keys() - columns.keys():
            _type, not_null, default, primary_key = new_columns[name]
            assert not primary_key, f"{table}.{name} joined the primary key"
            assert not not_null or default is not None, (
                f"an older build's INSERT INTO {table} would fail on {name}"
            )


def test_an_upgrade_older_builds_cannot_follow_keeps_a_copy(db):
    """1.34.0 can't use a file at 1.35.0's schema, so it gets the one it had."""
    _record_as_released(db, V1_34, "on 1.34.0")

    activity_store.init(db)
    _record("after the upgrade")

    copy = db.with_name("activity.db.schema-13")
    assert _messages_as_released(copy, V1_34) == ["on 1.34.0"]
    assert _messages() == ["on 1.34.0", "after the upgrade"]


def test_an_upgrade_older_builds_can_follow_keeps_no_copy(db):
    _record_as_released(db, V1_35, "on 1.35.0")

    activity_store.init(db)
    activity_store.init(db)
    activity_store.init_memory()

    assert [p.name for p in db.parent.iterdir() if "schema-" in p.name] == []


def test_the_copy_is_replaced_when_the_same_upgrade_happens_again(db):
    """Someone who put the copy back and carried on has a newer history to keep."""
    _record_as_released(db, V1_34, "first")
    activity_store.init(db)
    activity_store.init_memory()
    copy = db.with_name("activity.db.schema-13")
    for leftover in db.parent.glob("activity.db-*"):
        leftover.unlink()
    copy.replace(db)
    _record_as_released(db, V1_34, "second")

    activity_store.init(db)

    assert _messages_as_released(copy, V1_34) == ["first", "second"]


def test_a_copy_that_cannot_be_made_is_reported_and_the_upgrade_goes_on(db, caplog):
    """Refusing the upgrade instead would cost the history it's meant to protect."""
    _record_as_released(db, V1_34, "on 1.34.0")
    db.with_name("activity.db.schema-13").mkdir()

    with caplog.at_level(logging.ERROR, logger="harmonist.activity_store"):
        activity_store.init(db)

    assert _messages() == ["on 1.34.0"]
    # By logger: an app another test started may still be mirroring to Activity.
    (reported,) = [r for r in caplog.records if r.name == "harmonist.activity_store"]
    assert reported.levelno == logging.ERROR
    assert "activity.db.schema-13" in reported.getMessage()
    assert not db.with_name("activity.db.schema-13.partial").exists()


def test_acoustid_failures_preserve_preexisting_answers(db):
    with sqlite3.connect(db) as conn:
        for step in activity_store._MIGRATIONS[:21]:
            for statement in step:
                conn.execute(statement)
        conn.execute("CREATE TABLE schema_version (applied INTEGER NOT NULL)")
        conn.execute("INSERT INTO schema_version VALUES (21)")
        conn.execute("PRAGMA user_version = 15")
        conn.execute("INSERT INTO acoustid_cache VALUES ('a','s','AQAB',182,'{}','then')")
    activity_store.init(db)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT applied FROM schema_version").fetchone() == (
            activity_store.SCHEMA_VERSION,
        )
        conn.execute(
            "INSERT INTO acoustid_failures(path, signature, message) VALUES ('a','s','offline')"
        )
    _record_as_released(db, V1_35, "older reader")
    activity_store.init(db)
    assert _messages() == ["older reader"]
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT response FROM acoustid_cache").fetchone() == ("{}",)
        assert conn.execute("SELECT message FROM acoustid_failures").fetchone() == ("offline",)


def test_audio_gaps_coexist_with_older_fingerprint_failures(db):
    with sqlite3.connect(db) as conn:
        for step in activity_store._MIGRATIONS[:23]:
            for statement in step:
                conn.execute(statement)
        conn.execute("CREATE TABLE schema_version (applied INTEGER NOT NULL)")
        conn.execute("INSERT INTO schema_version VALUES (23)")
        conn.execute("PRAGMA user_version = 15")
        conn.execute("INSERT INTO acoustid_failures VALUES ('a', 's', 'offline', NULL)")
    activity_store.init(db)
    with sqlite3.connect(db) as conn:
        assert not conn.execute("SELECT * FROM audio_gaps").fetchall()
        conn.execute("INSERT INTO audio_gaps(path, signature, spans) VALUES ('b', 'v', '[]')")
        conn.execute("INSERT INTO acoustid_failures VALUES ('c', 's', 'old', NULL)")
    activity_store.init(db)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT muted FROM audio_gaps").fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM acoustid_failures").fetchone() == (2,)


def test_acoustid_retry_time_accepts_failures_without_dates(db):
    with sqlite3.connect(db) as conn:
        for step in activity_store._MIGRATIONS[:22]:
            for statement in step:
                conn.execute(statement)
        conn.execute("CREATE TABLE schema_version (applied INTEGER NOT NULL)")
        conn.execute("INSERT INTO schema_version VALUES (22)")
        conn.execute("PRAGMA user_version = 15")
        conn.execute("INSERT INTO acoustid_failures VALUES ('a','s','offline')")
    activity_store.init(db)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT applied FROM schema_version").fetchone() == (
            activity_store.SCHEMA_VERSION,
        )
        assert conn.execute("SELECT message, failed_at FROM acoustid_failures").fetchone() == (
            "offline",
            None,
        )
        conn.execute("UPDATE acoustid_failures SET failed_at='2026-12-20T00:00:00+00:00'")
        conn.execute(
            "INSERT INTO acoustid_failures(path, signature, message) VALUES ('b','s','old')"
        )
    activity_store.init(db)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT failed_at FROM acoustid_failures ORDER BY path").fetchall() == [
            ("2026-12-20T00:00:00+00:00",),
            (None,),
        ]


def test_lyrics_checks_survive_earlier_history_writers(db):
    with sqlite3.connect(db) as conn:
        for step in activity_store._MIGRATIONS[:24]:
            for statement in step:
                conn.execute(statement)
        conn.execute("CREATE TABLE schema_version (applied INTEGER NOT NULL)")
        conn.execute("INSERT INTO schema_version VALUES (24)")
        conn.execute("PRAGMA user_version = 15")
    _record_as_released(db, V1_35, "before")
    activity_store.init(db)
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO lyric_checks(path, signature) VALUES ('file', 'stamp')")
    _record_as_released(db, V1_35, "after")
    activity_store.init(db)
    assert _messages() == ["before", "after"]
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT signature FROM lyric_checks").fetchall() == [("stamp",)]

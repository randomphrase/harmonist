"""Going back to an older Harmonist keeps its history (#1178).

An upgrade migrates `activity.db` in place, so what an older build does with the
file afterwards is decided by the newer one. `_open_as_released` stands in for
the older build: it is the rule every release up to 1.36.0 opens the file by.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterable, Iterator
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
            "INSERT INTO audio_fingerprints (signature, fingerprint, duration) VALUES ('s','AQAB',182)"
        )
    _record_as_released(db, V1_35, "older reader")
    activity_store.init(db)
    assert _messages() == ["before", "older reader"]
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT fingerprint, response FROM audio_fingerprints").fetchone() == (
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
        conn.execute("INSERT INTO fingerprint_failures(signature, message) VALUES ('s','offline')")
    _record_as_released(db, V1_35, "older reader")
    activity_store.init(db)
    assert _messages() == ["older reader"]
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT response FROM audio_fingerprints").fetchone() == ("{}",)
        assert conn.execute("SELECT message FROM fingerprint_failures").fetchone() == ("offline",)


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
        assert not conn.execute("SELECT * FROM decoding_gaps").fetchall()
        conn.execute("INSERT INTO decoding_gaps(signature, spans) VALUES ('v', '[]')")
        conn.execute("INSERT INTO fingerprint_failures VALUES ('t', 'old', NULL)")
    activity_store.init(db)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT muted FROM decoding_gaps").fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM fingerprint_failures").fetchone() == (2,)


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
        assert conn.execute("SELECT message, failed_at FROM fingerprint_failures").fetchone() == (
            "offline",
            None,
        )
        conn.execute("UPDATE fingerprint_failures SET failed_at='2026-12-20T00:00:00+00:00'")
        conn.execute("INSERT INTO fingerprint_failures(signature, message) VALUES ('t','old')")
    activity_store.init(db)
    with sqlite3.connect(db) as conn:
        assert conn.execute(
            "SELECT failed_at FROM fingerprint_failures ORDER BY signature"
        ).fetchall() == [("2026-12-20T00:00:00+00:00",), (None,)]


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
        conn.execute("INSERT INTO timing_checks(signature, file) VALUES ('stamp', 'file')")
    _record_as_released(db, V1_35, "after")
    activity_store.init(db)
    assert _messages() == ["before", "after"]
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT signature FROM timing_checks").fetchall() == [("stamp",)]


type Tables = dict[str, list[tuple[object, ...]]]


def _day(day: int) -> str:
    return f"2026-12-{day:02}T00:00:00+00:00"


#: Rows a build that keys these by path writes. Each number is one version of a
#: file, recorded under two paths, as after a folder was renamed.
BY_PATH: Tables = {
    "acoustid_cache": [
        ("old/1", "1", "earlier", 100, "{}", _day(1)),
        ("new/1", "1", "later", 100, "{}", _day(20)),
        ("old/2", "2", "later", 100, "{}", _day(20)),
        ("new/2", "2", "unanswered", 100, None, None),
    ],
    "acoustid_failures": [
        ("old/1", "1", "answered since", _day(10)),
        ("old/2", "2", "after the answer", _day(25)),
        ("old/3", "3", "later", _day(25)),
        ("new/3", "3", "undated", None),
    ],
    "audio_gaps": [
        ("old/4", "4", "[]", 1),
        ("new/4", "4", "[]", 0),
        ("old/5", "5", "[]", 0),
        ("new/5", "5", "[]", 1),
        ("old/6", "6", "[]", 0),
        ("new/6", "6", "[]", 0),
    ],
}
BY_VERSION: Tables = {
    "audio_fingerprints": [
        ("1", "later", 100, "{}", _day(20)),
        ("2", "later", 100, "{}", _day(20)),
    ],
    "fingerprint_failures": [("2", "after the answer", _day(25)), ("3", "later", _day(25))],
    "decoding_gaps": [("4", "[]", 1), ("5", "[]", 1), ("6", "[]", 0)],
}


def _insert(db: Path, tables: Tables) -> None:
    with sqlite3.connect(db) as conn:
        for table, rows in tables.items():
            for row in rows:
                conn.execute(f"INSERT INTO {table} VALUES ({','.join('?' * len(row))})", row)


def _rows(db: Path, tables: Iterable[str]) -> Tables:
    with sqlite3.connect(db) as conn:
        return {t: conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall() for t in tables}


def _at_schema(db: Path, schema: int) -> None:
    """A database as a release with `schema` that keeps both numbers left it."""
    with sqlite3.connect(db) as conn:
        for step in activity_store._MIGRATIONS[:schema]:
            for statement in step:
                conn.execute(statement)
        conn.execute("CREATE TABLE schema_version (applied INTEGER NOT NULL)")
        conn.execute("INSERT INTO schema_version VALUES (?)", (schema,))
        conn.execute("PRAGMA user_version = 15")


def test_records_kept_by_path_move_to_the_version_of_the_file(db):
    """#1425: the newest answer about a file stands, and a warning dismissed
    under either of its paths is dismissed."""
    _at_schema(db, 24)  # 1.39.0
    _insert(db, BY_PATH)
    for _ in range(2):  # The second finds nothing to move.
        activity_store.init(db)
        assert _rows(db, BY_VERSION) == BY_VERSION
        assert _rows(db, BY_PATH) == {table: [] for table in BY_PATH}


def test_what_a_build_gone_back_to_records_moves_at_the_next_upgrade(db):
    """It writes by path again, after the migration that moved the rows."""
    _at_schema(db, 24)
    activity_store.init(db)
    known: Tables = {
        "audio_fingerprints": [
            ("1", "before going back", 100, "{}", _day(5)),
            ("2", "since", 100, "{}", _day(30)),
        ],
        "fingerprint_failures": [("1", "before going back", _day(6))],
        "decoding_gaps": [("6", "[]", 1), ("7", "[]", 1)],
    }
    _insert(db, known)
    _insert(db, BY_PATH)
    activity_store.init(db)
    assert _rows(db, BY_VERSION) == {
        "audio_fingerprints": [
            ("1", "later", 100, "{}", _day(20)),
            ("2", "since", 100, "{}", _day(30)),
        ],
        "fingerprint_failures": [("3", "later", _day(25))],
        "decoding_gaps": [("4", "[]", 1), ("5", "[]", 1), ("6", "[]", 1), ("7", "[]", 1)],
    }
    assert _rows(db, BY_PATH) == {table: [] for table in BY_PATH}


def test_a_stored_timing_proposal_is_asked_for_again(db):
    """#1425: it names its track by a key that includes the folder. A check that
    found nothing, or failed, says nothing about where the file is."""
    _at_schema(db, 25)
    _insert(
        db,
        {
            "lyric_checks": [
                ("old/1", "1", _day(1), None, _day(20)),
                ("new/1", "1", _day(10), None, None),
                ("a/2", "2", _day(1), "[]", None),
            ]
        },
    )
    activity_store.init(db)
    assert _rows(db, ["timing_checks", "lyric_checks"]) == {
        "timing_checks": [("1", None, _day(1), None, _day(20))],
        "lyric_checks": [],
    }


def test_navidrome_dismissals_coexist_with_older_history_writers(db):
    _at_schema(db, 26)
    _insert(db, BY_VERSION)
    _insert(db, {"artist_ignores": [("artist", "answer", "2026-12-30")]})
    activity_store.init(db)
    dismissed: Tables = {"navidrome_ignores": [("artist", "picture")]}
    _insert(db, dismissed)
    _record_as_released(db, V1_35, "older writer")
    activity_store.init(db)
    assert _messages() == ["older writer"]
    assert activity_store.ignored_artist_updates()["artist"].answer_version == "answer"
    assert _rows(db, BY_VERSION) == BY_VERSION
    assert _rows(db, dismissed) == dismissed


def test_folder_warning_and_undo_survive_older_writers(db):
    _at_schema(db, 27)
    _record_as_released(db, V1_35, "before")
    activity_store.init(db)
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO artist_folder_ignores VALUES ('artist', 'spelling')")
        conn.execute("INSERT INTO artist_folder_moves VALUES (1, 'before', 'after', '1:2')")
    _record_as_released(db, V1_35, "after")
    for _ in range(2):
        activity_store.init(db)
        assert _messages() == ["before", "after"]
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT applied FROM schema_version").fetchone() == (
                activity_store.SCHEMA_VERSION,
            )
            assert conn.execute("SELECT * FROM artist_folder_ignores").fetchall() == [
                ("artist", "spelling")
            ]
            assert conn.execute("SELECT * FROM artist_folder_moves").fetchall() == [
                (1, "before", "after", "1:2")
            ]


def test_album_move_history_survives_an_older_writer(db):
    _at_schema(db, 28)
    _record_as_released(db, V1_35, "before")
    activity_store.init(db)
    moves: Tables = {"album_folder_moves": [(1, "release", "Other/A", "Artist/A", "1:2", None)]}
    _insert(db, moves)
    _record_as_released(db, V1_35, "older writer")
    activity_store.init(db)
    assert _messages() == ["before", "older writer"]
    assert _rows(db, moves) == moves

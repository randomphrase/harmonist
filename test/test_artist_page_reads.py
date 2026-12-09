"""Artist presentation reads use owned async storage, without provider work."""

import asyncio
import sqlite3
from unittest.mock import Mock

import pytest

from harmonist import activity_store, nfo_history
from harmonist.artist_store import ArtistStore
from harmonist.config import GardenerConfig
from harmonist.formats.owned import Significance
from test.test_artist_biography_updates import RELINKED
from test.test_artist_identify import CAROL, CAROL_MB, identify
from test.test_artist_observation_store import CREDIT, TEXT
from test.test_artist_update_page import carol
from test.test_artist_web import artist_client

__all__ = ["artist_client", "carol", "identify"]


@pytest.mark.parametrize(
    "url", ["/", "/tasks", "/status", "/artists?updates=any", f"/artist/{CAROL}"]
)
def test_artist_pages_read_sqlite_without_sync_artist_helpers(carol, monkeypatch, url):
    client, _path, _file_key, lookup = carol
    activity_store.store_artist(CAROL, {**CAROL_MB, "name": "Caroline"})
    client.app.state.cfg = client.app.state.cfg.model_copy(
        update={"gardener": GardenerConfig(review_from=Significance.IDENTITY)}
    )
    monkeypatch.setattr(client.app.state.reconcile_runner, "start", Mock(return_value=False))
    forbidden = Mock(side_effect=AssertionError("artist reads must use the owned async store"))
    for name in ("cached_artist", "artist_history", "nfo_changes_for"):
        monkeypatch.setattr(activity_store, name, forbidden)

    response = client.get(url)
    assert response.status_code == 200
    if url == "/status":
        assert response.json()["counts"]["artists"] >= 1
    elif url.startswith("/artists"):
        assert response.context["artists_view"]["update_levels"] == {CAROL: Significance.IDENTITY}
    elif url in {"/", "/tasks"}:
        assert len(response.context["artist_update_cards"]) == 1
        assert not response.context["artist_updates_unavailable"]
    else:
        assert "Caroline" in response.text
    lookup.assert_not_called()
    forbidden.assert_not_called()


@pytest.fixture
def biography(carol):
    client, path, file_key, lookup = carol
    nfo_history.write(
        path,
        root=client.app.state.cfg.paths.music_dir,
        expected=path.read_bytes(),
        wanted={"biography": TEXT},
        credits={"biography": CREDIT},
    )
    activity_store.store_artist(CAROL, RELINKED)
    activity_store.store_artist_biography(
        CAROL,
        {
            "status": "found",
            "item": "Q456",
            "text": "Another biography",
            "url": CREDIT.url,
            "revision": "8",
        },
    )
    client.app.state.cfg = client.app.state.cfg.model_copy(
        update={"gardener": GardenerConfig(review_from=Significance.ENRICHMENT)}
    )
    return client, path, file_key, lookup


@pytest.mark.parametrize("url", ["/", "/artists?updates=any", f"/artist/{CAROL}"])
def test_each_page_reuses_its_answer_and_exact_biography_history(biography, monkeypatch, url):
    client, path, file_key, lookup = biography
    statements: list[str] = []
    original = activity_store.open_async_connection

    def connect():
        conn = original()
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(activity_store, "open_async_connection", connect)
    forbidden = Mock(side_effect=AssertionError("provenance must use async history"))
    for name in ("cached_artist", "artist_history", "nfo_changes_for"):
        monkeypatch.setattr(activity_store, name, forbidden)
    response = client.get(url)
    assert response.status_code == 200
    if url == "/":
        cards = response.context["artist_update_cards"]
        assert len(cards) == 1 and cards[0].profile.path == path
        assert cards[0].update.credits["biography"].item == "Q456"
    elif url.startswith("/artists"):
        assert response.context["artists_view"]["update_levels"] == {CAROL: Significance.ENRICHMENT}
    else:
        assert response.context["biography_credit"] == CREDIT
        assert response.context["nfo_updates"][file_key].credits["biography"].item == "Q456"
        assert any(w.undoable for w in response.context["history_writes"].values())
    assert sum("FROM mb_artist_cache WHERE" in sql for sql in statements) == 1
    assert sum("FROM events WHERE artist_id =" in sql for sql in statements) == 1
    assert sum("FROM nfo_changes WHERE" in sql for sql in statements) == 1
    lookup.assert_not_called()
    forbidden.assert_not_called()


@pytest.mark.parametrize("table", ["mb_artist_cache", "nfo_changes"])
def test_unreadable_artist_evidence_is_visible_and_cannot_confirm_ignore(
    biography, monkeypatch, table
):
    client, path, _file_key, lookup = biography
    before = path.read_bytes()
    original = activity_store.open_async_connection

    def connect():
        conn = original()
        conn.set_authorizer(
            lambda action, name, *_: (
                sqlite3.SQLITE_DENY
                if action == sqlite3.SQLITE_READ and name == table
                else sqlite3.SQLITE_OK
            )
        )
        return conn

    monkeypatch.setattr(activity_store, "open_async_connection", connect)
    inbox = client.get("/")
    assert inbox.status_code == 200
    assert inbox.context["artist_updates_unavailable"]
    assert inbox.context["artist_update_cards"] == []
    listed = client.get("/artists?updates=any")
    assert listed.status_code == 200
    facet = next(f for f in listed.context["artists_view"]["facets"] if f["key"] == "updates")
    assert all(choice["count"] is None for choice in facet["choices"])
    page = client.get(f"/artist/{CAROL}")
    assert page.status_code == 200
    assert page.context[
        "artist_checked_unavailable" if table == "mb_artist_cache" else "history_unavailable"
    ]
    assert page.context["nfo_updates"] == {}
    response = client.post(f"/artist/{CAROL}/ignore-update", data={"ignore": "true"})
    assert response.status_code == 503
    assert CAROL not in activity_store.ignored_artist_updates()
    assert "tasks-changed" not in response.headers.get("HX-Trigger", "")
    assert path.read_bytes() == before
    lookup.assert_not_called()


def test_batched_answers_deduplicate_chunk_and_follow_a_reset(tmp_path):
    activity_store.init(tmp_path / "activity.db")
    wanted = [f"artist-{i:04d}" for i in range(501)]
    for key in wanted:
        activity_store.store_artist(key, {"id": key})

    async def run():
        store = ArtistStore()
        try:
            await store.cached_artist(wanted[0])
            statements: list[str] = []
            await store._db._connection.set_trace_callback(statements.append)
            answers = await store.cached_artists([*wanted, *wanted, "missing"])
            assert set(answers) == set(wanted)
            assert all(answer.payload == {"id": key} for key, answer in answers.items())
            assert sum("FROM mb_artist_cache" in sql for sql in statements) == 2
            # A later chunk failing must discard the first chunk, not return a
            # plausible partial listing. Deny preparation after the first SELECT.
            statements.clear()
            await store._db._connection.set_authorizer(
                lambda action, name, *_: (
                    sqlite3.SQLITE_DENY
                    if action == sqlite3.SQLITE_READ and name == "mb_artist_cache" and statements
                    else sqlite3.SQLITE_OK
                )
            )
            with pytest.raises(activity_store.StoreUnavailableError):
                await store.cached_artists([*wanted, "missing", "another-missing"])
            # A new demo database must replace the connection, not reuse old answers.
            activity_store.init_memory()
            activity_store.store_artist(wanted[0], {"name": "After reset"})
            answers = await store.cached_artists(wanted)
            assert list(answers) == [wanted[0]]
            assert answers[wanted[0]].payload == {"name": "After reset"}
        finally:
            await store.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("column", "value"),
    [("changes", "{"), ("sources", "{"), ("picture", "{"), ("picture", "{}")],
)
def test_malformed_history_logs_without_reentering_sqlite(
    biography, monkeypatch, caplog, column, value
):
    activity_store._ensure().execute(f"UPDATE nfo_changes SET {column} = ?", (value,))
    forbidden = Mock(side_effect=AssertionError("read diagnostics must not write synchronously"))
    monkeypatch.setattr(activity_store, "append", forbidden)

    async def run():
        store = ArtistStore()
        try:
            events, detail = await store.history(CAROL)
            assert events
            assert bool(detail) is (column != "changes")
        finally:
            await store.close()

    asyncio.run(run())
    assert any("nfo_changes row" in r.message for r in caplog.records)
    forbidden.assert_not_called()


def test_artist_ignore_preparation_reads_async_and_unignore_needs_no_answer(carol, monkeypatch):
    client, _path, _file_key, lookup = carol
    activity_store.store_artist(CAROL, {**CAROL_MB, "name": "Caroline"})
    forbidden = Mock(side_effect=AssertionError("artist preparation must await storage"))
    for name in ("cached_artist", "artist_history", "nfo_changes_for"):
        monkeypatch.setattr(activity_store, name, forbidden)

    response = client.post(f"/artist/{CAROL}/ignore-update", data={"ignore": "true"})
    assert response.status_code == 200
    assert CAROL in activity_store.ignored_artist_updates()
    activity_store._ensure().execute("DROP TABLE mb_artist_cache")
    response = client.post(f"/artist/{CAROL}/ignore-update")
    assert response.status_code == 200
    assert CAROL not in activity_store.ignored_artist_updates()
    lookup.assert_not_called()
    forbidden.assert_not_called()

"""Tests for the potential-download store, and the Downloads it keeps."""

from __future__ import annotations

import logging
import sqlite3

import pytest

from harmonist import activity_store, pending_downloads
from harmonist.pending_downloads import PendingPurchase


@pytest.fixture
def store(tmp_path):
    """A store of the test's own, so one it breaks is no other test's."""
    activity_store.init(tmp_path / "activity.db")
    yield
    activity_store.init_memory()


def break_approvals():
    """Make every read and write of the kept Downloads fail, as a database
    that can't be written would, through the store's own error path."""
    activity_store._ensure().execute("DROP TABLE approved_downloads")


def _p(item_id: int, band: str = "B", title: str = "T") -> PendingPurchase:
    return PendingPurchase(item_id=item_id, band=band, title=title, url="u", fmt="alac")


def test_replace_all_is_atomic_swap_and_dedups_by_item_id():
    pending_downloads.replace_all([_p(1), _p(2), _p(1, band="dup")])
    assert pending_downloads.count() == 2  # item_id 1 collapsed
    # A second swap fully replaces (not appends).
    pending_downloads.replace_all([_p(3)])
    assert [p.item_id for p in pending_downloads.all_pending()] == [3]


def test_all_pending_sorted_by_band_then_title():
    pending_downloads.replace_all(
        [_p(1, band="Zed", title="A"), _p(2, band="Abe", title="Z"), _p(3, band="Abe", title="A")]
    )
    assert [p.item_id for p in pending_downloads.all_pending()] == [3, 2, 1]


def test_remove_and_get():
    pending_downloads.replace_all([_p(7), _p(8)])
    assert pending_downloads.get(7) is not None
    pending_downloads.remove(7)
    assert pending_downloads.get(7) is None
    assert pending_downloads.count() == 1
    pending_downloads.remove(7)  # idempotent — no raise
    pending_downloads.replace_all([])  # leave clean for other tests


def test_an_approved_purchase_is_listed_until_undone_and_then_pending_again():
    """Download keeps the purchase, to be listed as approved and undone (#1221)."""
    pending_downloads.replace_all([_p(1, title="Kept"), _p(2)])
    pending_downloads.approve(1)
    assert [p.item_id for p in pending_downloads.all_pending()] == [2]
    assert pending_downloads.all_approved() == [_p(1, title="Kept")]

    assert pending_downloads.unapprove(1) == _p(1, title="Kept")
    assert not pending_downloads.is_approved(1)
    assert pending_downloads.all_approved() == []
    assert [p.item_id for p in pending_downloads.all_pending()] == [1, 2]


def test_undoing_what_is_not_an_approved_purchase_changes_nothing():
    pending_downloads.replace_all([_p(1)])
    assert pending_downloads.unapprove(1) is None  # pending, never approved
    pending_downloads.approve(1)
    assert pending_downloads.unapprove(1) is not None
    assert pending_downloads.unapprove(1) is None  # undone already
    assert [p.item_id for p in pending_downloads.all_pending()] == [1]
    # A re-download's approval has no card, so nothing to undo it from.
    pending_downloads.approve(9)
    assert pending_downloads.unapprove(9) is None
    assert pending_downloads.is_approved(9)
    assert pending_downloads.all_approved() == []


def test_a_sync_ends_the_approvals_it_took_up_and_keeps_the_rest():
    """The sync's list replaces the pending ones. An approval it took up ends,
    so a purchase it lists again is pending once more; one it didn't take up
    stays approved, and isn't listed pending though the sync listed it, since
    the user decided after the sync passed it."""
    pending_downloads.replace_all([_p(1), _p(2), _p(3)])
    for item_id in (1, 2, 3):
        pending_downloads.approve(item_id)

    pending_downloads.replace_all([_p(1), _p(2)], settled={1, 3})

    assert [p.item_id for p in pending_downloads.all_pending()] == [1]
    assert [p.item_id for p in pending_downloads.all_approved()] == [2]
    assert [pending_downloads.is_approved(i) for i in (1, 2, 3)] == [False, True, False]


# --- Kept in activity.db (#1243) -------------------------------------------------


def test_downloads_are_taken_up_again_at_startup(store):
    """A restart forgets what memory held; `load` takes the Downloads up from
    the store, each with its listing, and a re-download's with none."""
    pending_downloads.replace_all([_p(1, title="Kept"), _p(2)])
    pending_downloads.approve(1)
    pending_downloads.approve(9)  # a re-download's: nothing listed it

    pending_downloads.reset()
    pending_downloads.load()

    assert pending_downloads.all_approved() == [_p(1, title="Kept")]
    assert pending_downloads.is_approved(9)
    assert pending_downloads.get(1) is None


def test_a_download_that_cannot_be_kept_is_not_chosen(store):
    """One a restart would forget isn't confirmed: it stays undecided."""
    pending_downloads.replace_all([_p(1)])
    break_approvals()

    with pytest.raises(activity_store.StoreUnavailableError):
        pending_downloads.approve(1)

    assert not pending_downloads.is_approved(1)
    assert pending_downloads.get(1) == _p(1)


def test_an_undo_that_cannot_be_kept_leaves_the_download_chosen(store):
    """A restart would revive an Undo the store didn't take, so it isn't made."""
    pending_downloads.replace_all([_p(1)])
    pending_downloads.approve(1)
    break_approvals()

    with pytest.raises(activity_store.StoreUnavailableError):
        pending_downloads.unapprove(1)

    assert pending_downloads.all_approved() == [_p(1)]
    assert pending_downloads.get(1) is None


def test_a_sync_ends_its_approvals_even_when_the_store_cannot_forget_them(store, caplog):
    """The sync's work is done either way. The row left behind is said in the
    log; after a restart the next sync takes the purchase up again."""
    pending_downloads.replace_all([_p(1)])
    pending_downloads.approve(1)
    break_approvals()

    with caplog.at_level(logging.ERROR, logger="harmonist.pending_downloads"):
        pending_downloads.replace_all([], settled={1})

    assert not pending_downloads.is_approved(1)
    assert "[1] were taken up by this sync but are still chosen" in caplog.text


def test_a_store_that_cannot_be_read_at_startup_chooses_nothing_and_says_so(store, caplog):
    pending_downloads.replace_all([_p(1)])
    pending_downloads.approve(1)
    break_approvals()
    pending_downloads.reset()

    with caplog.at_level(logging.ERROR, logger="harmonist.pending_downloads"):
        pending_downloads.load()

    assert pending_downloads.all_approved() == []
    assert "couldn't be read from activity.db" in caplog.text


def test_clearing_the_store_forgets_the_downloads_it_kept(store):
    activity_store.approve_download(1, ("B", "T", "u", "alac"))
    activity_store.clear()
    assert activity_store.approved_downloads() == {}


def test_migrates_a_v19_database_in_place(tmp_path):
    """The 19 -> 20 upgrade (#1243): everything already there stays, nothing is
    chosen to download yet, and an older build can still use the file."""
    db = tmp_path / "v19.db"
    conn = sqlite3.connect(db, isolation_level=None)
    for statements in activity_store._MIGRATIONS[:19]:
        for sql in statements:
            conn.execute(sql)
    conn.execute(
        "INSERT INTO artists_left (mbid, left_at) VALUES ('art-1', '2026-12-01T00:00:00+00:00')"
    )
    conn.execute("PRAGMA user_version = 19")
    conn.close()
    try:
        activity_store.init(db)
        assert activity_store.approved_downloads() == {}
        activity_store.approve_download(7, ("B", "T", "u", "flac"))
        assert activity_store.approved_downloads() == {7: ("B", "T", "u", "flac")}
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT mbid FROM artists_left").fetchall() == [("art-1",)]
            applied = conn.execute("SELECT applied FROM schema_version").fetchone()
            usable = conn.execute("PRAGMA user_version").fetchone()
        assert applied == (activity_store.SCHEMA_VERSION,)
        assert usable == (activity_store.OLDEST_USABLE,)
    finally:
        activity_store.init_memory()

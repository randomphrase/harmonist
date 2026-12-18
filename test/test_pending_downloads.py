"""Tests for the in-memory potential-download store."""

from __future__ import annotations

from harmonist import pending_downloads
from harmonist.pending_downloads import PendingPurchase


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

"""Store of "potential downloads", held in memory, and of the Downloads chosen from them.

A potential download is a Bandcamp **purchase** that a link-only (library-adoption)
sync could NOT confidently match to an on-disk album — no exact item_id, no
exact/slug store_url match — and so was NOT auto-downloaded. Instead it's surfaced
for an explicit user decision: Download · Match to an existing album · Don't
download.

**The undecided ones aren't persisted.** They are runner-held, module-level state:
populated by the sync, read by the inbox, cleared on restart, and re-derived on
the next sync. There is deliberately no ``pending-downloads.json`` — it would add
a schema/migration burden for something cheap to recompute.

**The decisions are.** Match goes to the sidecar and ignores.txt, Don't download
to ignores.txt, and Download, which has no such home, to ``activity.db``
(#1243): each approval is written there as it is made and forgotten there as it
ends, and ``load`` takes them up at startup. So a restart before the next sync
forgets no Download, and the Inbox lists each again with its Undo before any
sync has seen it. Keyed by ``item_id`` so the same purchase never appears twice.
"""

from __future__ import annotations

import hashlib
import logging
import threading
from collections.abc import Iterable
from dataclasses import dataclass

from . import activity_store

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class PendingPurchase:
    """A Bandcamp purchase awaiting a download decision (no on-disk album yet)."""

    item_id: int
    band: str
    title: str
    url: str
    fmt: str  # the format it would download as (alac/flac/…)

    @property
    def token(self) -> str:
        """The purchase as its card shows it, sent with the card's selection
        box (#1221): ticked purchases are decided together, and each only as
        it was shown, so one a sync has since listed differently is left for
        another look rather than decided unseen."""
        shown = "\0".join((str(self.item_id), self.band, self.title, self.url, self.fmt))
        return hashlib.sha256(shown.encode()).hexdigest()[:16]


_lock = threading.Lock()
# Held by each change to the approvals through its write to activity.db, so
# the rows change in the order the approvals do. Readers take only `_lock`,
# which no database wait holds, so the event loop never waits on SQLite here.
_writes = threading.Lock()
_pending: dict[int, PendingPurchase] = {}
# Purchases the user explicitly chose to Download: the next link-only sync fetches
# them (bypassing the "record as pending instead of downloading" rule and the
# per-sync cap — an explicit ask). Each keeps the purchase it was listed as, so the
# Inbox can go on listing it, with an Undo, until a sync takes it up (#1221); a
# re-download's approval has no listing, and keeps None. Kept in activity.db too.
_approved: dict[int, PendingPurchase | None] = {}


def _listing(p: PendingPurchase | None) -> activity_store.Listing | None:
    return None if p is None else (p.band, p.title, p.url, p.fmt)


def replace_all(items: list[PendingPurchase], *, settled: Iterable[int] = ()) -> None:
    """Atomically swap the whole set (the sync rebuilds the residue, then swaps it
    in at the end — so the inbox shows the previous set until the new one is ready,
    never a mid-sync empty flash).

    `settled` are the approved purchases the sync took up — downloaded, or found
    it had no download to make — whose approval ends here. One it lists again
    (its folder was taken) is pending once more. An approval it didn't take up
    stands, and keeps its purchase out of the pending ones whatever the sync
    listed: the user chose Download after the sync had passed it.

    Writes to activity.db when an approval ends, so call it from a worker."""
    with _writes:
        with _lock:
            ended = [item_id for item_id in settled if item_id in _approved]
        if ended:
            try:
                activity_store.end_download_approvals(ended)
            except activity_store.StoreUnavailableError:
                # The sync's work is done, so it isn't undone for this. A row
                # left behind is chosen again after a restart, and the next
                # sync takes it up again: it's on disk, ignored or listed.
                log.error(
                    "purchases %s were taken up by this sync but are still chosen to "
                    "download in activity.db; a restart lists them until a sync takes "
                    "them up again",
                    ended,
                )
        with _lock:
            for item_id in ended:
                _approved.pop(item_id, None)
            _pending.clear()
            for p in items:
                if p.item_id not in _approved:
                    _pending[p.item_id] = p


def remove(item_id: int) -> None:
    """Drop one purchase once the user has decided on it."""
    with _lock:
        _pending.pop(item_id, None)


def approve(item_id: int, *, durable: bool = True) -> None:
    """User chose Download: drop it from pending and mark it for the next sync.

    Kept in activity.db first, so it survives a restart (#1243); raises
    StoreUnavailableError, changing nothing, where it can't be. `durable=False`
    holds it only until a restart, for a caller that can't refuse it."""
    with _writes:
        with _lock:
            listing = _pending.get(item_id) or _approved.get(item_id)
        if durable:
            activity_store.approve_download(item_id, _listing(listing))
        with _lock:
            _pending.pop(item_id, None)
            _approved[item_id] = listing


def unapprove(item_id: int) -> PendingPurchase | None:
    """Undo a Download (#1221): the purchase is pending again, and returned.
    None, changing nothing, for one that isn't an approved, listed purchase —
    already undone, or taken up by a sync, or a re-download's.

    Forgotten in activity.db first, so a restart can't revive it; raises
    StoreUnavailableError, changing nothing, where it can't be."""
    with _writes:
        with _lock:
            purchase = _approved.get(item_id)
        if purchase is None:
            return None
        activity_store.end_download_approvals([item_id])
        with _lock:
            _approved.pop(item_id, None)
            _pending[item_id] = purchase
        return purchase


def load() -> None:
    """Take up the Downloads kept in activity.db (#1243), in place of any held:
    what Harmonist does once its store is open at startup.

    A store that can't be read takes up none, and the log says so. They stay
    in it, to be taken up at a start that can read them."""
    try:
        kept = activity_store.approved_downloads()
    except activity_store.StoreUnavailableError:
        log.error(
            "the purchases chosen to download couldn't be read from activity.db; "
            "until a restart can read them, the next sync treats them as undecided"
        )
        return
    with _writes, _lock:
        _approved.clear()
        for item_id, listing in kept.items():
            _pending.pop(item_id, None)
            _approved[item_id] = None if listing is None else PendingPurchase(item_id, *listing)


def is_approved(item_id: int) -> bool:
    with _lock:
        return item_id in _approved


def all_approved() -> list[PendingPurchase]:
    """The purchases chosen for the next sync to download, sorted as the
    pending ones are."""
    with _lock:
        chosen = [p for p in _approved.values() if p is not None]
    return sorted(chosen, key=lambda p: (p.band.lower(), p.title.lower()))


def get(item_id: int) -> PendingPurchase | None:
    with _lock:
        return _pending.get(item_id)


def all_pending() -> list[PendingPurchase]:
    """Current potential downloads, sorted for stable display."""
    with _lock:
        return sorted(_pending.values(), key=lambda p: (p.band.lower(), p.title.lower()))


def count() -> int:
    with _lock:
        return len(_pending)


def reset() -> None:
    """Clear all state (pending + approved) held in memory, as a restart does.
    For demo re-seed and test isolation; the store's rows go with the store
    (`activity_store.clear`)."""
    with _writes, _lock:
        _pending.clear()
        _approved.clear()

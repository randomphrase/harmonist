"""In-memory store of "potential downloads".

A potential download is a Bandcamp **purchase** that a link-only (library-adoption)
sync could NOT confidently match to an on-disk album — no exact item_id, no
exact/slug store_url match — and so was NOT auto-downloaded. Instead it's surfaced
for an explicit user decision: Download · Match to an existing album · Don't
download.

**Not persisted.** This is runner-held, module-level state: populated by the sync,
read by the inbox, cleared on restart, and re-derived on the next sync. There is
deliberately no ``pending-downloads.json`` — it would add a schema/migration
burden for something cheap to recompute, and the *decisions* (Match → sidecar +
ignores.txt; Don't download → ignores.txt) persist through mechanisms that already
exist. Download is the exception: it is held only here, until a sync takes the
purchase up, so a restart before then forgets it. Keyed by ``item_id`` so the same
purchase never appears twice.
"""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Iterable
from dataclasses import dataclass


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
_pending: dict[int, PendingPurchase] = {}
# Purchases the user explicitly chose to Download: the next link-only sync fetches
# them (bypassing the "record as pending instead of downloading" rule and the
# per-sync cap — an explicit ask). Each keeps the purchase it was listed as, so the
# Inbox can go on listing it, with an Undo, until a sync takes it up (#1221); a
# re-download's approval has no listing, and keeps None.
_approved: dict[int, PendingPurchase | None] = {}


def replace_all(items: list[PendingPurchase], *, settled: Iterable[int] = ()) -> None:
    """Atomically swap the whole set (the sync rebuilds the residue, then swaps it
    in at the end — so the inbox shows the previous set until the new one is ready,
    never a mid-sync empty flash).

    `settled` are the approved purchases the sync took up — downloaded, or found
    it had no download to make — whose approval ends here. One it lists again
    (its folder was taken) is pending once more. An approval it didn't take up
    stands, and keeps its purchase out of the pending ones whatever the sync
    listed: the user chose Download after the sync had passed it."""
    with _lock:
        for item_id in settled:
            _approved.pop(item_id, None)
        _pending.clear()
        for p in items:
            if p.item_id not in _approved:
                _pending[p.item_id] = p


def remove(item_id: int) -> None:
    """Drop one purchase once the user has decided on it."""
    with _lock:
        _pending.pop(item_id, None)


def approve(item_id: int) -> None:
    """User chose Download: drop it from pending and mark it for the next sync."""
    with _lock:
        _approved[item_id] = _pending.pop(item_id, None) or _approved.get(item_id)


def unapprove(item_id: int) -> PendingPurchase | None:
    """Undo a Download (#1221): the purchase is pending again, and returned.
    None, changing nothing, for one that isn't an approved, listed purchase —
    already undone, or taken up by a sync, or a re-download's."""
    with _lock:
        purchase = _approved.get(item_id)
        if purchase is None:
            return None
        del _approved[item_id]
        _pending[item_id] = purchase
        return purchase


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
    """Clear all state (pending + approved). For demo re-seed and test isolation."""
    with _lock:
        _pending.clear()
        _approved.clear()

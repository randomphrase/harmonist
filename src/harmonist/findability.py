"""Local folder fixes worth reviewing in the Inbox (#1437).

One row per rename or album, even when several albums need to move for
discovery. The artist page still explains blocked findings.
Only the existing explicit actions can write, after rebuilding their plans.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from . import album_moves, artist_folders, artists, folder_ops, navidrome
from .models import Album, AlbumState

if TYPE_CHECKING:
    from .artist_nfo import Inventory
    from .config import FindabilityFix


@dataclass(frozen=True)
class Proposal:
    kind: FindabilityFix
    artist: artists.Artist
    evidence: str
    plan: artist_folders.Plan | album_moves.Plan
    album: Album | None = None
    picture: Path | None = None
    on_album: bool = False

    @property
    def label(self) -> str:
        return self.album.label if self.album else self.artist.label

    @property
    def value(self) -> str:
        # Also the browser's selection key. Never carry a tick over to a
        # different destination when a rename refreshes the Inbox.
        return f"{self.kind}:{self.plan.token}"


@dataclass(frozen=True)
class Review:
    cards: tuple[Proposal, ...] = ()
    unavailable: bool = False

    def selection(self, values: set[str]) -> tuple[list[Proposal], int]:
        """A move into or out of a selected rename needs new paths first."""
        selected = [card for card in self.cards if card.value in values]
        renamed = {c.plan.source for c in selected if isinstance(c.plan, artist_folders.Plan)}
        ready = [
            c
            for c in selected
            if isinstance(c.plan, artist_folders.Plan)
            or not any(
                parent in renamed
                for path in (c.plan.folders[0].source, c.plan.folders[0].target)
                for parent in path.parents
            )
        ]
        return ready, len(selected) - len(ready)


def _proposals(
    albums: Sequence[Album], inventory: Inventory, root: Path, kinds: frozenset[FindabilityFix]
) -> Review:
    # All folders matter for ownership. Only Library albums contribute to
    # Navidrome's lookup, just as on the artist and album pages.
    eligible = [a for a in albums if a.state in {AlbumState.COMPLETE, AlbumState.INCOMPLETE}]
    index = artists.build_index(eligible, inventory)
    folders = artist_folders.owned(albums, inventory, root) if "artist-folder" in kinds else {}
    artwork = navidrome.findings(index, inventory, root) if "album-move" in kinds else {}
    cards = []
    unavailable = False
    for artist in artists.disambiguate(index, None, inventory):
        key = artist.key
        folder = folders.get(key)
        if folder and folder.mismatch:
            try:
                rename = artist_folders.plan(root, key, folder, inventory)
            except folder_ops.Unavailable:
                pass  # The artist page explains why this spelling can't be offered.
            except OSError:
                unavailable = True
            else:
                profile = inventory.for_artist(key).profile
                picture = profile.image_path if profile else None
                cards.append(
                    Proposal("artist-folder", artist, folder.evidence, rename, picture=picture)
                )
        finding = artwork.get(key)
        if not finding or len(finding.placements) != 1:
            continue
        evidence = finding.evidence(key, inventory, root)
        for album in finding.placements[0].albums:
            try:
                move = album_moves.plan(root, key, eligible, inventory, finding, album_id=album.id)
            except folder_ops.Unavailable:
                continue  # Ambiguous or unsafe moves stay on the detail pages.
            except OSError:
                unavailable = True
                continue
            cards.append(
                Proposal(
                    "album-move",
                    artist,
                    evidence,
                    move,
                    album,
                    finding.pictures[0],
                    album.id in finding.restored,
                )
            )
    return Review(tuple(cards), unavailable)


@dataclass(frozen=True)
class _Snapshot:
    inventory: Inventory
    revisions: tuple[object, ...]
    kinds: frozenset[FindabilityFix]
    review: Review


class Inbox:
    """Share one scan's folder checks between the list and frequent status polls.

    A new inventory, even an equal one, can follow a change to an untracked
    booklet or an empty destination folder. Never use this cache for approval.
    Dismissals can change without a scan, so apply them on each read.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self._last: _Snapshot | None = None

    def invalidate(self) -> None:
        """A refused action may have seen a change outside the music scan."""
        self._last = None

    def review(
        self,
        albums: Sequence[Album],
        inventory: Inventory,
        preferences: Mapping[FindabilityFix, Mapping[str, str] | None],
        *,
        retry: bool,
    ) -> Review:
        active = {kind: saved for kind, saved in preferences.items() if saved is not None}
        if not active or not inventory.identities_complete:
            return Review(unavailable=True)
        kinds = frozenset(active)
        revisions = tuple(a.revision for a in albums)
        last = self._last
        if (
            last is None
            or inventory is not last.inventory
            or revisions != last.revisions
            or kinds != last.kinds
            or (retry and last.review.unavailable)
        ):
            review = _proposals(albums, inventory, self.root, kinds)
            fresh = _Snapshot(inventory, revisions, kinds, review)
            if self._last is last:  # Don't undo a concurrent invalidation.
                self._last = fresh
            last = fresh
        return Review(
            tuple(
                card
                for card in last.review.cards
                if active[card.kind].get(card.artist.key) != card.evidence
            ),
            last.review.unavailable or len(active) != len(preferences),
        )

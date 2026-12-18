"""Tests for the in-memory sidecar/dedup index + its single update points."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import cast

from harmonist import library_index
from harmonist import sidecar as scmod
from harmonist.models import Album, BandcampInfo, Sidecar


@dataclass
class _A:  # minimal Album stand-in: reset_from reads only .path + .sidecar
    path: Path
    sidecar: Sidecar | None


def _sc(store_url: str | None = None, item_id: int | None = None) -> Sidecar:
    return Sidecar(
        store_url=store_url,
        mb_release_id="rel",
        bandcamp=BandcampInfo(item_id=item_id) if item_id is not None else None,
    )


def _albums(*items: tuple[Path, Sidecar]) -> list[Album]:
    return cast("list[Album]", [_A(p, s) for p, s in items])


def test_reset_from_builds_all_indexes():
    library_index.reset_from(
        _albums(
            (Path("/m/A"), _sc(store_url="https://x.bandcamp.com/album/a", item_id=111)),
            (Path("/m/B"), _sc(store_url="https://y.bandcamp.com/album/b")),  # unlinked
        )
    )
    assert library_index.item_ids() == {111}
    exact = library_index.purchase_matches("https://x.bandcamp.com/album/a")
    assert exact.exact is not None and exact.exact.album_dir == Path("/m/A")
    assert exact.exact.linked and not exact.copies
    # The slug index reaches across subdomains, and says which side of that line
    # each copy is on — a same-host copy is the release, a cross-host one is a
    # candidate its caller has to confirm (#425).
    same_host = library_index.purchase_matches("https://x.bandcamp.com/album/a/").copies
    assert [(c.album_dir, c.linked, c.same_host) for c in same_host] == [(Path("/m/A"), True, True)]
    elsewhere = library_index.purchase_matches("https://other.bandcamp.com/album/a").copies
    assert [(c.album_dir, c.same_host, c.mb_release_id) for c in elsewhere] == [
        (Path("/m/A"), False, "rel")
    ]


def test_upsert_then_remove_maintain_indexes():
    library_index.clear()
    library_index.upsert(Path("/m/A"), _sc(store_url="https://x.bandcamp.com/album/a", item_id=5))
    assert library_index.item_ids() == {5}
    # an item_id change must drop the stale id, not accumulate it:
    library_index.upsert(Path("/m/A"), _sc(store_url="https://x.bandcamp.com/album/a", item_id=6))
    assert library_index.item_ids() == {6}
    library_index.remove(Path("/m/A"))
    assert library_index.item_ids() == set()
    assert not library_index.purchase_matches("https://x.bandcamp.com/album/a").folders()


def test_slug_copies_carries_linked_flag_and_host():
    library_index.reset_from(
        _albums(
            (Path("/m/linked"), _sc(store_url="https://label.bandcamp.com/album/home", item_id=9)),
            (Path("/m/unl"), _sc(store_url="https://artist.bandcamp.com/album/home")),
        )
    )
    copies = {
        c.album_dir: c
        for c in library_index.purchase_matches("https://artist.bandcamp.com/album/home/").copies
    }

    assert copies[Path("/m/linked")].linked and not copies[Path("/m/unl")].linked
    # `/album/home` is a slug three different artists will have; only the album on
    # the host the purchase came from is this release on the index's own evidence.
    assert copies[Path("/m/unl")].same_host
    assert not copies[Path("/m/linked")].same_host


def test_a_www_prefix_is_not_a_different_bandcamp_page():
    library_index.reset_from(
        _albums((Path("/m/A"), _sc(store_url="https://artist.bandcamp.com/album/home")))
    )
    copies = library_index.purchase_matches("https://www.artist.bandcamp.com/album/home").copies

    assert [c.same_host for c in copies] == [True]


def test_sidecar_write_and_delete_are_the_single_update_points(tmp_path):
    library_index.clear()
    d = tmp_path / "Album"
    d.mkdir()
    scmod.write(d, _sc(store_url="https://x.bandcamp.com/album/foo", item_id=77))
    assert 77 in library_index.item_ids()  # write → indexed
    match = library_index.purchase_matches("https://x.bandcamp.com/album/foo").exact
    assert match is not None and match.album_dir == d
    scmod.delete_all(tmp_path)
    assert library_index.item_ids() == set()  # delete_all → cleared

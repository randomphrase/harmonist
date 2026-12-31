"""Destination safety against the real bandcampsync downloader (#703)."""

import asyncio
import json
import unicodedata
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from zipfile import ZipFile

import pytest
from bandcampsync.bandcamp import BandcampItem
from bandcampsync.sync import Syncer

from harmonist import activity, library_index, pending_downloads, sidecar
from harmonist.bandcamp_hook import HarmonistSyncer, _artist_folder, _loosely
from harmonist.models import BandcampInfo, Sidecar
from harmonist.pending_downloads import PendingPurchase


def _purchase(item_id=202, title="Favourite", band="Artist"):
    return BandcampItem(
        {
            "item_id": item_id,
            "item_type": "album",
            "band_name": band,
            "item_title": title,
            "item_url": f"https://artist.bandcamp.com/album/edition-{item_id}",
            "is_preorder": False,
            "token": f"token-{item_id}",
            "purchased": None,
        }
    )


def _offline_bandcamp(monkeypatch, *purchases):
    bandcamp = MagicMock(purchases=list(purchases), collection_items=list(purchases))
    bandcamp.check_download_stat.return_value = "https://bandcamp.invalid/download"
    monkeypatch.setattr("bandcampsync.sync.Bandcamp", lambda cookies, impersonate: bandcamp)

    def download_file(url, target, impersonate):
        with ZipFile(target, "w") as archive:
            archive.write(Path(__file__).parent / "fixtures" / "sine.m4a", "01 Track.m4a")
        return "application/zip"

    network = MagicMock(side_effect=download_file)
    monkeypatch.setattr("bandcampsync.sync.download_file", network)
    return network


@pytest.fixture
def downloads(tmp_path, monkeypatch):
    """Only the network is fake; destination selection, skip and writes are real."""
    library_index.clear()
    pending_downloads.reset()
    music = tmp_path / "music"
    music.mkdir()
    ignores = tmp_path / "ignores.txt"
    ignores.write_text("# empty\n")
    network = _offline_bandcamp(monkeypatch)
    syncer = HarmonistSyncer(
        cookies="fake",
        dir_path=music,
        media_format="alac",
        max_downloads_per_sync=5,
        ign_file_path=ignores,
        auto_run=False,
    )
    activity.install_log_handler()
    yield syncer, network
    library_index.clear()
    pending_downloads.reset()


def _snapshot(directory):
    return {p.name: p.read_bytes() for p in directory.iterdir()}


@pytest.mark.parametrize("approved", [False, True])
@pytest.mark.parametrize("limit", [0, 5])
def test_different_purchase_marker_blocks_before_upstream_skip(downloads, approved, limit):
    syncer, network = downloads
    purchase = _purchase()
    destination = syncer.local_media.get_path_for_purchase(purchase)
    destination.mkdir(parents=True)
    (destination / "bandcamp_item_id.txt").write_text("101\n")
    (destination / "01 Track.m4a").write_bytes(b"original edition")
    before = _snapshot(destination)
    syncer._max_downloads_per_sync = limit
    if approved:
        pending_downloads.approve(purchase.item_id)

    assert syncer.sync_item(purchase) is False

    assert syncer._unfinished == {202}
    assert [p.item_id for p in syncer._pending_this_run] == [202]
    assert not syncer.ignores.is_ignored(purchase)
    network.assert_not_called()
    assert _snapshot(destination) == before
    errors = [e.message for e in activity.recent() if "Download blocked" in e.message]
    assert len(errors) == 1
    assert str(destination) in errors[0]
    assert "202" in errors[0]


@pytest.mark.parametrize(
    "ownership",
    [
        "unknown",
        "different_sidecar",
        "corrupt_marker",
        "corrupt_sidecar",
        "unsupported_sidecar",
        "conflicting",
        "conflicting_marker",
    ],
)
def test_occupied_destination_never_receives_files(downloads, ownership):
    syncer, network = downloads
    purchase = _purchase()
    destination = syncer.local_media.get_path_for_purchase(purchase)
    destination.mkdir(parents=True)
    (destination / "01 Track.m4a").write_bytes(b"original edition")
    if ownership in {"different_sidecar", "conflicting"}:
        sidecar.write(destination, Sidecar(bandcamp=BandcampInfo(item_id=101)))
    if ownership == "conflicting":
        (destination / "bandcamp_item_id.txt").write_text("202\n")
    if ownership == "corrupt_marker":
        (destination / "bandcamp_item_id.txt").write_text("not an ID\n")
    if ownership == "corrupt_sidecar":
        (destination / ".harmonist.json").write_text("not JSON")
    if ownership == "unsupported_sidecar":
        (destination / ".harmonist.json").write_text(json.dumps({"schema_version": 999}))
    if ownership == "conflicting_marker":
        sidecar.write(destination, Sidecar(bandcamp=BandcampInfo(item_id=202)))
        (destination / "bandcamp_item_id.txt").write_text("101\n")
    before = _snapshot(destination)

    assert syncer.sync_item(purchase) is False

    network.assert_not_called()
    assert _snapshot(destination) == before
    assert syncer._unfinished == {202}
    assert [p.item_id for p in syncer._pending_this_run] == [202]


def test_unreadable_destination_is_blocked_and_reported(downloads, monkeypatch):
    syncer, network = downloads
    purchase = _purchase()
    destination = syncer.local_media.get_path_for_purchase(purchase)
    destination.mkdir(parents=True)
    original_iterdir = Path.iterdir

    def unreadable(path):
        if path == destination:
            raise PermissionError("cannot list destination")
        return original_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", unreadable)
    assert syncer.sync_item(purchase) is False
    network.assert_not_called()
    assert syncer._unfinished == {202}
    assert any("cannot list destination" in e.message for e in activity.recent())


@pytest.mark.parametrize("ownership", ["marker", "sidecar", "both"])
@pytest.mark.parametrize("hidden", [True, False])
def test_exact_purchase_is_skipped_without_rewriting(downloads, ownership, hidden):
    syncer, network = downloads
    purchase = _purchase()
    # A hidden purchase is still eligible when the downloader includes hidden items.
    purchase._data["hidden"] = hidden
    syncer.skip_hidden = False
    destination = syncer.local_media.get_path_for_purchase(purchase)
    destination.mkdir(parents=True)
    (destination / "01 Track.m4a").write_bytes(b"already downloaded")
    if ownership in {"marker", "both"}:
        (destination / "bandcamp_item_id.txt").write_text("202\n")
    if ownership in {"sidecar", "both"}:
        sidecar.write(destination, Sidecar(bandcamp=BandcampInfo(item_id=202)))
    before = _snapshot(destination)
    ended = syncer._write_owner.ended()

    assert syncer.sync_item(purchase) is False
    assert syncer.sync_item(purchase) is False

    network.assert_not_called()
    assert _snapshot(destination) == before
    assert syncer._write_owner.ended() == ended
    assert syncer._unfinished == set()
    assert syncer._pending_this_run == []


@pytest.mark.parametrize("reason", ["local", "hidden", "ignored", "preorder"])
def test_skipped_purchase_never_reserves_a_download_folder(downloads, reason):
    syncer, network = downloads
    purchase = _purchase()
    destination = syncer.local_media.get_path_for_purchase(purchase)
    if reason == "hidden":
        purchase._data["hidden"] = True
        syncer.skip_hidden = True
    if reason == "preorder":
        purchase._data["is_preorder"] = True
    if reason in {"local", "ignored"}:
        syncer.local_media.media[purchase.item_id] = destination
    if reason == "ignored":
        syncer.ignores.ids.add(purchase.item_id)

    before = syncer._write_owner.ended()
    assert not syncer.sync_item(purchase)

    network.assert_not_called()
    assert syncer._unfinished == ({purchase.item_id} if reason == "preorder" else set())
    assert syncer.show_id_file_warning == (reason == "ignored")
    assert syncer._write_owner.ended() == before


@pytest.mark.parametrize("empty_folder", [False, True])
def test_free_destination_downloads_once(downloads, empty_folder):
    syncer, network = downloads
    purchase = _purchase()
    destination = syncer.local_media.get_path_for_purchase(purchase)
    if empty_folder:
        destination.mkdir(parents=True)

    assert syncer.sync_item(purchase) is True
    before = _snapshot(destination)
    assert syncer.sync_item(purchase) is False

    network.assert_called_once()
    assert _snapshot(destination) == before
    assert sidecar.read(destination).bandcamp.item_id == 202


def test_download_moved_aside_by_its_name_is_recorded_where_it_landed(downloads, monkeypatch):
    """bandcampsync picks a "Title [id]" folder during sync_item when the ignore
    file lists another purchase under this name."""
    syncer, _ = downloads
    recorded = []
    monkeypatch.setattr(
        "harmonist.bandcamp_hook.audit.record",
        lambda event, **fields: recorded.append((event, fields)),
    )
    syncer.ignores.add(_purchase(101, "Favourite"))
    purchase = _purchase(202, "Favourite")
    plain = syncer.local_media.get_path_for_purchase(purchase)

    assert syncer.sync_item(purchase) is True

    landed = plain.with_name("Favourite [202]")
    assert (landed / "01 Track.m4a").is_file()
    written = sidecar.read(landed)
    assert written is not None and written.bandcamp.item_id == 202
    assert [f["path"] for event, f in recorded if event == "download"] == [landed]
    assert not plain.exists()


def _artist_folders(syncer):
    return sorted(p.name for p in syncer.local_media.media_dir.iterdir() if p.is_dir())


# Names are written with escapes where the encoding matters: an editor or a
# formatter can change one form into the other without it showing.
ZAKE = "zak\u00e8"
ZAKE_SPLIT = "zake\u0300"


@pytest.mark.parametrize(
    ("band", "existing"),
    [
        ("variant", "Variant"),
        (ZAKE, ZAKE),
        (ZAKE, ZAKE_SPLIT),
        (ZAKE, "Zak\u00e8"),
        ("zake", ZAKE),
        (ZAKE, "zake"),
    ],
    ids=["case", "accent", "split_accent", "case_and_accent", "no_accent", "added_accent"],
)
def test_download_joins_the_artists_existing_folder(downloads, band, existing):
    """Bandcamp doesn't spell an artist the same way on every purchase, and each
    spelling used to start a folder of its own (#213)."""
    syncer, network = downloads
    (syncer.local_media.media_dir / existing / "Earlier").mkdir(parents=True)
    purchase = _purchase(band=band)

    assert syncer.sync_item(purchase) is True
    assert syncer.sync_item(purchase) is False

    network.assert_called_once()
    assert _artist_folders(syncer) == [existing]
    landed = syncer.local_media.media_dir / existing / "Favourite"
    assert (landed / "01 Track.m4a").is_file()
    written = sidecar.read(landed)
    assert written is not None and written.bandcamp.item_id == 202


@pytest.mark.parametrize(
    ("near", "chosen"),
    [
        (["Variant", "variant"], "variant"),
        (["Variant", "VARIANT"], "variant"),
        (["Variant"], "Variant"),
        ([], "variant"),
    ],
    ids=["exact_first", "several", "only_one", "none"],
)
def test_artist_folder_choice_by_case(near, chosen):
    """Tried on names alone, as a filesystem that ignores case can't hold these."""
    assert _artist_folder("variant", near) == chosen


def test_artist_folder_choice_prefers_composed_accents():
    assert _artist_folder(ZAKE_SPLIT, [ZAKE_SPLIT, ZAKE]) == ZAKE
    assert _artist_folder(ZAKE_SPLIT, [ZAKE_SPLIT, "zake"]) == ZAKE_SPLIT


def test_marks_that_make_another_letter_are_not_accents():
    assert _loosely("\u304b") != _loosely("\u304c")  # か and が
    assert _loosely("\u304c") == _loosely("\u304b\u3099")  # が, together and split


def test_a_file_is_not_an_artists_folder(downloads):
    syncer, _ = downloads
    (syncer.local_media.media_dir / "zake").write_text("not a folder")

    assert syncer.sync_item(_purchase(band=ZAKE)) is True

    assert _artist_folders(syncer) == [ZAKE]


def test_two_spellings_in_one_sync_share_a_folder(downloads):
    syncer, _ = downloads
    first, second = _purchase(101, "First", "Variant"), _purchase(202, "Second", "variant")
    syncer.bandcamp.purchases = [first, second]
    syncer.bandcamp.collection_items = [first, second]

    asyncio.run(syncer.sync_items())

    assert _artist_folders(syncer) == ["Variant"]
    assert syncer.new_items == 2


def test_new_artist_folder_is_named_with_composed_accents(downloads):
    """bandcampsync splits an accent from its letter. Navidrome's artist NFO
    plugin looks for the name in the tags, which has them together."""
    syncer, _ = downloads

    assert syncer.sync_item(_purchase(band=ZAKE)) is True

    (folder,) = _artist_folders(syncer)
    assert folder == unicodedata.normalize("NFC", folder) == ZAKE


def test_several_near_matches_leave_the_download_its_own_folder(downloads, monkeypatch):
    syncer, _ = downloads
    recorded = []
    monkeypatch.setattr(
        "harmonist.bandcamp_hook.audit.record",
        lambda event, **fields: recorded.append((event, fields)),
    )
    for name in ("zake", "zak\u00e9"):
        (syncer.local_media.media_dir / name).mkdir()

    assert syncer.sync_item(_purchase(band=ZAKE)) is True

    assert _artist_folders(syncer) == sorted(["zake", "zak\u00e9", ZAKE])
    (collision,) = [fields for event, fields in recorded if event == "case_collision"]
    assert collision["created"].name == ZAKE
    assert collision["existing"].name in {"zake", "zak\u00e9"}


def test_the_artists_folder_is_settled_before_the_download_starts(downloads):
    """The folder checked and reserved is the one the files and sidecar go to,
    even if another that matches appears while they download."""
    syncer, network = downloads
    media_dir = syncer.local_media.media_dir
    (media_dir / "zake").mkdir()
    download = network.side_effect

    def appears_meanwhile(*args, **kwargs):
        (media_dir / "zak\u00e9").mkdir()
        return download(*args, **kwargs)

    network.side_effect = appears_meanwhile
    assert syncer.sync_item(_purchase(band=ZAKE)) is True

    assert _artist_folders(syncer) == sorted(["zake", "zak\u00e9"])
    assert (media_dir / "zake" / "Favourite" / "01 Track.m4a").is_file()
    assert sidecar.read(media_dir / "zake" / "Favourite") is not None


def test_undecided_lookalike_stays_reachable_by_later_syncs(downloads, monkeypatch):
    """A purchase held for the user's decision must not fall behind the checkpoint,
    or the next sync stops before it and Download can never be acted on."""
    syncer, network = downloads
    lookalike, older = _purchase(202, "Tides"), _purchase(101, "Older")
    other_page = SimpleNamespace(album_dir=Path("Tides"), linked=True)
    monkeypatch.setattr(
        syncer,
        "_copies_of_release",
        lambda url, copies: ([], [other_page] if url.endswith("edition-202") else []),
    )
    syncer.bandcamp.purchases = [lookalike]
    syncer.bandcamp.collection_items = [lookalike, older]

    asyncio.run(syncer.sync_items())
    asyncio.run(syncer.sync_items())

    network.assert_not_called()
    assert [p.item_id for p in pending_downloads.all_pending()] == [202]
    syncer.collection_checkpoint_token = syncer._load_collection_checkpoint()
    assert syncer._should_stop_loading_purchase(lookalike) is False
    assert syncer._should_stop_loading_purchase(older) is True

    pending_downloads.approve(202)
    assert syncer.sync_item(lookalike) is True
    network.assert_called_once()


def test_cleaned_filename_collision_stays_pending_across_syncs(downloads):
    syncer, network = downloads
    older, newer = _purchase(101, "Favourite?"), _purchase(202, "Favourite")
    destination = syncer.local_media.get_path_for_purchase(older)
    assert destination == syncer.local_media.get_path_for_purchase(newer)
    destination.mkdir(parents=True)
    (destination / "01 Track.m4a").write_bytes(b"original edition")
    (destination / "bandcamp_item_id.txt").write_text("101\n")
    before = _snapshot(destination)
    syncer.bandcamp.purchases = [newer]
    syncer.bandcamp.collection_items = [newer, older]

    asyncio.run(syncer.sync_items())
    asyncio.run(syncer.sync_items())

    network.assert_not_called()
    assert _snapshot(destination) == before
    assert [p.item_id for p in pending_downloads.all_pending()] == [202]
    checkpoint = json.loads(syncer.state_file_path.read_text())
    assert checkpoint["last_seen_item_id"] == 101
    assert not syncer.ignores.is_ignored(newer)

    # Moving the old edition intact frees the destination; the approved retry
    # then downloads normally without changing the archived ownership evidence.
    moved = destination.with_name("Favourite (original)")
    destination.rename(moved)
    pending_downloads.approve(202)
    assert syncer.sync_item(newer) is True
    network.assert_called_once()
    assert _snapshot(moved) == before


def _approved(purchase: BandcampItem) -> None:
    """The purchase as a potential download, then Download pressed on it."""
    pending_downloads.replace_all(
        [PendingPurchase(purchase.item_id, "Artist", purchase.item_title, "u", "alac")]
    )
    pending_downloads.approve(purchase.item_id)


@pytest.mark.parametrize(
    ("outcome", "still_approved", "pending"),
    [
        ("downloaded", False, []),
        ("owned", False, []),
        ("ignored", False, []),
        ("occupied", False, [202]),
        ("preorder", True, []),
        ("failed", True, []),
    ],
)
def test_an_approval_lasts_until_a_sync_takes_the_purchase_up(
    downloads, monkeypatch, outcome, still_approved, pending
):
    """A purchase the user chose to download stays listed so, with its Undo,
    until a sync has done with it (#1221): downloaded it, or found it already
    on disk, ignored, or its folder taken by other files, which lists it
    again to be decided once the folder is sorted out. A pre-order Bandcamp
    won't serve yet, or a download that failed, is still to come."""
    syncer, network = downloads
    purchase = _purchase()
    destination = syncer.local_media.get_path_for_purchase(purchase)
    if outcome in {"owned", "occupied"}:
        destination.mkdir(parents=True)
        (destination / "01 Track.m4a").write_bytes(b"files")
        owner = "202" if outcome == "owned" else "101"
        (destination / "bandcamp_item_id.txt").write_text(f"{owner}\n")
    if outcome == "ignored":
        syncer.ignores.ids.add(202)
    if outcome == "preorder":
        purchase._data["is_preorder"] = True
    if outcome == "failed":
        monkeypatch.setattr(Syncer, "sync_item", lambda self, item, encoding=None: False)
    _approved(purchase)
    syncer.bandcamp.purchases = [purchase]
    syncer.bandcamp.collection_items = [purchase]

    asyncio.run(syncer.sync_items())

    assert pending_downloads.is_approved(202) is still_approved
    assert [p.item_id for p in pending_downloads.all_approved()] == (
        [202] if still_approved else []
    )
    assert [p.item_id for p in pending_downloads.all_pending()] == pending
    assert network.called is (outcome == "downloaded")


def test_an_approval_made_once_the_sync_has_passed_waits_for_the_next(downloads, monkeypatch):
    """Download pressed while a link-only sync is already deciding on the
    purchase is for the next sync: this one lists it as it found it, and the
    approval stands rather than being taken as done."""
    syncer, network = downloads
    purchase = _purchase()
    pending_downloads.replace_all(
        [PendingPurchase(202, "Artist", purchase.item_title, "u", "alac")]
    )
    monkeypatch.setattr(syncer, "_link_only", True)
    monkeypatch.setattr(syncer, "_progress_callback", lambda label: pending_downloads.approve(202))
    syncer.bandcamp.purchases = [purchase]
    syncer.bandcamp.collection_items = [purchase]

    asyncio.run(syncer.sync_items())

    network.assert_not_called()
    assert [p.item_id for p in pending_downloads.all_approved()] == [202]
    assert pending_downloads.all_pending() == []

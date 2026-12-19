"""Basic tests for demo mode."""

from __future__ import annotations

import asyncio
from pathlib import Path
from threading import Event

import pytest
from fastapi.testclient import TestClient

from harmonist import activity_store, demo, scanner
from harmonist import sidecar as sc
from harmonist.config import BandcampConfig, Config, PathsConfig, ServerConfig, TestConfig
from harmonist.models import AlbumState
from harmonist.tagger import ATOM_COMMENT, ATOM_MB_ALBUM_ID
from harmonist.transforms import TaggingChoices
from harmonist.web.main import create_app


@pytest.fixture
def music_dir(tmp_path):
    return tmp_path / "music"


@pytest.fixture(autouse=True)
def reset_pending_downloads():
    """Each test starts (and ends) with clean potential-download state."""
    demo.pending_downloads.reset()
    yield
    demo.pending_downloads.reset()


@pytest.fixture(autouse=True)
def disable_sync_delays(monkeypatch):
    """Don't wait between demo sync steps in tests."""
    monkeypatch.setattr(demo, "STEP_DELAY_SECONDS", 0)


def test_seed_writes_marker_and_albums(music_dir):
    demo.seed(music_dir)
    assert demo.is_demo_dir(music_dir)
    # All 6 LIBRARY entries materialised
    artists = sorted(p.name for p in music_dir.iterdir() if p.is_dir())
    assert "Wyld Stallion" in artists
    assert "Sex Bob-omb" in artists
    assert "Sonic Death Monkey" in artists
    assert "The Thamesmen" in artists
    assert "Dingoes Ate My Baby" in artists
    assert "Various Artists" in artists


def test_demo_has_an_album_whose_tags_differ_from_musicbrainz(music_dir):
    """The comparison's most interesting states — a stacked pair, in-value
    emphasis, and tracks disagreeing with each other — were unreachable in demo,
    because every seeded album either matched MusicBrainz or simply lacked the
    field. Demo is where people first meet the feature (#106).

    Also guards the state: the skew uses display fields only. Disagreeing on
    ©alb or the MB Album Id is what `scanner._check_consistency` watches, so
    doing it there would flip this album to INCONSISTENT and out of the Library.
    """
    from harmonist import formats
    from harmonist.compare import Agreement, album_fields
    from harmonist.tagger import tagsets_for

    demo.install()
    demo.seed(music_dir)
    album = next(a for a in scanner.scan(music_dir) if a.title == "The Rural Juror (OST)")
    assert album.state == AlbumState.COMPLETE  # the skew must not change state

    tracks = [(f.name, formats.read_tags(f)) for f in sorted(album.path.glob("*.m4a"))]
    release = demo.MB_RELEASES["demo-rel-rural-juror"]
    by_label = {f.label: f for f in album_fields(tracks, tagsets_for(release, TaggingChoices())[0])}

    # A genuine two-sided difference, not merely a MusicBrainz-only addition.
    artist = by_label["Album artist"]
    assert artist.agreement is Agreement.DIFFERS
    assert artist.disk and artist.mb
    assert artist.disk_runs, "the difference is too coarse to mark in place"

    # …and one where the album's own tracks disagree, for the consensus pill.
    date = by_label["Date"]
    assert date.agreement is Agreement.DIFFERS
    assert date.consensus is not None and not date.consensus.is_unanimous


def test_seed_produces_each_state(music_dir):
    demo.seed(music_dir)
    albums = scanner.scan(music_dir)
    states = {a.title: a.state for a in albums}
    assert states["A Most Excellent Journey"] == AlbumState.NEW
    assert states["We Are Here To Make You Sad"] == AlbumState.NEEDS_MBID
    assert states["Top 5 Records For A Wednesday"] == AlbumState.NEEDS_MBID
    assert states["Gimme Some Money"] == AlbumState.NEEDS_MBID
    assert states["Little Bit o' Hoot, Whole Lotta Nanny"] == AlbumState.NEEDS_SYNC
    assert states["The Rural Juror (OST)"] == AlbumState.COMPLETE
    assert states["Can You Picture That?"] == AlbumState.INCOMPLETE
    # Fever Dog: tagged as the standard edition → NEEDS_SYNC (the mis-tag only
    # surfaces AFTER a sync, via detection — see test_demo_sync_surfaces_mistag).
    assert states["Fever Dog"] == AlbumState.NEEDS_SYNC
    # The Awesome Album: non-Bandcamp comment → Library, unlinked (COMPLETE).
    assert states["The Awesome Album"] == AlbumState.COMPLETE
    # Two Library albums that are terminal and wrong anyway — the population the
    # Library's filters exist to find (#174).
    assert states["Rawhide"] == AlbumState.COMPLETE
    assert states["Shout"] == AlbumState.COMPLETE


def test_seed_has_an_album_the_library_filters_can_find(music_dir):
    """Demo seeds one album per *state*, which left the Library filters with
    nothing to show: a partially tagged album and a coverless one are both
    COMPLETE, so neither existed here until #174.

    Both assertions are on scanner-derived fields, which is the point — the
    filters read what the scan already worked out, and store nothing.
    """
    demo.seed(music_dir)
    by_title = {a.title: a for a in scanner.scan(music_dir)}

    # Partially tagged: COMPLETE (not INCONSISTENT — an untagged file doesn't vote
    # on consistency), with only track 1 carrying the MB Album Id atom.
    rawhide = by_title["Rawhide"]
    assert rawhide.state == AlbumState.COMPLETE
    assert rawhide.partial_tag_count == (1, 3)

    # No artwork: no folder cover.*, and the fixture audio carries no embedded art.
    shout = by_title["Shout"]
    assert shout.state == AlbumState.COMPLETE
    assert not shout.has_cover
    assert not list(shout.path.glob("cover.*"))

    # …and the rest of the library still has its covers — `"cover": None` must not
    # have become the default for everyone.
    assert by_title["The Rural Juror (OST)"].has_cover


def test_seed_new_has_mbid_and_comment_for_reconcile(music_dir):
    """The new album should be reconcile-able (MBID atom + Bandcamp ©cmt)."""
    demo.seed(music_dir)
    from mutagen.mp4 import MP4

    track = next((music_dir / "Wyld Stallion" / "A Most Excellent Journey").glob("*.m4a"))
    audio = MP4(track)
    assert ATOM_MB_ALBUM_ID in audio
    assert "bandcamp.com" in audio[ATOM_COMMENT][0]


def test_seed_writes_cover_jpgs(music_dir):
    """Every seeded album gets artwork except the one that is deliberately
    without it — the Library's No-artwork filter needs something to find (#174).
    Named explicitly rather than skipped by a rule, so a cover going missing by
    accident still fails this."""
    demo.seed(music_dir)
    deliberately_bare = {"Shout"}
    for artist_dir in music_dir.iterdir():
        if artist_dir.is_dir():
            for album_dir in artist_dir.iterdir():
                if album_dir.is_dir():
                    has_cover = (album_dir / "cover.jpg").exists()
                    assert has_cover is (album_dir.name not in deliberately_bare), album_dir


def test_reset_refuses_when_marker_missing(music_dir):
    music_dir.mkdir()
    (music_dir / "MyRealMusic").mkdir()
    (music_dir / "MyRealMusic" / "track.m4a").write_bytes(b"important data")
    with pytest.raises(RuntimeError, match="not a demo dir"):
        demo.reset(music_dir)
    # Untouched
    assert (music_dir / "MyRealMusic" / "track.m4a").exists()


def test_reset_wipes_and_reseeds(music_dir):
    demo.seed(music_dir)
    # Drop a stray file the user might have created during play
    (music_dir / "Wyld Stallion" / "stray.txt").write_text("user added this")
    demo.reset(music_dir)
    assert not (music_dir / "Wyld Stallion" / "stray.txt").exists()
    # All seeded albums back
    assert (music_dir / "Wyld Stallion" / "A Most Excellent Journey").exists()


def test_reset_finishes_when_sqlite_removes_files_it_has_listed(music_dir, monkeypatch):
    """An async owner drops its stale connection on its own loop, at its next
    operation after the reset (#1146). When that connection is the store's last,
    SQLite removes the -wal and -shm files Reset has already listed."""
    demo.seed(music_dir, persistent_history=True)
    owner = activity_store.open_async_connection()
    owner.execute("SELECT count(*) FROM events").fetchone()
    shared = [music_dir / ".demo-activity.db-wal", music_dir / ".demo-activity.db-shm"]
    assert all(p.exists() for p in shared)
    unlink = Path.unlink
    closed: list[Path] = []

    def owner_closes_first(self: Path, missing_ok: bool = False) -> None:
        if not closed:
            closed.append(self)
            owner.close()
            # The store's own connection closed when Reset began, so this one
            # was the last: SQLite has removed the files under Reset's listing.
            assert not any(p.exists() for p in shared)
        unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", owner_closes_first)
    try:
        demo.reset(music_dir, persistent_history=True)
    finally:
        owner.close()

    assert closed, "Reset deleted no files, so the owner never closed under it"
    assert (music_dir / "Wyld Stallion" / "A Most Excellent Journey").exists()


def test_reset_clears_pending_downloads(music_dir):
    demo.seed(music_dir)
    demo.pending_downloads.replace_all(
        [demo.PendingPurchase(item_id=1, band="a", title="b", url="u", fmt="alac")]
    )
    demo.reset(music_dir)
    assert demo.pending_downloads.count() == 0


def test_link_only_sync_surfaces_potential_downloads(music_dir):
    """A link-only sync surfaces the owned-but-not-on-disk purchases as potential
    downloads (Mouse Rat matches a Library album; CB4 + Autobahn are new) and
    downloads nothing."""
    demo.seed(music_dir)
    before = {a.path.name for a in scanner.scan(music_dir)}
    result = demo.run_demo_sync(music_dir, link_only=True)
    assert result.new_items_downloaded is False
    pending = {p.title for p in demo.pending_downloads.all_pending()}
    assert "The Awesome Album" in pending  # Mouse Rat — recovered via fuzzy match
    assert "Straight Outta Lowcash" in pending  # CB4 — genuinely new
    assert "Nagelbett" in pending  # Autobahn
    # Nothing downloaded — no new album directories.
    assert {a.path.name for a in scanner.scan(music_dir)} == before


def test_full_sync_downloads_unmatched_purchases(music_dir):
    demo.seed(music_dir)
    result = demo.run_demo_sync(music_dir, link_only=False)
    assert result.new_items_downloaded is True
    after = {a.path.name for a in scanner.scan(music_dir)}
    assert "Straight Outta Lowcash" in after  # CB4 downloaded
    assert "Nagelbett" in after  # Autobahn downloaded
    assert demo.pending_downloads.count() == 1  # existing Mouse Rat copy still needs linking


def test_approved_potential_download_fetches_on_next_link_only_sync(music_dir):
    """Clicking Download on a potential-download approves it; the next link-only
    sync fetches just that one while the rest stay pending."""
    demo.seed(music_dir)
    demo.run_demo_sync(music_dir, link_only=True)  # surface them
    demo.pending_downloads.approve(2001)  # user chose Download on CB4
    demo.run_demo_sync(music_dir, link_only=True)
    after = {a.path.name for a in scanner.scan(music_dir)}
    assert "Straight Outta Lowcash" in after  # CB4 fetched
    assert "Nagelbett" not in after  # Autobahn still pending
    assert 2001 not in {p.item_id for p in demo.pending_downloads.all_pending()}


def test_run_demo_sync_reports_progress(music_dir):
    """Demo sync invokes the progress callback: item_id link-ins for existing
    albums, then downloads in a full sync."""
    demo.seed(music_dir)
    seen = []
    demo.run_demo_sync(
        music_dir, link_only=False, progress_callback=lambda label: seen.append(label)
    )
    assert any("CB4" in lbl for lbl in seen)  # a download step
    assert any("Dingoes" in lbl for lbl in seen)  # a Needs-Link → linked step


def test_run_demo_sync_links_existing_needs_sync_album(music_dir):
    """An album seeded as NEEDS_SYNC (matching Bandcamp URL, no item_id) gets its
    item_id filled in by sync — even a link-only run — without downloading."""
    demo.seed(music_dir)
    dingoes_dir = next(d for d in (music_dir / "Dingoes Ate My Baby").iterdir() if d.is_dir())
    before = sc.read(dingoes_dir)
    assert before.bandcamp is None or before.bandcamp.item_id is None

    demo.run_demo_sync(music_dir, link_only=True)

    after = sc.read(dingoes_dir)
    assert after.bandcamp is not None
    assert after.bandcamp.item_id == 1004


# ---------- mock service implementations ----------


def test_fetch_release_returns_demo_data():
    rel = demo.fetch_release("demo-rel-thamesmen")
    assert rel["title"] == "Gimme Some Money"


def test_fetch_release_unknown_mbid_raises():
    from harmonist.mb_lookup import MBError

    with pytest.raises(MBError):
        demo.fetch_release("not-a-real-demo-mbid")


def test_lookup_by_bandcamp_url():
    assert demo.lookup_by_bandcamp_url("https://thamesmen.bandcamp.com/album/gimme-some-money") == [
        "demo-rel-thamesmen"
    ]
    assert demo.lookup_by_bandcamp_url("https://example.com/whatever") == []


def test_fetch_release_urls_returns_bandcamp_url():
    urls = demo.fetch_release_urls("demo-rel-wyld")
    assert urls == ["https://wyldstallion.bandcamp.com/album/a-most-excellent-journey"]


def test_search_releases_substring_match():
    results, _ = demo.search_releases("Thamesmen", "")
    assert any(r["artist"] == "The Thamesmen" for r in results)


def test_search_releases_empty_inputs_returns_all():
    # Empty inputs match everything (a-match and t-match both true); raise the
    # limit above the dataset size so nothing is capped.
    results, total = demo.search_releases("", "", limit=100)
    assert len(results) == total == len(demo.MB_RELEASES)


def test_search_releases_counts_beyond_the_limit():
    results, total = demo.search_releases("", "", limit=1)
    assert len(results) == 1
    assert total == len(demo.MB_RELEASES)


def test_front_image_answers_with_a_placeholder_and_keeps_it(tmp_path, monkeypatch):
    """Demo mode never asks the archive; a tagging still gets a candidate to
    weigh, and it lands in the real cache like a live answer would."""
    from harmonist import cover_art

    monkeypatch.setattr(cover_art, "_caa_root", tmp_path / "caa")
    front = demo.front_image("demo-rel-x")

    assert front is not None
    assert front.data == (demo.ASSETS_DIR / "cover-7.jpg").read_bytes()
    assert cover_art.cached_image("demo-rel-x") is not None


# ---------- web integration ----------


@pytest.fixture
def demo_client(tmp_path, loop_jobs):
    cfg = Config(
        paths=PathsConfig(config_dir=tmp_path / "cfg", music_dir=tmp_path / "music"),
        bandcamp=BandcampConfig(),
        server=ServerConfig(),
        test=TestConfig(mode="fixture"),
        demo_mode=True,
    )
    cfg.paths.config_dir.mkdir(parents=True, exist_ok=True)
    client = TestClient(create_app(cfg), headers={"HX-Request": "true"})
    loop_jobs(client.app.state.scan_runner.jobs, client=client)
    return client


def test_demo_mode_seeds_on_startup(demo_client):
    r = demo_client.get("/")
    assert r.status_code == 200
    assert "Demo Mode" in r.text
    # Inbox has the seeded albums
    tasks = demo_client.get("/tasks")
    assert "Wyld Stallion" in tasks.text
    assert "Sex Bob-omb" in tasks.text
    assert "Sonic Death Monkey" in tasks.text
    assert "The Thamesmen" in tasks.text
    assert "Dingoes Ate My Baby" in tasks.text
    # Done album hidden
    assert "Various Artists" not in tasks.text


def test_demo_reset_endpoint(demo_client):
    r = demo_client.post("/demo/reset")
    assert r.status_code == 200
    assert "reset" in r.text.lower()


@pytest.mark.parametrize("name", ["update-check", "artwork-check", "auto-apply", "bulk-apply"])
def test_demo_reset_waits_for_the_owned_pass(demo_client, name):
    entered, release = Event(), Event()
    jobs = demo_client.app.state.scan_runner.jobs
    generation = activity_store.generation()

    def held():
        entered.set()
        assert release.wait(5)

    assert jobs.start_async(name, lambda: jobs.io.run(held))
    try:
        assert entered.wait(5)
        response = demo_client.post("/demo/reset")
        assert response.status_code == 409
        assert activity_store.generation() == generation
        assert "Demo is busy" in response.text
    finally:
        release.set()
        asyncio.run(jobs.wait_idle())
    assert demo_client.post("/demo/reset").status_code == 200


def test_demo_confirm_tags_album_end_to_end(demo_client):
    """Click Confirm on Thamesmen — exercises fetch_release + tagger + cover."""
    from harmonist.scanner import scan

    # Select by title — the demo now has two NEEDS_MBID-with-candidate albums
    # (Thamesmen approximate + Stillwater mis-tag), so "the candidate album" is
    # ambiguous; pick this one explicitly (order differs across platforms).
    albums = scan(demo_client.app.state.cfg.paths.music_dir)
    aid = next(a.id for a in albums if a.title == "Gimme Some Money")
    from harmonist import activity
    from test.helpers import finish_writes

    r = demo_client.post(f"/confirm/{aid}")
    assert r.status_code == 200, r.text
    finish_writes(demo_client.app)
    assert any(e.message.startswith("Matched") for e in activity.recent())
    # Album should now be in DONE state (hidden from inbox)
    tasks_after = demo_client.get("/tasks").text
    assert "Gimme Some Money" not in tasks_after


def test_sync_download_and_link_entries_name_and_link_their_album(music_dir, tmp_path):
    """#97: "Downloaded …" and "Linked … to its Bandcamp purchase" were plain
    text — no album name, no "what changed". Each now carries its album AND runs
    in an action scope, so the sidecar audit it produces (which records the
    Bandcamp item_id) attaches to the entry instead of floating unreachable."""
    from harmonist import activity, activity_store

    activity_store.init(tmp_path / "audit.db")
    demo.install()
    demo.seed(music_dir)
    activity_store.clear()

    demo.run_demo_sync(music_dir, link_only=False)

    entries = [e for e in activity.recent(40) if e.message.startswith(("Downloaded", "Linked to"))]
    assert entries, "no download/link entries were recorded"
    for e in entries:
        assert e.album_id, f"{e.message!r} has no album to link to"
        assert e.album_label and " — " in e.album_label
        assert e.message.count(e.album_label) == 0  # name lives in the column, not the text
        assert e.action_id, f"{e.message!r} ran outside an action scope"
        assert activity_store.audit_by_action([e.action_id]).get(e.action_id), (
            f"{e.message!r} has no correlated audit detail"
        )

    # The Bandcamp id is what makes a link auditable — check it actually lands.
    linked = next(e for e in entries if e.message.startswith("Linked to"))
    assert linked.action_id
    rows = activity_store.audit_by_action([linked.action_id])[linked.action_id]
    assert any("item_id=None->" in r.message for r in rows)


def test_demo_download_is_audited_and_reaches_the_album_history(music_dir, tmp_path):
    """#107: demo downloads wrote the sidecar directly and never went through the
    download audit path, so a demo album's history began at `sidecar.create` and
    looked like it appeared from nowhere. Real installs don't have this gap, but
    demo is where people form their first impression of the feature."""
    from harmonist import activity_store

    activity_store.init(tmp_path / "audit.db")
    demo.install()
    demo.seed(music_dir)
    activity_store.clear()

    demo.run_demo_sync(music_dir, link_only=False)

    downloaded = next(a for a in scanner.scan(music_dir) if a.title == "Straight Outta Lowcash")
    history = [e.message for e in activity_store.album_history(downloaded.id)]

    # Reaches the album's OWN page — which is the point. The row is written
    # before any sidecar exists, so it only gets here via the id the sidecar
    # then adopts as its temp_uid.
    assert any(m.startswith("download ") for m in history), history
    assert any("item_id=2001" in m for m in history)
    # …and it is the FIRST thing that happened, not a footnote after the sidecar.
    assert history[-1].startswith("download "), history


def test_withdrawn_album_is_not_surrendered_before_the_first_sync(music_dir):
    """#87: "no matching Bandcamp purchase" is a conclusion the sync REACHES by
    paging the whole collection. Seeding it pre-surrendered showed a fresh demo
    install a verdict Harmonist hadn't worked out yet.

    Before a sync it's an ordinary tagged-but-unlinked album; the surrender is
    then earned by the real post-sync pass, not faked at seed time."""
    from test.async_background import _report_unmatched_after_sync

    demo.install()
    demo.seed(music_dir)

    def barry():
        return next(a for a in scanner.scan(music_dir) if "Withdrawn" in a.title)

    before = barry()
    assert before.state == AlbumState.NEEDS_SYNC
    assert before.sidecar is not None
    assert before.sidecar.mb_match_candidate is None  # no verdict yet

    cfg = Config(
        paths=PathsConfig(config_dir=music_dir.parent / "config", music_dir=music_dir),
        bandcamp=BandcampConfig(),
        server=ServerConfig(),
        test=TestConfig(mode="fixture"),
    )
    demo.run_demo_sync(music_dir, link_only=True)
    # Demo's result stub has no collection_checkpoint_token, so the runner treats
    # every demo sync as full — the condition that makes surrendering conclusive.
    _report_unmatched_after_sync(cfg, full_sync=True, albums=scanner.scan(music_dir))

    after = barry()
    assert after.state == AlbumState.NEEDS_MBID
    assert after.sidecar is not None
    assert after.sidecar.mb_match_candidate is not None
    assert after.sidecar.mb_match_candidate.unmatched_purchase is True


def test_demo_auto_resets_on_version_change(music_dir, monkeypatch):
    """A demo dir seeded against an older dataset should auto-reset."""
    demo.seed(music_dir)
    assert demo.is_demo_dir(music_dir)
    # Drop a fake older-version marker
    (music_dir / demo.DEMO_MARKER).write_text(
        "Harmonist demo data — safe to delete.\nversion: deadbeefcafe\n"
    )
    # Add a stray that should be wiped on reset
    (music_dir / "stray_artist").mkdir()
    (music_dir / "stray_artist" / "stale.txt").write_text("from old demo")

    demo.ensure_seeded(music_dir)

    # Stale file gone, marker updated to current version
    assert not (music_dir / "stray_artist").exists()
    assert demo._marker_version(music_dir) == demo.data_version()


def test_demo_no_reset_when_version_matches(music_dir):
    demo.seed(music_dir)
    # Plant a marker that should NOT trigger a reset
    (music_dir / "Wyld Stallion" / "user_added.txt").write_text("kept")
    demo.ensure_seeded(music_dir)
    assert (music_dir / "Wyld Stallion" / "user_added.txt").exists()


def test_demo_mode_off_no_demo_routes(tmp_path):
    cfg = Config(
        paths=PathsConfig(config_dir=tmp_path / "cfg", music_dir=tmp_path / "music"),
        bandcamp=BandcampConfig(),
        server=ServerConfig(),
        test=TestConfig(mode="fixture"),
        demo_mode=False,
    )
    cfg.paths.config_dir.mkdir(parents=True, exist_ok=True)
    cfg.paths.music_dir.mkdir(parents=True, exist_ok=True)
    client = TestClient(create_app(cfg), headers={"HX-Request": "true"})
    r = client.post("/demo/reset")
    assert r.status_code == 404
    # No banner
    home = client.get("/")
    assert "Demo Mode" not in home.text


def test_demo_mode_patches_every_musicbrainz_entry_point():
    """Demo mode's whole promise is that no request leaves the machine. A new
    lookup added to `mb_lookup` and not patched here breaks that silently — the
    demo goes on working, just slowly and against the real MusicBrainz, which
    is how #187's `fetch_release_track_count` shipped un-patched for an hour.

    Enumerated rather than listed, so the next one is caught by this test
    instead of by someone noticing the test suite got slower.
    """
    import inspect

    from harmonist import mb_lookup

    network = {
        name
        for name, fn in inspect.getmembers(mb_lookup, inspect.isfunction)
        if (name.startswith(("fetch_", "lookup_", "browse_", "search_")))
        and fn.__module__ == mb_lookup.__name__
    }
    assert network, "the detector itself must not silently match nothing"

    demo.install()

    unpatched = {n for n in network if getattr(mb_lookup, n).__module__ == mb_lookup.__name__}
    assert not unpatched, f"demo mode leaves these talking to the real MusicBrainz: {unpatched}"


@pytest.fixture(autouse=True)
def recovery_catalogue(monkeypatch):
    from test.demo_recovery import install

    install(monkeypatch)

"""Smoke tests for the FastAPI layer.

Not exhaustive — task 13 owns the comprehensive integration test matrix.
These verify wiring: routes load, scanner integration works, state-dispatched
templates render without crashing for each AlbumState.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
import zipfile
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from typing import Any, cast
from unittest import mock
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from mutagen.mp4 import MP4

from harmonist import (
    activity,
    activity_store,
    artwork,
    artwork_updates,
    mb_lookup,
    mb_search,
    scanner,
)
from harmonist import sidecar as sc
from harmonist.activity_store import Level, Source
from harmonist.config import (
    BandcampConfig,
    Config,
    LibraryConfig,
    PathsConfig,
    ServerConfig,
    TestConfig,
)
from harmonist.formats.m4a import ATOM_DISC_SUBTITLE, ATOM_MEDIA
from harmonist.models import BandcampInfo, MatchCandidate, Sidecar, TrackComparison
from harmonist.tagger import (
    ATOM_ALBUM,
    ATOM_ARTIST,
    ATOM_BARCODE,
    ATOM_COMMENT,
    ATOM_MB_ALBUM_COUNTRY,
    ATOM_MB_ALBUM_ID,
    ATOM_TITLE,
    ATOM_TRACK_NUM,
    AlbumPlan,
)
from harmonist.transforms import TagTransform
from harmonist.web.main import create_app
from test.helpers import finish_writes, finished_message, keep_one

FIXTURES_DIR = Path(__file__).parent / "fixtures"
SINE_M4A = FIXTURES_DIR / "sine.m4a"


@pytest.fixture
def cfg(tmp_path):
    return Config(
        paths=PathsConfig(
            config_dir=tmp_path / "config",
            music_dir=tmp_path / "music",
        ),
        bandcamp=BandcampConfig(),
        server=ServerConfig(),
        test=TestConfig(mode="fixture"),
    )


@pytest.fixture
def client(cfg, loop_jobs, bridge_mb_stubs):
    from test.artwork_helpers import StubArchive

    cfg.paths.music_dir.mkdir(parents=True, exist_ok=True)
    cfg.paths.config_dir.mkdir(parents=True, exist_ok=True)
    app = create_app(cfg)
    browser = TestClient(app, headers={"HX-Request": "true"})
    loop_jobs(app.state.scan_runner.jobs, client=browser)
    jobs = app.state.scan_runner.jobs
    bridge_mb_stubs(jobs)
    archive = StubArchive(jobs)
    app.state.cover_archive = archive
    # The CSRF middleware requires HX-Request: true on state-changing
    # methods — every real call in the app comes from HTMX, which sets
    # this. TestClient doesn't, so we inject it as a default header for
    # the whole client. See harmonist.web.security.CSRFMiddleware.
    yield browser
    # Shutdown tests may already have closed the owner's loop. The stub never
    # opens HTTP connections, so its unused client can close on this loop.
    asyncio.run(archive.close())


def _make_album(cfg, name: str, *, mbid: str | None = None, comment: str | None = None) -> Path:
    d = cfg.paths.music_dir / "Artist" / name
    d.mkdir(parents=True)
    f = d / "01 Track.m4a"
    shutil.copy(SINE_M4A, f)
    if mbid or comment:
        audio = MP4(f)
        if mbid:
            audio[ATOM_MB_ALBUM_ID] = [mbid.encode("utf-8")]
        if comment:
            audio[ATOM_COMMENT] = [comment]
        audio.save()
    return d


def _id_for(cfg, album_dir: Path) -> str:
    """Return the canonical album id (scanner-assigned). Works for NEW
    albums (registry-minted UUID) and sidecar'd albums (UUID or MBID).
    """
    from harmonist import scanner

    for a in scanner.scan(cfg.paths.music_dir):
        if a.path == album_dir:
            return a.id
    raise AssertionError(f"no album at {album_dir}")


# ---------- Bandcamp setup / deferred sync ----------


def test_header_shows_setup_when_no_cookies(client):
    """Fresh install (no cookies) → header offers setup, not sync."""
    r = client.get("/")
    assert r.status_code == 200
    assert "Set up Bandcamp sync" in r.text
    assert "Sync Bandcamp" not in r.text


def test_bandcamp_setup_modal_renders(client):
    r = client.get("/bandcamp/setup")
    assert r.status_code == 200
    assert "cookies.txt" in r.text
    assert "bandcampsync" in r.text  # instructions link
    assert 'hx-post="/bandcamp/cookies"' in r.text


def test_bandcamp_cookies_saved_from_text_flips_header(client, cfg):
    body = "# Netscape HTTP Cookie File\n.bandcamp.com\tTRUE\t/\tFALSE\t0\tident\tabc\n"
    r = client.post("/bandcamp/cookies", data={"cookies_text": body})
    assert r.status_code == 200
    assert r.headers.get("hx-refresh") == "true"
    # Cookies written to the configured path
    assert cfg.cookies_file.exists()
    assert cfg.cookies_file.read_text() == body
    # Header now offers Sync, not setup
    home = client.get("/")
    assert "Sync Bandcamp" in home.text
    assert "Set up Bandcamp sync" not in home.text


def test_bandcamp_cookies_saved_from_upload(client, cfg):
    import io

    body = b"# Netscape HTTP Cookie File\n.bandcamp.com\tTRUE\t/\tFALSE\t0\tident\txyz\n"
    r = client.post(
        "/bandcamp/cookies",
        files={"cookies_file": ("cookies.txt", io.BytesIO(body), "text/plain")},
    )
    assert r.status_code == 200
    assert r.headers.get("hx-refresh") == "true"
    assert cfg.cookies_file.read_bytes() == body


def test_bandcamp_cookies_empty_returns_error_modal(client, cfg):
    r = client.post("/bandcamp/cookies", data={"cookies_text": "   "})
    assert r.status_code == 200
    # No refresh — modal re-rendered with an error, cookies not written
    assert "hx-refresh" not in {k.lower() for k in r.headers}
    assert "Paste your cookies.txt" in r.text
    assert not cfg.cookies_file.exists()


# ---------- basic routes ----------


def test_index_renders(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "Inbox" in r.text


def test_tasks_empty_inbox(client):
    r = client.get("/tasks")
    assert r.status_code == 200
    assert "Inbox is empty" in r.text


def test_healthz(client, cfg):
    r = client.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["music_dir"] == str(cfg.paths.music_dir)
    assert body["sync_state"] == "idle"


@pytest.mark.parametrize(("reason", "action"), [("script", "reload"), ("startup", "error")])
def test_htmx_failure_is_a_server_diagnostic_only(client, caplog, reason, action):
    before = activity.recent(10)
    with mock.patch.object(client.app.state.scan_runner, "request_scan") as scan:
        response = client.post("/diagnostics/htmx", data={"reason": reason, "action": action})
    assert response.status_code == 204
    scan.assert_not_called()
    (warning,) = [r for r in caplog.records if "htmx.min.js" in r.message]
    assert warning.levelno == logging.WARNING
    assert f"reason={reason} action={action}" in warning.message
    assert activity.recent(10) == before


def test_htmx_failure_logs_bounded_exception_details_on_one_line(client, caplog):
    before = activity.recent(10)
    response = client.post(
        "/diagnostics/htmx",
        data={
            "reason": "startup",
            "action": "reload",
            "message": "TypeError: startup failed\r\n" + "x" * 512 + "message tail",
            "stack": "init@htmx.min.js:1:42\nstart@htmx.min.js:1:70\x1b"
            + "x" * 4096
            + "stack tail",
        },
    )
    assert response.status_code == 204
    (warning,) = [r.message for r in caplog.records if "Browser reported HTMX failure" in r.message]
    assert "TypeError: startup failed" in warning
    assert "init@htmx.min.js:1:42" in warning and "start@htmx.min.js:1:70" in warning
    assert warning.isprintable()
    assert "message tail" not in warning and "stack tail" not in warning
    assert activity.recent(10) == before


def test_sync_status_idle(client):
    r = client.get("/sync/status")
    assert r.status_code == 200
    body = r.json()
    assert body["state"] == "idle"
    assert "current_item" in body  # always present so the JS doesn't NPE


def test_cover_serves_embedded_art_without_folder_cover(client, cfg):
    """No cover.jpg on disk, but the track has embedded art → /cover serves it
    on the fly (200), no need to write it to disk first."""
    from mutagen.mp4 import MP4, MP4Cover

    d = _make_album(cfg, "EmbeddedArt")
    audio = MP4(d / "01 Track.m4a")
    audio["covr"] = [MP4Cover(b"\xff\xd8\xfftest-jpeg-bytes", imageformat=MP4Cover.FORMAT_JPEG)]
    audio.save()
    aid = _id_for(cfg, d)

    r = client.get(f"/cover/{aid}")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/")
    assert b"test-jpeg-bytes" in r.content


def test_inbox_card_omits_cover_request_when_no_cover(client, cfg):
    """A NEW album with no folder cover must NOT emit a /cover <img> — else
    hundreds of them flood the logs with 404s (and fetch even when collapsed)."""
    _make_album(cfg, "NoCoverAlbum")  # no cover.jpg on disk
    r = client.get("/tasks")
    assert 'src="/cover/' not in r.text


def test_inbox_card_lazy_loads_cover_when_present(client, cfg):
    d = _make_album(cfg, "HasCoverAlbum")
    (d / "cover.jpg").write_bytes(b"\xff\xd8\xff\xe0")  # looks like a JPEG header
    r = client.get("/tasks")
    assert 'src="/cover/' in r.text
    assert 'loading="lazy"' in r.text


def test_inbox_card_shows_the_path_relative_to_the_library(client, cfg):
    """Under Docker the library prefix is a container path that means nothing to
    the user, and the tail is what identifies the album — the reason audit
    records went relative in #98. The inbox card was the last place still
    printing it in full (#121). Absolute stays available on hover."""
    d = _make_album(cfg, "RelativeMe")
    body = client.get("/tasks").text

    assert f'title="{d}"' in body  # absolute, one hover away
    rel = str(d.relative_to(cfg.paths.music_dir))
    assert f">{rel}</p>" in body
    # The visible text must not be the absolute path. Checked on the rendered
    # <p> rather than the whole page, since `title` legitimately carries it.
    assert f">{d}</p>" not in body


def test_no_template_renders_a_bare_library_path(cfg):
    """A guard for the whole class, not just the card #121 fixed: `{{ album.path }}`
    is the absolute path, and every place showing it to the user wants
    `rel_path(...)`. Cheap to keep, and it fails on the next one added."""
    import re
    from pathlib import Path

    offenders = []
    for tpl in (Path(__file__).resolve().parents[1] / "templates").rglob("*.html"):
        for n, line in enumerate(tpl.read_text().splitlines(), 1):
            # `{{ album.path }}` used as content. A `title="{{ album.path }}"`
            # attribute is the intended escape hatch and is exempt.
            if re.search(r"(?<!title=\")\{\{\s*album\.path\s*\}\}(?!\")", line):
                offenders.append(f"{tpl.name}:{n}")
    assert not offenders, f"render these via rel_path(...): {offenders}"


def test_consolidated_status_endpoint(client):
    """One poll returns sync + reconcile + scan + counts, replacing separate polls."""
    r = client.get("/status")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {
        "sync",
        "reconcile",
        "scan",
        "counts",
        "pending",
        "artwork_revision",
        "progress",
        "writes",
    }
    assert body["sync"]["state"] == "idle"
    assert body["reconcile"]["state"] == "idle"
    assert "state" in body["scan"]
    # Single source of truth for the inbox/library numbers.
    for key in ("inbox", "library", "new", "needs_sync"):
        assert key in body["counts"]


def test_a_page_carries_the_counters_from_before_it_read_the_library(client, monkeypatch):
    """The status bar's first poll compares with the counters the page was drawn
    from (#1013). They are read before the handler reads anything, so they are
    never newer than what is on the page: a counter read afterwards could belong
    to a change the page doesn't show, and the poll would see nothing new. Here
    a scan and an artwork check land while the handler reads the library."""
    from bs4 import BeautifulSoup

    runner = client.app.state.scan_runner
    runner._status.seq = 4
    monkeypatch.setattr(artwork_updates, "_revision", 7)
    scan = scanner.scan

    def changes_land(music_dir):
        runner._status.seq = 5
        artwork_updates._revision = 8
        return scan(music_dir)

    monkeypatch.setattr(scanner, "scan", changes_land)
    status = BeautifulSoup(client.get("/artists").text, "html.parser").find(id="app-status")
    assert status is not None
    assert (status["data-scan-seq"], status["data-artwork-revision"]) == ("4", "7")
    assert (runner.seq, artwork_updates.revision()) == (5, 8)


def test_tasks_renders_inbox_count(client, cfg):
    """The inbox count lives inside the polled /tasks fragment so it
    updates without a full-page reload.
    """
    _make_album(cfg, "New Album")
    _make_album(cfg, "Another One")
    r = client.get("/tasks")
    assert r.status_code == 200
    assert "2" in r.text
    assert "need attention" in r.text


def test_tasks_does_not_render_library_total(client, cfg):
    """The Inbox header is for inbox concerns; library-wide totals belong
    to a separate Library box (TBD). Regression on the user's UX feedback.
    """
    _make_album(cfg, "X")
    r = client.get("/tasks")
    assert "total in library" not in r.text


def test_tasks_groups_albums_by_state_with_headers_and_instructions(client, cfg):
    """Each state appears as its own <section> with a heading + instruction line."""
    # NEEDS_MBID with store_url
    d1 = _make_album(cfg, "WithURL")
    sc.write(
        d1,
        Sidecar(
            store_url="https://x.bandcamp.com/album/y",
            bandcamp=BandcampInfo(item_id=1),
        ),
    )
    # NEEDS_MBID without store_url
    d2 = _make_album(cfg, "Manual")
    sc.write(d2, Sidecar())

    r = client.get("/tasks")
    # Both are NEEDS_MBID — single section heading
    assert ">MBID</abbr>" in r.text  # the "Needs MBID" header (MBID is an <abbr>)
    # The public store URL is available as an automatic search mode.
    assert "Store URL" in r.text
    # Manual MBID form appears too
    assert 'name="release"' in r.text


def test_tasks_state_group_omitted_when_empty(client, cfg):
    """No section header rendered for states without any albums."""
    _make_album(cfg, "Only New")
    r = client.get("/tasks")
    assert 'id="group-NEW"' in r.text
    # No NEEDS_MBID / NEEDS_SYNC sections, each drawn by its id elsewhere.
    assert 'id="group-NEEDS_MBID"' not in r.text
    assert "Needs Review" not in r.text
    assert 'id="group-NEEDS_SYNC"' not in r.text


def test_tasks_needs_sync_section_advises_sync(client, cfg):
    """The Needs Linking group names the Sync Bandcamp action."""
    d = _make_album(cfg, "UB")
    audio = MP4(d / "01 Track.m4a")
    audio[ATOM_MB_ALBUM_ID] = [b"rel-a"]
    audio.save()
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/y",
            bandcamp=BandcampInfo(item_id=None),
            mb_release_id="rel-a",
            tagged_at=datetime.now(UTC),
        ),
    )
    r = client.get("/tasks")
    assert "Needs Linking" in r.text
    # Instruction points at the (header) Sync button — there's no inline
    # bulk-sync button; the header Sync popover is the single entry point.
    assert "Sync Bandcamp to link these to your purchases." in r.text
    assert "Sync to link" not in r.text


def _section_cards(body: str, fold: str) -> list[str]:
    """A section's cards on the page drawn, by their albums' titles: each
    card's title is a heading one level below its section's."""
    from bs4 import BeautifulSoup

    section = BeautifulSoup(body, "html.parser").find(id=fold)
    return [h.get_text(strip=True) for h in section.select("h3")]


def _new_cards(body: str) -> list[str]:
    return _section_cards(body, "group-NEW")


def test_a_large_inbox_section_shows_a_page_at_a_time(client, cfg):
    """A state's section past its page of twenty shows a page of its cards,
    with the pager on its heading and the size beneath, so a big library
    import doesn't render as an endless wall of cards (#1221)."""
    from bs4 import BeautifulSoup

    for i in range(21):
        _make_album(cfg, f"New {i:02d}")
    body = client.get("/tasks").text
    first = _new_cards(body)
    assert len(first) == 20
    soup = BeautifulSoup(body, "html.parser")
    head = soup.find(id="inbox-new-head")
    assert head.select_one(".inbox-pager__range").get_text(strip=True) == "1–20 of 21"
    following = head.select_one('[aria-label="Next page"]')
    assert following is not None and following["hx-vals"] == '{"first.new": "21"}'
    sizes = [o["value"] for o in soup.select('[name="show.new"] option')]
    assert sizes == ["10", "20", "40"]
    rest = _new_cards(client.get("/tasks", params={"first.new": "21"}).text)
    assert sorted(first + rest) == [f"New {i:02d}" for i in range(21)]
    assert _new_cards(client.get("/tasks", params={"show.new": "40"}).text) == first + rest
    assert _new_cards(client.get("/tasks", params={"show.new": "10"}).text) == first[:10]


def test_a_section_that_fits_one_page_has_no_pager(client, cfg):
    """Twenty cards fit the smallest page: every card is drawn, and there is
    neither a page to step to nor a size worth choosing."""
    for i in range(20):
        _make_album(cfg, f"New {i:02d}")
    body = client.get("/tasks").text
    assert len(_new_cards(body)) == 20
    assert "inbox-pager" not in body
    assert 'name="show.new"' not in body


def test_needs_mbid_pages_its_suggestions_first(client, cfg):
    """An album with a suggestion is quicker to confirm than one needing a
    search, so the suggestions lead the section: on its first page, however
    many albums came before them."""
    for i in range(21):
        d = _make_album(cfg, f"Search {i:02d}")
        sc.write(
            d, Sidecar(store_url="https://x.bandcamp.com/album/y", bandcamp=BandcampInfo(item_id=i))
        )
    d = _make_album(cfg, "Suggested")
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/y",
            bandcamp=BandcampInfo(item_id=99),
            mb_match_candidate=MatchCandidate(
                mb_release_id="rel-s", confidence="approximate", file_count=1, track_count=1
            ),
        ),
    )
    first = _section_cards(client.get("/tasks").text, "group-NEEDS_MBID")
    assert len(first) == 20 and first[0] == "Suggested"
    rest = _section_cards(
        client.get("/tasks", params={"first.needs-mbid": "21"}).text, "group-NEEDS_MBID"
    )
    assert len(rest) == 2 and "Suggested" not in rest


def test_each_section_is_titled_a_level_above_its_cards(client, cfg):
    """A section's title is a heading, and each card's title the level below,
    so a screen reader's list of headings reads as the Inbox's outline. Each
    also takes its colour from what it waits for (#1221): New, of which nothing
    is known yet, grey; a release, orange; a Bandcamp purchase, teal."""
    from bs4 import BeautifulSoup

    from harmonist import pending_downloads as pd

    _make_album(cfg, "Unknown")
    d = _make_album(cfg, "Unconfirmed")
    sc.write(
        d, Sidecar(store_url="https://x.bandcamp.com/album/y", bandcamp=BandcampInfo(item_id=1))
    )
    _needs_sync_album(cfg, "Unlinked", "rel-u")
    pd.replace_all([_pp(50)])
    soup = BeautifulSoup(client.get("/tasks").text, "html.parser")
    tones = {}
    for fold in soup.select("details.inbox-fold"):
        assert fold.summary.h2 is not None, fold["id"]
        assert not fold.summary.select("h3"), fold["id"]
        tones[fold["id"]] = next(c for c in fold["class"] if c.startswith("inbox-fold--"))
    assert tones == {
        "group-PENDING": "inbox-fold--teal",
        "group-NEW": "inbox-fold--grey",
        "group-NEEDS_MBID": "inbox-fold--orange",
        "group-NEEDS_SYNC": "inbox-fold--teal",
    }
    assert [h.get_text(strip=True) for h in soup.select("#group-NEW h3")] == ["Unknown"]


def test_tasks_empty_state_message_distinguishes_zero_vs_all_done(client, cfg):
    # Empty library
    r = client.get("/tasks")
    assert "Drop some albums" in r.text or "Inbox is empty" in r.text


# ---------- state dispatch — each card type renders ----------


def test_new_card_rendered(client, cfg):
    _make_album(cfg, "New Album")  # untagged
    r = client.get("/tasks")
    assert "New" in r.text
    assert "doesn't know which release these are" in r.text  # the section says what's needed
    assert 'id="newtools-' in r.text  # search/paste tools present


def test_needs_mbid_card_with_store_url_rendered(client, cfg, monkeypatch):
    d = _make_album(cfg, "HasURL")
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/y",
            bandcamp=BandcampInfo(item_id=1),
        ),
    )
    r = client.get("/tasks")
    assert ">MBID</abbr>" in r.text  # the "Needs MBID" header (MBID is an <abbr>)
    assert 'value="url"' in r.text
    monkeypatch.setattr("harmonist.mb_lookup.candidate_summaries_for_url", lambda url: ([], 0))
    r = client.post(f"/manual/{_id_for(cfg, d)}/candidates", data={"suggest": "true"})
    assert "Open in Harmony" in r.text
    assert "harmony.pulsewidth.org.uk" in r.text


def test_needs_mbid_private_release_suppresses_harmony_and_store_url_search(client, cfg):
    """A private Bandcamp release (public URL 404s) must not offer Harmony
    seeding or a Store URL search — its URL can't be added to MusicBrainz. The
    manual MBID form stays, and the badge reads 'Bandcamp (private)'."""
    d = _make_album(cfg, "Private")
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/secret",
            bandcamp=BandcampInfo(item_id=1, is_private=True),
        ),
    )
    r = client.get("/tasks")
    assert ">MBID</abbr>" in r.text  # still a Needs MBID card
    assert "Open in Harmony" not in r.text
    assert "won't resolve on MusicBrainz" in r.text
    assert "Bandcamp (private)" in r.text
    # No store-URL search mode for a private release — only name search.
    assert 'value="url"' not in r.text
    assert "Find release" in r.text
    # The manual resolution path remains.
    assert 'name="release"' in r.text


def test_needs_mbid_card_without_store_url_rendered(client, cfg):
    d = _make_album(cfg, "NoURL")
    sc.write(d, Sidecar())
    r = client.get("/tasks")
    assert ">MBID</abbr>" in r.text  # the "Needs MBID" header (MBID is an <abbr>)
    # Manual MBID form is included
    assert 'name="release"' in r.text
    assert "/manual/" in r.text


def test_new_card_untagged_offers_search_no_reconcile(client, cfg):
    _make_album(cfg, "New Album")  # untagged: no MB Album Id atom
    r = client.get("/tasks")
    # The section states what's needed; the card is just the search/paste
    # tools — no per-card blurb, and no (useless here) "Reconcile from tags".
    assert "doesn't know which release these are" in r.text
    assert "Reconcile from tags" not in r.text
    assert "MB release URL or 36-char MBID" in r.text  # the paste box


def test_new_card_tagged_orphan_offers_reconcile(client, cfg):
    _make_album(cfg, "Orphan", mbid="rel-xyz")  # MB Album Id atom, no sidecar
    r = client.get("/tasks")
    assert "Reconcile from tags" in r.text


def test_needs_review_card_renders_side_by_side(client, cfg):
    d = _make_album(cfg, "NR Album")
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/y",
            bandcamp=BandcampInfo(item_id=1),
            mb_match_candidate=MatchCandidate(
                mb_release_id="rel-aaa",
                confidence="approximate",
                file_count=2,
                track_count=2,
                track_comparisons=[
                    TrackComparison(
                        file_name="01.m4a",
                        file_duration_ms=180000,
                        file_title="Side A",
                        mb_track_title="Side A",
                        mb_track_length_ms=185000,
                        delta_ms=5000,
                    ),
                    TrackComparison(
                        file_name="02.m4a",
                        file_duration_ms=200000,
                        file_title="Side B",
                        mb_track_title="Side B",
                        mb_track_length_ms=200500,
                        delta_ms=500,
                    ),
                ],
            ),
        ),
    )
    r = client.get("/tasks")
    # Merged into NEEDS_MBID: the card names the suggestion, reviewed in a dialog.
    assert ">MBID</abbr>" in r.text  # the "Needs MBID" header (MBID is an <abbr>)
    aid = _id_for(cfg, d)
    assert f'hx-get="/review/{aid}?on_album_page=false"' in r.text
    # The comparison loads separately, without a network request per card.
    comparison = client.get(f"/assignments/{aid}?cancel=true")
    assert "Track comparison is not cached" in comparison.text
    assert "Dismiss suggestion" in comparison.text
    assert "Edit track assignments" in comparison.text


def test_mistag_card_renders_open_panel_with_sibling_explanation(client, cfg):
    """A mis-tag candidate renders the 'Wrong release?' panel OPEN with a
    store-URL-based sibling explanation, kept separate from the track-count
    match-quality note."""
    d = _make_album(cfg, "Mistag Card")
    sc.write(
        d,
        Sidecar(
            store_url="https://ultimae.bandcamp.com/album/life",
            mb_match_candidate=MatchCandidate(
                mb_release_id="rel-correct",
                confidence="no_match",
                file_count=10,
                track_count=11,
                notes=["file count 10 does not match MB track count 11"],
                mistag_owned_url="https://ultimae.bandcamp.com/album/life",
                mistag_owned_label="ASURA / Life²",
                mistag_owned_disambig="24-bit",
                mistag_tagged_mbid="rel-wrong",
                mistag_tagged_label="ASURA / Life²",
                mistag_tagged_disambig="",
                mistag_release_group_mbid="rg-life",
            ),
        ),
    )
    r = client.get("/tasks")
    # The wrong-release panel is rendered OPEN and names both releases.
    assert "<details open" in r.text
    assert "Wrong release?" in r.text
    assert "ASURA / Life²" in r.text
    # Both releases link to MusicBrainz (tagged + owned/suggested), and the
    # shared release group links too.
    assert "https://musicbrainz.org/release/rel-wrong" in r.text
    assert "https://musicbrainz.org/release/rel-correct" in r.text
    assert "https://musicbrainz.org/release-group/rg-life" in r.text
    # The store URL uses the store label and consistent external-link arrow.
    assert ">Bandcamp ↗</a>" in r.text
    # Disambiguation is rendered in parentheses, visually distinct (muted span).
    assert ">(24-bit)</span>" in r.text
    # Reviewed in the same dialog as an ordinary suggestion, which repeats why.
    aid = _id_for(cfg, d)
    assert f'hx-get="/review/{aid}?on_album_page=false"' in r.text
    review = client.get(f"/review/{aid}")
    assert "https://ultimae.bandcamp.com/album/life" in review.text
    assert f'hx-get="/assignments/{aid}?cancel=true' in review.text


def test_mistag_renders_in_own_top_level_section(client, cfg):
    """A mis-tag (candidate carries mistag_owned_url) is lifted into its own
    top-level 'Likely mis-tagged' section ABOVE Needs MBID, while a plain
    NEEDS_MBID album stays under the Needs MBID header. Both remain
    AlbumState.NEEDS_MBID — this is a rendering split, not a new state."""
    mt = _make_album(cfg, "Mistagged One")
    sc.write(
        mt,
        Sidecar(
            store_url="https://ultimae.bandcamp.com/album/life",
            mb_match_candidate=MatchCandidate(
                mb_release_id="rel-correct",
                confidence="no_match",
                file_count=10,
                track_count=10,
                mistag_owned_url="https://ultimae.bandcamp.com/album/life",
                mistag_owned_label="ASURA / Life²",
                mistag_tagged_mbid="rel-wrong",
                mistag_tagged_label="ASURA / Life²",
                mistag_release_group_mbid="rg-life",
            ),
        ),
    )
    # A plain NEEDS_MBID album (sidecar, no MBID, no candidate).
    plain = _make_album(cfg, "Plain Needs Mbid")
    sc.write(plain, Sidecar())

    r = client.get("/tasks")
    body = r.text
    assert "Possibly mis-tagged" in body
    header = body.index("Needs <abbr")  # the Needs MBID group header
    # The mis-tag section is above the Needs MBID group.
    assert body.index("Possibly mis-tagged") < header
    # The mis-tagged album sits in the mis-tag section (before Needs MBID); the
    # plain one sits under Needs MBID (after it).
    assert body.index("Mistagged One") < header
    assert body.index("Plain Needs Mbid") > header


def test_surrender_card_renders_readonly_with_tools(client, cfg):
    """A surrender candidate (unmatched_purchase, no matching download) leads with
    'Move to Library' + the withdrawn-release explanation, and offers the 'wrong
    release?' escape hatch — but NO Confirm & Tag (that would loop to Needs Linking)."""
    d = _make_album(cfg, "Surrendered")
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/surrendered",
            mb_match_candidate=MatchCandidate(
                mb_release_id="rel-surr",
                confidence="exact",
                file_count=10,
                track_count=10,
                unmatched_purchase=True,
            ),
        ),
    )
    from harmonist import scanner

    a = next(x for x in scanner.scan(cfg.paths.music_dir) if x.path == d)
    r = client.get("/tasks")
    assert "No matching Bandcamp purchase" in r.text
    assert "withdrawn from Bandcamp" in r.text  # names the common cause
    # Primary action is Move to Library; no Confirm-and-tag loop.
    assert f"/surrender/{a.id}/keep" in r.text
    assert "Move to Library" in r.text
    assert "Confirm &amp; Tag" not in r.text
    assert "/confirm/" not in r.text
    # The redundant store-URL lookup is gone; the name/MBID escape hatch remains.
    assert 'value="url"' not in r.text


def test_surrender_is_audited(client, cfg):
    """#88: a surrender is named in the review gate. Setting the MBID from the
    candidate was already audited as an identity change, but
    `purchase_unavailable` — the defining, PERMANENT part of the decision — moved
    silently. The scanner then treats the album as terminal forever."""
    from harmonist import activity_store, scanner
    from harmonist.activity_store import Source

    d = _make_album(cfg, "Surrendered", mbid="rel-sur")
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/sur",
            mb_release_id=None,
            mb_match_candidate=MatchCandidate(
                mb_release_id="rel-sur",
                confidence="exact",
                file_count=1,
                track_count=1,
                unmatched_purchase=True,
            ),
        ),
    )
    a = next(x for x in scanner.scan(cfg.paths.music_dir) if x.path == d)
    activity_store.clear()

    assert client.post(f"/surrender/{a.id}/keep").status_code == 200

    rows = [e.message for e in activity_store.recent(50, source=Source.AUDIT)]
    upd = next(m for m in rows if m.startswith("sidecar.update"))
    assert "purchase_unavailable=False->True" in upd


def test_surrender_keep_marks_purchase_unavailable_and_completes(client, cfg):
    """'Move to Library' restores the release id from the surrender candidate, flags
    the purchase unavailable, and the album classifies COMPLETE — and STAYS complete
    (a re-scan won't drag it back to NEEDS_SYNC despite the Bandcamp store_url)."""
    from harmonist import scanner
    from harmonist.models import AlbumState

    d = _make_album(cfg, "Withdrawn", mbid="rel-wd")  # files tagged with rel-wd
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/withdrawn",
            mb_release_id=None,
            mb_match_candidate=MatchCandidate(
                mb_release_id="rel-wd",
                confidence="exact",
                file_count=1,
                track_count=1,
                unmatched_purchase=True,
            ),
        ),
    )
    a = next(x for x in scanner.scan(cfg.paths.music_dir) if x.path == d)
    assert a.state == AlbumState.NEEDS_MBID

    r = client.post(f"/surrender/{a.id}/keep")
    assert r.status_code == 200, r.text

    loaded = sc.read(d)
    assert loaded.purchase_unavailable is True
    assert loaded.mb_release_id == "rel-wd"
    assert loaded.mb_match_candidate is None
    after = next(x for x in scanner.scan(cfg.paths.music_dir) if x.path == d)
    assert after.state == AlbumState.COMPLETE  # terminal, despite the bandcamp store_url


def test_inconsistent_card_renders(client, cfg):
    """A dir with conflicting album tags surfaces an INCONSISTENT card,
    showing the per-file table and the Picard nudge."""
    d = _make_album(cfg, "Mixed")
    # _make_album wrote one track; add a second with a conflicting album tag.
    second = d / "02 Another.m4a"
    shutil.copy(SINE_M4A, second)
    a1 = MP4(d / "01 Track.m4a")
    a1[ATOM_ALBUM] = ["Album A"]
    a1.save()
    a2 = MP4(second)
    a2[ATOM_ALBUM] = ["Album B"]
    a2.save()

    r = client.get("/tasks")
    assert r.status_code == 200
    assert "Inconsistent" in r.text
    assert "Picard" in r.text
    # The per-file table should list both conflicting titles
    assert "Album A" in r.text
    assert "Album B" in r.text


def test_needs_sync_card_renders(client, cfg):
    d = _make_album(cfg, "UB Album")
    # Tag the file so scanner sees it as DONE-style (mb_release_id matches)
    audio = MP4(d / "01 Track.m4a")
    audio[ATOM_MB_ALBUM_ID] = [b"rel-aaa"]
    audio.save()
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/y",
            bandcamp=BandcampInfo(item_id=None),
            mb_release_id="rel-aaa",
            tagged_at=datetime.now(UTC),
        ),
    )
    r = client.get("/tasks")
    assert "Needs Linking" in r.text
    assert "Mark purchased elsewhere" in r.text
    assert 'hx-post="/unconfirmed/' in r.text
    assert 'href="https://x.bandcamp.com/album/y"' in r.text


# ---------- action endpoints ----------


def test_post_sync_starts_runner(client):
    # Replace the runner_fn to a no-op so we don't try to hit Bandcamp
    runner = client.app.state.sync_runner
    runner._runner_fn = mock.AsyncMock(return_value=None)
    r = client.post("/sync")
    assert r.status_code == 200
    assert "Sync started" in r.text


def test_sync_route_does_not_duplicate_the_start_entry(client):
    """#101: starting a sync wrote TWO feed entries — the route's flash and the
    runner's generic line — and neither said whether it was link-only. The route
    keeps its status-bar flash but no longer writes an entry; the runner writes
    the single authoritative one once it knows the mode."""
    import time

    from harmonist import activity

    runner = client.app.state.sync_runner
    runner._runner_fn = mock.AsyncMock(return_value=None)
    activity.clear()

    r = client.post("/sync")
    assert r.status_code == 200
    assert "Sync started" in r.text  # the status-bar flash still fires

    for _ in range(50):  # let the runner thread finish
        if runner.status()["state"] == "idle":
            break
        time.sleep(0.02)

    starts = [e.message for e in activity.recent(20) if "ync started" in e.message]
    assert starts == [], f"the route should write no start entry, got {starts}"


def test_post_sync_409_when_already_running(client):
    runner = client.app.state.sync_runner
    # Manually flag as running so the second POST hits the 409 branch
    runner._status.state = "running"
    r = client.post("/sync")
    assert r.status_code == 409
    assert "already running" in r.text


def test_post_sync_409_while_reconciling(client):
    # A sync must not start while a reconcile pass is in flight — it mutates
    # sidecars and the inbox. The endpoint backstops the disabled button.
    client.app.state.sync_runner._runner_fn = mock.AsyncMock(return_value=None)
    client.app.state.reconcile_runner._status.state = "running"
    r = client.post("/sync")
    assert r.status_code == 409
    assert "reconciling" in r.text.lower()


def test_post_sync_409_during_the_cold_start_scan(client):
    # Until the first scan lands there's no snapshot, so a sync would run
    # against a library it can't see. The button is disabled client-side; this
    # is the backstop for a stale page or the window before the next poll.
    client.app.state.sync_runner._runner_fn = mock.AsyncMock(return_value=None)
    client.app.state.scan_runner._status.state = "scanning"
    client.app.state.scan_runner._status.seq = 0
    r = client.post("/sync")
    assert r.status_code == 409
    assert "scanning" in r.text.lower()


def test_post_sync_allowed_during_a_later_rescan(client):
    # Only the FIRST scan blocks: a later rescan (seq > 0) has a usable
    # snapshot behind it, so it must not lock the user out of syncing.
    client.app.state.sync_runner._runner_fn = mock.AsyncMock(return_value=None)
    client.app.state.scan_runner._status.state = "scanning"
    client.app.state.scan_runner._status.seq = 3
    assert client.post("/sync").status_code == 200


def test_needs_sync_bulk_button_absent_while_reconciling(client, cfg):
    # During reconcile the inbox renders the live-count panel, not the groups —
    # so the bulk-sync button isn't offered at all (can't race the pass).
    d = _make_album(cfg, "BulkSync")
    audio = MP4(d / "01 Track.m4a")
    audio[ATOM_MB_ALBUM_ID] = [b"rel-bulk-1"]
    audio.save()
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/y",
            bandcamp=BandcampInfo(item_id=None),
            mb_release_id="rel-bulk-1",
            tagged_at=datetime.now(UTC),
        ),
    )
    client.app.state.reconcile_runner._status.state = "running"
    r = client.get("/tasks")
    assert r.status_code == 200
    assert "Sorting your library" in r.text  # the reconcile panel
    assert "sync-trigger" not in r.text  # ...no bulk-sync button


def test_needs_linking_keeps_its_cards_while_syncing(client, cfg):
    # While a sync is in flight the Needs Linking section keeps its cards, as
    # every section does (#1221), and holds them (#1260): their one action
    # links a purchase, which the sync owns. Every other section stays usable.
    from harmonist import pending_downloads as pd

    _make_album(cfg, "Fresh")  # a NEW album: its section isn't the sync's
    pd.replace_all([_pp(42)])
    d = _make_album(cfg, "BulkSyncBusy")
    audio = MP4(d / "01 Track.m4a")
    audio[ATOM_MB_ALBUM_ID] = [b"rel-bulk-3"]
    audio.save()
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/y",
            bandcamp=BandcampInfo(item_id=None),
            mb_release_id="rel-bulk-3",
            tagged_at=datetime.now(UTC),
        ),
    )
    from bs4 import BeautifulSoup

    def held() -> dict[str, bool]:
        page = BeautifulSoup(client.get("/tasks").text, "html.parser")
        return {
            group: page.find(id=group).select_one(".grid").has_attr("inert")
            for group in ("group-NEW", "group-NEEDS_SYNC", "group-PENDING")
        }

    # Nothing is held until a sync runs: the same markup can be drawn without.
    assert held() == {"group-NEW": False, "group-NEEDS_SYNC": False, "group-PENDING": False}

    client.app.state.sync_runner._status.state = "running"
    r = client.get("/tasks")
    assert r.status_code == 200

    section = BeautifulSoup(r.text, "html.parser").find(id="group-NEEDS_SYNC")
    assert [h.get_text(strip=True) for h in section.select("h3")] == ["BulkSyncBusy"]
    assert "sync-trigger" not in r.text  # no bulk-sync button
    assert held() == {"group-NEW": False, "group-NEEDS_SYNC": True, "group-PENDING": True}

    # The heading's selection sits outside the held cards: All shown, and the
    # boxes it ticks, are off too, so neither bulk button can be enabled.
    pending = BeautifulSoup(client.get("/tasks").text, "html.parser").find(id="group-PENDING")
    assert pending.select_one(".update-group__all").has_attr("disabled")
    assert all(box.has_attr("disabled") for box in pending.select(".update-pick"))


def test_tasks_shows_live_reconcile_counts(client, cfg):
    """During reconcile the inbox shows the live base+tally counts (need
    attention = reconcile.inbox, and a New/Needs-Sync/Library split building
    up) rather than the frozen snapshot — and NOT the status bar's X/Y."""
    _make_album(cfg, "Fresh")  # a NEW orphan (frozen snapshot would say 1)
    runner = client.app.state.reconcile_runner
    runner._status.state = "running"
    runner._status.completed = 143
    runner._status.total = 346
    runner._status.inbox = 60
    runner._status.new = 5
    runner._status.needs_sync = 55
    runner._status.library = 78
    r = client.get("/tasks")
    assert r.status_code == 200
    assert "Sorting your library" in r.text  # the live-count panel
    # In-page "need attention" tracks reconcile.inbox (the tab badge itself now
    # comes from /status `counts`, tested separately).
    assert ">60</span> need attention" in r.text
    assert ">5</span> New" in r.text  # the building split
    assert ">55</span> Needs Linking" in r.text
    assert ">78</span> to Library" in r.text
    assert "143 / 346" not in r.text  # progress lives in the status bar
    assert "Fresh" not in r.text  # frozen card list not rendered


def test_tasks_kicks_reconcile_only_for_reconcilable_orphan(client, cfg):
    """A NEW album with an MBID atom (reconcilable) kicks reconcile; an
    untagged orphan does not — so incidental inbox refreshes don't churn."""
    started: list[bool] = []

    def fake_start() -> bool:
        started.append(True)
        return True

    client.app.state.reconcile_runner.start = fake_start

    _make_album(cfg, "Untagged")  # NEW, no MBID atom → not reconcilable
    client.get("/tasks")
    assert started == []  # untagged orphan must NOT kick reconcile

    _make_album(cfg, "Tagged", mbid="rel-z")  # NEW + MBID atom → reconcilable
    client.get("/tasks")
    assert started == [True]  # now there's something reconcile can resolve


def test_tasks_skips_reconcile_for_forgotten_orphan(client, cfg):
    """A Forgotten (exempt) MBID-tagged orphan must not kick reconcile — the
    runner would skip it anyway, so kicking would loop forever."""
    started: list[bool] = []

    def fake_start() -> bool:
        started.append(True)
        return True

    client.app.state.reconcile_runner.start = fake_start

    d = _make_album(cfg, "Forgotten", mbid="rel-f")  # NEW + MBID atom
    client.app.state.forgotten_paths.add(d)
    client.get("/tasks")
    assert started == []


def test_tasks_hides_groups_and_shows_panel_while_reconciling(client, cfg):
    """While reconcile runs, the inbox shows the live-count panel instead of the
    (frozen, re-polled) group card lists."""
    _make_album(cfg, "FreshOne")  # NEW orphan; frozen snapshot would render it
    runner = client.app.state.reconcile_runner
    runner._status.state = "running"
    runner._status.new = 3
    r = client.get("/tasks")
    assert r.status_code == 200
    assert "Sorting your library" in r.text  # the live-count panel
    assert ">3</span> New" in r.text  # the building split
    assert "FreshOne" not in r.text  # no card rendered
    assert "Show all" not in r.text  # ...and no disclosure


def test_tasks_new_group_shows_cards_when_idle(client, cfg):
    """Sanity counterpart: with no reconcile running the NEW card renders."""
    _make_album(cfg, "FreshTwo")
    r = client.get("/tasks")
    assert r.status_code == 200
    assert "FreshTwo" in r.text


def test_tasks_no_group_cards_while_reconciling(client, cfg):
    """No group cards render during reconcile (the panel replaces them) — e.g.
    the Needs Linking card's actions are gone."""
    _needs_sync_album(cfg, "Linkme", "rel-q")
    client.app.state.reconcile_runner._status.state = "running"
    r = client.get("/tasks")
    assert r.status_code == 200
    assert "Sorting your library" in r.text  # the panel
    assert "Mark purchased elsewhere" not in r.text  # ...not the needs-sync card


def test_tasks_needs_sync_card_shown_when_idle(client, cfg):
    """Sanity counterpart: idle → the Needs Linking card renders normally."""
    _needs_sync_album(cfg, "Linkme2", "rel-r")
    r = client.get("/tasks")
    assert r.status_code == 200
    assert "Mark purchased elsewhere" in r.text


def test_tasks_in_page_attention_line_counts_inbox(client, cfg):
    """The in-page 'N need attention' line reflects the snapshot when idle.
    (The tab badges themselves come from /status `counts` — tested separately.)"""
    _make_album(cfg, "InboxA")
    _make_album(cfg, "InboxB")
    r = client.get("/tasks")
    assert "need attention" in r.text
    assert "2" in r.text

    runner = client.app.state.reconcile_runner
    runner._status.state = "running"
    runner._status.inbox = 7  # base + tallies so far
    r = client.get("/tasks")
    assert "7" in r.text  # running → reconcile.inbox
    assert "InboxA" not in r.text  # ...and no cards


def _needs_sync_album(cfg, name: str, mbid: str) -> Path:
    """A tagged, on-disk album with a Bandcamp store_url but no item_id →
    scans as NEEDS_SYNC (the post-sync audit's input set)."""
    d = _make_album(cfg, name, mbid=mbid)
    sc.write(
        d,
        Sidecar(
            store_url=f"https://label.bandcamp.com/album/{name.lower()}",
            bandcamp=BandcampInfo(item_id=None),
            mb_release_id=mbid,
            tagged_at=datetime.now(UTC),
        ),
    )
    return d


def test_sync_defers_corrected_album_through_post_sync_matching(client, cfg, monkeypatch):
    """A full collection cannot settle a link overtaken by an edit (#1233)."""
    from harmonist.web import main

    corrected = _needs_sync_album(cfg, "Corrected", "kept")
    other = _needs_sync_album(cfg, "Unmatched", "other")
    original = sc.read(corrected)
    result = mock.Mock(collection_checkpoint_token=None, deferred_albums={corrected})
    result.unmatched_purchases.return_value = [(1, "https://label.bandcamp.com/album/one", "One")]
    monkeypatch.setattr(main, "_run_bandcamp_sync", mock.AsyncMock(return_value=result))
    relink, mistags = mock.AsyncMock(), mock.AsyncMock()
    monkeypatch.setattr(main, "_link_unmatched_by_release_urls", relink)
    monkeypatch.setattr(main, "_detect_mistags_after_sync", mistags)
    client.portal.call(client.app.state.sync_runner._runner_fn)
    for check in (relink, mistags):
        assert [a.path for a in check.await_args.kwargs["albums"]] == [other]
    assert sc.read(corrected) == original
    assert sc.read(other).mb_release_id is None


def test_report_unmatched_partial_sync_warns_but_does_not_demote(cfg):
    """On a PARTIAL sync (checkpoint-limited) we only warn — the purchase may be
    below the checkpoint. The album stays NEEDS_SYNC; nothing is demoted."""
    from harmonist import activity, scanner
    from harmonist.models import AlbumState
    from test.async_background import _report_unmatched_after_sync

    cfg.paths.music_dir.mkdir(parents=True, exist_ok=True)
    d1 = _needs_sync_album(cfg, "Stranded", "rel-Stranded")
    _needs_sync_album(cfg, "Adrift", "rel-Adrift")
    activity.clear()
    _report_unmatched_after_sync(cfg, full_sync=False)
    warnings = [e for e in activity.recent(10) if e.level == "warning"]
    assert len(warnings) == 2
    assert all("Not linked to a Bandcamp purchase" in w.message for w in warnings)
    assert all("Try a different URL" in w.message for w in warnings)
    msgs = " ".join(w.message for w in warnings)
    assert "https://label.bandcamp.com/album/stranded" in msgs
    # Still NEEDS_SYNC — not demoted.
    album = next(a for a in scanner.scan(cfg.paths.music_dir) if a.path == d1)
    assert album.state == AlbumState.NEEDS_SYNC


def test_report_unmatched_full_sync_surrenders_to_needs_mbid(cfg):
    """On a FULL sync, an album with no matching purchase is dropped back to
    NEEDS_MBID with its current release kept as a read-only suggestion."""
    from harmonist import activity, scanner
    from harmonist.models import AlbumState
    from test.async_background import _report_unmatched_after_sync

    cfg.paths.music_dir.mkdir(parents=True, exist_ok=True)
    d = _needs_sync_album(cfg, "Orphan", "rel-orphan")
    activity.clear()
    _report_unmatched_after_sync(cfg, full_sync=True)
    loaded = sc.read(d)
    assert loaded.mb_release_id is None  # demoted out of NEEDS_SYNC
    cand = loaded.mb_match_candidate
    assert cand is not None
    assert cand.mb_release_id == "rel-orphan"  # current release kept as suggestion
    assert cand.unmatched_purchase is True
    album = next(a for a in scanner.scan(cfg.paths.music_dir) if a.path == d)
    assert album.state == AlbumState.NEEDS_MBID
    msgs = [e.message for e in activity.recent(10)]
    assert any(
        "No Bandcamp purchase matched" in m and "Needs MBID" in m and "duplicate" in m for m in msgs
    )


def test_surrender_leaves_on_disk_file_tags_intact(cfg):
    """Surrender only rewrites the sidecar — it must NOT untag the audio files.
    This is what makes it non-destructive: the release is still written on disk
    and is offered as a one-click re-confirm suggestion. (Pins the deferred
    user-assigned-MBID behavior: a manually-assigned tag is re-inboxed, never
    erased — see docs/design/model.md.)"""
    from harmonist import formats
    from test.async_background import _report_unmatched_after_sync

    cfg.paths.music_dir.mkdir(parents=True, exist_ok=True)
    d = _needs_sync_album(cfg, "Orphan", "rel-orphan")
    track = d / "01 Track.m4a"
    assert formats.read_album_id(track) == "rel-orphan"  # tagged before surrender

    _report_unmatched_after_sync(cfg, full_sync=True)

    # Sidecar demoted, but the file's MB Album Id atom is untouched.
    assert sc.read(d).mb_release_id is None
    assert formats.read_album_id(track) == "rel-orphan"


def test_surrender_flags_possible_duplicate_of_linked_album(cfg):
    """When a surrendered album is tagged as the SAME release as one already
    linked to a purchase, log a non-committal 'possible duplicate / split'
    warning (we don't auto-resolve — a release can legitimately span dirs)."""
    from harmonist import activity
    from test.async_background import _report_unmatched_after_sync

    cfg.paths.music_dir.mkdir(parents=True, exist_ok=True)
    # The linked copy (has an item_id) — COMPLETE.
    linked = _make_album(cfg, "LinkedCopy", mbid="rel-dup")
    sc.write(
        linked,
        Sidecar(
            store_url="https://x.bandcamp.com/album/dup",
            bandcamp=BandcampInfo(item_id=999),
            mb_release_id="rel-dup",
            tagged_at=datetime.now(UTC),
        ),
    )
    # The unlinked twin tagged as the same release → NEEDS_SYNC → surrenders.
    _needs_sync_album(cfg, "DupCopy", "rel-dup")
    activity.clear()
    _report_unmatched_after_sync(cfg, full_sync=True)
    msgs = [e.message for e in activity.recent(10)]
    assert any("possibly a duplicate copy" in m or "duplicate copy" in m for m in msgs)


def test_report_unmatched_after_sync_quiet_when_all_linked(cfg):
    """A linked album (item_id set) is COMPLETE, not NEEDS_SYNC — no warning."""
    from harmonist import activity
    from test.async_background import _report_unmatched_after_sync

    cfg.paths.music_dir.mkdir(parents=True, exist_ok=True)
    d = _make_album(cfg, "Linked", mbid="rel-y")
    sc.write(
        d,
        Sidecar(
            store_url="https://label.bandcamp.com/album/linked",
            bandcamp=BandcampInfo(item_id=123),
            mb_release_id="rel-y",
            tagged_at=datetime.now(UTC),
        ),
    )
    activity.clear()
    _report_unmatched_after_sync(cfg, full_sync=True)
    assert [e for e in activity.recent(10) if e.level == "warning"] == []


def test_force_full_sync_clears_checkpoint_when_pending_links(cfg, client):
    """A NEEDS_SYNC album means a purchase still needs linking — clear the
    checkpoint so the next sync re-pages the whole collection."""
    from harmonist.web.main import _BANDCAMPSYNC_STATE_FILE, _force_full_sync_if_pending_links

    cfg.paths.music_dir.mkdir(parents=True, exist_ok=True)
    _needs_sync_album(cfg, "Pending", "rel-pending")
    state = cfg.paths.music_dir / _BANDCAMPSYNC_STATE_FILE
    state.write_text("{}")
    pending = _force_full_sync_if_pending_links(cfg, client.app.state.scan_runner)
    assert not state.exists()  # cleared → next sync is full
    assert pending == 1  # the gate signal: >0 → run the sync link-only


def test_configure_logging_quiets_noisy_bandcampsync_loggers(cfg):
    """bandcampsync floods every sync with per-item lines on its own loggers —
    'ignores' (WARNING, normal already-downloaded) and 'sync' (INFO, progress).
    At INFO we raise their thresholds; genuine third-party errors still surface."""
    import logging

    from harmonist.web.main import _configure_logging

    for name in ("ignores", "sync"):
        logging.getLogger(name).setLevel(logging.NOTSET)
    _configure_logging(cfg)  # default log_level == "info"
    assert logging.getLogger("ignores").level == logging.ERROR
    assert logging.getLogger("sync").level == logging.WARNING


def test_configure_logging_leaves_thirdparty_verbose_at_debug(cfg):
    """At DEBUG we leave the third-party loggers verbose for deep debugging."""
    import logging

    from harmonist.web.main import _configure_logging

    logging.getLogger("ignores").setLevel(logging.NOTSET)
    cfg.log_level = "debug"
    _configure_logging(cfg)
    assert logging.getLogger("ignores").level != logging.ERROR


def test_force_full_sync_keeps_checkpoint_when_nothing_pending(cfg, client):
    """No NEEDS_SYNC albums → the checkpoint is left intact (fast incremental)."""
    from harmonist.web.main import _BANDCAMPSYNC_STATE_FILE, _force_full_sync_if_pending_links

    cfg.paths.music_dir.mkdir(parents=True, exist_ok=True)  # empty library
    state = cfg.paths.music_dir / _BANDCAMPSYNC_STATE_FILE
    state.write_text("{}")
    pending = _force_full_sync_if_pending_links(cfg, client.app.state.scan_runner)
    assert state.exists()  # untouched
    assert pending == 0  # nothing pending → downloads enabled (not link-only)


# ---------- mis-tag detection via release-group join ----------


def _release_with_rg(
    mbid: str,
    rg: str,
    n_tracks: int = 1,
    *,
    artist: str = "",
    title: str = "Album",
    disambiguation: str = "",
) -> dict:
    tracks = [
        {
            "id": f"rt-{i}",
            "position": str(i),
            "title": f"T{i}",
            "recording": {"id": f"rec-{i}", "title": f"T{i}", "length": "1000"},
        }
        for i in range(1, n_tracks + 1)
    ]
    rel: dict = {
        "id": mbid,
        "title": title,
        "release-group": {"id": rg, "title": "RG"},
        "medium-list": [{"position": "1", "track-list": tracks}],
    }
    if artist:
        rel["artist-credit-phrase"] = artist
    if disambiguation:
        rel["disambiguation"] = disambiguation
    return rel


class _FakeSyncer:
    def __init__(self, unmatched):
        self._unmatched = unmatched

    def unmatched_purchases(self):
        return self._unmatched


def test_detect_mistag_by_release_group_demotes_with_suggestion(cfg):
    """An unmatched-after-sync album whose release group contains a *different*
    edition the user OWNS (a purchase that linked to no album) → mis-tag: demote
    to NEEDS_MBID with that owned edition suggested, naming the purchase.

    Critically: the 270-style noise (purchases NOT in the album's release group)
    costs nothing — detection is driven by the album + one release-group browse."""
    from harmonist import activity, scanner
    from harmonist.models import AlbumState
    from test.async_background import _detect_mistags_after_sync

    cfg.paths.music_dir.mkdir(parents=True, exist_ok=True)
    d = _needs_sync_album(cfg, "Mistag", "rel-wrong")
    # One relevant purchase (the owned 24-bit edition) buried in lots of noise.
    owned = [(i, f"https://noise.bandcamp.com/album/n{i}", f"Noise / {i}") for i in range(250)]
    owned.append(
        (9999, "https://ultimae.bandcamp.com/album/live-in-corfu-24bit", "Cell / Live in Corfu")
    )
    syncer = _FakeSyncer(owned)

    # rel-wrong's release group rg-1 contains the tagged edition and the owned one.
    def browse_rg(rg):
        assert rg == "rg-1"
        return [
            ("rel-wrong", ["https://ultimae.bandcamp.com/album/live-in-corfu"]),
            ("rel-correct", ["https://ultimae.bandcamp.com/album/live-in-corfu-24bit"]),
        ]

    # Distinct MB releases for the tagged (standard) vs owned (24-bit) editions
    # so we can assert both names AND the disambiguation are captured.
    def fetch_release(m):
        disambig = "24-bit" if m == "rel-correct" else ""
        return _release_with_rg(
            m, "rg-1", artist="Cell", title="Live in Corfu", disambiguation=disambig
        )

    # The sync already recorded these as potential downloads (replace_all runs
    # during the sync, before detection): the owned edition + unrelated noise.
    from harmonist import pending_downloads as pd

    pd.replace_all(
        [
            _pp(9999, url="https://ultimae.bandcamp.com/album/live-in-corfu-24bit"),
            _pp(9998, url="https://noise.bandcamp.com/album/n1"),
        ]
    )

    activity.clear()
    _detect_mistags_after_sync(
        cfg,
        syncer,
        browse_rg=browse_rg,
        fetch_release=fetch_release,
    )
    # The mis-tag claims its purchase out of the potential-downloads list (it's
    # now represented by the mis-tag card); unrelated pending is untouched.
    assert pd.get(9999) is None
    assert pd.get(9998) is not None
    loaded = sc.read(d)
    assert loaded.mb_release_id is None  # wrong tag cleared
    cand = loaded.mb_match_candidate
    assert cand.mb_release_id == "rel-correct"  # the suggestion
    # Mis-tag provenance is structured, NOT crammed into the matcher's notes —
    # both releases named, with disambiguation kept separate from the title.
    assert cand.mistag_tagged_mbid == "rel-wrong"
    assert cand.mistag_tagged_label == "Cell / Live in Corfu"
    assert not cand.mistag_tagged_disambig  # standard edition has none
    assert cand.mistag_owned_label == "Cell / Live in Corfu"
    assert cand.mistag_owned_disambig == "24-bit"
    assert cand.mistag_owned_url == "https://ultimae.bandcamp.com/album/live-in-corfu-24bit"
    assert cand.mistag_release_group_mbid == "rg-1"
    assert not any("release group" in n for n in cand.notes)
    album = next(a for a in scanner.scan(cfg.paths.music_dir) if a.path == d)
    assert album.state == AlbumState.NEEDS_MBID
    msgs = [e.message for e in activity.recent(10)]
    assert any("Possible mis-tag" in m and "Cell / Live in Corfu" in m for m in msgs)
    # #97: the warning names and links its album. The id is read back AFTER the
    # demote rewrote the sidecar (which clears the MBID), so it still resolves.
    entry = next(e for e in activity.recent(10) if "Possible mis-tag" in e.message)
    assert entry.album_id == _id_for(cfg, d)
    # Named from the album ON DISK, not the MusicBrainz release — the feed should
    # call it what the user's library calls it.
    assert entry.album_label == album.title


def test_detect_mistag_no_action_when_no_owned_sibling(cfg):
    """No edition in the album's release group is owned → not a mis-tag."""
    from test.async_background import _detect_mistags_after_sync

    cfg.paths.music_dir.mkdir(parents=True, exist_ok=True)
    d = _needs_sync_album(cfg, "Solo", "rel-a")
    syncer = _FakeSyncer([(1, "https://x.bandcamp.com/album/unrelated", "X / Other")])
    _detect_mistags_after_sync(
        cfg,
        syncer,
        # The group's only other edition isn't among the owned purchases.
        browse_rg=lambda rg: [("rel-b", ["https://x.bandcamp.com/album/different"])],
        fetch_release=lambda m: _release_with_rg(m, "rg-a"),
    )
    assert sc.read(d).mb_release_id == "rel-a"  # untouched


def test_detect_mistag_skips_when_multiple_owned_editions(cfg):
    """You own two editions in the album's release group → ambiguous → skip."""
    from test.async_background import _detect_mistags_after_sync

    cfg.paths.music_dir.mkdir(parents=True, exist_ok=True)
    d = _needs_sync_album(cfg, "Amb", "rel-wrong")
    syncer = _FakeSyncer(
        [
            (1, "https://x.bandcamp.com/album/a", "X / A"),
            (2, "https://x.bandcamp.com/album/b", "X / B"),
        ]
    )
    _detect_mistags_after_sync(
        cfg,
        syncer,
        browse_rg=lambda rg: [
            ("rel-a", ["https://x.bandcamp.com/album/a"]),
            ("rel-b", ["https://x.bandcamp.com/album/b"]),  # both owned → ambiguous
        ],
        fetch_release=lambda m: _release_with_rg(m, "rg-1"),
    )
    assert sc.read(d).mb_release_id == "rel-wrong"  # ambiguous → untouched


def test_detect_mistag_bails_over_album_cap(cfg, monkeypatch):
    """If the unmatched-album set exceeds the cap, bail with an Activity warning
    (the cap is on Set A now, not on the owned-purchase count)."""
    from harmonist import activity
    from harmonist.web import main as main_mod

    monkeypatch.setattr(main_mod, "_MISTAG_DETECTION_MAX_ALBUMS", 1)
    cfg.paths.music_dir.mkdir(parents=True, exist_ok=True)
    _needs_sync_album(cfg, "A1", "rel-1")
    _needs_sync_album(cfg, "A2", "rel-2")  # 2 albums > cap of 1
    syncer = _FakeSyncer([(1, "https://x.bandcamp.com/album/owned", "X / Owned")])
    called: list[str] = []

    def browse_rg(rg: str) -> list[tuple[str, list[str]]]:
        called.append(rg)
        return []

    activity.clear()
    from test.async_background import _detect_mistags_after_sync

    _detect_mistags_after_sync(
        cfg,
        syncer,
        browse_rg=browse_rg,
        fetch_release=lambda m: _release_with_rg(m, "rg"),
    )
    assert called == []  # bailed before any browse
    assert any(
        "Mis-tag detection skipped" in e.message and e.level == "warning"
        for e in activity.recent(10)
    )


def test_link_unmatched_by_release_urls_links_via_alternate_slug(cfg):
    """A release with two Bandcamp URLs (…/idleness and …/idleness-2): the album
    is tagged with one slug but the purchase used the other → the plain slug
    match misses it. Linking via the release's *full* URL set fills item_id."""
    from test.async_background import _link_unmatched_by_release_urls

    cfg.paths.music_dir.mkdir(parents=True, exist_ok=True)
    d = _needs_sync_album(cfg, "Idleness", "rel-x")  # store_url slug 'idleness'
    syncer = _FakeSyncer([(555, "https://yann.bandcamp.com/album/idleness-2", "Yann / Idleness")])
    _link_unmatched_by_release_urls(
        cfg,
        syncer,
        fetch_urls=lambda m: [
            "https://yann.bandcamp.com/album/idleness",
            "https://yann.bandcamp.com/album/idleness-2",  # the purchase's slug
        ],
    )
    linked = sc.read(d)
    assert linked.bandcamp.item_id == 555  # Needs Linking → Library
    assert linked.mb_release_id == "rel-x"  # tag preserved
    assert linked.store_url == "https://yann.bandcamp.com/album/idleness-2"  # purchase URL adopted


def test_link_unmatched_by_release_urls_no_match_leaves_album(cfg):
    """No owned purchase among the release's URLs → album untouched (it goes on
    to mis-tag detection / surrender)."""
    from test.async_background import _link_unmatched_by_release_urls

    cfg.paths.music_dir.mkdir(parents=True, exist_ok=True)
    d = _needs_sync_album(cfg, "Solo", "rel-y")
    syncer = _FakeSyncer([(7, "https://x.bandcamp.com/album/unrelated", "X / Other")])
    _link_unmatched_by_release_urls(
        cfg,
        syncer,
        fetch_urls=lambda m: [
            "https://x.bandcamp.com/album/solo",
            "https://x.bandcamp.com/album/solo-2",
        ],
    )
    r = sc.read(d)  # still Needs Linking: no item_id, store_url not adopted
    assert r.bandcamp is None or r.bandcamp.item_id is None
    assert r.store_url == "https://label.bandcamp.com/album/solo"


def test_reject_clears_candidate(client, cfg):
    d = _make_album(cfg, "RC")
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/y",
            bandcamp=BandcampInfo(item_id=1),
            mb_match_candidate=MatchCandidate(
                mb_release_id="rel-zzz",
                confidence="approximate",
                file_count=1,
                track_count=1,
            ),
        ),
    )
    aid = _id_for(cfg, d)
    r = client.post(f"/reject/{aid}")
    assert r.status_code == 200
    loaded = sc.read(d)
    assert loaded.mb_match_candidate is None


def test_unconfirmed_url_update(client, cfg):
    d = _make_album(cfg, "UB")
    audio = MP4(d / "01 Track.m4a")
    audio[ATOM_MB_ALBUM_ID] = [b"rel-aaa"]
    audio.save()
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/old",
            bandcamp=BandcampInfo(item_id=None),
            mb_release_id="rel-aaa",
            tagged_at=datetime.now(UTC),
        ),
    )
    aid = _id_for(cfg, d)
    r = client.post(f"/unconfirmed/{aid}/url", data={"url": "https://x.bandcamp.com/album/new"})
    assert r.status_code == 200
    loaded = sc.read(d)
    assert loaded.store_url == "https://x.bandcamp.com/album/new"
    assert loaded.bandcamp is None or loaded.bandcamp.item_id is None


def test_unconfirmed_mark_manual(client, cfg):
    d = _make_album(cfg, "UB2")
    audio = MP4(d / "01 Track.m4a")
    audio[ATOM_MB_ALBUM_ID] = [b"rel-aaa"]
    audio.save()
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/y",
            bandcamp=BandcampInfo(item_id=None),
            mb_release_id="rel-aaa",
            tagged_at=datetime.now(UTC),
        ),
    )
    aid = _id_for(cfg, d)
    r = client.post(f"/unconfirmed/{aid}/manual")
    assert r.status_code == 200
    loaded = sc.read(d)
    assert loaded.store_url is None
    assert loaded.bandcamp is None
    assert loaded.mb_release_id == "rel-aaa"  # preserved


def test_404_for_missing_album(client):
    r = client.post("/manual/nonexistent/candidates")
    assert r.status_code == 404


# ---------- manual ingest flow ----------


def _searched(*rows: dict[str, object]) -> tuple[list[dict[str, object]], int]:
    """A complete `mb_search.search_releases` answer: every match returned."""
    return list(rows), len(rows)


def test_manual_search_returns_results(client, cfg, monkeypatch):
    from bs4 import BeautifulSoup

    d = _make_album(cfg, "Search Album")
    audio = MP4(d / "01 Track.m4a")
    audio["aART"] = ["Local Artist"]
    audio.save()
    aid = _id_for(cfg, d)
    monkeypatch.setattr(
        "harmonist.mb_search.search_releases",
        lambda artist, title, limit=10: _searched(
            {
                "id": "rel-1",
                "title": "Result A",
                "artist": "X",
                "date": "2020",
                "country": "GB",
                "status": "Official",
                "track_count": 10,
                "label": "Label",
                "catalog_number": "CAT1",
            },
            {
                "id": "rel-2",
                "title": "Result B",
                "artist": "Local Artist",
                "date": "2021",
                "country": "US",
                "status": "Official",
                "track_count": 12,
                "label": None,
                "catalog_number": None,
            },
        ),
    )
    r = client.post(f"/manual/{aid}/search", data={"artist": "X", "title": "Y"})
    assert r.status_code == 200
    assert "Result A" in r.text
    assert "Result B" in r.text
    assert "rel-1" in r.text
    assert f'hx-get="/review/{aid}?release=rel-1&amp;' in r.text  # each row's Review
    # Each row links out to the release on MusicBrainz for closer inspection.
    assert "musicbrainz.org/release/rel-1" in r.text
    assert "musicbrainz.org/release/rel-2" in r.text
    # The first credit differs from the local artist, the second agrees.
    rows = BeautifulSoup(r.text, "html.parser").select(".release-candidate")
    assert rows[0].select_one('.text-warning[title="Differs from your tag: Local Artist"]')
    assert rows[1].select_one(".text-muted").get_text(strip=True) == "— Local Artist"
    # The local album has 1 file; both results (10/12 tracks) mismatch and are
    # struck through with an explanatory tooltip.
    assert "line-through" in r.text
    assert "your album has 1 file" in r.text


def test_manual_search_no_strikethrough_on_track_count_match(client, cfg, monkeypatch):
    """A candidate whose track count matches the local file count isn't flagged."""
    d = _make_album(cfg, "MatchCount")  # 1 file
    aid = _id_for(cfg, d)
    monkeypatch.setattr(
        "harmonist.mb_search.search_releases",
        lambda artist, title, limit=10: _searched(
            {"id": "rel-9", "title": "Exactly One", "artist": "X", "track_count": 1}
        ),
    )
    r = client.post(f"/manual/{aid}/search", data={"artist": "X", "title": "Y"})
    assert "rel-9" in r.text
    assert "line-through" not in r.text


def test_manual_search_caps_results_at_fifteen(client, cfg, monkeypatch):
    """The route requests at most 15 from MB — beyond that, MB's own search."""
    seen = {}

    def fake_search(artist, title, limit=10):
        seen["limit"] = limit
        return [], 0

    monkeypatch.setattr("harmonist.mb_search.search_releases", fake_search)
    d = _make_album(cfg, "CapSearch")
    aid = _id_for(cfg, d)
    client.post(f"/manual/{aid}/search", data={"artist": "X", "title": "Y"})
    assert seen["limit"] == 15


def _search_rows(n: int) -> list[dict[str, object]]:
    return [{"id": f"rel-{i}", "title": f"T{i}", "artist": "X", "track_count": 1} for i in range(n)]


def test_truncated_manual_search_ends_with_the_search_on_musicbrainz(client, cfg, monkeypatch):
    """When MB found more than it returned, the list says so and its last entry
    opens the same query on musicbrainz.org (#878)."""
    from urllib.parse import parse_qs, urlsplit

    from bs4 import BeautifulSoup

    monkeypatch.setattr(
        "harmonist.mb_search.search_releases",
        lambda artist, title, limit=10: (_search_rows(15), 42),
    )
    d = _make_album(cfg, "Truncated")
    aid = _id_for(cfg, d)
    r = client.post(
        f"/manual/{aid}/search", data={"artist": "Various Artists", "title": 'WARP 10+3 "Remixes"'}
    )
    soup = BeautifulSoup(r.text, "html.parser")
    region = soup.select_one('[role="region"]')
    assert region is not None
    link = region.select_one('a[href^="https://musicbrainz.org/search"]')
    assert link is not None
    assert "15 of 42" in region.get_text(" ", strip=True)
    query = parse_qs(urlsplit(str(link["href"])).query)
    assert query["type"] == ["release"]
    assert query["method"] == ["advanced"]
    assert query["query"] == [mb_search.release_query("Various Artists", 'WARP 10+3 "Remixes"')]


def test_complete_manual_search_has_no_musicbrainz_search_link(client, cfg, monkeypatch):
    monkeypatch.setattr(
        "harmonist.mb_search.search_releases",
        lambda artist, title, limit=10: _searched(*_search_rows(3)),
    )
    d = _make_album(cfg, "Complete")
    aid = _id_for(cfg, d)
    r = client.post(f"/manual/{aid}/search", data={"artist": "X", "title": "Y"})
    assert "rel-2" in r.text
    assert "musicbrainz.org/search" not in r.text


def test_manual_search_empty_results(client, cfg, monkeypatch):
    d = _make_album(cfg, "NoResults")
    aid = _id_for(cfg, d)
    monkeypatch.setattr(
        "harmonist.mb_search.search_releases",
        lambda artist, title, limit=10: _searched(),
    )
    r = client.post(f"/manual/{aid}/search", data={"artist": "X", "title": "Y"})
    assert r.status_code == 200
    assert "No matches" in r.text


def test_manual_search_handles_mb_error(client, cfg, monkeypatch):
    d = _make_album(cfg, "Errsearch")
    aid = _id_for(cfg, d)
    from harmonist.mb_search import MBSearchError

    def explode(artist, title, limit=10):
        raise MBSearchError("MB down")

    monkeypatch.setattr("harmonist.mb_search.search_releases", explode)
    r = client.post(f"/manual/{aid}/search", data={"artist": "X", "title": "Y"})
    assert r.status_code == 200
    assert "MB search failed" in r.text


def _needs_mbid_with_store_url(cfg, name: str, store_url: str):
    """A NEEDS_MBID album (store URL on file, no MBID yet) for picker tests."""
    d = _make_album(cfg, name)
    sc.write(
        d,
        Sidecar(store_url=store_url),
    )
    return d


def test_inbox_card_overlay_says_tagging_in_every_section(client, cfg):
    """#1260: the Inbox's section loop names each section's cards `label` for
    its pager, and the card's overlay took that as its own word, so a card the
    sync was writing read "albums that need an MBID" instead of "Tagging…"."""
    from bs4 import BeautifulSoup

    new = _id_for(cfg, _make_album(cfg, "Fresh"))
    needs_mbid = _id_for(
        cfg, _needs_mbid_with_store_url(cfg, "Linked", "https://x.bandcamp.com/album/y")
    )
    page = BeautifulSoup(client.get("/tasks").text, "html.parser")

    for aid in (new, needs_mbid):
        overlay = page.select_one(f"#tagging-{aid}")
        assert overlay is not None, aid
        assert " ".join(overlay.get_text().split()) == "Tagging…"


def test_needs_mbid_store_url_offers_both_search_modes(client, cfg):
    """A Needs-MBID card with a store URL renders ONE find-a-release area with
    a radio to pick the search method (store URL vs name) — both controls
    present, mutually exclusive via the .find-mode :has() rule."""
    d = _needs_mbid_with_store_url(cfg, "Modes", "https://x.bandcamp.com/album/y")
    aid = _id_for(cfg, d)
    r = client.get("/tasks")
    assert "Find release" in r.text
    # Both radio options + their controls render (one results box for both).
    assert 'value="url"' in r.text
    assert 'value="name"' in r.text
    assert f"/manual/{aid}/candidates" in r.text  # store-URL mode action
    assert f"/manual/{aid}/search" in r.text  # name-mode form
    assert r.text.count('id="mbid-results-') == 1  # single shared results box


def test_manual_search_results_carry_heading(client, cfg, monkeypatch):
    """Name-search results are headed so it's clear which search ran."""
    d = _make_album(cfg, "Headed")
    aid = _id_for(cfg, d)
    monkeypatch.setattr(
        "harmonist.mb_search.search_releases",
        lambda artist, title, limit=10: _searched(
            {"id": "rel-h", "title": "H", "artist": "X", "track_count": 1}
        ),
    )
    r = client.post(f"/manual/{aid}/search", data={"artist": "X", "title": "Y"})
    assert "MusicBrainz search results" in r.text


@pytest.mark.parametrize("on_album_page", [False, True])
@pytest.mark.parametrize("exact", [False, True])
def test_name_search_use_reviews_before_writing_and_confirms_without_refetching(
    client, cfg, monkeypatch, on_album_page, exact
):
    """Review the rendered choice, not a hand-built request (#848, #933)."""
    from bs4 import BeautifulSoup

    from harmonist import activity, formats, mb_cache

    folder = _make_album(cfg, "Search review")
    audio = folder / "01 Track.m4a"
    before = audio.read_bytes()
    aid = _id_for(cfg, folder)
    mbid = "abc12345-1234-1234-1234-1234567890ab"
    release = _release_for_match(mbid, n_tracks=1, length_ms=1000 if exact else 99999)
    fetches = []

    def fetch_release(release_id):
        fetches.append(release_id)
        return release

    def unexpected_fetch(*args, **kwargs):
        raise AssertionError("reviewed confirmation must not fetch metadata or artwork")

    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", fetch_release)
    monkeypatch.setattr("harmonist.mb_lookup.fetch_release_urls", lambda mbid: [])
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        "harmonist.mb_search.search_releases",
        lambda *args, **kwargs: _searched(mb_lookup.release_summary(release)),
    )
    search = client.post(
        f"/manual/{aid}/search",
        data={"artist": "Artist", "title": "Title", "on_album_page": on_album_page},
    )
    assert search.status_code == 200
    choice = BeautifulSoup(search.text, "html.parser").select_one("button[hx-get^='/review/']")
    assert choice is not None
    dialog = client.get(choice["hx-get"])
    assert dialog.status_code == 200
    loader = BeautifulSoup(dialog.text, "html.parser").select_one("[hx-trigger='load']")
    assert loader is not None
    review = client.get(loader["hx-get"])
    assert review.status_code == 200
    # However well it fits, a choice is reviewed and nothing is written
    # until it is confirmed (#848, #933).
    assert audio.read_bytes() == before
    assert sc.read(folder) is None
    assert fetches == [mbid]
    soup = BeautifulSoup(review.text, "html.parser")
    confirm = soup.select_one(f'button[hx-post^="/confirm/{aid}/accept?"]')
    assert confirm is not None
    assert confirm.get_text(strip=True) == "Confirm suggestion"
    form = confirm.find_parent("form")
    payload = {
        field["name"]: field.get("value", "") for field in form.select('input[type="hidden"]')
    }
    assert payload["release_fingerprint"]
    assert payload["include_artwork"] == "false"
    assert audio.read_bytes() == before
    assert fetches == [mbid]

    # An expired TTL must not turn final confirmation into a new lookup.
    monkeypatch.setattr(mb_cache, "_ttl", timedelta(seconds=-1))
    monkeypatch.setattr("harmonist.mb_lookup.fetch_release_urls", unexpected_fetch)
    monkeypatch.setattr("harmonist.cover_art.front_image", unexpected_fetch)
    applied = client.post(confirm["hx-post"], data=payload)
    assert applied.status_code == 200
    finish_writes(client.app)
    assert formats.read_album_id(audio) == mbid
    assert sc.read(folder).mb_match_candidate is None
    assert fetches == [mbid]
    after = audio.read_bytes()
    replay = client.post(confirm["hx-post"], data=payload)
    finish_writes(client.app)
    assert replay.status_code == 200
    assert "Files changed since the review" in replay.text
    assert audio.read_bytes() == after
    assert fetches == [mbid]
    matched = [event for event in activity.recent() if event.message.startswith("Matched")]
    assert len(matched) == 1
    # How it was found travelled with the review, not a stored suggestion (#639).
    assert "chosen from a name search" in matched[0].message


def test_manual_candidates_lists_store_url_releases(client, cfg, monkeypatch):
    """The Choose-release picker lists the MB releases linked to the store URL,
    with disambiguation + media, each with a Use button and MB link."""
    cross = "\N{MULTIPLICATION SIGN}"
    d = _needs_mbid_with_store_url(cfg, "PickMe", "https://x.bandcamp.com/album/y")
    aid = _id_for(cfg, d)
    monkeypatch.setattr(
        "harmonist.mb_lookup.candidate_summaries_for_url",
        lambda url: (
            [
                {
                    "id": "rel-std",
                    "title": "Life²",
                    "disambiguation": "",
                    "artist": "Asura",
                    "track_count": 11,
                    "media": "CD",
                    "date": "2010",
                    "country": "FR",
                    "status": "Official",
                    "label": "Ultimae",
                    "catalog_number": "ULT-1",
                },
                {
                    "id": "rel-24",
                    "title": "Life²",
                    "disambiguation": "24-bit",
                    "artist": "Asura",
                    "track_count": 11,
                    "media": f"2{cross}CD",
                    "date": "2010",
                    "country": "FR",
                    "status": "Official",
                    "label": "Ultimae",
                    "catalog_number": "ULT-2",
                },
            ],
            2,
        ),
    )
    r = client.post(f"/manual/{aid}/candidates")
    assert r.status_code == 200
    assert "musicbrainz.org/release/rel-std" in r.text
    assert "musicbrainz.org/release/rel-24" in r.text
    assert "(24-bit)" in r.text  # disambiguation rendered distinctly
    assert f"2{cross}CD" in r.text  # media summary
    assert r.text.count(f'hx-get="/review/{aid}?release=') == 2  # a Review per release


def test_store_url_search_escapes_mb_error_text_in_the_flash(client, cfg, monkeypatch):
    """#142: an MBError message reaches the flash fragment as text, not markup.

    The message wraps upstream musicbrainzngs output, so it originates off-box.
    The diagnostic still has to be readable — this pins escaped, not dropped.
    """
    d = _needs_mbid_with_store_url(cfg, "Hostile", "https://x.bandcamp.com/album/y")
    aid = _id_for(cfg, d)

    def boom(url):
        raise mb_lookup.MBError('MB request failed: <script>alert(1)</script> & "quoted"')

    monkeypatch.setattr("harmonist.mb_lookup.candidate_summaries_for_url", boom)

    r = client.post(f"/manual/{aid}/candidates", data={"suggest": "true"})
    assert r.status_code == 200
    assert "<script>" not in r.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in r.text
    assert "&amp;" in r.text and "&quot;quoted&quot;" in r.text
    assert "MB lookup failed" in r.text  # the diagnostic survives, escaped


def test_store_url_search_with_several_matches_lists_them_without_suggesting(
    client, cfg, monkeypatch
):
    """When a store URL maps to several MB releases, the search doesn't guess —
    it retargets the picker into the card's results box and leaves the album
    without a suggestion for the user to choose."""
    d = _needs_mbid_with_store_url(cfg, "Ambiguous", "https://x.bandcamp.com/album/y")
    aid = _id_for(cfg, d)
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release",
        lambda mbid: pytest.fail("listing several releases must not fetch one to suggest"),
    )
    monkeypatch.setattr(
        "harmonist.mb_lookup.candidate_summaries_for_url",
        lambda url: (
            [
                {
                    "id": "rel-a",
                    "title": "A",
                    "disambiguation": "",
                    "artist": "X",
                    "track_count": 9,
                    "media": "CD",
                    "date": None,
                    "country": None,
                    "status": None,
                    "label": None,
                    "catalog_number": None,
                },
                {
                    "id": "rel-b",
                    "title": "B",
                    "disambiguation": "",
                    "artist": "X",
                    "track_count": 10,
                    "media": "Digital Media",
                    "date": None,
                    "country": None,
                    "status": None,
                    "label": None,
                    "catalog_number": None,
                },
            ],
            2,
        ),
    )
    r = client.post(f"/manual/{aid}/candidates", data={"suggest": "true"})
    assert r.status_code == 200
    assert r.text.count("Store URL matches") == 2
    # HX-Retarget is also what stops the album page reloading over the list.
    assert r.headers.get("HX-Retarget") == f"#mbid-results-{aid}"
    assert "musicbrainz.org/release/rel-a" in r.text
    # No silent auto-pick: the album stays untagged.
    loaded = sc.read(d)
    assert loaded.mb_release_id is None
    assert loaded.mb_match_candidate is None


_ASSIGN_MBID = "abc12345-1234-1234-1234-1234567890ab"


def _paste_and_confirm(client, aid: str, mbid: str = _ASSIGN_MBID):
    """Paste `mbid` into the card's box, then confirm the review it opens
    (#880, #933) — the way a pasted release gets tagged. Nothing is stored
    before the confirm. Returns the confirm response, once the write it started
    in the background has finished (#1053)."""
    from bs4 import BeautifulSoup

    paste = BeautifulSoup(client.get("/tasks").text, "html.parser").select_one(
        f'form[hx-get="/review/{aid}"]'
    )
    assert paste is not None
    fields = {field["name"]: field.get("value", "") for field in paste.select("input[name]")}
    dialog = client.get(paste["hx-get"], params=fields | {"release": mbid})
    loader = BeautifulSoup(dialog.text, "html.parser").select_one("[hx-trigger='load']")
    assert loader is not None, dialog.text
    review = client.get(loader["hx-get"])
    confirm = BeautifulSoup(review.text, "html.parser").select_one(
        f'button[hx-post^="/confirm/{aid}/accept?"]'
    )
    assert confirm is not None, review.text
    form = confirm.find_parent("form")
    payload = {field["name"]: field.get("value", "") for field in form.select("input[name]")}
    response = client.post(confirm["hx-post"], data=payload)
    finish_writes(client.app)
    return response


def _state_of(cfg, album_dir):
    from harmonist import scanner

    for a in scanner.scan(cfg.paths.music_dir):
        if a.path == album_dir:
            return a.state
    raise AssertionError(f"no album at {album_dir}")


def test_a_pasted_release_derives_store_url_from_embedded_comment(client, cfg, monkeypatch):
    """A manual download with a precise /album/ URL in ©cmt → store_url recorded
    from the comment (no MB url-rel lookup) → album lands in Needs Linking."""
    from harmonist.models import AlbumState

    d = _make_album(cfg, "EmbeddedURL", comment="https://artist.bandcamp.com/album/x")
    aid = _id_for(cfg, d)
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda m: _release_for_match(m, n_tracks=1)
    )
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)

    def no_urls(_m):
        raise AssertionError("MB url-rels must not be queried when ©cmt has a precise URL")

    monkeypatch.setattr("harmonist.mb_lookup.fetch_release_urls", no_urls)

    r = _paste_and_confirm(client, aid)
    assert r.status_code == 200
    assert sc.read(d).store_url == "https://artist.bandcamp.com/album/x"
    assert _state_of(cfg, d) == AlbumState.NEEDS_SYNC


def test_a_pasted_release_uses_artist_root_placeholder_without_asking_mb(client, cfg, monkeypatch):
    """Artist-root ©cmt → keep the artist-root as a placeholder store_url so it's
    still recognised as a Bandcamp purchase. Confirming a review never fetches
    (#532), so MB's url-rels aren't asked for; linking finds the album URL."""
    from harmonist.models import AlbumState

    d = _make_album(cfg, "Placeholder", comment="Visit https://artist.bandcamp.com")
    aid = _id_for(cfg, d)
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda m: _release_for_match(m, n_tracks=1)
    )
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)

    def no_urls(_m):
        raise AssertionError("a reviewed release must not fetch its url-rels")

    monkeypatch.setattr("harmonist.mb_lookup.fetch_release_urls", no_urls)

    r = _paste_and_confirm(client, aid)
    assert r.status_code == 200
    assert sc.read(d).store_url == "https://artist.bandcamp.com"
    assert _state_of(cfg, d) == AlbumState.NEEDS_SYNC


def test_a_pasted_release_store_url_derivation_error_is_swallowed(client, cfg, monkeypatch):
    """If store_url derivation raises, tagging still succeeds (store_url stays None)."""
    d = _make_album(cfg, "BoomURL")
    aid = _id_for(cfg, d)
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda m: _release_for_match(m, n_tracks=1)
    )
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)

    def boom(*a, **kw):
        raise RuntimeError("derivation failed")

    monkeypatch.setattr("harmonist.reconcile.store_url_for_tagging", boom)

    r = _paste_and_confirm(client, aid)
    assert r.status_code == 200
    loaded = sc.read(d)
    assert loaded.mb_release_id == _ASSIGN_MBID  # tagged despite the derivation error
    assert loaded.store_url is None


# ---------- URL recovery ----------


def _release_for_match(mbid: str, *, n_tracks: int, length_ms: int = 1000) -> dict:
    return {
        "id": mbid,
        "title": "Title",
        "release-group": {"id": "rg-1", "primary-type": "Album"},
        "artist-credit": [{"artist": {"id": "art-1", "name": "Artist"}, "name": "Artist"}],
        "medium-list": [
            {
                "position": "1",
                "track-list": [
                    {
                        "id": f"rt-{i}",
                        "position": str(i),
                        "title": f"Track {i}",
                        "recording": {
                            "id": f"rec-{i}",
                            "title": f"Track {i}",
                            "length": str(length_ms),
                        },
                    }
                    for i in range(1, n_tracks + 1)
                ],
            }
        ],
    }


# ---------- cover route ----------


def test_cover_returns_404_when_absent(client, cfg):
    d = _make_album(cfg, "NoCover")
    aid = _id_for(cfg, d)
    r = client.get(f"/cover/{aid}")
    assert r.status_code == 404


def test_a_replaced_folder_cover_is_served_rather_than_the_cached_one(client, cfg):
    """#636: the cover's URL is the album's id, which a re-tag against the same
    release leaves alone — so a browser holding the old image must be told to
    ask again, and asking must get the new one. Heuristic freshness on a
    months-old `cover.jpg` kept the replaced image on screen for days."""
    d = _make_album(cfg, "Recovered")
    cover = d / "cover.jpg"
    cover.write_bytes(b"\xff\xd8\xff\xe0OLD-COVER")
    aid = _id_for(cfg, d)

    first = client.get(f"/cover/{aid}")
    assert first.headers["cache-control"] == "no-cache"
    etag = first.headers["etag"]
    assert client.get(f"/cover/{aid}", headers={"If-None-Match": etag}).status_code == 304

    cover.write_bytes(b"\xff\xd8\xff\xe0NEW-COVER-IMAGE")
    later = cover.stat().st_mtime + 60
    os.utime(cover, (later, later))
    r = client.get(f"/cover/{aid}", headers={"If-None-Match": etag})
    assert r.status_code == 200
    assert r.content.endswith(b"NEW-COVER-IMAGE")
    assert r.headers["etag"] != etag


def test_replaced_embedded_art_is_served_rather_than_the_cached_one(client, cfg):
    """#636, for an album with no folder cover: the image is extracted from the
    tracks on each request, so its validator is the image itself."""
    from mutagen.mp4 import MP4, MP4Cover

    d = _make_album(cfg, "EmbeddedOnly")
    track = d / "01 Track.m4a"

    def embed(data: bytes) -> None:
        audio = MP4(track)
        audio["covr"] = [MP4Cover(data, imageformat=MP4Cover.FORMAT_JPEG)]
        audio.save()

    embed(b"\xff\xd8\xffOLD-ART")
    aid = _id_for(cfg, d)

    first = client.get(f"/cover/{aid}")
    assert first.headers["cache-control"] == "no-cache"
    etag = first.headers["etag"]
    assert client.get(f"/cover/{aid}", headers={"If-None-Match": etag}).status_code == 304

    embed(b"\xff\xd8\xffNEW-ART")
    r = client.get(f"/cover/{aid}", headers={"If-None-Match": etag})
    assert r.status_code == 200
    assert r.content.endswith(b"NEW-ART")


# ---------- library ----------


def _make_tagged_album(
    cfg,
    name: str,
    *,
    mbid: str,
    tagged_at,
    item_id: int | None = None,
    release_track_id: str = "rt-1",
) -> Path:
    """Create a Done-state album with sidecar + matching MBID tag on the file."""
    d = _make_album(cfg, name)
    audio = MP4(d / "01 Track.m4a")
    audio[ATOM_MB_ALBUM_ID] = [mbid.encode("utf-8")]
    audio["----:com.apple.iTunes:MusicBrainz Release Track Id"] = [release_track_id.encode()]
    audio.save()
    from harmonist.models import BandcampInfo, Sidecar

    sc.write(
        d,
        Sidecar(
            store_url=(
                f"https://x.bandcamp.com/album/{name.lower().replace(' ', '-')}"
                if item_id
                else None
            ),
            bandcamp=BandcampInfo(item_id=item_id) if item_id else None,
            mb_release_id=mbid,
            tagged_at=tagged_at,
        ),
    )
    return d


def _two_copies_of_one_release(cfg, mbid: str = "rel-two-copies") -> list[Path]:
    """The same release on disk twice — two copies in different trees, the shape
    the scanner deliberately keeps separate (#424)."""
    import shutil

    dirs: list[Path] = []
    for kind in ("Main Library", "Second Rip"):
        d = cfg.paths.music_dir / kind / "Doubled"
        d.mkdir(parents=True)
        f = d / "01 Track.m4a"
        shutil.copy(SINE_M4A, f)
        audio = MP4(f)
        audio[ATOM_MB_ALBUM_ID] = [mbid.encode()]
        # The SAME release-track id in both, which is what makes them copies of
        # one album rather than two parts of it.
        audio["----:com.apple.iTunes:MusicBrainz Release Track Id"] = [b"rt-1"]
        audio.save()
        sc.write(
            d,
            Sidecar(
                mb_release_id=mbid,
                store_url="https://x.bandcamp.com/album/doubled",
                bandcamp=BandcampInfo(item_id=7100 + len(dirs)),
                tagged_at=datetime.now(UTC),
            ),
        )
        dirs.append(d)
    return dirs


def test_each_copy_of_a_release_has_its_own_tile_and_page(client, cfg):
    """#424. Both copies were addressed by the release's MBID, so both tiles
    opened the same album — the second copy could not be selected at all."""
    alac, flac = _two_copies_of_one_release(cfg)

    body = client.get("/library").text
    ids = set(re.findall(r'href="/album/([^"]+)"', body))

    assert len(ids) == 2
    pages = [client.get(f"/album/{i}").text for i in ids]
    # Each page names the folders of the copy it is, and only that one.
    assert sum(str(alac) in p for p in pages) == 1
    assert sum(str(flac) in p for p in pages) == 1


def test_an_action_reaches_the_copy_it_was_taken_from(client, cfg):
    """The point of the addresses: a mutation from one copy's page changes that
    copy's sidecar and leaves the other alone."""
    from harmonist import scanner

    alac, flac = _two_copies_of_one_release(cfg)
    albums = {a.path: a.id for a in scanner.scan(cfg.paths.music_dir)}

    r = client.post(f"/unconfirmed/{albums[flac]}/manual")

    assert r.status_code == 200
    assert sc.read(flac).store_url is None
    assert sc.read(alac).store_url == "https://x.bandcamp.com/album/doubled"


def test_both_copies_show_the_history_recorded_under_the_release(client, cfg):
    """Everything that WRITES an event takes its id from a sidecar, and a sidecar
    knows only the release — so a copy's records land under the release id.
    Showing the release's history on both copies (each record naming the folder
    it touched) is the honest reading of that; showing one copy none of it is
    not."""
    from harmonist import scanner

    alac, _flac = _two_copies_of_one_release(cfg)
    album_id = next(a.id for a in scanner.scan(cfg.paths.music_dir) if a.path == alac)

    r = client.get(f"/album/{album_id}")

    assert r.status_code == 200
    assert "Main Library/Doubled" in r.text
    assert "Second Rip/Doubled" in r.text


def test_a_link_holding_the_bare_release_id_says_which_copies_it_could_mean(client, cfg):
    """A link written before the second copy appeared. Opening whichever copy
    came back first is the bug; saying there are two is the answer."""
    _two_copies_of_one_release(cfg)

    r = client.get("/album/rel-two-copies")

    assert r.status_code == 409
    assert "in your library 2 times" in r.text


def test_library_renders_only_done_albums(client, cfg):
    from datetime import datetime

    _make_album(cfg, "NewAlbum")
    _make_tagged_album(cfg, "DoneOne", mbid="rel-1", tagged_at=datetime.now(UTC), item_id=100)
    r = client.get("/library")
    assert r.status_code == 200
    assert "DoneOne" in r.text
    assert "NewAlbum" not in r.text


def test_library_sorted_by_tagged_at_desc(client, cfg):
    from datetime import datetime, timedelta

    base = datetime.now(UTC)
    _make_tagged_album(cfg, "Old", mbid="rel-old", tagged_at=base - timedelta(days=5), item_id=1)
    _make_tagged_album(cfg, "Mid", mbid="rel-mid", tagged_at=base - timedelta(days=2), item_id=2)
    _make_tagged_album(cfg, "Recent", mbid="rel-recent", tagged_at=base, item_id=3)
    r = client.get("/library")
    text = r.text
    # Recent appears before Mid which appears before Old
    assert text.index("Recent") < text.index("Mid") < text.index("Old")


def _make_library(cfg, count):
    """`count` tagged albums, newest first: Album0 is the most recently tagged,
    so page 1 of the grid holds Album0…Album{limit-1} in order."""
    from datetime import datetime, timedelta

    base = datetime.now(UTC)
    for i in range(count):
        _make_tagged_album(
            cfg, f"Album{i}", mbid=f"rel-{i}", tagged_at=base - timedelta(days=i), item_id=i + 1
        )


def test_library_first_page_holds_one_limit_of_rows(client, cfg):
    _make_library(cfg, 5)
    r = client.get("/library?page=1&limit=2")
    assert r.status_code == 200
    assert r.text.count('id="lib-') == 2
    assert "Album0" in r.text and "Album1" in r.text
    assert "Album2" not in r.text
    # The tab-badge total reflects ALL done albums (5), not the 2 rendered —
    # this is the attribute the Library tab count reads.
    assert 'data-total-done="5"' in r.text


def test_library_page_two_holds_the_next_slice(client, cfg):
    _make_library(cfg, 5)
    r = client.get("/library?page=2&limit=2")
    assert r.text.count('id="lib-') == 2
    assert "Album2" in r.text and "Album3" in r.text
    assert "Album0" not in r.text
    # Every page is a whole render now, search and filters included — it replaces
    # the grid rather than appending to it, so page 2 must stand on its own.
    assert 'id="library-search"' in r.text
    assert 'aria-label="Library filters"' in r.text
    assert 'data-page="2"' in r.text


def test_library_pager_links_carry_prev_and_next(client, cfg):
    _make_library(cfg, 5)
    body = client.get("/library?page=2&limit=2").text
    assert 'hx-get="/library?page=1&limit=2"' in body
    assert 'hx-get="/library?page=3&limit=2"' in body
    # The pushed URL and the href agree, so the address bar names what's on
    # screen and a middle-click opens the same page. Both carry the page SIZE as
    # well as the number (#144) — without it the same link resolves to different
    # albums once the reader picks a different size.
    assert 'href="/?tab=library&page=3&limit=2"' in body
    assert 'hx-push-url="/?tab=library&page=3&limit=2"' in body
    assert "3–4 of 5" in body  # row range readout
    assert "page 2 of 3" in body


def test_library_pager_has_no_link_past_either_end(client, cfg):
    _make_library(cfg, 5)
    first = client.get("/library?page=1&limit=2").text
    assert 'hx-get="/library?page=0' not in first
    assert 'aria-disabled="true"' in first  # Previous is inert, not a link

    last = client.get("/library?page=3&limit=2").text
    assert 'hx-get="/library?page=4' not in last
    assert 'aria-disabled="true"' in last


def test_library_pager_absent_when_everything_fits_on_one_page(client, cfg):
    _make_library(cfg, 2)
    body = client.get("/library?page=1&limit=30").text
    assert "Previous" not in body
    assert "Next" not in body


def test_library_page_beyond_the_end_clamps_to_the_last_page(client, cfg):
    """A page number outlives the albums that filled it — a bookmark, or Back
    after a sync removed some. Clamping keeps a saved link pointing at albums
    instead of resolving to a blank grid that reads as "my library is gone"."""
    _make_library(cfg, 5)
    r = client.get("/library?page=99&limit=2")
    assert r.status_code == 200
    assert 'data-page="3"' in r.text
    assert "Album4" in r.text


def test_library_page_below_one_clamps_up(client, cfg):
    _make_library(cfg, 5)
    r = client.get("/library?page=-3&limit=2")
    assert 'data-page="1"' in r.text
    assert "Album0" in r.text


def test_library_page_size_control_offers_the_sizes_and_marks_the_current_one(client, cfg):
    _make_library(cfg, 3)
    body = client.get("/library?limit=40").text
    for size in (20, 40, 60):
        assert f'<option value="{size}"' in body
    assert '<option value="40" selected>' in body
    assert '<option value="20" selected>' not in body
    # A real form, so it still works with JS off; and the size control must not
    # carry an onclick beside its hx-* (template-lint's rule, #40).
    assert 'method="get" action="/"' in body
    assert "onclick" not in body
    # `submit` must stay in the trigger list beside `change`. Naming `change`
    # alone REPLACES a form's default `submit` trigger, and every submit event
    # then escapes HTMX into a full page navigation. The browser half of this is
    # in test/e2e/test_library_page_size.py, which most runs skip — this is the
    # cheap guard against the attribute being tidied by someone who never sees it.
    assert 'hx-trigger="change, submit"' in body


def test_library_page_size_control_sits_below_the_grid(client, cfg):
    """It is a control you reach for after reading a page, so it belongs at the
    bottom with the pager rather than above the search box, competing for the top
    of the view (#217). Rendering order is the only handle the server has on that."""
    _make_library(cfg, 3)
    body = client.get("/library").text
    assert body.index('id="library-grid"') < body.index('id="library-limit"')
    assert body.index('id="library-search"') < body.index('id="library-limit"')


def test_library_page_size_control_survives_a_single_page(client, cfg):
    """The pager disappears when everything fits on one page; the size control must
    not go with it. Dropping to 20 is how a reader *makes* a second page."""
    _make_library(cfg, 3)
    body = client.get("/library?limit=40").text
    assert 'aria-label="Library pages"' not in body
    assert 'id="library-limit"' in body


def test_library_page_size_control_is_absent_when_there_is_nothing_to_size(client, cfg):
    """An empty Library gets the empty state, not an offer to show 40 of them."""
    body = client.get("/library").text
    assert "No fully-tagged albums yet." in body
    assert 'id="library-limit"' not in body


def test_library_page_size_control_shows_an_off_menu_size_rather_than_lying(client, cfg):
    """A hand-typed `?limit=7` is honoured, so the control has to be able to say
    so. Snapping the <select> to a neighbouring option would make it report a page
    size that isn't the one on screen."""
    _make_library(cfg, 3)
    body = client.get("/library?limit=7").text
    assert "<option selected>7</option>" in body
    assert '<option value="20" selected>' not in body


def test_library_default_page_size_is_twenty(client, cfg):
    _make_library(cfg, 25)
    r = client.get("/library")
    assert r.text.count('id="lib-') == 20
    assert "1–20 of 25" in r.text


def test_library_remembers_a_chosen_page_size_for_the_next_bare_visit(client, cfg):
    """The size the reader picked has to survive the trip to an album page and
    back, and the URL there carries only `?page=`. The cookie is what makes a
    later bare request render their size in the FIRST paint, rather than painting
    the default and correcting it (#144)."""
    _make_library(cfg, 25)
    chosen = client.get("/library?limit=40")
    assert chosen.cookies["harmonist-library-limit"] == "40"

    # TestClient carries the cookie forward, exactly as a browser would.
    assert client.get("/library").text.count('id="lib-') == 25


def test_library_does_not_remember_a_size_the_reader_never_chose(client, cfg):
    """Only an explicit `?limit=` is a choice. Writing the cookie on every render
    would pin readers to a default they never picked."""
    _make_library(cfg, 3)
    assert "harmonist-library-limit" not in client.get("/library").cookies


def test_library_survives_an_unreadable_remembered_size(client, cfg):
    """The cookie outlives the code that wrote it and anyone can edit it. A bad
    value must degrade to the default page, never to a 500."""
    _make_library(cfg, 25)
    client.cookies.set("harmonist-library-limit", "not-a-number")
    r = client.get("/library")
    assert r.status_code == 200
    assert r.text.count('id="lib-') == 20


def test_library_page_size_change_keeps_the_album_you_were_looking_at_on_screen(client, cfg):
    """Carrying the page NUMBER across a size change teleports the reader: page 3
    is rows 41–60 at 20 per page and rows 81–120 at 40. The anchor resolves against
    the new size instead, so the row at the top of the screen stays on screen."""
    _make_library(cfg, 100)
    # Reader is on page 3 of 20 — rows 41–60, i.e. Album40 at the top.
    assert "41–60 of 100" in client.get("/library?page=3&limit=20").text
    # Switching to 40 per page must land on the page holding row 41, not page 3.
    r = client.get("/library?limit=40&anchor=41")
    assert 'data-page="2"' in r.text
    assert "41–80 of 100" in r.text
    assert "Album40" in r.text
    # Only the server knows where the anchor landed, so it corrects the address
    # bar itself rather than leaving a guessed hx-push-url on the control.
    assert r.headers["HX-Push-Url"] == "/?tab=library&page=2&limit=40"


def test_library_refresh_does_not_push_a_history_entry(client, cfg):
    """The grid re-requests itself on every `tasks-changed`. Pushing a URL per
    background refresh would bury the Back button under identical entries — so the
    header is confined to the anchor case."""
    _make_library(cfg, 25)
    assert "HX-Push-Url" not in client.get("/library?page=2&limit=20").headers


# ---------- library filters (#174) ----------
#
# Every album these helpers build is terminal — it lives in the Library, the state
# machine considers it finished — and every one is nonetheless wrong in a way the
# grid does not show. That is the whole premise of the filters.


def _make_incomplete_album(cfg, name, *, mbid, tagged_at, expected=4) -> Path:
    """Tagged against an MB release of `expected` tracks with one file on disk.

    The count lives in the file's own `trkn` total (#195), which is where a real
    tagging leaves it — not in the sidecar."""
    from test.helpers import write_track_totals

    d = _make_tagged_album(cfg, name, mbid=mbid, tagged_at=tagged_at)
    write_track_totals(d, track_total=expected)
    return d


def _make_partially_tagged_album(cfg, name, *, mbid, tagged_at) -> Path:
    """Two files, one carrying the MB Album Id atom and one bare.

    This derives **COMPLETE**, not INCONSISTENT: `_files_tagged_with` is an
    `any()`, and a file missing the field doesn't vote on consistency. So it sits
    in the grid looking finished, which is exactly why it needs a filter.
    """
    d = _make_tagged_album(cfg, name, mbid=mbid, tagged_at=tagged_at)
    shutil.copy(SINE_M4A, d / "02 Track.m4a")
    return d


def _make_unassigned_album(cfg, name, *, mbid, tagged_at) -> Path:
    """A one-track release, paired, and a second file left unassigned.

    The leftover carries the release's ID and no track's, which is what a
    reviewed confirmation leaves when the user has a track MusicBrainz doesn't
    (#1004). Every track is paired, so this derives **COMPLETE**, and only the
    tile's "Tracks unassigned" badge says otherwise.
    """
    from test.helpers import write_track_totals

    d = _make_tagged_album(cfg, name, mbid=mbid, tagged_at=tagged_at)
    leftover = d / "02 Track.m4a"
    shutil.copy(SINE_M4A, leftover)
    audio = MP4(leftover)
    audio[ATOM_MB_ALBUM_ID] = [mbid.encode()]
    audio.save()
    write_track_totals(d, track_total=1)
    return d


def _make_mixed_format_album(cfg, name, *, mbid, tagged_at) -> Path:
    """A tagged M4A album with one MP3 track mixed in (#316).

    The MP3 carries the MB ids too, so the album is COMPLETE *and* fully tagged
    — the codec disagreement is the only thing wrong with it, which is what
    makes it invisible in the grid and the reason it needs a filter.
    """
    from mutagen.id3 import TXXX
    from mutagen.mp3 import MP3

    from harmonist.formats.mp3 import TXXX_ALBUM_ID, TXXX_RELEASE_TRACK_ID

    d = _make_tagged_album(cfg, name, mbid=mbid, tagged_at=tagged_at)
    f = d / "02 Track.mp3"
    shutil.copy(FIXTURES_DIR / "sine.mp3", f)
    audio = MP3(f)
    if audio.tags is None:
        audio.add_tags()
    assert audio.tags is not None
    audio.tags.add(TXXX(encoding=3, desc=TXXX_ALBUM_ID, text=[mbid]))
    audio.tags.add(TXXX(encoding=3, desc=TXXX_RELEASE_TRACK_ID, text=["rt-2"]))
    audio.save()
    return d


def _give_cover(album_dir: Path) -> Path:
    """A folder cover, so the album stops matching the No-artwork filter. The
    fixture audio carries no embedded art, so every test album lacks one until
    this is called."""
    (album_dir / "cover.jpg").write_bytes(b"\xff\xd8\xff\xdb not really a jpeg")
    return album_dir


def _one_of_each_gap(cfg) -> dict[str, Path]:
    """A finished album, and one album for each kind of structural gap (#1009).

    A track with no file, a file with no track, and a file with no release. The
    last two derive COMPLETE, so nothing but a small tile badge distinguishes
    them from the finished one.
    """
    from datetime import datetime

    from harmonist import scanner

    base = datetime.now(UTC)
    albums = {
        "Whole": _make_tagged_album(cfg, "Whole", mbid="rel-whole", tagged_at=base),
        "Short": _make_incomplete_album(cfg, "Short", mbid="rel-short", tagged_at=base),
        "Leftover": _make_unassigned_album(cfg, "Leftover", mbid="rel-left", tagged_at=base),
        "Half": _make_partially_tagged_album(cfg, "Half", mbid="rel-half", tagged_at=base),
    }
    # Preconditions: both are terminal, and complete, or completeness alone
    # would be finding them.
    scanned = {a.path: a for a in scanner.scan(cfg.paths.music_dir)}
    leftover, half = scanned[albums["Leftover"]], scanned[albums["Half"]]
    assert (leftover.state, leftover.unassigned_track_count) == ("complete", 1)
    assert (half.state, half.partial_tag_count) == ("complete", (1, 2))
    return albums


@pytest.mark.parametrize(
    ("slug", "listed"),
    [
        ("structural-gaps", {"Short", "Leftover", "Half"}),
        ("incomplete", {"Short"}),
        ("unassigned", {"Leftover"}),
        ("partial", {"Half"}),
    ],
)
def test_structural_gaps_lists_every_kind_and_each_alone(client, cfg, slug, listed):
    albums = _one_of_each_gap(cfg)

    body = client.get(f"/library?filter={slug}").text

    assert {name for name in albums if name in body} == listed


def test_structural_gaps_menu_names_each_kind_with_its_count(client, cfg):
    """The menu is what says what a structural gap is: the three kinds, beside
    the badge words each album carries, under the roll-up of all of them."""
    from bs4 import BeautifulSoup

    _one_of_each_gap(cfg)

    page = BeautifulSoup(client.get("/library").text, "html.parser")

    button = page.select_one("#library-gaps-button")
    assert button is not None
    assert button.get_text(" ", strip=True) == "Structural gaps 3"
    menu = page.select_one("#library-gaps-menu")
    assert menu is not None
    options = [
        (o.select_one(".library-update-label").get_text(strip=True), o.get_text(" ", strip=True))
        for o in menu.select(".library-update-option")
    ]
    assert options == [
        ("Any structure status", "Any structure status ✓"),
        ("All gaps", "All gaps 3"),
        ("Incomplete", "Incomplete 1"),
        ("Tracks unassigned", "Tracks unassigned 1"),
        ("Partially tagged", "Partially tagged 1"),
    ]


def test_structural_gaps_button_names_the_kind_chosen(client, cfg):
    from bs4 import BeautifulSoup

    _one_of_each_gap(cfg)

    page = BeautifulSoup(client.get("/library?filter=unassigned").text, "html.parser")

    button = page.select_one("#library-gaps-button")
    assert button is not None
    assert button.get_text(" ", strip=True) == "Structural gaps: Tracks unassigned 1"


def test_library_filter_finds_albums_with_no_artwork(client, cfg):
    from datetime import datetime

    base = datetime.now(UTC)
    _give_cover(_make_tagged_album(cfg, "Pictured", mbid="rel-pic", tagged_at=base))
    _make_tagged_album(cfg, "Bare", mbid="rel-bare", tagged_at=base)
    body = client.get("/library?filter=no-artwork").text
    assert "Bare" in body
    assert "Pictured" not in body


def test_library_filter_finds_albums_with_mixed_formats(client, cfg):
    """An album that is part M4A and part MP3 (#316). Nothing else is wrong with
    it — it is terminal and fully tagged — so the grid shows no badge and the
    disagreement is only visible on the album's own page."""
    from datetime import datetime

    from harmonist import scanner

    base = datetime.now(UTC)
    _make_tagged_album(cfg, "Uniform", mbid="rel-uniform", tagged_at=base)
    d = _make_mixed_format_album(cfg, "Patchwork", mbid="rel-patch", tagged_at=base)
    # Preconditions, or the album would be caught by a filter that already
    # exists and this one would look like it worked.
    album = next(a for a in scanner.scan(cfg.paths.music_dir) if a.path == d)
    assert album.state == "complete"
    assert album.partial_tag_count is None
    body = client.get("/library?filter=mixed-format").text
    assert "Patchwork" in body
    assert "Uniform" not in body


def test_library_filter_counts_come_from_the_whole_library_not_the_page(client, cfg):
    """A count is a promise about what selecting the option would show. Counting
    only the current page would break that promise on every page but the first."""
    from datetime import datetime, timedelta

    base = datetime.now(UTC)
    for i in range(5):
        _make_incomplete_album(
            cfg, f"Short{i}", mbid=f"rel-short-{i}", tagged_at=base - timedelta(days=i)
        )
    body = client.get("/library?limit=2").text
    assert body.count('id="lib-') == 2  # page 1 holds two albums
    assert re.search(r"Structural gaps</span>\s*<span[^>]*>5</span>", body)  # all five, not two


def test_library_total_done_ignores_the_filter(client, cfg):
    """#140's constraint: `data-total-done` reports the whole library, however the
    grid below it is narrowed. A filtered grid must not let it start reporting the
    rows it happens to be rendering — the "show all N" ways out read it, and so do
    the browser tests that wait for a particular render."""
    from datetime import datetime

    base = datetime.now(UTC)
    _make_tagged_album(cfg, "Whole", mbid="rel-whole", tagged_at=base)
    _make_incomplete_album(cfg, "Short", mbid="rel-short", tagged_at=base)
    body = client.get("/library?filter=incomplete").text
    assert 'data-total-done="2"' in body
    assert body.count('id="lib-') == 1  # one incomplete album on screen, of the two


def test_library_filtered_pager_reports_the_filtered_total(client, cfg):
    """The other half of the same split: the row-range readout describes the list
    being paged, which under a filter is a subset."""
    from datetime import datetime, timedelta

    base = datetime.now(UTC)
    for i in range(3):
        _make_tagged_album(cfg, f"Whole{i}", mbid=f"rel-w-{i}", tagged_at=base - timedelta(days=i))
    for i in range(3):
        _make_incomplete_album(
            cfg, f"Short{i}", mbid=f"rel-s-{i}", tagged_at=base - timedelta(days=10 + i)
        )
    body = client.get("/library?filter=incomplete&limit=2").text
    assert "1–2 of 3" in body  # three incomplete albums, not the six on disk
    assert 'data-total-done="6"' in body


def test_library_filter_rides_in_every_pager_url(client, cfg):
    """A pager arrow that dropped the filter would widen the view mid-browse —
    silently, since the grid still renders albums."""
    from datetime import datetime, timedelta

    base = datetime.now(UTC)
    for i in range(5):
        _make_incomplete_album(
            cfg, f"Short{i}", mbid=f"rel-short-{i}", tagged_at=base - timedelta(days=i)
        )
    body = client.get("/library?page=2&limit=2&filter=incomplete").text
    assert 'hx-get="/library?page=1&limit=2&filter=incomplete"' in body
    assert 'hx-get="/library?page=3&limit=2&filter=incomplete"' in body
    assert 'href="/?tab=library&page=3&limit=2&filter=incomplete"' in body
    assert 'hx-push-url="/?tab=library&page=3&limit=2&filter=incomplete"' in body
    # The container's own refresh wiring too — every `tasks-changed` re-requests
    # this view, and without the filter the grid would quietly widen on its own.
    assert 'hx-get="/library?page=2&limit=2&filter=incomplete"' in body
    # And the page-size form, or picking "40 per page" answers a different
    # question than the one on screen.
    assert '<input type="hidden" name="filter" value="incomplete">' in body


def test_library_filter_links_start_at_the_first_page(client, cfg):
    """Filtering asks a new question, so it starts at the first page of the answer.
    Carrying `page` across would ask for page 7 of a 3-album result."""
    from datetime import datetime, timedelta

    base = datetime.now(UTC)
    for i in range(5):
        _make_incomplete_album(
            cfg, f"Short{i}", mbid=f"rel-short-{i}", tagged_at=base - timedelta(days=i)
        )
    body = client.get("/library?page=3&limit=2").text
    assert 'hx-get="/library?limit=2&filter=incomplete"' in body
    assert "filter=incomplete&page=" not in body


def test_library_filter_offering_nothing_is_inert_rather_than_a_link(client, cfg):
    """An option worth zero albums says so instead of promising an empty grid."""
    from datetime import datetime

    _give_cover(_make_tagged_album(cfg, "Fine", mbid="rel-fine", tagged_at=datetime.now(UTC)))
    body = client.get("/library").text
    assert "filter=incomplete" not in body  # nothing incomplete → no link to it
    assert 'aria-disabled="true"' in body
    # A menu with nothing in it is inert as a whole, still named and counted.
    from bs4 import BeautifulSoup

    gaps = BeautifulSoup(body, "html.parser").select_one("#library-gaps-button")
    assert gaps is not None and gaps.has_attr("disabled")
    assert gaps.get_text(" ", strip=True) == "Structural gaps 0"


def test_library_filter_matching_nothing_says_so_and_offers_the_way_back(client, cfg):
    """A filter must never be mistakable for data loss. The empty-library wording
    would be a lie here — the library is fine, this question's answer is empty."""
    from datetime import datetime

    _make_tagged_album(cfg, "Whole", mbid="rel-whole", tagged_at=datetime.now(UTC))
    body = client.get("/library?filter=incomplete").text
    assert "No albums match this filter." in body
    assert "No fully-tagged albums yet." not in body
    assert "Show all 1 albums" in body


def test_library_ignores_an_unknown_filter(client, cfg):
    """`?filter=` is untrusted and reflected into the page. An unrecognised slug —
    a mangled link, or one from an older build — shows the library, never an empty
    grid and never its own text back."""
    from datetime import datetime

    _make_tagged_album(cfg, "Whole", mbid="rel-whole", tagged_at=datetime.now(UTC))
    body = client.get("/library?filter=<script>alert(1)</script>").text
    assert "Whole" in body
    assert "alert(1)" not in body
    assert 'data-total-shown="1"' in body


def test_library_does_not_remember_a_filter(client, cfg):
    """Page size is a standing preference and gets a cookie (#144). A filter is a
    question asked once — restoring it weeks later reads as "my library shrank"."""
    from datetime import datetime

    base = datetime.now(UTC)
    _make_tagged_album(cfg, "Whole", mbid="rel-whole", tagged_at=base)
    _make_incomplete_album(cfg, "Short", mbid="rel-short", tagged_at=base)
    filtered = client.get("/library?filter=incomplete")
    assert not any("filter" in name for name in filtered.cookies)
    # The next bare visit is the whole library again.
    assert "Whole" in client.get("/library").text


def test_library_filter_rides_in_the_index_url(client, cfg):
    """The inline first paint honours `?filter=`, so a shared link resolves to the
    same view rather than painting the whole library and correcting it."""
    from datetime import datetime

    from bs4 import BeautifulSoup

    base = datetime.now(UTC)
    _make_tagged_album(cfg, "Whole", mbid="rel-whole", tagged_at=base)
    _make_incomplete_album(cfg, "Short", mbid="rel-short", tagged_at=base)
    body = client.get("/?tab=library&filter=incomplete").text
    grid = BeautifulSoup(body, "html.parser").select_one("#library-grid")
    assert grid is not None
    assert "Short" in grid.get_text()
    assert "Whole" not in grid.get_text()


def test_library_filter_survives_the_trip_out_to_an_album_and_back(client, cfg):
    """The round trip #140 exists for. The page size survives it in a cookie; the
    filter has nothing but these two links, so both have to carry it."""
    from datetime import datetime

    d = _make_incomplete_album(cfg, "Short", mbid="rel-short", tagged_at=datetime.now(UTC))
    album_id = _id_for(cfg, d)
    grid = client.get("/library?filter=incomplete").text
    assert f'href="/album/{album_id}?from_filter=incomplete"' in grid

    back = client.get(f"/album/{album_id}?from_filter=incomplete").text
    assert 'href="/?tab=library&filter=incomplete"' in back


def test_album_page_ignores_an_unknown_back_filter(client, cfg):
    """`?from_filter=` reaches an href, so it is validated like every other
    reflected parameter rather than trusted because it looks internal."""
    from datetime import datetime

    d = _make_tagged_album(cfg, "Whole", mbid="rel-whole", tagged_at=datetime.now(UTC))
    body = client.get(f"/album/{_id_for(cfg, d)}?from_filter=nonsense").text
    assert 'href="/?tab=library"' in body
    assert "nonsense" not in body


def test_library_filter_anchor_push_url_keeps_the_filter(client, cfg):
    """Changing the page size inside a filtered view corrects the address bar from
    the server (#144). That correction has to name the filtered view, not drop back
    to the whole library."""
    from datetime import datetime, timedelta

    base = datetime.now(UTC)
    for i in range(5):
        _make_incomplete_album(
            cfg, f"Short{i}", mbid=f"rel-short-{i}", tagged_at=base - timedelta(days=i)
        )
    r = client.get("/library?limit=2&anchor=3&filter=incomplete")
    assert r.headers["HX-Push-Url"] == "/?tab=library&page=2&limit=2&filter=incomplete"


def test_library_filter_row_is_absent_when_the_library_is_empty(client, cfg):
    """Nothing to filter, so no filters — the empty state stands alone."""
    body = client.get("/library").text
    assert "No fully-tagged albums yet." in body
    assert 'aria-label="Library filters"' not in body


# ---------- library search (#180) ----------
#
# The filters above find albums that are *wrong*; search finds the album you have
# in mind. Both narrow the same list, and they compose — so most of what is worth
# testing here is that neither silently drops the other.


def _make_searchable_album(cfg, artist: str, title: str, *, mbid: str, tagged_at) -> Path:
    """A terminal album with a real artist tag, so search has both fields to match.

    `_make_tagged_album` files everything under one hardcoded "Artist" parent and
    tags no artist at all, which is fine for paging but makes every album
    indistinguishable to a search over artist names.
    """
    d = cfg.paths.music_dir / artist / title
    d.mkdir(parents=True)
    shutil.copy(SINE_M4A, d / "01 Track.m4a")
    audio = MP4(d / "01 Track.m4a")
    audio[ATOM_MB_ALBUM_ID] = [mbid.encode("utf-8")]
    audio["aART"] = [artist]
    audio.save()
    from harmonist.models import Sidecar

    sc.write(d, Sidecar(mb_release_id=mbid, tagged_at=tagged_at))
    return d


def _make_two_albums(cfg):
    """One Aphex Twin album and one Björk album — different artists, different
    titles, so any test can tell which one a query found."""
    from datetime import datetime, timedelta

    base = datetime.now(UTC)
    _make_searchable_album(
        cfg, "Aphex Twin", "Selected Ambient Works 85-92", mbid="rel-saw", tagged_at=base
    )
    _make_searchable_album(
        cfg, "Björk", "Post", mbid="rel-post", tagged_at=base - timedelta(days=1)
    )


def test_library_search_narrows_by_album_title(client, cfg):
    _make_two_albums(cfg)
    body = client.get("/library?q=ambient").text
    assert "Selected Ambient Works" in body
    assert "Post" not in body


def test_library_search_narrows_by_artist(client, cfg):
    """The other half of the promise — and the half a title-only search would fail
    silently, since it still returns albums."""
    _make_two_albums(cfg)
    body = client.get("/library?q=aphex").text
    assert "Selected Ambient Works" in body
    assert ">Björk<" not in body


def test_library_search_terms_may_span_both_fields_in_any_order(client, cfg):
    """`aphex ambient` is an artist word and a title word, and nobody types them
    in tag order. Every term must match; where it matches is not the reader's
    problem."""
    _make_two_albums(cfg)
    assert "Selected Ambient Works" in client.get("/library?q=ambient+aphex").text
    assert "Selected Ambient Works" in client.get("/library?q=aphex+ambient").text
    # Both terms have to land, though, or the search would just be an OR.
    assert "Selected Ambient Works" not in client.get("/library?q=aphex+post").text


def test_library_search_ignores_case_accents_and_punctuation(client, cfg):
    """Nobody types the umlaut, and nobody types the hyphen in `85-92`."""
    _make_two_albums(cfg)
    assert ">Post<" in client.get("/library?q=bjork").text
    assert ">Post<" in client.get("/library?q=BJORK").text
    assert "Selected Ambient Works" in client.get("/library?q=85+92").text


def test_library_search_handles_a_name_made_only_of_punctuation(client, cfg):
    """Bands called `!!!` and `†††` are real. Folding a query to nothing and then
    matching everything would quietly ignore a query still visible in the box."""
    from datetime import datetime

    base = datetime.now(UTC)
    _make_searchable_album(cfg, "!!!", "Louden Up Now", mbid="rel-chk", tagged_at=base)
    _make_searchable_album(cfg, "Aphex Twin", "Drukqs", mbid="rel-drukqs", tagged_at=base)
    body = client.get("/library?q=%21%21%21").text
    assert "Louden Up Now" in body
    assert "Drukqs" not in body


def test_library_search_matching_nothing_names_the_query(client, cfg):
    """An empty answer must never read as an empty library, and must say which
    question emptied it."""
    _make_two_albums(cfg)
    body = client.get("/library?q=zzzz").text
    assert "No albums match “zzzz”." in body
    assert "No fully-tagged albums yet." not in body
    assert "Clear the search" in body


def test_library_total_done_ignores_the_search(client, cfg):
    """The other narrowing, same rule: `data-total-done` reports the whole library,
    so a searched grid must not let it start reporting its own rows (#140)."""
    _make_two_albums(cfg)
    body = client.get("/library?q=aphex").text
    assert 'data-total-done="2"' in body
    # The result count describes the search, separately from library size.
    assert 'data-total-shown="1"' in body


def test_library_filter_counts_are_taken_within_the_search(client, cfg):
    """A chip promising 2 and delivering 1 describes a population the reader
    cannot see. Search narrows first; the counts follow it."""
    from datetime import datetime

    base = datetime.now(UTC)
    # Two coverless albums, only one of them an Aphex one.
    _make_searchable_album(cfg, "Aphex Twin", "Drukqs", mbid="rel-drukqs", tagged_at=base)
    _make_searchable_album(cfg, "Björk", "Post", mbid="rel-post", tagged_at=base)
    from bs4 import BeautifulSoup

    for url, count in (("/library", "2"), ("/library?q=aphex", "1")):
        soup = BeautifulSoup(client.get(url).text, "html.parser")
        option = soup.select_one("#library-filter-no-artwork .library-update-count")
        assert option.get_text(strip=True) == count


def test_library_search_composes_with_a_filter(client, cfg):
    """They ask different questions — "what is broken" and "where is this record" —
    so one must not silently cancel the other."""
    from datetime import datetime

    base = datetime.now(UTC)
    _give_cover(_make_searchable_album(cfg, "Aphex Twin", "Drukqs", mbid="rel-d", tagged_at=base))
    _make_searchable_album(cfg, "Aphex Twin", "Syro", mbid="rel-syro", tagged_at=base)
    body = client.get("/library?q=aphex&filter=no-artwork").text
    assert "Syro" in body  # matches the search AND the filter
    assert "Drukqs" not in body  # matches the search, has a cover


def test_library_search_inside_a_filter_says_so(client, cfg):
    """The compound state the reader assembled in two moves, named in words at the
    place they are typing — a chip count changing is too quiet a signal for it."""
    from datetime import datetime

    _make_searchable_album(cfg, "Aphex Twin", "Syro", mbid="rel-syro", tagged_at=datetime.now(UTC))
    body = client.get("/library?q=aphex&filter=no-artwork").text
    assert "Searching only the “No artwork” albums." in body
    # And with no filter there is nothing to disambiguate, so no caption.
    assert "Searching only the" not in client.get("/library?q=aphex").text


def test_library_search_inside_a_filter_offers_both_ways_out(client, cfg):
    """Two narrowings, two escape hatches. A reader who undoes the wrong one is
    still staring at an empty grid and no wiser about why."""
    from datetime import datetime

    _make_searchable_album(cfg, "Björk", "Post", mbid="rel-post", tagged_at=datetime.now(UTC))
    body = client.get("/library?q=zzzz&filter=no-artwork").text
    assert "No “No artwork” albums match “zzzz”." in body
    assert "Search all 1 albums" in body  # drops the filter, keeps the search
    assert "Clear the search" in body  # drops the search, keeps the filter


def test_library_search_rides_in_every_library_url(client, cfg):
    """A control that dropped `q` would widen the view mid-browse, silently, since
    the grid still renders albums. Seventeen call sites; this is the net under
    them (`make template-lint` is the other half)."""
    from datetime import datetime, timedelta

    base = datetime.now(UTC)
    for i in range(5):
        _make_searchable_album(
            cfg, "Aphex Twin", f"Album{i}", mbid=f"rel-{i}", tagged_at=base - timedelta(days=i)
        )
    body = client.get("/library?page=2&limit=2&q=aphex").text
    # Both pager arrows, as href and as hx-push-url.
    assert 'hx-get="/library?page=1&limit=2&q=aphex"' in body
    assert 'href="/?tab=library&page=3&limit=2&q=aphex"' in body
    assert 'hx-push-url="/?tab=library&page=3&limit=2&q=aphex"' in body
    # The container's own refresh wiring — every `tasks-changed` re-requests this
    # view, and without `q` the grid would quietly widen on its own.
    assert 'hx-get="/library?page=2&limit=2&q=aphex"' in body
    # The page-size form, or picking "40 per page" answers a different question.
    assert '<input type="hidden" name="q" value="aphex">' in body
    # And the filter chips, which are supposed to narrow the search, not replace it.
    assert 'hx-get="/library?limit=2&filter=no-artwork&q=aphex"' in body


def test_library_search_links_start_at_the_first_page(client, cfg):
    """Searching asks a new question, so the chips start at the first page of the
    answer rather than asking for page 3 of a one-album result."""
    from datetime import datetime, timedelta

    base = datetime.now(UTC)
    for i in range(5):
        _make_searchable_album(
            cfg, "Aphex Twin", f"Album{i}", mbid=f"rel-{i}", tagged_at=base - timedelta(days=i)
        )
    body = client.get("/library?page=3&limit=2&q=aphex").text
    assert 'hx-get="/library?limit=2&filter=no-artwork&q=aphex"' in body


def test_library_search_is_urlencoded_in_every_url(client, cfg):
    """`q` is free text, unlike the filter's whitelisted slug. A bare `&` would end
    every URL on this page early and silently drop the parameters after it."""
    from datetime import datetime

    _make_searchable_album(
        cfg, "Belle & Sebastian", "Tigermilk", mbid="rel-tiger", tagged_at=datetime.now(UTC)
    )
    body = client.get("/library?q=belle+%26+seb").text
    assert "Tigermilk" in body
    assert "q=belle%20%26%20seb" in body or "q=belle+%26+seb" in body
    assert "q=belle & seb" not in body


def test_library_search_does_not_reflect_markup(client, cfg):
    """`q` is untrusted and, unlike a rejected filter slug, it is echoed back into
    the box and into the empty state. It has to arrive as text."""
    _make_two_albums(cfg)
    body = client.get("/library?q=%3Cscript%3Ealert(1)%3C/script%3E").text
    assert "<script>alert(1)" not in body
    assert "&lt;script&gt;" in body


def test_library_blank_search_is_indistinguishable_from_no_search(client, cfg):
    """`?q=` with nothing in it must not render as a search that found everything —
    no caption, no `q=` trailing through the page's URLs."""
    _make_two_albums(cfg)
    body = client.get("/library?q=+++").text
    assert "Selected Ambient Works" in body and ">Post<" in body
    assert "q=" not in body


def test_library_search_is_length_clamped(client, cfg):
    """`q` is reflected into seventeen URLs, so an unbounded one bloats the whole
    render. Past a hundred characters it is a paste accident, not a search."""
    _make_two_albums(cfg)
    r = client.get("/library?q=" + "z" * 500)
    assert r.status_code == 200
    assert "z" * 200 not in r.text


def test_library_does_not_remember_a_search(client, cfg):
    """Same reasoning as the filter (#174): a page size is a standing preference, a
    search is a question asked once."""
    _make_two_albums(cfg)
    searched = client.get("/library?q=aphex")
    assert not any("q" == name for name in searched.cookies)
    assert ">Post<" in client.get("/library").text


def test_library_search_rides_in_the_index_url(client, cfg):
    """The grid paints inline, so a shared link resolves to the same albums rather
    than painting the whole library and correcting it."""
    from bs4 import BeautifulSoup

    _make_two_albums(cfg)
    body = client.get("/?tab=library&q=aphex").text
    grid = BeautifulSoup(body, "html.parser").select_one("#library-grid")
    assert grid is not None
    assert "Selected Ambient Works" in grid.get_text()
    assert "Post" not in grid.get_text()
    # And the box shows what is being searched for, rather than looking unsearched.
    assert 'name="q" value="aphex"' in body


def test_library_search_survives_the_trip_out_to_an_album_and_back(client, cfg):
    """The round trip #140 exists for. Nothing remembers a search, so these two
    links are the only things that can carry it."""
    from datetime import datetime

    d = _make_searchable_album(
        cfg, "Aphex Twin", "Syro", mbid="rel-syro", tagged_at=datetime.now(UTC)
    )
    album_id = _id_for(cfg, d)
    assert f'href="/album/{album_id}?from_q=aphex"' in client.get("/library?q=aphex").text
    back = client.get(f"/album/{album_id}?from_q=aphex").text
    assert 'href="/?tab=library&q=aphex"' in back


def test_library_search_pushes_the_resolved_url_only_when_asked(client, cfg):
    """The search form cannot spell its own `hx-push-url` — it knows neither the
    page size nor the page its query will land on — so it asks the server for one
    with a header. Every other control here is a link that already names its URL,
    and this grid re-requests itself on every `tasks-changed`: pushing on those
    would bury the Back button under identical entries."""
    _make_two_albums(cfg)
    asked = client.get("/library?q=aphex", headers={"X-Harmonist-Push-Url": "1"})
    assert asked.headers["HX-Push-Url"] == "/?tab=library&page=1&limit=20&q=aphex"
    assert "HX-Push-Url" not in client.get("/library?q=aphex").headers


def test_library_search_push_url_encodes_the_query(client, cfg):
    """The server builds this one itself rather than through the template macro, so
    it needs its own encoding — an unencoded `&` would truncate the address bar."""
    _make_two_albums(cfg)
    r = client.get("/library?q=belle+%26+seb", headers={"X-Harmonist-Push-Url": "1"})
    assert r.headers["HX-Push-Url"] == "/?tab=library&page=1&limit=20&q=belle%20%26%20seb"


def test_library_search_box_is_absent_when_the_library_is_empty(client, cfg):
    """Nothing to search, so no box — the empty state stands alone, as it does for
    the filters."""
    body = client.get("/library").text
    assert "No fully-tagged albums yet." in body
    assert 'id="library-search"' not in body


def test_library_page_size_rides_in_the_index_url(client, cfg):
    """`?limit=` belongs to the same addressable view as `?tab=` and `?page=`, so
    a shared link resolves to exactly the albums the sender was looking at."""
    _make_library(cfg, 100)
    body = client.get("/?tab=library&page=2&limit=40").text
    assert body.count('id="lib-') == 40
    assert "41–80 of 100" in body


def test_library_page_size_is_bounded(client, cfg):
    """An unbounded `?limit=` would put a whole library through the template on
    one request."""
    _make_library(cfg, 3)
    r = client.get("/library?limit=100000")
    assert r.status_code == 200
    assert 'data-limit="200"' in r.text


def test_library_empty_still_describes_itself(client, cfg):
    """An empty Library is still a render that says what it is: the e2e harness
    polls `data-total-done` to know when the seeded albums have landed, so the
    attribute has to be there before there is anything to count."""
    r = client.get("/library")
    assert "No fully-tagged albums yet." in r.text
    assert 'data-total-done="0"' in r.text


def test_library_tile_is_a_link_to_the_album_page(client, cfg):
    """#129: a tile is an ordinary link, not a dialog trigger — so every click
    has a real URL that can be shared, bookmarked and gone back from."""
    from datetime import datetime

    d = _make_tagged_album(cfg, "Linked", mbid="abc-123", tagged_at=datetime.now(UTC), item_id=42)
    r = client.get("/library")
    assert f'href="/album/{_id_for(cfg, d)}"' in r.text
    # The heavy detail markup is still not inlined in the grid response.
    assert "musicbrainz.org/release/abc-123" not in r.text


@pytest.mark.parametrize(
    "url", [None, "https://www.qobuz.com/album/example", "https://x.bandcamp.com/album/example"]
)
@pytest.mark.parametrize(
    "age, expected",
    [
        (timedelta(0), True),
        (timedelta(days=7, seconds=-1), True),
        (timedelta(days=7), False),
        (timedelta(days=14), False),
        (timedelta(seconds=-1), False),
        (None, False),
    ],
)
def test_library_new_badge_uses_added_date_for_every_source(
    client, cfg, monkeypatch, url, age, expected
):
    """Recent additions count regardless of source; recent sync/tag dates do not."""
    from bs4 import BeautifulSoup

    now = datetime(2026, 10, 13, 12, tzinfo=UTC)
    clock = mock.Mock(wraps=datetime)
    clock.now.return_value = now
    monkeypatch.setattr("harmonist.web.main.datetime", clock)
    is_bandcamp = url is not None and "bandcamp.com" in url
    d = _make_tagged_album(
        cfg, "Recent", mbid="rel-recent", tagged_at=now, item_id=42 if is_bandcamp else None
    )
    existing = sc.read(d)
    assert existing is not None
    sc.write(
        d,
        replace(
            existing,
            store_url=url,
            added_at=now - age if age is not None else None,
            downloaded_at=now if is_bandcamp else None,
        ),
    )

    for route in ("/library", "/?tab=library"):
        response = client.get(route)
        assert response.status_code == 200
        tile = BeautifulSoup(response.text, "html.parser").find("a", id="lib-rel-recent")
        assert tile is not None
        assert (tile.find("span", string="New") is not None) is expected

        separator = "&" if "?" in route else "?"
        filtered = client.get(f"{route}{separator}filter=new")
        assert filtered.status_code == 200
        soup = BeautifulSoup(filtered.text, "html.parser")
        assert (soup.find("a", id="lib-rel-recent") is not None) is expected
        toggle = soup.select_one("#library-filter-new")
        assert toggle is not None and toggle["aria-pressed"] == "true"
        assert toggle.get_text(" ", strip=True) == f"✓ New {int(expected)}"
        assert not toggle.has_attr("disabled")


def test_library_detail_links_to_musicbrainz(client, cfg):
    from datetime import datetime

    d = _make_tagged_album(cfg, "Linked", mbid="abc-123", tagged_at=datetime.now(UTC), item_id=42)
    r = client.get(f"/album/{_id_for(cfg, d)}")
    assert "musicbrainz.org/release/abc-123" in r.text


def test_library_detail_shows_store_url_and_item_id(client, cfg):
    from datetime import datetime

    d = _make_tagged_album(cfg, "Linked", mbid="abc-123", tagged_at=datetime.now(UTC), item_id=42)
    r = client.get(f"/album/{_id_for(cfg, d)}")
    assert "x.bandcamp.com" in r.text
    assert "42" in r.text  # item_id


def test_album_page_format_row_says_what_the_format_actually_is(client, cfg):
    """#130: "ALAC" alone doesn't say whether the download is the quality the
    user paid for. The Format row carries the stream detail beside the codec."""
    import re
    from datetime import datetime

    d = _make_tagged_album(cfg, "Detailed", mbid="abc-123", tagged_at=datetime.now(UTC))
    r = client.get(f"/album/{_id_for(cfg, d)}")
    # The whole row, so the two halves are asserted together rather than as
    # substrings that could each be somewhere else on the page.
    row = re.search(r"<dt>Format</dt>\s*<dd>(.*?)</dd>", r.text, re.DOTALL)
    assert row is not None
    assert "ALAC" in row.group(1)  # the fixture is ALAC-encoded
    assert "44.1 kHz · 16 bit" in row.group(1)


def test_album_page_format_row_links_to_the_tracks_that_differ(client, cfg):
    """#720: locate differing formats beside their tracks via a compact link."""
    import re
    from datetime import datetime

    d = _make_mixed_format_album(cfg, "Patchy", mbid="abc-123", tagged_at=datetime.now(UTC))
    r = client.get(f"/album/{_id_for(cfg, d)}")
    row = re.search(r"<dt>Format</dt>\s*<dd>(.*?)</dd>", r.text, re.DOTALL)
    assert row is not None
    assert "Mixed" in row.group(1)  # unchanged: the album-level answer
    assert "1 track differs" in row.group(1)
    assert 'href="#album-tracks"' in row.group(1)


def test_album_page_format_row_has_no_pill_when_the_files_agree(client, cfg):
    """The ordinary album. Asserted because the pill IS rendered on the same row
    under different conditions, so its absence here is a live code path rather
    than a pinned diff.

    TWO tracks, and that is the whole test: a one-track album has nothing to
    disagree with, so it renders no pill whatever the consensus says, and
    asserting on it would pass with the condition inverted."""
    import re
    from datetime import datetime

    d = _make_tagged_album(cfg, "Uniform", mbid="abc-124", tagged_at=datetime.now(UTC))
    shutil.copy(d / "01 Track.m4a", d / "02 Track.m4a")
    r = client.get(f"/album/{_id_for(cfg, d)}")
    row = re.search(r"<dt>Format</dt>\s*<dd>(.*?)</dd>", r.text, re.DOTALL)
    assert row is not None
    assert "track differs" not in row.group(1)
    assert "tag-fields__odd" not in row.group(1)


def test_album_page_says_when_only_some_files_carry_the_mb_id(client, cfg):
    """#175: the Library tile has said "1/3 tagged" since #139, but the album page
    said nothing — and its Tracks section reports "All N tracks match MusicBrainz",
    because the MB Album Id is identity rather than a compared field, so a file
    missing it produces no finding there. The album is legitimately COMPLETE; that
    is exactly why it has to be said out loud."""
    from datetime import datetime

    d = _make_tagged_album(cfg, "Half", mbid="abc-123", tagged_at=datetime.now(UTC))
    shutil.copy(SINE_M4A, d / "02 Track.m4a")  # second file, no MB Album Id atom
    body = client.get(f"/album/{_id_for(cfg, d)}").text
    assert "MusicBrainz id on 1 of 2 tracks" in body


def test_album_page_stays_quiet_when_every_file_is_tagged(client, cfg):
    """The normal case must not grow a warning — `partial_tag_count` is None both
    when every file carries the id and when none does."""
    from datetime import datetime

    d = _make_tagged_album(cfg, "Whole", mbid="abc-123", tagged_at=datetime.now(UTC))
    assert "MusicBrainz id on" not in client.get(f"/album/{_id_for(cfg, d)}").text


def test_library_detail_omits_bandcamp_removal_controls(client, cfg):
    """#42 interim: the Bandcamp link-removal controls (× forget-URL and Unlink) are
    temporarily pulled — with no way to re-link a Library album, removing a link is a
    dead end. Even a linked album shows no removal control. (The /unlink endpoint
    still exists; only the UI is removed.)"""
    linked = _make_tagged_album(
        cfg, "IsLinked", mbid="rel-l", tagged_at=datetime.now(UTC), item_id=7
    )
    html = client.get(f"/album/{_id_for(cfg, linked)}").text
    assert "/unlink" not in html
    assert "forget_url" not in html


def test_unlink_reverts_complete_album_to_needs_sync(client, cfg):
    """Unlinking clears the purchase item_id (keeps tags + store_url), so the album
    reverts from Library/COMPLETE to NEEDS_SYNC and can be re-linked."""
    from datetime import datetime

    from harmonist import activity
    from harmonist.models import AlbumState
    from harmonist.scanner import scan

    d = _make_tagged_album(cfg, "Undo Me", mbid="rel-u", tagged_at=datetime.now(UTC), item_id=99)
    assert next(a for a in scan(cfg.paths.music_dir) if a.path == d).state == AlbumState.COMPLETE

    activity.clear()
    r = client.post(f"/library/{_id_for(cfg, d)}/unlink")
    assert r.status_code == 200
    loaded = sc.read(d)
    # Link cleared (an all-None bandcamp block is dropped on write).
    assert loaded.bandcamp is None or loaded.bandcamp.item_id is None
    assert loaded.store_url == "https://x.bandcamp.com/album/undo-me"  # kept
    assert next(a for a in scan(cfg.paths.music_dir) if a.path == d).state == AlbumState.NEEDS_SYNC
    # The outcome is in the feed; the purchase id it dropped is in the audit row
    # beneath it, where a structured value belongs (#342).
    assert any("Unlinked" in e.message for e in activity.recent(5))
    assert any(
        "item_id=99->None" in e.message for e in activity_store.recent(5, source=Source.AUDIT)
    )


def test_unlink_wrong_match_forgets_url_and_stays_in_library(client, cfg):
    """'Wrong match' unlink also drops the store_url, so the album stays a
    correctly-tagged Library album (COMPLETE) and no sync can re-link it — unlike a
    plain unlink, which keeps the (wrong) URL and would re-link on the next sync."""
    from datetime import datetime

    from harmonist.bandcamp_hook import survey_album_links
    from harmonist.models import AlbumState
    from harmonist.scanner import scan

    d = _make_tagged_album(cfg, "Wrong Link", mbid="rel-w", tagged_at=datetime.now(UTC), item_id=42)
    assert next(a for a in scan(cfg.paths.music_dir) if a.path == d).state == AlbumState.COMPLETE

    r = client.post(f"/library/{_id_for(cfg, d)}/unlink", data={"forget_url": "true"})
    assert r.status_code == 200
    loaded = sc.read(d)
    assert loaded.store_url is None  # URL forgotten
    assert loaded.bandcamp is None
    assert loaded.mb_release_id == "rel-w"  # still correctly tagged
    # Stays in the Library (not Needs Linking), and no sync will re-link it: with no
    # store_url it's invisible to both the slug matcher and adoption.
    assert next(a for a in scan(cfg.paths.music_dir) if a.path == d).state == AlbumState.COMPLETE
    by_slug, slugless, _ = survey_album_links(cfg.paths.music_dir)
    assert all(a.album_dir != d for a in slugless)
    assert all(a.album_dir != d for albums in by_slug.values() for a in albums)


def test_rematch_clears_mbid_and_demotes_to_needs_mbid(client, cfg):
    """Wrong MusicBrainz match → /rematch clears mb_release_id so the album
    derives back to Needs MBID, keeping the Bandcamp link and the on-disk tags
    intact for the user to re-pick + re-tag (#38)."""
    from harmonist.models import AlbumState
    from harmonist.scanner import scan

    d = _make_tagged_album(
        cfg, "Wrong MB", mbid="rel-wrong", tagged_at=datetime.now(UTC), item_id=7
    )
    assert next(a for a in scan(cfg.paths.music_dir) if a.path == d).state == AlbumState.COMPLETE
    # File carries the (wrong) MB Album Id before re-match.
    assert MP4(d / "01 Track.m4a")[ATOM_MB_ALBUM_ID][0].decode() == "rel-wrong"

    r = client.post(f"/library/{_id_for(cfg, d)}/rematch")
    assert r.status_code == 200
    assert "Needs MBID" in r.text

    loaded = sc.read(d)
    assert loaded.mb_release_id is None  # MB match cleared
    assert loaded.temp_uid is not None  # write() minted a local id (identity invariant)
    assert loaded.store_url is not None  # Bandcamp link kept — only MB was wrong
    assert loaded.bandcamp.item_id == 7
    # Non-destructive: the on-disk tag is untouched until the user re-tags.
    assert MP4(d / "01 Track.m4a")[ATOM_MB_ALBUM_ID][0].decode() == "rel-wrong"
    assert next(a for a in scan(cfg.paths.music_dir) if a.path == d).state == AlbumState.NEEDS_MBID


def test_rematch_drops_everything_describing_the_release(client, cfg):
    """A re-match un-names the release, so everything describing it goes (#166).

    There is no longer a track count among them: since #195 it is read from the
    files' own tags, so there is no stored copy that could outlive the release
    it described — the hazard this test was originally written about cannot
    recur, by construction.
    """
    d = _make_tagged_album(
        cfg, "Counted", mbid="rel-counted", tagged_at=datetime.now(UTC), item_id=7
    )

    client.post(f"/library/{_id_for(cfg, d)}/rematch")

    loaded = sc.read(d)
    assert loaded is not None
    assert loaded.mb_release_id is None
    assert loaded.tagged_at is None
    assert loaded.store_url is not None, "the store link is not a claim about the release"


def test_rematch_offers_no_suggestion_but_an_undo_does(client, cfg):
    """The one thing the two unlink paths must NOT share (#166).

    A re-match means the release was wrong, so putting it straight back as a
    suggestion would undo the user's own judgement. An undo means "put it back",
    so keeping it is the one-click way home.
    """
    d = _make_tagged_album(cfg, "NoSuggestion", mbid="rel-nosug", tagged_at=datetime.now(UTC))

    client.post(f"/library/{_id_for(cfg, d)}/rematch")

    loaded = sc.read(d)
    assert loaded is not None
    assert loaded.mb_match_candidate is None

    # The undo's side of the contract is covered by
    # test_undo_unlinks_the_album_and_keeps_its_release_as_a_suggestion.


def test_rematch_warns_when_no_mb_release(client, cfg):
    """/rematch on an album with no MB release is a no-op warning, not an error."""
    d = _make_album(cfg, "NoMB")  # NEW, no sidecar mb_release_id
    r = client.post(f"/library/{_id_for(cfg, d)}/rematch")
    assert r.status_code == 200
    assert "Nothing to re-match" in r.text


@pytest.mark.parametrize(
    ("endpoint", "verb"),
    [("rematch", "MB match cleared"), ("unlink", "Unlinked")],
)
def test_one_action_writes_one_activity_entry(client, cfg, endpoint, verb):
    """#342: an action that both records and flashes wrote the feed twice.

    `_flash_response` is the funnel for user actions — it writes the activity
    entry itself — so a handler calling `activity.record()` as well produced two
    entries for one press. The duplicate was also the worse of the pair: no
    `album_id`, so it linked to nothing and never joined the album's history,
    with the album's name inlined into the message instead (the #65 mistake).

    The old identifier the duplicate carried is not lost: `_audit_sidecar_change`
    diffs `mbid`/`item_id` as `old->new`, under the same `action_id`, which is
    what the last two assertions hold in place.
    """
    d = _make_tagged_album(
        cfg, f"Dup {endpoint}", mbid="rel-dup", tagged_at=datetime.now(UTC), item_id=7
    )
    aid = _id_for(cfg, d)
    activity_store.clear()

    r = client.post(f"/library/{aid}/{endpoint}")
    assert r.status_code == 200

    feed = activity_store.recent(50, source=Source.ACTIVITY)
    assert len(feed) == 1, f"one press, one entry — got {[e.message for e in feed]}"
    assert feed[0].message.startswith(verb)
    # It is the well-formed one: linked to the album, with the name in its own
    # column rather than inlined into the message.
    assert feed[0].album_id is not None
    assert "Dup" not in feed[0].message

    # The old identifier still survives, in the audit row beneath the same action.
    audit_rows = activity_store.recent(50, source=Source.AUDIT)
    dropped = "mbid=rel-dup->None" if endpoint == "rematch" else "item_id=7->None"
    assert any(dropped in e.message for e in audit_rows), [e.message for e in audit_rows]
    assert {e.action_id for e in audit_rows} == {feed[0].action_id}

    # Pressing it again is a no-op warning, not a second outcome: there is
    # nothing left to clear, and the guard is what keeps the action idempotent.
    r2 = client.post(f"/library/{aid}/{endpoint}")
    assert r2.status_code == 200
    assert "Nothing to" in r2.text
    again = activity_store.recent(50, source=Source.ACTIVITY)
    assert [e.message for e in again if e.message.startswith(verb)] == [feed[0].message]


def test_library_detail_wrong_match_controls_beside_badges(client, cfg):
    """The MB 'wrong match' re-pick (pencil → /rematch) sits beside the MusicBrainz
    badge (#38), where its placement says which badge it acts on."""
    d = _make_tagged_album(cfg, "Badges", mbid="rel-b", tagged_at=datetime.now(UTC), item_id=9)
    aid = _id_for(cfg, d)
    html = client.get(f"/album/{aid}").text
    assert f"/library/{aid}/rematch" in html  # MB re-pick control exists
    assert "Wrong MusicBrainz match" in html  # explanatory tooltip


def test_album_page_actions_navigate_after_success_not_onclick(client, cfg):
    """Regression for #40, now on the page instead of the dialog (#129): an
    action button whose side effect is to leave the page must run that side
    effect from hx-on::after-request — after htmx has done its confirm and its
    request — never from onclick. An onclick that navigates detaches the button
    before htmx's delegated handler runs, so the confirm never shows and the
    request never fires; the control silently does nothing but move you."""
    import re

    d = _make_tagged_album(cfg, "PageActs", mbid="rel-ma", tagged_at=datetime.now(UTC), item_id=5)
    html = client.get(f"/album/{_id_for(cfg, d)}").text
    assert "/rematch" in html  # the pencil sends the album out of the Library
    # No hx-post *action* button may use onclick to navigate.
    action_buttons = re.findall(r"<button[^>]*\shx-post[^>]*>", html)
    assert action_buttons
    assert all("onclick=" not in b for b in action_buttons)
    # The ones that navigate after acting use hx-on::after-request instead.
    assert any("hx-on::after-request" in b for b in action_buttons)


def test_the_album_page_offers_the_inbox_decisions_for_an_untagged_album(client, cfg):
    """#150's second half. An album still in the inbox has a page, and following
    a card's link to it used to strand the reader: the page could only look.

    Asserted through the assign form, which is what actually gets the album out
    of Needs MBID — its presence is the difference between a page you can act on
    and one you can only read.
    """
    d = _make_album(cfg, "Undecided")
    sc.write(d, Sidecar(store_url="https://x.bandcamp.com/album/undecided"))
    aid = _id_for(cfg, d)

    html = client.get(f"/album/{aid}").text

    assert 'id="album-inbox-actions"' in html
    assert f'hx-get="/review/{aid}"' in html


def test_a_page_that_cannot_re_tag_does_not_offer_to(client, cfg, monkeypatch):
    """The dead control #150 found. Re-tag posts to a route that needs a
    MusicBrainz release id, and an album in Needs MBID has none by definition —
    but the panel offered it anyway, styled as the primary action, on a page
    reachable from every inbox card.

    Both halves asserted together, because an absence is only worth checking
    where a live path produces the thing: the tagged album below is that path.
    """
    untagged = _make_album(cfg, "NoRelease")
    sc.write(untagged, Sidecar(store_url="https://x.bandcamp.com/album/norelease"))
    untagged_id = _id_for(cfg, untagged)
    tagged = _make_tagged_album(cfg, "HasRelease", mbid="rel-ok", tagged_at=datetime.now(UTC))
    tagged_id = _id_for(cfg, tagged)
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda mbid: _release_for_match(mbid, n_tracks=1)
    )

    # Against /compare, because #366 moved the button into the update section
    # that fetch fills. The untagged album is asserted through the same route,
    # so the absence is measured where the presence would be.
    assert f'hx-post="/retag/{untagged_id}"' not in client.get(f"/album/{untagged_id}").text
    assert f'hx-post="/retag/{tagged_id}"' in client.get(f"/library/{tagged_id}/compare").text


def test_an_inbox_card_links_to_the_album_it_is_about(client, cfg):
    """#150's first half. The cards linked out to MusicBrainz, to Picard and to
    Bandcamp — everywhere except the album they concern.

    Against /tasks, not /: the index ships a shell and pulls the cards into it,
    so the card markup is never in the page's own response."""
    d = _make_album(cfg, "Linkable")
    aid = _id_for(cfg, d)

    assert f'href="/album/{aid}"' in client.get("/tasks").text


def test_an_action_rendered_on_the_album_page_re_renders_it(client, cfg):
    """The shared form tells the handler whether to redirect the album page or
    let the Inbox refresh around the changed card (#150, #743)."""
    from bs4 import BeautifulSoup

    d = _make_album(cfg, "Reloader")
    sc.write(d, Sidecar(store_url="https://x.bandcamp.com/album/reloader"))
    aid = _id_for(cfg, d)

    for url, expected in ((f"/album/{aid}", "true"), ("/tasks", "false")):
        soup = BeautifulSoup(client.get(url).text, "html.parser")
        form = soup.select_one(f'form[hx-get="/review/{aid}"]')
        assert form is not None
        field = form.select_one('[name="on_album_page"]')
        assert field is not None and field["value"] == expected


# ---------- retag / forget ----------


def test_retag_re_runs_tagger(client, cfg, monkeypatch):
    from datetime import datetime

    d = _make_tagged_album(
        cfg, "ToRetag", mbid="rel-1", tagged_at=datetime(2026, 1, 1, tzinfo=UTC), item_id=1
    )
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release",
        lambda mbid: _release_for_match(mbid, n_tracks=1),
    )
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)

    aid = _id_for(cfg, d)
    r = client.post(f"/retag/{aid}")
    finish_writes(client.app)
    assert r.status_code == 200
    assert "album-write-accepted" in r.headers["HX-Trigger"]
    assert "Re-tagged" in finished_message()
    # tagged_at should be refreshed
    loaded = sc.read(d)
    assert loaded is not None
    assert loaded.tagged_at is not None
    assert loaded.tagged_at > datetime(2026, 1, 1, tzinfo=UTC)


def test_retag_proceeds_when_the_cover_art_archive_is_unreachable(client, cfg, monkeypatch):
    """#458: a CAA outage abandoned the whole tagging run — "Re-tag failed", no
    tags written — for work that never needed the archive to answer. Design
    §"Cover art (mandatory)" already settled it: with no cover available the
    album is tagged anyway, without one."""
    from datetime import datetime

    from harmonist.cover_art import CoverArtError

    d = _make_tagged_album(
        cfg, "CaaDown", mbid="rel-1", tagged_at=datetime(2026, 1, 1, tzinfo=UTC), item_id=1
    )
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release",
        lambda mbid: _release_for_match(mbid, n_tracks=1),
    )

    def down(*a, **kw):
        raise CoverArtError("CAA returned status 503 for https://coverartarchive.org/…/front")

    monkeypatch.setattr("harmonist.cover_art.front_image", down)

    r = client.post(f"/retag/{_id_for(cfg, d)}")
    finish_writes(client.app)
    assert r.status_code == 200
    assert "Re-tag failed" not in r.text
    # The tags are the point: the run has to have actually happened, not merely
    # to have reported success.
    loaded = sc.read(d)
    assert loaded is not None
    assert loaded.tagged_at is not None
    assert loaded.tagged_at > datetime(2026, 1, 1, tzinfo=UTC)
    # Degraded VISIBLY: the album is now tagged without the cover it should
    # have, and the only way anyone finds that out is this line. Succeeding
    # quietly here would trade a loud wrong outcome for a silent one.
    #
    # Exactly ONE line, though (#461). `_ActivityLogHandler` mirrors every
    # WARNING+ record on the `harmonist` logger into the feed, so the deliberate
    # entry used to arrive beside an automatic copy of the `log.exception` —
    # carrying a raw absolute path and no album, which is the one of the two a
    # reader would have found least useful.
    unavailable = [e for e in activity.recent(20) if "Archive unavailable" in e.message]
    assert len(unavailable) == 1, [e.message for e in unavailable]
    assert unavailable[0].level == "warning"
    assert unavailable[0].album_id, "attributed, so it reaches the album's History"
    # …and named, since the feed's album column is drawn from the label alone
    # (#658): the name the tagging itself is recorded under.
    from harmonist import tagger as tagger_mod

    assert unavailable[0].album_label == tagger_mod.album_label(
        _release_for_match("rel-1", n_tracks=1), d
    )


def test_retagging_with_the_archive_down_stays_a_no_op_the_second_time(client, cfg, monkeypatch):
    """The degraded path has to be idempotent like the healthy one. Tagging
    without a cover must not make the files look different on every attempt —
    a re-tag that finds nothing changed writes nothing, CAA reachable or not."""
    from datetime import datetime

    from harmonist.activity_store import Source
    from harmonist.cover_art import CoverArtError

    d = _make_tagged_album(
        cfg, "CaaDownTwice", mbid="rel-1", tagged_at=datetime(2026, 1, 1, tzinfo=UTC), item_id=1
    )
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release",
        lambda mbid: _release_for_match(mbid, n_tracks=1),
    )

    def down(*a, **kw):
        raise CoverArtError("CAA returned status 503")

    monkeypatch.setattr("harmonist.cover_art.front_image", down)

    def track_writes() -> int:
        return len(
            [e for e in activity_store.recent(200, source=Source.AUDIT) if "tag.track" in e.message]
        )

    aid = _id_for(cfg, d)
    assert client.post(f"/retag/{aid}").status_code == 200
    finish_writes(client.app)
    after_first = track_writes()
    assert client.post(f"/retag/{aid}").status_code == 200
    finish_writes(client.app)
    assert track_writes() == after_first


def test_retag_works_on_an_album_confirmed_as_incomplete(client, cfg, monkeypatch):
    """#133: the tagger refuses file_count < track_count unless told the album is
    knowingly incomplete. /retag never told it, so re-tagging failed for exactly
    the albums a MusicBrainz correction is most likely to affect."""
    # One file on disk, and the file's own tags say the release has four tracks.
    d = _make_incomplete_album(
        cfg, "Partial", mbid="rel-part", tagged_at=datetime.now(UTC), expected=4
    )
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda mbid: _release_for_match(mbid, n_tracks=4)
    )
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)

    r = client.post(f"/retag/{_id_for(cfg, d)}")
    finish_writes(client.app)
    assert r.status_code == 200
    assert "Re-tagged" in finished_message()
    assert "Re-tag failed" not in finished_message()


def test_retag_still_refuses_an_unconfirmed_short_album(client, cfg, monkeypatch):
    """The control: an album not already known to be short must still not be
    tagged short, or the guard against tagging a partial download by accident is
    gone. Its files carry no totals, so it derives COMPLETE and
    /retag passes `incomplete=False`.

    Since #252 the refusal is a question rather than an error, so what's asserted
    is that nothing was written — the flash wording is the next test's subject."""
    tagged = datetime(2026, 1, 1, tzinfo=UTC)
    d = _make_tagged_album(cfg, "Unconfirmed", mbid="rel-unc", tagged_at=tagged)
    sc.write(d, Sidecar(mb_release_id="rel-unc", tagged_at=tagged))  # no expectation
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda mbid: _release_for_match(mbid, n_tracks=4)
    )
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)

    r = client.post(f"/retag/{_id_for(cfg, d)}")
    finish_writes(client.app)
    assert "Re-tagged" not in r.text
    after = sc.read(d)
    assert after is not None and after.tagged_at == tagged, "the files were left alone"


@pytest.mark.parametrize(
    "request_data",
    [
        {},
        {"accept_short": "true"},
        {"include_artwork": "false"},
        {"art_plan": "a" * 64, "artwork_scope": "all", "include_artwork": "true", "use": "archive"},
    ],
)
def test_grown_tracklist_routes_every_apply_choice_into_review(
    client, cfg, monkeypatch, request_data
):
    """Count/metadata changes cannot be accepted through an artwork or shortfall override."""
    from harmonist import album_files
    from test.helpers import write_track_totals

    tagged = datetime(2026, 1, 1, tzinfo=UTC)
    d = _make_tagged_album(cfg, "Grown", mbid="rel-grown", tagged_at=tagged)
    write_track_totals(d, track_total=1)
    calls = []

    def fetch(mbid):
        calls.append(mbid)
        return _release_for_match(mbid, n_tracks=3)

    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", fetch)

    def no_artwork(*args, **kwargs):
        raise AssertionError("refused update fetched artwork")

    monkeypatch.setattr("harmonist.cover_art.front_image", no_artwork)
    aid = _id_for(cfg, d)
    files = album_files.audio_files(d)
    before = [f.read_bytes() for f in files]
    r = client.post(f"/retag/{aid}", data=request_data)
    finish_writes(client.app)
    assert r.status_code == 200
    assert r.headers["HX-Redirect"] == f"/album/{aid}?edit_assignments=true#album-tracks"
    editor = client.get(f"/assignments/{aid}?album_tracks=true&on_album_page=true")
    assert "Apply assignments" in editor.text
    assert calls == ["rel-grown"], "entering the editor reuses the refused update's release"
    assert [f.read_bytes() for f in files] == before
    assert sc.read(d).tagged_at == tagged


def test_retag_reports_extra_files_as_a_failure_with_no_way_out(client, cfg, monkeypatch):
    """The mismatch #252 does NOT turn into a decision: more files on disk than
    the release has tracks is refused by the tagger in both modes,
    so incomplete mode would not help and must not be offered."""
    d = _make_tagged_album(cfg, "Extra", mbid="rel-extra", tagged_at=datetime.now(UTC))
    shutil.copy(SINE_M4A, d / "02 Track.m4a")
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda mbid: _release_for_match(mbid, n_tracks=1)
    )
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)

    r = client.post(f"/retag/{_id_for(cfg, d)}")
    finish_writes(client.app)
    assert "Re-tag failed" in r.text
    assert "accept_short" not in r.text


def test_album_action_records_activity_against_that_album(client, cfg, monkeypatch):
    """End-to-end for #33: a per-album action tags its activity entry with the
    album's id, so the album's history is queryable (and other albums' events
    aren't mixed in)."""
    from harmonist import activity_store

    d = _make_tagged_album(
        cfg, "Historied", mbid="rel-hist", tagged_at=datetime.now(UTC), item_id=3
    )
    aid = _id_for(cfg, d)
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda mbid: _release_for_match(mbid, n_tracks=1)
    )
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)
    activity_store.clear()

    r = client.post(f"/retag/{aid}")
    finish_writes(client.app)
    assert r.status_code == 200

    mine = activity_store.recent(album_id=aid)
    assert any("Re-tagged" in e.message for e in mine)
    # Nothing recorded against this album belongs to another one.
    assert all(e.album_id == aid for e in mine)


def test_activity_recent_carries_album_id(cfg):
    """#65: the stored album_id must survive the store → Event conversion, or the
    feed template can't link the entry no matter what the DB holds."""
    from harmonist import activity

    activity.clear()
    activity.record("Tagged something", album_id="rel-xyz", album_label="BoC — Geogaddi")
    activity.record("Something general")

    events = {e.message: (e.album_id, e.album_label) for e in activity.recent(10)}
    assert events["Tagged something"] == ("rel-xyz", "BoC — Geogaddi")
    assert events["Something general"] == (None, None)


def test_activity_feed_links_entries_with_an_album(client, cfg):
    """An entry tied to an album renders a real deep link; one without stays
    plain text (nothing to point at)."""
    from harmonist import activity

    activity.clear()
    activity.record("Unlinked", album_id="rel-geo", album_label="BoC — Geogaddi")
    activity.record("Sync finished")

    body = client.get("/activity").text
    # Only the album NAME is the link — the message stays plain text beside it.
    assert ">BoC — Geogaddi</a>" in body
    assert 'href="/album/rel-geo"' in body
    assert "Unlinked" in body
    # The untied entry is present but carries no album column at all.
    assert "Sync finished" in body
    assert 'href="/album/None"' not in body


def test_status_bar_payload_carries_the_album_name(client, cfg, monkeypatch):
    """#68: the status bar has no album column, so the album name must ride in
    the harmonist-status payload — otherwise it just says "Tagged" with no clue
    which album. Carried as its own field, NOT folded into `details` (that would
    duplicate it in the feed, which is what #65 got wrong)."""
    import json as _json

    d = _make_tagged_album(cfg, "BarNamed", mbid="rel-bar", tagged_at=datetime.now(UTC), item_id=11)
    aid = _id_for(cfg, d)
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda mbid: _release_for_match(mbid, n_tracks=1)
    )
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)

    r = client.post(f"/retag/{aid}")
    finish_writes(client.app)
    payload = _json.loads(r.headers["HX-Trigger"])["harmonist-status"]
    assert "BarNamed" in payload["album"]
    # ...and it is NOT smuggled into details (the feed renders that verbatim).
    assert "BarNamed" not in (payload["details"] or "")


def test_activity_feed_puts_album_before_message(client, cfg):
    """#68: album name leads, message follows — one left-aligned run. The old
    right-aligned column flung them to opposite edges on a wide window."""
    from harmonist import activity

    activity.clear()
    activity.record("Unlinked now", album_id="rel-x", album_label="The Thamesmen — Gimme")

    body = client.get("/activity").text
    # Single entry, so these are unambiguous positions within the one row.
    assert body.index("The Thamesmen — Gimme") < body.index("Unlinked now")


# ---------- The feed poll must not re-send an unchanged feed (#118) ----------


def _feed_version(html: str) -> str:
    m = re.search(r'id="feed-version" data-version="([^"]*)"', html)
    assert m is not None, "no feed-version element — the poll can never match"
    return m.group(1)


def test_an_unchanged_feed_answers_204_and_sends_no_body(client, cfg):
    """The feed polls every 2s. Re-sending every entry each time put 154 KB on
    the wire for a panel that usually hasn't changed, and kept it dimmed by the
    in-flight style for most of the interval (#118). 204 is htmx's documented
    "do not swap"."""
    from harmonist import activity

    activity.clear()
    activity.record("something happened")

    first = client.get("/activity")
    assert first.status_code == 200
    have = _feed_version(first.text)

    again = client.get("/activity", params={"have": have})
    assert again.status_code == 204
    assert again.content == b""


def test_a_new_event_makes_the_feed_answer_200_again(client, cfg):
    """The control: 204 must mean "nothing changed", not "always 204". Without
    this the feed would freeze on whatever it last showed."""
    from harmonist import activity

    activity.clear()
    activity.record("first")
    have = _feed_version(client.get("/activity").text)
    assert client.get("/activity", params={"have": have}).status_code == 204

    activity.record("second")
    r = client.get("/activity", params={"have": have})
    assert r.status_code == 200
    assert "second" in r.text


def test_toggling_technical_detail_is_not_mistaken_for_no_change(client, cfg):
    """The params are part of the version, so a client holding the plain-feed
    token can't be answered 204 when it asks for the audit view."""
    from harmonist import activity, audit

    activity.clear()
    activity.record("visible")
    audit.record("sidecar.update", mbid="a->b")

    have = _feed_version(client.get("/activity").text)
    r = client.get("/activity", params={"have": have, "audit": 1})
    assert r.status_code == 200
    assert "sidecar.update" in r.text


def test_an_unreadable_store_still_carries_a_version(client, broken_store):
    """Otherwise the poll sends an empty `have`, never matches, and re-renders
    the unavailable notice every 2s forever."""
    r = client.get("/activity")
    assert r.status_code == 200
    assert 'id="feed-version"' in r.text


def test_audit_detail_is_capped_but_reports_the_true_total(client, cfg):
    """One action can produce hundreds of rows — the first scan of a large
    library records every album. Rendering them all is what made the payload
    150 KB; the summary still shows the real count (#118)."""
    from harmonist import activity, activity_store, audit
    from harmonist.web.main import AUDIT_DETAIL_LIMIT

    activity.clear()
    n = AUDIT_DETAIL_LIMIT + 15
    with activity_store.action():
        activity.record("Started tracking lots")
        for i in range(n):
            audit.record("album.discovered", album=f"Artist {i}/Album {i}")

    body = client.get("/activity", params={"audit": 1}).text
    assert body.count("album.discovered") == AUDIT_DETAIL_LIMIT
    # The overflow line names the true total, not just what was shown.
    assert f"…and {n - AUDIT_DETAIL_LIMIT} more of {n}" in body


def test_activity_shows_album_label_even_when_link_is_dead(client, cfg):
    """The label is stored with the event, so an entry stays readable after its
    album is gone — the reason we persist it rather than resolving live."""
    from harmonist import activity

    activity.clear()
    activity.record("Tagged", album_id=None, album_label="Departed — Album")

    body = client.get("/activity").text
    assert "Departed — Album" in body  # still named...
    assert 'href="/album/' not in body  # ...but not a link


def test_a_cover_created_by_a_first_tagging_reaches_the_albums_history(client, cfg, monkeypatch):
    """#456, end to end and in the order it really happens.

    The cover is created by the same tagging that renames the album (#469), and
    its record is written under the id the album had when that tagging started —
    the temp_uid — while the album answers to the MBID by the time anyone looks.
    Both halves have to hold for the user to find it: the record must carry an
    id at all, and the alias chain must carry that id forward.

    The identity genuinely moves here — asserted, because a fixture whose id
    never changed would pass this with the fix reverted, which is exactly how
    #65's first regression test managed to prove nothing.

    Creating the folder cover is opted into (#516): the setting ships `never`,
    and this test is about where the record of a created cover LANDS, not about
    whether one is created.
    """
    from harmonist import cover_art

    client.app.state.cfg.tagging.folder_cover = artwork.FolderCoverPolicy.IF_MISSING
    d = _make_album(cfg, "CoverThenTag")
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/cover-then-tag",
            mb_match_candidate=MatchCandidate(
                mb_release_id="rel-cover", confidence="exact", file_count=1, track_count=1
            ),
        ),
    )
    old_id = _id_for(cfg, d)
    activity_store.clear()

    # The archive has a cover for the release, and the album has no folder
    # cover — so the tagging creates one, under whatever the album is called
    # at the moment it starts.
    image = _png(51)
    cover_art.configure_cache(cfg.paths.config_dir / "caa")
    cover_art.cache_image("rel-cover", image, "image/png")
    activity_store.store_cover_art(
        "rel-cover",
        activity_store.CachedCoverArt(
            fetched_at=datetime.now(UTC), image_url="https://example.com/cover.png"
        ),
    )
    assert not (d / "cover.jpg").exists()

    # Confirming tags it: temp_uid is dropped for the MBID and the old id dies.
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda mbid: _release_for_match(mbid, n_tracks=1)
    )
    _, _, fields = _review_with_artwork(client, old_id)
    fields["include_artwork"] = "true"
    assert client.post(f"/confirm/{old_id}", data=fields).status_code == 200
    finish_writes(client.app)
    assert (d / "cover.png").read_bytes() == image
    new_id = _id_for(cfg, d)
    assert new_id != old_id, "the identity has to move, or this proves nothing"

    history = [e.message for e in activity_store.album_history(new_id)]
    assert [m for m in history if m.startswith("cover.write")], history


def test_a_tagging_creates_no_folder_cover_under_the_shipped_default(client, cfg, monkeypatch):
    """#516, through the whole stack and on the DEFAULT config.

    The same album and the same confirmation as the test above, with the one
    difference being the setting nobody touched — which is the point: the
    policy is read off `app.state.cfg` at the moment the plan is built, and a
    seam that dropped it would write this file while every test of `artwork.plan`
    stayed green. `cover.png` not existing is the whole assertion.

    The album is still TAGGED. The dogfood complaint was that a missing folder
    cover made an album look like outstanding work, not that such albums should
    stop being taggable.
    """
    from harmonist import cover_art

    assert cfg.tagging.folder_cover is artwork.FolderCoverPolicy.NEVER, "the shipped default"

    d = _make_album(cfg, "NoCoverWanted")
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/no-cover-wanted",
            mb_match_candidate=MatchCandidate(
                mb_release_id="rel-nocover", confidence="exact", file_count=1, track_count=1
            ),
        ),
    )
    album_id = _id_for(cfg, d)
    activity_store.clear()

    # The archive HAS a cover for this release, so the only thing standing
    # between it and the folder is the setting.
    cover_art.configure_cache(cfg.paths.config_dir / "caa")
    cover_art.cache_image("rel-nocover", _png(51), "image/png")
    activity_store.store_cover_art(
        "rel-nocover",
        activity_store.CachedCoverArt(
            fetched_at=datetime.now(UTC), image_url="https://example.com/cover.png"
        ),
    )

    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda mbid: _release_for_match(mbid, n_tracks=1)
    )
    _, _, fields = _review_with_artwork(client, album_id)
    fields["include_artwork"] = "true"
    assert client.post(f"/confirm/{album_id}", data=fields).status_code == 200
    finish_writes(client.app)

    assert not (d / "cover.png").exists()
    assert not (d / "cover.jpg").exists()
    new_id = _id_for(cfg, d)
    assert sc.read(d).mb_release_id == "rel-nocover", "tagged all the same"
    history = [e.message for e in activity_store.album_history(new_id)]
    assert not [m for m in history if m.startswith("cover.write")], history


def test_the_album_page_stops_offering_a_folder_cover_when_the_setting_is_turned_down(
    client, cfg, monkeypatch
):
    """The setting says it applies without a restart, so the next page drawn has
    to be under the new policy — the album page reads it per request rather than
    off the config `create_app` was handed (#516)."""
    from harmonist import cover_art

    client.app.state.cfg.tagging.folder_cover = artwork.FolderCoverPolicy.IF_MISSING
    d = _make_album(cfg, "CoverOffered")
    sc.write(d, Sidecar(store_url="https://x.bandcamp.com/album/co", mb_release_id="rel-offered"))
    album_id = _id_for(cfg, d)
    cover_art.configure_cache(cfg.paths.config_dir / "caa")
    cover_art.cache_image("rel-offered", _png(52), "image/png")
    activity_store.store_cover_art(
        "rel-offered",
        activity_store.CachedCoverArt(
            fetched_at=datetime.now(UTC), image_url="https://example.com/cover.png"
        ),
    )

    offered = client.get(f"/album/{album_id}/artwork").text
    assert "cover.png" in offered

    client.app.state.cfg.tagging.folder_cover = artwork.FolderCoverPolicy.NEVER
    assert "cover.png" not in client.get(f"/album/{album_id}/artwork").text


def test_album_page_shows_history_from_before_the_album_was_re_identified(client, cfg):
    """#103's reason for existing, and the consumer the alias table (#73) was
    built for: an album's records are spread across every id it has ever had.
    Tagging replaces the sidecar's temp_uid with the MBID, so querying the
    current id alone silently drops everything from before — the records most
    likely to explain how the album got into its current state."""
    from harmonist import activity, activity_store

    d = _make_album(cfg, "Historied")
    sc.write(d, Sidecar(store_url="https://x.bandcamp.com/album/h"))
    old_id = _id_for(cfg, d)
    activity_store.clear()
    activity.record("Discovered", album_id=old_id, album_label="Artist — Historied")

    # Tag it: identity moves to the MBID, and the alias is recorded.
    sc.write(d, Sidecar(store_url="https://x.bandcamp.com/album/h", mb_release_id="rel-hist"))
    new_id = _id_for(cfg, d)
    assert new_id != old_id
    activity.record("Tagged", album_id=new_id, album_label="Artist — Historied")

    body = client.get(f"/album/{new_id}").text
    assert "Tagged" in body
    assert "Discovered" in body, "history stopped at the last re-identification"

    # The naive query — current id only — would have missed it entirely.
    naive = [e.message for e in activity_store.recent(50, album_id=new_id)]
    assert "Discovered" not in naive
    assert "Discovered" in [e.message for e in activity_store.album_history(new_id)]


def test_album_page_shows_what_a_tagging_changed_under_its_activity_entry(client, cfg):
    """#86: the per-field record, rendered field-first under the tagging's
    user-facing entry rather than under any one file's audit line."""
    from harmonist import activity, activity_store, audit

    d = _make_album(cfg, "Changed")
    sc.write(d, Sidecar(store_url="https://x.bandcamp.com/album/c", mb_release_id="rel-chg"))
    album_id = _id_for(cfg, d)
    activity_store.clear()

    with activity_store.action():
        activity.record("Re-tagged", album_id=album_id, album_label="Artist — Changed")
        for i, name in enumerate(("01 a.m4a", "02 b.m4a"), start=1):
            event_id = audit.record("tag.track", album_id=album_id, file=name)
            assert event_id is not None
            activity_store.record_tag_changes(
                event_id,
                file=name,
                changes={
                    "label": [None, "Warp Records"],
                    "artist": ["Boards Of Canada", "Boards of Canada"],
                    "mb_track_id": [None, f"rec-{i}"],
                },
                position=str(i),
            )

    body = client.get(f"/album/{album_id}").text

    assert "Warp Records" in body
    # The capitalisation fix is marked in place, so the value is SPLIT around
    # the changed character — `Boards <em class="diff-run">o</em>f Canada`. The
    # whole string deliberately doesn't appear; that's the emphasis working.
    assert "diff-run" in body
    assert "f Canada" in body
    # Album-scoped and track-scoped changes are annotated differently — the
    # #149 split made visible.
    assert "album" in body and "all tracks" in body
    # A field that differs per track lists each track's value under its own row
    # (#820), rather than passing track 1's off as the album's (#185).
    lines = _track_lines(body, "Recording")
    assert [(n, 'title="rec-1"' in v or 'title="rec-2"' in v) for n, v in lines] == [
        ("1", True),
        ("2", True),
    ]

    # Anchored to the activity entry, so it renders ONCE, not once per file.
    assert body.count('class="tag-changes"') == 1


def _track_lines(body: str, label: str) -> list[tuple[str, str]]:
    """The per-track lines under one field's row of a change list, as (position,
    value markup), in the order shown — lines folded behind "and N more" too."""
    dd = re.search(rf"<dt>{label}</dt>\s*<dd>(.*?)</dd>", body, re.DOTALL)
    assert dd is not None, f"no {label} row"
    return re.findall(
        r'<li class="tag-changes__line"><span class="tag-changes__num"[^>]*>([^<]*)</span>(.*?)</li>',
        dd.group(1),
        re.DOTALL,
    )


def _record_tagging(album_id: str, per_file: Sequence[dict[str, list[Any]]]) -> None:
    """One tagging of `album_id`, writing `per_file[i]` for track i + 1."""
    from harmonist import audit

    with activity_store.action():
        activity.record("Re-tagged", album_id=album_id, album_label="Artist — Tracks")
        for i, changes in enumerate(per_file, start=1):
            name = f"{i:02d} t.m4a"
            event_id = audit.record("tag.track", album_id=album_id, file=name)
            assert event_id is not None
            activity_store.record_tag_changes(event_id, file=name, changes=changes, position=str(i))


def test_a_long_per_track_change_shows_a_few_lines_and_folds_the_rest(client, cfg):
    """#820: eight mix names arriving on a compilation. The first lines show
    where the values would be; the rest sit behind "and N more tracks" on that
    row, so the list's height stays bounded by its fields, not its tracks."""
    d = _make_album(cfg, "Tracks")
    sc.write(d, Sidecar(store_url="https://x.bandcamp.com/album/t", mb_release_id="rel-trk"))
    album_id = _id_for(cfg, d)
    activity_store.clear()
    _record_tagging(
        album_id,
        [
            {"title": [f"Song {i}", f"Song {i} (mix)"]}
            | ({"artist": [f"A{i}", f"B{i}"]} if i <= 4 else {})
            for i in range(1, 6)
        ],
    )

    body = client.get(f"/album/{album_id}").text

    # One line over the cap shows them all: "and 1 more track" would cost the
    # line the track itself takes.
    artist = re.search(r"<dt>Artist</dt>\s*<dd>(.*?)</dd>", body, re.DOTALL)
    assert artist is not None
    assert artist.group(1).count('class="tag-changes__line"') == 4
    assert "<details" not in artist.group(1)

    lines = _track_lines(body, "Title")
    assert [n for n, _ in lines] == ["1", "2", "3", "4", "5"]
    # Each line marks what changed within it, as a uniform row's pair does.
    assert all('<em class="diff-run"> (mix)</em>' in v for _, v in lines)
    dd = re.search(r"<dt>Title</dt>\s*<dd>(.*?)</dd>", body, re.DOTALL)
    assert dd is not None
    shown, _, folded = dd.group(1).partition('<details class="tag-changes__more">')
    assert shown.count('class="tag-changes__line"') == 3
    assert "<summary>and 2 more tracks</summary>" in folded
    assert folded.count('class="tag-changes__line"') == 2


def test_added_tags_render_without_a_before_arrow(client, cfg):
    """#159: a field with nothing before it shows only what was written.

    The fixture changes three fields — two additions (`label`, `mb_track_id`)
    and one replacement (`artist`) — so exactly one arrow should survive. On a
    FIRST tagging every row is an addition, which is what made the old "— →"
    prefix two columns of chrome on the whole list.
    """
    from harmonist import activity, activity_store, audit

    d = _make_album(cfg, "Added")
    sc.write(d, Sidecar(store_url="https://x.bandcamp.com/album/a", mb_release_id="rel-add"))
    album_id = _id_for(cfg, d)
    activity_store.clear()

    with activity_store.action():
        activity.record("Re-tagged", album_id=album_id, album_label="Artist — Added")
        event_id = audit.record("tag.track", album_id=album_id, file="01 a.m4a")
        assert event_id is not None
        activity_store.record_tag_changes(
            event_id,
            file="01 a.m4a",
            changes={
                "label": [None, "Warp Records"],
                "artist": ["Boards Of Canada", "Boards of Canada"],
                "mb_track_id": [None, "rec-1"],
            },
            position="1",
        )

    body = client.get(f"/album/{album_id}").text

    assert body.count("tag-changes__arrow") == 1, "only the replacement keeps its arrow"
    assert "Warp Records" in body, "the added value is still shown"
    # The em-dash standing in for "absent" is gone from the change rows.
    assert 'class="tag-changes__absent" title="Not present before this tagging"' not in body


def test_removed_tags_keep_their_arrow(client, cfg):
    """A removal has to say what went, so it keeps both sides (#159)."""
    from harmonist import activity, activity_store, audit

    d = _make_album(cfg, "Removed")
    sc.write(d, Sidecar(store_url="https://x.bandcamp.com/album/r", mb_release_id="rel-rem"))
    album_id = _id_for(cfg, d)
    activity_store.clear()

    with activity_store.action():
        activity.record("Re-tagged", album_id=album_id, album_label="Artist — Removed")
        event_id = audit.record("tag.track", album_id=album_id, file="01 a.m4a")
        assert event_id is not None
        activity_store.record_tag_changes(
            event_id, file="01 a.m4a", changes={"label": ["Warp Records", None]}, position="1"
        )

    body = client.get(f"/album/{album_id}").text

    assert body.count("tag-changes__arrow") == 1
    assert "Warp Records" in body
    assert "removed" in body


def test_album_page_shows_no_change_detail_when_a_tagging_changed_nothing(client, cfg):
    """A re-tag that found MusicBrainz unchanged writes no detail, so the page
    shows the audit line and nothing else. #32 will run one of these nightly."""
    from harmonist import activity, activity_store, audit

    d = _make_album(cfg, "Unchanged")
    sc.write(d, Sidecar(store_url="https://x.bandcamp.com/album/u", mb_release_id="rel-unc"))
    album_id = _id_for(cfg, d)
    activity_store.clear()
    with activity_store.action():
        activity.record("Re-tagged", album_id=album_id, album_label="Artist — Unchanged")
        audit.record("tag.track", album_id=album_id, file="01 a.m4a")

    body = client.get(f"/album/{album_id}").text

    assert "Re-tagged" in body
    assert 'class="tag-changes"' not in body


def _tagging_with_artwork_change(cfg, name, *, keep_image=True):
    """An album with one recorded tagging that replaced its artwork, and the
    old image in the store (unless `keep_image` says otherwise)."""
    from harmonist import activity_store, artwork_store, audit, formats
    from harmonist.formats.types import TagSet

    d = _make_album(cfg, name)
    # A release id per album: the album id derives from it, so sharing one would
    # make two albums the same album and their histories indistinguishable.
    sc.write(
        d, Sidecar(store_url=f"https://x.bandcamp.com/album/{name}", mb_release_id=f"rel-{name}")
    )
    album_id = _id_for(cfg, d)

    # Unique per album: the store is content-addressed, so an identical image
    # from another album's setup would satisfy this one's lookup and the
    # "evicted" case could never be reproduced.
    old = b"\xff\xd8\xff" + f"OLD-{name}".encode() * 20
    files = sorted(p for p in d.iterdir() if formats.is_supported(p))
    for i, path in enumerate(files):
        formats.write_tags(
            path,
            TagSet(
                mb_album_id=f"rel-{name}",
                album=name,
                album_artist="A",
                title="T",
                artist="A",
                track_num=i + 1,
                track_total=len(files),
            ),
            b"\xff\xd8\xff" + b"NEW" * 60,
        )
    was = artwork_store.digest(old)
    if keep_image:
        keep_one(old, mime="image/jpeg")

    with activity_store.action():
        from harmonist import activity

        activity.record("Re-tagged", album_id=album_id, album_label=f"Artist — {name}")
        for path in files:
            event_id = audit.record("tag.track", album_id=album_id, file=path.name)
            assert event_id is not None
            activity_store.record_tag_changes(
                event_id,
                file=path.name,
                changes={"artwork": [was, artwork_store.digest(b"\xff\xd8\xff" + b"NEW" * 60)]},
            )
    anchor = next(e.id for e in activity_store.album_history(album_id) if e.message == "Re-tagged")
    return album_id, d, anchor, old


def test_undo_restores_the_artwork_a_tagging_replaced(client, cfg, tmp_path):
    from harmonist import artwork_store, formats

    artwork_store.configure(tmp_path / "artwork")
    album_id, d, anchor, old = _tagging_with_artwork_change(cfg, "ArtUndo")

    r = client.post(f"/artwork/restore/{album_id}", data={"event_id": anchor})
    finish_writes(client.app)

    assert r.status_code == 200
    for path in sorted(p for p in d.iterdir() if formats.is_supported(p)):
        current = formats.read_cover(path)
        assert current is not None and current[0] == old


def test_undo_is_offered_only_while_the_image_is_still_kept(client, cfg, tmp_path):
    """The store evicts oldest-first, so an old enough change is genuinely
    unrevertable. Offering a button that would fail is worse than none."""
    from harmonist import artwork_store

    artwork_store.configure(tmp_path / "artwork")
    kept_id, _, _, _ = _tagging_with_artwork_change(cfg, "ArtKept")
    assert "tag-changes__undo" in client.get(f"/album/{kept_id}").text

    gone_id, _, _, _ = _tagging_with_artwork_change(cfg, "ArtGone", keep_image=False)
    assert "tag-changes__undo" not in client.get(f"/album/{gone_id}").text


def test_undo_says_so_plainly_when_the_image_has_been_evicted(client, cfg, tmp_path):
    from harmonist import artwork_store

    artwork_store.configure(tmp_path / "artwork")
    album_id, _, anchor, _ = _tagging_with_artwork_change(cfg, "ArtEvicted", keep_image=False)

    r = client.post(f"/artwork/restore/{album_id}", data={"event_id": anchor})
    finish_writes(client.app)

    assert r.status_code == 200  # a flash, not a stack trace
    assert "no longer kept" in finished_message()


def test_undo_rebuilds_its_plan_from_the_albums_own_history(client, cfg, tmp_path):
    """The form names a history row, never files or digests. A row belonging to
    a different album — or to nothing — restores nothing rather than reaching
    for whatever the caller asked for."""
    from harmonist import artwork_store

    artwork_store.configure(tmp_path / "artwork")
    mine, _, _, _ = _tagging_with_artwork_change(cfg, "ArtMine")
    _theirs_id, _, theirs_anchor, _ = _tagging_with_artwork_change(cfg, "ArtTheirs")

    r = client.post(f"/artwork/restore/{mine}", data={"event_id": theirs_anchor})
    finish_writes(client.app)
    assert r.status_code == 404

    r = client.post(f"/artwork/restore/{mine}", data={"event_id": 999999})
    finish_writes(client.app)
    assert r.status_code == 404


# --- undoing a tagging's tags (#157) -----------------------------------------


def _tagging_with_tag_changes(cfg, name, *, release_id=None):
    """An album whose files are really tagged, with one recorded tagging saying
    so — the shape an Undo acts on. Returns (album_id, dir, anchor)."""
    from harmonist import activity, activity_store, audit, formats
    from harmonist.formats.types import TagSet

    d = _make_album(cfg, name)
    sc.write(
        d,
        Sidecar(
            store_url=f"https://x.bandcamp.com/album/{name}",
            mb_release_id=release_id or f"rel-{name}",
        ),
    )
    album_id = _id_for(cfg, d)
    files = sorted(p for p in d.iterdir() if formats.is_supported(p))

    with activity_store.action():
        activity.record("Re-tagged", album_id=album_id, album_label=f"Artist — {name}")
        for i, path in enumerate(files):
            before = formats.write_tags(
                path,
                TagSet(
                    mb_album_id=release_id or f"rel-{name}",
                    album=name,
                    album_artist="A",
                    title=f"T{i + 1}",
                    artist="A",
                    track_num=i + 1,
                    track_total=len(files),
                    label=["Warp Records"],
                ),
                None,
            )
            event_id = audit.record("tag.track", album_id=album_id, file=path.name)
            assert event_id is not None
            activity_store.record_tag_changes(
                event_id,
                file=path.name,
                changes=formats.owned.diff(before, formats.read_owned(path)),
            )
    anchor = next(e.id for e in activity_store.album_history(album_id) if e.message == "Re-tagged")
    return album_id, d, anchor


def test_undo_puts_back_the_tags_a_tagging_changed(client, cfg):
    from harmonist import formats

    album_id, d, anchor = _tagging_with_tag_changes(cfg, "TagUndo")
    path = min(p for p in d.iterdir() if formats.is_supported(p))
    assert formats.read_owned(path)["label"] == ["Warp Records"]

    r = client.post(f"/tags/restore/{album_id}", data={"event_id": anchor})
    finish_writes(client.app)

    assert r.status_code == 200
    assert "Tags put back" in finished_message()
    after = formats.read_owned(path)
    assert after["label"] in (None, []), "the added tag was removed, not blanked"
    assert after["album"] is None


def test_undo_reaches_the_second_disc_of_a_split_album(client, cfg):
    """#423. An album is the files that name its release, wherever they sit, and
    two discs in sibling folders can hold files with the same name. The route has
    to hand the tagger every folder the album occupies — resolving a record
    against the primary one alone put disc 2's tags on disc 1's file."""
    import shutil

    from harmonist import activity, activity_store, formats, tagger

    root = cfg.paths.music_dir / "Artist" / "Split"
    files = []
    for i, disc in enumerate(("CD1", "CD2"), start=1):
        d = root / disc
        d.mkdir(parents=True)
        f = d / "01 Track.m4a"
        shutil.copy(SINE_M4A, f)
        audio = MP4(f)
        audio[ATOM_MB_ALBUM_ID] = [b"rel-split"]
        # Distinct release-track ids, which is what makes the two folders parts
        # of one album rather than two copies of it (`_holds_different_tracks`).
        audio["----:com.apple.iTunes:MusicBrainz Release Track Id"] = [f"rt-{i}".encode()]
        audio["\xa9nam"] = [f"Intro {i}"]
        audio.save()
        files.append(f)
        sc.write(d, Sidecar(mb_release_id="rel-split"))
    album_id = _id_for(cfg, root / "CD1")

    with activity_store.action():
        activity.record("Re-tagged", album_id=album_id, album_label="Artist — Split")
        tagger.tag_album(root / "CD1", _release_for_match("rel-split", n_tracks=2), files=files)
    tagged = next(e.id for e in activity_store.album_history(album_id) if e.message == "Re-tagged")

    r = client.post(f"/tags/restore/{album_id}", data={"event_id": tagged})
    finish_writes(client.app)

    assert r.status_code == 200, r.text
    assert [formats.read_owned(f)["title"] for f in files] == ["Intro 1", "Intro 2"]


def test_undo_unlinks_the_album_and_keeps_its_release_as_a_suggestion(client, cfg):
    """#158: the sidecar follows the files. Leaving `mb_release_id` set while
    the files carry no id derives as TAGGING — a spinner with no way out — so
    the link goes too, and the release stays on the card so Confirm puts it
    back in one click."""
    from harmonist import formats

    album_id, d, anchor = _tagging_with_tag_changes(cfg, "TagUnlink")
    path = min(p for p in d.iterdir() if formats.is_supported(p))

    r = client.post(f"/tags/restore/{album_id}", data={"event_id": anchor})
    assert r.status_code == 200
    finish_writes(client.app)

    assert "now Needs MBID" in finished_message()
    assert formats.read_owned(path)["mb_album_id"] is None

    after = sc.read(d)
    assert after is not None
    assert after.mb_release_id is None, "unlinked"
    assert after.tagged_at is None
    assert after.mb_match_candidate is not None
    assert after.mb_match_candidate.mb_release_id == "rel-TagUnlink", "kept as a suggestion"
    assert after.mb_match_candidate.notes, "and says why the album is back here"
    # Confirmable, unlike a surrender — the whole point is a one-click way back.
    assert after.mb_match_candidate.unmatched_purchase is False


def test_undo_unlink_derives_the_album_back_to_needs_mbid(client, cfg):
    """The transition the sidecar change exists to produce, asserted on the
    state itself rather than on the fields behind it."""
    from harmonist import scanner
    from harmonist.models import AlbumState

    album_id, d, anchor = _tagging_with_tag_changes(cfg, "TagState")
    client.post(f"/tags/restore/{album_id}", data={"event_id": anchor})
    finish_writes(client.app)

    # NEEDS_MBID, specifically not TAGGING — which is what a sidecar still
    # naming a release the files no longer carry would derive as, and which has
    # no action on it and no way out.
    album = next(a for a in scanner.scan(cfg.paths.music_dir) if a.path == d)
    assert album.state is AlbumState.NEEDS_MBID


def test_undo_unlink_after_a_directory_rename_mints_the_new_paths_id(client, cfg):
    """A tagged album's id is its release, so a rename doesn't move it — but an
    unlink has to mint one from the path, and the path has changed.

    The id it mints must be the one the SCANNER will derive for the directory as
    it now stands. Minting from a remembered path would hand the album an id
    nothing on disk agrees with, and its history would split at the rename.
    """
    from harmonist import activity_store, id_registry

    album_id, d, anchor = _tagging_with_tag_changes(cfg, "TagRenamed")
    moved = d.parent / "Renamed After Tagging"
    d.rename(moved)

    r = client.post(f"/tags/restore/{album_id}", data={"event_id": anchor})
    assert r.status_code == 200
    finish_writes(client.app)
    assert "now Needs MBID" in finished_message()

    after = sc.read(moved)
    assert after is not None
    assert after.mb_release_id is None
    assert after.temp_uid == id_registry.get_or_mint(moved), "the id the scanner will derive"

    # And the history came with it, across both identity changes.
    messages = [e.message for e in activity_store.album_history(after.temp_uid)]
    assert any("Re-tagged" in m for m in messages)


def test_undo_refuses_renamed_file_without_recorded_identity(client, cfg):
    """An older record with only a filename cannot identify a renamed file.

    Refuse before writing anything, preserving both the tags and release link.
    """
    from harmonist import formats

    album_id, d, anchor = _tagging_with_tag_changes(cfg, "TagFileRenamed")
    path = min(p for p in d.iterdir() if formats.is_supported(p))
    before = formats.read_owned(path)
    path.rename(path.with_name("99 Renamed.m4a"))

    r = client.post(f"/tags/restore/{album_id}", data={"event_id": anchor})
    assert r.status_code == 200
    finish_writes(client.app)

    # The apostrophe is escaped in the rendered flash (#142).
    assert "Couldn't undo" in finished_message()
    assert "no longer in this album" in finished_message()
    # Nothing was written, and the album is still linked.
    assert formats.read_owned(d / "99 Renamed.m4a") == before
    after = sc.read(d)
    assert after is not None and after.mb_release_id == "rel-TagFileRenamed"


def test_undo_unlink_keeps_the_albums_history_reachable(client, cfg):
    """Unlinking changes the album's id back to its path-derived temp_uid, so
    the alias row is what stops its whole tagged-era history disappearing from
    the page (#33)."""
    from harmonist import activity_store

    album_id, d, anchor = _tagging_with_tag_changes(cfg, "TagAlias")
    client.post(f"/tags/restore/{album_id}", data={"event_id": anchor})
    finish_writes(client.app)

    new_id = _id_for(cfg, d)
    assert new_id != album_id, "identity moved"
    messages = [e.message for e in activity_store.album_history(new_id)]
    assert any("Re-tagged" in m for m in messages), "the pre-unlink history came with it"


def test_undo_names_the_fields_it_left_alone(client, cfg):
    """The count is for what moved; the names are for what didn't. A field
    changed since is the surprise, and a bare count would leave the reader
    guessing which one."""
    from harmonist import formats

    album_id, d, anchor = _tagging_with_tag_changes(cfg, "TagStale")
    for path in sorted(p for p in d.iterdir() if formats.is_supported(p)):
        # A LIST, as `read_owned` returns for a multi-value field (#334) —
        # handing `write_owned` a bare string writes it one character per value.
        formats.write_owned(path, {**formats.read_owned(path), "label": ["Changed Since"]})

    r = client.post(f"/tags/restore/{album_id}", data={"event_id": anchor})
    assert r.status_code == 200
    finish_writes(client.app)

    assert "Label left alone (changed since)" in finished_message()
    path = min(p for p in d.iterdir() if formats.is_supported(p))
    assert formats.read_owned(path)["label"] == ["Changed Since"]


def test_undo_tags_button_appears_on_a_tagging_that_changed_tags(client, cfg):
    album_id, _, _ = _tagging_with_tag_changes(cfg, "TagButton")
    assert "tag-changes__undo--tags" in client.get(f"/album/{album_id}").text


def test_undo_tags_button_appears_when_only_the_release_id_changed(client, cfg):
    """A tagging whose only change was the MusicBrainz id is now undoable like
    any other — that used to be the one case with nothing to offer, because the
    id was the one field the revert refused (#158)."""
    from harmonist import activity, activity_store, audit

    d = _make_album(cfg, "OnlyId")
    sc.write(d, Sidecar(store_url="https://x.bandcamp.com/album/o", mb_release_id="rel-onlyid"))
    album_id = _id_for(cfg, d)
    with activity_store.action():
        activity.record("Re-tagged", album_id=album_id, album_label="Artist — OnlyId")
        event_id = audit.record("tag.track", album_id=album_id, file="01 a.m4a")
        assert event_id is not None
        activity_store.record_tag_changes(
            event_id, file="01 a.m4a", changes={"mb_album_id": [None, "rel-onlyid"]}
        )

    assert "tag-changes__undo--tags" in client.get(f"/album/{album_id}").text


def test_undo_tags_rebuilds_its_plan_from_the_albums_own_history(client, cfg):
    """The form names a history row, never files or values. A row belonging to
    another album — or to nothing — is a 404, not a reach for whatever the
    caller asked for."""
    mine, _, _ = _tagging_with_tag_changes(cfg, "TagMine")
    _theirs, _, theirs_anchor = _tagging_with_tag_changes(cfg, "TagTheirs")

    assert client.post(f"/tags/restore/{mine}", data={"event_id": theirs_anchor}).status_code == 404
    finish_writes(client.app)
    assert client.post(f"/tags/restore/{mine}", data={"event_id": 999999}).status_code == 404
    finish_writes(client.app)


def test_undo_tags_twice_reports_nothing_left_to_do(client, cfg):
    """And writes no history line for the second click. A no-op that recorded
    itself would leave a permanent entry whose whole content is that nothing
    happened — the rule a re-tag finding MusicBrainz unchanged already follows
    (#86) — and it would state it by reciting every field in the album."""
    from harmonist import activity_store

    album_id, _, anchor = _tagging_with_tag_changes(cfg, "TagTwice")

    first = client.post(f"/tags/restore/{album_id}", data={"event_id": anchor})
    finish_writes(client.app)
    assert "album-write-accepted" in first.headers["HX-Trigger"]
    assert "Tags put back" in finished_message()
    entries = len(activity_store.album_history(album_id))
    second = client.post(f"/tags/restore/{album_id}", data={"event_id": anchor})
    finish_writes(client.app)

    assert "album-write-accepted" in second.headers["HX-Trigger"]
    assert "Nothing to undo" in finished_message()
    assert "these tags have changed since" in finished_message()
    assert len(activity_store.album_history(album_id)) == entries, "the no-op stayed quiet"


def test_undo_caps_the_fields_it_names(client, cfg):
    """Naming the outliers is the point; reciting the whole owned set is not.
    An undo whose fields have all moved on would otherwise put twenty labels in
    the status bar."""
    from harmonist import formats

    album_id, d, anchor = _tagging_with_tag_changes(cfg, "TagMany")
    for path in sorted(p for p in d.iterdir() if formats.is_supported(p)):
        current = formats.read_owned(path)
        # Five fields the tagging actually wrote, so all five read as stale —
        # one past the cap.
        formats.write_owned(
            path,
            {
                **current,
                "label": "X",
                "album": "Y",
                "title": "Z",
                "artist": "W",
                "album_artist": "V",
            },
        )

    r = client.post(f"/tags/restore/{album_id}", data={"event_id": anchor})
    finish_writes(client.app)

    assert " and 1 more" in finished_message(), "named up to the cap, then counted"
    assert r.status_code == 200


def test_album_page_resolves_a_superseded_id(client, cfg):
    """A link written before the album was re-identified must still land on the
    page rather than 404 — the same forward walk `_find_album` already does."""
    d = _make_album(cfg, "Moved")
    sc.write(d, Sidecar(store_url="https://x.bandcamp.com/album/m"))
    old_id = _id_for(cfg, d)
    sc.write(d, Sidecar(store_url="https://x.bandcamp.com/album/m", mb_release_id="rel-moved"))

    r = client.get(f"/album/{old_id}")
    assert r.status_code == 200
    assert "Moved" in r.text


def test_album_page_404s_for_an_unknown_album(client, cfg):
    _make_album(cfg, "Present")
    assert client.get("/album/no-such-id").status_code == 404


# --- Library → album → Library round-trip (#139) -----------------------------
#
# The three links that have to agree for the trip to land where it started: the
# tile hands the album page its page number, the album page hands it back to the
# index, and the index starts the grid there.


def test_library_tile_tells_the_album_page_which_page_it_came_from(client, cfg):
    _make_library(cfg, 5)
    body = client.get("/library?page=2&limit=2").text
    assert "?from_page=2" in body

    # Page 1 is what Back means with no hint at all, so the common URL stays bare.
    assert "from_page" not in client.get("/library?page=1&limit=2").text


def test_album_page_back_link_returns_to_the_page_it_came_from(client, cfg):
    from datetime import datetime

    d = _make_tagged_album(cfg, "Deep", mbid="rel-deep", tagged_at=datetime.now(UTC), item_id=1)
    aid = _id_for(cfg, d)

    body = client.get(f"/album/{aid}?from_page=4").text
    assert 'href="/?tab=library&page=4"' in body

    # No hint (a bookmark, or a link out of the Activity feed) → the top of the
    # grid, but still the Library tab: arriving from Activity leaves the
    # remembered tab on Inbox, and "Back to library" must not land there.
    plain = client.get(f"/album/{aid}").text
    assert 'href="/?tab=library"' in plain
    assert "page=" not in plain.split("Back to library")[0].rsplit("<a ", 1)[1]


def test_index_renders_the_grid_inline_on_the_page_the_url_names(client, cfg, monkeypatch):
    """The index renders the grid itself rather than fetching it on load, so a
    `?page=` link is answered by the HTML — no follow-up request that would have
    to be told which page it is on, and nothing to drift on a reload or a Back."""
    from bs4 import BeautifulSoup

    from harmonist.web import main as web_main

    monkeypatch.setattr(web_main, "_LIBRARY_PAGE_SIZE", 2)
    _make_library(cfg, 5)

    body = client.get("/?tab=library&page=2").text
    assert 'data-page="2"' in body
    grid = BeautifulSoup(body, "html.parser").select_one("#library-grid")
    assert grid is not None
    assert "Album2" in grid.get_text() and "Album0" not in grid.get_text()
    assert 'harmonistTab("library")' in body


def test_index_ignores_an_unknown_tab_rather_than_reflecting_it(client, cfg):
    """`?tab=` is interpolated into a `panel-<name>` lookup in the tab script."""
    body = client.get("/?tab=</script><script>alert(1)</script>").text
    assert "alert(1)" not in body
    assert "harmonistTab(" in body  # falls back to the remembered tab
    assert "localStorage.getItem('harmonist-tab')" in body


def test_index_defaults_to_the_remembered_tab_and_page_one(client, cfg):
    body = client.get("/").text
    assert "localStorage.getItem('harmonist-tab')" in body
    assert 'data-page="1"' in body


def test_library_pager_links_do_not_inherit_a_competing_page_value(client, cfg):
    """Regression guard for the bug that made every pager click a no-op.

    The refresh wiring used to sit on #library-rows as an `hx-vals`, which htmx
    INHERITS: each pager link inside then sent its own `?page=2` *plus* the
    container's `?page=1`, and the last value won. Keeping the page in each
    fragment's own `hx-get` is what removes the collision, so no ancestor of the
    pager may reintroduce an `hx-vals`."""
    _make_library(cfg, 5)
    index = client.get("/?tab=library").text
    assert "hx-vals" not in index.split('id="library-rows"')[1].split("</div>")[0]

    fragment = client.get("/library?page=2&limit=2").text
    assert "hx-vals" not in fragment
    # Each render re-requests the page it is showing, at the size it is showing,
    # so a refresh mid-browse (every `tasks-changed`) can't yank the user back to
    # the newest page or resize the one they're on. Since #217 this wiring is the
    # WHOLE of the Library's refreshing — the manual button it used to sit beside
    # is gone — so losing it would leave the grid stale with nothing to press.
    # It waits while the Library is hidden, and catches up when shown (#1242).
    assert 'hx-get="/library?page=2&limit=2"' in fragment
    assert "tasks-changed[harmonistLibraryShown()] from:body" in fragment


def test_old_deep_link_redirects_to_the_album_page(client, cfg):
    """`?album=<id>` was the deep link before there was an album page (#65). Now
    there is one (#103), so it redirects — activity entries written with the old
    URL are durable, so this will keep arriving indefinitely and must keep
    working."""
    d = _make_album(cfg, "DeepLinked")
    aid = _id_for(cfg, d)

    r = client.get(f"/?album={aid}", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == f"/album/{aid}"


def test_deep_link_to_unknown_album_still_renders_page(client, cfg):
    """A stale id (reconcile moved the album's identity, or it left the library)
    must degrade to the normal page plus a notice — never a whole-page 404, and
    never a silent no-op that looks like a broken link."""
    _make_album(cfg, "Present")

    r = client.get("/?album=no-such-album-id")
    assert r.status_code == 200
    assert "isn't in your library any more" in r.text
    # And it stayed put rather than redirecting to a page for an id that
    # resolves to nothing (TestClient follows redirects, so the final URL is
    # the honest check that the #103 redirect didn't fire).
    assert not str(r.url).endswith("/album/no-such-album-id")


def test_action_records_an_id_that_still_resolves_after_tagging(client, cfg, monkeypatch):
    """Regression: the link in the Activity feed must actually work.

    An album that already has a sidecar `temp_uid` — demo's seeded library, or
    anything at all after a restart — is NOT in the in-memory id registry. Tagging
    then DROPS temp_uid in favour of the MBID (models.py), so the pre-mutation id
    the handler was holding is erased from disk and unrecoverable: `_find_album`'s
    registry fallback can't help. Recording that id produced a permanently dead
    link. `_flash_response` now re-derives the id from disk AFTER the mutation.
    """
    from harmonist import activity

    # A sidecar'd but untagged album: its id is the sidecar's temp_uid.
    d = _make_album(cfg, "Relinked")
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/relinked",
            mb_match_candidate=MatchCandidate(
                mb_release_id="rel-relink", confidence="exact", file_count=1, track_count=1
            ),
        ),
    )
    aid = _id_for(cfg, d)
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda mbid: _release_for_match(mbid, n_tracks=1)
    )
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)
    activity.clear()

    # Confirming TAGS it: temp_uid is dropped, the id becomes the MBID.
    assert client.post(f"/confirm/{aid}").status_code == 200
    finish_writes(client.app)
    assert _id_for(cfg, d) != aid  # the identity really did move
    assert sc.read(d).temp_uid is None  # ...and the old id is gone from disk

    entry = next(e for e in activity.recent(10) if e.message.startswith("Matched"))
    assert entry.album_id is not None
    assert entry.album_label  # the feed can name it
    # The recorded id resolves — i.e. the rendered link is live, not a 404.
    r = client.get(f"/?album={entry.album_id}")
    assert r.status_code == 200
    assert "isn't in your library any more" not in r.text
    # Anchored on the album page's own MB-comparison fetch, which carries the
    # resolved id. (It used to check the retag-refresh span, but that was a
    # modal-only element that leaked onto the page — see the album-retagged
    # gating in library_detail.html.)
    assert f'hx-get="/library/{entry.album_id}/compare"' in r.text


def test_missing_album_notice_is_dismissible_and_clears_the_url(client, cfg):
    """#71: the notice described a navigation that already happened, but sat
    there through tab switches and survived refreshes (?album= stayed in the
    URL and re-rendered it). It now has a dismiss control, and the failure path
    strips the parameter."""
    _make_album(cfg, "Present")

    body = client.get("/?album=no-such-album-id").text
    assert "isn't in your library any more" in body
    assert 'id="deep-link-notice"' in body
    assert 'aria-label="Dismiss"' in body
    assert "searchParams.delete('album')" in body


def test_successful_deep_link_keeps_the_url_parameter(client, cfg):
    """The counterpart to #71: a WORKING deep link must resolve to its album
    rather than being stripped. Only the broken one is.

    Anchored on the page's alert slot, which is keyed by the album id and drawn
    for every state — so it holds whatever this album turns out to be. It used
    to anchor on the re-tag control for that reason, which stopped being true in
    #150: an album with no MusicBrainz release has nothing to re-tag from, so
    that button is no longer offered on its page."""
    d = _make_album(cfg, "Keeper")
    aid = _id_for(cfg, d)

    body = client.get(f"/?album={aid}").text
    assert f'id="album-alert-{aid}"' in body
    assert "searchParams.delete('album')" not in body
    assert 'id="deep-link-notice"' not in body


def test_deep_link_resolves_through_the_alias_chain_after_a_restart(client, cfg):
    """#33's payoff, and the case the path-derived id CANNOT cover.

    id_registry only answers for an album with no sidecar. Once tagging moves an
    album's identity (temp_uid dropped for the MBID), a deep link written under
    the old id has no way home — the old id is erased from disk and isn't
    derivable from the path either. The durable alias chain, recorded at the
    moment of the change, is what rescues it.
    """
    d = _make_album(cfg, "Aliased")
    sc.write(d, Sidecar(store_url="https://x.bandcamp.com/album/aliased"))
    old_id = _id_for(cfg, d)

    # Tag it: identity moves to the MBID and temp_uid is erased from disk.
    sc.write(d, Sidecar(store_url="https://x.bandcamp.com/album/aliased", mb_release_id="rel-al"))
    assert sc.read(d).temp_uid is None
    assert _id_for(cfg, d) == "rel-al"

    r = client.get(f"/?album={old_id}")
    assert r.status_code == 200
    assert "isn't in your library any more" not in r.text
    # Resolved forward to the album's CURRENT id.
    assert 'hx-get="/library/rel-al/compare"' in r.text


def test_post_sync_auto_tag_entry_links_to_the_album(client, cfg, monkeypatch):
    """#75: the entry a user is most likely to want to click — Harmonist tagged
    something on its own initiative after a sync — was plain text. The id must be
    read back AFTER tagging, since that write moves the album's identity."""
    from harmonist import activity
    from harmonist.tagger import PicardCompatibleTagger
    from test.async_background import _resolve_by_store_url

    d = _make_album(cfg, "AutoTagged")
    sc.write(d, Sidecar(store_url="https://x.bandcamp.com/album/auto"))
    monkeypatch.setattr("harmonist.mb_lookup.lookup_by_bandcamp_url", lambda url: ["rel-auto"])
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda mbid: _release_for_match(mbid, n_tracks=1)
    )
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)
    activity.clear()

    assert _resolve_by_store_url(d, cfg, PicardCompatibleTagger()) == "tagged"

    entry = next(e for e in activity.recent(10) if "Auto-tagged" in e.message)
    assert entry.album_label == "AutoTagged"  # the on-disk name, as shown before
    # Resolves to the id the album has NOW (the MBID), not its pre-tag temp_uid.
    assert entry.album_id == "rel-auto"
    assert _id_for(cfg, d) == entry.album_id
    # The name is no longer duplicated inside the message.
    assert "AutoTagged" not in entry.message


def test_a_download_matching_two_editions_equally_is_not_tagged_as_either(client, cfg, monkeypatch):
    """#426. A store URL that resolves to two releases with the same tracklist
    used to be tagged as whichever MusicBrainz listed first — an ordering
    silently treated as an identification. The post-download flow stops and asks
    instead, and does the same thing whichever order they arrive in."""
    from harmonist import activity
    from harmonist.tagger import PicardCompatibleTagger
    from test.async_background import _resolve_by_store_url

    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda mbid: _release_for_match(mbid, n_tracks=1)
    )
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)

    tagged_as = []
    for order in (["rel-ed-a", "rel-ed-b"], ["rel-ed-b", "rel-ed-a"]):
        d = _make_album(cfg, f"Editions {order[0]}")
        sc.write(d, Sidecar(store_url="https://x.bandcamp.com/album/editions"))
        monkeypatch.setattr("harmonist.mb_lookup.lookup_by_bandcamp_url", lambda _u, o=order: o)
        activity.clear()

        assert _resolve_by_store_url(d, cfg, PicardCompatibleTagger()) == "ambiguous"

        loaded = sc.read(d)
        tagged_as.append(loaded.mb_release_id)
        # Nothing was written, and nothing was stashed to be confirmed either —
        # a suggestion carries one release's id, which is the same coin toss.
        assert loaded.mb_match_candidate is None
        assert MP4(d / "01 Track.m4a").get(ATOM_MB_ALBUM_ID) is None
        assert any("2 MusicBrainz releases fit" in e.message for e in activity.recent(10))

    assert tagged_as == [None, None]


def _release_on(mbid: str, media_format: str | None) -> dict:
    release = _release_for_match(mbid, n_tracks=1)
    if media_format is not None:
        release["medium-list"][0]["format"] = media_format
    return release


def test_a_download_matching_two_editions_equally_is_tagged_as_the_digital_one(
    client, cfg, monkeypatch
):
    """#715. One Bandcamp page is linked from every edition sold on it, so the
    digital release and the vinyl tie on tracklist and lengths. A download can
    only be the digital one, so that settles it, whichever order they arrive in."""
    from harmonist.tagger import PicardCompatibleTagger
    from test.async_background import _resolve_by_store_url

    formats = {"rel-digital": "Digital Media", "rel-vinyl": '12" Vinyl'}
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda mbid: _release_on(mbid, formats[mbid])
    )
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)

    for order in (["rel-digital", "rel-vinyl"], ["rel-vinyl", "rel-digital"]):
        d = _make_album(cfg, f"Editions {order[0]}")
        sc.write(
            d, Sidecar(store_url="https://x.bandcamp.com/album/editions", bandcamp_downloaded=True)
        )
        monkeypatch.setattr("harmonist.mb_lookup.lookup_by_bandcamp_url", lambda _u, o=order: o)

        assert _resolve_by_store_url(d, cfg, PicardCompatibleTagger()) == "tagged"
        assert sc.read(d).mb_release_id == "rel-digital"
        assert MP4(d / "01 Track.m4a").get(ATOM_MB_ALBUM_ID) == [b"rel-digital"]


@pytest.mark.parametrize(
    ("formats", "downloaded"),
    [
        # Two digital editions: media can't choose between them.
        ({"rel-a": "Digital Media", "rel-b": "Digital Media", "rel-c": "CD"}, True),
        # Nor when neither is digital.
        ({"rel-a": "CD", "rel-b": '12" Vinyl'}, True),
        # A medium MusicBrainz hasn't specified could be digital too.
        ({"rel-a": "Digital Media", "rel-b": None}, True),
        # Files Harmonist didn't download aren't known to be a download.
        ({"rel-a": "Digital Media", "rel-b": "CD"}, False),
    ],
)
def test_media_leaves_a_tie_it_cannot_settle(client, cfg, monkeypatch, formats, downloaded):
    """#715's tie-break only acts on a single digital edition among the tied
    ones, for files known to be a download. Anything less stays #426's question."""
    from harmonist.tagger import PicardCompatibleTagger
    from test.async_background import _resolve_by_store_url

    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda mbid: _release_on(mbid, formats[mbid])
    )
    monkeypatch.setattr("harmonist.mb_lookup.lookup_by_bandcamp_url", lambda _u: list(formats))
    d = _make_album(cfg, "Undecided")
    sc.write(
        d,
        Sidecar(store_url="https://x.bandcamp.com/album/editions", bandcamp_downloaded=downloaded),
    )

    assert _resolve_by_store_url(d, cfg, PicardCompatibleTagger()) == "ambiguous"
    assert sc.read(d).mb_release_id is None


def test_reconcile_with_nothing_to_do_is_silent_in_the_feed(cfg):
    """#101: reconcile runs on startup and after every sync, and used to report a
    no-op with three entries — making "nothing happened" the feed's most frequent
    content."""
    from harmonist import activity
    from test.async_reconcile import reconcile_pending_orphans

    cfg.paths.music_dir.mkdir(parents=True, exist_ok=True)
    activity.clear()

    reconcile_pending_orphans(cfg.paths.music_dir, fetch_urls=lambda m: [], albums=[])

    assert activity.recent(10) == []


def test_reconcile_with_work_announces_once(cfg):
    """One start line naming the count, then the summary — not a separate
    "started" and "N to check"."""
    from harmonist import activity
    from test.async_reconcile import reconcile_pending_orphans

    _make_album(cfg, "NeedsReconcile", mbid="rel-nr")
    activity.clear()

    reconcile_pending_orphans(cfg.paths.music_dir, fetch_urls=lambda m: [])

    msgs = [e.message for e in activity.recent(10)]
    starts = [m for m in msgs if m.startswith("Reconcile started")]
    assert len(starts) == 1, f"expected exactly one start line, got {starts}"
    assert "1 album(s) to check" in starts[0]
    assert any(m.startswith("Reconcile done") for m in msgs)


def test_reconcile_entries_link_to_their_album(cfg):
    """#75: reconcile's 'New -> ...' entries carry the album too, with the same
    'Artist — Title' column the rest of the feed uses."""
    from harmonist import activity
    from test.async_reconcile import reconcile_pending_orphans

    d = _make_album(cfg, "Reconciled", mbid="rel-rec")
    activity.clear()

    reconcile_pending_orphans(cfg.paths.music_dir, fetch_urls=lambda mbid: [])

    entry = next(e for e in activity.recent(20) if "New →" in e.message)
    # The recorded id is the one the album actually has after reconcile wrote its
    # sidecar — i.e. the link resolves, rather than merely being non-empty.
    assert entry.album_id == _id_for(cfg, d)
    assert entry.album_label and "Reconciled" in entry.album_label
    assert "Reconciled" not in entry.message  # not duplicated in the text


def test_deep_link_follows_moved_album_id(client, cfg):
    """The id in an old activity row is a snapshot. When a NEW album's registry
    UUID is superseded (a sidecar write giving it an MBID identity), the deep
    link must still resolve via the registry fallback rather than 404."""
    d = _make_album(cfg, "Moved")
    original_id = _id_for(cfg, d)  # registry UUID, minted for the NEW album
    sc.write(d, Sidecar(mb_release_id="rel-moved"))
    current_id = _id_for(cfg, d)
    assert current_id != original_id  # identity moved to the MBID

    r = client.get(f"/?album={original_id}")
    assert r.status_code == 200
    # Resolved forward to the album's CURRENT id, so the fragment fetch works.
    assert f'hx-get="/library/{current_id}/compare"' in r.text


def test_retag_emits_album_retagged_trigger(client, cfg, monkeypatch):
    """On success /retag fires an `album-retagged` HX-Trigger so the open detail
    modal reloads itself — otherwise its disk-vs-MB comparison stays stale (#34)."""
    d = _make_tagged_album(
        cfg, "TriggerRetag", mbid="rel-1", tagged_at=datetime.now(UTC), item_id=1
    )
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda mbid: _release_for_match(mbid, n_tracks=1)
    )
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)
    r = client.post(f"/retag/{_id_for(cfg, d)}")
    finish_writes(client.app)
    assert r.status_code == 200
    assert "album-write-accepted" in r.headers.get("HX-Trigger", "")


def test_a_failed_action_reaches_the_feed_once_and_names_its_album(
    client, cfg, monkeypatch, caplog
):
    """#258: a failure produces ONE feed entry, and it is the one that says which
    album failed and why.

    The `log.exception` beside each of these `_flash_response(..., album=...)`
    calls is there for the server log's traceback. It mirrored into the feed too
    (activity._ActivityLogHandler), so every failed action wrote a SECOND error
    row — "retag failed", no album, no detail — beneath the real one. Two rows
    for one failure, the useless copy last, and only the useless copy reached
    nobody's album history.
    """
    caplog.set_level("ERROR")
    d = _make_tagged_album(cfg, "FailRetag", mbid="rel-1", tagged_at=datetime.now(UTC), item_id=1)

    def boom(mbid):
        raise RuntimeError("mb down")

    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", boom)
    album_id = _id_for(cfg, d)
    assert "Re-tag failed" in client.post(f"/retag/{album_id}").text
    finish_writes(client.app)

    errors = [e for e in activity.recent() if e.level == "error"]
    assert [e.message for e in errors] == ["Re-tag failed — mb down"]
    assert errors[0].album_id == album_id
    # The traceback still reaches the server log — suppressing the MIRROR must
    # not suppress the thing you actually want three weeks later.
    assert any(r.exc_info for r in caplog.records if r.name == "harmonist.web.main")


def test_retag_failure_does_not_emit_refresh_trigger(client, cfg, monkeypatch):
    """A failed re-tag must not fire album-retagged (nothing changed to refresh)."""
    d = _make_tagged_album(cfg, "FailRetag", mbid="rel-1", tagged_at=datetime.now(UTC), item_id=1)

    def boom(mbid):
        raise RuntimeError("mb down")

    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", boom)
    r = client.post(f"/retag/{_id_for(cfg, d)}")
    finish_writes(client.app)
    assert r.status_code == 200  # rendered as a flash, not an HTTP error
    assert "Re-tag failed" in r.text
    assert "album-retagged" not in r.headers.get("HX-Trigger", "")


def test_an_album_pages_revision_changes_only_when_the_album_does(client, cfg):
    """The page carries the revision it was drawn from, and the revision route
    answers the same until something is written into the album (#975). An
    open page redraws on a difference, so a revision that changed for nothing
    would reload it after every scan."""
    import re

    from harmonist import formats

    d = _album_with_art(cfg, "Revised", covers=[_png(1), None])
    aid = _id_for(cfg, d)
    drawn = re.search(
        r'class="album-page[^"]*" data-revision="([0-9a-f]+)"', client.get(f"/album/{aid}").text
    )
    assert drawn is not None
    assert client.get(f"/album/{aid}/revision").json() == {
        "revision": drawn.group(1),
        "album_id": aid,
    }
    assert client.get(f"/album/{aid}/revision").json()["revision"] == drawn.group(1)

    formats.write_cover(d / "02 Track.m4a", _png(1))

    assert client.get(f"/album/{aid}/revision").json()["revision"] != drawn.group(1)


def test_album_page_wires_retag_progress_and_refresh(client, cfg, monkeypatch):
    """The re-tag button shows a tagging indicator, disables the whole action
    group while it runs, and refreshes the page when it lands.

    The page must NOT carry the modal's `album-retagged` listener: that fetches
    the detail fragment into #modal, which base.html opens as a dialog — so
    re-tagging from the page popped up the dialog the page replaced."""
    d = _make_tagged_album(cfg, "DetailWiring", mbid="rel-1", tagged_at=datetime.now(UTC))
    aid = _id_for(cfg, d)
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda mbid: _release_for_match(mbid, n_tracks=1)
    )
    r = client.get(f"/album/{aid}")
    assert r.status_code == 200
    assert f'id="tagging-{aid}"' in r.text  # the overlay itself, in the panel
    # The button that points at it lives in the update section since #366, so
    # it arrives with the comparison rather than with the page.
    compare = client.get(f"/library/{aid}/compare").text
    assert f'hx-indicator="#tagging-{aid}"' in compare  # progress spinner target
    # `this`, not a group selector: htmx disables matching elements before it
    # issues the request, so a selector covering the trigger stops the request
    # firing at all. The overlay is what blocks the other buttons.
    assert 'hx-disabled-elt="this"' in r.text
    # The page reloads itself once the re-tag lands.
    assert "window.location.reload()" in r.text


def test_album_page_dates_are_relative_with_the_exact_value_on_hover(client, cfg):
    """Dates read as elapsed time, since what they answer is "how recently?",
    with the exact timestamp on hover so nothing is lost.

    (The title used to be a link through to this page; on the page itself
    there's nowhere to go, and since #129 there is no other view.)"""
    d = _make_tagged_album(cfg, "Linked", mbid="rel-l", tagged_at=datetime.now(UTC))
    body = client.get(f"/album/{_id_for(cfg, d)}").text

    assert "just now" in body  # relative, not a bare date
    assert datetime.now(UTC).strftime("%Y-%m-%d") in body  # exact value on hover


def test_forget_returns_to_library_and_rematch_keeps_album_context(client, cfg):
    """Forget leaves the page; changing its release continues on the album."""
    from bs4 import BeautifulSoup

    d = _make_tagged_album(cfg, "Departing", mbid="rel-s", tagged_at=datetime.now(UTC))
    body = client.get(f"/album/{_id_for(cfg, d)}").text

    aid = _id_for(cfg, d)
    soup = BeautifulSoup(body, "html.parser")
    forget = soup.select_one(f'[hx-post="/forget/{aid}"]')
    assert forget is not None
    assert "window.location.href = '/'" in forget["hx-on::after-request"]
    rematch = soup.select_one(f'[hx-post="/library/{aid}/rematch"]')
    assert rematch is not None
    assert '"on_album_page": true' in rematch["hx-vals"]


def test_retag_recomputes_count_and_promotes_incomplete_to_complete(client, cfg, monkeypatch):
    """When MB over-counts (e.g. a phantom album-mix track) an album lands as a
    spurious INCOMPLETE. After the user fixes MB upstream, Re-tag from MB writes
    the corrected release's totals into the files and the state self-corrects to
    COMPLETE after the user reviews the corrected tracklist."""
    from harmonist import scanner
    from harmonist.models import AlbumState
    from test.helpers import write_track_totals

    d = _make_album(cfg, "OverCounted", mbid="rel-1")  # 1 file, tagged rel-1
    _set_owned_tag(d, "----:com.apple.iTunes:MusicBrainz Release Track Id", "rt-1")
    write_track_totals(d, track_total=2)  # MB wrongly said 2 → 1 file < 2 → INCOMPLETE
    sc.write(d, Sidecar(mb_release_id="rel-1", tagged_at=datetime.now(UTC)))
    before = next(a for a in scanner.scan(cfg.paths.music_dir) if a.path == d)
    assert before.state == AlbumState.INCOMPLETE  # precondition

    # MB corrected upstream: the release now has 1 track, matching the 1 file.
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release",
        lambda mbid: _release_for_match(mbid, n_tracks=1),
    )
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)

    r = client.post(f"/retag/{_id_for(cfg, d)}")
    finish_writes(client.app)
    assert r.status_code == 200
    aid = _id_for(cfg, d)
    assert "edit_assignments=true" in r.headers["HX-Redirect"]
    editor = client.get(f"/assignments/{aid}?album_tracks=true&on_album_page=true")
    accepted = client.post(f"/confirm/{aid}/accept", data=_confirmation_fields(editor.text))
    assert "confirmation-applied" in accepted.headers.get("HX-Trigger", "")
    finish_writes(client.app)

    after = next(a for a in scanner.scan(cfg.paths.music_dir) if a.path == d)
    assert after.expected_track_count == 1, "the re-tag rewrote the total into the file"
    assert after.state == AlbumState.COMPLETE  # self-corrected


def test_retag_400_when_no_mbid_on_sidecar(client, cfg):
    d = _make_album(cfg, "NoMBID")
    sc.write(d, Sidecar())
    aid = _id_for(cfg, d)
    r = client.post(f"/retag/{aid}")
    finish_writes(client.app)
    assert r.status_code == 400


def test_reconcile_is_idempotent_on_already_reconciled_album(client, cfg, monkeypatch):
    """After Forget → auto-reconcile, a stale 'Reconcile from tags' click
    used to 400. It should now return a calm 'already reconciled' message.
    """
    from harmonist.models import BandcampInfo, Sidecar

    d = _make_album(cfg, "ToReconcile")
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/y",
            bandcamp=BandcampInfo(item_id=None),
            mb_release_id="rel-x",
        ),
    )
    aid = _id_for(cfg, d)
    r = client.post(f"/reconcile/{aid}")
    assert r.status_code == 200, r.text
    finish_writes(client.app)
    assert "Already reconciled" in finished_message()


def test_reconcile_returns_warning_when_no_mbid_atom(client, cfg):
    """Untagged new album should get a clear no-MBID message, not a 400."""
    d = _make_album(cfg, "Untagged")  # no MBID atom on file
    aid = _id_for(cfg, d)
    r = client.post(f"/reconcile/{aid}")
    assert r.status_code == 200
    finish_writes(client.app)
    assert "MusicBrainz Album Id" in finished_message()


def test_forget_deletes_sidecar(client, cfg):
    from datetime import datetime

    d = _make_tagged_album(cfg, "Forgetme", mbid="rel-1", tagged_at=datetime.now(UTC), item_id=1)
    assert sc.has_sidecar(d)
    aid = _id_for(cfg, d)
    r = client.post(f"/forget/{aid}")
    assert r.status_code == 200
    assert "Forgotten" in r.text
    # Sidecar gone; album files untouched
    assert not sc.has_sidecar(d)
    assert (d / "01 Track.m4a").exists()


def test_forget_adds_path_to_exemption_set(client, cfg):
    """Forget must add the album's path to forgotten_paths so the
    auto-reconciler won't undo the user's intent on the next /tasks tick.
    """
    from datetime import datetime

    d = _make_tagged_album(cfg, "Exempt", mbid="rel-1", tagged_at=datetime.now(UTC), item_id=1)
    aid = _id_for(cfg, d)
    client.post(f"/forget/{aid}")
    assert d in client.app.state.forgotten_paths


@pytest.mark.parametrize("on_album_page", [False, True])
def test_forgotten_album_can_review_another_release(client, cfg, monkeypatch, on_album_page):
    """Forget retains embedded IDs; choosing a different release must still work,
    with no sidecar written before the review is confirmed (#933)."""
    from bs4 import BeautifulSoup

    from harmonist import formats

    d = _make_tagged_album(cfg, "ChooseAfterForget", mbid="rel-old", tagged_at=datetime.now(UTC))
    audio = d / "01 Track.m4a"
    original = audio.read_bytes()
    client.post(f"/forget/{_id_for(cfg, d)}")
    assert sc.read(d) is None
    aid = _id_for(cfg, d)
    calls = []

    def fetch(mbid):
        calls.append(mbid)
        return _release_for_match(mbid, n_tracks=1)

    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", fetch)
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)
    dialog = client.get(
        f"/review/{aid}",
        params={"release": _ASSIGN_MBID, "found_by": "name_search", "on_album_page": on_album_page},
    )
    loader = BeautifulSoup(dialog.text, "html.parser").select_one("[hx-trigger='load']")
    assert loader is not None
    review = client.get(loader["hx-get"])
    assert review.status_code == 200
    assert sc.read(d) is None
    assert audio.read_bytes() == original
    assert calls == [_ASSIGN_MBID]

    confirm = BeautifulSoup(review.text, "html.parser").select_one(
        f'button[hx-post^="/confirm/{aid}/accept?"]'
    )
    assert confirm is not None
    form = confirm.find_parent("form")
    assert form is not None
    payload = {field["name"]: field.get("value", "") for field in form.select("input[name]")}
    applied = client.post(confirm["hx-post"], data=payload)
    assert applied.status_code == 200
    finish_writes(client.app)
    assert formats.read_album_id(audio) == _ASSIGN_MBID
    current = sc.read(d)
    assert current.mb_release_id == _ASSIGN_MBID
    # The user chose this release for files tagged as another: it's the one
    # they say they have (#618), as it was when Use stored a suggestion first.
    assert current.accepted_release_id == _ASSIGN_MBID
    assert calls == [_ASSIGN_MBID]


def test_explicit_reconcile_clears_exemption(client, cfg):
    """Explicit /reconcile/{id} should discard any prior Forget exemption —
    the user's most-recent intent wins.
    """
    d = _make_album(cfg, "Cleared")
    # Pre-seed the album in the exemption set
    client.app.state.forgotten_paths.add(d)
    # The album has no sidecar (new) and no MBID atom — reconcile is a
    # no-op but the route still discards the exemption.
    aid = _id_for(cfg, d)
    r = client.post(f"/reconcile/{aid}")
    assert r.status_code == 200
    assert d not in client.app.state.forgotten_paths


def test_cover_serves_when_present(client, cfg):
    d = _make_album(cfg, "WithCover")
    (d / "cover.jpg").write_bytes(b"\xff\xd8\xff\xe0FAKE")
    aid = _id_for(cfg, d)
    r = client.get(f"/cover/{aid}")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/jpeg"
    assert r.content.startswith(b"\xff\xd8")


# ---------- album id stability ----------


def test_a_new_album_gets_an_id_without_a_sidecar_to_hold_it(client, cfg):
    """An album with no sidecar still needs an id for its URLs and its activity
    records. `id_registry.get_or_mint` hashes the path, so the same folder
    answers the same id on every scan with nothing persisted anywhere (#114 —
    it was a minted UUID in a dict once, which the name still remembers).
    """
    d = _make_album(cfg, "NewOne")
    aid1 = _id_for(cfg, d)
    aid2 = _id_for(cfg, d)
    assert aid1 == aid2
    # No sidecar exists, so the id can't have come from one
    assert not sc.has_sidecar(d)


def test_sidecar_album_id_matches_temp_uid(client, cfg):
    """A sidecar'd album's id is the sidecar's temp_uid."""
    d = _make_album(cfg, "WithSidecar")
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/y",
        ),
    )
    aid = _id_for(cfg, d)
    assert aid == sc.read(d).temp_uid


def test_sidecar_album_id_matches_mbid_when_tagged(client, cfg):
    """A tagged album's id is its MBID."""
    from datetime import datetime

    d = _make_tagged_album(
        cfg, "Tagged", mbid="abc-mbid-1234", tagged_at=datetime.now(UTC), item_id=42
    )
    aid = _id_for(cfg, d)
    assert aid == "abc-mbid-1234"


def test_new_album_id_survives_first_sidecar_write(client, cfg):
    """The registry UUID minted for a NEW album is reused when the first
    sidecar is written — so the inbox URL the user interacted with stays
    valid across the NEW → sidecar'd transition.
    """
    d = _make_album(cfg, "Surviving")
    registry_uid = _id_for(cfg, d)  # mints into registry as a side effect

    # Now write a sidecar. The temp_uid should be the registry value.
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/y",
        ),
    )
    assert sc.read(d).temp_uid == registry_uid
    # And the album.id from a fresh scan still matches
    assert _id_for(cfg, d) == registry_uid


def test_sidecar_album_id_survives_rename(client, cfg):
    """The UUID lives in the sidecar JSON, which moves with the directory
    on rename. So album.id is stable across renames for sidecar'd albums.
    """
    d = _make_album(cfg, "RenameMe")
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/y",
        ),
    )
    aid_before = _id_for(cfg, d)

    new_d = d.parent / "Renamed"
    d.rename(new_d)
    aid_after = _id_for(cfg, new_d)
    assert aid_before == aid_after


# ---------- Confirm as Incomplete ----------


def test_confirm_incomplete_tags_and_persists_expected_count(client, cfg, monkeypatch):
    """POST /confirm/{id}/incomplete tags via the incomplete-mode tagger, sets
    mb_release_id, and leaves the album INCOMPLETE on the next scan.

    The expected count is not persisted anywhere (#195) — the tagging writes the
    release's own totals into the file, and that is what the scan reads back.
    """
    d = _make_album(cfg, "ShortAlbum")  # 1 file from the fixture
    # Seed a candidate with file_count=1, track_count=3 (MB says 3, disk has 1)
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/y",
            mb_match_candidate=MatchCandidate(
                mb_release_id="rel-mbid",
                confidence="approximate",
                file_count=1,
                track_count=3,
            ),
        ),
    )

    def fake_release(mbid):
        return {
            "id": mbid,
            "title": "Three-track Album",
            "release-group": {"id": "rg-1"},
            "medium-list": [
                {
                    "position": "1",
                    "track-list": [
                        {
                            "id": "rt-1",
                            "position": "1",
                            "title": "T1",
                            "recording": {"id": "rec-1", "title": "T1"},
                        },
                        {
                            "id": "rt-2",
                            "position": "2",
                            "title": "T2",
                            "recording": {"id": "rec-2", "title": "T2"},
                        },
                        {
                            "id": "rt-3",
                            "position": "3",
                            "title": "T3",
                            "recording": {"id": "rec-3", "title": "T3"},
                        },
                    ],
                }
            ],
        }

    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", fake_release)
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)

    from harmonist import activity

    aid = _id_for(cfg, d)
    r = client.post(f"/confirm/{aid}/incomplete")
    assert r.status_code == 200
    finish_writes(client.app)
    assert any(e.message.startswith("Matched as incomplete") for e in activity.recent())

    loaded = sc.read(d)
    assert loaded.mb_release_id == "rel-mbid"
    assert loaded.mb_match_candidate is None
    assert loaded.tagged_at is not None

    # Scanner now reports INCOMPLETE
    from harmonist import scanner

    a = next(a for a in scanner.scan(cfg.paths.music_dir) if a.path == d)
    from harmonist.models import AlbumState

    assert a.state == AlbumState.INCOMPLETE
    assert a.expected_track_count == 3, "read back from the tags the tagging wrote"


def test_confirm_mistag_adopts_owned_store_url(client, cfg, monkeypatch):
    """Confirming a mis-tag re-tags the MBID AND adopts the owned edition's
    purchase URL as store_url — otherwise the album keeps the wrong-edition URL,
    matches no purchase on the next sync, and falls through to surrender."""
    d = _make_album(cfg, "Mistagged")
    sc.write(
        d,
        Sidecar(
            # The WRONG edition's URL the album currently carries.
            store_url="https://ultimae.bandcamp.com/album/life-24bits-2",
            mb_match_candidate=MatchCandidate(
                mb_release_id="rel-standard",
                confidence="exact",
                file_count=1,
                track_count=1,
                # Mis-tag provenance: the owned edition + the URL it was bought at.
                mistag_owned_url="https://ultimae.bandcamp.com/album/life",
                mistag_owned_label="ASURA / Life²",
            ),
        ),
    )
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release",
        lambda mbid: _release_for_match(mbid, n_tracks=1),
    )
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)

    aid = _id_for(cfg, d)
    r = client.post(f"/confirm/{aid}")
    assert r.status_code == 200
    finish_writes(client.app)
    loaded = sc.read(d)
    assert loaded.mb_release_id == "rel-standard"
    # store_url now points at the edition the user actually purchased.
    assert loaded.store_url == "https://ultimae.bandcamp.com/album/life"


def test_confirm_normal_candidate_keeps_store_url(client, cfg, monkeypatch):
    """A non-mis-tag candidate has no owned URL, so confirming keeps the
    existing store_url unchanged."""
    d = _make_album(cfg, "NormalConfirm")
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/keep-me",
            mb_match_candidate=MatchCandidate(
                mb_release_id="rel-keep",
                confidence="exact",
                file_count=1,
                track_count=1,
            ),
        ),
    )
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release",
        lambda mbid: _release_for_match(mbid, n_tracks=1),
    )
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)
    aid = _id_for(cfg, d)
    client.post(f"/confirm/{aid}")
    finish_writes(client.app)
    assert sc.read(d).mb_release_id == "rel-keep", "confirmed, or this proves nothing"
    assert sc.read(d).store_url == "https://x.bandcamp.com/album/keep-me"


def test_confirm_incomplete_400_without_candidate(client, cfg):
    d = _make_album(cfg, "NoCandidate")
    sc.write(d, Sidecar())
    aid = _id_for(cfg, d)
    r = client.post(f"/confirm/{aid}/incomplete")
    assert r.status_code == 400


def test_library_shows_partial_tag_badge(client, cfg):
    """An album with some files missing the MBID atom surfaces a
    '{N}/{M} tagged' badge, even when the completeness warning is muted.
    """
    from datetime import datetime

    from test.helpers import write_track_totals

    d = _make_album(cfg, "PartiallyTagged")
    # Add a second file
    second = d / "02 Other.m4a"
    shutil.copy(SINE_M4A, second)
    # Tag only the first
    audio = MP4(d / "01 Track.m4a")
    audio[ATOM_MB_ALBUM_ID] = [b"rel-aaa"]
    audio.save()
    write_track_totals(d, track_total=4)
    sc.write(
        d,
        Sidecar(
            mb_release_id="rel-aaa",
            tagged_at=datetime.now(UTC),
        ),
    )
    r = client.get("/library")
    assert r.status_code == 200
    assert "PartiallyTagged" in r.text
    assert "1/2 tagged" in r.text
    assert _accept(client, _id_for(cfg, d)).status_code == 200
    assert "1/2 tagged" in client.get("/library").text


def test_library_includes_incomplete_albums(client, cfg):
    """Library shows both COMPLETE and INCOMPLETE — both are terminal."""
    from datetime import datetime

    _make_tagged_album(
        cfg,
        "Whole",
        mbid="rel-c",
        tagged_at=datetime.now(UTC),
        item_id=1,
    )
    _make_incomplete_album(cfg, "Partial", mbid="rel-i", tagged_at=datetime.now(UTC), expected=5)
    r = client.get("/library")
    assert r.status_code == 200
    assert "Whole" in r.text
    assert "Partial" in r.text
    # INCOMPLETE row shows the "N of M" badge
    assert "1 of 5" in r.text


def test_canonical_id_change_mid_transaction(client, cfg, monkeypatch):
    """A handler that mutates an album to assign an MBID changes the
    canonical id as a side effect. The action response itself is 200 (the
    handler ran at the URL that was canonical at request time); the new
    canonical id takes effect on the *next* request via the inbox refresh.

    Design: we do NOT redirect mid-transaction. The HX-Trigger='tasks-changed'
    header propagates the new id to the UI.
    """
    d = _make_album(cfg, "ToAssign")
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/y",
        ),
    )
    temp_uid = sc.read(d).temp_uid
    assert temp_uid is not None
    mbid = "abc12345-1234-1234-1234-1234567890ab"

    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release",
        lambda mbid: _release_for_match(mbid, n_tracks=1),
    )
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)

    # Confirm at the temp_uid URL — runs the handler, returns 200
    r = _paste_and_confirm(client, temp_uid, mbid)
    assert r.status_code == 200
    assert "tasks-changed" in r.headers.get("hx-trigger", "")

    # Sidecar identity flipped: MBID set, temp_uid dropped
    loaded = sc.read(d)
    assert loaded.mb_release_id == mbid
    assert loaded.temp_uid is None

    # Album's canonical id is now the MBID
    assert _id_for(cfg, d) == mbid

    # The old temp_uid URL STILL resolves — to the same album. This assertion was
    # inverted by #33: it previously expected 404, which encoded the limitation of
    # the in-memory registry (empty for anything already sidecar'd, and after any
    # restart) rather than a design goal. `_find_album` has always intended the
    # opposite — "404 only when we can't resolve the id any way" — and the durable
    # alias chain now makes that achievable. The id refers to the same album, so
    # acting on it is correct; a stale page's buttons keep working instead of
    # dead-ending.
    r_stale = client.post(f"/retag/{temp_uid}")
    finish_writes(client.app)
    assert r_stale.status_code == 200


# ---------- activity feed ----------


def test_activity_pages_backwards_through_history(client, cfg):
    """#14: the feed was capped at 100 with no way to reach anything older, so
    the durable history was accumulating unreachably."""
    from harmonist import activity

    activity.clear()
    for i in range(120):
        activity.record(f"event {i:03d}")

    # Newest first, so page 1 is 119 down to 070.
    first = client.get("/activity?limit=50").text
    assert "event 119" in first
    assert "event 070" in first  # 50th and last on the page
    assert "event 069" not in first  # page boundary
    assert "Load older activity" in first

    second = client.get("/activity?offset=50&limit=50").text
    assert "event 070" not in second  # no overlap with page 1
    assert "event 069" in second  # continues exactly where page 1 stopped
    assert "event 020" in second
    # A later page is an append-only fragment: no list wrapper, no controls.
    assert "<ul id=" not in second
    assert "Technical detail" not in second


def test_activity_last_page_has_no_load_more(client, cfg):
    """has_more comes from asking for limit+1, so the final page must not offer
    another — a COUNT would be wasted work on an unbounded table."""
    from harmonist import activity

    activity.clear()
    for i in range(10):
        activity.record(f"event {i}")

    body = client.get("/activity?limit=50").text
    assert "Load older activity" not in body


def test_activity_audit_toggle_reveals_unscoped_records(client, cfg):
    """The point of the toggle: audit rows written OUTSIDE an action scope have
    no action_id, so no entry's "what changed" disclosure can show them. Without
    this they're reachable from nowhere in the UI."""
    from harmonist import activity, activity_store, audit

    activity_store.clear()
    activity.record("a user-facing outcome")
    audit.record("unscoped.bookkeeping", detail="no action scope")

    plain = client.get("/activity").text
    assert "a user-facing outcome" in plain
    assert "unscoped.bookkeeping" not in plain  # invisible by default

    with_audit = client.get("/activity?audit=1").text
    assert "a user-facing outcome" in with_audit
    assert "unscoped.bookkeeping" in with_audit


def test_audit_detail_hangs_off_its_entry_and_only_when_asked(client, cfg):
    """Detail belongs to the entry that caused it, and appears only with "Show
    details" on. It used to be an always-present <details> disclosure as well as
    an inline interleave — two routes to the same records, and the interleave is
    what let one big action swamp the page (#123)."""
    from harmonist import activity, activity_store, audit

    activity_store.clear()
    with activity_store.action():
        activity.record("Tagged", album_id="rel-1", album_label="An Album")
        audit.record("sidecar.update", album_id="rel-1", mbid="a->b")

    off = client.get("/activity").text
    assert "Tagged" in off
    assert "sidecar.update" not in off
    assert "what changed" not in off  # the disclosure is gone entirely

    on = client.get("/activity?audit=1").text
    assert "Tagged" in on
    assert on.count("sidecar.update") == 1  # once, under its entry — not twice


def test_an_action_with_two_entries_shows_its_detail_under_one_of_them(client, cfg):
    """One action can write two activity entries: a re-tag that follows a
    MusicBrainz merge reports the tagging AND names the merge, which
    docs/design/external-services.md requires to be said separately. The feed looked its detail
    up by `action_id` alone, so both entries matched and every audit row was
    printed twice — one press, reported once and evidenced twice (#572).

    The rule is `tag_history.group_records`': an action's records hang off its
    user-facing outcome, which is its first activity entry in feed order. Both
    halves are asserted, because each passes on its own for the wrong reason —
    a count of 1 is also what rendering the detail under the WRONG entry gives,
    and the ordering check alone would pass while a second copy sat below.
    """
    from harmonist import activity, activity_store, audit

    activity_store.clear()
    with activity_store.action():
        # Written in the order the real path writes them: `retag._record_merge` runs
        # before the response that reports the tagging, so the outcome is the
        # NEWER row and leads the page.
        audit.record("sidecar.update", album_id="rel-1", mbid="old->new")
        activity.record("MusicBrainz merged the release", album_id="rel-1", album_label="An Album")
        activity.record("Re-tagged", album_id="rel-1", album_label="An Album")

    body = client.get("/activity?audit=1").text

    assert body.count("sidecar.update") == 1, body
    assert (
        body.index("Re-tagged") < body.index("sidecar.update") < body.index("merged the release")
    ), body


def test_audit_rows_outside_an_action_still_appear(client, cfg):
    """They have no entry to hang off, so grouping alone would hide them.

    Most writes are scoped (the HTTP middleware wraps every mutating request;
    reconcile scopes per album), but the post-sync surrender / unmatched-purchase
    pass runs on the sync thread outside any request — and those rows are the
    only record that a surrender happened (#123)."""
    from harmonist import activity, activity_store, audit

    activity_store.clear()
    activity.record("Reconcile done")
    audit.record("sidecar.create", album_id="rel-1", mbid="x")  # no action scope

    assert "sidecar.create" not in client.get("/activity").text
    on = client.get("/activity?audit=1").text
    assert "sidecar.create" in on
    assert "Reconcile done" in on


def test_a_big_action_cannot_swamp_the_feed(client, cfg):
    """The bug behind #123: audit rows were interleaved by id, so one action that
    wrote 970 of them filled page 1 with identical lines and pushed every outcome
    off it. Detail hanging off its entry is what bounds that."""
    from harmonist import activity, activity_store, audit
    from harmonist.web.main import AUDIT_DETAIL_LIMIT

    activity_store.clear()
    for i in range(5):
        activity.record(f"Bandcamp sync finished — {i} new items")
    with activity_store.action():
        activity.record("Started tracking 300 albums")
        for i in range(300):
            audit.record("album.discovered", album=f"Artist {i}/Album {i}")

    body = client.get("/activity?audit=1").text
    # Every ordinary outcome is still on the page…
    for i in range(5):
        assert f"Bandcamp sync finished — {i} new items" in body
    # …and the 300 are capped rather than filling it.
    assert body.count("album.discovered") <= AUDIT_DETAIL_LIMIT


def test_activity_empty_state(client):
    r = client.get("/activity")
    assert r.status_code == 200
    assert "No activity yet" in r.text


def test_activity_lists_recorded_events(client):
    from harmonist import activity

    activity.record("Tagged — Some Album", Level.INFO)
    activity.record("Sync failed — boom", Level.ERROR)
    r = client.get("/activity")
    assert r.status_code == 200
    assert "Tagged — Some Album" in r.text
    assert "Sync failed — boom" in r.text
    # No empty-state copy when there are events
    assert "No activity yet" not in r.text


def test_action_outcome_recorded_to_activity(client, cfg):
    """A flash-producing action also lands in the activity feed."""
    d = _make_album(cfg, "ActivityAlbum")
    client.post(f"/reconcile/{_id_for(cfg, d)}")
    r = client.get("/activity")
    assert "ActivityAlbum" in r.text or "Reconcile" in r.text or "reconcile" in r.text


def test_index_has_activity_tab(client):
    r = client.get("/")
    assert 'data-tab="activity"' in r.text
    assert "Activity" in r.text


# ---------- settings ----------


def test_settings_page_renders(client, cfg):
    r = client.get("/settings")
    assert r.status_code == 200
    assert "Settings" in r.text
    # read-only paths + editable fields present
    assert "Music library" in r.text
    assert 'name="download_format"' in r.text
    assert 'name="max_downloads_per_sync"' in r.text
    assert 'name="user_agent"' in r.text
    # The preferences form must submit via HTMX (hx-boost) so the CSRF
    # middleware's required HX-Request header is sent — a plain POST 403s.
    assert 'action="/settings" hx-boost="true"' in r.text


def test_settings_shows_separate_usage_and_paths_even_with_caching_disabled(client, cfg):
    from bs4 import BeautifulSoup

    from harmonist import artwork_store, cover_art

    backups = cfg.artwork_dir
    cache = cfg.artwork_cache_dir
    backups.mkdir(parents=True)
    cache.mkdir(parents=True)
    (backups / "saved.jpg").write_bytes(b"b" * 1048576)
    (cache / "candidate.jpg").write_bytes(b"c" * 2097152)

    # Default budgets match, but each meter accounts for only its own files.
    assert cfg.artwork_store.max_bytes == cfg.cover_art.image_cache_max_bytes == 1073741824
    for cap in (1073741824, 0):
        artwork_store.configure(backups, max_bytes=cap)
        cover_art.configure_cache(cache, max_bytes=cap)
        page = BeautifulSoup(client.get("/settings").text, "html.parser")
        for name, path, used in [
            ("Artwork Backups", backups, 1048576),
            ("Artwork Cache", cache, 2097152),
        ]:
            heading = page.find("h3", string=name)
            section = heading.parent.parent
            assert section.find("p", title=str(path)) is not None
            assert f"{used / 1048576:.1f} MB" in section.text
            meter = section.select_one('[role="meter"]')
            if cap:
                assert meter is not None
                assert meter["aria-valuenow"] == str(used)
                assert meter["aria-valuemax"] == str(cap)
            else:
                assert meter is None
                assert "disabled" in section.text


def test_settings_reports_unknown_usage_when_a_store_cannot_be_read(
    client, cfg, monkeypatch, caplog
):
    from bs4 import BeautifulSoup

    original = Path.iterdir

    def unreadable(path):
        if path == cfg.artwork_cache_dir:
            raise PermissionError("denied")
        return original(path)

    monkeypatch.setattr(Path, "iterdir", unreadable)
    page = BeautifulSoup(client.get("/settings").text, "html.parser")
    section = page.find("h3", string="Artwork Cache").parent.parent
    assert "Usage unavailable" in section.text
    assert section.select_one('[role="meter"]') is None
    assert "could not measure storage usage" in caplog.text


def _button_tag(html: str, button_id: str) -> str:
    """The opening <button> tag with this id, so a test can assert on the
    attributes of THAT button rather than anywhere in the page."""
    m = re.search(rf'<button id="{button_id}"[^>]*>', html)
    assert m is not None, f"no <button id={button_id}> in page"
    return m.group(0)


def _button_is_disabled(html: str, button_id: str) -> bool:
    """Whether THAT button carries the bare `disabled` attribute.

    A plain `"disabled" in tag` would be true for free on any button carrying
    `hx-disabled-elt` or a `disabled:` Tailwind variant — the update-check
    button has both — so it would pass with the attribute never rendered.
    Values are blanked first, then the attribute names are matched whole.
    """
    return "disabled" in re.sub(r'"[^"]*"', '""', _button_tag(html, button_id)).split()


def test_settings_page_disables_the_global_sync_actions(client, cfg):
    """Sync is inert on Settings: it would read configuration the user is
    partway through changing (#108)."""
    cfg.cookies_file.write_text(
        "# Netscape HTTP Cookie File\n.bandcamp.com\tTRUE\t/\tFALSE\t0\tident\tabc\n"
    )
    settings = client.get("/settings")
    assert "disabled" in _button_tag(settings.text, "sync-button")
    # Control: the same header on the index page is live, or this test would
    # pass against a sync button that is disabled everywhere.
    assert "disabled" not in _button_tag(client.get("/").text, "sync-button")


def test_sync_popover_is_bound_to_the_sync_button(client, cfg):
    """The popover offers options for a sync, so it must not open over a button
    that can't run one. That binding is a CSS rule keyed on #sync-popover /
    #sync-button, so all pytest can check is that the two hooks it needs are
    present — whether the popover actually stays shut is an e2e test (#110)."""
    cfg.cookies_file.write_text(
        "# Netscape HTTP Cookie File\n.bandcamp.com\tTRUE\t/\tFALSE\t0\tident\tabc\n"
    )
    home = client.get("/").text
    assert 'id="sync-popover"' in home
    assert 'id="sync-button"' in home
    css = Path(__file__).resolve().parents[1] / "static" / "harmonist.css"
    assert "#sync-control:has(#sync-button:disabled) #sync-popover" in css.read_text()


def test_settings_page_disables_the_header_setup_button(client, cfg):
    """The header's Set-up duplicate goes inert too — Settings has its own in
    the Bandcamp sync section, so this is no dead end (#108)."""
    settings = client.get("/settings")  # no cookies → header offers setup
    assert "disabled" in _button_tag(settings.text, "bandcamp-setup-button")
    # The escape hatch: Settings' own control, still live.
    assert 'hx-get="/bandcamp/setup"' in settings.text
    assert "disabled" not in _button_tag(client.get("/").text, "bandcamp-setup-button")


def test_debug_memory_endpoint(client):
    status = "VmHWM:\t 1500000 kB\nVmRSS:\t  534500 kB\nVmSwap:\t  200000 kB\n"
    with mock.patch("harmonist.web.main.open", mock.mock_open(read_data=status), create=True):
        r = client.get("/debug/memory")
    assert r.status_code == 200
    data = r.json()
    assert data["rss_mb"] == 547.3
    assert data["peak_rss_mb"] == 1536.0
    assert data["swap_mb"] == 204.8
    assert "albums_in_snapshot" in data
    assert "scan_cache_entries" in data
    assert "gc_counts" in data
    # tracemalloc off by default → null payload + the enable hint.
    assert data["tracemalloc"] is None
    assert "tracemalloc_hint" in data


def test_debug_memory_does_not_report_the_peak_as_current_without_procfs(client):
    with (
        mock.patch("harmonist.web.main.open", side_effect=FileNotFoundError, create=True),
        mock.patch("resource.getrusage", return_value=mock.Mock(ru_maxrss=123000000)),
        mock.patch("harmonist.web.main.sys", platform="darwin"),
    ):
        data = client.get("/debug/memory").json()
    assert data["rss_mb"] is None
    assert data["peak_rss_mb"] == 123.0
    assert data["swap_mb"] is None


def test_settings_save_persists_and_applies_live(client, cfg):
    r = client.post(
        "/settings",
        data={
            "download_format": "alac",
            "max_downloads_per_sync": "12",
            "user_agent": "Harmonist/9.9 ( me@example.com )",
            "gardener_level": "review",
            "folder_cover": "if_missing",
            "standardize_artist_names": "variations",
            "log_level": "warning",
        },
    )
    assert r.status_code == 200
    assert "Settings saved" in r.text
    # Applied live on the running app
    live = client.app.state.cfg
    assert live.bandcamp.download_format == "alac"
    assert live.bandcamp.max_downloads_per_sync == 12
    assert live.gardener.level == "review"
    assert live.tagging.folder_cover is artwork.FolderCoverPolicy.IF_MISSING
    assert live.log_level == "warning"
    # Persisted to harmonist.toml (round-trips on next load)
    toml = (cfg.paths.config_dir / "harmonist.toml").read_text()
    assert "alac" in toml
    assert "max_downloads_per_sync = 12" in toml
    assert 'level = "review"' in toml
    # As the plain string the loader parses, not a StrEnum's repr (#516).
    assert 'folder_cover = "if_missing"' in toml


def test_settings_save_persists_the_enabled_tag_transforms(client, cfg):
    """An enabled dropdown option is stored as the existing transform list."""
    r = client.post(
        "/settings",
        data={
            "download_format": "flac",
            "max_downloads_per_sync": "5",
            "user_agent": "Harmonist/0.1 ( x@y.z )",
            "gardener_level": "off",
            "folder_cover": "never",
            "transforms": ["album_disambiguation"],
            "standardize_artist_names": "variations",
            "log_level": "info",
        },
    )
    assert r.status_code == 200
    assert "Settings saved" in r.text
    assert client.app.state.cfg.tagging.transforms == [TagTransform.ALBUM_DISAMBIGUATION]
    # As the plain strings the loader parses, not a StrEnum's repr (#516's rule).
    toml = (cfg.paths.config_dir / "harmonist.toml").read_text()
    assert 'transforms = ["album_disambiguation"]' in toml


@pytest.mark.parametrize("off_fields", [{}, {"transforms": ""}])
def test_saving_with_transforms_off_clears_the_saved_list(client, cfg, off_fields):
    """Both the dropdown's blank option and an omitted field clear the list."""
    client.app.state.cfg.tagging.transforms = [TagTransform.ALBUM_DISAMBIGUATION]

    r = client.post(
        "/settings",
        data={
            "download_format": "flac",
            "max_downloads_per_sync": "5",
            "user_agent": "Harmonist/0.1 ( x@y.z )",
            "gardener_level": "off",
            "folder_cover": "never",
            "standardize_artist_names": "variations",
            "log_level": "info",
            **off_fields,
        },
    )

    assert r.status_code == 200
    assert "Settings saved" in r.text
    assert client.app.state.cfg.tagging.transforms == []
    # Rewritten rather than left behind, or a restart would read the old set back.
    assert "transforms = []" in (cfg.paths.config_dir / "harmonist.toml").read_text()


def _post_settings(client, **fields):
    """The Settings form as a browser posts it, with `fields` overriding."""
    return client.post(
        "/settings",
        data={
            "download_format": "flac",
            "max_downloads_per_sync": "5",
            "user_agent": "Harmonist/0.1 ( x@y.z )",
            "gardener_level": "off",
            "folder_cover": "never",
            "standardize_artist_names": "variations",
            "log_level": "info",
            **fields,
        },
    )


def test_settings_save_persists_the_artist_name_settings(client, cfg):
    """#678, under Picard's own keys and values in the file, so the two tools
    can be matched by name."""
    from harmonist.transforms import ArtistNames

    r = _post_settings(
        client, standardize_artist_names="all", always_standardize_multivalue_artist="true"
    )

    assert r.status_code == 200
    live = client.app.state.cfg.tagging
    assert live.standardize_artist_names is ArtistNames.ALL
    assert live.always_standardize_multivalue_artist is True
    toml = (cfg.paths.config_dir / "harmonist.toml").read_text()
    assert 'standardize_artist_names = "all"' in toml
    assert "always_standardize_multivalue_artist = true" in toml


def test_unticking_the_list_checkbox_turns_it_off(client, cfg):
    """An unticked checkbox sends nothing, so the field's absence is "off" — and
    is written back, or a restart would read the old value."""
    client.app.state.cfg.tagging.always_standardize_multivalue_artist = True

    assert _post_settings(client).status_code == 200

    assert client.app.state.cfg.tagging.always_standardize_multivalue_artist is False
    toml = (cfg.paths.config_dir / "harmonist.toml").read_text()
    assert "always_standardize_multivalue_artist = false" in toml


def test_settings_save_rejects_an_unknown_artist_names_value(client, cfg):
    """A hand-made POST naming a choice Picard doesn't have is refused, and
    nothing is saved."""
    from harmonist.transforms import ArtistNames

    r = _post_settings(client, standardize_artist_names="variation")

    assert "Couldn't save" in r.text
    assert client.app.state.cfg.tagging.standardize_artist_names is ArtistNames.VARIATIONS


def test_settings_groups_service_controls_above_update_routing(client):
    from bs4 import BeautifulSoup

    client.app.state.cfg.artists.fanart_tv_personal_key = "abc123"

    soup = BeautifulSoup(client.get("/settings").text, "html.parser")

    section = soup.find(id="services-heading").parent
    checks = section.select("select")
    assert [field["name"] for field in checks] == [
        "gardener_level",
        "gardener_lyrics_background",
        "acoustid_background",
    ]
    for check in checks:
        assert [option.get_text(strip=True) for option in check.select("option")] == ["Off", "On"]
    assert [field["name"] for field in section.select('input[type="text"]')] == [
        "acoustid_user_key",
        "fanart_tv_personal_key",
    ]
    routing = section.find_next_sibling("section")
    assert routing.h2.get_text(strip=True) == "Update Routing"
    assert {field["name"] for field in routing.select('fieldset input[name$="_routing"]')} == {
        "gardener_routing",
        "gardener_artwork_routing",
        "gardener_lyrics_routing",
        "gardener_artist_routing",
        "artist_nfo_routing",
        "gardener_findability_routing",
    }
    assert section.select_one('a[href="https://fanart.tv/get-an-api-key/"]')
    field = section.select_one('input[name="fanart_tv_personal_key"]')
    assert field is not None and field["value"] == "abc123"
    # What lets an emptied field remove the key: the posts below send it as a
    # browser does.
    assert section.select_one('input[type="hidden"][name="fanart_tv"]') is not None


def _post_fanart_tv_key(client, key):
    """The fanart.tv field and the marker the Settings form posts beside it."""
    return _post_settings(client, fanart_tv="1", fanart_tv_personal_key=key)


def test_settings_save_keeps_a_fanart_tv_personal_key_and_uses_it_at_once(client, cfg):
    import tomllib

    r = _post_fanart_tv_key(client, " abc123 ")

    assert r.status_code == 200 and "Settings saved" in r.text
    # Identifying an artist reads it off the live config, so the next one asks with it.
    assert client.app.state.cfg.artists.fanart_tv_personal_key == "abc123"
    saved = tomllib.loads((cfg.paths.config_dir / "harmonist.toml").read_text())
    assert saved["artists"]["fanart_tv_personal_key"] == "abc123"


def test_an_emptied_fanart_tv_personal_key_is_removed(client, cfg):
    import tomllib

    client.app.state.cfg.artists.fanart_tv_personal_key = "abc123"

    # A browser posts an emptied field as nothing at all, beside the marker.
    assert _post_settings(client, fanart_tv="1").status_code == 200

    assert client.app.state.cfg.artists.fanart_tv_personal_key == ""
    saved = tomllib.loads((cfg.paths.config_dir / "harmonist.toml").read_text())
    assert saved["artists"]["fanart_tv_personal_key"] == ""


def test_a_settings_form_from_before_the_fanart_tv_section_keeps_the_key(client):
    """A Settings page left open across an upgrade posts no key at all, which
    isn't asking for it to be removed."""
    client.app.state.cfg.artists.fanart_tv_personal_key = "abc123"

    assert _post_settings(client).status_code == 200

    assert client.app.state.cfg.artists.fanart_tv_personal_key == "abc123"


def test_settings_save_refuses_a_fanart_tv_key_that_isnt_one(client, cfg):
    """It travels in a header, so it is refused with the reason, and nothing is
    written, as it is at startup."""
    r = _post_fanart_tv_key(client, "abc\r\nX-Other: 1")

    assert "Couldn't save" in r.text and "letters and digits" in r.text
    assert client.app.state.cfg.artists.fanart_tv_personal_key == ""
    toml = cfg.paths.config_dir / "harmonist.toml"
    assert not toml.exists() or "X-Other" not in toml.read_text()


def test_the_settings_page_offers_picards_artist_name_choices(client):
    """Picard's labels for Picard's three values, the saved one selected, and
    Picard's checkbox ticked to match the config."""
    from harmonist.transforms import ArtistNames

    client.app.state.cfg.tagging.standardize_artist_names = ArtistNames.ALL
    client.app.state.cfg.tagging.always_standardize_multivalue_artist = True

    html = client.get("/settings").text

    select = re.search(r'<select[^>]*name="standardize_artist_names".*?</select>', html, re.DOTALL)
    assert select
    options = re.findall(r'<option value="(\w+)"( selected)?>([^<]*)</option>', select.group(0))
    assert options == [
        ("none", "", "Do not standardize artist names"),
        ("variations", "", "Standardize artist name variations only"),
        ("all", " selected", "Standardize artist name variations and name changes"),
    ]
    checkbox = re.search(r'<input[^>]*name="always_standardize_multivalue_artist"[^>]*>', html)
    assert checkbox and " checked" in re.sub(r'"[^"]*"', '""', checkbox.group(0))


def test_the_settings_page_offers_only_download_formats_harmonist_can_tag(client):
    """The list is the config's own set of permitted formats (#627). It used to
    be typed into the template from Bandcamp's menu, WAV and AIFF included."""
    from typing import get_args

    from harmonist import config as config_mod

    client.app.state.cfg.bandcamp.download_format = "alac"

    html = client.get("/settings").text

    select = re.search(r'<select[^>]*name="download_format".*?</select>', html, re.DOTALL)
    assert select
    options = re.findall(r'<option value="([^"]*)"( selected)?', select.group(0))
    assert [v for v, _ in options] == list(get_args(config_mod.DownloadFormat))
    assert [v for v, sel in options if sel] == ["alac"]


def test_settings_save_refuses_an_untaggable_download_format(client, cfg):
    """A form saved from an old page, or a hand-made POST, still can't store
    one: it is refused with the reason, and nothing is written."""
    r = _post_settings(client, download_format="wav")

    assert "Couldn't save" in r.text
    assert client.app.state.cfg.bandcamp.download_format == "flac"
    toml = cfg.paths.config_dir / "harmonist.toml"
    assert not toml.exists() or "wav" not in toml.read_text()


def test_settings_save_rejects_an_unknown_transform(client, cfg):
    """A hand-made POST naming a transform nobody wrote is a rejection, for the
    reason an unknown gardener level is: silently dropping it would save a page
    that says the transform is off while the user asked for it on."""
    r = client.post(
        "/settings",
        data={
            "download_format": "flac",
            "max_downloads_per_sync": "5",
            "user_agent": "Harmonist/0.1 ( x@y.z )",
            "gardener_level": "off",
            "folder_cover": "never",
            "transforms": ["feat_artists_in_title"],  # not a thing
            "standardize_artist_names": "variations",
            "log_level": "info",
        },
    )

    assert r.status_code == 200
    assert "Couldn't save" in r.text
    assert client.app.state.cfg.tagging.transforms == []
    assert not (cfg.paths.config_dir / "harmonist.toml").exists()


def test_the_settings_page_offers_every_transform_there_is(client):
    """The drift check. The labels are template copy — a new `TagTransform`
    member is one `StrEnum` line away from existing in the config, in the tagger
    and in `harmonist.toml` while being unreachable from the only place a user
    would turn it on, and nothing else in the suite would notice.
    """
    from bs4 import BeautifulSoup

    html = BeautifulSoup(client.get("/settings").text, "html.parser")
    values = {o["value"] for o in html.select('select[name="transforms"] option')}
    for t in TagTransform:
        assert t.value in values


def _transform_warning(html: str) -> str | None:
    found = re.search(
        r'<p role="note" class="[^"]*transform-off-warning[^"]*">(.*?)</p>', html, re.DOTALL
    )
    return " ".join(found.group(1).split()) if found else None


def test_a_transform_that_is_on_warns_what_turning_it_off_offers(client):
    """#685. Off is a setting like any other, so unticking a saved transform
    offers to take the disambiguation out of every album title that has one —
    data the user may have wanted. The page says so beside the box; CSS shows
    it only while the box is unticked, which only a browser can see.

    And says it accurately: saving the setting writes nothing, it gives those
    albums an update. A warning that the save itself removes the titles would
    scare someone off a setting that is free to try and free to take back."""
    client.app.state.cfg.tagging.transforms = [TagTransform.ALBUM_DISAMBIGUATION]

    warning = _transform_warning(client.get("/settings").text)

    assert warning is not None and "a pending update to remove disambiguation" in warning


def test_a_transform_that_is_off_has_nothing_to_warn_about(client):
    """Turning one ON only adds to titles, so there is nothing to warn about —
    and with the box saved unticked, unticking it is not a change at all."""
    assert _transform_warning(client.get("/settings").text) is None


def test_settings_save_accepts_a_zero_download_cap(client, cfg):
    """0 is a real setting, not a rejected one: it defers every new purchase, so
    a sync still links and reconciles while downloading nothing. Settings is the
    only way to reach it since the Sync popover lost its cap field (#399)."""
    r = client.post(
        "/settings",
        data={
            "download_format": "flac",
            "max_downloads_per_sync": "0",
            "user_agent": "Harmonist/0.1 ( x@y.z )",
            "gardener_level": "off",
            "folder_cover": "never",
            "standardize_artist_names": "variations",
            "log_level": "info",
        },
    )
    assert r.status_code == 200
    assert "Settings saved" in r.text
    assert client.app.state.cfg.bandcamp.max_downloads_per_sync == 0
    assert "max_downloads_per_sync = 0" in (cfg.paths.config_dir / "harmonist.toml").read_text()


def test_settings_save_rejects_an_unknown_gardener_level(client, cfg):
    """The level is a Literal, not free text, and it decides what Harmonist does
    to a library unattended — so a value nobody defined is a rejection, never a
    quiet fall back to `off` (which would look identical to a saved setting) or
    to `review` (which would start spending the MusicBrainz budget)."""
    r = client.post(
        "/settings",
        data={
            "download_format": "flac",
            "max_downloads_per_sync": "5",
            "user_agent": "Harmonist/0.1 ( x@y.z )",
            "gardener_level": "enrich",  # #273's level, not implemented yet
            "folder_cover": "never",
            "standardize_artist_names": "variations",
            "log_level": "info",
        },
    )
    assert r.status_code == 200
    assert "Couldn't save" in r.text
    assert client.app.state.cfg.gardener.level == "off"
    assert not (cfg.paths.config_dir / "harmonist.toml").exists()


def test_settings_save_refuses_a_malformed_user_agent_before_writing_it(client, cfg):
    """#856. The format was checked only when the agent was applied, after the
    save had written it and made it live — a 500, and a file that then stopped
    the next startup. It is refused with the form it must take, and nothing is
    written."""
    before = client.app.state.cfg.musicbrainz.user_agent

    r = _post_settings(client, user_agent="Harmonist/demo")

    assert r.status_code == 200
    assert "Couldn't save" in r.text
    assert "Name/Version ( contact )" in r.text
    assert client.app.state.cfg.musicbrainz.user_agent == before
    assert not (cfg.paths.config_dir / "harmonist.toml").exists()


def _update_status_line(html: str):
    from bs4 import BeautifulSoup

    return BeautifulSoup(html, "html.parser").select_one("#update-check-status")


def test_update_check_status_shows_progress_and_the_next_batch(client, cfg, monkeypatch):
    """Where the background check is (#623): the albums it has been through this
    week, those waiting, and when the next batch runs — rendered with the page
    and by the route its line polls."""
    from harmonist import gardener
    from harmonist.config import GardenerConfig

    # Off: no line at all, and nothing polling — the level already says so.
    assert _update_status_line(client.get("/settings").text) is None

    client.app.state.cfg = cfg.model_copy(update={"gardener": GardenerConfig(level="review")})
    monkeypatch.setattr(client.app.state.scan_runner, "has_completed", lambda: True, raising=False)
    status = gardener.SweepStatus(
        matched=983,
        due=12,
        next_pass=datetime.now(UTC) + timedelta(minutes=5, seconds=30),
        backing_off=False,
    )
    monkeypatch.setattr(gardener, "status", lambda albums, **kw: status)
    for html in (client.get("/settings").text, client.get("/settings/update-check").text):
        line = _update_status_line(html)
        assert line is not None
        text = " ".join(line.text.split())
        assert (
            text
            == "971 of 983 albums checked for tag updates in the last week, 12 waiting. Next batch in 6 minutes."
        )
        assert line["hx-get"] == "/settings/update-check"
        assert line["hx-trigger"] == "every 60s"


@pytest.mark.parametrize(
    ("condition", "said"),
    [
        ("busy", "Waiting for the sync or reconcile to finish."),
        ("unscanned", "Waiting for the library scan to finish."),
        ("running", "Checking a batch now."),
        ("backing_off", "MusicBrainz isn't answering, so each batch stops at its first failure."),
    ],
)
def test_update_check_status_says_what_holds_the_next_batch(
    client, cfg, monkeypatch, condition, said
):
    from harmonist import gardener
    from harmonist.config import GardenerConfig

    client.app.state.cfg = cfg.model_copy(update={"gardener": GardenerConfig(level="review")})
    state = client.app.state
    monkeypatch.setattr(state.scan_runner, "has_completed", lambda: condition != "unscanned")
    monkeypatch.setattr(type(state.sync_runner), "is_running", condition == "busy")
    entered, release = Event(), Event()

    def held():
        entered.set()
        assert release.wait(5)

    if condition == "running":
        jobs = state.scan_runner.jobs
        assert jobs.start_async("update-check", lambda: jobs.io.run(held))
    status = gardener.SweepStatus(
        matched=10, due=0, next_pass=None, backing_off=condition == "backing_off"
    )
    monkeypatch.setattr(gardener, "status", lambda albums, **kw: status)
    try:
        if condition == "running":
            assert entered.wait(5)
        line = _update_status_line(client.get("/settings/update-check").text)
    finally:
        release.set()
        asyncio.run(state.scan_runner.jobs.wait_idle())
    assert line is not None
    assert (
        " ".join(line.text.split())
        == f"10 of 10 albums checked for tag updates in the last week. {said}"
    )


@pytest.mark.parametrize(
    ("offset", "said"),
    [
        (timedelta(seconds=-5), "any moment now"),
        (timedelta(seconds=20), "in 1 minute"),
        (timedelta(minutes=9, seconds=1), "in 10 minutes"),
        (timedelta(hours=1, minutes=5), "in 2 hours"),
    ],
)
def test_until_rounds_remaining_time_up(offset, said):
    from harmonist.web.main import _until

    assert _until(datetime.now(UTC) + offset) == said


@pytest.fixture
def zone(monkeypatch):
    """Run under a `TZ`, as the container does, restoring the process's zone."""

    def use(name: str) -> None:
        monkeypatch.setenv("TZ", name)
        time.tzset()

    yield use
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize(
    ("tz", "at", "short", "exact"),
    [
        (
            "America/New_York",
            datetime(2026, 10, 26, 11, 15, 14, tzinfo=UTC),
            "Oct 26 07:15",
            "2026-10-26 07:15:14 EDT (11:15:14 UTC)",
        ),
        # The local date, not the UTC one, when the zone puts it on another day.
        (
            "America/New_York",
            datetime(2026, 10, 26, 0, 5, 6, tzinfo=UTC),
            "Oct 25 20:05",
            "2026-10-25 20:05:06 EDT (00:05:06 UTC)",
        ),
        # A single-digit day keeps the column's width.
        (
            "UTC",
            datetime(2026, 3, 5, 4, 15, 23, tzinfo=UTC),
            "Mar \N{FIGURE SPACE}5 04:15",
            "2026-03-05 04:15:23 UTC",
        ),
    ],
)
def test_times_are_shown_in_the_tz_zone(zone, tz, at, short, exact):
    from harmonist.web.main import _local_stamp, _local_time

    zone(tz)
    assert _local_time(at) == short
    assert _local_stamp(at) == exact


def test_activity_feed_rows_carry_a_local_date(client, cfg, zone):
    zone("America/New_York")
    activity.clear()
    activity.record("Sync finished")
    ts = activity.recent()[0].ts
    local = ts.astimezone(ZoneInfo("America/New_York"))

    body = client.get("/activity").text
    shown = f"{local:%b} {local.day:\N{FIGURE SPACE}>2} {local:%H:%M}"
    assert re.search(rf"<time[^>]*>\s*{shown}\s*</time>", body)
    assert f"{ts:%H:%M:%S} UTC)" in body


def test_an_unknown_tz_is_a_warning(zone, caplog):
    from harmonist.web.main import _check_timezone

    zone("America/New_York")
    _check_timezone()
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    zone("Mars/Olympus_Mons")
    _check_timezone()
    assert "TZ=Mars/Olympus_Mons" in caplog.records[-1].getMessage()
    assert caplog.records[-1].levelno == logging.WARNING


def test_tasks_shows_scanning_placeholder_while_scanning(client, cfg, monkeypatch):
    """While the background scan is in progress and the snapshot is empty, the
    inbox shows a 'Scanning…' placeholder with live counts (not 'Inbox empty')."""
    runner = client.app.state.scan_runner
    monkeypatch.setattr(
        runner,
        "status",
        lambda: {
            "state": "scanning",
            "dirs_scanned": 42,
            "albums_found": 10,
            "artists_found": 7,
            "started_at": None,
            "finished_at": None,
            "last_error": None,
        },
    )
    r = client.get("/tasks")  # no albums on disk → empty snapshot
    assert "Scanning your library" in r.text
    # The counts as they climb, artists among them (#997).
    from bs4 import BeautifulSoup

    progress = " ".join(BeautifulSoup(r.text, "html.parser").get_text(" ").split())
    assert "42 directories · 10 albums · 7 artists found" in progress
    assert "Inbox is empty" not in r.text

    # Only until there is a library to show (#1443): a later scan leaves the
    # Inbox alone, even when none of what it lists is an album's own card.
    _make_tagged_album(cfg, "DoneOne", mbid="rel-1", tagged_at=datetime.now(UTC), item_id=100)
    r = client.get("/tasks")
    assert "Scanning your library" not in r.text
    assert "every album in your library is fully tagged" in r.text


def test_engaged_lifespan_serves_background_scan_snapshot(cfg):
    """With the lifespan running (TestClient as a context manager), the
    background scanner engages and routes serve its snapshot — not a
    request-time scan. The /scan/status endpoint reports progress.

    Startup also auto-kicks a reconcile pass the moment the first scan
    completes, and /tasks deliberately replaces the album cards with a
    "Sorting your library…" progress panel while reconcile is running — so
    asserting on /tasks right after the scan reports "done" raced that pass
    (the issue #52 flake: near-instant locally, but a late-scheduled thread
    on a loaded CI runner left it mid-pass). Wait for full startup
    quiescence — scan done AND the reconcile pass finished — first."""
    import time as _time

    _make_album(cfg, "BgAlbum")  # present before startup → initial scan finds it
    with TestClient(create_app(cfg), headers={"HX-Request": "true"}) as client:
        status: dict = {}
        reconcile: dict = {}
        for _ in range(200):
            status = client.get("/scan/status").json()
            reconcile = client.get("/reconcile/status").json()
            # finished_at set ⇒ the startup reconcile ran to completion (its
            # initial state is also "idle", so "idle" alone can't tell
            # not-yet-started from done).
            if (
                status["state"] == "done"
                and reconcile["state"] == "idle"
                and (reconcile["finished_at"] is not None)
            ):
                break
            _time.sleep(0.02)
        assert status["state"] == "done"
        assert status["albums_found"] == 1
        assert reconcile["state"] == "idle" and reconcile["finished_at"] is not None
        # /tasks serves the snapshot the background scan produced.
        assert "BgAlbum" in client.get("/tasks").text


def test_a_periodic_rescan_is_skipped_while_a_sync_or_reconcile_is_running():
    """The watcher waits for the music dir to go quiet so it can never scan
    mid-copy; a timer has no such instinct. A rescan landing halfway through a
    sync would read a part-written album directory and record Harmonist as
    having "started tracking" a folder that was still being written — a
    permanent Activity entry about a transient."""
    from harmonist.web.main import _periodic_rescan_if_idle

    class _Runner:
        def __init__(self, running: bool) -> None:
            self.is_running = running

    class _Scan:
        def __init__(self) -> None:
            self.rescans = 0

        def request_quiet_rescan(self) -> None:
            self.rescans += 1

    idle, busy = _Runner(False), _Runner(True)
    scan = _Scan()

    def tick(sync, reconcile) -> None:
        _periodic_rescan_if_idle(cast("Any", sync), cast("Any", reconcile), cast("Any", scan))

    tick(idle, idle)
    assert scan.rescans == 1  # the ordinary case: nothing else is happening

    tick(busy, idle)  # sync running
    tick(idle, busy)  # reconcile running
    tick(busy, busy)
    assert scan.rescans == 1


def test_an_album_that_appears_on_disk_is_picked_up_without_being_announced(cfg, monkeypatch):
    """An album dropped into the library with nothing in the app asking for a
    scan (#151) — no click, no mutation, no watcher event — turns up in the
    inbox anyway. On a network mount, where inotify delivers nothing at all
    (#152), the timer is the only thing that ever will.

    And it does so INVISIBLY: the rescan never reports "scanning", because that
    status dims the inbox and turns off pointer events until the scan finishes.
    A lock the user set in motion is protection; one that arrives hourly on a
    timer, under their cursor, is not.

    The settle delay is absurdly high so that even if the watcher did see the
    new folder, its rescan could not land inside the test — what happens here
    can only be the periodic rescan's doing."""
    import time as _time

    import harmonist.web.main as main_mod

    # The real interval is an hour and deliberately not configurable, so the
    # test shortens the constant rather than a setting.
    monkeypatch.setattr(main_mod, "_RESCAN_INTERVAL", timedelta(seconds=0.05))
    cfg.library = LibraryConfig(watch_settle_seconds=1000)
    _make_album(cfg, "Present")

    with TestClient(create_app(cfg), headers={"HX-Request": "true"}) as client:
        # Wait for startup to go quiet so only the timer can pick up the new album.
        for _ in range(200):
            scan = client.get("/scan/status").json()
            reconcile = client.get("/reconcile/status").json()
            if scan["state"] == "done" and reconcile["finished_at"] is not None:
                break
            _time.sleep(0.02)
        first = client.get("/scan/status").json()["seq"]
        assert first >= 1
        assert "Arrived" not in client.get("/tasks").text

        before = client.get("/scan/status").json()

        _make_album(cfg, "Arrived")

        for _ in range(250):
            if client.get("/scan/status").json()["seq"] > first:
                break
            _time.sleep(0.02)
        after = client.get("/scan/status").json()
        assert after["seq"] > first
        assert "Arrived" in client.get("/tasks").text

        # Nothing about the rescan reached the status EXCEPT the counter saying a
        # new snapshot exists. Asserted as "the whole status is otherwise
        # untouched" rather than "state was never 'scanning'": a rescan that took
        # the status would hold it for milliseconds here, so polling for the
        # word could miss it and the assertion would be unable to fail. A
        # published status leaves its marks — a fresh started_at, its own
        # progress counters — and this compares all of them at once.
        assert {k: v for k, v in after.items() if k != "seq"} == {
            k: v for k, v in before.items() if k != "seq"
        }


def test_album_page_re_reads_the_album_from_disk(cfg, monkeypatch):
    """The album page shows what is on disk NOW, not what the last scan saw
    (#151). This is the page where the user decides whether to re-tag, and on a
    network mount the watcher never fires — so without the per-album refresh
    that decision can be made against a reading taken at startup.

    The watcher is muzzled for the duration (`request_scan` no-ops), so nothing
    but the refresh itself can explain the new reading — and the scan sequence
    is asserted unchanged to say so a second way."""
    import time as _time

    from harmonist.web.scan_runner import ScanRunner

    d = _make_album(cfg, "Refreshed")
    monkeypatch.setattr(ScanRunner, "request_scan", lambda self: None)

    with TestClient(create_app(cfg), headers={"HX-Request": "true"}) as client:
        for _ in range(200):
            if client.get("/scan/status").json()["state"] == "done":
                break
            _time.sleep(0.02)
        album_id = _id_for(cfg, d)  # after create_app: it sets the registry root
        seq = client.get("/scan/status").json()["seq"]
        assert "Refreshed" in client.get(f"/album/{album_id}").text

        # The album title is corrected in Picard — the exact case #151 names.
        audio = MP4(d / "01 Track.m4a")
        audio["\xa9alb"] = ["Corrected In Picard"]
        audio.save()

        page = client.get(f"/album/{album_id}").text
        assert "Corrected In Picard" in page
        assert client.get("/scan/status").json()["seq"] == seq  # no scan ran


def test_app_attribute_is_memoized(monkeypatch):
    """`harmonist.web.main.app` builds the app once and caches it — repeated
    access (uvicorn does this at startup) must not run create_app() twice."""
    import harmonist.web.main as m

    calls: list = []

    def fake_create_app():
        calls.append(1)
        return object()

    monkeypatch.setattr(m, "create_app", fake_create_app)
    monkeypatch.setattr(m, "_app_singleton", None)
    first = m.app
    second = m.app
    assert first is second
    assert len(calls) == 1


def test_erase_sidecars_is_audited_per_album(client, cfg):
    """Erasing sidecars is the most destructive thing Harmonist does — every
    album's identity, match candidate and purchase link at once — and it had no
    audit record. One line per sidecar names which albums lost one; a bare count
    would say a nuke happened but not what it took."""
    from harmonist import activity_store
    from harmonist import sidecar as scmod
    from harmonist.activity_store import Source

    a = _make_album(cfg, "NukedOne")
    b = _make_album(cfg, "NukedTwo")
    scmod.write(a, Sidecar(mb_release_id="rel-a"))
    scmod.write(b, Sidecar(mb_release_id="rel-b"))
    activity_store.clear()

    assert client.post("/settings/erase-sidecars").status_code == 200

    rows = [e.message for e in activity_store.recent(50, source=Source.AUDIT)]
    deletes = [m for m in rows if m.startswith("sidecar.delete ")]
    assert len(deletes) == 2
    assert any("rel-a" in m for m in deletes) and any("rel-b" in m for m in deletes)
    assert any(m.startswith("sidecar.delete_all") and "removed=2" in m for m in rows)


def test_erase_sidecars_counts_and_reports_ones_it_could_not_delete(cfg, caplog):
    """The "Erased N sidecar(s)" count must not over-report. A sidecar that fails to
    unlink was skipped silently and left out of the count, so the user believed
    the nuke was complete while that album kept its identity (#104)."""
    from harmonist import sidecar as scmod

    a = _make_album(cfg, "Deletable")
    b = _make_album(cfg, "Stubborn")
    scmod.write(a, Sidecar(mb_release_id="rel-a"))
    scmod.write(b, Sidecar(mb_release_id="rel-b"))

    stubborn = scmod.sidecar_path(b)
    real_unlink = Path.unlink

    def selective_unlink(self, *args, **kwargs):
        if self == stubborn:
            raise OSError("permission denied")
        return real_unlink(self, *args, **kwargs)

    with mock.patch.object(Path, "unlink", selective_unlink), caplog.at_level("ERROR"):
        removed = scmod.delete_all(cfg.paths.music_dir)

    assert removed == 1, "the undeletable sidecar must not be counted as erased"
    assert scmod.sidecar_path(b).exists()
    assert any("could not be deleted" in r.message for r in caplog.records)


def test_erase_sidecars_removes_only_sidecars(client, cfg):
    from harmonist import sidecar as scmod

    d = _make_album(cfg, "Erasable")
    scmod.write(d, Sidecar(mb_release_id="rel-x"))
    assert scmod.has_sidecar(d)
    audio = d / "01 Track.m4a"
    assert audio.exists()

    r = client.post("/settings/erase-sidecars")
    assert r.status_code == 200
    assert "erased" in r.text.lower()
    # sidecar gone, audio untouched
    assert not scmod.has_sidecar(d)
    assert audio.exists()


def test_erase_sidecars_clears_bandcampsync_checkpoint(client, cfg):
    """Nuke also forgets the sync checkpoint so the next sync re-pages the
    whole collection. ignores.txt is left alone (not a re-download)."""
    state_file = cfg.paths.music_dir / ".bandcampsync-state.json"
    state_file.write_text('{"last_seen_token": "x"}')
    ignores = cfg.paths.config_dir / "ignores.txt"
    ignores.write_text("123  # keep me\n")

    r = client.post("/settings/erase-sidecars")
    assert r.status_code == 200
    assert not state_file.exists()  # checkpoint cleared
    assert "checkpoint reset" in r.text
    assert ignores.read_text() == "123  # keep me\n"  # ignores untouched


def test_settings_shows_sidecar_count(client, cfg):
    from harmonist import sidecar as scmod

    d = _make_album(cfg, "Counted")
    scmod.write(d, Sidecar(mb_release_id="rel-y"))
    r = client.get("/settings")
    assert "Erase sidecars" in r.text
    assert "Maintenance" in r.text


def test_library_compare_renders_the_tracklist(client, cfg, monkeypatch):
    """The on-demand comparison fetches MB and renders the per-track table."""
    d = _make_tagged_album(cfg, "Verifyme", mbid="rel-verify", tagged_at=datetime.now(UTC))

    def fake_release(mbid):
        return {
            "id": mbid,
            "title": "Verifyme",
            "medium-list": [
                {
                    "position": "1",
                    "track-list": [{"id": "t1", "title": "Track 1", "length": "1000"}],
                }
            ],
        }

    monkeypatch.setattr("harmonist.web.main.mb_lookup.fetch_release", fake_release)
    r = client.get(f"/library/{_id_for(cfg, d)}/compare")
    assert r.status_code == 200
    assert "track-diff" in r.text
    assert "Track 1" in r.text  # MusicBrainz's title for the one track


def test_a_length_difference_is_stated_but_never_offered_as_a_change(client, cfg, monkeypatch):
    """#550, at the rung that renders it.

    `test_compare` owns the half that decides a length is not a finding. This is
    the table's half: the two lengths sit on ONE line, and the MusicBrainz line
    beneath — which lists what a re-tag would write — carries nothing, because a
    length is never something it would write.

    The count is the assertion, not the presence. The behaviour being replaced
    drew MusicBrainz's length on that purple line under a hexagon, so a test that
    merely looked for "3:07" somewhere would have passed on the bug.
    """
    from bs4 import BeautifulSoup

    d = _make_tagged_album(cfg, "Skewed", mbid="rel-skew", tagged_at=datetime.now(UTC))

    def fake_release(mbid):
        return {
            "id": mbid,
            "title": "Skewed",
            "medium-list": [
                {
                    "position": "1",
                    # Minutes away from the fixture's own second-long audio, so
                    # this is unambiguously outside LENGTH_TOLERANCE_MS rather
                    # than near it.
                    # The release-track id the fixture's file already carries,
                    # so the two are PAIRED — an unpaired file is a missing track
                    # beside an extra one, which has no length to compare at all.
                    "track-list": [{"id": "rt-1", "title": "Track 1", "length": "187000"}],
                }
            ],
        }

    monkeypatch.setattr("harmonist.web.main.mb_lookup.fetch_release", fake_release)
    # Deliberately collide with the duration's text in the page's MB timestamp.
    monkeypatch.setattr(
        "harmonist.web.main.mb_cache.fetched_at",
        lambda _mbid: datetime(2026, 9, 24, 16, 33, 7, tzinfo=UTC),
    )
    body = client.get(f"/library/{_id_for(cfg, d)}/compare").text

    # The column earns its place and carries MusicBrainz's figure...
    assert ">MusicBrainz</th>" in body
    # ...once. The behaviour being replaced put it on the purple line under a
    # hexagon, so a second copy here means the row is still stating it as a
    # pending change.
    table = BeautifulSoup(body, "html.parser").select_one("table.track-diff")
    assert table is not None
    assert table.get_text().count("3:07") == 1
    # The heading explains itself on hover, and so does the FIGURE — the numbers
    # are what raise the question and where the reader's pointer already is, and
    # a heading several rows up is not somewhere anyone thinks to hover.
    #
    # Matched as whole elements rather than as a loose substring, so each
    # sentence is pinned to the element that carries it: the note is one string
    # that would otherwise be "found" anywhere in the markup and prove nothing
    # about where it is.
    note = r'title="One track is a different length[^"]*"'
    assert re.search(rf"<th[^>]*track-diff__advisory\"[^>]*{note}[^>]*>MusicBrainz</th>", body)
    assert re.search(rf"<td[^>]*track-diff__advisory\"[^>]*{note}[^>]*>\s*3:07", body)


def test_the_page_names_its_two_sections_by_scope(client, cfg, monkeypatch):
    """#553. The headings and the note have to use one vocabulary, because they
    are one statement in two places — which is the same rule #373 wrote for the
    note and the table it sits over.

    "Tags" over a section whose neighbour is "Tracks" contrasts tags with
    tracks, and they are not opposites: a track's rows are tags too. What
    separates them is SCOPE, and both halves say so now.

    Asserted together in one test on purpose. Either half alone can be renamed
    without anything going red, and the pair drifting apart is the defect.
    """
    d = _make_tagged_album(cfg, "Scoped", mbid="rel-scope", tagged_at=datetime.now(UTC))
    audio = MP4(d / "01 Track.m4a")
    audio["----:com.apple.iTunes:MusicBrainz Release Track Id"] = [b"t1"]
    audio.save()
    monkeypatch.setattr(
        "harmonist.web.main.mb_lookup.fetch_release", lambda mbid: _release_with_metadata(mbid)
    )
    aid = _id_for(cfg, d)

    page = client.get(f"/album/{aid}").text
    note = client.get(f"/library/{aid}/compare").text

    assert re.search(r"<h2[^>]*>Album</h2>", page)
    assert re.search(r"<h2[^>]*>Tracks</h2>", page), "the pair, not just one of them"
    assert "album tags" in note


def test_a_tag_the_re_tag_would_delete_says_so(client, cfg, monkeypatch):
    """#552. MusicBrainz has a counterpart for the field and simply no value, so
    a re-tag REMOVES what the files carry. That is a finding (#340) — the panel
    counts it and `owned.diff` puts it in the plan, which is what raises the
    album's Update available flag.

    It was drawn as a plain line, identical to a tag that matches, because
    ONLY_DISK fell into the panel's catch-all `{% elif f.disk %}` branch. The
    page said "2 of 18 tags differ" over one visible mark and flagged an update
    whose entire content it never showed.

    The real case, values and all: 9980's files carry the 2012 CD's barcode
    while naming the 2012 digital release, which has none. A synthetic value
    would test the same branch, but this is the shape the bug was found in and
    it says why the case is ordinary rather than exotic.
    """
    d = _make_tagged_album(cfg, "Stale", mbid="rel-stale", tagged_at=datetime.now(UTC))
    audio = MP4(d / "01 Track.m4a")
    audio[ATOM_BARCODE] = [b"3760180501052"]
    audio.save()

    def fake_release(mbid):
        # No `barcode` key at all, which is what a digital release looks like.
        return {
            "id": mbid,
            "title": "Stale",
            "medium-list": [{"position": "1", "track-list": [{"id": "rt-1", "title": "Track 1"}]}],
        }

    monkeypatch.setattr("harmonist.web.main.mb_lookup.fetch_release", fake_release)
    body = client.get(f"/library/{_id_for(cfg, d)}/compare").text

    # The value is still stated — it is the user's, and the page must not quietly
    # drop the tag it is about to say goodbye to.
    assert "3760180501052" in body
    # ...and it is marked as going. Matched inside the Barcode row's own <dd>, so
    # the mark is pinned to this field rather than found anywhere in the markup:
    # "removed" is a word the tracklist band also emits.
    row = re.search(r"<dt>Barcode</dt>\s*<dd>(.*?)</dd>", body, re.DOTALL)
    assert row, body
    assert "3760180501052" in row.group(1)
    assert "tag-fields__removed" in row.group(1)
    # ...with the hexagon after the outline, as every change MusicBrainz
    # brings is marked (#1124). This branch passes no `why` of its own.
    from bs4 import BeautifulSoup

    mark = BeautifulSoup(row.group(1), "html.parser").select_one(
        ".tag-fields__removed .tag-absent + .mb-mark"
    )
    assert mark, row.group(1)
    assert mark["aria-label"] == "MusicBrainz's value"


def test_library_compare_escapes_mb_error_text(client, cfg, monkeypatch):
    """#142: the compare panel's fetch-failure fragment escapes the MB message."""
    d = _make_tagged_album(cfg, "Hostile", mbid="rel-hostile", tagged_at=datetime.now(UTC))

    def boom(mbid):
        raise mb_lookup.MBError("MB ResponseError: <img src=x onerror=alert(1)>")

    monkeypatch.setattr("harmonist.web.main.mb_lookup.fetch_release", boom)

    r = client.get(f"/library/{_id_for(cfg, d)}/compare")
    assert r.status_code == 200
    assert "<img" not in r.text
    assert "&lt;img src=x onerror=alert(1)&gt;" in r.text
    assert "Couldn't fetch from MusicBrainz" in r.text


# ---------- the per-field tag comparison on the album page (#106) ----------


def _release_with_metadata(mbid="rel-cmp"):
    """A release carrying the album-level fields the panel shows."""
    return {
        "id": mbid,
        "title": "Obreel",
        "date": "2019-03-15",
        "artist-credit": [{"artist": {"id": "a1", "name": "Galán, Spieth & Guentner"}}],
        # `title` so the release-group row has a name to render instead of its
        # MBID (#298); MusicBrainz always sends one with the `release-groups`
        # include, and a fixture without it exercises only the fallback.
        "release-group": {"id": "rg-1", "title": "Obreel", "primary-type": "Album"},
        "label-info-list": [{"label": {"name": "Dial Records"}, "catalog-number": "DIAL 042"}],
        "medium-list": [
            {
                "position": "1",
                "format": "Digital Media",
                "track-list": [{"id": "t1", "title": "Kaskade", "length": "1000"}],
            }
        ],
    }


def test_album_page_compares_tags_field_by_field(client, cfg, monkeypatch):
    """#106: the album panel shows each field against what tagging would write.
    Absent-on-disk fields render as MusicBrainz values, not as conflicts."""
    from bs4 import BeautifulSoup

    d = _make_tagged_album(cfg, "Obreel", mbid="rel-cmp", tagged_at=datetime.now(UTC))
    audio = MP4(d / "01 Track.m4a")
    audio["----:com.apple.iTunes:MusicBrainz Release Track Id"] = [b"t1"]
    audio.save()
    monkeypatch.setattr(
        "harmonist.web.main.mb_lookup.fetch_release", lambda mbid: _release_with_metadata(mbid)
    )

    body = client.get(f"/library/{_id_for(cfg, d)}/compare").text

    assert "tags differ" in body  # the note's count, now in the album panel
    assert "Dial Records" in body and "DIAL 042" in body
    # A MusicBrainz-only value says so without relying on its colour: a
    # placeholder stands for the file's missing value, named for a reader who
    # can't see it, before MusicBrainz's (#1103).
    label: Any = BeautifulSoup(body, "html.parser").find("dt", string="Label")
    label = label.find_next_sibling("dd")
    assert _pair_shape(label) == ["tag-absent", "tag-fields__arrow", "tag-fields__mb"]
    assert label.select_one(".tag-absent")["aria-label"] == "Not in your files"
    assert label.select_one(".tag-fields__mb").get_text(strip=True) == "Dial Records"
    for label in ("Album", "Album artist", "Date", "Label", "Cat. no."):
        assert f"<dt>{label}</dt>" in body, f"missing field row: {label}"


def test_musicbrainz_ids_read_as_names_and_link_to_musicbrainz(client, cfg, monkeypatch):
    """#298: the id rows carried three lines of raw hex in a panel whose whole
    job is to be scannable. They now say what the id stands for and link to it.

    The id itself is still what the row is about, so it stays reachable in the
    link's tooltip — and it must never be the visible text of a row MusicBrainz
    has named, which is what the negative assertion pins.
    """
    d = _make_tagged_album(cfg, "Obreel", mbid="rel-cmp", tagged_at=datetime.now(UTC))
    monkeypatch.setattr(
        "harmonist.web.main.mb_lookup.fetch_release", lambda mbid: _release_with_metadata(mbid)
    )

    body = client.get(f"/library/{_id_for(cfg, d)}/compare").text

    assert "<dt>Album artist IDs</dt>" in body
    assert "<dt>Release group</dt>" in body
    assert 'href="https://musicbrainz.org/artist/a1"' in body
    assert 'href="https://musicbrainz.org/release-group/rg-1"' in body
    # The name is the link text, and the id is only in the tooltip.
    assert ">Galán, Spieth &amp; Guentner</a>" in body
    assert ">a1</a>" not in body and ">rg-1</a>" not in body


def test_an_id_musicbrainz_cannot_name_stays_raw(client, cfg, monkeypatch):
    """The guard that keeps a difference from reading as a match.

    Names come from the release just fetched, so only MusicBrainz's side of a
    differing row has one. Rendering the name on both sides would put the same
    text above and below itself on the one row where the ids genuinely disagree
    — a merge, or a re-credited release — and hide the finding completely.
    """
    from harmonist import tagger as tagger_mod

    d = _make_tagged_album(cfg, "Obreel", mbid="rel-cmp", tagged_at=datetime.now(UTC))
    _set_owned_tag(d, "----:com.apple.iTunes:MusicBrainz Release Track Id", "t1")
    tagger_mod.tag_album(d, _release_with_metadata())  # files now carry artist a1
    recredited = _release_with_metadata() | {
        "artist-credit": [{"artist": {"id": "a2", "name": "Someone Else"}}]
    }
    monkeypatch.setattr("harmonist.web.main.mb_lookup.fetch_release", lambda mbid: recredited)

    body = client.get(f"/library/{_id_for(cfg, d)}/compare").text

    assert ">Someone Else</a>" in body  # MusicBrainz's side is named
    assert ">a1</a>" in body  # ours is the hex, because that is all we know
    assert 'class="mbid mbid--raw"' in body


def _set_owned_tag(album_dir: Path, atom: str, value: str) -> None:
    """Put `value` in every track's `atom` — a tag written by something other
    than Harmonist, which is what Picard with a non-default setting is."""
    for f in sorted(album_dir.glob("*.m4a")):
        audio = MP4(f)
        audio[atom] = [value.encode("utf-8")]
        audio.save()


def _three_country_release(mbid="rel-cmp"):
    """The release #329 was raised about, trimmed: issued in Germany, then the
    UK, then the US. `country` and `date` carry the German event alone."""
    return _release_with_metadata(mbid) | {
        "country": "DE",
        "date": "2013-06-07",
        "release-event-list": [
            {"date": "2013-06-07", "area": {"name": "Germany", "iso-3166-1-code-list": ["DE"]}},
            {
                "date": "2013-06-10",
                "area": {"name": "United Kingdom", "iso-3166-1-code-list": ["GB"]},
            },
            {
                "date": "2013-06-11",
                "area": {"name": "United States", "iso-3166-1-code-list": ["US"]},
            },
        ],
    }


def test_the_country_row_names_every_country_the_release_came_out_in(client, cfg, monkeypatch):
    """#329: a release issued in three countries read as though MusicBrainz knew
    of one, because the tag holds one and the row showed only the tag.

    The tag is still one code, and must be — Picard's `releasecountry` is a
    scalar too. What is added sits BESIDE it: the other countries, and the dates
    that go with them, which is also the answer to why the Date row says June 7.
    """
    d = _make_tagged_album(cfg, "Obreel", mbid="rel-cmp", tagged_at=datetime.now(UTC))
    monkeypatch.setattr(
        "harmonist.web.main.mb_lookup.fetch_release", lambda mbid: _three_country_release(mbid)
    )

    body = client.get(f"/library/{_id_for(cfg, d)}/compare").text

    assert "DE, GB, US" in body
    assert "MusicBrainz lists 3 release events" in body
    for area, date in (
        ("Germany", "2013-06-07"),
        ("United Kingdom", "2013-06-10"),
        ("United States", "2013-06-11"),
    ):
        assert area in body and date in body
    # The value the tagger will write is untouched by any of it: the row's own
    # value is still the bare code, and the list is a sibling of it rather than
    # something the tag grew into.
    cell = re.search(r"<dt>Country</dt>\s*<dd>(.*?)</dd>", body, re.DOTALL)
    assert cell, "no Country row"
    assert re.search(r'class="tag-fields__mb">DE<', cell.group(1))
    assert 'class="tag-fields__more"' in cell.group(1)


def test_one_release_country_gets_no_annotation(client, cfg, monkeypatch):
    """The everyday album. One event says nothing the Country row didn't, and a
    pill on every album in the library would be noise rather than information.

    A live path could produce this markup — the test above asserts it present on
    the same row of the same page — so its absence here is a real check.
    """
    d = _make_tagged_album(cfg, "Obreel", mbid="rel-cmp", tagged_at=datetime.now(UTC))
    one_event = _release_with_metadata() | {
        "country": "DE",
        "release-event-list": [
            {"date": "2013-06-07", "area": {"name": "Germany", "iso-3166-1-code-list": ["DE"]}}
        ],
    }
    monkeypatch.setattr("harmonist.web.main.mb_lookup.fetch_release", lambda mbid: one_event)

    body = client.get(f"/library/{_id_for(cfg, d)}/compare").text

    assert "<dt>Country</dt>" in body
    assert "release events" not in body


def test_a_second_release_country_is_not_reported_as_a_difference(client, cfg, monkeypatch):
    """#346, on the page: a file carrying "GB" for a release MusicBrainz issued
    in DE, GB and US is not out of date — Picard writes whichever country
    `preferred_release_countries` names, and all three are true of the release.

    The web rung rather than the tagger's, because the failure this guards is
    the two surfaces disagreeing: the Library offering no update while the panel
    still drew an arrow through the value would leave the page reporting a
    difference the Library had already decided was not one.
    """
    from harmonist import gardener
    from harmonist import tagger as tagger_mod

    d = _make_tagged_album(cfg, "Obreel", mbid="rel-cmp", tagged_at=datetime.now(UTC))
    release = _three_country_release()
    _set_owned_tag(d, "----:com.apple.iTunes:MusicBrainz Release Track Id", "t1")
    tagger_mod.tag_album(d, release)  # files now carry DE, MusicBrainz's first
    _set_owned_tag(d, ATOM_MB_ALBUM_COUNTRY, "GB")  # …as Picard would have
    monkeypatch.setattr("harmonist.web.main.mb_lookup.fetch_release", lambda mbid: release)

    body = client.get(f"/library/{_id_for(cfg, d)}/compare").text

    cell = re.search(r"<dt>Country</dt>\s*<dd>(.*?)</dd>", body, re.DOTALL)
    assert cell, "no Country row"
    assert "tag-fields__arrow" not in cell.group(1), "GB vs DE drawn as a difference"
    # …and the Library agrees. On the flag rather than on `plan.empty`, since
    # #545: the entry stays in the plan so a re-tag can record and undo the
    # rewrite, and what the two surfaces have to agree about is whether this is
    # an update to take — not whether a write would touch the field.
    assert gardener.verdict_for(tagger_mod.plan_album(d, release)) is None


def test_a_country_the_release_never_names_is_still_a_difference(client, cfg, monkeypatch):
    """The limit of that tolerance, on the page. "JP" is not one of this
    release's countries, so the row draws the arrow it should."""
    from harmonist import tagger as tagger_mod

    d = _make_tagged_album(cfg, "Obreel", mbid="rel-cmp", tagged_at=datetime.now(UTC))
    release = _three_country_release()
    _set_owned_tag(d, "----:com.apple.iTunes:MusicBrainz Release Track Id", "t1")
    tagger_mod.tag_album(d, release)
    _set_owned_tag(d, ATOM_MB_ALBUM_COUNTRY, "JP")
    monkeypatch.setattr("harmonist.web.main.mb_lookup.fetch_release", lambda mbid: release)

    body = client.get(f"/library/{_id_for(cfg, d)}/compare").text

    cell = re.search(r"<dt>Country</dt>\s*<dd>(.*?)</dd>", body, re.DOTALL)
    assert cell and "tag-fields__arrow" in cell.group(1)


def test_the_release_row_is_gone_from_the_comparison(client, cfg, monkeypatch):
    """#298 drops it: the comparison is fetched BY the release id the sidecar
    names, and the album header already shows and links that release, so the row
    matched on every album in the library bar one case.

    That case is a MusicBrainz merge, where the fetch redirects and returns a
    different id than the one asked for. It is not lost, and since #361 it is
    not a row anywhere either: the page says it in prose, as a finding of the
    album's own (#566). The box is scoped by `compare.PANEL_FIELDS`, which
    names `mb_album_id` for that reason — take it out and this row comes back,
    which is what the second half here would see.
    """
    d = _make_tagged_album(cfg, "Obreel", mbid="rel-cmp", tagged_at=datetime.now(UTC))
    monkeypatch.setattr(
        "harmonist.web.main.mb_lookup.fetch_release", lambda mbid: _release_with_metadata(mbid)
    )

    body = client.get(f"/library/{_id_for(cfg, d)}/compare").text
    assert "<dt>MusicBrainz release</dt>" not in body

    # A second album whose release comes back under a different id than its
    # sidecar asked for. Its own album, not a re-fetch of the one above — that
    # one's release is in the cache now, and the second read would be served
    # from it (#127).
    merged = _make_tagged_album(cfg, "Merged", mbid="rel-old", tagged_at=datetime.now(UTC))
    monkeypatch.setattr(
        "harmonist.web.main.mb_lookup.fetch_release",
        lambda mbid: _release_with_metadata("rel-survivor"),
    )

    body = client.get(f"/library/{_id_for(cfg, merged)}/compare").text
    assert "<dt>MusicBrainz release</dt>" not in body
    # Said once, where it belongs: the finding names the merge and links the
    # release MusicBrainz now serves. `test_mb_merge.py` owns the rest of it.
    assert "merged this release" in body
    assert "https://musicbrainz.org/release/rel-survivor" in body


def test_a_small_difference_is_marked_inside_the_value(client, cfg, monkeypatch):
    """The reason in-value emphasis exists: a bare year against a full date
    differs by six characters that are invisible without marking."""
    d = _make_tagged_album(cfg, "Obreel", mbid="rel-cmp", tagged_at=datetime.now(UTC))
    from mutagen.mp4 import MP4

    audio = MP4(min(d.glob("*.m4a")))
    audio["\xa9day"] = ["2019"]  # MB says 2019-03-15
    audio.save()
    monkeypatch.setattr(
        "harmonist.web.main.mb_lookup.fetch_release", lambda mbid: _release_with_metadata(mbid)
    )

    body = client.get(f"/library/{_id_for(cfg, d)}/compare").text
    assert '<em class="diff-run">-03-15</em>' in body


def test_tracks_disagreeing_about_a_field_are_counted_not_hidden(client, cfg, monkeypatch):
    """An album tagged unevenly still gets a comparison — annotated with how
    many tracks back the value shown, and the outliers named on hover."""
    import shutil

    from mutagen.mp4 import MP4

    d = _make_tagged_album(cfg, "Uneven", mbid="rel-cmp", tagged_at=datetime.now(UTC))
    first = d / "01 Track.m4a"
    for n in (2, 3):
        shutil.copy(first, d / f"0{n} Track.m4a")
    # Two tracks agree with MusicBrainz, the third doesn't.
    for f in (first, d / "02 Track.m4a"):
        audio = MP4(f)
        audio["aART"] = ["Galán, Spieth & Guentner"]
        audio.save()
    odd = d / "03 Track.m4a"
    audio = MP4(odd)
    audio["aART"] = ["Someone Else"]
    audio.save()
    monkeypatch.setattr(
        "harmonist.web.main.mb_lookup.fetch_release", lambda mbid: _release_with_metadata(mbid)
    )

    body = client.get(f"/library/{_id_for(cfg, d)}/compare").text
    # The pill names the finding rather than reciting a ratio (#164) — a ratio
    # under "All N fields match MusicBrainz" reads as a second opinion on that
    # comparison, when it is a different one entirely.
    assert "1 track differs" in body
    assert "2 of your 3 tracks agree" in body  # the popover still has the count
    assert odd.name in body  # the outlier is named
    assert "Someone Else" in body  # and what it carries instead
    # Verb agrees with the count — one outlier is "The other differs", not
    # "The other differ". Easy to get wrong in a template, which is why it's
    # asserted rather than eyeballed.
    assert "The other differs." in body
    assert "The others differ." not in body


def test_the_columns_a_tracklist_drops_are_named_under_it(client, cfg, monkeypatch):
    """The #112 half of #309: a collapsed column must not be indistinguishable
    from a tag nobody looked at.

    So the dropped set is named, with its values a press away — and behind a
    native <details>, which brings its own keyboard handling and open state
    rather than a scripted toggle beside the hx-* attributes this page runs on.
    """
    d = _make_tagged_album(cfg, "Quiet", mbid="rel-quiet", tagged_at=datetime.now(UTC))
    audio = MP4(d / "01 Track.m4a")
    audio[ATOM_TITLE] = ["Ground Glass"]
    audio[ATOM_ARTIST] = ["Benoît Pioulard"]
    audio["aART"] = ["Benoît Pioulard"]
    audio.save()

    def fake_release(mbid):
        return {
            "id": mbid,
            "title": "Quiet",
            "artist-credit": [{"artist": {"id": "art-1", "name": "Benoît Pioulard"}}],
            "medium-list": [
                {
                    "position": "1",
                    "track-list": [{"id": "t1", "title": "Ground Glass", "length": "1000"}],
                }
            ],
        }

    monkeypatch.setattr("harmonist.web.main.mb_lookup.fetch_release", fake_release)
    body = client.get(f"/library/{_id_for(cfg, d)}/compare").text

    # Nothing about this track differs from its album or from MusicBrainz, so the
    # Artist column is a name repeated down a column and is dropped.
    assert not re.search(r"<th [^>]*>\s*Artist\s*</th>", body)
    # Shown in the open since #328, in the footer band under the table — the
    # values themselves are what prove the tag was checked rather than skipped
    # (#112), which a sentence naming them over a closed <details> only claimed.
    assert '<div class="track-foot">' in body
    assert "The same on every track" in body
    assert "<dt>Artist</dt>" in body
    assert "Benoît Pioulard" in body


def test_a_disc_subtitle_change_is_drawn_on_the_disc_heading(client, cfg, monkeypatch):
    """#320, end to end.

    MusicBrainz names Hybrid's second medium *Live Angle*; the files carry no
    disc subtitle at all. That is a real change a re-tag would make, and as a
    column it was one value repeated down a whole disc — so it is drawn on the
    heading that already names the disc, with MusicBrainz's reading stacked
    beneath the files'.

    The web rung, not the pure one: `compare` can only say which slots differ.
    Whether the template draws the second line, and draws it in the slot that
    changed, is decided by the markup — and the model tests would stay green
    against a heading that never rendered its MusicBrainz half at all.
    """
    d = _make_tagged_album(cfg, "Hybrid", mbid="rel-hybrid", tagged_at=datetime.now(UTC))
    shutil.copy(SINE_M4A, d / "02 Track.m4a")
    for name, disc, title in (("01 Track.m4a", 1, "Higher"), ("02 Track.m4a", 2, "Finished")):
        audio = MP4(d / name)
        audio[ATOM_TITLE] = [title]
        audio[ATOM_MB_ALBUM_ID] = [b"rel-hybrid"]
        audio["----:com.apple.iTunes:MusicBrainz Release Track Id"] = [f"t{disc}".encode()]
        # One track per disc, stated on the file, so the heading's track count
        # agrees and the subtitle is the only thing left to report.
        audio["trkn"] = [(1, 1)]
        audio["disk"] = [(disc, 2)]
        audio.save()

    def fake_release(mbid):
        return {
            "id": mbid,
            "title": "Hybrid",
            "medium-list": [
                {
                    "position": "1",
                    "track-list": [{"id": "t1", "title": "Higher", "length": "1000"}],
                },
                {
                    "position": "2",
                    "title": "Live Angle",
                    "track-list": [{"id": "t2", "title": "Finished", "length": "1000"}],
                },
            ],
        }

    monkeypatch.setattr("harmonist.web.main.mb_lookup.fetch_release", fake_release)
    body = client.get(f"/library/{_id_for(cfg, d)}/compare").text

    # No column for it, and no entry in the collapsed set either — the heading
    # accounts for it, so it is on the page in exactly one place.
    assert not re.search(r"<th [^>]*>\s*Disc subtitle\s*</th>", body)
    assert "<dt>Disc subtitle</dt>" not in body

    # The heading is a comparison: what the files say, then what MusicBrainz
    # says, in the slot that changed.
    assert '<span class="disc-head">' in body
    assert '<span class="disc-head__cell">Disc 2<span class="tag-pair__turn"' in body
    assert re.search(
        r'<span class="disc-head__cell disc-head__mb">\s*<span class="tag-fields__mb">Disc 2 — Live Angle',
        body,
    )
    # Disc 1 has nothing to report, so it draws one line and no hexagon.
    from bs4 import BeautifulSoup

    heads = BeautifulSoup(body, "html.parser").select("th.track-diff__disc-head")
    assert [len(h.select(".mb-mark")) for h in heads] == [0, 1]

    # The slots that agree are EMPTY on the MusicBrainz line — held open so the
    # changed one stays under its counterpart, but saying nothing. Empty rather
    # than absent because `:not(:empty)` is what suppresses their "·" separator,
    # so a cell that renders a stray space renders a bullet before nothing.
    assert body.count('<span class="disc-head__cell disc-head__mb disc-head__meta"></span>') == 2


def test_one_musicbrainz_finding_lands_in_the_update_section(client, cfg, monkeypatch):
    """#328, now in the section #366 moved it to. The hexagon band was drawn
    twice — over Tags and over the tracklist — saying the same thing about the
    same fetch. One sentence now, heading the update section under the panel,
    carrying both summaries.

    Two halves worth asserting together, because either alone is satisfied by a
    broken page: the panel has to render an empty slot at page load, and the
    compare response has to swap into THAT id. A typo in either produces a
    perfectly correct-looking response that lands nowhere (#210).
    """
    d = _make_tagged_album(cfg, "Noted", mbid="rel-noted", tagged_at=datetime.now(UTC))
    audio = MP4(d / "01 Track.m4a")
    audio[ATOM_TITLE] = ["Ground Glass"]
    audio["----:com.apple.iTunes:MusicBrainz Release Track Id"] = [b"t1"]
    audio.save()

    def fake_release(mbid):
        return {
            "id": mbid,
            "title": "Noted",
            "medium-list": [
                {"position": "1", "track-list": [{"id": "t1", "title": "Ground Glass"}]}
            ],
        }

    monkeypatch.setattr("harmonist.web.main.mb_lookup.fetch_release", fake_release)
    album_id = _id_for(cfg, d)

    page = client.get(f"/album/{album_id}").text
    assert f'<div id="album-update-{album_id}"></div>' in page, "the page's empty slot"

    body = client.get(f"/library/{album_id}/compare").text
    assert f'<div id="album-update-{album_id}" hx-swap-oob="true">' in body

    # Both summaries, in one heading, said once each. The count of the heading's
    # own class rather than of any phrase inside it: "tags" and "tracks" occur
    # all over this response, and the thing being asserted is that there is ONE
    # sentence, which only the wrapper can say.
    assert body.count('class="album-update__legend"') == 1
    legend = re.search(r'class="album-update__legend">(.*?)</h2>', body, re.DOTALL)
    assert legend and " · " in legend.group(1), "both summaries, joined into one line"


def test_an_album_with_nothing_to_act_on_gets_no_note_at_all(client, cfg, monkeypatch):
    """#358, finishing what #352 started. That issue dropped the band's tint on
    an album whose tags and tracks all match; the band still had to be drawn
    because it also carried the read timestamp, which #355 has since moved to
    the panel's dates. With nothing else to say, the quietest form of "there is
    nothing to do" is no band.

    The wrapper still comes back, and that half matters as much as the absence:
    it is the out-of-band swap target, so a later /compare that DOES find
    something has somewhere to put it — and an empty one is what clears a note
    that no longer applies.

    Driven through the template global rather than by building an album whose
    eighteen tags and every track match MusicBrainz: that fixture would assert
    `advisory`'s own logic a second time, and go stale the next time a tag joins
    the comparison. The note-carrying path is covered by the test above, which
    is what makes this absence worth asserting.
    """
    d = _make_tagged_album(cfg, "Quiet", mbid="rel-quiet", tagged_at=datetime.now(UTC))
    monkeypatch.setattr("harmonist.web.main.mb_lookup.fetch_release", lambda mbid: {"id": mbid})
    album_id = _id_for(cfg, d)
    env = client.app.state.templates.env
    monkeypatch.setitem(env.globals, "advisory", lambda album, tracks: True)
    from harmonist.track_structure import Review

    monkeypatch.setattr("harmonist.web.main.tagger_mod.assignment_review", lambda *args: Review())
    # Nothing to act on has to hold for the update verdict too. A release with
    # no tracks would have the dry run refuse the album's one file, and that
    # refusal is a Structural update the band must state (#1057).
    monkeypatch.setattr("harmonist.gardener.plan_for", lambda *a, **k: AlbumPlan(changes={}))

    body = client.get(f"/library/{album_id}/compare").text

    assert f'<div id="album-update-{album_id}" hx-swap-oob="true">' in body
    assert "album-update__legend" not in body


def _track_table(client, tl) -> Any:
    """The rendered tracklist, parsed."""
    from bs4 import BeautifulSoup

    html = client.app.state.templates.env.get_template("partials/_track_list.html").render(
        tracklist=tl, mb_names={}, mb_credits={}, album={"id": "a1"}
    )
    return BeautifulSoup(html, "html.parser")


def _credit_cells(client, tl) -> list[Any]:
    """Each track's cell in the Credits column (#1101), found at the index the
    model gives the column, so a cell drawn anywhere else is not found."""
    at = next(i for i, c in enumerate(tl.columns) if c.credits)
    return [
        track.select_one("tr").find_all("td", recursive=False)[at]
        for track in _track_table(client, tl).select("tbody.track-diff__track")
    ]


def _credit_lists(client, tl) -> list[dict[str, Any]]:
    """Each track's rendered credit list, as {label: its <dd>}."""
    return [
        {dt.get_text(strip=True): dt.find_next_sibling("dd") for dt in cell.select("dt")}
        for cell in _credit_cells(client, tl)
    ]


def test_a_tracks_credits_are_listed_in_its_credits_cell_one_line_per_tag(client):
    """#948, #1101. Files that call a writer a composer: in the track's Credits
    cell, the files' composer is a removal and MusicBrainz's writer an
    addition, each a line of its own. In columns of their own the removal was
    drawn nowhere, and the two names read as one credit with a different
    label."""
    from test.test_compare import _credit_album

    tl = _credit_album(
        [{"writers": ["Robert Del Naja"]}, {"composers": ["Craig Armstrong"]}],
        files=[{"composers": ["Robert Del Naja"]}, {"composers": ["Craig Armstrong"]}],
    )
    first, second = _credit_lists(client, tl)

    assert list(first) == ["Composer", "Writer"]
    assert first["Composer"].get_text(" ", strip=True) == "Robert Del Naja →"
    assert first["Composer"].select_one(".tag-fields__removed .tag-absent"), "and marked as going"
    # Marked as MusicBrainz's side, as a change is: in a long tracklist the
    # hexagons are what a reader scans for (#1124).
    assert first["Composer"].select_one(".tag-fields__removed .tag-absent + .mb-mark")
    writer = first["Writer"].select_one(".tag-fields__mb")
    assert writer.get_text(strip=True) == "Robert Del Naja", "MusicBrainz's, and only that"
    assert writer.select_one(".mb-mark"), "marked as MusicBrainz's, not by colour alone"
    assert list(second) == ["Composer"]


def test_a_changed_credit_ends_the_files_line_in_a_turn_to_musicbrainzs(client):
    """#1124. Black Dog Productions' *Bytes*: a file whose composer tag holds
    the track's artist, where MusicBrainz credits three people. Stacked with
    nothing between them, the two lines read as one credit of four names. The
    file's line ends in the turn, named as the other arrows are, with nothing
    between it and the value's last word for a line to break at."""
    from test.test_compare import _credit_album

    tl = _credit_album(
        [{"composers": ["Ken Downie", "Ed Handley", "Andy Turner"]}, {"composers": ["Plaid"]}],
        files=[{"composers": ["Close up Over"]}, {"composers": ["Plaid"]}],
    )
    changed, _ = _credit_lists(client, tl)

    files_line, mb_line = changed["Composer"].select_one(".tag-pair").find_all(recursive=False)
    turn = files_line.select_one(".tag-pair__turn")
    assert turn is not None, "the file's line says where its value goes"
    assert files_line.contents[-1] is turn, "after the value, as the hexagon is"
    assert turn["aria-label"] == "becomes"
    assert files_line.get_text() == "Close up Over", "no space for a line to break at"
    assert "tag-fields__mb" in mb_line.get_attribute_list("class")
    assert "Ken Downie" in mb_line.get_text()


def test_a_changed_cell_ends_in_a_turn_to_the_musicbrainz_line_under_it(client):
    """#1124, reopened. Philip Glass's *Orange Mountain Music Sampler*: every
    title differs, the file's on the track's row and MusicBrainz's on the line
    under it, with nothing between them, while a changed credit beside it ended
    its file's line in the turn. A cell the line restates ends in the same
    turn, inside the title so it hides with it when filenames are shown, and an
    identifier's inside its cell so it hides with the column (#319). An
    addition, told whole in its cell, has its own arrow; the line has none."""
    from harmonist.compare import tracklist
    from test.test_compare import _file, _mb_track

    tl = tracklist(
        [
            _file(1, "Candyman: Music Box", isrcs=["USAAA0000001"]),
            _file(2, "Help Me"),
        ],
        [
            _mb_track(1, "Music Box (from Candyman)", isrcs=["USAAA0000002"]),
            _mb_track(2, "Help Me", isrcs=["USAAA0000003"]),
        ],
    )
    labels = [c.label for c in tl.columns]
    changed, added = _track_table(client, tl).select("tbody.track-diff__track")
    row, line = changed.find_all("tr", recursive=False)
    cells = dict(zip(labels, row.find_all("td", recursive=False), strict=True))

    title = cells["Title"].select_one(".track-title")
    turn = title.select_one(".tag-pair__turn")
    assert turn is not None, "the file's title says where it goes"
    assert title.find_all(recursive=False)[-1] is turn, "after the value, as the hexagon is"
    assert turn["aria-label"] == "becomes"
    assert title.get_text() == "Candyman: Music Box", "no space for a line to break at"
    assert cells["ISRC"].select_one(".tag-pair__turn"), "an identifier's own"
    assert not line.select(".tag-pair__turn"), "the line is what it points at"
    (only,) = added.find_all("tr", recursive=False)
    assert not only.select(".tag-pair__turn"), "an addition says it with its own arrow"
    assert only.select_one(".tag-added .tag-fields__arrow")


def test_a_credits_column_of_one_tag_names_it_once_in_the_heading(client):
    """#1101. Every track credited to its composers and to nothing else: the
    column is headed Composer, and its cells show the names alone. The label
    the mixed album needs on every line would say the heading again on each,
    so it is kept for assistive technology only."""
    from test.test_compare import _credit_album

    tl = _credit_album(
        [{"composers": ["Alexandre Scheffer"]}, {"composers": ["Hidetoshi Koizumi"]}]
    )
    table = _track_table(client, tl)
    at = next(i for i, c in enumerate(tl.columns) if c.credits)
    heading = table.select_one("thead tr").find_all("th", recursive=False)[at]
    cells = _credit_cells(client, tl)

    assert heading.get_text(strip=True) == "Composer"
    assert [" ".join(dd.get_text(" ", strip=True) for dd in c.select("dd")) for c in cells] == [
        "Alexandre Scheffer",
        "Hidetoshi Koizumi",
    ]
    terms = [dt for c in cells for dt in c.select("dt")]
    assert [dt.get_text(strip=True) for dt in terms] == ["Composer", "Composer"]
    assert all("sr-only" in dt.get_attribute_list("class") for dt in terms)
    labelled = _credit_cells(
        client,
        _credit_album([{"composers": ["Ann Lee"]}, {"writers": ["Bo Day"]}]),
    )
    assert not any(
        "sr-only" in dt.get_attribute_list("class") for c in labelled for dt in c.select("dt")
    ), "a column of two tags shows each line's"


def test_every_cell_the_musicbrainz_line_leaves_empty_spans_it(client):
    """#1101, then every column. A track whose title differs has the
    MusicBrainz line under it, and any cell taller than the title beside it
    would push that line down, splitting the title's two readings: a Credits
    cell of two lines, or a work wrapping over two. So every cell the line
    leaves empty spans both rows, and the line draws only the columns it
    fills. A track with no MusicBrainz line has nothing to span."""
    from harmonist.compare import tracklist
    from test.test_compare import _file, _mb_track

    credited = {"composers": ["Ann Lee"], "lyricists": ["Bo Day"]}
    tl = tracklist(
        [_file(1, "Nightcall", **credited), _file(2, "Odd Look", writers=["Cy Fox"])],
        [
            _mb_track(1, "Nightcall (new title)", **credited),
            _mb_track(2, "Odd Look", writers=["Cy Fox"]),
        ],
    )
    first, second = _track_table(client, tl).select("tbody.track-diff__track")
    row, mb = first.find_all("tr", recursive=False)
    labels = [c.label for c in tl.columns]
    spans = [td.get("rowspan") for td in row.find_all("td", recursive=False)]

    assert dict(zip(labels, spans, strict=True)) == {
        label: None if label == "Title" else "2" for label in labels
    }
    assert "track-diff__mb" in mb.get_attribute_list("class")
    assert [td.get_text().strip() for td in mb.find_all("td", recursive=False)] == [
        "Nightcall (new title)"
    ]
    assert [tr.get("class") for tr in second.find_all("tr", recursive=False)] == [None]
    assert not any(td.has_attr("rowspan") for td in second.find_all("td"))


def _pair_shape(cell) -> list[str]:
    """The parts of a difference drawn in `cell`, in order, by class."""
    parts = cell.select(".tag-absent, .tag-fields__arrow, .tag-fields__mb, .tag-fields__removed")
    return [p.get_attribute_list("class")[0] for p in parts]


def test_an_added_or_removed_tag_is_told_in_its_own_cell_as_a_credit_is(client):
    """#1103. A track whose files carry no work and no composer, where
    MusicBrainz has both: the work sat on the MusicBrainz line, a row under
    the composer beside it in the Credits cell. Each is now the same pair on
    the track's own row, a placeholder for the file's missing value before
    MusicBrainz's. A removal is said on the row as well, and only a change,
    with a reading on each side, keeps a line under the track."""
    from harmonist.compare import tracklist
    from test.test_compare import _file, _mb_track

    tl = tracklist(
        [
            _file(1, "Nightcall", works=["Nightcall"]),
            _file(2, "Odd Look"),
            _file(3, "Roadgame", works=["Roadgame"]),
        ],
        [
            _mb_track(1, "Nightcall (edit)", works=["Nightcall"]),
            _mb_track(2, "Odd Look", works=["Odd Look"], composers=["Ann Lee"]),
            _mb_track(3, "Roadgame"),
        ],
    )
    work = [c.label for c in tl.columns].index("Work")
    changed, added, removed = _track_table(client, tl).select("tbody.track-diff__track")
    rows = [t.find_all("tr", recursive=False) for t in (changed, added, removed)]
    added_work = rows[1][0].find_all("td", recursive=False)[work]
    added_credit = _credit_cells(client, tl)[1]
    removed_work = rows[2][0].find_all("td", recursive=False)[work]

    assert [len(r) for r in rows] == [2, 1, 1]
    pair = ["tag-absent", "tag-fields__arrow", "tag-fields__mb"]
    assert _pair_shape(added_work) == _pair_shape(added_credit) == pair
    assert added_work.select_one(".tag-absent")["aria-label"] == "Not in your files"
    assert added_work.select_one(".tag-fields__mb").get_text(strip=True) == "Odd Look"
    assert "Ann Lee" in added_credit.select_one(".tag-fields__mb").get_text()
    # A removal is an addition the other way round (#1124): the file's value,
    # the arrow, and the same outline, named for what goes.
    assert _pair_shape(removed_work) == ["tag-fields__arrow", "tag-fields__removed", "tag-absent"]
    assert removed_work.select_one(".tag-absent")["aria-label"].startswith("Not in MusicBrainz")
    assert removed_work.get_text(" ", strip=True) == "Roadgame →"
    # And the hexagon after the outline, so a removal is found where every
    # other change is (#1124).
    hexagon = removed_work.select_one(".tag-fields__removed .tag-absent + .mb-mark")
    assert hexagon, removed_work
    assert hexagon["aria-label"] == "MusicBrainz's value"
    # A change keeps its two readings on two lines, with nothing standing in.
    assert "Nightcall (edit)" in rows[0][1].get_text()
    assert not changed.select(".tag-absent")


def test_a_credit_is_quiet_beside_the_title_until_it_differs(client):
    """#942, #948. The credits are muted so the title leads the row, but a
    credit that differs from MusicBrainz is a finding, and keeps the full
    colour: the muting must never make a difference quieter."""
    from test.test_compare import _credit_album

    tl = _credit_album(
        [{"writers": ["Robert Del Naja"]}, {"composers": ["Craig Armstrong"]}],
        files=[{"composers": ["Robert Del Naja"]}, {"composers": ["Craig Armstrong"]}],
    )
    first, second = _credit_lists(client, tl)

    assert "track-diff__quiet" in second["Composer"].get("class", [])
    assert "track-diff__quiet" not in first["Composer"].get("class", [])
    html = client.app.state.templates.env.get_template("partials/_track_list.html").render(
        tracklist=tl, mb_names={}, mb_credits={}, album={"id": "a1"}
    )
    assert re.search(r'<td class="[^"]*track-diff__lead[^"]*"', html), "the title leads"


def test_the_work_column_is_quiet_beside_the_title_until_it_differs(client):
    """#942, #1035. A Work column is muted as the listed credits are, so the
    title leads the row, and a work that differs from MusicBrainz keeps the
    full colour."""
    from bs4 import BeautifulSoup

    from harmonist.compare import tracklist
    from test.test_compare import _file, _mb_track

    tl = tracklist(
        [_file(1, "Nightcall", works=["Nightcall"]), _file(2, "Odd Look", works=["Odd"])],
        [
            _mb_track(1, "Nightcall", works=["Nightcall"]),
            _mb_track(2, "Odd Look", works=["Odd Look"]),
        ],
    )
    html = client.app.state.templates.env.get_template("partials/_track_list.html").render(
        tracklist=tl, mb_names={}, mb_credits={}, album={"id": "a1"}
    )
    work = [c.label for c in tl.columns].index("Work")
    rows = BeautifulSoup(html, "html.parser").select("tbody.track-diff__track > tr:first-child")
    cells = [row.find_all("td", recursive=False)[work] for row in rows]

    assert [c.get_text(strip=True) for c in cells] == ["Nightcall", "Odd"]
    assert ["track-diff__quiet" in c.get_attribute_list("class") for c in cells] == [True, False]


def test_the_pregap_note_leaves_a_row_beside_its_musicbrainz_line(client):
    """#953. A file that includes an accepted pregap says so on a row of its
    own, and that row was drawn straight under the track's, splitting the
    track's values from the MusicBrainz line stating what would replace them.
    The MusicBrainz line comes next and the note follows it; the credits are a
    cell beside the two (#1101)."""
    from bs4 import BeautifulSoup

    from harmonist.compare import tracklist
    from test.test_compare import _file, _mb_track

    files = [
        _file(1, "Nightcall", length=240_000, mb_release_track_id="first", writers=["Ann Lee"]),
        _file(2, "Odd Look", mb_release_track_id="second", writers=["Bo Day"]),
    ]
    mb = [
        _mb_track(0, "Prelude", length=60_000, mb_release_track_id="gap"),
        _mb_track(1, "Nightcall (new title)", mb_release_track_id="first", writers=["Ann Lee"]),
        _mb_track(2, "Odd Look", mb_release_track_id="second", writers=["Bo Day"]),
    ]
    tl = tracklist(files, mb, included_pregaps={"gap": "first"})
    html = client.app.state.templates.env.get_template("partials/_track_list.html").render(
        tracklist=tl, mb_names={}, mb_credits={}, album={"id": "a1"}
    )

    def kind(tr: Any) -> str:
        classes = tr.get_attribute_list("class")
        if "track-diff__mb" in classes:
            return "mb"
        if "track-diff__overflow" in classes:
            return "overflow"
        return "pregap" if tr.has_attr("data-pregap-row") else "row"

    first = BeautifulSoup(html, "html.parser").select_one("tbody.track-diff__track")
    assert first is not None
    kinds = [kind(tr) for tr in first.find_all("tr", recursive=False)]
    assert kinds == ["row", "mb", "pregap"]
    assert "Ann Lee" in _credit_cells(client, tl)[0].get_text()


def _marked(cells: Any) -> list[tuple[str, int]]:
    """Each cell of a MusicBrainz line with anything in it: its text, and how
    many hexagons it carries. A hexagon must come AFTER the value, as
    `_mb_value` draws one everywhere else, so both values of a pair keep one
    left edge."""
    out = []
    for cell in cells:
        text, marks = cell.get_text().strip(), cell.select(".mb-mark")
        for m in marks:
            assert not [s for s in m.find_all_next(string=True) if cell in s.parents and s.strip()]
        if text or marks:
            out.append((text, len(marks)))
    return out


def test_every_value_on_a_tracks_musicbrainz_line_carries_its_own_hexagon(client):
    """#967. The line drew one hexagon, in the number cell, whatever it held: a
    track whose only change was its recording id had the mark at the left edge
    and the value at the right, a table's width apart. Moving it beside a LONE
    change put it in two places from one row to the next.

    So each value takes its own, the way the album panel, the band and the
    credit lines under each track already draw theirs, and the number cell
    carries none. An identifier's mark is inside its cell, so it hides with the
    column (#319) without a rule of its own.
    """
    from bs4 import BeautifulSoup

    from harmonist.compare import tracklist
    from test.test_compare import _file, _mb_track

    files = [
        _file(1, "Nightcall"),
        _file(2, "Odd Look"),
        _file(3, "Roadgame", isrcs=["GBAAA0000001"]),
    ]
    mb = [
        _mb_track(1, "Nightcall (radio edit)"),
        _mb_track(2, "Odd Look (radio edit)", artist="Kavinsky feat. The Weeknd"),
        _mb_track(3, "Roadgame (live)", isrcs=["GBAAA0000002"]),
    ]
    tl = tracklist(files, mb)
    html = client.app.state.templates.env.get_template("partials/_track_list.html").render(
        tracklist=tl, mb_names={}, mb_credits={}, album={"id": "a1"}
    )
    lines = BeautifulSoup(html, "html.parser").select("tr.track-diff__mb")
    assert len(lines) == 3

    def cells(line: Any) -> list[Any]:
        return line.find_all("td", recursive=False)

    assert _marked(cells(lines[0])) == [("Nightcall (radio edit)", 1)]
    assert _marked(cells(lines[1])) == [
        ("Odd Look (radio edit)", 1),
        ("Kavinsky feat. The Weeknd", 1),
    ]
    assert _marked(cells(lines[2])) == [("Roadgame (live)", 1), ("GBAAA0000002", 1)]
    isrc = lines[2].select_one("td.track-diff__id")
    assert isrc is not None and isrc.select(".mb-mark"), "the ISRC's mark is its own cell's"


def test_every_changed_slot_of_a_disc_heading_carries_its_own_hexagon(client):
    """#967, on the disc heading's MusicBrainz line, which marked only its LAST
    changed slot by the one-mark-per-line rule the track rows have given up."""
    from bs4 import BeautifulSoup

    from harmonist.compare import Medium
    from test.test_compare import _two_discs

    tl = _two_discs(
        files={2: {"media": "Digital Media"}},
        media=[Medium(1, None, "CD"), Medium(2, "Live Angle", "CD")],
        mb={2: {"disc_subtitle": "Live Angle"}},
    )
    html = client.app.state.templates.env.get_template("partials/_track_list.html").render(
        tracklist=tl, mb_names={}, mb_credits={}, album={"id": "a1"}
    )
    heading = BeautifulSoup(html, "html.parser").select("th.track-diff__disc-head")[1]

    assert _marked(heading.select(".disc-head__mb")) == [("Disc 2 — Live Angle", 1), ("CD", 1)]


def test_a_changed_slot_of_a_disc_heading_ends_in_a_turn_to_musicbrainzs(client):
    """#1124, reopened, on the disc heading: its MusicBrainz line lines up
    under the slots that changed as a track's does under its cells, and a
    changed slot ends in the turn a changed cell does. A slot that agrees has
    nothing under it to point at."""
    from bs4 import BeautifulSoup

    from harmonist.compare import Medium
    from test.test_compare import _two_discs

    tl = _two_discs(
        files={2: {"media": "Digital Media"}},
        media=[Medium(1, None, "CD"), Medium(2, "Live Angle", "CD")],
        mb={2: {"disc_subtitle": "Live Angle"}},
    )
    html = client.app.state.templates.env.get_template("partials/_track_list.html").render(
        tracklist=tl, mb_names={}, mb_credits={}, album={"id": "a1"}
    )
    heading = BeautifulSoup(html, "html.parser").select("th.track-diff__disc-head")[1]
    slots = heading.select(".disc-head__cell:not(.disc-head__mb)")

    def turned(slot: Any) -> bool:
        turn = slot.select_one(".tag-pair__turn")
        return turn is not None and slot.find_all(recursive=False)[-1] is turn

    assert [(s.get_text(), turned(s)) for s in slots] == [
        ("Disc 2", True),
        ("Digital Media", True),
        ("1 track", False),
    ]
    assert not heading.select(".disc-head__mb .tag-pair__turn")


def test_forget_sits_at_the_far_end_of_the_actions_row(client, cfg):
    """#328, and web-ui rule 4: rare and hard to undo belongs out of the path.

    Forget deletes the sidecar and reverts the album to NEW, and it sat one
    button away from Re-tag — the thing you came to press. Asserted as the ORDER
    of the row, not just the class, because `ml-auto` on a button that is not
    last pushes the ones after it right along with it.

    Re-tag itself left this row in #366, for the same reason Forget was pushed
    away from it: the row is album management, and an answer to MusicBrainz is
    not one. What the rule protects is unchanged — Forget is last, whatever
    stands before it.
    """
    # `item_id` so Re-download is drawn: since #366 the row is that plus
    # Forget, and a row holding Forget alone could not test an order at all.
    d = _make_tagged_album(
        cfg, "Ordered", mbid="rel-ordered", tagged_at=datetime.now(UTC), item_id=7
    )
    page = client.get(f"/album/{_id_for(cfg, d)}").text

    # The row holds buttons and no nested div, so the first `</div>` after it
    # closes it — matched that way rather than by its indentation, which is a
    # property of where in the panel the row happens to sit (#363).
    row = re.search(r'<div id="album-actions-[^"]+".*?</div>', page, re.DOTALL)
    assert row, "the actions row"
    labels = [t.strip() for t in re.findall(r">\s*([A-Z][A-Za-z- ]+)\s*</button>", row.group(0))]
    assert len(labels) > 1, "a row with only Forget in it could not test an order"
    assert labels[-1] == "Forget", "last in the DOM, so it is last in the tab order too"
    assert re.search(r'class="ml-auto [^"]*"[^>]*>\s*Forget', row.group(0), re.DOTALL) or re.search(
        r'class="ml-auto[^"]*"', row.group(0)
    ), "and pushed to the far end"


def test_a_missing_track_and_a_missing_disc_are_both_marked(client, cfg, monkeypatch):
    """#326. Both placements of the mark, on one page.

    On a track row it sits in the NUMBER cell — the slot the video mark uses, so
    a half-ripped disc reads as a column of them rather than as nine notices —
    and the words are beside it, so the glyph itself is `aria-hidden`.

    On the heading of a disc nobody ripped it REPLACES the words, so there the
    accessible name is load-bearing and is asserted as such: the text beside it
    is the disc's name and says nothing about absence.
    """
    d = _make_tagged_album(cfg, "Halfrip", mbid="rel-halfrip", tagged_at=datetime.now(UTC))
    audio = MP4(d / "01 Track.m4a")
    audio[ATOM_TITLE] = ["Song 1"]
    audio["----:com.apple.iTunes:MusicBrainz Release Track Id"] = [b"t11"]
    audio["trkn"] = [(1, 2)]
    audio["disk"] = [(1, 2)]
    audio.save()

    def fake_release(mbid):
        def medium(pos, titles):
            return {
                "position": str(pos),
                "track-list": [
                    {"id": f"t{pos}{i}", "title": t, "length": "1000"}
                    for i, t in enumerate(titles, 1)
                ],
            }

        return {
            "id": mbid,
            "title": "Halfrip",
            "medium-list": [medium(1, ["Song 1", "Song 2"]), medium(2, ["Bonus 1", "Bonus 2"])],
        }

    monkeypatch.setattr("harmonist.web.main.mb_lookup.fetch_release", fake_release)
    body = client.get(f"/library/{_id_for(cfg, d)}/compare").text

    # The missing track: mark in the number cell, words in the cell beside it.
    assert re.search(r'class="track-diff__num">\s*<span class="track-diff__missing">', body), (
        "the mark goes in the number cell, where the video mark goes"
    )
    assert re.search(r'class="track-diff__absent">\s*Not in your files\s*<', body)

    # The absent disc: the mark carries the meaning on its own, so it has a name.
    assert (
        '<span class="track-diff__disc-missing" role="img" aria-label="Not in your files"' in body
    )
    assert "None of this disc's 2 tracks are in your files" in body
    # And the headline says it in words, for the reader who never reaches either.
    assert "Disc 2 not in your files" in body


def test_a_disc_the_release_does_not_have_gets_its_own_heading(client, cfg, monkeypatch):
    """#402, end to end.

    *DRIFT Series 1 — Complete* is one folder holding two releases' worth of
    discs: eight from a Bandcamp download MusicBrainz knows, and a Blu-ray ripped
    separately that it doesn't. The Blu-ray's rows were right — numbered `9-1`,
    each marked *Not in MusicBrainz* — and they were drawn under **Disc 1**'s
    heading, so that disc read as fifteen tracks long with a trailer in the
    middle of it. The same shape here, two discs and a Blu-ray rather than eight.

    The web rung, not the pure one: `compare` can say the group exists and is
    named, and stayed green throughout while the template drew the heading only
    for a disc MusicBrainz described. Whether a heading reaches the page at all
    is decided by the markup.
    """
    d = _make_tagged_album(cfg, "Drift", mbid="rel-drift", tagged_at=datetime.now(UTC))
    for name in ("02 Track.m4a", "09 Trailer.m4a"):
        shutil.copy(SINE_M4A, d / name)
    for name, disc, track, title in (
        ("01 Track.m4a", 1, 1, "Dust"),
        ("02 Track.m4a", 2, 1, "Rust"),
        ("09 Trailer.m4a", 3, 1, "Trailer"),
    ):
        audio = MP4(d / name)
        audio[ATOM_TITLE] = [title]
        audio[ATOM_MB_ALBUM_ID] = [b"rel-drift"]
        audio["trkn"] = [(track, 1)]
        audio["disk"] = [(disc, 3)]
        audio.save()
    # The Blu-ray's own tags, which are the only account of what disc 3 is: no
    # release track id pairs it with anything, and no medium answers to 3.
    blu = MP4(d / "09 Trailer.m4a")
    blu[ATOM_DISC_SUBTITLE] = [b"Ep9 Kitesurf"]
    blu[ATOM_MEDIA] = [b"Blu-ray"]
    blu.save()

    def fake_release(mbid):
        return {
            "id": mbid,
            "title": "Drift",
            "medium-list": [
                {
                    "position": str(pos),
                    "format": "Digital Media",
                    "track-list": [{"id": f"t{pos}", "title": title, "length": "1000"}],
                }
                for pos, title in ((1, "Dust"), (2, "Rust"))
            ],
        }

    monkeypatch.setattr("harmonist.web.main.mb_lookup.fetch_release", fake_release)
    body = client.get(f"/library/{_id_for(cfg, d)}/compare").text

    # Its own heading, named by the files and placed after the two discs the
    # release does have.
    headings = re.findall(r'class="track-diff__disc-head">(.*?)</th>', body, re.DOTALL)
    assert len(headings) == 3, "one per disc, the release's two and the Blu-ray"
    assert "Disc 3 — Ep9 Kitesurf" in headings[2]
    # Said the way its rows say it, and beside what the files make it out to be.
    assert "Blu-ray, 1 track" in headings[2]
    assert "Not in MusicBrainz" in headings[2]
    # And the claim is only made about the disc that earned it.
    assert not any("Not in MusicBrainz" in h for h in headings[:2])


def test_identifiers_start_revealed_when_they_are_the_only_difference(client, cfg, monkeypatch):
    """#339, end to end and in both halves.

    The page said "1 of 1 tracks differ" over a table where nothing was marked.
    Asserted through the rendered response because the two halves of the initial
    state live in different partials since #328 — the checkbox in the section
    header, the class on the wrapper inside the tracklist — and a model test
    cannot see them disagree.
    """
    # TWO tracks, with a different ISRC each: rule 1 only earns a column when the
    # readings differ BETWEEN tracks, so a one-track album can never reach the
    # state this is about.
    d = _make_tagged_album(cfg, "Isrc", mbid="rel-isrc", tagged_at=datetime.now(UTC))
    shutil.copy(SINE_M4A, d / "02 Track.m4a")
    for name, title, isrc in (
        ("01 Track.m4a", "Quoth", b"GBAAA0000001"),
        ("02 Track.m4a", "Audax", b"GBAAA0000003"),
    ):
        audio = MP4(d / name)
        audio[ATOM_TITLE] = [title]
        audio[ATOM_MB_ALBUM_ID] = [b"rel-isrc"]
        audio["----:com.apple.iTunes:MusicBrainz Release Track Id"] = [
            b"t1" if "01" in name else b"t2"
        ]
        audio["trkn"] = [(1 if "01" in name else 2, 2)]
        audio["----:com.apple.iTunes:ISRC"] = [isrc]
        audio.save()

    def fake_release(mbid):
        return {
            "id": mbid,
            "title": "Isrc",
            "medium-list": [
                {
                    "position": "1",
                    "track-list": [
                        {
                            "id": "t1",
                            "title": "Quoth",
                            "length": "1000",
                            "recording": {"id": "r1", "isrc-list": ["GBAAA0000002"]},
                        },
                        {
                            "id": "t2",
                            "title": "Audax",
                            "length": "1000",
                            "recording": {"id": "r2", "isrc-list": ["GBAAA0000004"]},
                        },
                    ],
                }
            ],
        }

    monkeypatch.setattr("harmonist.web.main.mb_lookup.fetch_release", fake_release)
    body = client.get(f"/library/{_id_for(cfg, d)}/compare").text

    from bs4 import BeautifulSoup

    assert BeautifulSoup(body, "html.parser").select_one(".tracklist.tracklist--ids"), "the wrapper"
    assert re.search(r'<input type="checkbox" class="cursor-pointer" checked', body), "the box"


def test_a_featured_credit_reads_as_the_artists_it_names(client, cfg, monkeypatch):
    """#309's second half, end to end.

    MusicBrainz assembles a credit from named artists and the words between them,
    and Picard flattens it into one string on the way to the file. The page has
    the release in hand, so it can put the structure back: each artist a link,
    joined by MusicBrainz's own " feat. ".

    The web rung, not the pure one. `compare` deliberately never sees the release
    payload — it is told a value is a credit and nothing more — so whether the
    parts actually reach the markup is decided by the template and the context,
    which only a rendered response can show.
    """
    d = _make_tagged_album(cfg, "Featured", mbid="rel-feat", tagged_at=datetime.now(UTC))
    audio = MP4(d / "01 Track.m4a")
    audio[ATOM_TITLE] = ["Empire Systems"]
    audio[ATOM_ARTIST] = ["Rafael Anton Irisarri feat. Julia Kent"]
    audio["aART"] = ["Rafael Anton Irisarri"]
    audio.save()

    def fake_release(mbid):
        return {
            "id": mbid,
            "title": "A Fragile Geography",
            "artist-credit": [{"artist": {"id": "art-1", "name": "Rafael Anton Irisarri"}}],
            "medium-list": [
                {
                    "position": "1",
                    "track-list": [
                        {
                            "id": "rt-1",
                            "title": "Empire Systems",
                            "length": "1000",
                            "artist-credit": [
                                {"artist": {"id": "art-1", "name": "Rafael Anton Irisarri"}},
                                " feat. ",
                                {"artist": {"id": "art-2", "name": "Julia Kent"}},
                            ],
                        }
                    ],
                }
            ],
        }

    monkeypatch.setattr("harmonist.web.main.mb_lookup.fetch_release", fake_release)
    body = client.get(f"/library/{_id_for(cfg, d)}/compare").text

    # The track is credited to two artists where the album is credited to one, so
    # the Artist column is earned rather than collapsed.
    assert re.search(r"<th [^>]*>\s*Artist\s*</th>", body)
    # Both artists linked, and the join phrase between them as MusicBrainz spells
    # it — not the "; " a list of ids would have been joined with.
    assert 'href="https://musicbrainz.org/artist/art-1"' in body
    assert 'href="https://musicbrainz.org/artist/art-2"' in body
    assert re.search(r">Rafael Anton Irisarri</a> feat\. <a [^>]*>Julia Kent</a>", body)


def test_library_compare_flags_title_discrepancy(client, cfg, monkeypatch):
    """When on-disk track titles differ from MB (e.g. a featured-artist tidy-up
    on MB after tagging), the tracklist reports the metadata difference even
    though the lengths line up perfectly (issue #29)."""
    d = _make_tagged_album(cfg, "Mismatch", mbid="rel-mm", tagged_at=datetime.now(UTC))
    audio = MP4(d / "01 Track.m4a")
    audio[ATOM_TITLE] = ["Ground Glass [w/ Foxes in Fiction]"]
    audio["----:com.apple.iTunes:MusicBrainz Release Track Id"] = [b"t1"]
    audio.save()

    def fake_release(mbid):
        return {
            "id": mbid,
            "title": "Mismatch",
            "medium-list": [
                {
                    "position": "1",
                    # MB has the cleaned-up title; the file still carries the old one.
                    "track-list": [{"id": "t1", "title": "Ground Glass", "length": "1000"}],
                }
            ],
        }

    monkeypatch.setattr("harmonist.web.main.mb_lookup.fetch_release", fake_release)
    r = client.get(f"/library/{_id_for(cfg, d)}/compare")
    assert r.status_code == 200
    # Both titles on the page: the file's, and MusicBrainz's beneath it. The
    # file's arrives split across diff runs — the featured-artist suffix is
    # marked in place — so the assertion is on the marked run itself.
    assert '<em class="diff-run"> [w/ Foxes in Fiction]</em>' in r.text
    assert "1 of 1 tracks differs" in r.text
    # Neither wording the tracklist's headline uses when nothing differs. Named
    # exactly rather than as a bare "match MusicBrainz", which the collapsed
    # columns note under the table now says truthfully about fields that DO
    # agree (#309) — a substring that broad stopped being about the headline.
    assert "tracks match MusicBrainz" not in r.text
    assert "Matches MusicBrainz" not in r.text


def test_album_page_loads_the_comparison_lazily(client, cfg, monkeypatch):
    """The MusicBrainz comparison is fetched on load rather than rendered with
    the page: it costs an MB request, and the budget is one per second
    (review-gate item 6). Lazy keeps that cost to opening the page.

    MusicBrainz is stubbed to answer in full, so the empty `#compare-<id>` is
    the render's own doing and not the absence of anything to put in it."""
    d = _make_tagged_album(cfg, "HasVerify", mbid="rel-v2", tagged_at=datetime.now(UTC))
    aid = _id_for(cfg, d)
    monkeypatch.setattr(
        "harmonist.web.main.mb_lookup.fetch_release", lambda mbid: _release_with_metadata(mbid)
    )

    page = client.get(f"/album/{aid}").text
    assert f"/library/{aid}/compare" in page
    assert 'hx-trigger="load"' in page
    assert "<dt>Cat. no.</dt>" not in page, "the comparison waits for the fetch"


def test_library_detail_shows_ambiguous_bandcamp_ids(client, cfg):
    """An ambiguously-linked album (COMPLETE, candidate ids but no single id)
    shows the candidate item ids in the Bandcamp origin tooltip."""
    d = _make_album(cfg, "Ambi", comment="Visit https://x.bandcamp.com/album/ambi")
    audio = MP4(d / "01 Track.m4a")
    audio[ATOM_MB_ALBUM_ID] = [b"rel-ambi"]
    audio.save()
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/ambi",
            bandcamp=BandcampInfo(item_id=None, candidate_item_ids=[111, 222]),
            mb_release_id="rel-ambi",
            tagged_at=datetime.now(UTC),
        ),
    )
    r = client.get(f"/album/{_id_for(cfg, d)}")
    assert "ambiguous: item #111 or #222" in r.text


def test_about_page_renders(client):
    r = client.get("/about")
    assert r.status_code == 200
    assert "About Harmonist" in r.text
    assert "GPL-3.0-or-later" in r.text
    assert "mutagen" in r.text
    assert "MusicBrainz" in r.text
    assert "github.com/randomphrase/harmonist" in r.text


def test_git_sha_prefers_baked_env(monkeypatch):
    """The build SHA is taken from HARMONIST_GIT_SHA (baked at Docker build) when
    set — so the container reports its commit even with no .git present."""
    from harmonist.web.main import _git_sha

    monkeypatch.setenv("HARMONIST_GIT_SHA", "deadbeefcafebabe1234")
    assert _git_sha() == "deadbeefcafe"  # truncated to 12


def test_container_detected_from_env_selects_no_timestamp_format(monkeypatch):
    """HARMONIST_IN_CONTAINER=1 marks a container → log format omits the timestamp
    (the driver stamps at capture); the dev format keeps one."""
    from harmonist.web import main as m

    monkeypatch.setenv("HARMONIST_IN_CONTAINER", "1")
    assert m._in_container() is True
    # The two formats differ exactly by the timestamp field.
    assert "asctime" not in m._LOG_FORMAT_NO_TS
    assert "asctime" in m._LOG_FORMAT_WITH_TS


# ---------- startup permission gate ----------


def test_validate_runtime_paths_ok_and_creates_dirs(cfg):
    from harmonist.web.main import _validate_runtime_paths

    _validate_runtime_paths(cfg)  # must not raise
    assert cfg.paths.music_dir.is_dir()
    assert cfg.paths.config_dir.is_dir()
    assert not list(cfg.paths.music_dir.glob(".harmonist-write-test-*"))  # probe cleaned up


def test_validate_runtime_paths_raises_when_unwritable(tmp_path):
    from harmonist.web.main import _validate_runtime_paths

    # A file where the music dir should be → mkdir/touch fails → fail fast.
    blocker = tmp_path / "blocker"
    blocker.write_text("i am a file, not a directory")
    bad = Config(
        paths=PathsConfig(config_dir=tmp_path / "config", music_dir=blocker / "music"),
        bandcamp=BandcampConfig(),
        server=ServerConfig(),
        test=TestConfig(mode="fixture"),
    )
    with pytest.raises(RuntimeError, match="not writable"):
        _validate_runtime_paths(bad)


def test_run_bandcamp_sync_precreates_ignores_file(cfg, monkeypatch):
    """bandcampsync seeds a missing ignores file from a template that only
    exists in its own Docker image (/ignores.template.txt). We pre-create the
    file so its copy is skipped — no 'No such file' on first sync."""
    from harmonist.web import main as main_mod

    cfg.paths.config_dir.mkdir(parents=True, exist_ok=True)
    cfg.cookies_file.write_text("cookie", encoding="utf-8")  # get past the cookies check
    assert not cfg.ignores_file.exists()

    called: dict[str, bool] = {}
    monkeypatch.setattr(main_mod, "HarmonistSyncer", lambda *a, **k: called.setdefault("yes", True))

    main_mod._make_bandcamp_syncer(
        cfg, progress_callback=None, post_download_callback=None, link_only=False
    )

    assert cfg.ignores_file.exists()  # pre-created → bandcampsync won't copy the template
    # Seeded from the vendored template, not left blank.
    assert "exclude releases from downloads" in cfg.ignores_file.read_text()
    assert called.get("yes")


def test_run_bandcamp_sync_keeps_existing_ignores_file(cfg, monkeypatch):
    """An existing ignores file (with the user's ids) is never overwritten."""
    from harmonist.web import main as main_mod

    cfg.paths.config_dir.mkdir(parents=True, exist_ok=True)
    cfg.cookies_file.write_text("cookie", encoding="utf-8")
    cfg.ignores_file.write_text("12345  # keep me\n", encoding="utf-8")
    monkeypatch.setattr(main_mod, "HarmonistSyncer", lambda *a, **k: None)

    main_mod._make_bandcamp_syncer(
        cfg, progress_callback=None, post_download_callback=None, link_only=False
    )

    assert cfg.ignores_file.read_text() == "12345  # keep me\n"


def _sync_finished_message(monkeypatch, **result_fields) -> str:
    """Run SyncRunner's body against a stub syncer result and return the single
    Activity line it wrote."""
    from types import SimpleNamespace

    from test.async_background import sync_runner

    said: list[str] = []
    monkeypatch.setattr("harmonist.activity.info", lambda msg, **kw: said.append(msg))
    sync_runner(lambda: SimpleNamespace(**result_fields))
    assert len(said) == 1
    return said[0]


def test_a_failed_sync_is_reported_once(client):
    """#713: `activity.error` names the failure and its reason. The `except`
    also logged it, and `_ActivityLogHandler` mirrors ERROR log records into the
    feed, so a failed sync wrote a second, bare "sync failed" beside it."""
    from harmonist import activity
    from test.async_background import sync_runner

    def boom():
        raise RuntimeError("Bandcamp said no")

    before = {e.id for e in activity.recent(50)}

    sync_runner(boom)

    new = [e.message for e in activity.recent(50) if e.id not in before]
    assert new == ["Bandcamp sync failed — Bandcamp said no"]


def test_sync_finish_reports_pre_orders_it_could_not_download(monkeypatch):
    """A pre-order is skipped inside bandcampsync, on a logger we pin to
    WARNING — so a sync that downloads nothing else reports "0 new items" and
    the purchase looks lost. Say it is owed and being retried (#351)."""
    msg = _sync_finished_message(
        monkeypatch, new_items=0, skipped_for_limit=0, deferred_preorders=1
    )
    assert msg == (
        "Bandcamp sync finished — 0 new items; 1 pre-order not released yet — "
        "each sync retries them"
    )


def test_sync_finish_says_nothing_about_pre_orders_when_there_are_none(monkeypatch):
    """The clause only appears when a pre-order was actually deferred — the
    steady-state line stays as it was."""
    msg = _sync_finished_message(
        monkeypatch, new_items=2, skipped_for_limit=0, deferred_preorders=0
    )
    assert msg == "Bandcamp sync finished — 2 new items"


def test_sync_finish_reports_failed_items_in_one_entry(client):
    """#987: bandcampsync records a per-album failure and carries on, so a sync
    that lost albums read as a clean one. One entry however many failed, naming
    the count and the first reason; the log has the full list."""
    from types import SimpleNamespace

    from test.async_background import sync_runner

    before = {e.id for e in activity.recent(50)}
    errors = [f"All 3 attempts failed for Band / Album {i}: 503. Skipping." for i in range(40)]

    sync_runner(lambda: SimpleNamespace(new_items=1, sync_errors=errors))

    new = [e for e in activity.recent(100) if e.id not in before]
    expected = (
        "Bandcamp sync finished — 1 new item; 40 items failed and will be retried "
        "next sync — All 3 attempts failed for Band / Album 0: 503. Skipping. "
        "(and 39 more, listed in the container log)"
    )
    assert [(e.level, e.message) for e in new] == [(Level.ERROR, expected)]


def test_a_single_failed_item_is_reported_once_through_bandcampsyncs_own_handler(client):
    """#987, across the real seam: bandcampsync's catch-all around `_sync_item`
    must land in the attribute the runner reads, and the error it logs must not
    reach the feed as a second row."""
    from types import SimpleNamespace

    from bandcampsync.sync import Syncer

    from harmonist.bandcamp_hook import HarmonistSyncer
    from test.async_background import sync_runner

    syncer = HarmonistSyncer.__new__(HarmonistSyncer)
    syncer.new_items = 0
    syncer.sync_errors = []
    syncer.had_sync_errors = False

    def disk_full(item, encoding):
        raise OSError(28, "No space left on device")

    syncer._sync_item = disk_full
    item = SimpleNamespace(band_name="Band", item_title="Album", item_id=7)

    before = {e.id for e in activity.recent(50)}

    def run_sync():
        assert Syncer.sync_item(syncer, item) is False
        return syncer

    sync_runner(run_sync)

    new = [e for e in activity.recent(50) if e.id not in before]
    expected = (
        "Bandcamp sync finished — 0 new items; 1 item failed and will be retried "
        'next sync — Failed to save "Band / Album" (id:7): OSError: [Errno 28] '
        "No space left on device. Skipping."
    )
    assert [(e.level, e.message) for e in new] == [(Level.ERROR, expected)]


def test_sync_finish_is_unchanged_when_no_item_failed(monkeypatch):
    """The real syncer always carries `sync_errors`; empty is the clean case."""
    msg = _sync_finished_message(monkeypatch, new_items=2, sync_errors=[])
    assert msg == "Bandcamp sync finished — 2 new items"


# ---------- Potential-download actions ----------


def _pp(item_id, *, band="B", title="T", url="https://x.bandcamp.com/album/y", fmt="alac"):
    from harmonist.pending_downloads import PendingPurchase

    return PendingPurchase(item_id=item_id, band=band, title=title, url=url, fmt=fmt)


def test_pending_skip_ignores_and_removes(client, cfg):
    from harmonist import pending_downloads as pd

    pd.replace_all([_pp(42)])
    r = client.post("/pending/42/skip")
    assert r.status_code == 200
    assert pd.get(42) is None  # dropped from the store
    assert "42" in cfg.ignores_file.read_text()  # appended to ignores.txt


def test_purchase_decision_waits_for_a_running_sync(client, cfg):
    """#1260: bandcampsync rewrites ignores.txt from the copy it read when it
    started, so a Don't download made while it runs would be lost. With the
    Inbox no longer locked, the decision must be refused, not accepted."""
    from harmonist import pending_downloads as pd

    pd.replace_all([_pp(42)])
    client.app.state.sync_runner._status.state = "running"

    r = client.post("/pending/42/skip")

    assert "Not started" in r.text
    # The section's buttons morph #pending-section with the response; the
    # refusal's flash body must not take its place.
    assert r.headers.get("HX-Reswap") == "none"
    assert pd.get(42) is not None  # still to decide
    assert not cfg.ignores_file.exists()


def test_needs_linking_link_waits_for_a_running_sync(client, cfg):
    """#1260: linking a purchase also writes ignores.txt, the same way."""
    from harmonist import pending_downloads as pd

    pd.replace_all([_pp(42)])
    d = _make_album(cfg, "Mine")
    aid = _id_for(cfg, d)
    client.app.state.sync_runner._status.state = "running"

    r = client.post("/pending/42/match", data={"album_id": aid})

    assert "Not started" in r.text
    assert pd.get(42) is not None
    assert not cfg.ignores_file.exists()


def test_pending_download_approves_and_removes(client):
    from harmonist import pending_downloads as pd

    pd.replace_all([_pp(43)])
    r = client.post("/pending/43/download")
    assert r.status_code == 200
    assert pd.get(43) is None
    assert pd.is_approved(43)  # the next sync will fetch it


def _pending_titles(body: str) -> list[str]:
    """The potential downloads drawn, by their titles."""
    from bs4 import BeautifulSoup

    section = BeautifulSoup(body, "html.parser").find(id="pending-section")
    return [
        card.select_one(".font-semibold").get_text(strip=True).split(" — ")[1]
        for card in section.select('div[id^="pending-"]')
    ]


def test_potential_downloads_show_a_page_at_a_time(client):
    """A collection only partly in the library can leave hundreds of purchases
    to decide on: they come a page at a time, as every Inbox section does
    (#1221)."""
    from harmonist import pending_downloads as pd

    pd.replace_all([_pp(i, title=f"P{i:02d}") for i in range(21)])
    assert _pending_titles(client.get("/tasks").text) == [f"P{i:02d}" for i in range(20)]
    assert _pending_titles(client.get("/tasks", params={"first.pending": "21"}).text) == ["P20"]


@pytest.mark.parametrize("action", ["skip", "download"])
def test_a_potential_download_decision_keeps_the_section_on_its_page(client, action):
    """Deciding on a purchase redraws the section on the page it was on, as
    the decision sends it back: the second page stays the second page, rather
    than jumping back to the first. Not downloading takes the purchase away; one
    to download moves after those still to decide, until the sync (#1221)."""
    from harmonist import pending_downloads as pd

    pd.replace_all([_pp(i, title=f"P{i:02d}") for i in range(22)])
    r = client.post(f"/pending/0/{action}", data={"first.pending": "21"})
    assert r.status_code == 200
    assert _pending_titles(r.text) == (["P21"] if action == "skip" else ["P21", "P00"])


def test_a_potential_download_link_keeps_the_section_on_its_page(client, cfg):
    from harmonist import pending_downloads as pd

    _make_album(cfg, "Owned")
    album = next(a for a in scanner.scan(cfg.paths.music_dir) if a.title == "Owned")
    pd.replace_all([_pp(i, title=f"P{i:02d}") for i in range(22)])
    r = client.post("/pending/0/match", data={"album_id": album.id, "first.pending": "21"})
    assert r.status_code == 200
    assert _pending_titles(r.text) == ["P21"]


def test_every_action_redrawing_potential_downloads_sends_back_the_pages(client, cfg):
    """Each button whose answer replaces the section, on a potential-download
    card and on the cards that suggest a purchase, sends the Inbox's pages
    with it, or the section would come back on its first."""
    from bs4 import BeautifulSoup

    from harmonist import pending_downloads as pd

    d = _needs_sync_album(cfg, "Reunion", "rel-r")
    a = next(x for x in scanner.scan(cfg.paths.music_dir) if x.path == d)
    pd.replace_all(
        [_pp(90, band=a.artist, title=a.title, url="https://x.bandcamp.com/album/reunited")]
    )
    soup = BeautifulSoup(client.get("/tasks").text, "html.parser")
    actions = soup.select('[hx-target="#pending-section"]')
    # Download, Don't download, the card's own Link, the Needs Linking card's
    # Link to the purchase it suggests, and the heading's Download and Don't
    # download for the ticked cards (#1221).
    assert {b["hx-post"] for b in actions} == {
        "/pending/90/download",
        "/pending/90/skip",
        "/pending/90/match",
        "/pending/download",
        "/pending/skip",
    }
    assert len(actions) == 6
    sent = [{part.strip() for part in b["hx-include"].split(",")} for b in actions]
    assert all("[data-inbox-paging]" in parts for parts in sent)


def _picks(body: str) -> dict[int, str | None]:
    """Each potential download's selection box, by purchase: what it sends
    once ticked, or None for one that can't be ticked."""
    from bs4 import BeautifulSoup

    section = BeautifulSoup(body, "html.parser").find(id="pending-section")
    picks: dict[int, str | None] = {}
    for box in section.select('input.update-pick[name="purchase"]'):
        value = str(box["value"])
        picks[int(value.partition(":")[0])] = None if box.has_attr("disabled") else value
    return picks


def _since(marker: int) -> list[activity_store.StoredEvent]:
    """Activity written after the event `marker`, oldest first."""
    return [e for e in reversed(activity_store.recent(1000)) if e.id > marker]


def _last_event() -> int:
    latest = activity_store.recent(1)
    return latest[0].id if latest else 0


@pytest.mark.parametrize("action", ["download", "skip"])
def test_a_bulk_decision_does_what_a_press_on_each_card_would(client, cfg, monkeypatch, action):
    """Ticking purchases and pressing the heading's Download or Don't download
    leaves the purchases, the ignores and Activity as a press on each of their
    cards would, with no rescan, as one action rather than one per purchase
    (#1221)."""
    from harmonist import pending_downloads as pd

    scans: list[int] = []
    monkeypatch.setattr(client.app.state.scan_runner, "request_scan", lambda: scans.append(1))
    shown = [_pp(i, band=f"Band {i}", title=f"Title {i}") for i in (1, 2, 3)]

    def outcome(press):
        pd.reset()
        pd.replace_all(shown)
        cfg.ignores_file.unlink(missing_ok=True)
        picks = _picks(client.get("/tasks").text)
        marker = _last_event()
        press(picks)
        events = _since(marker)
        ignores = cfg.ignores_file.read_text() if cfg.ignores_file.exists() else ""
        decided = (
            [p.item_id for p in pd.all_pending()],
            [i for i in (1, 2, 3) if pd.is_approved(i)],
            ignores,
            [(e.level, e.source, e.message, e.album_id) for e in events],
        )
        return decided, {e.action_id for e in events}

    def on_each_card(picks):
        for item in (1, 2):
            assert client.post(f"/pending/{item}/{action}").status_code == 200

    def on_the_heading(picks):
        chosen = [picks[1], picks[2]]
        assert client.post(f"/pending/{action}", data={"purchase": chosen}).status_code == 200

    each, each_actions = outcome(on_each_card)
    together, together_actions = outcome(on_the_heading)
    assert together == each
    assert len(each[3]) == 2
    assert len(each_actions) == 2 and len(together_actions) == 1
    assert scans == []


@pytest.mark.parametrize("action", ["download", "skip"])
def test_a_bulk_decision_taken_twice_changes_nothing_the_second_time(client, cfg, action):
    from bs4 import BeautifulSoup

    from harmonist import pending_downloads as pd

    pd.replace_all([_pp(i, title=f"P{i}") for i in (1, 2, 3)])
    picks = _picks(client.get("/tasks").text)
    chosen = {"purchase": [picks[1], picks[2]]}
    assert client.post(f"/pending/{action}", data=chosen).status_code == 200
    ignores = cfg.ignores_file.read_text() if cfg.ignores_file.exists() else ""
    marker = _last_event()
    again = client.post(f"/pending/{action}", data=chosen)
    assert again.status_code == 200
    assert _since(marker) == []
    assert (cfg.ignores_file.read_text() if cfg.ignores_file.exists() else "") == ignores
    assert [p.item_id for p in pd.all_pending()] == [3]
    assert "harmonist-status" not in again.headers.get("HX-Trigger", "")
    assert BeautifulSoup(again.text, "html.parser").find(id="pending-section") is not None


@pytest.mark.parametrize("action", ["download", "skip"])
def test_a_bulk_decision_refuses_what_changed_since_it_was_shown(client, cfg, action):
    """A ticked purchase is decided as its card showed it or not at all. One a
    sync has since dropped, one it lists differently, and one whose album has
    since turned up in the library are each left as they are; the rest are
    decided, and the section is drawn as it now is, with why."""
    from harmonist import pending_downloads as pd

    found = _make_album(cfg, "Found")
    artist = next(a for a in scanner.scan(cfg.paths.music_dir) if a.title == "Found").artist
    away = cfg.paths.music_dir.parent / "away"
    found.rename(away)
    pd.replace_all(
        [
            _pp(1, title="Dropped"),
            _pp(2, title="Retitled"),
            _pp(3, band=artist, title="Found"),
            _pp(4, title="Kept"),
        ]
    )
    picks = _picks(client.get("/tasks").text)
    assert all(picks[i] is not None for i in (1, 2, 3, 4))
    pd.replace_all(
        [_pp(2, title="Retitled again"), _pp(3, band=artist, title="Found"), _pp(4, title="Kept")]
    )
    away.rename(found)
    marker = _last_event()
    r = client.post(f"/pending/{action}", data={"purchase": [picks[i] for i in (1, 2, 3, 4)]})
    assert r.status_code == 200
    assert sorted(p.item_id for p in pd.all_pending()) == [2, 3]
    assert [pd.is_approved(i) for i in (1, 2, 3, 4)] == [False, False, False, action == "download"]
    ignored = cfg.ignores_file.read_text() if cfg.ignores_file.exists() else ""
    assert [i for i in (1, 2, 3, 4) if f"{i}  #" in ignored] == ([4] if action == "skip" else [])
    decided = [e.message for e in _since(marker) if e.level != Level.WARNING]
    assert len(decided) == 1 and "Kept" in decided[0]
    status = json.loads(r.headers["HX-Trigger"])["harmonist-status"]
    assert status["level"] == Level.WARNING
    assert "3" in status["details"]
    redrawn = _picks(r.text)
    # The one downloaded stays listed, chosen for the next sync, until it syncs.
    assert sorted(redrawn) == ([2, 3, 4] if action == "download" else [2, 3])
    assert redrawn[2] == f"2:{pd.get(2).token}" and redrawn[2] != picks[2]
    assert redrawn[3] is None and redrawn.get(4) is None


def test_only_a_purchase_nothing_in_the_library_resembles_can_be_ticked(client, cfg):
    """One whose library search found an album is decided on its own card,
    where the album is beside it: its box can't be ticked, and a selection
    naming it anyway leaves it be (#1221)."""
    from harmonist import pending_downloads as pd

    _make_album(cfg, "Found")
    artist = next(a for a in scanner.scan(cfg.paths.music_dir) if a.title == "Found").artist
    pd.replace_all([_pp(1, band=artist, title="Found"), _pp(2, title="Unknown")])
    picks = _picks(client.get("/tasks").text)
    assert picks[1] is None and picks[2] is not None
    token = picks[2].partition(":")[2]
    forged = f"1:{pd.get(1).token}"
    assert token and forged != picks[2]
    r = client.post("/pending/download", data={"purchase": [forged, picks[2]]})
    assert r.status_code == 200
    assert [p.item_id for p in pd.all_pending()] == [1]
    assert not pd.is_approved(1) and pd.is_approved(2)


def test_a_bulk_decision_keeps_the_section_on_its_page(client):
    from harmonist import pending_downloads as pd

    pd.replace_all([_pp(i, title=f"P{i:02d}") for i in range(23)])
    picks = _picks(client.get("/tasks", params={"first.pending": "21"}).text)
    assert sorted(picks) == [20, 21, 22]
    r = client.post("/pending/skip", data={"purchase": [picks[20]], "first.pending": "21"})
    assert r.status_code == 200
    assert _pending_titles(r.text) == ["P21", "P22"]


def test_a_bulk_decision_with_nothing_ticked_decides_nothing(client, cfg):
    from harmonist import pending_downloads as pd

    pd.replace_all([_pp(1)])
    r = client.post("/pending/skip", data={})
    assert r.status_code == 200
    assert [p.item_id for p in pd.all_pending()] == [1]
    assert not cfg.ignores_file.exists()
    assert json.loads(r.headers["HX-Trigger"])["harmonist-status"]["level"] == Level.WARNING


def _card(body: str, item_id: int):
    """A potential download's card, as drawn."""
    from bs4 import BeautifulSoup

    return BeautifulSoup(body, "html.parser").find(id=f"pending-{item_id}")


def test_a_purchase_chosen_for_download_stays_listed_until_the_sync(client):
    """Download keeps the purchase in Potential downloads, saying it downloads
    on the next sync, with an Undo, and it can't be ticked (#1221)."""
    from harmonist import pending_downloads as pd

    pd.replace_all([_pp(1, title="Chosen"), _pp(2, title="Other")])
    r = client.post("/pending/1/download")
    for body in (r.text, client.get("/tasks").text):
        card = _card(body, 1)
        assert "Will download on the next sync" in card.get_text(" ", strip=True)
        undo = card.find("button", string=re.compile(r"\s*Undo\s*"))
        assert undo["hx-post"] == "/pending/1/undo"
        assert undo["hx-include"] == "[data-inbox-paging]"
        assert not card.find_all("button", string=re.compile(r"\s*Download\s*"))
        assert _picks(body)[1] is None


def test_undo_puts_a_purchase_back_to_be_decided_once(client):
    from harmonist import pending_downloads as pd

    pd.replace_all([_pp(1, band="Band", title="Chosen")])
    assert client.post("/pending/1/download").status_code == 200
    marker = _last_event()
    r = client.post("/pending/1/undo")
    assert r.status_code == 200
    assert not pd.is_approved(1)
    assert [p.item_id for p in pd.all_pending()] == [1]
    assert _picks(r.text)[1] is not None
    said = _since(marker)
    assert [(e.source, e.level) for e in said] == [(Source.ACTIVITY, Level.INFO)]
    assert "Band — Chosen" in said[0].message
    assert len({e.action_id for e in said}) == 1

    marker = _last_event()
    assert client.post("/pending/1/undo").status_code == 200
    assert _since(marker) == []
    assert not pd.is_approved(1)
    assert [p.item_id for p in pd.all_pending()] == [1]


def test_undo_after_the_sync_has_taken_the_purchase_changes_nothing(client):
    from harmonist import pending_downloads as pd

    pd.replace_all([_pp(1)])
    assert client.post("/pending/1/download").status_code == 200
    pd.replace_all([], settled={1})  # the sync downloaded it
    marker = _last_event()
    r = client.post("/pending/1/undo")
    assert r.status_code == 200
    assert _since(marker) == []
    assert not pd.is_approved(1)
    assert pd.all_pending() == []
    assert _card(r.text, 1) is None


def test_undo_keeps_the_section_on_its_page(client):
    from harmonist import pending_downloads as pd

    pd.replace_all([_pp(i, title=f"P{i:02d}") for i in range(22)])
    assert client.post("/pending/0/download").status_code == 200
    r = client.post("/pending/0/undo", data={"first.pending": "21"})
    assert r.status_code == 200
    assert _pending_titles(r.text) == ["P20", "P21"]


@pytest.fixture
def break_kept_downloads(client):
    """Make the app's store unable to keep or forget a Download (#1243), as a
    database that can't be written is, through the store's own error path."""
    yield lambda: activity_store._ensure().execute("DROP TABLE approved_downloads")
    activity_store.init_memory()


def _status(r) -> tuple[str, str, str]:
    said = json.loads(r.headers["HX-Trigger"])["harmonist-status"]
    return said["verb"], said["details"], said["level"]


def test_a_download_that_cannot_be_kept_says_so_and_stays_undecided(client, break_kept_downloads):
    from harmonist import pending_downloads as pd

    pd.replace_all([_pp(1)])
    break_kept_downloads()
    marker = _last_event()
    r = client.post("/pending/1/download")
    assert r.status_code == 503
    assert _status(r) == ("Download not chosen", "it could not be saved; try again", "error")
    assert not pd.is_approved(1)
    assert [p.item_id for p in pd.all_pending()] == [1]
    assert not [e for e in _since(marker) if e.message.startswith("Will download")]


def test_ticked_downloads_that_cannot_be_kept_say_so_and_stay_undecided(
    client, break_kept_downloads
):
    from harmonist import pending_downloads as pd

    pd.replace_all([_pp(1, title="One"), _pp(2, title="Two")])
    picks = _picks(client.get("/tasks").text)
    break_kept_downloads()
    r = client.post("/pending/download", data={"purchase": [picks[1], picks[2]]})
    assert r.status_code == 200
    assert _status(r) == (
        "Download not chosen",
        "2 potential downloads could not be saved; try again",
        "error",
    )
    assert [p.item_id for p in pd.all_pending()] == [1, 2]
    assert _picks(r.text) == picks


def test_an_undo_that_cannot_be_kept_says_so_and_the_download_stands(client, break_kept_downloads):
    """A restart would revive an Undo the store didn't take (#1243)."""
    from harmonist import pending_downloads as pd

    pd.replace_all([_pp(1)])
    assert client.post("/pending/1/download").status_code == 200
    break_kept_downloads()
    r = client.post("/pending/1/undo")
    assert r.status_code == 503
    assert _status(r) == ("Download not undone", "it could not be saved; try again", "error")
    assert pd.is_approved(1)
    assert pd.all_pending() == []


@pytest.mark.parametrize("why", ["albums", "address"])
def test_a_purchase_that_resembles_more_than_one_album_is_decided_on_its_card(client, cfg, why):
    """A purchase the library search finds two albums for, or that shares its
    Bandcamp address with an album from another Bandcamp page (#425), has no
    one album to show beside it. It can't be ticked, its card says why, and a
    selection naming it anyway leaves it be (#1221)."""
    from harmonist import pending_downloads as pd

    if why == "albums":
        _make_album(cfg, "Found")
        _make_album(cfg, "Found Again")
        shown = _pp(1, band="", title="Found")
    else:
        other = _make_album(cfg, "Elsewhere")
        sc.write(other, Sidecar(store_url="https://label.bandcamp.com/album/found"))
        shown = _pp(1, title="Found", url="https://band.bandcamp.com/album/found")
    pd.replace_all([shown, _pp(2, title="Unknown")])
    body = client.get("/tasks").text
    picks = _picks(body)
    assert picks[1] is None and picks[2] is not None
    said = _card(body, 1).get_text(" ", strip=True)
    if why == "albums":
        assert "Looks like 2 albums you have: decide it here." in said
    else:
        assert (
            "Looks like ? — Elsewhere, at /album/found on another Bandcamp page: "
            "decide it here." in said
        )
    r = client.post("/pending/download", data={"purchase": [f"1:{shown.token}", picks[2]]})
    assert r.status_code == 200
    assert not pd.is_approved(1) and pd.is_approved(2)
    assert [p.item_id for p in pd.all_pending()] == [1]


def test_an_address_shared_on_the_same_bandcamp_page_is_the_same_release(client, cfg):
    """On one Bandcamp page an /album/ name is the release (#425): a sync
    downloading the purchase finds it on disk and skips it. So an album there,
    linked to another purchase, doesn't make the card say it's elsewhere, and
    it can be ticked (#1221)."""
    from harmonist import pending_downloads as pd

    other = _make_album(cfg, "Elsewhere")
    sc.write(
        other,
        Sidecar(
            store_url="https://band.bandcamp.com/album/found", bandcamp=BandcampInfo(item_id=9)
        ),
    )
    pd.replace_all([_pp(1, title="Found", url="https://band.bandcamp.com/album/found")])
    body = client.get("/tasks").text
    assert _picks(body)[1] is not None
    assert "Looks like" not in _card(body, 1).get_text(" ", strip=True)


def test_pending_card_has_inline_library_search(client):
    """The card carries the unified 'already in your library?' live search inline
    (no separate Match toggle) — the search box + results container are always
    present, so the auto-match and a manual search share one coherent surface."""
    from harmonist import pending_downloads as pd

    pd.replace_all([_pp(44, band="Variant", title="Sequential Sleep")])
    body = client.get("/tasks").text
    assert "Already in your library?" in body
    assert 'name="q"' in body  # the inline library search input
    assert 'id="match-results-44"' in body  # the results container the search targets


def test_pending_match_results_endpoint_searches_library(client, cfg):
    """The inline search hits /pending/{id}/match/results, returning library rows."""
    from harmonist import pending_downloads as pd

    _make_album(cfg, "Sequential Sleep")
    pd.replace_all([_pp(44, band="Variant", title="Sequential Sleep")])
    r = client.get("/pending/44/match/results", params={"q": "Sequential"})
    assert r.status_code == 200
    assert "Sequential Sleep" in r.text
    assert "/pending/44/match" in r.text  # each row Links via the match POST


def test_pending_result_opens_the_album_page_to_verify(client, cfg):
    """#129: verifying a match opens the album's page in a NEW TAB rather than a
    dialog. You're mid-task in the pending list, and navigating away from it is
    the one thing the dialog was protecting against — a new tab protects it just
    as well, without a dialog lifecycle, and the Link button is still right
    there in the row."""
    from harmonist import pending_downloads as pd
    from harmonist import scanner
    from harmonist import sidecar as scmod

    d = _make_album(cfg, "Black Soma", mbid="rel-bs")
    scmod.write(d, Sidecar(mb_release_id="rel-bs"))
    album_id = _id_for(cfg, d)
    a = next(x for x in scanner.scan(cfg.paths.music_dir) if x.path == d)
    # Pending band/title match the on-disk album → it's seeded as the suggestion,
    # whose row deep-links into the verify modal.
    pd.replace_all([_pp(77, band=a.artist, title=a.title, url="https://3six.net/album/black-soma")])

    body = client.get("/tasks").text
    # The result row links to the album's page, in a new tab, with noopener —
    # target=_blank without it hands the opened page a reference back.
    assert f'href="/album/{album_id}" target="_blank" rel="noopener"' in body
    # …and Link is still on the row itself, carrying the pending item and album.
    assert "/pending/77/match" in body
    assert f'"album_id": "{album_id}"' in body


def test_pending_match_link_fills_item_id(client, cfg):
    """Linking a potential download to an on-disk album writes the purchase's
    item_id + store_url onto that album's sidecar, and drops it from pending."""
    from harmonist import pending_downloads as pd
    from harmonist import sidecar as scmod

    d = _make_album(cfg, "Existing", mbid="rel-xyz")
    scmod.write(d, Sidecar(mb_release_id="rel-xyz"))
    album_id = _id_for(cfg, d)

    pd.replace_all([_pp(45, url="https://x.bandcamp.com/album/y")])
    from harmonist import activity

    activity.clear()
    r = client.post("/pending/45/match", data={"album_id": album_id})
    assert r.status_code == 200
    assert pd.get(45) is None
    sc = scmod.read(d)
    assert sc.bandcamp is not None
    assert sc.bandcamp.item_id == 45
    assert sc.store_url == "https://x.bandcamp.com/album/y"
    # A manual link is logged like an auto-link: "Linked <purchase> → <album>".
    assert any(m.message.startswith("Linked ") for m in activity.recent(5))


def test_pending_match_to_library_album_skips_rescan(client, cfg, monkeypatch):
    """Matching a potential download to a Library (COMPLETE) album leaves it
    complete — no inbox change — so it must NOT trigger a full rescan (the flicker
    the user hit while working through the adoption residue)."""
    from datetime import datetime

    from harmonist import pending_downloads as pd

    d = _make_tagged_album(cfg, "Lib Match", mbid="rel-lm", tagged_at=datetime.now(UTC))
    calls: list[int] = []
    monkeypatch.setattr(
        client.app.state.scan_runner, "request_scan", lambda *a, **k: calls.append(1)
    )
    pd.replace_all([_pp(46, url="https://x.bandcamp.com/album/z")])
    r = client.post("/pending/46/match", data={"album_id": _id_for(cfg, d)})
    assert r.status_code == 200
    assert calls == []  # no rescan → no inbox flicker


def test_pending_match_to_surrender_triggers_rescan(client, cfg, monkeypatch):
    """Matching a Needs-Sync (surrender) album moves it out of the inbox → a
    rescan IS needed so its card clears."""
    from harmonist import pending_downloads as pd

    d = _needs_sync_album(cfg, "Surr Match", "rel-sm")
    calls: list[int] = []
    monkeypatch.setattr(
        client.app.state.scan_runner, "request_scan", lambda *a, **k: calls.append(1)
    )
    pd.replace_all([_pp(47, url="https://x.bandcamp.com/album/w")])
    r = client.post("/pending/47/match", data={"album_id": _id_for(cfg, d)})
    assert r.status_code == 200
    assert calls == [1]  # rescanned


def test_claim_pending_by_store_url_is_subdomain_insensitive(client):
    """Tagging an album whose store_url matches a pending purchase claims it out of
    the list (the purchase is now on disk) — matched by slug, so a label vs artist
    subdomain for the same edition still resolves. Unrelated pending is untouched.
    This is the belt-and-braces behind confirming a mis-tag."""
    from harmonist import pending_downloads as pd
    from harmonist.retag import _claim_pending_by_store_url

    pd.replace_all(
        [
            _pp(60, url="https://label.bandcamp.com/album/x"),
            _pp(61, url="https://other.bandcamp.com/album/z"),
        ]
    )
    # Same slug, DIFFERENT subdomain (artist page vs label page).
    _claim_pending_by_store_url("https://artist.bandcamp.com/album/x")
    assert pd.get(60) is None
    assert pd.get(61) is not None
    # No-op on empty / non-matching input.
    _claim_pending_by_store_url(None)
    _claim_pending_by_store_url("https://nope.bandcamp.com/album/nomatch")
    assert pd.get(61) is not None


def test_reconcile_suggestions_unambiguous_both_directions(cfg):
    """Case-B pairing by approximate artist+title (store_url join failed): the
    potential download points at the on-disk album, and the surrender album points
    back at the potential download — both unambiguous."""
    from harmonist import scanner
    from harmonist.web.main import _reconcile_suggestions

    cfg.paths.music_dir.mkdir(parents=True, exist_ok=True)
    d = _needs_sync_album(cfg, "Reunion", "rel-r")
    albums = scanner.scan(cfg.paths.music_dir)
    a = next(x for x in albums if x.path == d)
    # Same name, DIFFERENT slug (the realistic case B — a re-slug / rip).
    pend = [_pp(70, band=a.artist, title=a.title, url="https://x.bandcamp.com/album/reunited")]
    ps, ss = _reconcile_suggestions(albums, pend, cfg.paths.music_dir)
    assert ps[70]["id"] == a.id  # P→A
    assert ss[a.id].item_id == 70  # A→P


def test_reconcile_suggestions_ambiguous_is_skipped(cfg):
    """Two potential downloads with the same normalized name → the album can't tell
    which it is → no surrender suggestion (safety via uniqueness). Each pending
    still uniquely points at the one album."""
    from harmonist import scanner
    from harmonist.web.main import _reconcile_suggestions

    cfg.paths.music_dir.mkdir(parents=True, exist_ok=True)
    d = _needs_sync_album(cfg, "Reunion", "rel-r")
    albums = scanner.scan(cfg.paths.music_dir)
    a = next(x for x in albums if x.path == d)
    pend = [
        _pp(70, band=a.artist, title=a.title, url="https://x.bandcamp.com/album/a"),
        _pp(71, band=a.artist, title=a.title, url="https://y.bandcamp.com/album/b"),
    ]
    ps, ss = _reconcile_suggestions(albums, pend, cfg.paths.music_dir)
    assert a.id not in ss  # ambiguous on the album side
    assert ps[70]["id"] == a.id  # each pending still uniquely points at the album
    assert ps[71]["id"] == a.id


def test_reconcile_suggestions_skips_already_linked_album(cfg):
    """An album already linked to a purchase (item_id set) is not a case-B
    candidate — it's done, so no suggestion points at it."""
    from harmonist import scanner
    from harmonist.web.main import _reconcile_suggestions

    cfg.paths.music_dir.mkdir(parents=True, exist_ok=True)
    d = _make_album(cfg, "Linked")
    sc.write(
        d,
        Sidecar(
            mb_release_id="rel-l",
            store_url="https://x.bandcamp.com/album/linked",
            bandcamp=BandcampInfo(item_id=123),
        ),
    )
    albums = scanner.scan(cfg.paths.music_dir)
    a = next(x for x in albums if x.path == d)
    pend = [_pp(80, band=a.artist, title=a.title, url="https://x.bandcamp.com/album/other")]
    ps, _ = _reconcile_suggestions(albums, pend, cfg.paths.music_dir)
    assert 80 not in ps


def test_reconcile_suggestions_includes_library_albums(cfg):
    """A COMPLETE (Library) album that's unlinked (no item_id) is still a match
    candidate — the "36" case: a real Bandcamp purchase whose files lost the
    Bandcamp comment, so it landed in Library. The potential-download match must
    reach into the library, not just the inbox, to recover it."""
    from harmonist import scanner
    from harmonist.models import AlbumState
    from harmonist.web.main import _reconcile_suggestions

    cfg.paths.music_dir.mkdir(parents=True, exist_ok=True)
    # Tagged (files carry the MBID), no Bandcamp store_url, no item_id → COMPLETE.
    d = _make_album(cfg, "Black Soma", mbid="rel-bs")
    sc.write(d, Sidecar(mb_release_id="rel-bs"))
    albums = scanner.scan(cfg.paths.music_dir)
    a = next(x for x in albums if x.path == d)
    assert a.state == AlbumState.COMPLETE  # it's in the Library, not the inbox
    pend = [_pp(81, band=a.artist, title=a.title, url="https://3six.bandcamp.com/album/black-soma")]
    ps, _ = _reconcile_suggestions(albums, pend, cfg.paths.music_dir)
    assert ps[81]["id"] == a.id  # the library album is offered as the match


def _surrendered_album(cfg, name: str, mbid: str) -> Path:
    """An album that surrendered: files tagged with `mbid`, but the sidecar's
    mb_release_id was cleared and an `unmatched_purchase` candidate stashed →
    NEEDS_MBID (the 'No Bandcamp purchase found' card)."""
    d = _make_album(cfg, name, mbid=mbid)
    sc.write(
        d,
        Sidecar(
            store_url=f"https://x.bandcamp.com/album/{name.lower().replace(' ', '-')}",
            mb_release_id=None,
            mb_match_candidate=MatchCandidate(
                mb_release_id=mbid,
                confidence="exact",
                file_count=1,
                track_count=1,
                unmatched_purchase=True,
            ),
        ),
    )
    return d


def test_reconcile_suggestions_includes_surrendered_albums(cfg):
    """A surrendered album (NEEDS_MBID + unmatched_purchase) gets the reverse
    suggestion too, not just NEEDS_SYNC — that's where unmatched albums live."""
    from harmonist import scanner
    from harmonist.models import AlbumState
    from harmonist.web.main import _reconcile_suggestions

    cfg.paths.music_dir.mkdir(parents=True, exist_ok=True)
    d = _surrendered_album(cfg, "Surrendered One", "rel-s1")
    albums = scanner.scan(cfg.paths.music_dir)
    a = next(x for x in albums if x.path == d)
    assert a.state == AlbumState.NEEDS_MBID
    pend = [_pp(60, band=a.artist, title=a.title, url="https://x.bandcamp.com/album/other")]
    _, ss = _reconcile_suggestions(albums, pend, cfg.paths.music_dir)
    assert ss[a.id].item_id == 60


def test_norm_artist_collapses_collab_and_feat_variants():
    """A collaboration written differently across sources normalizes the same:
    Bandcamp 'A / B' vs tagged 'A and B'/'A & B', and 'A feat. B' vs 'A'."""
    from harmonist.web.main import _norm_artist

    assert _norm_artist("Jah Wobble and Bill Laswell") == _norm_artist("Jah Wobble / Bill Laswell")
    assert _norm_artist("A & B") == _norm_artist("A / B")
    assert _norm_artist("Bonobo feat. Andreya Triana") == _norm_artist("Bonobo")
    assert _norm_artist("Above and Beyond") != _norm_artist("Tycho")  # not everything collapses


def test_reconcile_suggestions_matches_collab_artist_separator(cfg):
    """The Radioaxiom case: on-disk artist 'A and B' (tags) vs purchase band 'A / B'
    (Bandcamp) still matches — the artist normalization collapses the separator."""
    from harmonist import scanner
    from harmonist.web.main import _reconcile_suggestions

    cfg.paths.music_dir.mkdir(parents=True, exist_ok=True)
    d = _make_album(cfg, "Radioaxiom", mbid="rel-ra")
    f = next(d.glob("*.m4a"))
    audio = MP4(f)
    audio[ATOM_ARTIST] = ["Jah Wobble and Bill Laswell"]
    audio[ATOM_ALBUM] = ["Radioaxiom"]
    audio.save()
    sc.write(
        d,
        Sidecar(
            store_url="http://billlaswell.bandcamp.com",
            mb_release_id=None,
            mb_match_candidate=MatchCandidate(
                mb_release_id="rel-ra",
                confidence="exact",
                file_count=1,
                track_count=1,
                unmatched_purchase=True,
            ),
        ),
    )
    albums = scanner.scan(cfg.paths.music_dir)
    a = next(x for x in albums if x.path == d)
    assert a.artist == "Jah Wobble and Bill Laswell"
    pend = [
        _pp(70, band="Jah Wobble / Bill Laswell", title="Radioaxiom", url="https://x.net/album/ra")
    ]
    ps, ss = _reconcile_suggestions(albums, pend, cfg.paths.music_dir)
    assert 70 in ps  # forward: pending → album
    assert a.id in ss  # reverse: surrendered album → pending


def test_link_surrendered_album_un_surrenders_to_complete(client, cfg):
    """Linking a potential download to a surrendered album restores its release id
    from the candidate (files are still tagged) → Library, and links the item_id."""
    from harmonist import pending_downloads as pd
    from harmonist import sidecar as scmod
    from harmonist.models import AlbumState
    from harmonist.scanner import scan

    d = _surrendered_album(cfg, "Undo Surrender", "rel-us")
    pd.replace_all([_pp(61, url="https://x.bandcamp.com/album/undo")])
    r = client.post("/pending/61/match", data={"album_id": _id_for(cfg, d)})
    assert r.status_code == 200
    loaded = scmod.read(d)
    assert loaded.bandcamp.item_id == 61
    assert loaded.mb_release_id == "rel-us"  # restored from the candidate
    assert loaded.mb_match_candidate is None  # surrender cleared
    assert next(x for x in scan(cfg.paths.music_dir) if x.path == d).state == AlbumState.COMPLETE


def test_surrender_card_shows_reverse_suggestion(client, cfg):
    """A surrendered album with a matching potential download LEADS with the Link
    (positive framing), not the contradictory 'No Bandcamp purchase found' panel."""
    from harmonist import pending_downloads as pd
    from harmonist import scanner

    d = _surrendered_album(cfg, "Reverse Vis", "rel-rv")
    a = next(x for x in scanner.scan(cfg.paths.music_dir) if x.path == d)
    pd.replace_all([_pp(62, band=a.artist, title=a.title, url="https://x.bandcamp.com/album/rv2")])
    body = client.get("/tasks").text
    assert "Looks like a purchase you own" in body
    assert "/pending/62/match" in body
    # With a match, the contradictory "No Bandcamp purchase found" panel is dropped.
    card = body[body.index('id="task-' + a.id) :]
    assert "No Bandcamp purchase found" not in card[: card.index("</section>")]


def test_case_b_suggestions_render_on_both_cards(client, cfg):
    """The potential-download card shows 'Already in your library?' with a Link-these
    button to the matched album, and the surrender card shows the reverse — both
    posting to the same /pending/{id}/match link."""
    from harmonist import pending_downloads as pd
    from harmonist import scanner

    d = _needs_sync_album(cfg, "Reunion", "rel-r")
    a = next(x for x in scanner.scan(cfg.paths.music_dir) if x.path == d)
    pd.replace_all(
        [_pp(90, band=a.artist, title=a.title, url="https://x.bandcamp.com/album/reunited")]
    )
    body = client.get("/tasks").text
    assert "Already in your library?" in body  # potential-download card suggestion
    assert "You may have already downloaded this purchase:" in body  # surrender card
    assert f'"album_id": "{a.id}"' in body  # both Links target this album
    assert "/pending/90/match" in body


def test_pending_section_open_by_default_with_summary(client):
    """The potential-downloads list is an OPEN <details> with a one-line summary —
    these purchases need reviewing, so we don't hide them behind an expander. The
    user can still collapse it (open state is preserved across swaps). Its
    heading is the one every section has (#1221): the count beside the title,
    once, and the line under it outside <summary>, so a click on it folds
    nothing."""
    from bs4 import BeautifulSoup

    from harmonist import pending_downloads as pd

    pd.replace_all([_pp(50), _pp(51)])
    fold = BeautifulSoup(client.get("/tasks").text, "html.parser").find(id="group-PENDING")
    assert fold.name == "details" and fold.has_attr("open")
    heading = fold.summary.find("h2")
    assert " ".join(heading.get_text().split()) == "Potential downloads · 2"
    line = fold.select_one(".inbox-fold__line")
    assert line.find_parent("summary") is None
    assert line.get_text().startswith("Purchases you own but haven't downloaded")
    assert "2" not in line.get_text()


# ---------- Sync popover (link-only override) ----------


def test_sync_popover_forces_link_only(client, monkeypatch):
    """The popover posts from_popover + link_only → the runner gets an explicit
    link-only override."""
    runner = client.app.state.sync_runner
    monkeypatch.setattr(runner, "start", lambda: None)  # don't spawn a real sync
    r = client.post("/sync", data={"from_popover": "true", "link_only": "true"})
    assert r.status_code == 200
    assert runner.link_only_override is True


def test_sync_popover_unchecked_forces_download_mode(client, monkeypatch):
    """from_popover with the link-only checkbox absent → explicit False (not auto)."""
    runner = client.app.state.sync_runner
    monkeypatch.setattr(runner, "start", lambda: None)
    r = client.post("/sync", data={"from_popover": "true"})
    assert r.status_code == 200
    assert runner.link_only_override is False


def test_plain_sync_button_leaves_link_only_auto(client, monkeypatch):
    """The plain Sync button (no popover fields) → None → auto-detect link-only."""
    runner = client.app.state.sync_runner
    monkeypatch.setattr(runner, "start", lambda: None)
    r = client.post("/sync")
    assert r.status_code == 200
    assert runner.link_only_override is None


def test_sync_popover_exposes_ids_for_live_default_js(client, cfg):
    """The popover renders the ids the /status poll binds to — the JS derives the
    link-only default from the live count. Guards the contract so a template
    rename can't silently break the wiring."""
    body = "# Netscape HTTP Cookie File\n.bandcamp.com\tTRUE\t/\tFALSE\t0\tident\tabc\n"
    client.post("/bandcamp/cookies", data={"cookies_text": body})
    home = client.get("/").text
    assert 'id="sync-control"' in home
    assert 'id="sync-link-only"' in home


# ---------- ignores.txt: write region + the "Won't download" surface (#19/#77) ----------

_IGNORES_WITH_SEPARATOR = """\
# This file allows you to exclude releases from downloads.
1111  # Manually / Added
# =========================================================
2222  # Already / Downloaded
3333  # Also Already / Downloaded
"""


def test_ignore_is_written_above_the_separator(client, cfg):
    """#77: a declined purchase belongs in the USER region. Appending put it in
    bandcampsync's auto-managed region, where it's indistinguishable from
    'already downloaded' and gets clobbered when bandcampsync rewrites the file."""
    from harmonist.web.main import _append_ignore

    cfg.ignores_file.parent.mkdir(parents=True, exist_ok=True)
    cfg.ignores_file.write_text(_IGNORES_WITH_SEPARATOR)

    _append_ignore(cfg.ignores_file, 4444, "New / Ignore")

    lines = cfg.ignores_file.read_text().splitlines()
    sep = next(i for i, ln in enumerate(lines) if "=========" in ln)
    ours = next(i for i, ln in enumerate(lines) if ln.startswith("4444"))
    assert ours < sep, "user ignore must land above the separator"
    # The auto-managed region is untouched.
    assert lines[sep + 1 :] == ["2222  # Already / Downloaded", "3333  # Also Already / Downloaded"]


def test_ignore_with_no_separator_still_appends(client, cfg):
    """A fresh ignores.txt has no separator yet (bandcampsync adds it at the end
    on first run), so everything present is user data — append is correct."""
    from harmonist.web.main import _append_ignore

    cfg.ignores_file.parent.mkdir(parents=True, exist_ok=True)
    cfg.ignores_file.write_text("# header only\n")
    _append_ignore(cfg.ignores_file, 55, "Solo / Ignore")
    assert "55  # Solo / Ignore" in cfg.ignores_file.read_text()


def test_ignored_surface_lists_only_user_entries(client, cfg):
    """#19: the surface must NOT list the auto-managed region — that's every
    album already downloaded, i.e. the user's whole collection."""
    from harmonist.web.main import _read_user_ignores

    cfg.ignores_file.parent.mkdir(parents=True, exist_ok=True)
    cfg.ignores_file.write_text(_IGNORES_WITH_SEPARATOR)

    got = _read_user_ignores(cfg.ignores_file)
    assert [i["item_id"] for i in got] == [1111]
    assert got[0]["label"] == "Manually / Added"

    # Lives on Settings, not the Inbox: a declined purchase is resolved, not
    # pending, so the Inbox stays a pure work queue.
    settings = client.get("/settings").text
    assert "Manually / Added" in settings
    assert "Already / Downloaded" not in settings
    assert "Manually / Added" not in client.get("/tasks").text


def test_restore_removes_only_from_the_user_region(client, cfg):
    """Restoring must never drop an id from the auto-managed region — that would
    make the next sync re-download an album the user already has."""
    from harmonist.web.main import _read_user_ignores

    cfg.ignores_file.parent.mkdir(parents=True, exist_ok=True)
    cfg.ignores_file.write_text(_IGNORES_WITH_SEPARATOR)

    r = client.post("/ignored/1111/restore")
    assert r.status_code == 200
    assert _read_user_ignores(cfg.ignores_file) == []
    # ...and the downloaded ids survive.
    text = cfg.ignores_file.read_text()
    assert "2222" in text and "3333" in text

    # Restoring an id that only exists in the auto region is a no-op.
    client.post("/ignored/2222/restore")
    assert "2222" in cfg.ignores_file.read_text()


def test_demo_mode_sandboxes_the_ignores_file(monkeypatch, tmp_path):
    """#77: demo shares the real CONFIG dir, so 'Don't download' on a demo
    purchase was appending fixture item_ids to the user's genuine ignores.txt."""
    from harmonist import config as config_mod

    monkeypatch.setenv("HARMONIST_DEMO_MODE", "1")
    monkeypatch.setenv("HARMONIST_CONFIG_DIR", str(tmp_path / "config"))
    cfg = config_mod.load()

    assert cfg.demo_mode
    assert cfg.paths.config_dir not in cfg.ignores_file.parents
    assert cfg.ignores_file.parent == cfg.paths.music_dir  # the demo sandbox


def test_ignore_is_not_written_twice(client, cfg):
    """#79: re-deciding the same purchase must not append a duplicate. Ours was
    the only unguarded writer — bandcampsync checks is_ignored() before its own
    adds — which is how a real file grew 55 lines for 31 unique ids."""
    from harmonist.web.main import _append_ignore, _read_user_ignores

    cfg.ignores_file.parent.mkdir(parents=True, exist_ok=True)
    cfg.ignores_file.write_text("# header\n")

    _append_ignore(cfg.ignores_file, 4242, "Band — Album")
    _append_ignore(cfg.ignores_file, 4242, "Band — Album")
    _append_ignore(cfg.ignores_file, 4242, "Band — Album (different label)")

    assert cfg.ignores_file.read_text().count("4242") == 1
    assert len(_read_user_ignores(cfg.ignores_file)) == 1


def test_ignore_already_in_the_auto_region_is_a_noop(client, cfg):
    """An id bandcampsync already recorded is honoured wherever it sits, so
    re-adding it to the user region would change nothing and just inflate the
    file — and would wrongly offer an album you HAVE for un-ignoring."""
    from harmonist.web.main import _append_ignore, _read_user_ignores

    cfg.ignores_file.parent.mkdir(parents=True, exist_ok=True)
    cfg.ignores_file.write_text(_IGNORES_WITH_SEPARATOR)

    _append_ignore(cfg.ignores_file, 2222, "Already / Downloaded")

    assert cfg.ignores_file.read_text().count("2222") == 1
    # Not promoted into the user region either.
    assert [i["item_id"] for i in _read_user_ignores(cfg.ignores_file)] == [1111]


# ---------- action correlation coverage (#84) ----------
#
# The mechanism is unit-tested in test_activity_store.py. The risk here is
# COVERAGE: an audit.record() outside any scope silently gets NULL, so each
# entry point that opens a scope needs one test proving it actually does.


def test_request_scope_correlates_the_action_with_its_audit_records(client, cfg, monkeypatch):
    """A state-changing request opens one scope, so the activity entry the
    handler writes and the sidecar audit beneath it share an action_id — even
    though audit.record() is called from deep inside sidecar.write(), which knows
    nothing about requests. This is what the contextvar buys."""
    from harmonist import activity, activity_store

    # Confirm, not re-tag: _audit_sidecar_change only records when a load-bearing
    # actually moves, so re-tagging to the SAME mbid audits nothing and would
    # make this pass vacuously. Confirming moves temp_uid -> mbid.
    d = _make_album(cfg, "Correlated")
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/corr",
            mb_match_candidate=MatchCandidate(
                mb_release_id="rel-corr", confidence="exact", file_count=1, track_count=1
            ),
        ),
    )
    aid = _id_for(cfg, d)
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda mbid: _release_for_match(mbid, n_tracks=1)
    )
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)
    activity.clear()

    assert client.post(f"/confirm/{aid}").status_code == 200
    # The write that finishes the request's action runs after it has answered,
    # and keeps its action (#1053).
    finish_writes(client.app)

    entry = next(e for e in activity.recent(10) if e.message.startswith("Matched"))
    assert entry.action_id, "the request opened no action scope"
    detail = activity_store.audit_by_action([entry.action_id])
    assert detail.get(entry.action_id), "no audit records correlated to the action"


def test_get_requests_open_no_action_scope(client, cfg):
    """GETs mutate nothing, so they shouldn't mint an id — an action id that
    correlates nothing is noise in the column."""
    from harmonist import activity, activity_store

    _make_album(cfg, "Idle")
    activity.clear()
    client.get("/tasks")
    activity.record("written during no action")

    assert activity_store.recent()[0].action_id is None


def test_reconcile_gives_each_album_its_own_action(cfg):
    """Per album, not per run: reconcile writes a sidecar and an activity entry
    for each, so each must be separately revertible."""
    from harmonist import activity
    from test.async_reconcile import reconcile_pending_orphans

    _make_album(cfg, "OrphanOne", mbid="rel-one")
    _make_album(cfg, "OrphanTwo", mbid="rel-two")
    activity.clear()

    reconcile_pending_orphans(cfg.paths.music_dir, fetch_urls=lambda mbid: [])

    ids = {e.action_id for e in activity.recent(20) if "New →" in e.message}
    assert len(ids) == 2, "the two albums should not share one action id"
    assert None not in ids


# ---------- A broken history store must not render as an empty one (#104) ----------


@pytest.fixture
def broken_store(monkeypatch):
    """Every activity_store operation fails, as a locked or corrupt DB would."""
    import sqlite3

    from harmonist import activity_store

    def boom():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(activity_store, "_ensure", boom)


def test_activity_feed_says_unavailable_rather_than_empty(client, broken_store):
    """The feed is re-polled every 2s, so rendering a store failure as "No
    activity yet" is how a broken store goes unnoticed for weeks on a NAS."""
    r = client.get("/activity")
    assert r.status_code == 200  # a polling panel must not 500 on a loop
    assert "Activity unavailable" in r.text
    assert "No activity yet" not in r.text


def test_album_page_says_history_unavailable_rather_than_nothing_recorded(client, cfg):
    """The sharpest form of the lie: the page would state as fact that Harmonist
    has never touched the album, at the moment the user asks what it did."""
    d = _make_album(cfg, "BrokenHistory")
    sc.write(d, sc.Sidecar(store_url="https://x.bandcamp.com/album/y"))
    album_id = sc.album_id_for(d)
    assert album_id

    # Control first: with a working store the page renders real history (the
    # sidecar write above audited itself) and no unavailable notice.
    ok = client.get(f"/album/{album_id}")
    assert ok.status_code == 200
    assert "sidecar.create" in ok.text
    assert "History unavailable" not in ok.text
    assert 'data-fold="history"' in ok.text

    from harmonist import activity_store

    async def boom(*a, **k):
        raise activity_store.StoreUnavailableError("nope")

    with mock.patch.object(client.app.state.scan_runner.jobs.store, "album_history", boom):
        r = client.get(f"/album/{album_id}")
    assert r.status_code == 200  # tracklist and actions don't need the store
    assert "History unavailable" in r.text
    assert 'data-fold="history"' not in r.text  # folding would hide the notice
    assert "Nothing recorded for this album yet" not in r.text
    assert "sidecar.create" not in r.text  # no half-history presented as whole


def test_album_page_history_offers_show_details_checked_by_default(client, cfg):
    """Checked by default, unlike the feed: a single album's history is often
    mostly audit rows, and an adopted album may have nothing else at all — so
    defaulting it off would show an empty history for exactly the albums this
    page exists to explain (#123)."""
    d = _make_album(cfg, "HistoryToggle")
    sc.write(d, sc.Sidecar(store_url="https://x.bandcamp.com/album/y"))
    album_id = sc.album_id_for(d)

    body = client.get(f"/album/{album_id}").text
    assert 'type="checkbox" class="cursor-pointer" checked' in body
    assert "Show details" in body
    # Audit rows are marked for the CSS toggle, and both counts are rendered so
    # the heading can follow it without JS.
    assert "album-history__audit" in body
    assert "album-history__count-full" in body
    assert "album-history__count-brief" in body


def test_unresolvable_link_is_503_not_404_when_the_store_is_broken(client, cfg, broken_store):
    """resolve_alias returning None means "never superseded", which sends
    _find_album to a 404. One DB hiccup must not tell the user an album that is
    sitting on disk does not exist."""
    r = client.get("/album/some-id-that-is-not-in-the-snapshot")
    assert r.status_code == 503
    assert "history store is unavailable" in r.text


def test_a_genuine_miss_is_still_404(client, cfg):
    """Control for the test above — a working store must still 404 an id that
    really isn't there, or the 503 would just be masking every miss."""
    r = client.get("/album/some-id-that-is-not-in-the-snapshot")
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# Accepting an incomplete album as finished (#196)
# ---------------------------------------------------------------------------


def _accept(client, album_id, accept=True):
    """POST the acceptance the way the checkbox does (#227): a ticked box sends
    `accept=true`, and an unticked one sends nothing at all — that absence is
    what takes the acceptance back."""
    return client.post(
        f"/library/{album_id}/tracks-unavailable", data={"accept": "true"} if accept else {}
    )


def _is_checked(page, marker):
    """Whether the one `<input type=checkbox …>` on `page` whose attributes
    mention `marker` is ticked — which is what says how the setting stands, where
    the label beside it reads the same either way.

    Attribute VALUES are blanked before looking for `checked`: this box carries an
    `hx-on::after-request` handler that mentions `this.checked`, and matching that
    would make every such assertion pass for free.
    """
    tags = [t for t in re.findall(r"<input\b[^>]*>", page) if marker in t]
    assert len(tags) == 1, f"expected one checkbox mentioning {marker!r}, found {len(tags)}"
    return bool(re.search(r"\bchecked\b", re.sub(r'"[^"]*"', '""', tags[0])))


def test_accepting_an_incomplete_album_takes_it_out_of_the_filter(client, cfg):
    """The Pink Floyd case: only the stereo mixes were ever ripped off the
    Blu-ray, so the missing tracks are not a defect anyone can act on."""
    d = _make_incomplete_album(cfg, "Blu", mbid="rel-blu", tagged_at=datetime.now(UTC))
    assert "Blu" in client.get("/library?filter=incomplete").text

    r = _accept(client, _id_for(cfg, d))

    assert r.status_code == 200
    assert sc.read(d).tracks_unavailable is True
    assert "Blu" not in client.get("/library?filter=incomplete").text


def test_accepting_an_incomplete_album_leaves_its_unassigned_files_listed(client, cfg):
    """Only completeness can be muted (#720). The album's unassigned file is a
    different finding, still badged on its tile, so Structural gaps keeps it."""
    from test.helpers import write_track_totals

    d = _make_unassigned_album(cfg, "Blu", mbid="rel-blu", tagged_at=datetime.now(UTC))
    write_track_totals(d, track_total=3)  # short of a third track, as well

    _accept(client, _id_for(cfg, d))

    assert sc.read(d).tracks_unavailable is True
    assert "Blu" not in client.get("/library?filter=incomplete").text
    assert "Blu" in client.get("/library?filter=unassigned").text
    assert "Blu" in client.get("/library?filter=structural-gaps").text


def test_an_accepted_album_stays_incomplete_and_still_says_so(client, cfg):
    """It is not a lie about the files — the album really is short. Only the
    "what should I fix" list stops carrying it."""
    from harmonist import scanner
    from harmonist.models import AlbumState

    d = _make_incomplete_album(cfg, "Blu", mbid="rel-blu", tagged_at=datetime.now(UTC))
    _accept(client, _id_for(cfg, d))

    album = next(a for a in scanner.scan(cfg.paths.music_dir) if a.path == d)
    assert album.state == AlbumState.INCOMPLETE
    assert "Blu" in client.get("/library").text, "still in the Library"


def test_accepting_is_reversible_from_the_ui(client, cfg):
    d = _make_incomplete_album(cfg, "Blu", mbid="rel-blu", tagged_at=datetime.now(UTC))
    aid = _id_for(cfg, d)
    _accept(client, aid)

    r = _accept(client, aid, accept=False)

    assert r.status_code == 200
    assert sc.read(d).tracks_unavailable is False
    assert "Blu" in client.get("/library?filter=incomplete").text


def test_accepting_is_idempotent(client, cfg):
    """Reconcile-style double submits must not stack audit rows."""
    d = _make_incomplete_album(cfg, "Blu", mbid="rel-blu", tagged_at=datetime.now(UTC))
    aid = _id_for(cfg, d)

    first = _accept(client, aid)
    second = _accept(client, aid)

    assert (first.status_code, second.status_code) == (200, 200)
    assert sc.read(d).tracks_unavailable is True
    audit_rows = activity_store.recent(50, source=Source.AUDIT)
    assert len([e for e in audit_rows if "tracks_unavailable=" in e.message]) == 1


def test_toggling_the_incomplete_warning_is_not_reported(client, cfg):
    """The checkbox shows where the setting stands, so neither the Activity feed
    nor the status bar repeats it (#911). The audit log still has the decision."""
    d = _make_incomplete_album(cfg, "Blu", mbid="rel-blu", tagged_at=datetime.now(UTC))
    aid = _id_for(cfg, d)
    activity_store.clear()

    responses = [_accept(client, aid), _accept(client, aid), _accept(client, aid, accept=False)]

    assert [r.status_code for r in responses] == [200, 200, 200]
    for r in responses:
        assert "harmonist-status" not in r.headers.get("HX-Trigger", "")
    assert activity_store.recent(50, source=Source.ACTIVITY) == []
    audit_rows = activity_store.recent(50, source=Source.AUDIT)
    assert [e.message.split()[-1] for e in audit_rows if "tracks_unavailable=" in e.message] == [
        "tracks_unavailable=True->False",
        "tracks_unavailable=False->True",
    ]


def test_a_complete_album_cannot_be_accepted_as_complete(client, cfg):
    """The claim is about missing tracks. There are none, so there is nothing to
    record — and allowing it would turn the field into a general "ignore this"."""
    d = _make_tagged_album(cfg, "Whole", mbid="rel-whole", tagged_at=datetime.now(UTC))

    r = _accept(client, _id_for(cfg, d))

    assert r.status_code == 400
    assert sc.read(d).tracks_unavailable is False


def test_accepting_touches_no_tags(client, cfg):
    """It records a decision, not a change to the album."""
    from harmonist import formats

    d = _make_incomplete_album(cfg, "Blu", mbid="rel-blu", tagged_at=datetime.now(UTC))
    path = next(p for p in d.iterdir() if formats.is_supported(p))
    before = formats.read_owned(path)

    _accept(client, _id_for(cfg, d))

    assert formats.read_owned(path) == before


def test_accepting_is_audited(client, cfg, tmp_path):
    """It reclassifies what the user is shown as needing attention, so it is a
    load-bearing sidecar change and has to be reconstructable."""
    from harmonist import activity_store

    d = _make_incomplete_album(cfg, "Blu", mbid="rel-blu", tagged_at=datetime.now(UTC))
    _accept(client, _id_for(cfg, d))

    rows = [e.message for e in activity_store.recent(50)]
    assert any("tracks_unavailable=False->True" in m for m in rows)


def test_the_album_page_offers_the_acceptance_only_when_incomplete(client, cfg):
    incomplete = _make_incomplete_album(cfg, "Blu", mbid="rel-blu", tagged_at=datetime.now(UTC))
    whole = _make_tagged_album(cfg, "Whole", mbid="rel-whole", tagged_at=datetime.now(UTC))

    page = client.get(f"/album/{_id_for(cfg, incomplete)}").text
    assert "Don't warn me about this" in page
    assert not _is_checked(page, "tracks-unavailable"), "not accepted yet"

    assert "warn me about this" not in client.get(f"/album/{_id_for(cfg, whole)}").text


def test_the_album_page_offers_the_way_back_once_accepted(client, cfg):
    """The escape hatch (review gate item 5) is now unticking the box, so what
    has to be on the page is a CHECKED checkbox — the label stays put either
    way, and by itself proves nothing."""
    d = _make_incomplete_album(cfg, "Blu", mbid="rel-blu", tagged_at=datetime.now(UTC))
    aid = _id_for(cfg, d)
    _accept(client, aid)

    page = client.get(f"/album/{aid}").text
    assert _is_checked(page, "tracks-unavailable"), "escape hatch, per review gate item 5"


# ---------------------------------------------------------------------------
# The completeness badge on the album's own page (#227)
# ---------------------------------------------------------------------------


def test_the_album_page_states_how_much_of_the_release_is_on_disk(client, cfg):
    """The tile carried this and the page didn't, so the one view that had room
    to explain the badge was the one that omitted it."""
    d = _make_incomplete_album(cfg, "Blu", mbid="rel-blu", tagged_at=datetime.now(UTC))

    page = client.get(f"/album/{_id_for(cfg, d)}").text

    assert "1 of 4 tracks on disk" in page


def test_a_complete_album_gets_no_completeness_badge(client, cfg):
    """Nothing to explain — and the tile says nothing about one either, so a
    blob here would be a second vocabulary for the same fact."""
    d = _make_tagged_album(cfg, "Whole", mbid="rel-whole", tagged_at=datetime.now(UTC))

    page = client.get(f"/album/{_id_for(cfg, d)}").text

    assert "tracks on disk" not in page
    assert "album-completeness" not in page


@pytest.mark.parametrize(
    "absent,disc_total,expected",
    [
        ({2}, 2, "Disc 2 of 2 is missing"),
        ({2}, None, "Disc 2 is missing"),  # the files don't agree on a disc count
        ({2, 3}, 3, "Discs 2 and 3 are missing"),  # no "of 3": a fraction of a fraction
        # Disc numbers whose SET iteration order isn't ascending — {9, 2} yields
        # 9 first — so this fails if the sort is dropped. {2, 3, 4} would not:
        # small ints hash to themselves, so that set already iterates in order
        # and would pass either way.
        ({9, 2, 5}, 10, "Discs 2, 5 and 9 are missing"),
    ],
)
def test_the_missing_disc_phrase(absent, disc_total, expected):
    """The badge's text for an album short by whole media (#245). Unit-tested
    because the plural forms are fiddly and each would otherwise need its own
    multi-disc fixture to reach through a page."""
    from harmonist.web.main import _missing_discs

    assert _missing_discs(frozenset(absent), disc_total) == expected


def test_an_album_missing_a_whole_disc_names_the_disc(client, cfg):
    """`expected_track_count` is None when a medium has no files at all — nothing
    on disk records how long it was — so the badge can't count. It says which
    disc is missing instead, which is the question "a disc of this release" left
    the reader to take to the tracklist (#245).

    Also the only spelling of the shortfall that avoids putting "disc" and "on
    disk" in one sentence, four words apart."""
    from test.helpers import write_track_totals

    d = _make_tagged_album(cfg, "Boxed", mbid="rel-boxed", tagged_at=datetime.now(UTC))
    write_track_totals(d, track_total=1, disc_num=1, disc_total=2)

    page = client.get(f"/album/{_id_for(cfg, d)}").text

    assert "Disc 2 of 2 is missing" in page
    assert "of 1 tracks on disk" not in page, "no denominator invented from the disc that IS here"


def test_accepting_demotes_the_badge_instead_of_removing_it(client, cfg):
    """The album really is short — that stays true once accepted. It stops being
    a warning and becomes a neutral statement on the album page."""
    d = _make_incomplete_album(cfg, "Blu", mbid="rel-blu", tagged_at=datetime.now(UTC))
    aid = _id_for(cfg, d)
    assert "album-warning__badge--muted" not in _badge(client.get(f"/album/{aid}").text)

    _accept(client, aid)

    badge = _badge(client.get(f"/album/{aid}").text)
    assert "1 of 4 tracks on disk" in badge, "still says what is missing"
    assert "album-warning__badge--muted" in badge, "no longer a defect to fix"


def test_muting_completeness_hides_the_library_badge_but_keeps_the_album_reminder(client, cfg):
    d = _make_incomplete_album(cfg, "Blu", mbid="rel-blu", tagged_at=datetime.now(UTC))
    aid = _id_for(cfg, d)
    assert "1 of 4" in client.get("/library").text

    _accept(client, aid)

    assert "1 of 4" not in client.get("/library").text
    assert "1 of 4 tracks on disk" in client.get(f"/album/{aid}").text
    _accept(client, aid, accept=False)
    assert "1 of 4" in client.get("/library").text


def test_unmatched_album_has_a_file_only_track_view(client, cfg):
    d = _make_album(cfg, "UnmatchedFormats")
    response = client.get(f"/album/{_id_for(cfg, d)}")
    assert response.status_code == 200
    page = response.text

    assert 'id="album-tracks"' in page
    assert "The same on every track" in page
    assert "ALAC · 44.1 kHz · 16 bit" in page


def _badge(page):
    """The completeness blob and everything up to the end of its badge text."""
    start = page.index("album-completeness")
    return page[start : page.index("</span>", start)]


def test_ticking_the_box_re_states_the_badge_in_the_same_response(client, cfg):
    """The control sits beside the statement it changes, so the response has to
    carry that statement back — otherwise the page keeps showing a warning about
    an album the user just accepted, until they reload it."""
    d = _make_incomplete_album(cfg, "Blu", mbid="rel-blu", tagged_at=datetime.now(UTC))
    aid = _id_for(cfg, d)

    body = _accept(client, aid).text

    assert 'hx-swap-oob="true"' in body
    assert f'id="album-completeness-{aid}"' in body
    assert "album-warning__badge--muted" in body, "swapped back demoted"


def test_taking_the_acceptance_back_re_states_the_badge_too(client, cfg):
    d = _make_incomplete_album(cfg, "Blu", mbid="rel-blu", tagged_at=datetime.now(UTC))
    aid = _id_for(cfg, d)
    _accept(client, aid)

    body = _accept(client, aid, accept=False).text

    assert 'hx-swap-oob="true"' in body
    assert "album-warning__badge--muted" not in body, "back to being something to fix"


def test_a_double_submit_still_re_states_the_badge(client, cfg):
    """The no-op path returns early to keep the audit log clean, and the badge
    has to come back with it — a checkbox that raced itself must end up showing
    what is on disk, not what the last click typed."""
    d = _make_incomplete_album(cfg, "Blu", mbid="rel-blu", tagged_at=datetime.now(UTC))
    aid = _id_for(cfg, d)
    _accept(client, aid)

    body = _accept(client, aid).text

    assert f'id="album-completeness-{aid}"' in body
    assert "album-warning__badge--muted" in body


# ---------------------------------------------------------------------------
# A release MusicBrainz has deleted (#194)
# ---------------------------------------------------------------------------


def _gone(mbid):
    from harmonist import mb_lookup

    raise mb_lookup.ReleaseGoneError(f"MusicBrainz no longer has release {mbid}")


def test_album_page_explains_a_deleted_release_instead_of_showing_a_404(client, cfg, monkeypatch):
    """Real case: Voices From the Lake — II names `7b598009-…`, which MB has
    deleted. The page used to render "Couldn't fetch from MusicBrainz: HTTP
    Error 404: Not Found", which reads as something to retry forever."""
    d = _make_tagged_album(cfg, "Gone", mbid="rel-gone", tagged_at=datetime.now(UTC))
    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", _gone)

    r = client.get(f"/library/{_id_for(cfg, d)}/compare")

    assert r.status_code == 200
    assert "It was deleted there" in r.text, "the page says what happened"
    assert "No comparison" in r.text, "and each panel says it wasn't able to compare"
    assert "404" not in r.text


def test_a_deleted_release_does_not_claim_a_re_tag_will_empty_your_tags(client, cfg, monkeypatch):
    """The trap #552's fix walks straight into if it keys on `comparable` alone.

    `album_fields` sets `comparable=bool(mb_attr)` — a property of the FIELD, not
    of the fetch — so with no release to compare against, EVERY field with a
    MusicBrainz counterpart is comparable and `ONLY_DISK`: exactly the shape that
    now draws a pending removal. Marking them would tell a user whose release has
    just vanished that a re-tag is about to delete all eighteen of their tags.

    False, and told on the page they are already alarmed on — `_release_gone.html`
    includes the same panel, so this is one include away rather than theoretical.
    The album's own values must still be SHOWN: they are the evidence for finding
    the replacement release, which is the whole point of #228's view.
    """
    d = _make_tagged_album(cfg, "Gone", mbid="rel-gone", tagged_at=datetime.now(UTC))
    # An album tag of its own, or the row this asserts on is empty for a reason
    # that has nothing to do with the deletion and the assertion proves nothing.
    audio = MP4(d / "01 Track.m4a")
    audio[ATOM_ALBUM] = ["Voices From the Lake"]
    audio.save()
    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", _gone)

    body = client.get(f"/library/{_id_for(cfg, d)}/compare").text

    assert "tag-fields__removed" not in body
    row = re.search(r"<dt>Album</dt>\s*<dd>(.*?)</dd>", body, re.DOTALL)
    assert row and "Voices From the Lake" in row.group(1), "the files' own tags still show"


def test_a_deleted_release_raises_a_banner_with_a_way_out(client, cfg, monkeypatch):
    """A sentence pointing at another control is not a remedy. The banner asks,
    with the button that acts, and it is swapped OUT OF BAND to the top of the
    page — the page could not know at render time (#210)."""
    d = _make_tagged_album(cfg, "Gone", mbid="rel-gone", tagged_at=datetime.now(UTC))
    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", _gone)
    aid = _id_for(cfg, d)

    r = client.get(f"/library/{aid}/compare")

    assert f'id="album-alert-{aid}" hx-swap-oob="true"' in r.text
    assert "This release is gone from MusicBrainz" in r.text
    assert f'hx-post="/library/{aid}/rematch"' in r.text, "the button acts"
    assert "hx-confirm" in r.text, "moving it out of the Library is not for a mis-click"


def test_a_deleted_release_disables_retag(client, cfg, monkeypatch):
    """Nothing behind Re-tag can succeed, so it must not be offered at all.

    A disabled copy used to be swapped in over the live button, which sat in the
    album panel and was therefore on the page whatever this response said. #366
    moved the button into the update section, which this response renders — and
    that section draws it only when MusicBrainz actually has the release. So the
    stronger claim holds now: no control, rather than a dead one.
    """
    d = _make_tagged_album(cfg, "Gone", mbid="rel-gone", tagged_at=datetime.now(UTC))
    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", _gone)
    aid = _id_for(cfg, d)

    r = client.get(f"/library/{aid}/compare")

    assert f'hx-post="/retag/{aid}"' not in r.text
    assert "retag-btn-" not in r.text, "no control at all, not a disabled one"
    # The section still renders, saying what could not be compared — the
    # sentence is the point, and only the action is withheld.
    assert "No comparison" in r.text


def _gone_album_with_tags(cfg, name="Gone", *, mbid="rel-gone"):
    """A deleted-release album whose files carry tags worth showing."""
    d = _make_tagged_album(cfg, name, mbid=mbid, tagged_at=datetime.now(UTC))
    audio = MP4(d / "01 Track.m4a")
    audio[ATOM_ALBUM] = ["Silent Season Sampler"]
    audio[ATOM_TITLE] = ["Drifting Under Ice"]
    audio.save()
    return d


def test_a_deleted_release_still_shows_the_files_own_tags(client, cfg, monkeypatch):
    """#228: the banner says the files "still carry its tags", and the page then
    declined to show them. Those tags are the evidence for finding the
    replacement release — dropping them sent the user to Picard."""
    d = _gone_album_with_tags(cfg)
    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", _gone)

    r = client.get(f"/library/{_id_for(cfg, d)}/compare")

    assert "Silent Season Sampler" in r.text, "the album's own tags, not an empty note"
    assert "No comparison — showing your own tags and" in r.text
    assert "read " not in r.text, "nothing was read from MusicBrainz — don't claim a timestamp"


def test_a_deleted_release_settles_the_tracks_placeholder(client, cfg, monkeypatch):
    """The original #228 symptom: Tracks sat on "Checking tracks against
    MusicBrainz…" forever, so the one panel still claiming to be working
    contradicted the three that had already answered."""
    d = _gone_album_with_tags(cfg)
    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", _gone)

    r = client.get(f"/library/{_id_for(cfg, d)}/compare")

    assert 'id="album-track-view" hx-swap-oob="true"' in r.text, "the fourth destination"
    assert "Drifting Under Ice" in r.text, "the file-derived tracklist"
    assert "Not in MusicBrainz" not in r.text, "MB was never asked — that's not a finding"


def test_a_failed_mb_fetch_settles_the_tracks_placeholder_too(client, cfg, monkeypatch):
    """Same stuck placeholder, different cause. It must NOT degrade to the
    disk-only view: a fetch that failed may succeed on a reload, and a view that
    quietly drops MusicBrainz would look authoritative."""

    def _boom(mbid):
        raise mb_lookup.MBError("upstream said no")

    d = _gone_album_with_tags(cfg)
    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", _boom)

    r = client.get(f"/library/{_id_for(cfg, d)}/compare")

    assert 'id="album-track-view" hx-swap-oob="true"' in r.text
    assert r.text.count("Couldn't fetch from MusicBrainz") == 2, "both halves settle"
    assert "reload" in r.text, "retryable, unlike a deleted release"
    assert "album-alert-" not in r.text, "no deleted-release banner for a transient failure"


def test_a_failed_mb_fetch_escapes_the_upstream_message(client, cfg, monkeypatch):
    """An MBError wraps musicbrainzngs text, which originates off-box and must
    not reach the DOM as markup."""

    def _boom(mbid):
        raise mb_lookup.MBError("<script>alert(1)</script>")

    d = _make_tagged_album(cfg, "Boom", mbid="rel-boom", tagged_at=datetime.now(UTC))
    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", _boom)

    r = client.get(f"/library/{_id_for(cfg, d)}/compare")

    assert "<script>" not in r.text
    assert "&lt;script&gt;" in r.text


def test_a_healthy_album_gets_no_banner_and_a_live_retag(client, cfg, monkeypatch):
    """The control: the OOB swaps must not fire for an album that is fine."""
    d = _make_tagged_album(cfg, "Fine", mbid="rel-fine", tagged_at=datetime.now(UTC))
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda m: _release_for_match(m, n_tracks=1)
    )
    aid = _id_for(cfg, d)

    r = client.get(f"/library/{aid}/compare")

    assert "album-alert-" not in r.text
    assert "gone from MusicBrainz" not in r.text
    assert 'hx-post="/retag/' in r.text, "still live in the update section (#366)"


def test_album_page_still_says_try_again_for_a_transient_failure(client, cfg, monkeypatch):
    """The control. An outage must not tell the user their release was deleted."""
    from harmonist import mb_lookup

    d = _make_tagged_album(cfg, "Flaky", mbid="rel-flaky", tagged_at=datetime.now(UTC))

    def unwell(mbid):
        raise mb_lookup.MBError("MB request failed: HTTP Error 503")

    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", unwell)

    r = client.get(f"/library/{_id_for(cfg, d)}/compare")

    assert "Couldn't fetch from MusicBrainz" in r.text
    assert "no longer has this release" not in r.text


def test_retag_reports_a_deleted_release_as_gone_not_as_a_failure(client, cfg, monkeypatch):
    d = _make_tagged_album(cfg, "Gone", mbid="rel-gone", tagged_at=datetime.now(UTC))
    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", _gone)

    r = client.post(f"/retag/{_id_for(cfg, d)}")
    finish_writes(client.app)

    assert r.status_code == 200
    assert "gone from MusicBrainz" in r.text
    assert "Re-tag failed" not in r.text
    assert "Wrong MusicBrainz match" in r.text
    # One press, one entry (#466). The route logs the deleted MBID as well as
    # flashing, and `_ActivityLogHandler` mirrors WARNING+ log records into the
    # feed — so the log line arrived beside the flash, unattributed and in
    # developer shorthand. The flash is the entry; the log line is for the log.
    feed = [e for e in activity.recent(20) if "rel-gone" in e.message or "gone" in e.message]
    assert len(feed) == 1, [e.message for e in feed]
    assert feed[0].album_id, "the one that stays is attributed to the album"


def test_retag_still_reports_a_real_failure_as_a_failure(client, cfg, monkeypatch):
    d = _make_tagged_album(cfg, "Boom", mbid="rel-boom", tagged_at=datetime.now(UTC))

    def boom(mbid):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", boom)

    r = client.post(f"/retag/{_id_for(cfg, d)}")
    finish_writes(client.app)

    assert "Re-tag failed" in r.text


def test_a_deleted_release_leaves_the_album_alone(client, cfg, monkeypatch):
    """No automatic demotion. MusicBrainz being briefly odd must not dump albums
    out of the Library, and the user's tags are not rewritten behind them —
    the remedy is offered, not applied."""
    d = _make_tagged_album(cfg, "Gone", mbid="rel-gone", tagged_at=datetime.now(UTC))
    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", _gone)
    before = sc.read(d)

    client.get(f"/library/{_id_for(cfg, d)}/compare")
    client.post(f"/retag/{_id_for(cfg, d)}")
    finish_writes(client.app)

    assert sc.read(d) == before


# ---------- Re-download from Bandcamp (#132) ----------


@pytest.fixture
def quiet_sync(client):
    """Make the sync a no-op that still moves the runner through its states, so a
    re-download can start one without reaching the network (or the missing
    cookies file). Returns the runner for assertions about whether it ran."""
    runner = client.app.state.sync_runner
    runner._runner_fn = mock.AsyncMock(return_value=None)
    return runner


def _ignores_with(cfg, *, user: Sequence[int] = (), auto: Sequence[int] = ()) -> Path:
    """An ignores.txt with ids in each of its two regions. bandcampsync appends
    a downloaded album's id BELOW the separator, which is the half the ordinary
    Restore refuses to touch — so a re-download has to reach into it."""
    cfg.paths.config_dir.mkdir(parents=True, exist_ok=True)
    lines = [f"{i}  # declined\n" for i in user]
    lines.append("# ==========================================================\n")
    lines += [f"{i}  # downloaded\n" for i in auto]
    cfg.ignores_file.write_text("".join(lines), encoding="utf-8")
    return cfg.ignores_file


def test_redownload_says_archiving_while_it_archives_not_tagging(client, cfg):
    """#259: Re-download pointed its spinner at the card's shared "Tagging…"
    overlay, so the moment the album is zipped and removed from disk was
    described as a re-tag. Each control's indicator must say what it does."""
    from bs4 import BeautifulSoup

    d = _make_tagged_album(
        cfg, "Upgrade Me", mbid="rel-rd-1", tagged_at=datetime.now(UTC), item_id=5150
    )
    aid = _id_for(cfg, d)
    page = BeautifulSoup(client.get(f"/album/{aid}").text, "html.parser")

    button = page.find("button", attrs={"hx-post": f"/library/{aid}/redownload"})
    assert button is not None
    indicator = button.get("hx-indicator")
    assert isinstance(indicator, str)
    overlay = page.select_one(indicator)
    assert overlay is not None, indicator
    assert " ".join(overlay.get_text().split()) == "Archiving…"
    # The re-tag controls arrive later, from /compare, and point at the card's
    # default overlay — which still says what they do.
    tagging = page.select_one(f"#tagging-{aid}")
    assert tagging is not None and " ".join(tagging.get_text().split()) == "Tagging…"


def test_redownload_archives_the_album_and_takes_it_off_disk(client, cfg, quiet_sync):
    d = _make_tagged_album(
        cfg, "Upgrade Me", mbid="rel-rd-1", tagged_at=datetime.now(UTC), item_id=5150
    )
    album_id = _id_for(cfg, d)

    r = client.post(f"/library/{album_id}/redownload")

    assert r.status_code == 200
    assert not d.exists()
    zips = list(cfg.paths.music_dir.glob("*.zip"))
    assert len(zips) == 1
    with zipfile.ZipFile(zips[0]) as zf:
        assert any(n.endswith("01 Track.m4a") for n in zf.namelist())
        assert any(n.endswith(".harmonist.json") for n in zf.namelist())


def test_redownload_unignores_the_purchase_in_bandcampsyncs_own_region(client, cfg, quiet_sync):
    """The one thing that actually makes the next sync re-fetch it. The id sits
    below the separator because bandcampsync put it there on the first download,
    and `_remove_user_ignore` deliberately won't go there."""
    d = _make_tagged_album(cfg, "Reget", mbid="rel-rd-2", tagged_at=datetime.now(UTC), item_id=777)
    ign = _ignores_with(cfg, user=[111], auto=[777, 888])

    client.post(f"/library/{_id_for(cfg, d)}/redownload")

    remaining = ign.read_text()
    assert "777" not in remaining
    assert "888" in remaining  # somebody else's download, left alone
    assert "111" in remaining  # a genuine "don't download", left alone


def test_redownload_names_the_album_when_the_purchase_stays_ignored(
    client, cfg, quiet_sync, monkeypatch
):
    """The warning that the sync may skip the replacement is about one album, so
    it carries that album in the feed's own column (#658) rather than as a
    prefix in its prose, where it was neither a link nor lined up with the rest."""
    d = _make_tagged_album(
        cfg, "StillIgnored", mbid="rel-rd-9", tagged_at=datetime.now(UTC), item_id=909
    )
    monkeypatch.setattr("harmonist.web.main._remove_ignore_anywhere", lambda *a: "failed")

    client.post(f"/library/{_id_for(cfg, d)}/redownload")

    [entry] = [e for e in activity.recent(20) if "out of your ignores" in e.message]
    archived = next(e for e in activity.recent(20) if e.message.startswith("Archived to"))
    assert archived.album_label and entry.album_label == archived.album_label
    assert entry.album_id == archived.album_id
    assert entry.message.startswith("Couldn't take Bandcamp purchase 909")


def test_redownload_approves_the_download_so_a_link_only_sync_still_fetches_it(
    client, cfg, quiet_sync
):
    """While any album is Needs Linking the sync runs link-only and downloads
    nothing — except items the user explicitly asked for, which is this."""
    from harmonist import pending_downloads

    d = _make_tagged_album(
        cfg, "Approved", mbid="rel-rd-3", tagged_at=datetime.now(UTC), item_id=4242
    )
    try:
        client.post(f"/library/{_id_for(cfg, d)}/redownload")
        assert pending_downloads.is_approved(4242)
    finally:
        pending_downloads.reset()


def test_redownload_clears_the_collection_checkpoint(client, cfg, quiet_sync):
    """An incremental sync starts at the checkpoint, so an old purchase would
    never be re-paged and the replacement would never arrive."""
    d = _make_tagged_album(
        cfg, "Old Purchase", mbid="rel-rd-4", tagged_at=datetime.now(UTC), item_id=99
    )
    state_file = cfg.paths.music_dir / ".bandcampsync-state.json"
    state_file.write_text('{"token": "2020-01-01"}')

    client.post(f"/library/{_id_for(cfg, d)}/redownload")

    assert not state_file.exists()


def test_redownload_releases_the_destination_before_starting_sync(
    client, cfg, monkeypatch, no_cover_fetch
):
    """A fast sync can reach the same folder before the archive response (#1212)."""
    from test.test_download_destination import _offline_bandcamp, _purchase

    purchase = _purchase(31337, "Fetch Me")
    download = _offline_bandcamp(monkeypatch, purchase)
    cfg.cookies_file.write_text("fake")
    _ignores_with(cfg, auto=[purchase.item_id])
    folder = _make_tagged_album(
        cfg,
        purchase.item_title,
        mbid="rel-rd-5",
        tagged_at=datetime.now(UTC),
        item_id=purchase.item_id,
    )
    monkeypatch.setattr(
        mb_lookup, "fetch_release", lambda m: _release_with_rg(m, "rg-rd", n_tracks=1)
    )

    # Observe admission synchronously. Checking in the worker would only catch
    # the race when it happened to outrun the archive's inventory publication.
    runner = client.app.state.sync_runner
    start = runner.start
    busy_at_start = []

    def observe_start():
        busy_at_start.append(runner.jobs.writes.writing([folder]))
        return start()

    monkeypatch.setattr(runner, "start", observe_start)
    response = client.post(f"/library/{_id_for(cfg, folder)}/redownload")
    assert response.status_code == 200
    asyncio.run(asyncio.wait_for(runner.jobs.wait_idle(), 10))
    assert busy_at_start == [False]
    assert runner.status()["last_error"] is None
    assert runner.status()["new_items"] == 1
    download.assert_called_once()
    assert sc.read(folder).mb_release_id == "rel-rd-5"


def test_redownload_refuses_while_a_sync_is_running_and_keeps_the_album(client, cfg):
    """bandcampsync snapshots ignores.txt at startup and rewrites it wholesale,
    so an edit made mid-sync is silently discarded — the album would be deleted
    and then skipped."""
    d = _make_tagged_album(cfg, "Busy", mbid="rel-rd-6", tagged_at=datetime.now(UTC), item_id=606)
    client.app.state.sync_runner._status.state = "running"

    r = client.post(f"/library/{_id_for(cfg, d)}/redownload")

    assert r.status_code == 409
    assert d.exists()
    assert not list(cfg.paths.music_dir.glob("*.zip"))


def test_redownload_refuses_an_album_with_no_single_purchase_id(client, cfg, quiet_sync):
    """`candidate_item_ids` means several purchases share this store URL and a
    tiebreak couldn't pin one. Fetching a guess is exactly what Harmonist
    doesn't do — so the album is not deleted either."""
    d = _make_tagged_album(cfg, "Ambiguous", mbid="rel-rd-7", tagged_at=datetime.now(UTC))
    sc.write(
        d,
        Sidecar(
            store_url="https://x.bandcamp.com/album/ambiguous",
            bandcamp=BandcampInfo(item_id=None, candidate_item_ids=[1, 2]),
            mb_release_id="rel-rd-7",
            tagged_at=datetime.now(UTC),
        ),
    )

    r = client.post(f"/library/{_id_for(cfg, d)}/redownload")

    assert r.status_code == 400
    assert d.exists()


def test_redownload_records_the_archive_against_the_albums_history(client, cfg, quiet_sync):
    """The album's id is its MBID, and the replacement gets tagged with the same
    one — so the archive, the delete and the eventual re-tag all land on one
    history, which is the point of auditing this at all."""
    from harmonist import activity_store

    d = _make_tagged_album(
        cfg, "Traceable", mbid="rel-rd-8", tagged_at=datetime.now(UTC), item_id=8080
    )

    client.post(f"/library/{_id_for(cfg, d)}/redownload")

    messages = [e.message for e in activity_store.album_history("rel-rd-8")]
    assert any(m.startswith("redownload.archive") for m in messages)
    assert any(m.startswith("redownload.delete") for m in messages)
    assert any("Archived to" in m for m in messages)
    # Recorded relative to the library root (#98), so the log names the album
    # rather than repeating a container path on every line. The pruned parent is
    # the one that can get this wrong — see test_archive.py, where a symlinked
    # root can actually tell the two apart.
    prune = next(m for m in messages if m.startswith("redownload.prune"))
    assert prune == "redownload.prune dir=Artist"


def test_redownload_of_an_adopted_album_does_not_cry_wolf_about_the_ignores(
    client, cfg, quiet_sync
):
    """An album adopted from an existing library was never downloaded by
    bandcampsync, so it has no line in ignores.txt and nothing was blocking the
    re-download. Reporting that as a problem would fire on the common case."""
    from harmonist import activity

    d = _make_tagged_album(
        cfg, "Adopted", mbid="rel-rd-12", tagged_at=datetime.now(UTC), item_id=1212
    )
    assert not cfg.ignores_file.exists()

    client.post(f"/library/{_id_for(cfg, d)}/redownload")

    assert not [e for e in activity.recent() if e.level == Level.WARNING]


def test_redownload_warns_when_the_ignore_could_not_be_removed(
    client, cfg, quiet_sync, no_cover_fetch, monkeypatch
):
    """The opposite case, and the one worth interrupting for: the id is still
    ignored, so bandcampsync skips the purchase and the replacement the user was
    promised never arrives."""
    from harmonist import activity

    d = _make_tagged_album(
        cfg, "Stuck", mbid="rel-rd-13", tagged_at=datetime.now(UTC), item_id=1313
    )
    _ignores_with(cfg, auto=[1313])
    monkeypatch.setattr(Path, "write_text", mock.Mock(side_effect=OSError("read-only filesystem")))

    client.post(f"/library/{_id_for(cfg, d)}/redownload")

    warnings = [e.message for e in activity.recent() if e.level == Level.WARNING]
    assert any("ignores" in m for m in warnings)


def test_an_awaited_redownload_is_shown_in_the_inbox_until_it_lands(client, cfg, quiet_sync):
    """Between the archive and the download the album has no directory, so it is
    in no state and no group — without this card it just vanishes moments after
    the user clicked something that deleted their files."""
    from harmonist import library_index, redownloads

    d = _make_tagged_album(
        cfg, "Interim", mbid="rel-rd-9", tagged_at=datetime.now(UTC), item_id=9090
    )
    try:
        client.post(f"/library/{_id_for(cfg, d)}/redownload")

        r = client.get("/tasks")
        assert "Re-downloading" in r.text
        assert "Interim" in r.text
        # The zip is the escape hatch out of this state, so the card has to name it.
        assert "(archived " in r.text

        # ...and it clears by derivation once the purchase is back on disk — no
        # completion callback anything could forget to fire.
        library_index.upsert(
            cfg.paths.music_dir / "Artist" / "Interim",
            Sidecar(mb_release_id="rel-rd-9", bandcamp=BandcampInfo(item_id=9090)),
        )
        assert "Interim" not in client.get("/tasks").text
    finally:
        redownloads.reset()
        library_index.clear()


def test_album_page_offers_redownload_only_for_a_linked_bandcamp_purchase(client, cfg):
    linked = _make_tagged_album(
        cfg, "Linked", mbid="rel-rd-10", tagged_at=datetime.now(UTC), item_id=1010
    )
    manual = _make_tagged_album(cfg, "Manual", mbid="rel-rd-11", tagged_at=datetime.now(UTC))

    assert "/redownload" in client.get(f"/album/{_id_for(cfg, linked)}").text
    # A CD rip has no purchase to re-download, so the control isn't offered —
    # the same string IS present on the album above, under different conditions.
    assert "/redownload" not in client.get(f"/album/{_id_for(cfg, manual)}").text


def test_redownloading_twice_archives_once(client, cfg, quiet_sync):
    """Transitions are idempotent. The album is off disk after the first
    call, so the second finds nothing to act on rather than writing a second
    archive of an album that no longer exists — which would be an empty zip and
    a second sync for a purchase already queued."""
    d = _make_tagged_album(
        cfg, "Twice", mbid="rel-rd-14", tagged_at=datetime.now(UTC), item_id=1414
    )
    album_id = _id_for(cfg, d)

    first = client.post(f"/library/{album_id}/redownload")
    second = client.post(f"/library/{album_id}/redownload")

    assert first.status_code == 200
    assert second.status_code == 404
    assert len(list(cfg.paths.music_dir.glob("*.zip"))) == 1


def _replay_the_download(
    cfg, name: str, *, item_id: int, mbid: str | None, tracks: int = 1
) -> Path:
    """What the sync does when the replacement lands: recreate the album dir and
    write a sidecar for the purchase (no MBID — a fresh download isn't tagged
    yet), then, if MusicBrainz resolved it, tag it. Both go through
    `sidecar.write`, which is what records the identity alias."""
    from harmonist.bandcamp_hook import write_sidecar_for_item

    d = _make_album(cfg, name)
    for i in range(2, tracks + 1):  # _make_album writes track 1
        shutil.copy(SINE_M4A, d / f"{i:02d} Track.m4a")
    slug = name.lower().replace(" ", "-")
    item = mock.Mock(
        item_id=item_id,
        band_name="Artist",
        item_title=name,
        _data={"band_id": 1, "item_url": f"https://x.bandcamp.com/album/{slug}"},
    )
    write_sidecar_for_item(item, d)
    activity.record("Downloaded", album_id=sc.album_id_for(d), album_label=name)
    if mbid:
        existing = sc.read(d)
        assert existing is not None
        sc.write(d, replace(existing, mb_release_id=mbid, tagged_at=datetime.now(UTC)))
        activity.record("Auto-tagged from MusicBrainz after sync", album_id=sc.album_id_for(d))
    return d


def test_history_survives_the_round_trip_when_the_replacement_tags_the_same_release(
    client, cfg, quiet_sync
):
    """The claim the audit trail rests on: the archive is recorded under the
    album's MBID, the fresh download starts life under a path-derived temp_uid,
    and tagging it back to the same release aliases the two — so the album's page
    shows what happened to it, not just what happened since."""
    d = _make_tagged_album(
        cfg, "Round Trip", mbid="rel-rt-1", tagged_at=datetime.now(UTC), item_id=7001
    )
    client.post(f"/library/{_id_for(cfg, d)}/redownload")
    shutil.rmtree(d, ignore_errors=True)

    _replay_the_download(cfg, "Round Trip", item_id=7001, mbid="rel-rt-1")

    messages = [e.message for e in activity_store.album_history("rel-rt-1")]
    assert any(m.startswith("redownload.archive") for m in messages)  # before
    assert "Downloaded" in messages  # during, under the temp_uid
    assert "Auto-tagged from MusicBrainz after sync" in messages  # after


def test_history_splits_when_the_replacement_tags_a_different_release(client, cfg, quiet_sync):
    """The limit of the above, stated rather than discovered. If the replacement
    ends up on a DIFFERENT release, its id is not the archived album's id and no
    alias joins them — the archive stays on the old id's history, reachable from
    the Activity feed but not from the new album's page.

    Carrying the release through the round trip is what makes this rare rather
    than routine: it is now only reachable when the carried release was lost (a
    restart) or refused (the files don't fit it), and in the second case the user
    is looking at the suggestion card when it happens. So this pins a residual
    case, not the common path — which is the test above."""
    d = _make_tagged_album(
        cfg, "Split", mbid="rel-split-old", tagged_at=datetime.now(UTC), item_id=7002
    )
    client.post(f"/library/{_id_for(cfg, d)}/redownload")
    shutil.rmtree(d, ignore_errors=True)

    _replay_the_download(cfg, "Split", item_id=7002, mbid="rel-split-new")

    new_side = [e.message for e in activity_store.album_history("rel-split-new")]
    assert "Downloaded" in new_side
    assert not any(m.startswith("redownload.archive") for m in new_side)
    # The record is not lost, just filed under the album it was made about.
    old_side = [e.message for e in activity_store.album_history("rel-split-old")]
    assert any(m.startswith("redownload.archive") for m in old_side)


def _redownloading(html: str) -> str | None:
    """What a page says about an awaited re-download, or None where it says
    nothing: the text of the card the Inbox draws for one."""
    from bs4 import BeautifulSoup

    card = BeautifulSoup(html, "html.parser").select_one("#redownload-section")
    return " ".join(card.get_text().split()) if card else None


def test_the_album_page_stays_through_its_redownload(client, cfg, quiet_sync):
    """#1003: Re-download is pressed on the album's page, and that is where the
    reader waits for it. With the album off disk the page says so, names the zip
    holding the old files, and still carries the album's history; once the
    replacement is in the library it is the album's page again."""
    d = _make_tagged_album(cfg, "Away", mbid="rel-rd-30", tagged_at=datetime.now(UTC), item_id=3030)
    album_id = _id_for(cfg, d)
    client.post(f"/library/{album_id}/redownload")

    r = client.get(f"/album/{album_id}")

    assert r.status_code == 200
    said = _redownloading(r.text)
    assert said is not None and "Away" in said and "(archived " in said
    assert "Archived to" in r.text  # the history, where the archive was recorded
    assert client.get(f"/album/{album_id}/revision").json() == {
        "revision": None,
        "album_id": album_id,
        "redownloading": True,
    }

    _replay_the_download(cfg, "Away", item_id=3030, mbid="rel-rd-30")

    assert "redownloading" not in client.get(f"/album/{album_id}/revision").json()
    r = client.get(f"/album/{album_id}")
    assert r.status_code == 200
    assert _redownloading(r.text) is None
    assert f"/library/{album_id}/redownload" in r.text  # the panel, and its actions


def test_the_album_page_follows_a_replacement_that_came_back_as_another_album(
    client, cfg, quiet_sync
):
    """A replacement that couldn't be tagged as the same release is in the Inbox
    under an id of its own, so the address the reader is waiting at would never
    answer. The page goes to wherever the purchase is now, keeping the way back
    to the Library it was opened from."""
    d = _make_tagged_album(
        cfg, "Moved", mbid="rel-rd-32", tagged_at=datetime.now(UTC), item_id=3232
    )
    album_id = _id_for(cfg, d)
    client.post(f"/library/{album_id}/redownload")
    now_id = _id_for(cfg, _replay_the_download(cfg, "Moved", item_id=3232, mbid=None))
    assert now_id != album_id

    assert client.get(f"/album/{album_id}/revision").json()["album_id"] == now_id
    r = client.get(f"/album/{album_id}?from_page=3", follow_redirects=False)

    assert r.status_code == 303
    assert r.headers["location"] == f"/album/{now_id}?from_page=3"


def test_a_replacement_musicbrainz_cannot_match_lands_in_the_inbox_not_the_library(
    client, cfg, quiet_sync
):
    """A re-download can end up UNTAGGED. The album was COMPLETE before; if the
    store URL no longer resolves, the replacement has a sidecar and a store_url
    but no release, which is NEEDS_MBID — in the inbox with the usual tools, not
    silently absent and not silently wrong."""
    from harmonist import scanner
    from harmonist.models import AlbumState

    d = _make_tagged_album(
        cfg, "Unmatched", mbid="rel-um-1", tagged_at=datetime.now(UTC), item_id=7003
    )
    client.post(f"/library/{_id_for(cfg, d)}/redownload")
    shutil.rmtree(d, ignore_errors=True)

    back = _replay_the_download(cfg, "Unmatched", item_id=7003, mbid=None)

    states = {a.path: a.state for a in scanner.scan(cfg.paths.music_dir)}
    assert states[back] == AlbumState.NEEDS_MBID


@pytest.fixture
def no_cover_fetch(monkeypatch):
    """Tagging embeds cover art, which would otherwise reach the real Cover Art
    Archive over the network for every release id these tests invent."""
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)


def _resolve_the_download(cfg, album_dir: Path) -> str:
    """Run the post-download hook the sync runs, against a just-landed album."""
    from harmonist.tagger import PicardCompatibleTagger
    from test.async_background import _resolve_by_store_url

    return _resolve_by_store_url(album_dir, cfg, PicardCompatibleTagger())


def test_the_replacement_is_tagged_as_the_release_it_was_archived_as(
    client, cfg, quiet_sync, no_cover_fetch, monkeypatch
):
    """Re-downloading says the FILES are wrong, not the match — so the release
    the user already accepted is carried through rather than re-resolved from the
    store URL, which is a question they didn't ask."""
    d = _make_tagged_album(
        cfg, "Carried", mbid="rel-carry", tagged_at=datetime.now(UTC), item_id=8001
    )
    added = datetime(2026, 9, 1, tzinfo=UTC)
    existing = sc.read(d)
    assert existing is not None
    sc.write(d, replace(existing, added_at=added))
    client.post(f"/library/{_id_for(cfg, d)}/redownload")
    shutil.rmtree(d, ignore_errors=True)

    monkeypatch.setattr(
        mb_lookup, "fetch_release", lambda m: _release_with_rg(m, "rg-carry", n_tracks=1)
    )
    # The store URL now resolves somewhere ELSE — a re-match would take it, and
    # carrying the release is exactly what stops that.
    monkeypatch.setattr(mb_lookup, "lookup_by_bandcamp_url", lambda _u: ["rel-something-else"])
    back = _replay_the_download(cfg, "Carried", item_id=8001, mbid=None)

    assert _resolve_the_download(cfg, back) == "tagged"
    assert sc.read(back).mb_release_id == "rel-carry"
    assert sc.read(back).added_at == added


def test_carrying_the_release_keeps_the_album_out_of_the_inbox(
    client, cfg, quiet_sync, no_cover_fetch, monkeypatch
):
    """The point of it, in the terms the user sees: an album that was in the
    Library before the re-download is in the Library after it."""
    from harmonist import scanner
    from harmonist.models import AlbumState

    d = _make_tagged_album(
        cfg, "Stays Done", mbid="rel-stays", tagged_at=datetime.now(UTC), item_id=8002
    )
    client.post(f"/library/{_id_for(cfg, d)}/redownload")
    shutil.rmtree(d, ignore_errors=True)

    monkeypatch.setattr(
        mb_lookup, "fetch_release", lambda m: _release_with_rg(m, "rg-stays", n_tracks=1)
    )
    back = _replay_the_download(cfg, "Stays Done", item_id=8002, mbid=None)
    _resolve_the_download(cfg, back)

    states = {a.path: a.state for a in scanner.scan(cfg.paths.music_dir)}
    assert states[back] == AlbumState.COMPLETE


def test_a_replacement_that_does_not_fit_the_release_falls_back_to_a_suggestion(
    client, cfg, quiet_sync, no_cover_fetch, monkeypatch
):
    """The tagger's count guard is not skipped, and must not be: whether a
    tagging is representable is not something the user's assertion can settle.
    MusicBrainz may not have caught up with a release the artist has grown, so
    the new files can outnumber its tracklist — which is an error in both tagger
    modes. The user meets the ordinary side-by-side instead."""
    d = _make_tagged_album(
        cfg, "Outgrown", mbid="rel-outgrown", tagged_at=datetime.now(UTC), item_id=8003
    )
    client.post(f"/library/{_id_for(cfg, d)}/redownload")
    shutil.rmtree(d, ignore_errors=True)

    # MB still lists one track; the replacement arrives with three.
    monkeypatch.setattr(
        mb_lookup, "fetch_release", lambda m: _release_with_rg(m, "rg-out", n_tracks=1)
    )
    monkeypatch.setattr(mb_lookup, "lookup_by_bandcamp_url", lambda _u: ["rel-outgrown"])
    back = _replay_the_download(cfg, "Outgrown", item_id=8003, mbid=None, tracks=3)

    assert _resolve_the_download(cfg, back) != "tagged"
    after = sc.read(back)
    assert after.mb_release_id is None  # not tagged behind the user's back
    assert after.mb_match_candidate is not None  # ...but the suggestion is there


def test_a_release_deleted_from_musicbrainz_falls_back_rather_than_failing(
    client, cfg, quiet_sync, no_cover_fetch, monkeypatch
):
    """The carried release can go away between the archive and the download —
    #194's case. Falling through to the store-URL path is how the album still
    gets a chance at a release that exists."""
    d = _make_tagged_album(
        cfg, "Vanished", mbid="rel-vanished", tagged_at=datetime.now(UTC), item_id=8004
    )
    client.post(f"/library/{_id_for(cfg, d)}/redownload")
    shutil.rmtree(d, ignore_errors=True)

    monkeypatch.setattr(mb_lookup, "fetch_release", _gone)
    monkeypatch.setattr(mb_lookup, "lookup_by_bandcamp_url", lambda _u: [])
    back = _replay_the_download(cfg, "Vanished", item_id=8004, mbid=None)

    assert _resolve_the_download(cfg, back) == "no_match"
    assert sc.read(back).mb_release_id is None


def test_the_carried_release_survives_an_inbox_poll_between_download_and_tagging(
    client, cfg, quiet_sync, no_cover_fetch, monkeypatch
):
    """The inbox polls every couple of seconds during a sync, and the download
    writes the sidecar — putting the item_id into library_index — BEFORE the
    tagging runs. A poll landing in that gap must not take the carried release
    away with the card."""
    from harmonist import redownloads

    d = _make_tagged_album(
        cfg, "Polled", mbid="rel-polled", tagged_at=datetime.now(UTC), item_id=8005
    )
    client.post(f"/library/{_id_for(cfg, d)}/redownload")
    shutil.rmtree(d, ignore_errors=True)

    monkeypatch.setattr(
        mb_lookup, "fetch_release", lambda m: _release_with_rg(m, "rg-polled", n_tracks=1)
    )
    monkeypatch.setattr(mb_lookup, "lookup_by_bandcamp_url", lambda _u: ["rel-elsewhere"])
    back = _replay_the_download(cfg, "Polled", item_id=8005, mbid=None)

    client.get("/tasks")  # the poll: the album is back, so the card goes
    assert redownloads.count() == 0
    _resolve_the_download(cfg, back)

    assert sc.read(back).mb_release_id == "rel-polled"


def test_a_replacement_that_arrives_short_is_not_quietly_tagged_incomplete(
    client, cfg, quiet_sync, no_cover_fetch, monkeypatch
):
    """The other side of the count guard. A download that arrives SHORT could be
    forced through in the tagger's incomplete mode, and that would be the wrong
    favour: the album was complete before, so a short replacement is a bad
    download, not a newly-incomplete album. Carrying the release must not turn
    into carrying an excuse for it."""
    d = _make_tagged_album(
        cfg, "Short", mbid="rel-short", tagged_at=datetime.now(UTC), item_id=8006
    )
    client.post(f"/library/{_id_for(cfg, d)}/redownload")
    shutil.rmtree(d, ignore_errors=True)

    # MB says three tracks; only one file comes back.
    monkeypatch.setattr(
        mb_lookup, "fetch_release", lambda m: _release_with_rg(m, "rg-short", n_tracks=3)
    )
    monkeypatch.setattr(mb_lookup, "lookup_by_bandcamp_url", lambda _u: ["rel-short"])
    back = _replay_the_download(cfg, "Short", item_id=8006, mbid=None, tracks=1)

    assert _resolve_the_download(cfg, back) != "tagged"
    assert sc.read(back).mb_release_id is None


def test_the_carried_release_is_let_go_of_once_it_has_been_used(
    client, cfg, quiet_sync, no_cover_fetch, monkeypatch
):
    """`prune` deliberately leaves the carried release alone, so consuming it at
    the tagging is the ONLY thing that clears it on the happy path. Without that
    every successful re-download would leak one until restart."""
    from harmonist import redownloads

    d = _make_tagged_album(
        cfg, "Let Go", mbid="rel-letgo", tagged_at=datetime.now(UTC), item_id=8007
    )
    client.post(f"/library/{_id_for(cfg, d)}/redownload")
    shutil.rmtree(d, ignore_errors=True)

    monkeypatch.setattr(
        mb_lookup, "fetch_release", lambda m: _release_with_rg(m, "rg-letgo", n_tracks=1)
    )
    back = _replay_the_download(cfg, "Let Go", item_id=8007, mbid=None)
    assert redownloads.take_match(8007) is not None  # still held before the tagging
    redownloads.add(
        redownloads.PendingRedownload(
            item_id=8007,
            album_id="rel-letgo",
            artist="Artist",
            title="Let Go",
            url="",
            archive_name="x.zip",
            requested_at=datetime.now(UTC),
        ),
        match=redownloads.CarriedMatch(mb_release_id="rel-letgo"),
    )

    _resolve_the_download(cfg, back)

    assert redownloads.take_match(8007) is None


def test_an_incomplete_album_that_comes_back_just_as_short_keeps_its_tags(
    client, cfg, quiet_sync, no_cover_fetch, monkeypatch
):
    """The issue's own case: an album short of its release because the artist
    added tracks after the purchase, re-downloaded to go and get them. Bandcamp
    may not have them either — and then the replacement arrives just as short.

    Being short is the state it was ALREADY in, and the user accepted this
    release knowing that, so it stays tagged and INCOMPLETE. Refusing here would
    charge them their tags for a shortfall that predates the button, which is
    what the demo library did before the incompleteness was carried too."""
    from harmonist import scanner
    from harmonist.models import AlbumState
    from test.helpers import write_track_totals

    d = _make_incomplete_album(
        cfg, "Still Short", mbid="rel-short-still", tagged_at=datetime.now(UTC), expected=4
    )
    tagged = sc.read(d)
    assert tagged is not None
    sc.write(
        d,
        replace(
            tagged,
            bandcamp=BandcampInfo(item_id=8008),
            store_url="https://x.bandcamp.com/album/still-short",
        ),
    )
    assert _state_of(cfg, d) == AlbumState.INCOMPLETE

    client.post(f"/library/{_id_for(cfg, d)}/redownload")
    shutil.rmtree(d, ignore_errors=True)

    monkeypatch.setattr(
        mb_lookup, "fetch_release", lambda m: _release_with_rg(m, "rg-still", n_tracks=4)
    )
    back = _replay_the_download(cfg, "Still Short", item_id=8008, mbid=None, tracks=1)

    assert _resolve_the_download(cfg, back) == "tagged"
    assert sc.read(back).mb_release_id == "rel-short-still"
    write_track_totals(back, track_total=4)
    states = {a.path: a.state for a in scanner.scan(cfg.paths.music_dir)}
    assert states[back] == AlbumState.INCOMPLETE  # short, and honest about it


def test_the_album_page_offers_the_title_a_transform_would_write(client, cfg, monkeypatch):
    """#547, the whole bug, at the rung that can see it.

    With `album_disambiguation` on and the plain title on disk, a re-tag writes
    `Obreel (expanded edition)` — a change the user turned the setting on to
    get. The page offered nothing: `compare.advisory` is built from the panel
    rows, `_album_update.html` gates the finding block on it, and #283's
    tolerance made the Album row read as a match. So the plan held the change,
    the Library rightly ignored it, and no control on the page could apply it.

    Three assertions because three things have to be simultaneously true:

    1. the row reports the difference,
    2. **Apply updates** is on the page,
    3. the change counts as an update of the `SETTINGS` level (#685) — the
       library converges on the setting, and the level is what keeps it from
       reading as a retitle.
    """
    from harmonist import gardener
    from harmonist import tagger as tagger_mod
    from harmonist.formats import owned

    d = _make_tagged_album(cfg, "Obreel", mbid="rel-cmp", tagged_at=datetime.now(UTC))
    release = {**_release_with_metadata("rel-cmp"), "disambiguation": "expanded edition"}
    _set_owned_tag(d, "----:com.apple.iTunes:MusicBrainz Release Track Id", "t1")
    tagger_mod.tag_album(d, release)  # the plain title, as an install without it would
    monkeypatch.setattr("harmonist.web.main.mb_lookup.fetch_release", lambda mbid: release)
    client.app.state.cfg.tagging.transforms = [TagTransform.ALBUM_DISAMBIGUATION]

    body = client.get(f"/library/{_id_for(cfg, d)}/compare").text

    cell = re.search(r"<dt>Album</dt>\s*<dd>(.*?)</dd>", body, re.DOTALL)
    assert cell, "no Album row"
    # The stacked pair, not the scalar arrow: `_value_pair.html` picks the layout
    # by `kind`, and an album title is long text. Both spellings present is what
    # says the row is a difference — a matching row renders one value.
    assert "tag-pair" in cell.group(1), "the title change drawn as agreement"
    # Not the whole title as one literal: `_field_value` wraps the changed run
    # in an `<em>`, so the MusicBrainz side renders as
    # `Obreel<em class="diff-run"> (expanded edition)</em>`. The suffix plus the
    # MusicBrainz marker is the assertion that survives that.
    assert "tag-fields__mb" in cell.group(1)
    assert "(expanded edition)" in cell.group(1)
    # `album-tag-apply` rather than the button's words: "Apply updates" is also
    # the artwork note's label, and matching it would pass on a page carrying
    # only that one. This class is unique to `_album_update.html`.
    assert "album-tag-apply" in body, "no Apply updates control"
    assert (
        gardener.verdict_for(
            tagger_mod.plan_album(
                d, release, artwork=False, tagging=client.app.state.cfg.tagging.choices()
            )
        )
        == owned.Significance.SETTINGS
    )


def test_the_album_panel_shows_the_title_the_transform_would_write(client, cfg, monkeypatch):
    """The other end of the same wire (#544). The MusicBrainz column is what a
    tagging WOULD write, so it has to follow the setting — a page showing the
    plain title beside a Re-tag button that writes the disambiguated one is
    lying about the button.

    Driven through the ROUTE rather than through `_album_comparison`, because
    the thing at risk is `_transforms(request)` being wired to it at all: the
    helper takes a defaulted argument, so a caller that never passed one would
    leave this inert with every unit test still green — the same failure the
    test above exists for.
    """
    d = _make_tagged_album(cfg, "Obreel", mbid="rel-cmp", tagged_at=datetime.now(UTC))
    monkeypatch.setattr(
        "harmonist.web.main.mb_lookup.fetch_release",
        lambda mbid: {**_release_with_metadata(mbid), "disambiguation": "expanded edition"},
    )
    client.app.state.cfg.tagging.transforms = [TagTransform.ALBUM_DISAMBIGUATION]

    body = client.get(f"/library/{_id_for(cfg, d)}/compare").text

    cell = re.search(r"<dt>Album</dt>\s*<dd>(.*?)</dd>", body, re.DOTALL)
    assert cell, "no Album row"
    assert "Obreel (expanded edition)" in cell.group(1)


def test_the_album_panel_shows_musicbrainzs_title_without_the_transform(client, cfg, monkeypatch):
    """The half that makes the test above mean something: the same release, the
    same page, the setting off — and the plain title, which is the default every
    install ships with."""
    d = _make_tagged_album(cfg, "Obreel", mbid="rel-cmp", tagged_at=datetime.now(UTC))
    monkeypatch.setattr(
        "harmonist.web.main.mb_lookup.fetch_release",
        lambda mbid: {**_release_with_metadata(mbid), "disambiguation": "expanded edition"},
    )

    body = client.get(f"/library/{_id_for(cfg, d)}/compare").text

    cell = re.search(r"<dt>Album</dt>\s*<dd>(.*?)</dd>", body, re.DOTALL)
    assert cell and "(expanded edition)" not in cell.group(1)


def test_a_stray_compilation_tag_reads_as_a_pending_no(client, cfg, monkeypatch):
    """#383. XLD wrote `cpil` on a bonus disc; MusicBrainz credits the release
    to one artist, so the tag should go. The row used to draw the bare word
    "True" in the styling of a match, while the headline counted it among the
    differences — and said nothing about what removing a tag records."""
    d = _make_tagged_album(cfg, "Obreel", mbid="rel-cmp", tagged_at=datetime.now(UTC))
    audio = MP4(d / "01 Track.m4a")
    audio["cpil"] = True
    audio.save()
    monkeypatch.setattr(
        "harmonist.web.main.mb_lookup.fetch_release", lambda mbid: _release_with_metadata(mbid)
    )

    body = client.get(f"/library/{_id_for(cfg, d)}/compare").text

    cell = re.search(r"<dt>Compilation</dt>\s*<dd>(.*?)</dd>", body, re.DOTALL)
    assert cell, "no Compilation row"
    assert "tag-fields__arrow" in cell.group(1), "a pending removal drawn as agreement"
    assert ">Yes<" in cell.group(1) and ">No<" in cell.group(1)
    assert "“No” means removing the tag" in cell.group(1)
    assert ">True<" not in cell.group(1)


def test_an_album_that_is_no_compilation_says_so_without_explaining_itself(
    client, cfg, monkeypatch
):
    """The note earns its line only where a removal is pending. Every album in
    the library carries this row, and one that already agrees with MusicBrainz
    has nothing to explain — the hint would be permanent furniture."""
    d = _make_tagged_album(cfg, "Obreel", mbid="rel-cmp", tagged_at=datetime.now(UTC))
    monkeypatch.setattr(
        "harmonist.web.main.mb_lookup.fetch_release", lambda mbid: _release_with_metadata(mbid)
    )

    body = client.get(f"/library/{_id_for(cfg, d)}/compare").text

    cell = re.search(r"<dt>Compilation</dt>\s*<dd>(.*?)</dd>", body, re.DOTALL)
    assert cell and ">No<" in cell.group(1)
    assert "means removing the tag" not in cell.group(1)


def _barcode_popover(client, cfg, monkeypatch, name: str, barcodes: tuple[str, ...]) -> str:
    """An album of `len(barcodes)` tracks, one barcode each, rendered to its panel.

    Barcode is the field to disagree on because the release these tests fetch
    has none, so no MusicBrainz value sits beside the popover under test. (It was
    Genre until #224 took that row out of the panel.)
    """
    d = _make_tagged_album(cfg, name, mbid="rel-cmp", tagged_at=datetime.now(UTC))
    for i in range(2, len(barcodes) + 1):
        shutil.copy(d / "01 Track.m4a", d / f"0{i} Track.m4a")
    for track, barcode in zip(sorted(d.glob("*.m4a")), barcodes, strict=True):
        audio = MP4(track)
        audio[ATOM_BARCODE] = [barcode.encode()]
        audio.save()
    monkeypatch.setattr(
        "harmonist.web.main.mb_lookup.fetch_release", lambda mbid: _release_with_metadata(mbid)
    )
    return client.get(f"/library/{_id_for(cfg, d)}/compare").text


def test_the_outlier_popover_agrees_with_its_own_count(client, cfg, monkeypatch):
    """#384. The sentences under it already inflect — "The other has" against
    "The others have" — and `Consensus.odd_summary` states the rule outright in
    Python. These two verbs were written plural and left there, so a field one
    track carries read "1 carry"."""
    # Three barcodes, no majority: the tie goes to track 1, so the value the
    # album shows is carried by exactly one file.
    body = _barcode_popover(client, cfg, monkeypatch, "Odd", ("111", "222", "333"))

    assert "1 of your 3 tracks agrees" in body
    assert "1 carries “111”" in body


def test_the_outlier_popover_still_reads_as_a_plural_when_it_is_one(client, cfg, monkeypatch):
    """The other half of the same rule, and what stops the fix being a swap of
    one hard-coded verb for the other."""
    body = _barcode_popover(client, cfg, monkeypatch, "Even", ("111", "111", "333"))

    assert "2 of your 3 tracks agree" in body
    assert "2 carry “111”" in body


# ---------- Artwork section (#155) ----------


def _album_with_art(
    cfg,
    name: str,
    *,
    covers: list[bytes | None],
    folder: bytes | None = None,
    source: Path = SINE_M4A,
    folder_name: str = "cover.jpg",
):
    """An album whose tracks carry the given images (None = no embedded art).
    ALAC unless `source` is another `.m4a`, such as `sine-aac.m4a`.

    `folder` is written as `folder_name`, `cover.jpg` whatever it is. So a PNG
    that replaces it is written as `cover.png`, renamed to match (#905), and a
    PNG left as it is is offered that rename (#907): a test about anything
    else names a PNG `cover.png`."""
    from harmonist import formats

    d = cfg.paths.music_dir / "Artist" / name
    d.mkdir(parents=True)
    for i, cover in enumerate(covers, start=1):
        f = d / f"{i:02d} Track.m4a"
        shutil.copy(source, f)
        # Numbered, because the Artwork section names the tracks carrying each
        # image by position — an unnumbered file can only be counted (#400).
        audio = MP4(f)
        audio[ATOM_TRACK_NUM] = [(i, len(covers))]
        audio.save()
        if cover is not None:
            formats.write_cover(f, cover)
    if folder is not None:
        (d / folder_name).write_bytes(folder)
    return d


def _png(seed: int) -> bytes:
    """A distinct, real PNG. Imported from the artwork tests so both suites
    describe the same bytes the same way."""
    from test.test_artwork import png_bytes

    return png_bytes(64, 64) + bytes([seed])


def test_artwork_section_renders_without_a_musicbrainz_release(client, cfg):
    """The one section that answers on an unidentified album — which is the
    state an adopted library arrives in, and where artwork is most often a mess."""
    art = _png(1)
    d = _album_with_art(cfg, "Adopted", covers=[art, art])
    album_id = _id_for(cfg, d)

    r = client.get(f"/album/{album_id}/artwork")

    assert r.status_code == 200
    assert "All 2 tracks" in r.text


def _linked_album_with_art(cfg, name: str, *, mbid: str, covers: list[bytes | None]):
    """`_album_with_art` with a MusicBrainz release behind it, so the page renders
    the tracklist and the Artwork section together (#404)."""
    from harmonist.models import Sidecar

    d = _album_with_art(cfg, name, covers=covers)
    for i, f in enumerate(sorted(d.glob("*.m4a")), start=1):
        audio = MP4(f)
        audio[ATOM_MB_ALBUM_ID] = [mbid.encode()]
        audio["----:com.apple.iTunes:MusicBrainz Release Track Id"] = [f"rt-{i}".encode()]
        audio[ATOM_TITLE] = [f"Song {i}"]
        audio.save()
    sc.write(d, Sidecar(mb_release_id=mbid, tagged_at=datetime.now(UTC)))
    return d


def _release_of(mbid: str, tracks: int):
    def fake_release(asked):
        return {
            "id": asked,
            "title": "Marked",
            "medium-list": [
                {
                    "position": "1",
                    "track-list": [
                        {"id": f"rt-{i}", "title": f"Song {i}", "length": "1000"}
                        for i in range(1, tracks + 1)
                    ],
                }
            ],
        }

    return fake_release


def test_an_odd_tracks_artwork_mark_links_to_the_row_that_shows_it(client, cfg, monkeypatch):
    """#404: the tracklist says WHICH track, the Artwork section shows the image.

    The link is what joins them, and the failure it can have is pointing at an id
    nothing renders — so the target is looked up in the response rather than
    matched against its own spelling. Both halves come from one render (#485),
    which is what lets this be a plain fragment link.
    """
    prevailing, odd = _png(1), _png(2)
    d = _linked_album_with_art(
        cfg, "Marked", mbid="rel-marked", covers=[prevailing, prevailing, odd, None]
    )
    monkeypatch.setattr("harmonist.web.main.mb_lookup.fetch_release", _release_of("rel-marked", 4))

    body = client.get(f"/library/{_id_for(cfg, d)}/compare").text

    # Two marks: the track with its own image, and the track with none. The two
    # that carry the album's own artwork are not marked — a mark on every row
    # would say nothing about which track to look at.
    targets = re.findall(r'class="track-diff__art" href="#([^"]+)"', body)
    assert len(targets) == 2, targets
    for anchor in targets:
        assert f'id="{anchor}"' in body, f"nothing on the page answers to {anchor}"
    # In the number cell, the slot the video and missing marks use (#226, #326).
    assert re.search(r'class="track-diff__num">\s*<a class="track-diff__art"', body)


def test_a_musicbrainz_reread_keeps_the_artwork_marks(client, cfg, monkeypatch):
    """The marks ride on the tracklist's rows rather than on the artwork view,
    and this is why (#404): a re-read re-renders the table and deliberately does
    NOT re-send the Artwork section (#485, #477). Marks taken from the view would
    disappear off the table while the section they point at stayed on the page.
    """
    prevailing, odd = _png(1), _png(2)
    d = _linked_album_with_art(
        cfg, "Reread", mbid="rel-reread", covers=[prevailing, prevailing, odd]
    )
    monkeypatch.setattr("harmonist.web.main.mb_lookup.fetch_release", _release_of("rel-reread", 3))
    album_id = _id_for(cfg, d)

    body = client.get(f"/library/{album_id}/compare?reread=1").text

    assert 'class="track-diff__art"' in body
    # …and the section really is absent from this response, or the test above
    # would be proving this one as well.
    assert '<div class="art-row"' not in body


def test_artwork_section_names_the_tracks_missing_art(client, cfg):
    """The remedy is per file, so the gap row names files rather than counting."""
    art = _png(1)
    d = _album_with_art(cfg, "Gappy", covers=[art, None, art], folder=_png(2))
    album_id = _id_for(cfg, d)

    r = client.get(f"/album/{album_id}/artwork")

    # The tracks that have art, the file that doesn't, and the cover as its own
    # row — the folder cover is a file the album HAS, not only an incoming
    # value (#400).
    assert "Tracks 1, 3" in r.text
    assert "02 Track.m4a" in r.text
    assert "cover.jpg" in r.text
    # The gap is filled from the album's own image, and the tracks that already
    # have it are left alone — filling one hole no longer costs the others
    # their artwork (#397). The folder cover here is the same size, so it wins
    # nothing.
    #
    # Whitespace-normalised: the markup wraps, and asserting the raw string
    # would pin the indentation.
    rendered = " ".join(r.text.split())
    # The incoming half names its source and dates itself, so "replaced" cannot
    # be read as something that already happened (#413).
    assert "After Apply" in rendered
    assert "the album&#39;s own artwork" in rendered


def test_artwork_section_names_no_files_when_no_track_has_art(client, cfg):
    """A row labelled "All 3 tracks" already says which files (#882)."""
    d = _album_with_art(cfg, "Bare", covers=[None, None, None])
    r = client.get(f"/album/{_id_for(cfg, d)}/artwork")
    assert "All 3 tracks" in r.text
    assert "Track.m4a" not in r.text


def test_artwork_section_shows_the_folder_cover_it_would_create(client, cfg):
    """#457: a cover file gets written into an album that hasn't got one, and
    the section said nothing — a 3 MB image appearing in a music folder read as
    Harmonist acting unasked.

    It is a ROW now (#467): an empty frame for the file that is not there, and
    beside it the image that will be. And the section's own button creates it
    (#469), so the button is offered — it used to be withheld because it could
    not make the file its row would have promised.

    Creating one is opted into since #516; this is about what the section SAYS
    when it is going to happen, so the setting is turned up rather than the
    assertions being turned down."""
    client.app.state.cfg.tagging.folder_cover = artwork.FolderCoverPolicy.IF_MISSING
    art = _png(1)
    d = _album_with_art(cfg, "NoFolderCover", covers=[art, art])  # no `folder=`

    rendered = " ".join(client.get(f"/album/{_id_for(cfg, d)}/artwork").text.split())

    # Named for the image it will hold: the tracks' own art is a PNG.
    assert "not in the folder" in rendered
    assert "the album&#39;s own artwork" in rendered
    assert "Apply artwork" in rendered
    # The Addition/Replacement chip is the FINDING's, and since #491 the finding
    # is drawn by /compare — see
    # `test_an_artwork_only_album_gets_one_apply_updates_action`.


def test_artwork_section_does_not_announce_a_cover_the_album_already_has(client, cfg):
    """The control for the test above, and the reason it can fail: the same
    album WITH a folder cover must say nothing, or the sentence is unconditional
    text rather than a finding."""
    art = _png(1)
    d = _album_with_art(cfg, "HasFolderCover", covers=[art, art], folder=art)

    rendered = " ".join(client.get(f"/album/{_id_for(cfg, d)}/artwork").text.split())

    assert "not in the folder" not in rendered


def test_artwork_section_marks_an_image_over_the_size_limit(client, cfg):
    """#889: beside the size of an image over 20,000,000 bytes, and only that
    image. The tracks' row beside it is the control: the mark can only be told
    apart by where it appears."""
    from bs4 import BeautifulSoup

    art = _png(1)
    huge = _png(2) + bytes(20_000_001 - len(_png(2)))
    d = _album_with_art(cfg, "Heavy", covers=[art, art], folder=huge)

    soup = BeautifulSoup(client.get(f"/album/{_id_for(cfg, d)}/artwork").text, "html.parser")

    rows = {r.select_one(".art-row__who").get_text(strip=True): r for r in soup.select(".art-row")}
    cover_meta = rows["cover.jpg"].select_one(".art-row__meta")
    assert "19.1 MB" in cover_meta.get_text()
    mark = cover_meta.select_one(".art-row__oversize")
    assert mark is not None
    assert mark.get_text(strip=True) == "over image size limit"
    assert mark["title"] == "Over 20,000,000 bytes"
    assert rows["All 2 tracks"].select_one(".art-row__meta .art-row__oversize") is None


def test_after_apply_says_an_image_over_the_limit_is_reduced_to_fit(client, cfg):
    """#888: an image over the limit is squished as it's written, so what
    applying writes isn't over it. The folder cover's own row still is."""
    from bs4 import BeautifulSoup

    from test.test_artwork import png_bytes

    small = png_bytes(128, 128)
    huge = small + bytes(20_000_001 - len(small))
    d = _album_with_art(cfg, "Filling", covers=[None, None], folder=huge)

    soup = BeautifulSoup(client.get(f"/album/{_id_for(cfg, d)}/artwork").text, "html.parser")

    rows = {r.select_one(".art-row__who").get_text(strip=True): r for r in soup.select(".art-row")}
    after = rows["All 2 tracks"].select_one(".art-row__side--after .art-row__oversize")
    assert after is not None
    assert after.get_text(strip=True) == "will be reduced to fit"
    assert after["title"] == "Re-encoded to 20,000,000 bytes or less as it's written"
    now = rows["cover.jpg"].select_one(".art-row__side .art-row__oversize")
    assert now is not None and now.get_text(strip=True) == "over image size limit"
    # …and keeping it means writing it again, squished (#893).
    kept = rows["cover.jpg"].select_one(".art-row__side--after .art-row__oversize")
    assert kept is not None and kept.get_text(strip=True) == "will be reduced to fit"


def test_artwork_section_promises_no_overwrite_where_art_is_preserved(client, cfg):
    """A compilation's covers are kept, so no row may offer a replacement."""
    d = _album_with_art(
        cfg, "Compilation", covers=[_png(1), _png(2)], folder=_png(3), folder_name="cover.png"
    )
    album_id = _id_for(cfg, d)

    r = client.get(f"/album/{album_id}/artwork")

    # Nothing is written, so nothing is said: no outcome, no incoming image, and
    # no column headings, exactly as a matching tag row says nothing (#400).
    assert "Track 1" in r.text
    assert "Replaced" not in r.text
    assert "Left as is" not in r.text
    assert "After Apply" not in r.text


def test_artwork_images_are_served_by_digest(client, cfg):
    from harmonist import images

    art = _png(1)
    d = _album_with_art(cfg, "Served", covers=[art])
    album_id = _id_for(cfg, d)

    r = client.get(f"/artwork/image/{album_id}/{images.digest(art)}")

    assert r.status_code == 200
    assert r.content == art


def test_artwork_image_404s_for_an_image_this_album_does_not_carry(client, cfg):
    from harmonist import images

    d = _album_with_art(cfg, "Served2", covers=[_png(1)])
    album_id = _id_for(cfg, d)

    assert client.get(f"/artwork/image/{album_id}/{images.digest(_png(9))}").status_code == 404
    # And a digest-shaped path is the only thing that reaches a file read.
    assert client.get(f"/artwork/image/{album_id}/..%2F..%2Fetc%2Fpasswd").status_code == 404


def test_artwork_image_serves_only_listed_cached_originals(client, cfg, monkeypatch):
    from harmonist import caa_cache, cover_art, images

    d = _make_tagged_album(cfg, "SelectedPreview", mbid="rel-preview", tagged_at=datetime.now(UTC))
    album_id = _id_for(cfg, d)
    selected = cover_art.Candidate("201", "https://example.test/201.png", "", ("front",), True)
    unrelated = cover_art.Candidate("202", "https://example.test/202.png", "", ("front",), True)
    monkeypatch.setattr(cover_art, "fetch_listing", lambda *args: [selected])
    caa_cache.listing("release", "rel-preview")
    data = _png(7)
    other = _png(8)
    monkeypatch.setattr(cover_art, "fetch_bytes", lambda url, **kw: (data, "image/png"))
    cover_art.candidate_image(selected)
    monkeypatch.setattr(cover_art, "fetch_bytes", lambda url, **kw: (other, "image/png"))
    cover_art.candidate_image(unrelated)

    def unexpected(*args, **kwargs):
        raise AssertionError("a digest preview must not fetch from the archive")

    monkeypatch.setattr(cover_art, "fetch_bytes", unexpected)
    monkeypatch.setattr(cover_art, "fetch_listing", unexpected)
    response = client.get(f"/artwork/image/{album_id}/{images.digest(data)}")
    assert response.status_code == 200
    assert response.content == data
    assert response.headers["content-type"] == "image/png"
    assert client.get(f"/artwork/image/{album_id}/{images.digest(other)}").status_code == 404


def test_the_cover_art_check_is_reachable_before_it_has_ever_run(client, cfg):
    """The control that asks the archive used to live inside the row that only
    exists once it has been asked, so no album could ever start (#419)."""
    d = _make_tagged_album(cfg, "Checkable", mbid="rel-caa", tagged_at=datetime.now(UTC))
    album_id = _id_for(cfg, d)

    r = client.get(f"/album/{album_id}")

    assert r.status_code == 200
    rendered = " ".join(r.text.split())
    assert "CAA checked" in rendered
    # `reread`, not `check`: the section asks on its own when the stored answer
    # is stale (#436), so this control is the one that asks REGARDLESS — the
    # same word the MusicBrainz re-read control beside it uses.
    assert f"/album/{album_id}/artwork?reread=1" in rendered


def _primary_actions(html: str) -> list[str]:
    """The primary buttons the album's FINDINGS offer, in order.

    `album-finding__act` is the findings' own class. The Artwork section's
    button below the images carries its own classes and is deliberately not
    counted: #491 asks for one primary among the findings and keeps that one as
    the explicit escape hatch.
    """
    from bs4 import BeautifulSoup

    return [
        (button.select_one(".artwork-apply__idle") or button).get_text(" ", strip=True)
        for button in BeautifulSoup(html, "html.parser").select("button.album-finding__act")
    ]


def test_an_artwork_only_album_gets_one_apply_updates_action(client, cfg, monkeypatch):
    """One primary action, whatever kind of change is pending (#491).

    An album whose tags already match MusicBrainz but whose artwork has a gap
    had no **Apply updates** at all — the combined control lived inside the
    metadata finding — so the artwork finding offered **Apply artwork** instead,
    and the page's primary action changed its name depending on what happened to
    be wrong.

    It must not re-tag to do it: there is no metadata change to write, and a
    no-op tag write would drag an unrelated MusicBrainz validation in with it.
    """
    from harmonist import tagger

    release = _release_for_match("rel-art-only", n_tracks=2)
    d = _release_backed_album_with_art(cfg, "ArtworkOnly", "rel-art-only", covers=[_png(1), None])
    tagger.tag_album(d, release)  # the tags now match — nothing for the metadata half
    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", lambda mbid: release)
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)
    aid = _id_for(cfg, d)

    html = client.get(f"/library/{aid}/compare").text

    assert _primary_actions(html) == ["Apply updates"]
    assert f'hx-post="/album/{aid}/artwork/update"' in html
    # The artwork half is still described in its own terms beside the action:
    # the sentence, and the Addition/Replacement chip that is not a tag rank.
    assert "missing artwork" in html
    assert "Addition" in html


def test_a_mixed_album_describes_both_kinds_of_update(client, cfg, monkeypatch):
    """Each domain supplies its finding; browser coverage verifies that CSS
    offers one primary action as these independently refreshed findings change."""
    small, big = _png(1), _png_sized(2, 600)
    d = _release_backed_album_with_art(
        cfg, "MixedPrimary", "rel-mixed-primary", covers=[big, big], folder=small
    )
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda mbid: _release_for_match(mbid, n_tracks=2)
    )
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)

    html = client.get(f"/library/{_id_for(cfg, d)}/compare").text

    assert "album-tag-apply" in html
    assert "album-artwork-apply" in html
    assert "better artwork is available" in html.lower()


def test_a_re_tag_whose_artwork_write_fails_still_reports_the_tags(client, cfg, monkeypatch):
    """The tags were written, so say so (#494).

    An I/O error from the embedded write escaped to the route's generic handler,
    which reported **Re-tag failed** — after the files had already been
    re-tagged. The user was told nothing happened while their album had changed,
    and the sidecar update that follows the tagging never ran.
    """
    from harmonist import formats

    release = _release_for_match("rel-art-boom", n_tracks=2)
    d = _release_backed_album_with_art(cfg, "ArtBoom", "rel-art-boom", covers=[_png(1), None])
    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", lambda mbid: release)
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)

    def boom(path, data):
        raise OSError("no space left on device")

    monkeypatch.setattr(formats, "write_cover", boom)

    r = client.post(f"/retag/{_id_for(cfg, d)}", data={"include_artwork": "true"})
    assert r.status_code == 200
    finish_writes(client.app)

    assert "Re-tagged" in finished_message()
    assert "Re-tag failed" not in finished_message()
    # …and the artwork half reports itself, named rather than counted.
    assert "could not be written" in finished_message()


def test_the_artwork_action_is_offered_only_when_something_would_change(client, cfg):
    """No button when nothing would change, the same way the rows say nothing."""
    same = _png(1)
    settled = _album_with_art(
        cfg, "Settled", covers=[same, same], folder=same, folder_name="cover.png"
    )
    improvable = _album_with_art(cfg, "Improvable", covers=[_png(1), None], folder=_png(2))

    quiet = client.get(f"/album/{_id_for(cfg, settled)}/artwork")
    offered = client.get(f"/album/{_id_for(cfg, improvable)}/artwork")

    assert "Apply artwork" not in quiet.text
    assert "Apply artwork" in offered.text


# ---------- one plan for the page and the writers (#469) ----------


def _form_value(html: str, name: str) -> str:
    """The value of the hidden input named `name` — a fingerprint."""
    import re

    match = re.search(rf'name="{name}"\s+value="([0-9a-f]*)"', html)
    assert match, f"no {name} input in the response"
    return match.group(1)


def _release_backed_album_with_art(cfg, name: str, mbid: str, **kw) -> Path:
    """`_album_with_art`, with a sidecar naming a release so it can be re-tagged."""
    from harmonist.models import Sidecar

    d = _album_with_art(cfg, name, **kw)
    sc.write(d, Sidecar(mb_release_id=mbid))
    return d


@pytest.mark.parametrize(
    "policy",
    [artwork.FolderCoverPolicy.NEVER, artwork.FolderCoverPolicy.IF_MISSING],
)
def test_the_page_and_the_tagger_fingerprint_one_plan_alike(client, cfg, policy):
    """Re-tag carries the page's fingerprint back, and the tagger compares it
    with its own. The two must spell one plan identically — read through the
    album on one side and through the file list on the other — or every re-tag
    pressed from a page would withhold its artwork.

    Under BOTH folder-cover policies (#516), because the policy is now one of
    the plan's inputs and the two sides read it from different places: the page
    off `app.state.cfg`, the write off whatever `retag.tag_with_release` hands the
    tagger. A seam that dropped it on one side would produce two fingerprints
    that differ only on this album's missing `cover.png` — a mismatch on every
    press, blamed on a page that had not changed.
    """
    from harmonist import tagger

    client.app.state.cfg.tagging.folder_cover = policy
    d = _album_with_art(cfg, "Agreed", covers=[_png(1), None])

    html = client.get(f"/album/{_id_for(cfg, d)}/artwork").text

    plan = tagger.decide_artwork(d, sorted(d.glob("*.m4a")), None, folder_cover=policy)
    assert _form_value(html, "art_plan") == plan.fingerprint(artwork.Scope.ADDITIONS)
    assert _form_value(html, "plan") == plan.fingerprint(artwork.Scope.ALL)


@pytest.mark.parametrize(
    "policy",
    [artwork.FolderCoverPolicy.NEVER, artwork.FolderCoverPolicy.IF_MISSING],
)
def test_the_page_and_the_tagger_agree_on_embiggening_lossless_tracks(client, cfg, policy):
    """#872 makes whether the audio is lossless one of the plan's inputs, and
    the two sides learn it differently: the page from the tags it read, the
    tagger from the files. A side that missed it would plan to keep the tracks
    while the other replaced them, and Apply would refuse every time."""
    from harmonist import cover_art, tagger
    from test.test_artwork import png_bytes

    client.app.state.cfg.tagging.folder_cover = policy
    small = _png_sized(1, 60)
    # The fixture is ALAC, and there is no folder cover.
    d = _release_backed_album_with_art(cfg, "Lossless", "rel-lossless", covers=[small, small])
    cover_art.cache_image("rel-lossless", png_bytes(120, 120), "image/png")
    activity_store.store_cover_art(
        "rel-lossless",
        activity_store.CachedCoverArt(
            fetched_at=datetime.now(UTC),
            image_url="https://coverartarchive.org/release/rel-lossless/1.png",
            width=120,
            height=120,
            mime="image/png",
        ),
    )

    html = client.get(f"/album/{_id_for(cfg, d)}/artwork").text

    files = sorted(d.glob("*.m4a"))
    plan = tagger.decide_artwork(
        d, files, None, archive=cover_art.cached_front("rel-lossless"), folder_cover=policy
    )
    assert plan.track_targets(artwork.Scope.ALL) == frozenset(files)
    assert _form_value(html, "plan") == plan.fingerprint(artwork.Scope.ALL)


@pytest.mark.parametrize(("front", "embiggened"), [(120, True), (1200, False)])
def test_the_page_and_the_tagger_agree_on_embiggening_lossy_tracks(client, cfg, front, embiggened):
    """A lossy album embiggens while that grows its files by at most
    `LOSSY_GROWTH` (#872), so the album's size is a plan input too, and again
    the two sides measure it separately. Two ~16 KB AAC tracks: a 120px front
    grows them by about 1%, a 1200px one by about 40%.

    Under `IF_MISSING`, so the page has a plan to fingerprint either way: the
    missing `cover.png` is created whether or not the tracks take the front.
    """
    from harmonist import cover_art, tagger
    from test.test_artwork import png_bytes

    client.app.state.cfg.tagging.folder_cover = artwork.FolderCoverPolicy.IF_MISSING
    small = _png_sized(1, 60)
    d = _release_backed_album_with_art(
        cfg,
        "Lossy",
        "rel-lossy",
        covers=[small, small],
        source=SINE_M4A.parent / "sine-aac.m4a",
    )
    cover_art.cache_image("rel-lossy", png_bytes(front, front), "image/png")
    activity_store.store_cover_art(
        "rel-lossy",
        activity_store.CachedCoverArt(
            fetched_at=datetime.now(UTC),
            image_url="https://coverartarchive.org/release/rel-lossy/1.png",
            width=front,
            height=front,
            mime="image/png",
        ),
    )

    html = client.get(f"/album/{_id_for(cfg, d)}/artwork").text

    files = sorted(d.glob("*.m4a"))
    plan = tagger.decide_artwork(
        d,
        files,
        None,
        archive=cover_art.cached_front("rel-lossy"),
        folder_cover=artwork.FolderCoverPolicy.IF_MISSING,
    )
    assert plan.track_targets(artwork.Scope.ALL) == (frozenset(files) if embiggened else set())
    assert _form_value(html, "plan") == plan.fingerprint(artwork.Scope.ALL)


def test_apply_updates_writes_the_replacements_the_page_showed(client, cfg, monkeypatch):
    """The combined control applies the plan in FULL — `Scope.ALL` (#482).

    The fixture is the point, and it has to be this way round: the tracks carry
    the BIG image and the folder cover a small one, so the cover loses on size
    and the plan's one change is a REPLACEMENT — `before` is the cover's digest,
    not None. An addition would pass this identically under the old
    additions-scope and prove nothing about the contract the checkbox rests on.

    The inverse fixture proves even less: a bigger `cover.jpg` beside modest
    embedded art is a layout somebody chose, not a gap to close (#479), so the
    plan comes back empty and there is no control at all.

    The fingerprint is read off the rendered control rather than computed here,
    because agreeing with the page is the whole property: the control carries
    `Scope.ALL` and declares that scope, and a mismatch withholds the artwork.
    """
    from harmonist import formats

    small, big = _png(1), _png_sized(2, 600)
    d = _release_backed_album_with_art(
        cfg, "Replaced", "rel-replaced", covers=[big, big], folder=small
    )
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda mbid: _release_for_match(mbid, n_tracks=2)
    )
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)
    aid = _id_for(cfg, d)
    control = client.get(f"/library/{aid}/compare").text
    assert "Apply updates" in control
    assert 'name="artwork_scope" value="all"' in control, "the scope must be declared"

    # Read off the fields the control actually submits (#488), which the Artwork
    # section owns and keeps current — not off the page positionally, which
    # would pick up the ADDITIONS fingerprint the partial-tag badge carries and
    # post it at this control's scope.
    carried = _carried_artwork(control, aid)
    r = client.post(
        f"/retag/{aid}",
        data={
            "art_plan": carried["art_plan"],
            "artwork_scope": carried["artwork_scope"],
            "include_artwork": "true",
        },
    )
    finish_writes(client.app)

    assert "Re-tagged" in finished_message()
    assert r.status_code == 200
    # The folder cover took the tracks' better image — a REPLACEMENT, which an
    # additions-only scope refuses to make, so this is the assertion that tells
    # Scope.ALL and Scope.ADDITIONS apart.
    assert (d / "cover.png").read_bytes() == big, "the replacement the page showed"
    # …and the tracks keep their own, untouched: the folder cover is the only
    # carrier the size rule decides (#479).
    for track in ("01 Track.m4a", "02 Track.m4a"):
        art = formats.read_cover(d / track)
        assert art is not None and art[0] == big
    assert "changed after the page showed it" not in finished_message()
    assert "artwork written to 1 file" in finished_message()


def test_the_combined_control_offers_the_artwork_choice_ticked(client, cfg, monkeypatch):
    """Ticked every time it is drawn, with nothing remembering otherwise (#482).

    The hidden `false` ahead of it is what makes unticking mean anything: an
    unticked box posts nothing, and absence is read as INCLUDED so that callers
    with no checkbox keep the artwork half they have always had. Both halves are
    asserted, because the checkbox alone would look right and do the opposite.
    """
    small, big = _png(1), _png_sized(2, 600)
    d = _release_backed_album_with_art(
        cfg, "Offered", "rel-offered", covers=[big, big], folder=small
    )
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda mbid: _release_for_match(mbid, n_tracks=2)
    )
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)

    aid = _id_for(cfg, d)
    body = " ".join(client.get(f"/library/{aid}/compare").text.split())

    page = client.get(f"/album/{aid}").text
    assert '<input type="hidden" name="include_artwork" value="false">' in page
    checkbox = page[page.index('name="include_artwork" value="true"') :][:120]
    assert "checked" in checkbox, "drawn ticked, every time"
    # Both halves described separately, not merged into one rank (#468).
    assert "sev--artwork" in body


def test_retag_with_artwork_excluded_tags_and_leaves_every_image_alone(client, cfg, monkeypatch):
    """The album page's artwork checkbox, unticked (#482).

    An unticked checkbox posts nothing, so the endpoint's default has to be the
    ticked meaning — that is the native contract, and it is also what every
    caller sending no such field has always got.

    Excluding artwork is NOT spelled as a fingerprint that failed to match.
    Both leave the images alone, and only one of them is a warning: a stale
    preview is something the user is owed an explanation for, while unticking a
    box is what they just did. The flash must not tell them their page went
    stale when it did not.
    """
    from harmonist import formats

    art = _png(1)
    d = _release_backed_album_with_art(cfg, "Excluded", "rel-excluded", covers=[art, None])
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda mbid: _release_for_match(mbid, n_tracks=2)
    )
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)
    aid = _id_for(cfg, d)
    shown = _form_value(client.get(f"/album/{aid}/artwork").text, "art_plan")

    r = client.post(f"/retag/{aid}", data={"art_plan": shown, "include_artwork": "false"})
    assert r.status_code == 200
    finish_writes(client.app)

    # The tags went on…
    assert "Re-tagged" in finished_message()
    tagged = MP4(d / "01 Track.m4a")
    assert tagged[ATOM_MB_ALBUM_ID][0].decode() == "rel-excluded"
    # …and nothing at all happened to the artwork: the gap stays a gap, and the
    # folder cover the plan would have created was not created.
    assert formats.read_cover(d / "02 Track.m4a") is None
    assert not list(d.glob("cover.*"))
    # The track that HAD an image still has exactly it — excluding artwork is
    # not a licence to touch what is there either.
    kept = formats.read_cover(d / "01 Track.m4a")
    assert kept is not None and kept[0] == art
    # …and the reason given is not the one that belongs to a stale preview.
    assert "changed after the page showed it" not in finished_message()


def test_retag_writes_the_artwork_the_page_showed(client, cfg, monkeypatch):
    """Two targets here — the track that had none and the folder cover the album
    lacked — so the setting is turned up (#516); the count is what this is
    about."""
    from harmonist import formats

    client.app.state.cfg.tagging.folder_cover = artwork.FolderCoverPolicy.IF_MISSING
    art = _png(1)
    d = _release_backed_album_with_art(cfg, "Shown", "rel-shown", covers=[art, None])
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda mbid: _release_for_match(mbid, n_tracks=2)
    )
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)
    aid = _id_for(cfg, d)
    shown = _form_value(client.get(f"/album/{aid}/artwork").text, "art_plan")

    r = client.post(f"/retag/{aid}", data={"art_plan": shown})
    assert r.status_code == 200
    finish_writes(client.app)

    assert "Re-tagged" in finished_message()
    assert (d / "cover.png").read_bytes() == art
    cover = formats.read_cover(d / "02 Track.m4a")
    assert cover is not None and cover[0] == art
    # The other half of what the flash now reports (#482): the artwork it wrote,
    # counted. Two targets here — the track that had none, and the folder cover
    # the album lacked — so this fails if the count reports the plan rather than
    # what landed.
    assert "artwork written to 2 files" in finished_message()


def test_retag_writes_no_artwork_the_page_did_not_show(client, cfg, monkeypatch):
    """The page was drawn from an album that has changed since: tags go on,
    no image does, and the album's History says why (#469)."""
    from harmonist import formats

    d = _release_backed_album_with_art(cfg, "Unshown", "rel-unshown", covers=[_png(1), None])
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda mbid: _release_for_match(mbid, n_tracks=2)
    )
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)

    r = client.post(f"/retag/{_id_for(cfg, d)}", data={"art_plan": "0" * 64})
    assert r.status_code == 200
    finish_writes(client.app)

    assert "Re-tagged" in finished_message()
    assert not list(d.glob("cover.*"))
    assert formats.read_cover(d / "02 Track.m4a") is None
    assert any("changed after the page showed it" in e.message for e in activity.recent(20))
    # …and the person who pressed the button is told, without going to look for
    # it (#482). The flash said only "Re-tagged" until `retag.tag_with_release`
    # returned its outcome: `TaggingOutcome.artwork_withheld` had no reader
    # anywhere, so the one channel carrying the reason was the feed.
    assert "artwork left alone" in finished_message()


def test_apply_artwork_writes_only_what_the_page_showed(client, cfg):
    """The button carries the fingerprint of the column it sits under. A
    mismatch — or none at all — writes nothing and re-draws the section; the
    fingerprint the page really showed writes exactly that."""
    from harmonist import formats

    client.app.state.cfg.tagging.folder_cover = artwork.FolderCoverPolicy.IF_MISSING
    art = _png(1)
    d = _album_with_art(cfg, "Button", covers=[art, None])
    aid = _id_for(cfg, d)

    stale = client.post(f"/album/{aid}/artwork/update", data={"plan": "0" * 64})
    finish_writes(client.app)
    assert "changed after the page showed it" in " ".join(stale.text.split())
    assert "HX-Refresh" not in stale.headers
    client.post(f"/album/{aid}/artwork/update")
    finish_writes(client.app)
    assert not list(d.glob("cover.*"))
    assert formats.read_cover(d / "02 Track.m4a") is None

    shown = _form_value(client.get(f"/album/{aid}/artwork").text, "plan")
    applied = client.post(f"/album/{aid}/artwork/update", data={"plan": shown})
    finish_writes(client.app)
    assert "album-write-accepted" in applied.headers["HX-Trigger"]

    assert (d / "cover.png").read_bytes() == art
    cover = formats.read_cover(d / "02 Track.m4a")
    assert cover is not None and cover[0] == art


def test_apply_artwork_names_its_album_in_the_feed(client, cfg):
    """The feed's album column is drawn from the entry's label; the id only
    makes it a link. An entry with the id and no label read "Updated artwork on
    1 file", about nothing anyone could see (#658)."""
    client.app.state.cfg.tagging.folder_cover = artwork.FolderCoverPolicy.IF_MISSING
    d = _album_with_art(cfg, "Named", covers=[_png(1), None])
    aid = _id_for(cfg, d)

    shown = _form_value(client.get(f"/album/{aid}/artwork").text, "plan")
    client.post(f"/album/{aid}/artwork/update", data={"plan": shown})
    finish_writes(client.app)

    [entry] = [e for e in activity.recent(20) if e.message.startswith("Updated artwork")]
    # Untagged files name no artist, so the album goes by its folder's title.
    assert entry.album_label == "Named"


def _listed(mbid: str, *images: tuple[str, str, bool], kind: str = "release") -> None:
    """The archive's listing for `mbid`, as the check stores it beside its
    front answer (#659): `(image id, image URL, is a front)` per image."""
    activity_store.store_release(
        mbid,
        f"caa-listing:{kind}",
        {
            "images": [
                {
                    "id": image_id,
                    "image": url,
                    "thumbnails": {},
                    "types": ["Front"] if front else ["Back"],
                    "front": front,
                }
                for image_id, url, front in images
            ]
        },
    )


def _archive_candidate(
    cfg, name: str, mbid: str, *, image: bytes, covers, folder, folder_name: str = "cover.jpg"
) -> Path:
    """An album whose release has a cached archive candidate the size rule loses
    to — the state #472's override exists for — listed as the archive lists it,
    so the picker offers it (#659)."""
    from harmonist import cover_art
    from harmonist.activity_store import CachedCoverArt

    d = _release_backed_album_with_art(
        cfg, name, mbid, covers=covers, folder=folder, folder_name=folder_name
    )
    cover_art.cache_image(mbid, image, "image/png")
    url = f"https://coverartarchive.org/release/{mbid}/front"
    activity_store.store_cover_art(
        mbid,
        CachedCoverArt(
            fetched_at=datetime.now(UTC),
            image_url=url,
            width=300,
            height=300,
            mime="image/png",
        ),
    )
    _listed(mbid, ("1", url, True))
    return d


def _pick(client, aid: str, html: str, *, row: int = 0, candidate: str | None = None) -> str:
    """Press the picker's Use button with the `row`th row checked and the
    carousel on `candidate` — the image it shows, unless told otherwise —
    sending what the browser sends: the picker form's own fields, plus the
    submitter (#659).

    Read off the rendered page rather than spelled here, so a radio that names
    the wrong carriers — or a picker form that lost its `use` — fails this
    rather than being papered over by a hand-made URL.
    """
    import re

    rows = re.findall(r'name="row" value="([^"]*)"', html)
    assert rows, "no picker rows in the response"
    use = re.search(r'<form id="art-pick-[^"]*"[\s\S]*?name="use" value="([^"]*)"', html)
    assert use, "no choices carried by the picker form"
    if candidate is None:
        shown = re.search(
            r'name="candidate" value="([^"]*)"\s+id="[^"]*"\s+class="[^"]*"\s+checked', html
        )
        assert shown, "the carousel shows no image"
        candidate = shown.group(1)
    return client.get(
        f"/album/{aid}/artwork",
        params={"use": use.group(1), "row": rows[row], "pick": "1", "candidate": candidate},
    ).text


def _carried_use(html: str) -> str:
    """The choices the section's Apply artwork form carries back."""
    import re

    match = re.search(r'artwork/update"[\s\S]*?name="use" value="([^"]*)"', html)
    assert match, "no choices on the Apply artwork form"
    return match.group(1)


def test_the_archive_image_can_be_chosen_whatever_its_size(client, cfg):
    """The size rule keeps the album's own larger image, and says so. Choosing
    the archive's smaller one previews it — writing nothing — and applying then
    puts exactly that image on the tracks and the folder cover (#472)."""
    from harmonist import formats
    from test.test_artwork import png_bytes

    mine = png_bytes(900, 900) + b"\x01"
    theirs = png_bytes(300, 300) + b"\x02"
    d = _archive_candidate(
        cfg,
        "Chosen",
        "rel-choose",
        image=theirs,
        covers=[mine, mine],
        folder=mine,
        folder_name="cover.png",
    )
    aid = _id_for(cfg, d)

    ordinary = client.get(f"/album/{aid}/artwork").text
    assert "Apply artwork" not in ordinary  # the album's own image wins on size
    assert 'aria-label="Use for All 2 tracks"' in ordinary

    # The tracks and the folder cover are a row each (#659), so each is chosen.
    chosen = _pick(client, aid, _pick(client, aid, ordinary, row=0), row=1)

    assert "Apply artwork" in chosen
    assert (d / "cover.png").read_bytes() == mine  # looking wrote nothing

    client.post(
        f"/album/{aid}/artwork/update",
        data={"plan": _form_value(chosen, "plan"), "use": _carried_use(chosen)},
    )
    finish_writes(client.app)

    assert (d / "cover.png").read_bytes() == theirs
    for track in ("01 Track.m4a", "02 Track.m4a"):
        art = formats.read_cover(d / track)
        assert art is not None and art[0] == theirs


def test_the_folder_cover_can_be_chosen_for_tracks_that_carry_art(client, cfg):
    """*Silent Alarm* (#1012): two sizes of one cover on the tracks, a larger
    `cover.png` beside them, and the archive's front the smaller of the two.
    The size rule touches nothing. The picker opens on the archive's image and
    offers the album's own beside it, and choosing `cover.png` for each row
    then applying puts it on every track."""
    import re

    from harmonist import formats, images
    from test.test_artwork import png_bytes

    small = png_bytes(300, 300) + b"\x01"
    medium = png_bytes(500, 500) + b"\x02"
    big = png_bytes(1000, 1000) + b"\x03"
    d = _archive_candidate(
        cfg,
        "SilentAlarm",
        "rel-silent",
        image=small,
        covers=[small, small, medium],
        folder=big,
        folder_name="cover.png",
    )
    aid = _id_for(cfg, d)
    cover = images.digest(big)

    ordinary = client.get(f"/album/{aid}/artwork").text
    assert "Apply artwork" not in ordinary
    offered = re.findall(r'name="candidate" value="([^"]*)"', ordinary)
    assert offered == [images.digest(small), images.digest(medium), cover, "1"]
    assert re.search(r'name="candidate" value="1"\s+id="[^"]*"\s+class="[^"]*"\s+checked', ordinary)
    assert f'src="/artwork/image/{aid}/{cover}"' in ordinary
    # Named as the rows are, and with no "Don't suggest": that names an upload.
    *_, folder_slide = _slides(ordinary, own=True)
    assert "This album" in folder_slide and "cover.png" in folder_slide
    assert "Don't suggest" not in folder_slide and "Don't suggest" in _slides(ordinary)[0]

    chosen = _pick(client, aid, _pick(client, aid, ordinary, row=0, candidate=cover), row=1)

    assert "Apply artwork" in chosen
    client.post(
        f"/album/{aid}/artwork/update",
        data={"plan": _form_value(chosen, "plan"), "use": _carried_use(chosen)},
    )
    finish_writes(client.app)

    for track in ("01 Track.m4a", "02 Track.m4a", "03 Track.m4a"):
        art = formats.read_cover(d / track)
        assert art is not None and art[0] == big
    assert (d / "cover.png").read_bytes() == big


def test_the_picker_says_when_a_row_already_has_the_archives_image(client, cfg):
    """*Far & Off* (#659): the archive's front was already on every track and in
    `cover.jpg`. Choosing it could only ever be a no-op, and the old section
    offered it anyway — then drew a preview with no After Apply column and no
    button, which read as a broken page. The picker says so instead."""
    from test.test_artwork import png_bytes

    same = png_bytes(300, 300) + b"\x01"
    d = _archive_candidate(
        cfg, "FarAndOff", "rel-far-off", image=same, covers=[same, same], folder=same
    )

    aid = _id_for(cfg, d)
    rendered = " ".join(client.get(f"/album/{aid}/artwork").text.split())

    # Which of Use and ✓ shows is the stylesheet's, per row and image — so it
    # is the generated rule that says this image is already on both rows.
    for row in (1, 2):
        shown = (
            f"#art-pick-{aid}:has(#art-sel-{aid}-{row}:checked):has(#art-cand-{aid}-1:checked)"
            f' .art-pick__for[data-row="{row}"] .art-pick__use--done {{ display: block; }}'
        )
        assert shown in rendered, row
    assert ".art-row__unchanged { display: flex; }" in rendered


def test_a_choice_reaches_only_the_row_it_was_made_on(client, cfg):
    """Use on one row leaves the others as the size rule has them (#659): here
    a gap the rule fills from the album's own image keeps that suggestion while
    the row that HAS the image takes the archive's — and applying writes both,
    two different images in one press."""
    from harmonist import formats
    from test.test_artwork import png_bytes

    mine = png_bytes(900, 900) + b"\x01"
    theirs = png_bytes(300, 300) + b"\x02"
    d = _archive_candidate(
        cfg, "OneRow", "rel-one-row", image=theirs, covers=[mine, None], folder=None
    )
    aid = _id_for(cfg, d)
    ordinary = client.get(f"/album/{aid}/artwork").text

    chosen = _pick(client, aid, ordinary, row=0)  # Track 1, which has `mine`
    press = {"plan": _form_value(chosen, "plan"), "use": _carried_use(chosen)}
    client.post(f"/album/{aid}/artwork/update", data=press)
    finish_writes(client.app)

    first = formats.read_cover(d / "01 Track.m4a")
    second = formats.read_cover(d / "02 Track.m4a")
    assert first is not None and first[0] == theirs
    assert second is not None and second[0] == mine

    # The same press again is a no-op. Not because the choices are: they name
    # carriers by the image they hold NOW, and Track 2 holds `mine` now, so
    # rebuilt from them the plan would move Track 2 as well. The fingerprint is
    # what stops it — it describes the plan the page showed, which is gone.
    again = client.post(f"/album/{aid}/artwork/update", data=press)
    finish_writes(client.app)
    assert "changed after the page showed it" in " ".join(again.text.split())
    second = formats.read_cover(d / "02 Track.m4a")
    assert second is not None and second[0] == mine


def test_removing_a_suggestion_keeps_what_the_row_has(client, cfg):
    """**remove** on a row's incoming image drops it, suggestion or choice
    alike (#659) — the escape hatch out of a proposal the user does not want,
    short of turning a setting off for the whole library."""
    from test.test_artwork import png_bytes

    mine = png_bytes(900, 900) + b"\x01"
    d = _archive_candidate(
        cfg,
        "Removed",
        "rel-removed",
        image=png_bytes(300, 300) + b"\x02",
        covers=[mine, None],
        folder=mine,
        folder_name="cover.png",
    )
    aid = _id_for(cfg, d)
    ordinary = client.get(f"/album/{aid}/artwork").text
    assert "Apply artwork" in ordinary  # the gap is suggested a fill
    drop = re.search(r'name="drop" value="([^"]*)"', ordinary)
    assert drop is not None

    kept = client.get(f"/album/{aid}/artwork", params={"drop": drop.group(1)}).text

    assert "Apply artwork" not in kept


def test_applying_a_chosen_plan_without_the_choice_writes_nothing(client, cfg):
    """The fingerprint describes the plan the choice produced. Sent back without
    the choice, it describes a different one — and a different plan is never
    written under a preview the user read (#469)."""
    from test.test_artwork import png_bytes

    mine = png_bytes(900, 900) + b"\x01"
    d = _archive_candidate(
        cfg,
        "Mismatched",
        "rel-mismatch",
        image=png_bytes(300, 300) + b"\x02",
        covers=[mine],
        folder=mine,
    )
    aid = _id_for(cfg, d)
    chosen = _pick(client, aid, client.get(f"/album/{aid}/artwork").text)

    r = client.post(f"/album/{aid}/artwork/update", data={"plan": _form_value(chosen, "plan")})
    finish_writes(client.app)

    assert "changed after the page showed it" in " ".join(r.text.split())
    assert (d / "cover.jpg").read_bytes() == mine


def test_a_chosen_release_group_cover_still_says_whose_it_is(client, cfg):
    """The archive often holds a cover against the RELEASE GROUP rather than
    this edition (#434), and the candidate row says so — then stops existing the
    moment the image is chosen (#496).

    That is the worst possible moment to drop it: the user is looking at the
    preview of what they are about to write, and a cover standing for every
    pressing of the album now reads as verified artwork for theirs.
    """
    from harmonist import cover_art, mb_cache, mb_lookup
    from test.test_artwork import png_bytes

    mine = png_bytes(900, 900) + b"\x01"
    theirs = png_bytes(300, 300) + b"\x02"
    d = _release_backed_album_with_art(
        cfg, "GroupCover", "rel-group-cover", covers=[mine, mine], folder=mine
    )
    # The release names its group in the payload the page already stored, and
    # the archive lists the cover against the group, not the release (#659).
    activity_store.store_release(
        "rel-group-cover",
        mb_cache._key(mb_lookup.RELEASE_INCLUDES),
        {"id": "rel-group-cover", "release-group": {"id": "rg-1"}},
    )
    activity_store.store_cover_art(
        "rel-group-cover", activity_store.CachedCoverArt(fetched_at=datetime.now(UTC))
    )
    _listed("rel-group-cover")
    _listed(
        "rg-1",
        ("9", "https://coverartarchive.org/release/sibling/9.png", True),
        kind="release-group",
    )
    cover_art.cache_image("image-9", theirs, "image/png")
    aid = _id_for(cfg, d)

    ordinary = " ".join(client.get(f"/album/{aid}/artwork").text.split())
    chosen = " ".join(_pick(client, aid, ordinary).split())

    # The picker says whose it is while it is only a candidate — on its own
    # slide, not the ghost's placeholder, which says the same words…
    slides = _slides(ordinary)
    assert len(slides) == 1 and "Release group" in slides[0]
    # …and the incoming preview keeps saying it once it is the one coming in.
    assert "for the release group, not this release" in chosen


def test_choosing_an_image_that_is_no_longer_here_says_so(client, cfg):
    """No silent fallback: asked for an image the cache no longer holds, the
    section says so rather than quietly showing the ordinary plan as though it
    were the chosen one (#472)."""
    d = _release_backed_album_with_art(cfg, "Gone", "rel-gone", covers=[_png(1)], folder=_png(2))

    r = client.get(f"/album/{_id_for(cfg, d)}/artwork", params={"use": "cover=archive"})

    assert "press Use again to choose it" in " ".join(r.text.split())


#: The other releases `_album_in_a_group`'s browse finds, as MusicBrainz
#: returns them: one it says has no artwork, and pressings that have some.
_BARE = {"id": "rel-bare", "title": "Grouped", "cover-art-archive": {"artwork": "false"}}
_PRESSINGS = {
    "rel-uk": {
        "id": "rel-uk",
        "title": "Grouped",
        "disambiguation": "UK pressing",
        "date": "1979",
        "country": "GB",
        "medium-list": [{"format": "Vinyl", "track-list": []}],
        "cover-art-archive": {"artwork": "true"},
    },
    "rel-jp": {"id": "rel-jp", "title": "Grouped", "country": "JP"},
}


def _album_in_a_group(
    cfg,
    monkeypatch,
    *,
    own: bool = True,
    listed: bool = True,
    pressings=("rel-uk",),
    covers: tuple[bytes | None, ...] = (_png(1),),
):
    """A tagged album whose release, `rel-this`, is one of several in group
    `rg-g` (#659), with the browse and the archive's listings stubbed and every
    request they make recorded in the list returned beside the album.

    The archive lists one image for this release (unless not `own`), and one
    for each of `pressings`: `77` for the UK one, `88` for the Japanese. A
    browse page another screen stored earlier, from before any pressing was
    added, is there too — so a test can see it is not what decides. Unless
    `listed`, neither this release's listing nor its group's has been stored
    yet: the archive check has still to ask. The tracks carry `covers`, as
    `_album_with_art` takes them."""
    from harmonist import cover_art, mb_cache, mb_lookup

    d = _release_backed_album_with_art(cfg, "Grouped", "rel-this", covers=list(covers), folder=None)
    activity_store.store_release(
        "rel-this",
        mb_cache._key(mb_lookup.RELEASE_INCLUDES),
        {"id": "rel-this", "release-group": {"id": "rg-g"}},
    )
    answer = activity_store.CachedCoverArt(fetched_at=datetime.now(UTC))
    activity_store.store_cover_art("rel-this", answer)
    if listed:
        if own:
            _listed("rel-this", ("5", "https://coverartarchive.org/release/rel-this/5.png", True))
        else:
            _listed("rel-this")
        _listed("rg-g", kind="release-group")
    activity_store.store_release(
        "rg-g", mb_cache._group_key(), {"release-list": [{"id": "rel-this"}], "release-count": 1}
    )
    ids = {"rel-uk": "77", "rel-jp": "88"}
    asked: list[tuple[str, str]] = []

    def check_front(mbid, *, release_group_mbid=None, **kw):
        # The archive's answer hasn't changed: asking again gets it again.
        asked.append(("front", mbid))
        return replace(answer, fetched_at=datetime.now(UTC))

    def browse(group):
        asked.append(("browse", group))
        found = [{"id": "rel-this"}, _BARE, *(_PRESSINGS[p] for p in pressings)]
        return found, len(found)

    def fetch_listing(kind, mbid, **kw):
        asked.append((kind, mbid))
        if mbid not in ids or mbid not in pressings:
            return []
        url = f"https://coverartarchive.org/release/{mbid}/{ids[mbid]}.png"
        return [
            cover_art.Candidate(
                image_id=ids[mbid], image_url=url, thumbnail_url=url, types=("Front",), front=True
            )
        ]

    monkeypatch.setattr(mb_lookup, "browse_release_group_editions", browse)
    monkeypatch.setattr(cover_art, "fetch_listing", fetch_listing)
    monkeypatch.setattr(cover_art, "check_front", check_front)
    return d, asked


def _checked_own_front() -> None:
    """Store the archive check's answer as naming `rel-this`'s own front, the
    image `_album_in_a_group` lists for it, as the check says once it has read
    that listing. The fixture leaves the answer empty, so a test can measure
    the image the way any other listed image is measured."""
    activity_store.store_cover_art(
        "rel-this",
        activity_store.CachedCoverArt(
            fetched_at=datetime.now(UTC),
            image_url="https://coverartarchive.org/release/rel-this/5.png",
            source="release",
        ),
    )


def _step(client, aid: str, html: str, more: str) -> str:
    """Send the picker form as the script does when › finds no further image
    (`step`) or the carousel arrives at its last one (`ahead`) (#659): the
    form's own fields, read off the page, plus the hidden button it presses."""
    import re

    assert f'name="more" value="{more}"' in html, "nothing to step to"
    checked = r'name="{}" value="([^"]*)"\s+id="[^"]*"\s+class="[^"]*"\s+checked'
    use = re.search(r'<form id="art-pick-[^"]*"[\s\S]*?name="use" value="([^"]*)"', html)
    assert use, "no choices carried by the picker form"
    fields = {"use": use.group(1), "more": more}
    for name in ("row", "candidate"):
        if found := re.search(checked.format(name), html):
            fields[name] = found.group(1)
    if 'name="browsed" value="1"' in html:
        fields["browsed"] = "1"
    return client.get(f"/album/{aid}/artwork", params=fields).text


def _slides(html: str, *, own: bool = False) -> list[str]:
    """The carousel's archive images, each as its markup — not the ghost's
    stand-in, nor the slide saying there are none. With `own`, the album's own
    images instead (#1012), which the archive's ids, all numbers, never are."""
    from bs4 import BeautifulSoup

    slides = BeautifulSoup(html, "html.parser").select(".art-pick__slide[data-front]")
    values = [str(slide.select_one('input[name="candidate"]').get("value")) for slide in slides]
    return [str(slide) for slide, value in zip(slides, values) if value and value.isdigit() != own]


def test_stepping_past_the_last_image_lists_the_groups_next_release(client, cfg, monkeypatch):
    """Past the album's own images, › goes on to the next release in its group
    that has any (#659): one live browse — not the page another screen stored,
    which predates the pressing — and one listing, skipping the release
    MusicBrainz says has no artwork. The new image is the one shown. The
    archive check isn't asked again: its answer already names a front (#974)."""
    import re

    d, asked = _album_in_a_group(cfg, monkeypatch)
    _checked_own_front()
    aid = _id_for(cfg, d)
    page = client.get(f"/album/{aid}/artwork").text
    assert asked == []  # opening the page asks nobody anything

    stepped = _step(client, aid, page, "step")

    assert asked == [("browse", "rg-g"), ("release", "rel-uk")]
    slides = _slides(stepped)
    assert len(slides) == 2
    assert "Another release" in slides[1]
    assert "UK pressing · 1979 · GB · Vinyl" in slides[1]
    assert re.search(r'value="77"\s+id="[^"]*"\s+class="[^"]*"\s+checked', stepped)
    # The group has nothing further, and knowing so cost no second browse.
    assert 'name="more"' not in stepped
    assert 'name="browsed" value="1"' in stepped


def test_a_step_that_cannot_list_another_release_is_reported_once(client, cfg, monkeypatch):
    """#713: the flash is the feed entry. The route also logged a WARNING,
    which `_ActivityLogHandler` mirrors into the feed, so one press of › with
    MusicBrainz down wrote two entries — the second with only the MBID."""
    from harmonist import activity, mb_lookup

    d, _ = _album_in_a_group(cfg, monkeypatch)
    aid = _id_for(cfg, d)
    page = client.get(f"/album/{aid}/artwork").text

    def down(*a, **kw):
        raise mb_lookup.MBError("MusicBrainz is unreachable")

    monkeypatch.setattr(mb_lookup, "browse_release_group_editions", down)
    before = {e.id for e in activity.recent(50)}

    body = _step(client, aid, page, "step")

    assert "Couldn&#x27;t look at the album&#x27;s other releases" in body
    new = [e.message for e in activity.recent(50) if e.id not in before]
    assert new == ["Couldn't look at the album's other releases — MusicBrainz is unreachable"]


def test_later_steps_go_on_from_the_pages_own_browse(client, cfg, monkeypatch):
    """One browse per page: looking ahead from the first pressing lists the
    second without asking MusicBrainz again (#659)."""
    d, asked = _album_in_a_group(cfg, monkeypatch, pressings=("rel-uk", "rel-jp"))
    _checked_own_front()
    aid = _id_for(cfg, d)

    stepped = _step(client, aid, client.get(f"/album/{aid}/artwork").text, "step")
    ahead = _step(client, aid, stepped, "ahead")

    assert asked == [("browse", "rg-g"), ("release", "rel-uk"), ("release", "rel-jp")]
    assert [("Another release" in s) for s in _slides(ahead)] == [False, True, True]
    # Looking ahead moved nothing: the UK pressing is still the one shown.
    assert 'value="77"' in ahead and 'name="browsed" value="1"' in ahead


def test_another_releases_image_is_chosen_and_applied_like_any_other(client, cfg, monkeypatch):
    """Use on another pressing's image previews it as that pressing's, and
    Apply writes it (#659) — even after its listing has lapsed, since the
    original was fetched under its id when it was chosen."""
    from harmonist import caa_cache, cover_art, formats
    from test.test_artwork import png_bytes

    theirs = png_bytes(300, 300) + b"\x07"
    d, _ = _album_in_a_group(cfg, monkeypatch)
    monkeypatch.setattr(cover_art, "fetch_bytes", lambda url, **kw: (theirs, "image/png"))
    aid = _id_for(cfg, d)
    stepped = _step(client, aid, client.get(f"/album/{aid}/artwork").text, "step")

    chosen = _pick(client, aid, stepped)
    assert "for another release, not this one" in " ".join(chosen.split())

    monkeypatch.setattr(caa_cache, "_ttl", timedelta(0))
    assert not any(
        "Another release" in s for s in _slides(client.get(f"/album/{aid}/artwork").text)
    )
    client.post(
        f"/album/{aid}/artwork/update",
        data={"plan": _form_value(chosen, "plan"), "use": _carried_use(chosen)},
    )
    finish_writes(client.app)

    art = formats.read_cover(d / "01 Track.m4a")
    assert art is not None and art[0] == theirs


def test_a_failed_step_says_so_and_a_failed_look_ahead_does_not(client, cfg, monkeypatch):
    """Somebody pressed › and is waiting, so a failed step says what went
    wrong. Looking ahead is nobody's request: it fails quietly, and leaves the
    group still to browse for the step it was ahead of (#659)."""
    from harmonist import mb_lookup

    d, _ = _album_in_a_group(cfg, monkeypatch, pressings=("rel-uk", "rel-jp"))
    aid = _id_for(cfg, d)
    page = client.get(f"/album/{aid}/artwork").text

    def down(group):
        raise mb_lookup.MBError("MusicBrainz is down")

    monkeypatch.setattr(mb_lookup, "browse_release_group_editions", down)

    stepped = _step(client, aid, page, "step")
    assert "look at the album" in stepped and "MusicBrainz is down" in stepped

    ahead = _step(client, aid, page, "ahead")
    assert "MusicBrainz is down" not in ahead
    assert 'name="more" value="step"' in ahead and 'name="browsed"' not in ahead


def test_an_album_with_no_images_of_its_own_can_look_at_other_releases(client, cfg, monkeypatch):
    """Where this release lists nothing is where another's sleeve matters most
    (#659). The picker offers the step on its own, and the image it finds is
    served like any other — while an id no listing names is not."""
    from harmonist import cover_art

    d, _ = _album_in_a_group(cfg, monkeypatch, own=False)
    monkeypatch.setattr(cover_art, "fetch_bytes", lambda url, **kw: (_png(9), "image/png"))
    aid = _id_for(cfg, d)
    page = client.get(f"/album/{aid}/artwork").text
    assert _slides(page) == []
    assert "Check other releases ›" in page

    stepped = _step(client, aid, page, "step")

    assert len(_slides(stepped)) == 1
    assert client.get(f"/artwork/candidate/{aid}/77").status_code == 200
    assert client.get(f"/artwork/candidate/{aid}/88").status_code == 404


def _look_ahead(client, html: str) -> str | None:
    """Follow the empty picker's own look at the group's other releases
    (#946), as its `load` trigger sends it, or None if it has none."""
    import html as html_mod
    import re

    found = re.search(r'hx-get="([^"]*more=ahead[^"]*)"\s+hx-trigger="load"', html)
    return client.get(html_mod.unescape(found.group(1))).text if found else None


def _said(html: str) -> str:
    """The empty picker's caption, as one line: the panel's, or the slide's
    where the album's own images are offered beside it (#1012)."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    found = soup.select_one(".art-pick__none") or next(
        (
            slide
            for slide in soup.select(".art-pick__slide[data-front]")
            if slide.select_one('input[name="candidate"][value=""]')
        ),
        None,
    )
    return " ".join(found.get_text(" ").split()) if found else ""


def test_with_nothing_from_the_archive_the_album_offers_its_own_images(client, cfg, monkeypatch):
    """Where the archive has nothing (#946), the album's own images are still
    there to choose (#1012). The answer is a slide where the archive's images
    would be, and the picker opens on it as it would on them, with nothing to
    Use; ‹ reaches the album's own."""
    import re

    from harmonist import images

    d, _ = _album_in_a_group(cfg, monkeypatch, own=False, covers=(_png(1), _png(2)))
    aid = _id_for(cfg, d)

    page = client.get(f"/album/{aid}/artwork").text

    assert _said(page).startswith("No images for this release or its release group")
    assert len(_slides(page, own=True)) == 2
    assert re.search(r'name="candidate" value=""\s+id="[^"]*"\s+class="[^"]*"\s+checked', page)
    assert "-none:checked) :is(.art-pick__use, .art-row__slot) { display: none; }" in page

    chosen = _pick(client, aid, page, row=0, candidate=images.digest(_png(2)))
    assert "Apply artwork" in chosen


def test_an_empty_picker_says_the_archive_has_nothing_once_it_has_asked(client, cfg, monkeypatch):
    """A picker the archive has nothing for says so (#946) — but only once the
    release's listing and its group's have been asked: before then, an empty
    picker is a question still open, not an answer."""
    d, _ = _album_in_a_group(cfg, monkeypatch, own=False, listed=False)
    aid = _id_for(cfg, d)

    before = client.get(f"/album/{aid}/artwork").text
    assert "Check other releases ›" in before and "?check=1" in before
    assert _said(before) == ""

    checked = client.get(f"/album/{aid}/artwork?check=1").text
    assert _slides(checked) == []
    assert _said(checked).startswith("No images for this release or its release group")


def test_an_empty_picker_looks_at_the_other_releases_itself(client, cfg, monkeypatch):
    """With nothing of its own to show, the picker is already at its last
    image, which is where the carousel lists the next release (#659): it does
    so on arriving, rather than offering a press that is the only thing to do
    (#946)."""
    from harmonist import cover_art

    d, asked = _album_in_a_group(cfg, monkeypatch, own=False)
    monkeypatch.setattr(cover_art, "fetch_bytes", lambda url, **kw: (_png(9), "image/png"))
    aid = _id_for(cfg, d)

    looked = _look_ahead(client, client.get(f"/album/{aid}/artwork").text)

    assert looked is not None and len(_slides(looked)) == 1
    assert ("browse", "rg-g") in asked


def test_a_front_found_on_another_release_asks_the_archive_again(client, cfg, monkeypatch):
    """The stored answer says neither this release nor its group has a front,
    and it is fresh, so opening the page asks nothing. The empty picker's look
    then lists a pressing that has one (#974). MusicBrainz gives a group the
    front of one of its releases, so the stored answer is out of date: the page
    asks the archive again, with the group, rather than offering the pressing's
    image in the picker while the plan beside it adds nothing to an album that
    has no artwork at all."""
    from harmonist import caa_cache, cover_art
    from test.test_artwork import png_bytes

    d, _ = _album_in_a_group(cfg, monkeypatch, own=False, covers=(None,))
    groups_front = png_bytes(300, 300)
    checks: list[tuple[str, str | None]] = []

    def check_front(mbid, *, release_group_mbid=None, **kw):
        checks.append((mbid, release_group_mbid))
        cover_art.cache_image(mbid, groups_front, "image/png")
        return activity_store.CachedCoverArt(
            fetched_at=datetime.now(UTC),
            image_url="https://coverartarchive.org/release/rel-uk/77.png",
            width=300,
            height=300,
            length=len(groups_front),
            mime="image/png",
            source="release-group",
        )

    monkeypatch.setattr(cover_art, "check_front", check_front)
    aid = _id_for(cfg, d)
    page = client.get(f"/album/{aid}/artwork").text
    assert checks == [] and "Apply artwork" not in page

    looked = _look_ahead(client, page)

    assert looked is not None
    # The pressing the look found is offered, as before…
    assert any("Another release" in s for s in _slides(looked))
    # …and what it found sent the archive check back, with the group.
    assert checks == [("rel-this", "rg-g")]
    answer = caa_cache.stored("rel-this")
    assert answer is not None and answer.from_release_group
    assert "Apply artwork" in looked


def test_each_listing_newer_than_the_answer_is_asked_about_once(client, cfg, monkeypatch):
    """The archive can still say the group has no front just after a release
    has gained one (#974). Asking again settles the listing that prompted it,
    since the new answer is newer, so the page doesn't go on asking: only a
    pressing listed after that answer asks once more."""
    d, asked = _album_in_a_group(
        cfg, monkeypatch, own=False, covers=(None,), pressings=("rel-uk", "rel-jp")
    )
    aid = _id_for(cfg, d)
    check = f"/album/{aid}/artwork?check=1"

    looked = _look_ahead(client, client.get(f"/album/{aid}/artwork").text)
    assert looked is not None
    assert asked.count(("front", "rel-this")) == 1
    assert check not in looked and check not in client.get(f"/album/{aid}/artwork").text

    ahead = _step(client, aid, looked, "ahead")
    assert ("release", "rel-jp") in asked
    assert asked.count(("front", "rel-this")) == 2
    assert check not in ahead and check not in client.get(f"/album/{aid}/artwork").text


def test_a_failed_check_after_a_newer_listing_is_sent_again(client, cfg, monkeypatch):
    """A check that fails leaves the answer older than the listing that
    contradicted it (#974), so it stays due: the response to the failure
    doesn't send it again, and the next render of the section does."""
    from harmonist import cover_art

    d, _ = _album_in_a_group(cfg, monkeypatch, own=False, covers=(None,))
    attempts: list[str] = []

    def down(mbid, **kw):
        attempts.append(mbid)
        raise cover_art.CoverArtError("the archive is down")

    monkeypatch.setattr(cover_art, "check_front", down)
    aid = _id_for(cfg, d)
    check = f"/album/{aid}/artwork?check=1"

    looked = _look_ahead(client, client.get(f"/album/{aid}/artwork").text)
    assert looked is not None and attempts == ["rel-this"]
    assert check not in looked

    assert check in client.get(f"/album/{aid}/artwork").text
    client.get(check)
    assert attempts == ["rel-this", "rel-this"]


def test_an_empty_picker_stays_when_no_other_release_has_images(client, cfg, monkeypatch):
    """A look at the other releases that finds nothing is an answer, and the
    panel stays to give it, rather than vanishing from under the reader (#946).
    It looks once: neither its answer nor a failure asks again."""
    from harmonist import mb_lookup

    d, _ = _album_in_a_group(cfg, monkeypatch, own=False, pressings=())
    aid = _id_for(cfg, d)
    page = client.get(f"/album/{aid}/artwork").text

    looked = _look_ahead(client, page)

    assert looked is not None and _slides(looked) == []
    assert _said(looked) == "No images for any release of this album"
    assert _look_ahead(client, looked) is None

    def down(group):
        raise mb_lookup.MBError("MusicBrainz is down")

    monkeypatch.setattr(mb_lookup, "browse_release_group_editions", down)
    failed = _look_ahead(client, page)
    assert failed is not None and "MusicBrainz is down" not in failed
    assert _look_ahead(client, failed) is None
    assert "Check other releases ›" in failed


def test_a_listed_image_is_measured_once_the_first_time_it_is_shown(client, cfg, monkeypatch):
    """An image's size, type and weight are what a choice is weighed by, so
    the picker shows them for every image — measured off the original's first
    bytes the first time the image is shown, and kept (#659)."""
    from harmonist import cover_art
    from test.test_artwork import png_bytes

    d, _ = _album_in_a_group(cfg, monkeypatch)
    original = png_bytes(1200, 1200)
    asked: list[str] = []

    def head(url, **kw):
        asked.append(url)
        return original[:1024], 2 * 1024 * 1024, "image/png"

    monkeypatch.setattr(cover_art, "fetch_head", head)
    aid = _id_for(cfg, d)
    facts = f'hx-get="/artwork/candidate/{aid}/5/facts"'
    page = client.get(f"/album/{aid}/artwork").text
    assert facts in page and asked == []  # rendering asks nothing

    measured = client.get(f"/artwork/candidate/{aid}/5/facts").text
    again = client.get(f"/artwork/candidate/{aid}/5/facts").text

    assert "1200×1200 · PNG · 2.0 MB" in measured and measured == again
    assert asked == ["https://coverartarchive.org/release/rel-this/5.png"]
    page = client.get(f"/album/{aid}/artwork").text
    assert facts not in page and "1200×1200 · PNG · 2.0 MB" in _slides(page)[0]
    assert client.get(f"/artwork/candidate/{aid}/88/facts").status_code == 404


def test_the_releases_own_front_is_described_by_the_archive_check(client, cfg, monkeypatch):
    """The check measured the release's front already: the picker says so
    from that, without asking again (#659)."""
    d, _ = _album_in_a_group(cfg, monkeypatch)
    activity_store.store_cover_art(
        "rel-this",
        activity_store.CachedCoverArt(
            fetched_at=datetime.now(UTC),
            image_url="https://coverartarchive.org/release/rel-this/5.png",
            width=500,
            height=500,
            length=80 * 1024,
            mime="image/jpeg",
        ),
    )
    aid = _id_for(cfg, d)

    page = client.get(f"/album/{aid}/artwork").text

    assert "500×500 · JPEG · 80 KB" in _slides(page)[0]
    assert f"/artwork/candidate/{aid}/5/facts" not in page


@pytest.mark.parametrize(("length", "marked"), [(20_000_001, True), (20_000_000, False)])
def test_a_measured_image_over_the_size_limit_is_marked_in_the_picker(
    client, cfg, monkeypatch, length, marked
):
    """The picker says an image is over the image size limit before anyone
    picks it (#888), off the measurement alone: its facts line as measured,
    and every render after. The limit itself is not over it."""
    from harmonist import cover_art
    from test.test_artwork import png_bytes

    d, _ = _album_in_a_group(cfg, monkeypatch)
    head = png_bytes(4000, 4000)[:1024]
    monkeypatch.setattr(cover_art, "fetch_head", lambda url, **kw: (head, length, "image/png"))
    aid = _id_for(cfg, d)

    measured = client.get(f"/artwork/candidate/{aid}/5/facts").text
    slide = _slides(client.get(f"/album/{aid}/artwork").text)[0]

    assert "4000×4000 · PNG · 19.1 MB" in measured and "4000×4000 · PNG · 19.1 MB" in slide
    assert ("over image size limit" in measured) is marked
    assert ("over image size limit" in slide) is marked


def test_the_releases_own_front_over_the_size_limit_is_marked(client, cfg, monkeypatch):
    """…and off the archive check's measurement of the release's front, which
    the picker describes without measuring again (#888)."""
    d, _ = _album_in_a_group(cfg, monkeypatch)
    activity_store.store_cover_art(
        "rel-this",
        activity_store.CachedCoverArt(
            fetched_at=datetime.now(UTC),
            image_url="https://coverartarchive.org/release/rel-this/5.png",
            width=6000,
            height=6000,
            length=34_000_000,
            mime="image/jpeg",
        ),
    )
    aid = _id_for(cfg, d)

    slide = _slides(client.get(f"/album/{aid}/artwork").text)[0]

    assert "6000×6000 · JPEG · 32.4 MB" in slide and "over image size limit" in slide


def test_an_image_that_cannot_be_measured_leaves_the_line_empty(client, cfg, monkeypatch):
    """Nobody pressed anything: an archive that can't be reached leaves the
    facts line empty and stores nothing, so the next showing asks again."""
    from harmonist import cover_art

    d, _ = _album_in_a_group(cfg, monkeypatch)

    def down(url, **kw):
        raise cover_art.CoverArtError("the archive is down")

    monkeypatch.setattr(cover_art, "fetch_head", down)
    aid = _id_for(cfg, d)

    r = client.get(f"/artwork/candidate/{aid}/5/facts")

    assert r.status_code == 200 and r.text == '<span class="art-row__meta"></span>'
    assert f'hx-get="/artwork/candidate/{aid}/5/facts"' in client.get(f"/album/{aid}/artwork").text


def test_an_offered_images_full_size_view_fetches_its_original_once(client, cfg, monkeypatch):
    """Opening an offered image's full-size view fetches its original —
    someone asked to look at it — and keeps it: looking twice, or pressing
    Use after looking, fetches nothing more, and the picker describes it from
    the original from then on (#659). Only an image a listing names."""
    from harmonist import cover_art
    from test.test_artwork import png_bytes

    d, _ = _album_in_a_group(cfg, monkeypatch)
    original = png_bytes(700, 700)
    asked: list[str] = []

    def fetch(url, **kw):
        asked.append(url)
        return original, "image/png"

    monkeypatch.setattr(cover_art, "fetch_bytes", fetch)
    aid = _id_for(cfg, d)
    page = client.get(f"/album/{aid}/artwork").text
    assert f"/artwork/candidate/{aid}/5/original" in page and asked == []

    first = client.get(f"/artwork/candidate/{aid}/5/original")
    second = client.get(f"/artwork/candidate/{aid}/5/original")

    assert first.content == second.content == original
    assert asked == ["https://coverartarchive.org/release/rel-this/5.png"]
    assert "700×700 · PNG" in _slides(client.get(f"/album/{aid}/artwork").text)[0]
    assert client.get(f"/artwork/candidate/{aid}/88/original").status_code == 404


_BORROW_MBID = "rel-borrow"
_OWN_URL = f"https://coverartarchive.org/release/{_BORROW_MBID}/2.png"


def _borrowing_album(cfg) -> tuple[Path, bytes]:
    """A tagged album whose release has no front of its own (#663): its tracks
    carry a 900px image of their own, and the archive lists one front for the
    release GROUP, `9`, whose original is in hand. Returns the album and that
    image."""
    from harmonist import cover_art, mb_cache
    from test.test_artwork import png_bytes

    mine = png_bytes(900, 900) + b"\x01"
    theirs = png_bytes(300, 300) + b"\x02"
    d = _release_backed_album_with_art(
        cfg, "Borrow", _BORROW_MBID, covers=[mine, mine], folder=None
    )
    activity_store.store_release(
        _BORROW_MBID,
        mb_cache._key(mb_lookup.RELEASE_INCLUDES),
        {"id": _BORROW_MBID, "release-group": {"id": "rg-b"}},
    )
    activity_store.store_cover_art(
        _BORROW_MBID, activity_store.CachedCoverArt(fetched_at=datetime.now(UTC))
    )
    _listed(_BORROW_MBID)  # the release lists nothing
    _listed(
        "rg-b",
        ("9", "https://coverartarchive.org/release/elsewhere/9.png", True),
        kind="release-group",
    )
    cover_art.cache_image("image-9", theirs, "image/png")
    return d, theirs


def _apply_shown(client, aid: str, html: str) -> None:
    """Press Apply artwork on the section `html` is."""
    client.post(
        f"/album/{aid}/artwork/update",
        data={"plan": _form_value(html, "plan"), "use": _carried_use(html)},
    )
    finish_writes(client.app)


def _gains_its_own_front(own: bytes) -> None:
    """The release gets a front of its own on the archive, and the page's
    check has fetched it — smaller than anything the album has."""
    from harmonist import cover_art

    _listed(_BORROW_MBID, ("2", _OWN_URL, True))
    activity_store.store_cover_art(
        _BORROW_MBID,
        activity_store.CachedCoverArt(
            fetched_at=datetime.now(UTC),
            image_url=_OWN_URL,
            width=200,
            height=200,
            mime="image/png",
            source="release",
        ),
    )
    cover_art.cache_image(_BORROW_MBID, own, "image/png")


def test_applying_the_groups_cover_records_it_as_a_stand_in(client, cfg):
    """The release has no front of its own, so the group's is a stand-in, and
    the album says so (#663) — the one thing about the image its bytes can't."""
    from harmonist import images
    from harmonist.models import BorrowedArtwork

    d, theirs = _borrowing_album(cfg)
    aid = _id_for(cfg, d)

    _apply_shown(client, aid, _pick(client, aid, client.get(f"/album/{aid}/artwork").text))

    assert sc.read(d).borrowed_artwork == (
        BorrowedArtwork(
            digest=images.digest(theirs),
            source="release-group",
            source_mbid="rg-b",
            release=_BORROW_MBID,
            image_id="9",
        ),
    )
    assert "borrowed from the release group" in client.get(f"/album/{aid}/artwork").text


def test_the_groups_cover_chosen_over_the_releases_own_is_not_a_stand_in(client, cfg):
    """With a front of its own on the archive, taking the group's is a choice,
    and a choice is never offered back (#663)."""
    d, _ = _borrowing_album(cfg)
    _listed(_BORROW_MBID, ("1", f"https://coverartarchive.org/release/{_BORROW_MBID}/1.png", True))
    aid = _id_for(cfg, d)
    page = client.get(f"/album/{aid}/artwork").text

    _apply_shown(client, aid, _pick(client, aid, page, candidate="9"))

    assert sc.read(d).borrowed_artwork == ()
    assert "borrowed from" not in client.get(f"/album/{aid}/artwork").text


def test_a_stand_in_gives_way_to_the_releases_own_front(client, cfg):
    """Once the release has a front of its own, the rows still carrying the
    stand-in take it, though it is smaller than anything the album has — it is
    this release's cover, and the stand-in only ever held its place (#663).
    Applying it clears the record."""
    from harmonist import formats, images
    from test.test_artwork import png_bytes

    d, _ = _borrowing_album(cfg)
    aid = _id_for(cfg, d)
    _apply_shown(client, aid, _pick(client, aid, client.get(f"/album/{aid}/artwork").text))
    own = png_bytes(200, 200) + b"\x03"
    _gains_its_own_front(own)

    page = client.get(f"/album/{aid}/artwork").text

    assert "Apply artwork" in page
    assert f"/artwork/image/{aid}/{images.digest(own)}" in page
    _apply_shown(client, aid, page)
    for track in ("01 Track.m4a", "02 Track.m4a"):
        art = formats.read_cover(d / track)
        assert art is not None and art[0] == own
    assert sc.read(d).borrowed_artwork == ()


def test_a_stand_in_sends_the_page_for_the_releases_own_front_however_small(client, cfg):
    """The archive check downloads a front only when it beats what the album
    has — but over a stand-in it wins whatever it measures, so it has to be in
    hand: the page is sent to fetch it (#663)."""
    d, _ = _borrowing_album(cfg)
    aid = _id_for(cfg, d)
    _apply_shown(client, aid, _pick(client, aid, client.get(f"/album/{aid}/artwork").text))
    _listed(_BORROW_MBID, ("2", _OWN_URL, True))
    activity_store.store_cover_art(
        _BORROW_MBID,
        activity_store.CachedCoverArt(
            fetched_at=datetime.now(UTC), image_url=_OWN_URL, width=200, height=200
        ),
    )

    page = client.get(f"/album/{aid}/artwork").text

    assert f'hx-get="/album/{aid}/artwork?check=1' in page


@pytest.mark.parametrize("front", ["group", "absent", "different"])
def test_checking_a_stand_in_that_stays_put_never_reserves_the_album(client, cfg, front):
    """Even a short reservation can turn a concurrent Apply artwork away (#1223)."""
    d, theirs = _borrowing_album(cfg)
    aid = _id_for(cfg, d)
    _apply_shown(client, aid, _pick(client, aid, client.get(f"/album/{aid}/artwork").text))
    if front == "different":
        _gains_its_own_front(_png(3))
    elif front == "group":
        from harmonist import cover_art

        cover_art.cache_image(_BORROW_MBID, theirs, "image/png")
        activity_store.store_cover_art(
            _BORROW_MBID,
            activity_store.CachedCoverArt(
                fetched_at=datetime.now(UTC), image_url=_OWN_URL, source="release-group"
            ),
        )

    writes = client.app.state.scan_runner.jobs.writes
    before = writes.ended()
    page = client.get(f"/album/{aid}/artwork", params={"check": "1"})

    assert "borrowed from the release group" in page.text
    assert writes.ended() == before


def test_a_stand_in_that_turns_out_to_be_the_releases_own_is_cleared(client, cfg, monkeypatch):
    """The release's new front can be the very image that stood in for it —
    the group's front was its own all along. Then nothing was borrowed: the
    page's archive check clears the record, and the album's History says so,
    once (#663)."""
    from harmonist import cover_art

    d, theirs = _borrowing_album(cfg)
    aid = _id_for(cfg, d)
    _apply_shown(client, aid, _pick(client, aid, client.get(f"/album/{aid}/artwork").text))
    assert "borrowed from the release group" in client.get(f"/album/{aid}/artwork").text
    _gains_its_own_front(theirs)
    # The archive answers what is stored; nothing here may reach it.
    monkeypatch.setattr(cover_art, "check_front", lambda *a, **kw: pytest.fail("asked"))
    monkeypatch.setattr(cover_art, "fetch_listing", lambda *a, **kw: pytest.fail("listed"))

    writes = client.app.state.scan_runner.jobs.writes
    before = writes.ended()
    page = client.get(f"/album/{aid}/artwork", params={"check": "1"}).text
    client.get(f"/album/{aid}/artwork", params={"check": "1"})

    assert writes.ended() == before + 1
    assert sc.read(d).borrowed_artwork == ()
    assert "borrowed from" not in page
    assert "Apply artwork" not in page
    said = [e.message for e in activity.recent(50) if "previously borrowed" in e.message]
    assert said == ["Artwork was previously borrowed, but now updated to match the release's own"]


def test_keeping_a_stand_in_is_the_users_to_say(client, cfg):
    """The release's own front is a suggestion like any other: the row's ×
    keeps the stand-in, and the record stays, so it is still said (#663)."""
    from test.test_artwork import png_bytes

    d, _ = _borrowing_album(cfg)
    aid = _id_for(cfg, d)
    _apply_shown(client, aid, _pick(client, aid, client.get(f"/album/{aid}/artwork").text))
    _gains_its_own_front(png_bytes(200, 200) + b"\x03")
    page = client.get(f"/album/{aid}/artwork").text
    row = re.search(r'name="drop" value="([^"]*)"', page)
    assert row

    kept = client.get(
        f"/album/{aid}/artwork", params={"use": _carried_use(page), "drop": row.group(1)}
    ).text

    assert "Apply artwork" not in kept
    assert "borrowed from the release group" in kept


def test_a_replaced_front_gives_way_on_the_album_page(client, cfg):
    """The album carries what was the release's front until an editor replaced
    it (#886): the page offers the front now, though it is smaller, and the
    row says why."""
    from harmonist import formats, images
    from test.test_artwork import png_bytes

    old = png_bytes(900, 900) + b"\x01"
    new = png_bytes(200, 200) + b"\x03"
    d = _release_backed_album_with_art(
        cfg, "Replaced", _BORROW_MBID, covers=[old, old], folder=None
    )
    aid = _id_for(cfg, d)
    _gains_its_own_front(new)
    assert "no longer the archive's front" not in client.get(f"/album/{aid}/artwork").text
    answer = activity_store.cached_cover_art(_BORROW_MBID)
    assert answer is not None
    activity_store.store_cover_art(
        _BORROW_MBID,
        replace(
            answer,
            replaced=activity_store.ReplacedFront(
                f"https://coverartarchive.org/release/{_BORROW_MBID}/1.png", images.digest(old)
            ),
        ),
    )

    page = client.get(f"/album/{aid}/artwork").text

    assert "no longer the archive's front" in page
    _apply_shown(client, aid, page)
    for track in ("01 Track.m4a", "02 Track.m4a"):
        art = formats.read_cover(d / track)
        assert art is not None and art[0] == new


def test_a_replaced_front_sends_the_page_for_its_successor_however_small(client, cfg):
    """As for a stand-in: the successor wins whatever it measures, so the page
    fetches it (#886)."""
    from harmonist import images
    from test.test_artwork import png_bytes

    old = png_bytes(900, 900) + b"\x01"
    d = _release_backed_album_with_art(
        cfg, "Replaced", _BORROW_MBID, covers=[old, old], folder=None
    )
    aid = _id_for(cfg, d)
    _listed(_BORROW_MBID, ("2", _OWN_URL, True))
    smaller = activity_store.CachedCoverArt(
        fetched_at=datetime.now(UTC), image_url=_OWN_URL, width=200, height=200
    )
    activity_store.store_cover_art(_BORROW_MBID, smaller)
    assert f'hx-get="/album/{aid}/artwork?check=1' not in client.get(f"/album/{aid}/artwork").text

    activity_store.store_cover_art(
        _BORROW_MBID,
        replace(
            smaller,
            replaced=activity_store.ReplacedFront(
                f"https://coverartarchive.org/release/{_BORROW_MBID}/1.png", images.digest(old)
            ),
        ),
    )

    page = client.get(f"/album/{aid}/artwork").text

    assert f'hx-get="/album/{aid}/artwork?check=1' in page


def test_a_rematch_lapses_a_stand_in(client, cfg):
    """A stand-in is for one release: matched to another, the album's record
    says nothing about it (#663)."""
    d, _ = _borrowing_album(cfg)
    aid = _id_for(cfg, d)
    _apply_shown(client, aid, _pick(client, aid, client.get(f"/album/{aid}/artwork").text))
    record = sc.read(d)
    assert record is not None and record.borrowed_artwork  # there is one to lapse
    sc.write(
        d,
        replace(
            record,
            borrowed_artwork=tuple(
                replace(b, release="rel-some-other") for b in record.borrowed_artwork
            ),
        ),
    )

    assert "borrowed from" not in client.get(f"/album/{_id_for(cfg, d)}/artwork").text


def _carried_artwork(html: str, album_id: str) -> dict[str, str]:
    """The artwork fields the combined **Apply updates** control would submit.

    They live in the element the Artwork section owns and re-renders, rather
    than in the form's own markup, so that choosing an image or a late archive
    answer updates what the press carries (#488). Read the way HTMX reads them:
    by the selector the form includes.
    """
    import re

    # `\s+` rather than a space: the inputs are wrapped across lines like the
    # rest of the markup, and a regex that only matched one of them would report
    # a field missing that is on the wire.
    return {
        m.group(1): m.group(2)
        for m in re.finditer(
            rf'class="apply-art-{album_id}"\s+name="([a-z_]+)"\s+value="([^"]*)"', html
        )
    }


def test_apply_updates_applies_the_image_the_user_chose(client, cfg, monkeypatch):
    """Choosing the archive's image re-draws the section, and the combined
    control must then apply THAT plan (#488).

    It carried a fingerprint captured when the page was drawn, which still
    described the ordinary plan — so the press wrote the album's own image over
    the one the user had just chosen and been shown, with nothing on either half
    of the page saying so.
    """
    from harmonist import formats
    from test.test_artwork import png_bytes

    mine = png_bytes(900, 900) + b"\x01"
    theirs = png_bytes(300, 300) + b"\x02"
    d = _archive_candidate(
        cfg, "ChosenUpdate", "rel-chosen-update", image=theirs, covers=[mine, mine], folder=mine
    )
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda mbid: _release_for_match(mbid, n_tracks=2)
    )
    aid = _id_for(cfg, d)
    page = client.get(f"/library/{aid}/compare").text
    assert "Apply updates" in page
    # Drawn against the ordinary plan: the album's own image wins on size.
    assert _carried_artwork(page, aid)["use"] == ""

    # The tracks, then the folder cover: a row each (#659).
    tracks = _pick(client, aid, client.get(f"/album/{aid}/artwork").text, row=0)
    chosen = _pick(client, aid, tracks, row=1)
    carried = _carried_artwork(chosen, aid)

    assert carried["use"] == _carried_use(chosen) != "", (
        "the choice must reach the combined control"
    )
    r = client.post(
        f"/retag/{aid}",
        data={
            "art_plan": carried["art_plan"],
            "artwork_scope": carried["artwork_scope"],
            "use": carried["use"],
            "include_artwork": "true",
        },
    )
    finish_writes(client.app)

    assert "Re-tagged" in finished_message()
    assert "changed after the page showed it" not in finished_message()
    # The smaller image the user chose, everywhere the preview said it would go.
    assert r.status_code == 200
    assert (d / "cover.png").read_bytes() == theirs
    for track in ("01 Track.m4a", "02 Track.m4a"):
        art = formats.read_cover(d / track)
        assert art is not None and art[0] == theirs


def test_a_musicbrainz_refresh_keeps_the_artwork_half_of_apply_updates(client, cfg, monkeypatch):
    """A refresh re-draws the update finding from a fresher payload, and used to
    take the artwork half of the combined control with it (#488).

    The checkbox and every field the endpoint reads vanished, so the press that
    followed ran at the endpoint's defaults — artwork included, additions only,
    against no reviewed plan — which is a different action from the one the page
    was still showing.
    """
    d = _release_backed_album_with_art(
        cfg, "Refreshed", "rel-refreshed", covers=[_png(1), None], folder=_png(2)
    )
    monkeypatch.setattr(
        "harmonist.mb_lookup.fetch_release", lambda mbid: _release_for_match(mbid, n_tracks=2)
    )
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)
    aid = _id_for(cfg, d)

    refreshed = client.get(f"/library/{aid}/compare?check=1").text

    assert f'hx-include=".apply-art-{aid}, #include-artwork-{aid}"' in refreshed
    # The checkbox belongs to the stable page. A refresh reaches it without
    # replacing it; the browser test checks that exclusion survives.
    initial = client.get(f"/album/{aid}").text
    assert 'name="include_artwork" value="true"' in initial


def test_apply_artwork_names_the_images_it_could_not_keep(client, cfg, tmp_path):
    """No kept copy, no replacement (#470) — and the album's Activity says which
    files were left alone and why, since the remedy (make room in the artwork
    store) is not something the page itself shows."""
    from harmonist import artwork_store

    # The album's own image beats its folder cover, so the cover is what gets
    # replaced — the one replacement the section proposes by itself since #479.
    small = _png(1)
    big = _png_sized(2, 900)
    d = _album_with_art(cfg, "NoRoom", covers=[big, big], folder=small)
    aid = _id_for(cfg, d)
    artwork_store.configure(tmp_path / "artwork", max_bytes=0)

    shown = _form_value(client.get(f"/album/{aid}/artwork").text, "plan")
    client.post(f"/album/{aid}/artwork/update", data={"plan": shown})
    finish_writes(client.app)

    assert (d / "cover.jpg").read_bytes() == small  # left exactly as it was
    notes = [e for e in activity.recent(20) if "could not be kept" in e.message]
    assert notes and "cover.jpg" in notes[0].message, [e.message for e in notes]
    assert notes[0].album_label == "NoRoom"  # the warning is named too (#658)


def test_history_offers_undo_for_artwork_a_change_added(client, cfg):
    """An addition used to have no Undo: the button was drawn only where the
    change had replaced something. Now the row for artwork a change ADDED offers
    one, and pressing it takes the images back off — the artless track's, and
    the folder cover the change created (#471)."""
    import re

    from harmonist import formats

    client.app.state.cfg.tagging.folder_cover = artwork.FolderCoverPolicy.IF_MISSING
    art = _png(1)
    d = _album_with_art(cfg, "Added", covers=[art, None])
    aid = _id_for(cfg, d)
    shown = _form_value(client.get(f"/album/{aid}/artwork").text, "plan")
    client.post(f"/album/{aid}/artwork/update", data={"plan": shown})
    finish_writes(client.app)
    assert formats.read_cover(d / "02 Track.m4a") is not None
    assert (d / "cover.png").exists()

    page = client.get(f"/album/{_id_for(cfg, d)}").text
    undo = re.search(
        r'hx-post="/artwork/restore/[^"]+"\s+hx-vals=\'\{"event_id": "(\d+)"\}\'', page
    )
    assert undo, "no artwork Undo offered for a change that only added images"

    r = client.post(f"/artwork/restore/{_id_for(cfg, d)}", data={"event_id": undo.group(1)})
    assert r.status_code == 200
    finish_writes(client.app)

    assert "Artwork restored" in finished_message()
    assert "taken back off" in finished_message()
    assert formats.read_cover(d / "02 Track.m4a") is None
    assert not (d / "cover.png").exists()
    track1 = formats.read_cover(d / "01 Track.m4a")
    assert track1 is not None and track1[0] == art


def test_history_offers_undo_for_a_cover_renamed_to_match_its_image(client, cfg):
    """A rename that kept its image has no Artwork row in History, only its
    File name, so the Undo sits there (#907). Pressing it puts the old name
    back."""
    import re

    art = _png(1)
    d = _album_with_art(cfg, "Renamed", covers=[art], folder=art)  # PNG as cover.jpg
    aid = _id_for(cfg, d)
    shown = _form_value(client.get(f"/album/{aid}/artwork").text, "plan")
    client.post(f"/album/{aid}/artwork/update", data={"plan": shown})
    finish_writes(client.app)
    assert (d / "cover.png").read_bytes() == art and not (d / "cover.jpg").exists()

    page = client.get(f"/album/{_id_for(cfg, d)}").text
    undo = re.search(
        r'hx-post="/artwork/restore/[^"]+"\s+hx-vals=\'\{"event_id": "(\d+)"\}\'', page
    )
    assert undo, "no artwork Undo offered for a rename"

    r = client.post(f"/artwork/restore/{_id_for(cfg, d)}", data={"event_id": undo.group(1)})
    assert r.status_code == 200
    finish_writes(client.app)

    assert "Artwork restored" in finished_message()
    assert (d / "cover.jpg").read_bytes() == art and not (d / "cover.png").exists()


def test_an_addition_offers_no_undo_when_the_store_can_keep_nothing(client, cfg):
    """Undoing an addition REMOVES an image, and Harmonist never destroys an
    image it cannot put back (#470) — so with the store switched off that Undo
    is refused on press.

    It was offered anyway (#493): an addition needs nothing FROM the store, so
    the availability check had nothing to look for and said yes. Availability
    and execution disagreed, which is the one thing this check exists to stop.
    """
    import re

    from harmonist import artwork_store

    d = _album_with_art(cfg, "AddedNoRoom", covers=[_png(1), None])
    aid = _id_for(cfg, d)
    shown = _form_value(client.get(f"/album/{aid}/artwork").text, "plan")
    client.post(f"/album/{aid}/artwork/update", data={"plan": shown})
    finish_writes(client.app)
    # Switched off: nothing can be kept, so nothing may be destroyed.
    artwork_store.configure(artwork_store._root, max_bytes=0)

    page = client.get(f"/album/{_id_for(cfg, d)}").text

    assert not re.search(r'hx-post="/artwork/restore/', page), (
        "offered an Undo the store cannot carry out"
    )


def test_undoing_artwork_is_recorded_against_the_album(client, cfg):
    """A restore is Harmonist writing to the user's files, so it belongs in that
    album's own History (#493, #260).

    It was audited without an album id, which the feed's mirror drops and the
    album page can never find — so the one record of an Undo having happened was
    invisible exactly where someone would look for it.
    """
    import re

    from harmonist import activity_store

    d = _album_with_art(cfg, "Recorded", covers=[_png(1), None])
    aid = _id_for(cfg, d)
    shown = _form_value(client.get(f"/album/{aid}/artwork").text, "plan")
    client.post(f"/album/{aid}/artwork/update", data={"plan": shown})
    finish_writes(client.app)
    page = client.get(f"/album/{_id_for(cfg, d)}").text
    undo = re.search(
        r'hx-post="/artwork/restore/[^"]+"\s+hx-vals=\'\{"event_id": "(\d+)"\}\'', page
    )
    assert undo, "no artwork Undo to press"
    album_id = _id_for(cfg, d)

    client.post(f"/artwork/restore/{album_id}", data={"event_id": undo.group(1)})
    finish_writes(client.app)

    messages = [e.message for e in activity_store.album_history(album_id)]
    assert any(m.startswith("artwork.restore") for m in messages), messages


def _png_sized(seed: int, size: int) -> bytes:
    from test.test_artwork import png_bytes

    return png_bytes(size, size) + bytes([seed])


def test_the_archive_check_downloads_any_cover_for_an_album_with_no_art(client, cfg, monkeypatch):
    """A preview of an addition has to show the picture it adds (#469). The
    check downloads only an image wider than the album's widest — and an album
    with no image has no width, so it used to download nothing."""
    d = _release_backed_album_with_art(cfg, "Artless", "rel-artless", covers=[None, None])
    seen: list[int | None] = []

    async def front(mbid, **kw):
        seen.append(kw.get("keep_if_wider_than"))

    monkeypatch.setattr(client.app.state.cover_archive, "front", front)

    client.get(f"/album/{_id_for(cfg, d)}/artwork?check=1")

    assert seen == [-1]


@pytest.mark.parametrize("source", ["sine.m4a", "sine-aac.m4a"], ids=["alac", "aac"])
def test_the_archive_check_downloads_a_front_that_could_embiggen_the_tracks(
    client, cfg, monkeypatch, source
):
    """With no folder cover, a larger front can replace the tracks' own image
    (#872), so the page's check has to download one to propose it: a plan
    proposes only an image in the cache. The page used to work out its
    threshold without the audio's facts, and downloaded nothing, so the
    proposal never appeared."""
    client.app.state.cfg.tagging.folder_cover = artwork.FolderCoverPolicy.NEVER
    small = _png_sized(1, 60)
    d = _release_backed_album_with_art(
        cfg, "Embiggenable", "rel-big", covers=[small, small], source=SINE_M4A.parent / source
    )
    seen: list[int | None] = []

    async def front(mbid, **kw):
        seen.append(kw.get("keep_if_wider_than"))

    monkeypatch.setattr(client.app.state.cover_archive, "front", front)

    client.get(f"/album/{_id_for(cfg, d)}/artwork?check=1")

    assert seen == [60]


def test_the_artwork_action_writes_artwork_and_not_tags(client, cfg):
    """The separation, end to end: images change, the title does not (#418)."""
    from mutagen.mp4 import MP4

    from harmonist import formats

    d = _make_tagged_album(cfg, "ArtOnly", mbid="rel-art", tagged_at=datetime.now(UTC))
    track = next(d.glob("*.m4a"))
    formats.write_cover(track, _png(1))
    (d / "cover.jpg").write_bytes(_png(2))
    audio = MP4(track)
    audio[ATOM_TITLE] = ["Left alone"]
    audio.save()

    r = client.post(f"/album/{_id_for(cfg, d)}/artwork/update")
    finish_writes(client.app)

    assert r.status_code == 200
    assert MP4(track)[ATOM_TITLE] == ["Left alone"]


def test_the_artwork_finding_carries_the_action_rather_than_a_link_to_it(client, cfg, monkeypatch):
    """The section is below the fold and the top of the page said nothing about
    artwork at all (#417) — and then said it without offering the button, which
    is how a reader who knew the feature existed concluded there was none (#443).

    Stated by the FINDINGS row since #491, rather than by the artwork note: one
    primary action means one element has to own it, and only /compare knows
    whether the metadata half has a finding of its own.
    """
    from harmonist import tagger

    release = _release_for_match("rel-improvable", n_tracks=2)
    d = _release_backed_album_with_art(
        cfg, "Improvable", "rel-improvable", covers=[_png(1), None], folder=_png(2)
    )
    tagger.tag_album(d, release)
    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", lambda mbid: release)
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)
    album_id = _id_for(cfg, d)

    r = client.get(f"/library/{album_id}/compare")

    rendered = " ".join(r.text.split())
    finding = rendered[rendered.index("album-update-") :]
    assert "missing artwork" in finding
    # The action itself, on the finding's own line, in the same class as
    # Re-tag from MB — one definition, so "equal prominence" survives an edit.
    assert f'hx-post="/album/{album_id}/artwork/update"' in finding
    assert "album-finding__act" in finding


def test_the_artwork_note_is_cleared_when_nothing_would_change(client, cfg):
    """Emitted empty rather than omitted: the out-of-band swap is what clears a
    note left over from before the artwork was updated."""
    same = _png(1)
    d = _album_with_art(cfg, "Settled", covers=[same, same], folder=same)

    r = client.get(f"/album/{_id_for(cfg, d)}/artwork")

    rendered = " ".join(r.text.split())
    assert 'id="album-artwork-note-' in rendered  # the wrapper is always sent
    assert 'href="#album-artwork"' not in rendered  # …and is empty


def test_a_losing_archive_cover_is_offered_not_written(client, cfg):
    """Not a purple sentence: purple means the value about to be written, and
    this one certainly is not (#433). It is the picker's candidate (#659),
    shown from its thumbnail — never downloaded whole until it is used — and
    offered for the rows."""
    from harmonist import activity_store, formats

    d = _make_tagged_album(cfg, "Loser", mbid="rel-loser", tagged_at=datetime.now(UTC))
    good = _png(1)
    for track in d.glob("*.m4a"):
        formats.write_cover(track, good)
    (d / "cover.jpg").write_bytes(good)
    # The archive has one, and it is smaller than what the album carries.
    url = "https://coverartarchive.org/release/rel-loser/1.jpg"
    activity_store.store_cover_art(
        "rel-loser",
        activity_store.CachedCoverArt(
            fetched_at=datetime.now(UTC),
            image_url=url,
            width=10,
            height=10,
            length=1024,
            mime="image/jpeg",
        ),
    )
    _listed("rel-loser", ("1", url, True))
    aid = _id_for(cfg, d)

    r = client.get(f"/album/{aid}/artwork")
    rendered = " ".join(r.text.split())

    assert f'src="/artwork/candidate/{aid}/1"' in rendered
    assert 'name="pick"' in rendered
    # …and none of the "about to be written" vocabulary. Scoped to the note's
    # own class rather than the bare colour, which also appears on the refresh
    # button's hover state further up the page.
    assert "no better than what this album already has" not in rendered
    assert 'class="text-sm text-mb-purple"' not in rendered


def test_a_losing_archive_cover_sits_in_a_column_of_its_own(client, cfg):
    """Where an image came from is the column; whether it is coming is the mark
    (#441).

    Drawn among the rows it was one of the images the album HAS, which on an
    album whose archive cover matches its own read as two copies of one picture
    with one of them broken. It is the picker's now (#659), beside the rows.
    """
    from harmonist import formats

    d = _make_tagged_album(cfg, "Sidelined", mbid="rel-side", tagged_at=datetime.now(UTC))
    good = _png(1)
    for track in d.glob("*.m4a"):
        formats.write_cover(track, good)
    (d / "cover.jpg").write_bytes(good)
    activity_store.store_cover_art(
        "rel-side",
        activity_store.CachedCoverArt(
            fetched_at=datetime.now(UTC),
            image_url="https://coverartarchive.org/release/rel-side/1.jpg",
            width=10,
            height=10,
            mime="image/jpeg",
        ),
    )
    _listed("rel-side", ("1", "https://coverartarchive.org/release/rel-side/1.jpg", True))

    rendered = " ".join(client.get(f"/album/{_id_for(cfg, d)}/artwork").text.split())
    start = rendered.index('class="art-pick__picker"')
    picker = rendered[start : rendered.index("</form>", start)]

    # Beside the rows, not under the promise "After Apply" makes.
    assert "This release" in picker
    assert "After Apply" not in picker
    # Neither mark: both say "this is what would be put on your files", and a
    # winning archive cover carries both — see
    # `test_a_winning_archive_cover_is_marked_as_the_one_being_written`.
    assert "mb-mark" not in picker
    assert "art-row__facts--mb" not in picker


def test_a_candidate_says_what_the_archives_comment_says(client, cfg):
    """A Track image is one of a dozen on a release with art per track, and
    its kind cannot say which track — the archive's comment does (#973). Shown
    for any kind of image that has one, and in the name its full-size view is
    announced by."""
    from bs4 import BeautifulSoup

    d, _ = _listed_album(cfg, "Per Track", "rel-tracks")
    activity_store.store_release(
        "rel-tracks",
        "caa-listing:release",
        {
            "images": [
                {
                    "id": "8",
                    "image": "https://coverartarchive.org/release/rel-tracks/8.png",
                    "thumbnails": {},
                    "types": ["Front"],
                    "front": True,
                    "comment": "",
                },
                {
                    "id": "7",
                    "image": "https://coverartarchive.org/release/rel-tracks/7.png",
                    "thumbnails": {},
                    "types": ["Track"],
                    "front": False,
                    # Mixed case, so a comment capitalized along with the
                    # kind would show.
                    "comment": "Track 1, HH.1",
                },
            ]
        },
    )

    html = client.get(f"/album/{_id_for(cfg, d)}/artwork").text
    front, track = (BeautifulSoup(s, "html.parser") for s in _slides(html))

    facts = [" ".join(s.get_text().split()) for s in track.select(".art-row__facts > span")]
    assert facts[:2] == ["This release", "Track · Track 1, HH.1"]
    button = track.select_one(".art-pick__image")
    assert button is not None
    assert button["aria-label"] == "View This release, track “Track 1, HH.1” full size"
    # A front is the kind nobody needs telling, so with an empty comment
    # there is nothing for the line to say.
    assert front.select_one(".art-row__meta-plain") is None


def test_the_archive_gets_a_column_beside_the_rows(client, cfg):
    """Three things are being weighed — what the album has, what a re-tag would
    write, and what the archive holds — so the third is a column beside the
    other two rather than a stub below them (#447).

    Whether or not anything is being written: the picker is where a row's
    choice is made (#659), including for a row the size rule left alone.
    `.art-compare--pick` is what the stylesheet hangs the grid off; the
    arrangement itself lives in a media query and is the browser's business,
    not this rung's.
    """
    from test.test_artwork import png_bytes

    d = _make_tagged_album(cfg, "Threeway", mbid="rel-three", tagged_at=datetime.now(UTC))
    # The track carries no art and the folder cover does — so applying writes,
    # and the section has an "After Apply" column to put it in.
    (d / "cover.jpg").write_bytes(png_bytes(1400, 1400))
    # …while the archive's is smaller, which makes it an also-ran rather than
    # the winner: the one case where all three columns have something in them.
    activity_store.store_cover_art(
        "rel-three",
        activity_store.CachedCoverArt(
            fetched_at=datetime.now(UTC),
            image_url="https://coverartarchive.org/release/rel-three/1.jpg",
            width=10,
            height=10,
            mime="image/png",
        ),
    )
    _listed("rel-three", ("1", "https://coverartarchive.org/release/rel-three/1.jpg", True))

    rendered = " ".join(client.get(f"/album/{_id_for(cfg, d)}/artwork").text.split())

    assert "After Apply" in rendered  # the middle column is there…
    assert "art-pick__picker" in rendered  # …and so is the archive's candidate
    assert "art-compare--pick" in rendered


def test_a_winning_archive_cover_is_marked_as_the_one_being_written(client, cfg):
    """The other half of the rule the column change rests on (#441): the marks,
    not the side of the page, are what say an image is coming.

    Same column as the also-ran above, and the difference is the hexagon and the
    purple — which is how the Tags panel has always distinguished a value
    MusicBrainz would write from one that merely agrees.
    """
    from harmonist import cover_art
    from test.test_artwork import png_bytes

    # NOTHING embedded and no folder cover, so the archive's image is what the
    # TRACKS get — a win everywhere. A folder-only upgrade is a different case
    # since #490: the tracks keep their own image under #479 and the archive
    # stays offered to them, muted row and all, so it would not test the marks
    # this is about. See the test below for that one.
    d = _make_tagged_album(cfg, "Bettered", mbid="rel-win", tagged_at=datetime.now(UTC))
    # The archive's, measured AND fetched — a winner is downloaded, which is
    # what lets the page show it rather than a placeholder.
    cover_art.cache_image("rel-win", png_bytes(1400, 1400), "image/png")
    activity_store.store_cover_art(
        "rel-win",
        activity_store.CachedCoverArt(
            fetched_at=datetime.now(UTC),
            image_url="https://coverartarchive.org/release/rel-win/1.jpg",
            width=1400,
            height=1400,
            mime="image/png",
        ),
    )
    _listed("rel-win", ("1", "https://coverartarchive.org/release/rel-win/1.jpg", True))
    aid = _id_for(cfg, d)

    rendered = " ".join(client.get(f"/album/{aid}/artwork").text.split())

    # It won, so for the row it is coming to the picker shows ✓, not Use.
    assert (
        f':has(#art-cand-{aid}-1:checked) .art-pick__for[data-row="1"] .art-pick__use--done'
        in rendered
    )
    assert "art-row__facts--mb" in rendered
    assert "From the Cover Art Archive" in rendered  # the hexagon's label
    assert "Apply artwork" in rendered


def test_the_archive_stays_offerable_when_it_only_upgrades_the_folder_cover(client, cfg):
    """The ordinary #479 outcome — modest embedded art beside a better archive
    cover — must still offer the archive's image for the tracks (#490, #659).

    Both halves belong on the page at once: the archive's image marked as the
    one coming to `cover.jpg`, and the same image still offered for the tracks.
    It was suppressed entirely, so the only way to put that image into the
    tracks was to apply the folder change first and come back once the row
    reappeared.
    """
    from harmonist import cover_art, formats
    from test.test_artwork import png_bytes

    d = _make_tagged_album(cfg, "CoverOnly", mbid="rel-cover-only", tagged_at=datetime.now(UTC))
    for track in d.glob("*.m4a"):
        formats.write_cover(track, png_bytes(300, 300))
    (d / "cover.jpg").write_bytes(png_bytes(1000, 1000))
    cover_art.cache_image("rel-cover-only", png_bytes(2000, 2000), "image/png")
    url = "https://coverartarchive.org/release/rel-cover-only/1.jpg"
    activity_store.store_cover_art(
        "rel-cover-only",
        activity_store.CachedCoverArt(
            fetched_at=datetime.now(UTC),
            image_url=url,
            width=2000,
            height=2000,
            mime="image/png",
        ),
    )
    _listed("rel-cover-only", ("1", url, True))
    aid = _id_for(cfg, d)

    rendered = " ".join(client.get(f"/album/{aid}/artwork").text.split())

    def done(row: int) -> str:
        return (
            f':has(#art-cand-{aid}-1:checked) .art-pick__for[data-row="{row}"] .art-pick__use--done'
        )

    # Coming to the folder cover — row 2, marked as the archive's, ✓ there…
    assert "From the Cover Art Archive" in rendered
    assert done(2) in rendered
    # …and still on offer for the tracks, which keep their own image under #479.
    assert done(1) not in rendered


def test_an_archive_with_nothing_offers_no_picker(client, cfg):
    """Nothing listed, nothing to pick (#659): the section is its plain two
    columns, with no panel standing empty beside them."""
    from harmonist import activity_store, formats

    d = _make_tagged_album(cfg, "NoArt", mbid="rel-noart", tagged_at=datetime.now(UTC))
    for track in d.glob("*.m4a"):
        formats.write_cover(track, _png(1))
    activity_store.store_cover_art(
        "rel-noart", activity_store.CachedCoverArt(fetched_at=datetime.now(UTC))
    )
    _listed("rel-noart")

    rendered = " ".join(client.get(f"/album/{_id_for(cfg, d)}/artwork").text.split())

    assert "art-pick__picker" not in rendered
    assert "art-compare--pick" not in rendered


@pytest.mark.parametrize(
    "patch",
    [
        pytest.param(None, id="success"),
        pytest.param(_gone, id="release-gone"),
        pytest.param("error", id="fetch-failed"),
    ],
)
def test_every_compare_exit_carries_the_artwork_section(client, cfg, monkeypatch, patch):
    """The Artwork section is filled by /compare on an identified album (#485),
    so EVERY way that response can end has to carry it.

    album.html drops the section's own `hx-get` when the album names a release,
    which makes this response the only thing that fills it — and artwork facts
    are disk facts, which owe MusicBrainz nothing. A deleted release or a failed
    fetch leaving the section on "Reading the album's artwork…" would hide the
    user's own artwork for reasons that have nothing to do with it. The browser
    suite caught the deleted-release case; the failed fetch has no browser
    coverage at all, which is why it is asserted here.

    On the out-of-band CONTRACT rather than on the rendered rows: the attribute
    is what htmx acts on, and it is what would silently go missing — leaving a
    response that still looks right and fills nothing (#40).
    """

    def fake_release(mbid):
        return {
            "id": mbid,
            "title": "Everyexit",
            "medium-list": [
                {
                    "position": "1",
                    "track-list": [{"id": "t1", "title": "Track 1", "length": "1000"}],
                }
            ],
        }

    def boom(mbid):
        raise mb_lookup.MBError("MB request failed: HTTP Error 503")

    d = _make_tagged_album(cfg, "Everyexit", mbid="rel-everyexit", tagged_at=datetime.now(UTC))
    album_id = _id_for(cfg, d)
    fetch = fake_release if patch is None else (boom if patch == "error" else patch)
    monkeypatch.setattr("harmonist.web.main.mb_lookup.fetch_release", fetch)

    body = client.get(f"/library/{album_id}/compare").text

    assert 'hx-swap-oob="innerHTML:#album-artwork"' in body, "nothing would fill the section"
    # …and the finding beside it, which is a SIBLING of that wrapper: htmx pulls
    # out-of-band swaps off the top level of a response, so nesting it inside the
    # wrapper would drop it without a word.
    assert f'id="album-artwork-note-{album_id}"' in body
    assert f'id="art-plan-{album_id}"' in body, "the fingerprint a re-tag carries (#469)"


def test_a_musicbrainz_refresh_does_not_swap_the_artwork_section_again(client, cfg, monkeypatch):
    """One page view, one artwork swap (#485).

    The stale-first render draws the section, and the `?check=1` refresh behind
    it re-renders this same response. Sending the section again would swap it a
    second time — over the top of whatever the archive's own check had just put
    there, from an older answer, which is #477 exactly. Nothing in a fresher
    MusicBrainz payload can change what the album's files carry.
    """

    def fake_release(mbid):
        return {"id": mbid, "title": "Refreshed", "medium-list": []}

    d = _make_tagged_album(cfg, "Refreshed", mbid="rel-refreshed", tagged_at=datetime.now(UTC))
    album_id = _id_for(cfg, d)
    monkeypatch.setattr("harmonist.web.main.mb_lookup.fetch_release", fake_release)

    opened = client.get(f"/library/{album_id}/compare").text
    refreshed = client.get(f"/library/{album_id}/compare?check=1").text

    assert 'hx-swap-oob="innerHTML:#album-artwork"' in opened
    assert 'hx-swap-oob="innerHTML:#album-artwork"' not in refreshed


def test_the_artwork_section_sends_the_page_back_to_ask_the_archive(client, cfg):
    """The archive is asked on page open now, the way MusicBrainz is (#436) —
    but out of band, from a second request the section triggers once it has
    rendered from what is stored."""
    d = _make_tagged_album(cfg, "Unasked", mbid="rel-unasked", tagged_at=datetime.now(UTC))
    album_id = _id_for(cfg, d)

    rendered = " ".join(client.get(f"/album/{album_id}/artwork").text.split())

    assert f'hx-get="/album/{album_id}/artwork?check=1"' in rendered
    assert 'hx-trigger="load"' in rendered


def test_a_stored_archive_answer_inside_the_ttl_sends_nobody_back(client, cfg):
    """The property that makes this invisible: browsing an album a second time
    costs nothing. The trigger is what would spend sixteen seconds, so its
    absence is the assertion."""
    from harmonist import activity_store

    d = _make_tagged_album(cfg, "Asked", mbid="rel-asked", tagged_at=datetime.now(UTC))
    album_id = _id_for(cfg, d)
    activity_store.store_cover_art(
        "rel-asked", activity_store.CachedCoverArt(fetched_at=datetime.now(UTC))
    )
    _listed("rel-asked")  # …and listed, as every check since #659 is

    rendered = " ".join(client.get(f"/album/{album_id}/artwork").text.split())

    assert f"/album/{album_id}/artwork?check=1" not in rendered


def test_a_fresh_winner_whose_picture_was_evicted_sends_the_page_for_it(client, cfg, monkeypatch):
    """The image cache is capped (#439), so a fresh answer can outlive its
    picture — and without the picture the section has no winner to show and no
    Update artwork to offer, for the rest of a week-long TTL. The page is sent
    back for it, and the check fetches the picture without re-asking the
    listing."""
    from harmonist import activity_store, cover_art

    d = _make_tagged_album(cfg, "Evicted", mbid="rel-evicted", tagged_at=datetime.now(UTC))
    album_id = _id_for(cfg, d)
    activity_store.store_cover_art(
        "rel-evicted",
        activity_store.CachedCoverArt(
            fetched_at=datetime.now(UTC), image_url="https://caa.example/front.jpg", width=5000
        ),
    )
    _listed("rel-evicted")
    assert cover_art.cached_image("rel-evicted") is None

    def no_check(mbid, **kw):
        raise AssertionError("a fresh answer's listing was asked again")

    fetched: list[str] = []

    def fetch(mbid, url, **kw):
        fetched.append(url)
        return cover_art.cache_image(mbid, _png(1), "image/png")

    monkeypatch.setattr(cover_art, "check_front", no_check)
    monkeypatch.setattr(cover_art, "fetch_image", fetch)

    rendered = " ".join(client.get(f"/album/{album_id}/artwork").text.split())
    assert f'hx-get="/album/{album_id}/artwork?check=1"' in rendered

    client.get(f"/album/{album_id}/artwork?check=1")
    assert fetched == ["https://caa.example/front.jpg"]

    # …and once it is here, the next open is quiet again.
    rendered = " ".join(client.get(f"/album/{album_id}/artwork").text.split())
    assert f"/album/{album_id}/artwork?check=1" not in rendered


def test_an_album_with_no_release_asks_the_archive_nothing(client, cfg):
    """There is no release to ask about. The section renders — artwork facts are
    disk facts — and nothing leaves the machine."""
    d = _album_with_art(cfg, "Unidentified", covers=[_png(1)])
    album_id = _id_for(cfg, d)

    rendered = " ".join(client.get(f"/album/{album_id}/artwork").text.split())

    assert "art-row" in rendered
    assert f"/album/{album_id}/artwork?check=1" not in rendered


def test_a_check_that_failed_does_not_ask_the_page_to_try_again(client, cfg, monkeypatch, caplog):
    """The loop this feature could have been: a failed check leaves the stored
    answer stale, and a section that re-triggered on staleness alone would ask
    the archive forever, once per response, for as long as it stayed down."""
    from harmonist import cover_art

    def boom(mbid, **kw):
        raise cover_art.ArchiveRequestError("CAA listing returned HTTP 503")

    monkeypatch.setattr(cover_art, "check_front", boom)
    d = _make_tagged_album(cfg, "Downed", mbid="rel-downed", tagged_at=datetime.now(UTC))
    album_id = _id_for(cfg, d)

    r = client.get(f"/album/{album_id}/artwork?check=1")
    rendered = " ".join(r.text.split())

    # The page still renders, and says the question has not been answered —
    # loud in the log, silent in the UI.
    assert r.status_code == 200
    assert "not yet" in rendered
    assert f"/album/{album_id}/artwork?check=1" not in rendered
    (warning,) = [r for r in caplog.records if "Cover Art Archive check failed" in r.message]
    assert warning.levelno == logging.WARNING and not warning.exc_info
    assert "HTTP 503" in warning.message and "rel-downed" in warning.message
    # ...and the FEED is part of the UI (#464). This assertion is what the
    # comment above always claimed and never checked: the report went out at
    # ERROR, so `_ActivityLogHandler` mirrored it into the feed and the banner
    # this function is careful not to raise arrived in the Activity tab instead —
    # once per album page opened, naming an MBID, attributed to nothing.
    assert not [e for e in activity.recent(20) if "Cover Art Archive" in e.message]


def test_the_page_open_check_is_served_from_the_store_when_it_is_fresh(client, cfg, monkeypatch):
    """`?check=1` goes through the cache, so two tabs opened at once cost one
    check rather than two. The request count is the feature."""
    from harmonist import activity_store, cover_art

    calls: list[str] = []

    def counting(mbid, **kw):
        calls.append(mbid)
        return activity_store.CachedCoverArt(fetched_at=datetime.now(UTC))

    monkeypatch.setattr(cover_art, "check_front", counting)
    d = _make_tagged_album(cfg, "Twice", mbid="rel-twice", tagged_at=datetime.now(UTC))
    album_id = _id_for(cfg, d)

    client.get(f"/album/{album_id}/artwork?check=1")
    client.get(f"/album/{album_id}/artwork?check=1")

    assert calls == ["rel-twice"]


def test_the_re_ask_control_asks_even_when_the_stored_answer_is_fresh(client, cfg, monkeypatch):
    """The other half of the same rule: a control whose whole meaning is "look
    again" must never be served a stored answer (#419)."""
    from harmonist import activity_store, cover_art

    calls: list[str] = []

    def counting(mbid, **kw):
        calls.append(mbid)
        return activity_store.CachedCoverArt(fetched_at=datetime.now(UTC))

    monkeypatch.setattr(cover_art, "check_front", counting)
    d = _make_tagged_album(cfg, "Forced", mbid="rel-forced", tagged_at=datetime.now(UTC))
    album_id = _id_for(cfg, d)
    activity_store.store_cover_art(
        "rel-forced", activity_store.CachedCoverArt(fetched_at=datetime.now(UTC))
    )

    client.get(f"/album/{album_id}/artwork?reread=1")

    assert calls == ["rel-forced"]


def test_the_comparison_keeps_the_archive_date_it_swaps_over(client, cfg, monkeypatch):
    """The panel's dates are ONE out-of-band block, so a response that sends half
    of it blanks the other half (#438).

    `/compare` has nothing to do with the Cover Art Archive and is the slowest
    fetch on the page, so its swap lands last — and used to land with the CAA row
    reading *not yet* over an answer the store had all along.
    """
    from harmonist import activity_store

    d = _make_tagged_album(cfg, "Dated", mbid="rel-dated", tagged_at=datetime.now(UTC))
    activity_store.store_cover_art(
        "rel-dated", activity_store.CachedCoverArt(fetched_at=datetime.now(UTC))
    )

    def fake_release(mbid):
        return {"id": mbid, "title": "Dated", "medium-list": []}

    monkeypatch.setattr("harmonist.web.main.mb_lookup.fetch_release", fake_release)

    rendered = " ".join(client.get(f"/library/{_id_for(cfg, d)}/compare").text.split())

    assert "Cover Art Archive last asked" in rendered
    # The wording the row falls back to, which this album is past — and which the
    # same block still renders for an album nobody has asked about.
    assert "not yet" not in rendered


def _listed_album(cfg, name: str, mbid: str) -> tuple[Path, str]:
    """A tagged album whose release the archive lists one image for, by a URL
    nothing has fetched (#659). Returns the album and that URL."""
    from harmonist import formats

    d = _make_tagged_album(cfg, name, mbid=mbid, tagged_at=datetime.now(UTC))
    for track in d.glob("*.m4a"):
        formats.write_cover(track, _png(1))
    url = f"https://coverartarchive.org/release/{mbid}/5.png"
    activity_store.store_cover_art(
        mbid, activity_store.CachedCoverArt(fetched_at=datetime.now(UTC))
    )
    _listed(mbid, ("5", url, True))
    return d, url


def test_use_fetches_an_images_original_once(client, cfg, monkeypatch):
    """A candidate is shown from its thumbnail; its original is fetched when it
    is used, because the preview is the plan it makes, and only then (#659) —
    once: a second look at the same choice reads it from the cache."""
    from harmonist import cover_art
    from test.test_artwork import png_bytes

    d, url = _listed_album(cfg, "Curious", "rel-curious")
    aid = _id_for(cfg, d)
    asked: list[str] = []

    def fetch(u, **kw):
        asked.append(u)
        return png_bytes(500, 500), "image/png"

    monkeypatch.setattr(cover_art, "fetch_bytes", fetch)

    chosen = _pick(client, aid, client.get(f"/album/{aid}/artwork").text)
    client.get(f"/album/{aid}/artwork", params={"use": _carried_use(chosen)})

    assert asked == [url]
    assert "Apply artwork" in chosen


def test_a_use_whose_image_cannot_be_fetched_says_so(client, cfg, monkeypatch):
    """Loud, unlike the page-open check (#436): nobody asked for that one, and
    somebody pressed this and is waiting for a picture."""
    from harmonist import cover_art

    d, _ = _listed_album(cfg, "Downed", "rel-down")
    aid = _id_for(cfg, d)

    def boom(u, **kw):
        raise cover_art.CoverArtError("the archive is down")

    monkeypatch.setattr(cover_art, "fetch_bytes", boom)

    r = client.get(
        f"/album/{aid}/artwork", params={"row": "none cover", "pick": "1", "candidate": "5"}
    )

    assert r.status_code == 200
    assert "fetch that image" in r.text
    assert "the archive is down" in r.text  # …and what actually went wrong
    # ONE feed entry, not two (#464): `_flash_response` writes it, and the log
    # line beside it stays out of the feed.
    archive_lines = [e for e in activity.recent(20) if "archive" in e.message.lower()]
    assert len(archive_lines) == 1, [e.message for e in archive_lines]


def test_use_names_only_an_image_the_albums_listings_name(client, cfg, monkeypatch):
    """The id in the request picks an image the archive LISTED for this album;
    it never becomes a URL of its own (#659)."""
    from harmonist import cover_art

    d, _ = _listed_album(cfg, "Guarded", "rel-guarded")
    monkeypatch.setattr(cover_art, "fetch_bytes", lambda u, **kw: pytest.fail(f"fetched {u}"))

    r = client.get(
        f"/album/{_id_for(cfg, d)}/artwork",
        params={"row": "none", "pick": "1", "candidate": "999"},
    )

    assert r.status_code == 404


def test_retag_reports_unreadable_art_and_finishes_bookkeeping(client, cfg, monkeypatch):
    from harmonist import formats

    release = _release_for_match("rel-art-read", n_tracks=2)
    image = _png(2)
    d = _release_backed_album_with_art(
        cfg, "ArtRead", "rel-art-read", covers=[_png(1), None], folder=image
    )
    album_id = _id_for(cfg, d)
    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", lambda mbid: release)
    read = Path.read_bytes

    def deny(path):
        if path == d / "cover.jpg":
            raise PermissionError("cannot read folder cover")
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", deny)
    r = client.post(f"/retag/{album_id}", data={"include_artwork": "true"})
    assert r.status_code == 200
    finish_writes(client.app)

    assert "Re-tagged" in finished_message()
    assert "could not prepare artwork" in finished_message()
    assert sc.read(d).tagged_at is not None
    for path in d.glob("*.m4a"):
        assert formats.read_owned(path)["album"] == release["title"]
    assert read(d / "cover.jpg") == image


def test_retag_excluding_artwork_never_prepares_or_fetches_a_cover(client, cfg, monkeypatch):
    release = _release_for_match("rel-tags-only", n_tracks=2)
    d = _release_backed_album_with_art(cfg, "TagsOnly", "rel-tags-only", covers=[None, None])
    album_id = _id_for(cfg, d)
    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", lambda mbid: release)

    def unexpected(*args, **kwargs):
        raise AssertionError("excluded artwork must not be prepared or fetched")

    monkeypatch.setattr("harmonist.cover_art.cached_cover", unexpected)
    monkeypatch.setattr("harmonist.cover_art.front_image", unexpected)
    r = client.post(f"/retag/{album_id}", data={"include_artwork": "false"})
    assert r.status_code == 200
    finish_writes(client.app)
    assert "Re-tagged" in finished_message()
    assert sc.read(d).tagged_at is not None


@pytest.mark.parametrize("incomplete", [False, True])
def test_confirmation_applies_the_reviewed_smaller_archive_image(
    client, cfg, monkeypatch, incomplete
):
    from harmonist import artwork, cover_art, formats, tagger

    big, small = _png_sized(31, 800), _png_sized(32, 200)
    d = _album_with_art(cfg, "ConfirmArt", covers=[big, big], folder=big)
    release = _release_for_match("rel-selected-art", n_tracks=3 if incomplete else 2)
    tagger.tag_album(d, _release_for_match("rel-old-art", n_tracks=2))
    sc.write(
        d,
        Sidecar(
            store_url="https://example.com/album",
            mb_match_candidate=MatchCandidate(
                mb_release_id=release["id"],
                confidence="approximate",
                file_count=2,
                track_count=3 if incomplete else 2,
            ),
        ),
    )
    cover_art.configure_cache(cfg.paths.config_dir / "caa")
    cover_art.cache_image(release["id"], small, "image/png")
    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", lambda mbid: release)
    files = sorted(d.glob("*.m4a"))
    plan = tagger.decide_artwork(
        d,
        files,
        d / "cover.jpg",
        archive=cover_art.Front(small, "image/png"),
        chosen=artwork.Source.ARCHIVE,
    )
    aid = _id_for(cfg, d)
    from harmonist import mb_cache

    mb_cache.fetch_release(release["id"])
    editor = client.get(f"/assignments/{aid}")
    result = client.post(
        f"/confirm/{aid}" + ("/incomplete" if incomplete else ""),
        data={
            **_confirmation_fields(editor.text),
            "candidate_mbid": release["id"],
            "art_plan": plan.fingerprint(artwork.Scope.ALL),
            "include_artwork": "true",
        },
    )
    assert "confirmation-applied" in result.headers.get("HX-Trigger", "")
    finish_writes(client.app)
    assert _matched_messages()
    assert formats.read_cover(files[0]) == (small, "image/png")
    assert formats.read_cover(files[1]) == (small, "image/png")
    assert (d / "cover.png").read_bytes() == small
    assert sc.read(d).mb_release_id == release["id"]


def _matched_messages() -> list[str]:
    """The Activity entries confirmed reviews wrote, newest first. A confirm's
    write records its outcome when it ends, after the request answered (#1053)."""
    from harmonist import activity

    return [e.message for e in activity.recent() if e.message.startswith("Matched")]


def _confirmation_setup(
    cfg, monkeypatch, *, old_mbid="rel-old-confirm", archive_status="present", per_track=False
):
    from harmonist import cover_art, tagger

    big, small = _png_sized(41, 800), _png_sized(42, 200)
    d = _album_with_art(
        cfg, "Confirmation", covers=[big, _png(43) if per_track else big], folder=big
    )
    release = _release_for_match("rel-new-confirm", n_tracks=2)
    if old_mbid:
        tagger.tag_album(d, _release_for_match(old_mbid, n_tracks=2))
    sc.write(
        d,
        Sidecar(
            store_url="https://example.com/album",
            mb_match_candidate=MatchCandidate(
                mb_release_id=release["id"],
                confidence="approximate",
                file_count=2,
                track_count=2,
            ),
        ),
    )
    cover_art.configure_cache(cfg.paths.config_dir / "caa")
    calls = []

    def fetch_release(mbid):
        calls.append(("mb", mbid))
        return release

    def check_front(mbid, **kwargs):
        calls.append(("caa", mbid))
        if archive_status == "failed":
            raise cover_art.CoverArtError("archive offline")
        return activity_store.CachedCoverArt(
            fetched_at=datetime.now(UTC),
            image_url="https://example.com/selected.png" if archive_status == "present" else None,
            width=200,
            height=200,
            source="release-group",
        )

    def fetch_image(mbid, url):
        calls.append(("image", mbid))
        return cover_art.cache_image(mbid, small, "image/png")

    def unreviewed(*args, **kwargs):
        raise AssertionError("confirmation must use the reviewed candidate, not fetch another")

    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", fetch_release)
    monkeypatch.setattr(cover_art, "check_front", check_front)
    monkeypatch.setattr(cover_art, "fetch_image", fetch_image)
    monkeypatch.setattr(cover_art, "front_image", unreviewed)
    return d, release, big, small, calls


def _confirmation_fields(body):
    return dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', body))


def _review_with_artwork(client, aid, *, reread=False):
    review = client.get(f"/confirm/{aid}/preview?reread={str(reread).lower()}")
    fields = _confirmation_fields(review.text)
    artwork = client.get(
        f"/assignments/{aid}/artwork",
        params={"release_fingerprint": fields["release_fingerprint"], "reread": reread},
    )
    assert review.status_code == artwork.status_code == 200
    return review, artwork, fields | _confirmation_fields(artwork.text)


def test_confirmation_preview_is_read_only_and_uses_the_selected_release_cache(
    client, cfg, monkeypatch
):
    d, release, _big, small, calls = _confirmation_setup(cfg, monkeypatch)
    aid = _id_for(cfg, d)
    before = {p.name: p.read_bytes() for p in d.iterdir() if p.is_file()}
    preview, artwork, _fields = _review_with_artwork(client, aid)
    assert "Tag changes" in preview.text
    assert "Current artwork" in artwork.text and "Artwork for selected release" in artwork.text
    assert "For the release group, not this release" in artwork.text
    assert not re.search(r'name="include_artwork" value="true" checked', artwork.text)
    from harmonist import images

    assert client.get(f"/artwork/image/{aid}/{images.digest(small)}").content == small
    _review_with_artwork(client, aid)
    assert calls == [("mb", release["id"]), ("caa", release["id"]), ("image", release["id"])]
    assert before == {p.name: p.read_bytes() for p in d.iterdir() if p.is_file()}


@pytest.mark.parametrize(
    "kind",
    ["identical", "same-size", "protected", "protected-folder", "partial", "partial-kept"],
)
def test_confirmation_names_artwork_outcome_and_exact_identity(client, cfg, monkeypatch, kind):
    """`partial` matches Track 2's own image while the folder cover differs and
    is still written; `partial-kept` matches it with nothing left to write."""
    from bs4 import BeautifulSoup

    from harmonist import cover_art, images

    per_track = kind.startswith(("protected", "partial"))
    d, release, original, _small, _calls = _confirmation_setup(
        cfg, monkeypatch, per_track=per_track
    )
    if kind in {"protected", "partial-kept"}:
        (d / "cover.jpg").unlink()
    elif kind == "identical":
        # Named for the PNG it holds, so the archive's image is all there is
        # to decide on: as `cover.jpg` it's offered a rename (#907).
        (d / "cover.jpg").rename(d / "cover.png")
    candidate = (
        original
        if kind == "identical"
        else _png(43)
        if kind.startswith("partial")
        else _png_sized(99, 800)
    )
    monkeypatch.setattr(
        cover_art,
        "fetch_image",
        lambda mbid, url: cover_art.cache_image(mbid, candidate, "image/png"),
    )
    _, response, _fields = _review_with_artwork(client, _id_for(cfg, d))
    page = BeautifulSoup(response.text, "html.parser")

    def row(element):
        cell = element.find_parent(style=re.compile("--art-review-row"))
        return int(re.search(r"--art-review-row: (\d+)", cell["style"]).group(1))

    current = {
        row(img): img["src"].rsplit("/", 1)[-1]
        for img in page.select('img[alt^="Current artwork: "]')
    }
    writes = kind in {"same-size", "protected-folder", "partial"}
    assert ("Keep existing artwork" in page.text) is not writes
    # Identity is the exact digest, marked beside the carrier holding it: a
    # match to one carrier says nothing about the others.
    identical = [
        cell
        for cell in page.select(".assignment-artwork__selected")
        if "Identical to existing artwork" in cell.text
    ]
    matching = {r for r, digest in current.items() if digest == images.digest(candidate)}
    assert {row(cell.p) for cell in identical} == matching
    assert bool(matching) is (kind == "identical" or kind.startswith("partial"))
    if kind.startswith("partial"):
        assert "Track 2" in identical[0].text
    candidate_preview = page.find("img", alt="Artwork for selected release")
    assert bool(candidate_preview) is (not matching or writes)
    if candidate_preview and writes:
        # Beside an image it would replace, never beside its identical twin.
        assert current[row(candidate_preview)] != images.digest(candidate)
    checkbox = page.select_one('[name="include_artwork"]')
    assert bool(checkbox) is writes
    # The setup's PNG is a `cover.jpg`, so a PNG replacing it is renamed (#905).
    if kind == "same-size":
        assert (
            "embedded artwork in 2 tracks and folder cover (cover.jpg, renamed cover.png)"
            in page.text
        )
    elif kind in {"protected-folder", "partial"}:
        assert "Will update: folder cover (cover.jpg, renamed cover.png)" in page.text
        assert "Will update: embedded" not in page.text
    if per_track:
        assert "Differing per-track artwork is preserved" in page.text
    assert sc.read(d).mb_release_id != release["id"]


def test_confirmation_shows_the_selected_cover_under_its_heading(client, cfg, monkeypatch):
    """#1005: differing track images are kept, so the folder cover is all the
    review replaces. Listed after them, it left the selected release's cover at
    the foot of its column, rows away from the checkbox that takes it. The
    folder cover leads instead, and does before the archive has answered, so
    no row moves when it does."""
    from bs4 import BeautifulSoup

    from harmonist import cover_art

    d, _release, _big, _small, _calls = _confirmation_setup(cfg, monkeypatch, per_track=True)
    # A folder cover no track carries, so it has a row of its own.
    (d / "cover.jpg").write_bytes(_png_sized(44, 600))
    monkeypatch.setattr(
        cover_art,
        "fetch_image",
        lambda mbid, url: cover_art.cache_image(mbid, _png_sized(99, 800), "image/png"),
    )
    pending, answered, _fields = _review_with_artwork(client, _id_for(cfg, d))

    def row(element):
        cell = element.find_parent(style=re.compile("--art-review-row"))
        return int(re.search(r"--art-review-row: (\d+)", cell["style"]).group(1))

    for response in (pending, answered):
        page = BeautifulSoup(response.text, "html.parser")
        current = {row(img): img["alt"] for img in page.select('img[alt^="Current artwork: "]')}
        assert current == {
            2: "Current artwork: cover.jpg",
            3: "Current artwork: Track 1",
            4: "Current artwork: Track 2",
        }
    assert "Will update: folder cover (cover.jpg, renamed cover.png)" in page.text
    assert row(page.find("img", alt="Artwork for selected release")) == 2


@pytest.mark.parametrize("included", [False, True])
def test_confirmation_checkbox_controls_the_actual_write(client, cfg, monkeypatch, included):
    from harmonist import formats

    d, release, big, small, calls = _confirmation_setup(cfg, monkeypatch)
    aid = _id_for(cfg, d)
    _, _, fields = _review_with_artwork(client, aid)
    data = fields | {"include_artwork": str(included).lower()}
    client.post(f"/confirm/{aid}", data=data)
    finish_writes(client.app)
    assert _matched_messages()
    folder = d / ("cover.png" if included else "cover.jpg")
    assert folder.read_bytes() == (small if included else big)
    for path in d.glob("*.m4a"):
        assert formats.read_cover(path) == (small if included else big, "image/png")
        assert formats.read_owned(path)["mb_album_id"] == release["id"]
    assert calls.count(("mb", release["id"])) == 1
    assert calls.count(("caa", release["id"])) == 1
    assert calls.count(("image", release["id"])) == 1
    # The excluded candidate is still available for the album-page override,
    # once the archive's listing names it (#659).
    if not included:
        _listed(release["id"], ("1", "https://example.com/selected.png", True))
        assert 'name="pick"' in client.get(f"/album/{release['id']}/artwork").text


@pytest.mark.parametrize("archive_status", ["absent", "failed"])
def test_confirmation_without_a_candidate_still_tags_and_keeps_art(
    client, cfg, monkeypatch, archive_status
):
    d, release, big, _small, _calls = _confirmation_setup(
        cfg, monkeypatch, archive_status=archive_status
    )
    aid = _id_for(cfg, d)
    preview, artwork, fields = _review_with_artwork(client, aid)
    from bs4 import BeautifulSoup

    for response in (preview, artwork):
        current = BeautifulSoup(response.text, "html.parser").select('img[alt^="Current artwork:"]')
        assert current
        for image in current:
            assert client.get(image["src"]).content == big
    assert (
        "could not be loaded" if archive_status == "failed" else "No front cover"
    ) in artwork.text
    assert fields["release_fingerprint"]
    assert ">Done</button>" in preview.text
    client.post(f"/confirm/{aid}", data=fields)
    finish_writes(client.app)
    assert _matched_messages()
    assert (d / "cover.jpg").read_bytes() == big
    assert sc.read(d).mb_release_id == release["id"]


def test_initial_confirmation_does_not_preselect_replacement(client, cfg, monkeypatch):
    d, _release, _big, _small, _calls = _confirmation_setup(cfg, monkeypatch, old_mbid=None)
    _, artwork, _ = _review_with_artwork(client, _id_for(cfg, d))
    assert 'name="include_artwork" value="true"' in artwork.text
    assert not re.search(r'name="include_artwork" value="true" checked', artwork.text)


def test_confirmation_preserves_per_track_artwork(client, cfg, monkeypatch):
    from harmonist import formats

    d, _release, _big, small, _calls = _confirmation_setup(cfg, monkeypatch, per_track=True)
    aid = _id_for(cfg, d)
    before = [formats.read_cover(p) for p in sorted(d.glob("*.m4a"))]
    _, artwork, fields = _review_with_artwork(client, aid)
    assert "Differing per-track artwork is preserved" in artwork.text
    client.post(f"/confirm/{aid}", data=fields | {"include_artwork": "true"})
    finish_writes(client.app)
    assert _matched_messages()
    assert [formats.read_cover(p) for p in sorted(d.glob("*.m4a"))] == before
    assert (d / "cover.png").read_bytes() == small


def test_confirmation_rejects_a_changed_stored_release_before_any_writes(client, cfg, monkeypatch):
    from harmonist import mb_cache

    d, release, _big, _small, _calls = _confirmation_setup(cfg, monkeypatch)
    aid = _id_for(cfg, d)
    preview = client.get(f"/confirm/{aid}/preview")
    before = {p.name: p.read_bytes() for p in d.iterdir() if p.is_file()}
    release["title"] = "Changed after review"
    mb_cache.fetch_release(release["id"], max_age=mb_cache.FRESH)
    result = client.post(
        f"/confirm/{aid}", data=_confirmation_fields(preview.text) | {"include_artwork": "true"}
    )
    assert "MusicBrainz changed since the preview" in result.text
    assert result.headers["hx-reswap"] == "innerHTML settle:0ms"
    assert before == {p.name: p.read_bytes() for p in d.iterdir() if p.is_file()}


@pytest.mark.parametrize("changed", ["archive", "folder"])
def test_confirmation_withholds_artwork_changed_since_review(client, cfg, monkeypatch, changed):
    from harmonist import cover_art

    d, release, big, _small, _calls = _confirmation_setup(cfg, monkeypatch)
    aid = _id_for(cfg, d)
    _, _, fields = _review_with_artwork(client, aid)
    newer = _png_sized(44, 500)
    if changed == "archive":
        cover_art.cache_image(release["id"], newer, "image/png")
    else:
        (d / "cover.jpg").write_bytes(newer)
    before = {p.name: p.read_bytes() for p in d.iterdir() if p.is_file()}
    result = client.post(f"/confirm/{aid}", data=fields | {"include_artwork": "true"})
    finish_writes(client.app)
    assert "Artwork changed" in result.text
    assert "confirmation-applied" not in result.headers.get("HX-Trigger", "")
    assert before == {p.name: p.read_bytes() for p in d.iterdir() if p.is_file()}
    assert (d / "cover.jpg").read_bytes() == (newer if changed == "folder" else big)


def test_exact_reassignment_waits_for_artwork_review(client, cfg, monkeypatch):
    from harmonist import formats

    d, release, big, _small, _calls = _confirmation_setup(cfg, monkeypatch)
    current = sc.read(d)
    assert current is not None
    sc.write(d, replace(current, mb_match_candidate=None))
    before = sc.sidecar_path(d).read_bytes()
    aid = _id_for(cfg, d)
    review = client.get(f"/assignments/{aid}", params={"release": release["id"], "cancel": "true"})
    assert "Confirm suggestion" in review.text
    assert sc.sidecar_path(d).read_bytes() == before
    assert all(
        formats.read_owned(path)["mb_album_id"] == "rel-old-confirm" for path in d.glob("*.m4a")
    )
    assert (d / "cover.jpg").read_bytes() == big


def test_confirmation_refresh_asks_both_services_again(client, cfg, monkeypatch):
    d, release, _, _, calls = _confirmation_setup(cfg, monkeypatch)
    aid = _id_for(cfg, d)
    _review_with_artwork(client, aid)
    preview, artwork, _ = _review_with_artwork(client, aid, reread=True)
    assert "MB checked" in preview.text and "CAA checked" in artwork.text
    assert calls.count(("mb", release["id"])) == 2
    assert calls.count(("caa", release["id"])) == 2


def test_confirmation_cannot_apply_a_replaced_suggestion(client, cfg, monkeypatch):
    from dataclasses import replace

    d, _, _, _, _ = _confirmation_setup(cfg, monkeypatch)
    aid = _id_for(cfg, d)
    fields = _confirmation_fields(client.get(f"/confirm/{aid}/preview").text)
    original = sc.read(d)
    assert original is not None and original.mb_match_candidate is not None
    sc.write(
        d,
        replace(
            original,
            mb_match_candidate=replace(
                original.mb_match_candidate, mb_release_id="another-release"
            ),
        ),
    )
    before = {p.name: p.read_bytes() for p in d.iterdir() if p.is_file()}
    result = client.post(f"/confirm/{aid}", data=fields | {"include_artwork": "true"})
    finish_writes(client.app)
    assert "The selected release changed" in result.text
    assert before == {p.name: p.read_bytes() for p in d.iterdir() if p.is_file()}


def test_repeating_confirmation_writes_nothing_twice(client, cfg, monkeypatch):
    d, release, _, _, calls = _confirmation_setup(cfg, monkeypatch)
    aid = _id_for(cfg, d)
    _, _, fields = _review_with_artwork(client, aid)
    fields["include_artwork"] = "true"
    client.post(f"/confirm/{aid}", data=fields)
    finish_writes(client.app)
    assert _matched_messages()
    before = {p.name: p.read_bytes() for p in d.iterdir() if p.is_file()}
    history = activity_store.album_history(release["id"])
    request_count = len(calls)
    repeated = client.post(f"/confirm/{aid}", data=fields)
    finish_writes(client.app)
    assert "confirmation-applied" not in repeated.headers.get("HX-Trigger", "")
    assert before == {p.name: p.read_bytes() for p in d.iterdir() if p.is_file()}
    assert activity_store.album_history(release["id"]) == history
    assert len(calls) == request_count


@pytest.mark.parametrize("failure", ["backup", "write"])
def test_confirmation_reports_artwork_failure_separately(client, cfg, monkeypatch, failure):
    from harmonist import artwork_store, formats

    d, release, big, _, _ = _confirmation_setup(cfg, monkeypatch)
    aid = _id_for(cfg, d)
    _, _, fields = _review_with_artwork(client, aid)
    if failure == "backup":
        monkeypatch.setattr(artwork_store, "keep_all", lambda images: frozenset())
    else:

        def deny(*args, **kwargs):
            raise PermissionError("cannot write embedded art")

        monkeypatch.setattr(formats, "write_cover", deny)
    client.post(f"/confirm/{aid}", data=fields | {"include_artwork": "true"})
    finish_writes(client.app)
    (matched,) = _matched_messages()
    assert (
        "no backup could be kept" if failure == "backup" else "artwork could not be written"
    ) in matched
    assert sc.read(d).tagged_at is not None
    for path in d.glob("*.m4a"):
        assert formats.read_owned(path)["mb_album_id"] == release["id"]
        assert formats.read_cover(path) == (big, "image/png")

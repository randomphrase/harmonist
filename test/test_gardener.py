"""Tests for the update-available detector (#287).

The verdict is *"would a re-tag change an owned tag?"*, derived from the files on
disk against the release MusicBrainz last gave us. These pin the four answers
that are easy to get subtly wrong — no update, an update, an update that was
taken back upstream, and a structural change — plus the two properties the
feature rests on: the warm-up costs no MusicBrainz requests, and a flag survives
a rescan of an album nothing touched.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import re
import shutil
import threading
import time
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from mutagen.mp4 import MP4

from harmonist import (
    activity,
    activity_store,
    gardener,
    mb_cache,
    mb_client,
    mb_lookup,
    progress,
    request_load,
    scanner,
    tagger,
)
from harmonist import sidecar as sc
from harmonist.config import GardenerConfig
from harmonist.formats import owned
from harmonist.models import Album, AlbumState, Sidecar
from harmonist.transforms import ArtistNames, TaggingChoices, TagTransform
from harmonist.web.scan_runner import ScanRunner
from test.async_sweep import async_release_stubs, run_pass, sweep
from test.helpers import finish_writes, write_picard_video

pytestmark = pytest.mark.usefixtures("async_release_stubs")
__all__ = ["async_release_stubs"]

SINE_M4A = Path(__file__).parent / "fixtures" / "sine.m4a"


def _observed(result, album):
    values = (
        [a.album for a in result.assessments]
        if isinstance(result, gardener.PassResult)
        else result.albums
    )
    return next((a for a in values if a.revision is album.revision), album)


def _release(title: str = "Test Album", *, tracks: int = 1, mbid: str = "rel-aaa") -> dict:
    """A minimal release the tagger can write from, in musicbrainzngs' shape."""
    return {
        "id": mbid,
        "title": title,
        "status": "Official",
        "artist-credit": [
            {"artist": {"id": "art-aaa", "name": "Test Artist", "sort-name": "Artist, Test"}}
        ],
        "release-group": {"id": "rg-aaa", "primary-type": "Album"},
        "medium-list": [
            {
                "position": "1",
                "format": "Digital Media",
                "track-list": [
                    {
                        "id": f"rt-{i:03d}",
                        "position": str(i),
                        "title": f"Track {i}",
                        "recording": {"id": f"rec-{i:03d}", "title": f"Track {i}"},
                    }
                    for i in range(1, tracks + 1)
                ],
            }
        ],
    }


def _album_dir(
    root: Path, *, tracks: int = 1, name: str = "Test Album", source: Path = SINE_M4A
) -> Path:
    d = root / "Test Artist" / name
    d.mkdir(parents=True)
    for i in range(1, tracks + 1):
        shutil.copy(source, d / f"{i:02d} Track {i}.m4a")
    return d


def _flag(album: Album, release: dict) -> bool:
    """Look at `album` against `release` and report the verdict.

    Asserts go through the flag rather than `refresh_flag`'s return value on
    purpose: the return is the *plan*, which is None both for an album that
    could not be read and for one whose tracklist no longer fits — two opposite
    verdicts. `update_available` is the single answer, and it is what the
    Library reads.
    """
    album = gardener.refresh_flag(album, release).album
    return album.update_available


def _tagged(
    root: Path,
    release: dict,
    *,
    tracks: int = 1,
    name: str = "Test Album",
    source: Path = SINE_M4A,
) -> Album:
    """An album tagged from `release`, as the scanner sees it afterwards."""
    d = _album_dir(root, tracks=tracks, name=name, source=source)
    tagger.tag_album(d, release)
    sc.write(d, Sidecar(mb_release_id=release["id"], tagged_at=datetime.now(UTC)))
    return next(a for a in scanner.scan(root) if a.path == d)


def test_an_album_carrying_what_musicbrainz_says_has_no_update(tmp_path):
    """The baseline the whole filter depends on. If a freshly tagged album read
    as having an update, every album in the library would, and the filter would
    be a list of everything."""
    release = _release()
    album = _tagged(tmp_path, release)

    assert _flag(album, release) is False


def test_an_edit_upstream_is_an_update(tmp_path):
    """The case the feature exists for: MusicBrainz moved, the files didn't."""
    album = _tagged(tmp_path, _release())

    assert _flag(album, _release("Test Album (remastered)")) is True


def test_an_edit_that_was_taken_back_upstream_leaves_nothing_outstanding(tmp_path):
    """A → B → A. The flag is derived from disk-vs-MusicBrainz, so a reverted
    edit clears itself; a verdict taken from "the payload changed since we last
    looked" would flag this album and keep flagging it, because something did
    change every time we asked."""
    original = _release()
    album = _tagged(tmp_path, original)

    assert _flag(album, _release("Test Album (remastered)")) is True
    assert _flag(album, original) is False
    assert album.update_available is False


def test_the_flag_is_judged_under_the_users_transforms(tmp_path):
    """The check plans what a re-tag would REALLY write (#685), so an album
    already carrying the spelling the user chose has nothing outstanding. Judged
    as though every transform were off, the same album would be flagged to have
    its disambiguation taken away — on every album that has one, for every user
    who turned the transform on.
    """
    disambiguated = {**_release(), "disambiguation": "expanded edition"}
    chosen = TaggingChoices(transforms=frozenset({TagTransform.ALBUM_DISAMBIGUATION}))
    d = _album_dir(tmp_path)
    tagger.tag_album(d, disambiguated, tagging=chosen)
    sc.write(d, Sidecar(mb_release_id="rel-aaa", tagged_at=datetime.now(UTC)))
    album = next(a for a in scanner.scan(tmp_path) if a.path == d)

    gardener.configure(lambda: chosen)

    assert _flag(album, disambiguated) is False

    gardener.configure(lambda: TaggingChoices())

    album = gardener.refresh_flag(album, disambiguated).album
    assert album.update_available is True
    assert album.update_significance == owned.Significance.SETTINGS


def test_the_release_growing_a_track_is_an_update_not_an_error(tmp_path):
    """`plan_album` refuses an album whose file count no longer matches the
    tracklist. That refusal IS the finding — a structural change is the loudest
    thing MusicBrainz can do to an album — and treating it as a failure would
    hide exactly the case the user most needs to see."""
    album = _tagged(tmp_path, _release())

    assert _flag(album, _release(tracks=2)) is True


def test_an_unreadable_file_leaves_the_flag_as_it_was(tmp_path):
    """ "I could not tell" is not "nothing to take". A network mount blinking
    must not quietly empty the filter — the previous answer stands until
    something can read the files again."""
    release = _release()
    album = _tagged(tmp_path, release)
    album = gardener.refresh_flag(album, _release("Test Album (remastered)")).album
    assert album.update_available is True

    (album.path / "01 Track 1.m4a").write_bytes(b"not an m4a at all")

    assert _flag(album, release) is True  # unchanged, not cleared


def test_the_warm_up_rebuilds_flags_without_asking_musicbrainz(tmp_path, monkeypatch):
    """The restart story. Both inputs to the verdict outlive the process — the
    payload in `mb_release_cache`, the tags on disk — so the flags come back for
    free. Any live fetch here would be a rate-limited request spent per album on
    something a restart triggers.

    The stored row is deliberately **stale**, because that is the state a
    restart actually finds it in: the TTL is an hour and the process has been
    down all night. A warm-up built on `fetch_release` would look correct
    against a fresh row and go to the network for every album in the field.
    """
    activity_store.init(tmp_path / "activity.db")
    album = _tagged(tmp_path, _release())
    # What MusicBrainz last told us, stored as `fetch_release` would have.
    activity_store.store_release(
        "rel-aaa",
        "+".join(sorted(mb_lookup.RELEASE_INCLUDES)),
        _release("Test Album (remastered)"),
    )
    conn = activity_store._ensure()
    conn.execute(
        "UPDATE mb_release_cache SET fetched_at = ?",
        ((datetime.now(UTC) - timedelta(days=7)).isoformat(),),
    )
    conn.commit()

    def _no_requests(*a: object, **k: object) -> dict:
        raise AssertionError("the warm-up fetched from MusicBrainz")

    monkeypatch.setattr(mb_lookup, "fetch_release", _no_requests)

    checked = run_pass(gardener.warm_from_cache_async, [album], ignored={})
    assert checked.flagged == 1
    album = _observed(checked, album)
    assert album.update_available is True


def test_a_second_warm_up_changes_nothing(tmp_path, monkeypatch):
    """Idempotency, which under a background pass is what stops a nightly job
    becoming a nightly stream of noise. Running it twice reaches the same verdict
    and adds nothing — no second flag, no feed entry, no write of any kind, since
    the whole operation is a read and an in-memory assignment."""
    activity_store.init(tmp_path / "activity.db")
    album = _tagged(tmp_path, _release())
    activity_store.store_release(
        "rel-aaa",
        "+".join(sorted(mb_lookup.RELEASE_INCLUDES)),
        _release("Test Album (remastered)"),
    )
    monkeypatch.setattr(
        mb_lookup, "fetch_release", lambda *a, **k: pytest.fail("warm-up went to MusicBrainz")
    )

    first = run_pass(gardener.warm_from_cache_async, [album], ignored={})
    album = _observed(first, album)
    events_after_first = len(activity_store.recent(50))

    assert (
        run_pass(gardener.warm_from_cache_async, [album], ignored={}).flagged == first.flagged == 1
    )
    assert album.update_available is True
    assert len(activity_store.recent(50)) == events_after_first


def test_the_warm_up_leaves_an_album_musicbrainz_was_never_asked_about(tmp_path):
    """No stored payload means no baseline, which is not the same as "no update".
    The album stays unflagged rather than being guessed at either way."""
    activity_store.init(tmp_path / "activity.db")
    album = _tagged(tmp_path, _release())

    assert run_pass(gardener.warm_from_cache_async, [album], ignored={}).flagged == 0
    assert album.update_available is False


def test_the_warm_up_skips_an_album_with_no_release_of_its_own(tmp_path):
    """An unlinked album has nothing to compare against — and `stored_release`
    must not be handed a None mbid to look up."""
    activity_store.init(tmp_path / "activity.db")
    d = _album_dir(tmp_path)
    album = next(a for a in scanner.scan(tmp_path) if a.path == d)
    assert album.sidecar is None

    assert run_pass(gardener.warm_from_cache_async, [album], ignored={}).flagged == 0


def test_the_warm_up_closes_with_the_counts_the_page_shows(tmp_path):
    """The status bar's closing line counted every flag it set, so it read "286
    albums have a tag update" beside an Inbox of 31, and neither the Inbox nor
    the Library's Tag updates filter showed 286 (#818). It names the albums the
    filter lists, which leaves out an ignored update, and how many of them are
    in the Inbox, which leaves out one about to be applied and keeps one
    auto-apply had to hold back."""
    activity_store.init(tmp_path / "activity.db")
    albums = {}
    for name in ("Ignored", "Applied", "Held"):
        release = _release(mbid=f"rel-{name}")
        albums[name] = _tagged(tmp_path, release, name=name)
        _store({**release, "title": "Test Album (remastered)"})
    stored = mb_cache.stored_release("rel-Ignored")
    assert stored is not None
    ignored = {
        albums["Ignored"].id: activity_store.IgnoredUpdate(
            albums["Ignored"].id, gardener.release_version(stored) or "", datetime.now(UTC)
        )
    }

    gardener.configure_routing(lambda: GardenerConfig(apply_up_to=owned.Significance.IDENTITY))

    checked = run_pass(
        gardener.warm_from_cache_async,
        list(albums.values()),
        ignored=ignored,
        held=lambda album: album.id == albums["Held"].id,
    )

    assert all(a.update_significance == owned.Significance.IDENTITY for a in checked.albums)
    finished = progress.status()["finished"]
    assert finished["label"] == "Checking for tag updates"
    assert finished["message"] == "2 albums have a tag update, 1 for review"


async def _scan_via_runner(runner: ScanRunner) -> None:
    runner.attach_loop()
    for _ in range(300):
        if runner.has_completed():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("background scan never completed")


def test_the_flag_survives_a_rescan_of_an_untouched_album(tmp_path):
    """The flag lives on the Album the snapshot holds, and a rescan rebuilds that
    snapshot — so this is what makes it usable at all rather than something that
    evaporates on the next hourly sweep. `resolve_dir` returns the cached Album
    on a signature hit and `merge_by_identity` passes a single-directory album
    straight through, so an album nothing touched is the same object with its
    flag intact.
    """
    _tagged(tmp_path, _release())
    runner = ScanRunner(tmp_path)
    asyncio.run(_scan_via_runner(runner))
    runner.albums()[0].update_available = True

    rescanned = runner.scan_now()  # the same walk the hourly rescan makes

    assert rescanned[0].update_available is True


def test_a_retag_clears_the_flag_by_rebuilding_the_album(tmp_path):
    """The other half of that: an album whose files changed is rebuilt from
    scratch, so taking the update drops the flag with no bookkeeping. This is why
    nothing has to remember to clear it."""
    release = _release()
    album_dir = _tagged(tmp_path, release).path
    runner = ScanRunner(tmp_path)
    asyncio.run(_scan_via_runner(runner))
    runner.albums()[0].update_available = True

    tagger.tag_album(album_dir, _release("Test Album (remastered)"))

    assert runner.scan_now()[0].update_available is False


def _join(thread_name: str) -> None:
    for thread in threading.enumerate():
        if thread.name == thread_name:
            thread.join(timeout=10)


def test_an_edit_that_does_not_take_the_update_keeps_the_flag_through_a_rescan(
    tmp_path, monkeypatch
):
    """#758. Rebuilding an album clears its flag, which is right when the edit
    took the update and wrong in every other case: a genre set in another tool
    leaves MusicBrainz's update exactly as outstanding as it was. The rescan
    re-judges what it rebuilt from the stored release, so the album stays in the
    filter without anyone opening it, and without a request spent on it."""
    from harmonist.config import BandcampConfig, Config, PathsConfig, ServerConfig, TestConfig
    from harmonist.web.main import create_app

    music = tmp_path / "music"
    (tmp_path / "config").mkdir()
    cfg = Config(
        paths=PathsConfig(config_dir=tmp_path / "config", music_dir=music),
        bandcamp=BandcampConfig(),
        server=ServerConfig(),
        test=TestConfig(mode="fixture"),
    )
    album_dir = _tagged(music, _release()).path
    monkeypatch.setattr(
        mb_lookup, "fetch_release", lambda *a, **k: pytest.fail("the re-check went to MusicBrainz")
    )
    runner: ScanRunner = create_app(cfg).state.scan_runner
    # After `create_app`, which opens the store the app reads.
    _store(_release("Test Album (remastered)"))

    async def go() -> None:
        runner.jobs.attach_loop()
        try:
            await _scan_via_runner(runner)
            await runner.jobs.wait_idle()
            [before] = runner.albums()
            assert before.update_available is True

            audio = MP4(next(album_dir.glob("*.m4a")))
            audio["\xa9gen"] = ["Ambient"]  # not a tag Harmonist owns
            audio.save()
            runner._kick()
            assert runner._task is not None
            await runner._task
            await runner.jobs.wait_idle()

            [after] = runner.albums()
            assert after is not before  # the edit really did rebuild it
        finally:
            await runner.close()
            await runner.jobs.close()

    asyncio.run(go())

    assert runner.albums()[0].update_available is True
    assert runner.albums()[0].update_significance is not None


# ---------------------------------------------------------------------------
# Through the web layer (#287's actual errand)
# ---------------------------------------------------------------------------
#
# These need the ScanRunner engaged, and that is not incidental: the flag lives
# on the Album the snapshot holds, so a route can only record it somewhere
# durable when there IS a snapshot. Without the runner every request rescans
# and builds fresh Albums, which is what `_albums` does in the plain `client`
# fixture — a flag set by one request would be gone by the next, and a test
# there would be asserting about a configuration production never runs in.


@pytest.fixture
def engaged(tmp_path):
    """A TestClient whose app reads a persistent library snapshot, as production
    does. Returns `(client, runner)`."""
    from harmonist.config import BandcampConfig, Config, PathsConfig, ServerConfig, TestConfig

    music = tmp_path / "music"
    music.mkdir(parents=True)
    (tmp_path / "config").mkdir(parents=True)
    cfg = Config(
        paths=PathsConfig(config_dir=tmp_path / "config", music_dir=music),
        bandcamp=BandcampConfig(),
        server=ServerConfig(),
        test=TestConfig(mode="fixture"),
    )
    activity_store.init(tmp_path / "activity.db")
    with ExitStack() as stack:
        yield cfg, lambda: _engage(cfg, stack)


def _engage(cfg, stack):
    from fastapi.testclient import TestClient

    from harmonist.web.main import create_app

    app = create_app(cfg)
    runner: ScanRunner = app.state.scan_runner
    # HX-Request for the CSRF middleware, exactly as the other web fixtures do.
    client = stack.enter_context(TestClient(app, headers={"HX-Request": "true"}))
    client.portal.call(_scan_via_runner, runner)
    client.portal.call(runner.jobs.wait_idle)
    return client, runner


def test_opening_an_album_records_that_it_has_an_update(engaged, monkeypatch):
    """The whole of this increment's usefulness before the background pass
    exists (#270): the comparison the album page already runs answers the
    filter's question too, so browsing fills the filter in."""
    cfg, engage = engaged
    _tagged(cfg.paths.music_dir, _release())
    monkeypatch.setattr(
        mb_lookup, "fetch_release", lambda *a, **k: _release("Test Album (remastered)")
    )
    client, runner = engage()
    assert runner.albums()[0].update_available is False

    r = client.get(f"/library/{runner.albums()[0].id}/compare")

    assert r.status_code == 200
    assert runner.albums()[0].update_available is True


def test_the_app_judges_flags_under_its_own_transforms(engaged, monkeypatch):
    """`create_app` is what hands the gardener the user's setting (#685), and
    only a route can show that it does: every unit test above installs the
    reader by hand. Without it the check judges as though the transform were
    off, and an album already carrying the user's chosen spelling is flagged to
    have it taken away.

    Then the setting changes under the running app — the reader is live, not a
    copy taken at startup — and the same album has a Settings update.
    """
    cfg, engage = engaged
    transforms = [TagTransform.ALBUM_DISAMBIGUATION]
    disambiguated = {**_release(), "disambiguation": "expanded edition"}
    d = _album_dir(cfg.paths.music_dir)
    tagger.tag_album(d, disambiguated, tagging=TaggingChoices(transforms=frozenset(transforms)))
    sc.write(d, Sidecar(mb_release_id="rel-aaa", tagged_at=datetime.now(UTC)))
    monkeypatch.setattr(mb_lookup, "fetch_release", lambda *a, **k: disambiguated)
    cfg.tagging.transforms = transforms
    client, runner = engage()

    client.get(f"/library/{runner.albums()[0].id}/compare")

    assert runner.albums()[0].update_available is False

    client.app.state.cfg.tagging.transforms = []
    client.get(f"/library/{runner.albums()[0].id}/compare")

    assert runner.albums()[0].update_significance == owned.Significance.SETTINGS


def _join_recheck(runner) -> None:
    asyncio.run(runner.jobs.wait_idle())


def _save_transforms(client, transforms: list[str], artist_names: str = "variations"):
    return client.post(
        "/settings",
        data={
            "download_format": "flac",
            "max_downloads_per_sync": "5",
            "user_agent": "Harmonist/0.1 ( x@y.z )",
            "gardener_level": "off",
            "folder_cover": "never",
            "transforms": transforms,
            "standardize_artist_names": artist_names,
            "log_level": "info",
        },
    )


def test_saving_an_artist_names_choice_re_checks_the_albums_it_moves(engaged, monkeypatch):
    """#678 through the page: an album credited under a variation and tagged as
    credited gains a Settings update when the user picks "variations", without
    being opened and without a request."""
    cfg, engage = engaged
    release = _release()
    release["artist-credit"][0]["name"] = "Test Artiste"  # a variation
    cfg.tagging.standardize_artist_names = ArtistNames.NONE
    _tagged(cfg.paths.music_dir, release)  # as credited
    monkeypatch.setattr(
        mb_lookup, "fetch_release", lambda *a, **k: pytest.fail("re-check went to MusicBrainz")
    )
    client, runner = engage()
    activity_store.store_release("rel-aaa", "+".join(sorted(mb_lookup.RELEASE_INCLUDES)), release)

    assert _save_transforms(client, [], artist_names="variations").status_code == 200
    _join_recheck(runner)

    assert runner.albums()[0].update_significance == owned.Significance.SETTINGS


def test_saving_a_transform_re_checks_the_albums_it_moves(engaged, monkeypatch):
    """The Library follows the setting without anyone opening the albums (#685).
    The re-check reads the stored release, so it costs no requests — a fetch
    here would be a rate-limited request per album spent on a click in Settings.
    """
    cfg, engage = engaged
    release = {**_release(), "disambiguation": "expanded edition"}
    _tagged(cfg.paths.music_dir, release)  # the plain title
    monkeypatch.setattr(
        mb_lookup, "fetch_release", lambda *a, **k: pytest.fail("re-check went to MusicBrainz")
    )
    client, runner = engage()
    # After `create_app`, which opens the store the app reads.
    activity_store.store_release("rel-aaa", "+".join(sorted(mb_lookup.RELEASE_INCLUDES)), release)
    assert runner.albums()[0].update_available is False

    assert _save_transforms(client, ["album_disambiguation"]).status_code == 200
    _join_recheck(runner)

    assert runner.albums()[0].update_significance == owned.Significance.SETTINGS

    assert _save_transforms(client, []).status_code == 200
    _join_recheck(runner)

    assert runner.albums()[0].update_available is False


def test_the_re_check_reads_only_albums_the_change_can_move(tmp_path, monkeypatch):
    """A release with no disambiguation has one title under either setting, so
    re-reading its files would be a whole-library pass over a network mount for
    nothing — on a click in Settings."""
    activity_store.init(tmp_path / "activity.db")
    plain = _tagged(tmp_path, _release(mbid="rel-plain"), name="Plain")
    disambiguated = {**_release(mbid="rel-dis"), "disambiguation": "expanded edition"}
    moved = _tagged(tmp_path, disambiguated, name="Disambiguated")
    key = "+".join(sorted(mb_lookup.RELEASE_INCLUDES))
    activity_store.store_release("rel-plain", key, _release(mbid="rel-plain"))
    activity_store.store_release("rel-dis", key, disambiguated)
    looked: list[Path] = []
    real = gardener.plan_for

    def _counting(album: Album, release: dict, **kwargs) -> tagger.AlbumPlan:
        looked.append(album.path)
        return real(album, release, **kwargs)

    monkeypatch.setattr(gardener, "plan_for", _counting)

    checked = run_pass(
        gardener.recheck_for_settings_async, [plain, moved], TaggingChoices(), _disambiguating()
    )
    plain = _observed(checked, plain)
    moved = _observed(checked, moved)

    assert looked == [moved.path]


def test_the_library_filter_narrows_to_albums_with_an_update(engaged, monkeypatch):
    """And the filter is what makes that reachable without opening fifty pages."""
    cfg, engage = engaged
    _tagged(cfg.paths.music_dir, _release())
    # A second album whose TITLE differs, because a tile renders the album title
    # from the tags — two fixtures tagged from the same release are indis-
    # tinguishable in the HTML, and the "not in" half of this test would then
    # hold no matter what the filter did.
    other = _release("Untouched Album") | {"id": "rel-bbb"}
    d = cfg.paths.music_dir / "Test Artist" / "Untouched"
    d.mkdir(parents=True)
    shutil.copy(SINE_M4A, d / "01 Track 1.m4a")
    tagger.tag_album(d, other)
    sc.write(d, Sidecar(mb_release_id="rel-bbb", tagged_at=datetime.now(UTC)))
    client, runner = engage()
    next(a for a in runner.albums() if a.title == "Test Album").update_available = True

    body = client.get("/library?filter=update-available").text

    assert "Test Album" in body
    assert "Untouched Album" not in body


@pytest.mark.parametrize("significance", [None, *owned.Significance])
def test_a_flagged_album_says_so_on_its_tile(engaged, significance):
    """The filter gathers them; the badge means you meet one while browsing
    rather than only when you go looking (#293).

    The absence half is asserted because a live path produces it: the very same
    template renders the badge for the album beside this one, so this is "the
    badge is conditional", not "a string is missing from the page"."""
    from bs4 import BeautifulSoup

    cfg, engage = engaged
    _tagged(cfg.paths.music_dir, _release())
    other = _release("Untouched Album") | {"id": "rel-bbb"}
    d = cfg.paths.music_dir / "Test Artist" / "Untouched"
    d.mkdir(parents=True)
    shutil.copy(SINE_M4A, d / "01 Track 1.m4a")
    tagger.tag_album(d, other)
    sc.write(d, Sidecar(mb_release_id="rel-bbb", tagged_at=datetime.now(UTC)))
    client, runner = engage()
    flagged = next(a for a in runner.albums() if a.title == "Test Album")
    flagged.update_available = True
    flagged.update_significance = significance

    body = client.get("/library").text

    flagged_tile = BeautifulSoup(_tile_for(body, "Test Album"), "html.parser")
    if significance is None:
        assert flagged_tile.find("span", string=re.compile(r"^\s*Update\s*$")) is not None
    else:
        badge = flagged_tile.select_one(f".sev--{significance}")
        assert badge is not None
        assert significance.value.capitalize() in badge.get_text()
    untouched_tile = BeautifulSoup(_tile_for(body, "Untouched Album"), "html.parser")
    assert untouched_tile.select_one(".sev") is None
    assert untouched_tile.find("span", string=re.compile(r"^\s*Update\s*$")) is None


def _tile_for(body: str, title: str) -> str:
    """The one Library tile for `title`, as HTML.

    Asserting against the whole page would let "Update" match the filter chip
    or anything else on it, so the badge would read as present on every album —
    including the one it must not be on, which is the half of the test with
    something to prove.
    """
    tiles = body.split('<a id="lib-')[1:]
    return next(t for t in tiles if f">{title}</div>" in t)


def test_the_filter_chip_is_dead_until_something_has_an_update(engaged):
    """A chip worth 0 says so before it is picked, rather than answering with an
    empty grid — the same promise the other three filters make, and the reason
    the count is computed on every render. So the chip is a disabled span with
    no link until an album is actually flagged, and a link the moment one is."""
    cfg, engage = engaged
    _tagged(cfg.paths.music_dir, _release())
    client, runner = engage()

    body = client.get("/library").text
    assert "Tag updates" in body  # offered
    assert "filter=update-available" not in body  # but not selectable

    runner.albums()[0].update_available = True

    assert "filter=update-available" in client.get("/library").text


def test_update_categories_partition_the_actionable_queue(engaged, monkeypatch):
    """Counts and rows share the ignore rules, including Settings and a lapsed
    bookmark. Search and pagination must not change that partition (#368)."""
    cfg, engage = engaged
    for level in owned.Significance:
        for prefix in ("Focus", "Ignored"):
            title = f"{prefix} {level}"
            _tagged(cfg.paths.music_dir, _release(title, mbid=title), name=title)
    _tagged(cfg.paths.music_dir, _release("Quiet", mbid="quiet"), name="Quiet")
    _tagged(cfg.paths.music_dir, _release("Returned", mbid="returned"), name="Returned")
    client, runner = engage()
    for album in runner.albums():
        if album.title == "Quiet":
            # A stale significance without a flag must not enter a category.
            album.update_significance = owned.Significance.IDENTITY
            continue
        album.update_available = True
        album.mb_version = "current"
        album.update_significance = (
            owned.Significance.IDENTITY
            if album.title == "Returned"
            else owned.Significance(album.title.split()[1])
        )
        if album.title.startswith("Ignored") or album.title == "Returned":
            activity_store.ignore_update(
                album.id,
                release_version="previous" if album.title == "Returned" else "current",
            )
    monkeypatch.setattr(
        mb_lookup, "fetch_release", lambda *a, **k: pytest.fail("filter fetched MusicBrainz")
    )

    rollup = client.get("/library?filter=update-available")
    assert rollup.context["total_shown"] == 7
    categories = rollup.context["update_filters"]
    assert {f["significance"] for f in categories} == set(owned.Significance)
    assert sum(f["count"] for f in categories) == 7
    seen: list[str] = []
    for level in owned.Significance:
        response = client.get(f"/library?filter=update-{level}")
        titles = {a.title for a in response.context["rows"]}
        expected = {f"Focus {level}"}
        if level == owned.Significance.SETTINGS:
            expected.add("Ignored settings")
        if level == owned.Significance.IDENTITY:
            expected.add("Returned")
        assert titles == expected
        seen.extend(a.id for a in response.context["rows"])
    assert len(seen) == len(set(seen)) == 7

    searched = client.get("/library?filter=update-identity&q=Focus&limit=1")
    assert [a.title for a in searched.context["rows"]] == ["Focus identity"]
    assert sum(f["count"] for f in searched.context["update_filters"]) == 5
    assert all(f["count"] == 1 for f in searched.context["update_filters"])
    assert 'filter=update-structure&q=Focus"' in searched.text


def test_update_category_navigation_survives_empty_results_and_paging(engaged):
    from bs4 import BeautifulSoup

    cfg, engage = engaged
    for i in range(3):
        title = f"Album {i}"
        _tagged(cfg.paths.music_dir, _release(title, mbid=f"rel-{i}"), name=title)
    client, runner = engage()
    for album in runner.albums():
        album.update_available = True
        album.update_significance = owned.Significance.IDENTITY

    body = client.get("/library?filter=update-identity&limit=1&page=2").text
    assert 'aria-label="Tag update filters"' in body
    assert 'hx-get="/library?page=3&limit=1&filter=update-identity"' in body
    assert 'name="filter" value="update-identity"' in body
    assert 'from_filter=update-identity"' in body
    assert 'filter=update-available"' in body  # return to the whole update queue
    assert 'id="library-update-menu" popover' in client.get("/library").text

    # A saved category URL keeps its menu when its last update has gone away.
    for album in runner.albums():
        album.update_available = False
        album.update_significance = None
    for path in ("/library", "/?tab=library"):
        response = client.get(f"{path}{'&' if '?' in path else '?'}filter=update-identity")
        assert 'aria-label="Tag update filters"' in response.text
        assert "No albums match this filter." in response.text
        assert "Show all 3 albums" in response.text
        menu = BeautifulSoup(response.text, "html.parser").select_one("#library-update-menu")
        assert menu is not None
        assert {
            label.get_text(strip=True)
            for label in menu.select('[aria-disabled="true"] .library-update-label')
        } == {"All updates", "Structure", "Enrichment", "Cosmetic", "Settings"}


@pytest.mark.parametrize("mbid", ["rel-aaa"])
def test_stored_release_reads_the_store_and_never_the_network(tmp_path, monkeypatch, mbid):
    """`stored_release` is the warm-up's whole budget guarantee, so it is worth
    pinning apart from its caller: a miss returns None rather than fetching."""
    activity_store.init(tmp_path / "activity.db")
    monkeypatch.setattr(
        mb_lookup,
        "fetch_release",
        lambda *a, **k: pytest.fail("stored_release went to MusicBrainz"),
    )

    assert mb_cache.stored_release(mbid) is None

    stored = _release()
    activity_store.store_release(mbid, "+".join(sorted(mb_lookup.RELEASE_INCLUDES)), stored)

    assert mb_cache.stored_release(mbid) == copy.deepcopy(stored)


def test_a_picard_tagged_album_does_not_flag_on_the_release_type(tmp_path):
    """Picard writes `MusicBrainz Album Type` lowercase, as it does the status.
    Harmonist wrote the status the same way and the type verbatim from
    MusicBrainz, so every Picard-tagged album in an adopted library differed on
    that one field forever — ~90% of a real library, and `mb_album_type` is
    classified Identity, so the gardener would have sent all of it to the Inbox
    on its first night (#290).
    """
    from mutagen.mp4 import MP4

    from harmonist.tagger import ATOM_MB_ALBUM_TYPE

    release = _release()
    album = _tagged(tmp_path, release)
    # What Picard leaves on disk, which is what an adopted library carries.
    f = MP4(album.path / "01 Track 1.m4a")
    f[ATOM_MB_ALBUM_TYPE] = [b"album"]
    f.save()

    assert _flag(album, release) is False


def test_a_library_that_predates_album_artists_is_not_flagged_by_it(tmp_path):
    """#337, and the reason it was found: an entire dogfood library reported an
    update whose only differing field was `Album artists`.

    `albumartists` is new in Picard too — `PICARD-700`, 2026-08-25, in
    `3.0.0rc1` only — so NO existing library carries it, however it was tagged.
    One IDENTITY-classified field therefore put every album in the Inbox, which
    is exactly the shape `owned.py` warns about (#283, #290).

    On a single-artist credit the tag is pure redundancy: `album_artist` already
    says it, and a player that lacks the list falls back to the phrase. So its
    absence is not a reason to re-tag.
    """
    from mutagen.mp4 import MP4

    from harmonist.tagger import ATOM_ALBUM_ARTISTS

    release = _release()
    album = _tagged(tmp_path, release)
    # What every library tagged before last week looks like.
    f = MP4(album.path / "01 Track 1.m4a")
    del f[ATOM_ALBUM_ARTISTS]
    f.save()

    assert _flag(album, release) is False


def test_a_collaboration_missing_album_artists_IS_flagged(tmp_path):
    """The control, and the half that keeps the exemption honest.

    With two artists credited the tag is load-bearing rather than redundant: the
    joined phrase cannot be split safely — "Nick Cave & the Bad Seeds" is ONE
    artist containing an ampersand — so a player has no way to recover the names
    without it. Absent there, it IS a reason to re-tag.
    """
    from mutagen.mp4 import MP4

    from harmonist.tagger import ATOM_ALBUM_ARTISTS

    release = _release()
    release["artist-credit"] = [
        {"artist": {"id": "art-aaa", "name": "Jane", "sort-name": "Jane"}, "name": "Jane"},
        " & ",
        {"artist": {"id": "art-bbb", "name": "John", "sort-name": "John"}, "name": "John"},
    ]
    album = _tagged(tmp_path, release)
    f = MP4(album.path / "01 Track 1.m4a")
    del f[ATOM_ALBUM_ARTISTS]
    f.save()

    assert _flag(album, release) is True


def test_a_wrong_album_artists_is_always_flagged(tmp_path):
    """The exemption is for an ABSENCE, never for a disagreement. A single-artist
    album whose list names somebody else is wrong, and stays a finding."""
    from mutagen.mp4 import MP4

    from harmonist.tagger import ATOM_ALBUM_ARTISTS

    release = _release()
    album = _tagged(tmp_path, release)
    f = MP4(album.path / "01 Track 1.m4a")
    f[ATOM_ALBUM_ARTISTS] = [b"Somebody Else"]
    f.save()

    assert _flag(album, release) is True


# ---------------------------------------------------------------------------
# Explaining the flag (#291)
# ---------------------------------------------------------------------------


def test_the_plan_renders_the_same_rows_as_a_history_entry(tmp_path):
    """One renderer, two questions — *what did that tagging change?* and *what
    would this one change?* — so an update waiting on an album reads exactly like
    the History entry it becomes. Two views of one plan would drift, and the one
    nobody was looking at would be the one that went wrong."""
    from harmonist import tag_history

    album = _tagged(tmp_path, _release())
    plan = gardener.refresh_flag(album, _release("Test Album (remastered)")).plan
    assert plan is not None

    rows = tag_history.from_plan(plan, album.path, sorted(album.path.glob("*.m4a")))

    assert [(r.label, r.before, r.after) for r in rows] == [
        ("Album", "Test Album", "Test Album (remastered)")
    ]


def test_reach_counts_every_file_not_just_the_changed_ones(tmp_path):
    """`summarise` takes its total from the record count, so handing it only the
    files the plan touches would report "all tracks" for a field that moved on
    one of three."""
    from mutagen.mp4 import MP4

    from harmonist import tag_history
    from harmonist.tagger import ATOM_TITLE

    release = _release(tracks=3)
    album = _tagged(tmp_path, release, tracks=3)
    # One track's title drifts; the other two already match MusicBrainz.
    f = MP4(album.path / "02 Track 2.m4a")
    f[ATOM_TITLE] = ["Trak 2"]
    f.save()

    plan = gardener.refresh_flag(album, release).plan
    assert plan is not None
    rows = tag_history.from_plan(plan, album.path, sorted(album.path.glob("*.m4a")))

    # Named rather than counted since #820, which it can only be while the
    # total is larger than the changed files: with only those it reads "1 track".
    assert [(r.label, r.reach) for r in rows] == [("Title", "track 2")]


def test_a_planned_change_names_its_track_by_disc_and_position(tmp_path):
    """#820: each per-track line of a waiting update is numbered as its History
    record will be, disc and track, not by the file's place in the folder: the
    first track of a second disc is "2-1", where file order called it "3"."""
    from harmonist import tag_history

    release = _release(tracks=2)
    release["medium-list"].append(
        {
            "position": "2",
            "format": "Digital Media",
            "track-list": [
                {
                    "id": f"rt-{i:03d}",
                    "position": str(i - 2),
                    "title": f"Track {i}",
                    "recording": {"id": f"rec-{i:03d}", "title": f"Track {i}"},
                }
                for i in (3, 4)
            ],
        }
    )
    album = _tagged(tmp_path, release, tracks=4)
    retitled = copy.deepcopy(release)
    retitled["medium-list"][0]["track-list"][1]["title"] = "Track 2 (edit)"
    retitled["medium-list"][1]["track-list"][0]["title"] = "Track 3 (edit)"

    plan = gardener.refresh_flag(album, retitled).plan
    assert plan is not None
    rows = tag_history.from_plan(plan, album.path, sorted(album.path.glob("*.m4a")))

    title = next(r for r in rows if r.field == "title")
    assert [(v.position, v.after) for v in title.variants] == [
        ("1-2", "Track 2 (edit)"),
        ("2-1", "Track 3 (edit)"),
    ]


def test_the_album_page_explains_an_update_the_comparison_cannot_show(engaged, monkeypatch):
    """The bug this closes: a re-tag can change tags the page has no other place
    for — so without a surface for them the album sits under Update available and
    reads as matching on every row shown.

    An ISRC MusicBrainz has filled in is the everyday one. MusicBrainz filled the
    SAME one in for the whole album, so every track reads the same way and "which
    track" has no answer to give: no column after #309, and since #360 the single
    line that IS the whole fact is drawn in the band under the tracklist rather
    than in the re-tag box two sections up.
    `test_a_per_track_change_lands_on_its_own_row` is the other half of that
    decision, and the two are only worth reading together.

    Asserted through the band's own markup, because "the page explains it" is the
    claim and the band is now where the explanation is.
    """
    cfg, engage = engaged
    _tagged(cfg.paths.music_dir, _release(tracks=3), tracks=3)
    filled_in = copy.deepcopy(_release(tracks=3))
    for track in filled_in["medium-list"][0]["track-list"]:
        track["recording"]["isrc-list"] = ["GBAYE0000123"]
    monkeypatch.setattr(mb_lookup, "fetch_release", lambda *a, **k: filled_in)
    client, runner = engage()

    body = client.get(f"/library/{runner.albums()[0].id}/compare").text

    assert runner.albums()[0].update_available is True
    assert "The same on every track" in body
    assert "<dt>ISRC</dt>" in body
    assert "GBAYE0000123" in body, "and the value a re-tag would write"
    assert not re.search(r"<th [^>]*>\s*ISRC\s*</th>", body), "no column: it says the same thing"
    # Nothing here is a REPLACEMENT — the files carry no ISRC and everything else
    # matches — so no row may draw a struck-through "before". The band's value
    # falls back to MusicBrainz's reading when no file carries the tag, which is
    # right for agreement and would otherwise render this addition as "GBAYE…
    # → GBAYE…", a change from itself.
    assert "track-foot__was" not in body


def test_a_uniform_per_track_change_shows_both_sides_under_the_tracklist(engaged, monkeypatch):
    """#360's reported case, end to end: MusicBrainz has corrected a sort name.

    Every track already carries one, so this is a REPLACEMENT rather than the
    fill-in above, and the band has to show what a re-tag would take away as well
    as what it would write — otherwise the row reads as a value the album already
    has. It used to be stated in the re-tag box, two sections up, under a heading
    calling it one of the "other tags a re-tag would change".
    """
    cfg, engage = engaged
    _tagged(cfg.paths.music_dir, _release(tracks=2), tracks=2)
    corrected = copy.deepcopy(_release(tracks=2))
    corrected["artist-credit"][0]["artist"]["sort-name"] = "Test Artist"
    monkeypatch.setattr(mb_lookup, "fetch_release", lambda *a, **k: corrected)
    client, runner = engage()

    body = client.get(f"/library/{runner.albums()[0].id}/compare").text

    band = body[body.index("track-foot") :]
    assert "<dt>Artist sort</dt>" in band
    # Read as text, because since #386 the band marks what changed INSIDE a
    # value the way the album panel does — "Artist, Test" reaches the page as
    # `Artist<em class="diff-run">, Test</em>`, and a substring match on the raw
    # HTML would now fail for a row that is drawn correctly.
    said = re.sub(r"<[^>]+>", "", band)
    assert "Artist, Test" in said, "what the files carry, on its way out"
    assert "Test Artist" in said, "and what a re-tag would write"


def _credited(release: dict, credits: list[dict[str, list[str]]]) -> dict:
    """`release` with each track performing a work of its own title, whose
    people are credited on it as `{"composer": [...], "lyricist": [...], …}`."""
    credited = copy.deepcopy(release)
    tracks = credited["medium-list"][0]["track-list"]
    for n, (track, people) in enumerate(zip(tracks, credits, strict=True), 1):
        track["recording"]["work-relation-list"] = [
            {
                "type": "performance",
                "work": {
                    "id": f"work-{n}",
                    "title": track["title"],
                    "artist-relation-list": [
                        {
                            "type": kind,
                            "artist": {
                                "id": f"art-{name.split()[0].lower()}",
                                "name": name,
                                "sort-name": ", ".join(reversed(name.split())),
                            },
                        }
                        for kind, names in people.items()
                        for name in names
                    ],
                },
            }
        ]
    return credited


def _visible_headings(soup) -> list[str]:
    """The tracklist's column headings, less the identifier columns that start
    hidden behind Show identifiers (#319)."""
    return [
        th.get_text(" ", strip=True)
        for th in soup.select("table.track-diff thead th")
        if "track-diff__id" not in th.get("class", [])
    ]


def test_a_credit_arriving_is_one_linked_line_per_credit(engaged, monkeypatch):
    """#863, #948. Files tagged before #680 carry no credits, so on an album
    whose tracks each have their own composer, all seven credit tags differ
    track by track. Composer sort and the two id tags are the same people and
    works as Composer and Work, so the Composer line in the Credits column
    (#1101) and the Work column (#1035) state them: each name links to the id a
    re-tag would write, and the sort name is on the link."""
    cfg, engage = engaged
    _tagged(cfg.paths.music_dir, _release(tracks=2), tracks=2)
    credited = _credited(
        _release(tracks=2),
        [
            {"composer": ["Ann Lee"], "lyricist": ["Bo Day"]},
            {"composer": ["Cy Fox"], "lyricist": ["Di Ray"]},
        ],
    )
    monkeypatch.setattr(mb_lookup, "fetch_release", lambda *a, **k: credited)
    client, runner = engage()

    from bs4 import BeautifulSoup

    soup = BeautifulSoup(
        client.get(f"/library/{runner.albums()[0].id}/compare").text, "html.parser"
    )

    assert _visible_headings(soup)[2:] == ["Work", "Credits", "Length"], "one for the people"
    track = soup.select("tbody.track-diff__track")[1]
    second = track.select_one("td.track-diff__credit-cell")
    assert [dt.get_text(strip=True) for dt in second.select("dt")] == ["Composer", "Lyricist"]
    composer = second.select_one('a[href="https://musicbrainz.org/artist/art-cy"]')
    assert composer.get_text() == "Cy Fox"
    assert "Fox, Cy" in str(composer.get("title")), "the sort name a re-tag would write"
    # Added, so on the track's own row as its credits are, not the line under it (#1103).
    work = track.find("tr").select_one('a[href="https://musicbrainz.org/work/work-2"]')
    assert work.get_text() == "Track 2"
    lyricist = second.select_one('a[href="https://musicbrainz.org/artist/art-di"]')
    assert lyricist.get_text() == "Di Ray"


def test_every_credit_is_stated_beside_its_own_track(engaged, monkeypatch):
    """#863, #948, #1101. Work, Composer, Lyricist and Writer each change per
    track here. As a column each, the table took three and the fourth went to a
    line under each track; listed, the people share one Credits column that
    competes for no slot, and Work takes the slot they leave (#1035)."""
    cfg, engage = engaged
    _tagged(cfg.paths.music_dir, _release(tracks=2), tracks=2)
    credited = _credited(
        _release(tracks=2),
        [
            {"composer": ["Ann Lee"], "lyricist": ["Bo Day"], "writer": ["Gil Orr"]},
            {"composer": ["Cy Fox"], "lyricist": ["Di Ray"], "writer": ["Hal Ito"]},
        ],
    )
    monkeypatch.setattr(mb_lookup, "fetch_release", lambda *a, **k: credited)
    client, runner = engage()

    from bs4 import BeautifulSoup

    soup = BeautifulSoup(
        client.get(f"/library/{runner.albums()[0].id}/compare").text, "html.parser"
    )

    assert _visible_headings(soup)[2:] == ["Work", "Credits", "Length"]
    rows = soup.select("tbody.track-diff__track")
    lists = [r.select_one("td.track-diff__credit-cell") for r in rows]
    assert [[dt.get_text(strip=True) for dt in dl.select("dt")] for dl in lists] == [
        ["Composer", "Lyricist", "Writer"],
    ] * 2
    writer = lists[1].select("dd")[2]
    assert writer.select_one('.tag-fields__mb a[href="https://musicbrainz.org/artist/art-hal"]')


def test_a_change_the_band_states_is_marked_as_musicbrainzs(engaged, monkeypatch):
    """#373. The band drew a pending change in purple and nothing else.

    Everywhere else on this page a MusicBrainz reading carries the hexagon, for
    the reason `_mb_value` states in full: colour alone is an accessibility
    failure rather than a style choice. The band rendered through `_field_value`
    instead — the partial WITHOUT the mark — so the one row on the page stating a
    change with no column behind it was the one row not marked as MusicBrainz's.

    The hexagon's tooltip is the other half: "MusicBrainz has this and you don't"
    and "MusicBrainz disagrees with you" are different facts, and this album is
    the first of them — no file carries an ISRC at all.
    """
    cfg, engage = engaged
    _tagged(cfg.paths.music_dir, _release(tracks=3), tracks=3)
    filled_in = copy.deepcopy(_release(tracks=3))
    for track in filled_in["medium-list"][0]["track-list"]:
        track["recording"]["isrc-list"] = ["GBAYE0000123"]
    monkeypatch.setattr(mb_lookup, "fetch_release", lambda *a, **k: filled_in)
    client, runner = engage()

    body = client.get(f"/library/{runner.albums()[0].id}/compare").text
    band = body[body.index("track-foot") :]

    assert "mb-mark" in band, "the hexagon the rest of the page gives a MusicBrainz value"
    assert "Not in your files" in band, "and which of the two facts this row is"


def test_a_tag_a_re_tag_would_drop_does_not_read_as_one_nobody_has(engaged, monkeypatch):
    """#373's other rendering half, and the one that was a contradiction rather
    than an omission.

    Both branches of the band printed `track-foot__absent` — muted italic — so
    "a re-tag drops this" and "nobody has one, and that is agreement" were the
    same three lines apart in the same <dl>. This album shows both at once: the
    files carry ISRCs MusicBrainz has since dropped, and neither side has a disc
    subtitle.
    """
    cfg, engage = engaged
    filled_in = copy.deepcopy(_release(tracks=2))
    for track in filled_in["medium-list"][0]["track-list"]:
        track["recording"]["isrc-list"] = ["GBAYE0000123"]
    _tagged(cfg.paths.music_dir, filled_in, tracks=2)
    monkeypatch.setattr(mb_lookup, "fetch_release", lambda *a, **k: _release(tracks=2))
    client, runner = engage()

    body = client.get(f"/library/{runner.albums()[0].id}/compare").text
    band = body[body.index("track-foot") :]

    assert 'class="tag-fields__removed"' in band, "a re-tag would take this away"
    assert 'class="track-foot__absent">not set' in band, "and this is agreement about nothing"


def test_a_per_track_change_lands_on_its_own_row(engaged, monkeypatch):
    """#309's own complaint, end to end.

    The same field as above, differing DIFFERENTLY per track — which is where the
    box's aggregate stopped being enough: "3 different values → 3 different
    values, all tracks" is true and tells the reader nothing. A column puts each
    one beside the track it belongs to, and the box then has nothing to add.
    """
    cfg, engage = engaged
    _tagged(cfg.paths.music_dir, _release(tracks=3), tracks=3)
    filled_in = copy.deepcopy(_release(tracks=3))
    for i, track in enumerate(filled_in["medium-list"][0]["track-list"], start=1):
        track["recording"]["isrc-list"] = [f"GBAYE000012{i}"]
    monkeypatch.setattr(mb_lookup, "fetch_release", lambda *a, **k: filled_in)
    client, runner = engage()

    body = client.get(f"/library/{runner.albums()[0].id}/compare").text

    assert re.search(r"<th [^>]*>\s*ISRC\s*</th>", body)
    # Each on its own row, and each exactly once — not in a column AND the box.
    for i in (1, 2, 3):
        assert body.count(f"GBAYE000012{i}") == 1
    assert "<dt>ISRC</dt>" not in body


def test_identifiers_are_rendered_short_and_start_hidden(engaged, monkeypatch):
    """#319, at the rung that can see it.

    `compare` decides a column is an identifier; whether that actually reaches
    the markup as a hidden column, a named control and a trimmed id is the
    template's business, and only a rendered response shows it.

    The cap is deliberately not asserted here. Since #319 the identifiers are
    exempt from it, and within one medium the readable per-track tags are title
    (pinned), artist, artist sort and artists — three earnable, which IS the cap.
    A single-disc album can no longer exceed it, so the overflow property lives
    in `test_compare`, where a multi-disc release can be built freely.
    """
    cfg, engage = engaged
    _tagged(cfg.paths.music_dir, _release(tracks=3), tracks=3)
    enriched = copy.deepcopy(_release(tracks=3))
    for medium in enriched["medium-list"]:
        for i, track in enumerate(medium["track-list"], start=1):
            track["recording"]["isrc-list"] = [f"GBAYE000012{i}"]
            track["recording"]["id"] = f"rec-moved-{i}"
            track["artist-credit"] = [
                {"artist": {"id": f"art-moved-{i}", "name": f"Someone Else {i}"}}
            ]
    monkeypatch.setattr(mb_lookup, "fetch_release", lambda *a, **k: enriched)
    client, runner = engage()

    body = client.get(f"/library/{runner.albums()[0].id}/compare").text

    # On the page, in columns of their own — and every cell of them carrying the
    # class that hides them until asked for.
    assert re.search(r"<th [^>]*track-diff__id[^>]*>\s*Recording\s*</th>", body)
    assert re.search(r"<td [^>]*track-diff__id[^>]*>", body)
    # Name the actual mismatches. The release-track IDs vary between tracks
    # but agree with MusicBrainz, so their column must not claim a difference.
    assert "Show identifiers" in body
    assert "ISRC, Artist IDs and Recording differ here." in body
    # Trimmed to eight characters, with the whole id still in the link and the
    # tooltip. `rec-moved-1` is 11 characters, so a full render would show it.
    assert "rec-move…" in body
    assert 'href="https://musicbrainz.org/recording/rec-moved-1"' in body
    assert 'title="rec-moved-1"' in body


def test_an_album_scoped_update_is_not_stated_twice(engaged, monkeypatch):
    """#297. The box was written when the Tags panel compared nine album fields
    out of the thirty a plan covers. #295 widened the panel to all of them, so a
    single album-level difference now renders in the comparison AND again in the
    box directly beneath it — the same row, twice, on a page where one field
    differs.

    The comparison keeps it; the box drops out entirely rather than showing an
    empty heading."""
    cfg, engage = engaged
    _tagged(cfg.paths.music_dir, _release())
    catalogued = copy.deepcopy(_release())
    catalogued["label-info-list"] = [
        {"label": {"name": "Warp"}, "catalog-number": "WARPCD-999"},
    ]
    monkeypatch.setattr(mb_lookup, "fetch_release", lambda *a, **k: catalogued)
    client, runner = engage()

    body = client.get(f"/library/{runner.albums()[0].id}/compare").text

    # The comparison still reports it — this is a real difference, not a
    # suppressed one, and the flag it sets stays explained.
    assert runner.albums()[0].update_available is True
    assert body.count("Cat. no.") == 1
    assert body.count("WARPCD-999") == 1
    assert "Other tags a re-tag would change" not in body


def test_an_album_with_nothing_waiting_says_nothing(engaged, monkeypatch):
    """No empty heading on an album that is up to date — the section has to be
    absent, not present-and-blank, or every album grows a box telling the reader
    there is nothing to tell them."""
    cfg, engage = engaged
    _tagged(cfg.paths.music_dir, _release())
    monkeypatch.setattr(mb_lookup, "fetch_release", lambda *a, **k: _release())
    client, runner = engage()

    body = client.get(f"/library/{runner.albums()[0].id}/compare").text

    assert "Other tags a re-tag would change" not in body


# ---------------------------------------------------------------------------
# Pacing and audibility (#299)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stop", [False, True])
def test_the_warm_up_reports_progress_and_only_finishes_a_full_pass(
    tmp_path, caplog, monkeypatch, stop
):
    """It shipped logging one line, at the end. On a NAS that made a pass taking
    minutes indistinguishable from no pass at all — and from a hang, which is
    exactly the ambiguity that left #299 with two competing explanations and no
    way to choose between them."""
    import logging

    from harmonist.web.main import _start_flag_warm_up

    activity_store.init(tmp_path / "activity.db")
    root = tmp_path / "music"
    for mbid in ("a", "b", "c", "d"):
        _tagged(root, _release(mbid=mbid), name=mbid)
    runner = ScanRunner(root)
    runner.refresh_now()
    gardener.configure(None, owner=runner)
    for album in runner.albums()[:3]:
        assert album.sidecar and album.sidecar.mb_release_id
        _store(_release("New title", mbid=album.sidecar.mb_release_id))

    # Only the second assessment crosses the reporting interval. The fourth
    # album has no stored release and does not count towards the verdicts.
    times = iter((15, 30, 31))
    elapsed = 0
    monkeypatch.setattr(gardener, "time", SimpleNamespace(monotonic=lambda: elapsed))
    assess = gardener._refresh_cached_album

    async def timed(*args):
        nonlocal elapsed
        result = await assess(*args)
        elapsed = next(times)
        if stop:
            runner.jobs.stop()
        return result

    monkeypatch.setattr(gardener, "_refresh_cached_album", timed)

    async def run():
        runner.jobs.attach_loop()
        try:
            _start_flag_warm_up(runner)
            await asyncio.wait_for(runner.jobs.wait_idle(), 5)
        finally:
            await runner.jobs.close()

    with caplog.at_level(logging.INFO, logger="harmonist.gardener"):
        asyncio.run(run())

    lines = [m for m in caplog.messages if m.startswith("update-available warm-up:")]
    assert lines and lines[0] == "update-available warm-up: checking 4 albums"
    assert sum(a.update_available for a in runner.albums()) == (1 if stop else 3)
    if stop:
        assert len(lines) == 1
    else:
        assert lines[1:] == [
            "update-available warm-up: 2 albums looked at, 2 with an update",
            "update-available warm-up: done in 31s — 3 of 3 albums with a stored release have an update",
        ]


def test_with_no_request_in_flight_the_check_runs_at_the_speed_of_its_work(
    tmp_path, monkeypatch, caplog
):
    """The startup check took half an hour on a 1,000-album NAS (#793): five
    minutes of work, rested three times over whether or not anyone was using the
    UI. With nobody to be in the way of, it has no reason to rest at all.

    A rest is a sleep, or a timer on the pass's own event loop, so those are what
    this looks for. How long the pass took can't tell one from a busy machine."""
    activity_store.init(tmp_path / "activity.db")
    release = _release()
    album = _tagged(tmp_path, release)
    _store(release)
    rests: list[str] = []

    async def watched(*args, **kwargs):
        loop = asyncio.get_running_loop()
        call_at = loop.call_at

        def timer(when, *args, **kwargs):
            rests.append(f"a {when - loop.time():.3f} s timer")
            return call_at(when, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(loop, "call_at", timer)
            patch.setattr(time, "sleep", lambda seconds: rests.append(f"a {seconds:.3f} s sleep"))
            return await gardener.warm_from_cache_async(*args, **kwargs)

    with caplog.at_level(logging.INFO, logger="harmonist.gardener"):
        run_pass(watched, [album] * 4, ignored={})

    assert "0 of 4 albums with a stored release have an update" in caplog.text
    assert rests == []


def test_the_check_waits_while_a_request_is_being_served(engaged, monkeypatch):
    """#299's guarantee, at the web rung: an album page is served without the
    check competing for the GIL, because the check does not start an album
    while any request is in flight. Through the app's real middleware stack, so
    this fails if the counting is not wired in, not only if the loop ignores it."""
    from harmonist.web.main import _start_flag_warm_up

    cfg, engage = engaged
    for name in ("first", "second"):
        _tagged(cfg.paths.music_dir, _release(mbid=name), name=name)
    client, runner = engage()
    for name in ("first", "second"):
        _store(_release("Changed", mbid=name))
    entered, leave, waiting = threading.Event(), threading.Event(), threading.Event()
    wait = request_load.wait_for_idle_async
    resumed = threading.Event()

    async def idle(limit):
        # Run the marker after the wait has either suspended or returned.
        asyncio.get_running_loop().call_soon(waiting.set)
        result = await wait(limit)
        resumed.set()
        return result

    monkeypatch.setattr(request_load, "wait_for_idle_async", idle)

    def hold() -> dict[str, str]:
        entered.set()
        assert leave.wait(15)
        return {}

    client.app.add_api_route("/test-hold", hold)
    request = threading.Thread(target=client.get, args=("/test-hold",))
    request.start()
    try:
        assert entered.wait(5)
        client.portal.call(_start_flag_warm_up, runner)
        assert waiting.wait(5)
        assert not resumed.is_set()
        assert not any(a.update_available for a in runner.albums())
    finally:
        leave.set()
        request.join(5)
    runner.jobs.sync(lambda: asyncio.wait_for(runner.jobs.wait_idle(), 5))
    assert resumed.is_set()
    assert sum(a.update_available for a in runner.albums()) == 2


def test_a_request_that_never_ends_cannot_park_the_check(tmp_path, monkeypatch):
    """Waiting for idle has a tail: a client that stopped reading, or a handler
    stuck on a dead mount, would otherwise hold the check at its current album
    for good, with the status bar saying it is still checking."""
    activity_store.init(tmp_path / "activity.db")
    release = _release()
    album = _tagged(tmp_path, release)
    _store(release)
    monkeypatch.setattr(gardener, "_LONGEST_WAIT", timedelta(milliseconds=50))

    async def check(*, jobs):
        return await asyncio.wait_for(gardener.warm_from_cache_async([album], jobs, ignored={}), 5)

    with request_load.serving():
        checked = run_pass(check)

    assert checked.albums[0].mb_version is not None, "and it looked at the album"


def test_judging_an_album_parses_each_file_once(tmp_path, monkeypatch):
    """The check's cost is file parsing: 297 s of a 315 s pass on the NAS
    (#793). `plan_album` parsed every file for the track review and then again
    for the diff, though the first read already carried every owned field.

    Judged against an edited release, so the diff really is computed from what
    the single read found."""
    album = _tagged(tmp_path, _release(tracks=3), tracks=3)
    opened: list[Path] = []

    def counting(path: Path) -> MP4:
        opened.append(Path(path))
        return MP4(path)

    monkeypatch.setattr("harmonist.formats.m4a.MP4", counting)

    assert _flag(album, _release("Test Album (remastered)", tracks=3)) is True

    assert sorted(opened) == sorted(album.path.glob("*.m4a"))


# --- The background pass (#270) ---------------------------------------------
#
# The pass is detect-only, so what these have to pin is not what it writes — it
# writes nothing — but what it SPENDS and what it skips. Every assertion about
# the number of MusicBrainz requests is load-bearing for that reason: the flags
# come out identical whether the pass asked once or a hundred times, so nothing
# else in the suite can notice a budget leak.


@pytest.fixture(autouse=True)
def _every_level_reviewed():
    """Route every level to the Inbox, so the digest speaks for any update.

    The digest names only updates bound for the Inbox (#273), and the shipped
    level takes Structure alone. Under it, a test asserting the digest stayed
    quiet would pass because of the threshold rather than the rule it is about.
    `test_update_routing` covers the threshold itself.
    """
    gardener.configure_routing(lambda: GardenerConfig(review_from=owned.Significance.SETTINGS))


@pytest.fixture(autouse=True)
def _forget_what_was_asked():
    """`gardener._asked` is module-level pacing state that outlives a test.

    A leak would make a later pass skip an album for reasons that test never set
    up — and it would do it by making the pass *quieter*, which is the direction
    an assertion about call counts reads as success.

    `_consecutive_failures` is the same shape and the same hazard since #349
    made it span ticks: a run left standing at the threshold would make the next
    test's pass give up on its first album, which again looks like success to
    anything counting requests.
    """
    gardener._asked.clear()
    gardener._consecutive_failures = 0
    yield
    gardener._asked.clear()
    gardener._consecutive_failures = 0
    gardener._next_pass = None  # the Settings line's schedule (#623)


def _inc() -> str:
    return "+".join(sorted(mb_lookup.RELEASE_INCLUDES))


def _store(release: dict, *, age: timedelta = timedelta(0)) -> None:
    """Record `release` as `fetch_release` would have done, `age` ago."""
    activity_store.store_release(str(release["id"]), _inc(), release)
    conn = activity_store._ensure()
    conn.execute(
        "UPDATE mb_release_cache SET fetched_at = ? WHERE mbid = ?",
        ((datetime.now(UTC) - age).isoformat(), str(release["id"])),
    )
    conn.commit()


def _serving(monkeypatch, *releases: dict) -> list[str]:
    """Answer MusicBrainz from `releases`, and return the list of ids asked for.

    Patched on `mb_lookup` rather than on `mb_cache`, so the cache's own
    behaviour — which row it reads, which row it writes back, and under which id
    — is part of what these tests exercise rather than something stubbed past.

    An id nothing answers for raises `ReleaseGoneError`, which is what
    MusicBrainz does for a release that has been deleted.
    """
    by_id = {str(r["id"]): r for r in releases}
    asked: list[str] = []

    def _fetch(mbid: str) -> dict:
        asked.append(mbid)
        if mbid not in by_id:
            raise mb_lookup.ReleaseGoneError(f"MusicBrainz no longer has release {mbid}")
        return copy.deepcopy(by_id[mbid])

    monkeypatch.setattr(mb_lookup, "fetch_release", _fetch)
    return asked


def _disambiguating() -> TaggingChoices:
    """The user's settings with the album-title disambiguation transform on."""
    return TaggingChoices(transforms=frozenset({TagTransform.ALBUM_DISAMBIGUATION}))


def _stale() -> timedelta:
    """Old enough that the pass considers an album due."""
    return gardener.RECHECK_AFTER + timedelta(days=1)


def test_a_pass_finds_an_update_nobody_went_looking_for(tmp_path, monkeypatch):
    """The reason the pass exists. Every other route to the flag needs a human —
    opening the album, or a payload some earlier human's visit left behind — so
    an album nobody has touched since MusicBrainz edited it stays silent forever
    without this."""
    activity_store.init(tmp_path / "activity.db")
    album = _tagged(tmp_path, _release())
    _store(_release(), age=_stale())
    asked = _serving(monkeypatch, _release("Test Album (remastered)"))

    result = sweep([album])
    album = _observed(result, album)

    assert asked == ["rel-aaa"]
    assert album.update_available is True
    assert (result.examined, result.flagged) == (1, 1)


def _digest() -> list[str]:
    """The pass's own entries in the Activity feed (#274), newest first."""
    return [
        e.message
        for e in activity_store.recent(source=activity_store.Source.ACTIVITY)
        if e.message.startswith("Update check:")
    ]


def _named_updates() -> list[tuple[str | None, str | None, str]]:
    """The pass's per-album entries (#600), oldest first: id, label, message."""
    return [
        (e.album_id, e.album_label, e.message)
        for e in reversed(activity_store.recent(source=activity_store.Source.ACTIVITY))
        if e.message.startswith("Update available")
    ]


def _moved_albums(tmp_path: Path, count: int) -> list[Album]:
    """`count` albums, each tagged from a release MusicBrainz has since retitled."""
    albums = []
    for i in range(count):
        name = f"Album {i}"
        release = _release(name, mbid=f"rel-{i:03d}")
        albums.append(_tagged(tmp_path, release, name=name))
        _store(release, age=_stale())
    return albums


def test_a_pass_names_each_album_it_found_an_update_for(tmp_path, monkeypatch):
    """#600. A pass finds one or two updates, not the flood the original digest
    was written for, so each gets a linked entry of its own: the user is told
    which album to look at instead of having to spot the new tile in the
    filter."""
    activity_store.init(tmp_path / "activity.db")
    albums = _moved_albums(tmp_path, 2)
    _serving(
        monkeypatch,
        *(_release(f"Album {i} (remastered)", mbid=f"rel-{i:03d}") for i in range(2)),
    )

    # `limit`, because the paced slice is 1/144th of what's due (#349) and would
    # take one album a tick — the digest's shape is what's under test here, not
    # the rate.
    sweep(albums, limit=2)

    assert _named_updates() == [
        (a.id, a.label, "Update available from MusicBrainz (identity)") for a in albums
    ]
    assert _digest() == []


def test_a_pass_that_finds_more_than_it_can_name_leaves_one_summary(tmp_path, monkeypatch):
    """#274's reason for one row per pass still holds for a burst: a pass that
    found a dozen updates must not bury the rest of the feed under a dozen
    rows. Past the cap it counts them instead."""
    activity_store.init(tmp_path / "activity.db")
    count = gardener.NAMED_UPDATES_MAX + 1
    albums = _moved_albums(tmp_path, count)
    _serving(
        monkeypatch,
        *(_release(f"Album {i} (remastered)", mbid=f"rel-{i:03d}") for i in range(count)),
    )

    sweep(albums, limit=count)

    # No pointer to the Inbox: since #1024 some of them may be in the Library.
    expected = f"Update check: {count} albums now have an update available"
    assert _named_updates() == []
    assert _digest() == [expected]


def test_a_release_with_no_stored_baseline_is_not_news(tmp_path, monkeypatch):
    """#600. With nothing stored, nothing says MusicBrainz moved: the pass is
    seeing the release for the first time, so an update it finds may have
    been outstanding for years. That is what flooded the feed after #599
    orphaned the cache. The flag still goes up; only the announcement is
    withheld."""
    activity_store.init(tmp_path / "activity.db")
    album = _tagged(tmp_path, _release())
    _serving(monkeypatch, _release("Test Album (remastered)"))

    result = sweep([album])
    album = _observed(result, album)

    assert album.update_available is True
    assert (result.flagged, len(result.newly_flagged)) == (1, 0)
    assert _named_updates() == []


def test_an_update_outstanding_before_the_warm_up_reached_it_is_not_news(tmp_path, monkeypatch):
    """#600. The in-memory flag starts False after a restart, and after a rescan
    rebuilds the album, so on its own it cannot say the update is new. Here the
    stored payload already had an update the files never took, and MusicBrainz
    has edited the release again. The pass judges "was it outstanding
    before?" against that stored payload, not against a flag nobody computed."""
    activity_store.init(tmp_path / "activity.db")
    album = _tagged(tmp_path, _release())
    _store(_release("Test Album (remastered)"), age=_stale())
    assert album.update_available is False  # the warm-up has not got here
    _serving(monkeypatch, _release("Test Album (remastered, again)"))

    result = sweep([album])
    album = _observed(result, album)

    assert album.update_available is True
    assert len(result.newly_flagged) == 0
    assert _named_updates() == []


def test_a_pass_that_finds_nothing_writes_nothing_to_the_feed(tmp_path, monkeypatch):
    """Silence is a valid digest, and the common one. A tick fires every ten
    minutes; one that announced itself either way would be 144 rows a day saying
    nothing happened, which is how a feed stops being read."""
    activity_store.init(tmp_path / "activity.db")
    album = _tagged(tmp_path, _release())
    _store(_release(), age=_stale())
    _serving(monkeypatch, _release())

    checked = sweep([album])
    album = _observed(checked, album)

    assert album.update_available is False
    assert _digest() == []


def test_an_album_already_flagged_is_not_announced_a_second_time(tmp_path, monkeypatch):
    """The digest counts the transition, not the standing state. An album whose
    update the user has yet to take is outstanding on every pass, so counting
    `flagged` would re-announce it every time MusicBrainz touched the release —
    an edit that changed nothing for them. Same discipline as #272."""
    activity_store.init(tmp_path / "activity.db")
    album = _tagged(tmp_path, _release())
    moved = _release("Test Album (remastered)")
    _store(moved, age=_stale())
    album = gardener.refresh_flag(album, moved).album
    assert album.update_available is True

    # MusicBrainz edits the release AGAIN, so the payload really has moved and
    # the early exit does not get a turn: the pass reads the files and finds the
    # update still outstanding, which is not news.
    _serving(monkeypatch, _release("Test Album (remastered, again)"))
    result = sweep([album])
    album = _observed(result, album)

    assert (result.examined, result.flagged, len(result.newly_flagged)) == (1, 1, 0)
    assert _named_updates() == []


@pytest.mark.parametrize(
    ("activity_from", "logged"),
    [(owned.Significance.COSMETIC, []), (owned.Significance.SETTINGS, ["settings"])],
)
def test_a_settings_update_musicbrainz_caused_is_logged_only_if_chosen(
    tmp_path, monkeypatch, activity_from, logged
):
    """#685, #1024. MusicBrainz gives the release a disambiguation, and the
    user's transform makes that a title change — so the album has an update,
    and it is the user's own setting arriving. News, since it wasn't waiting
    before; logged only if the user chose to log Settings, off by default."""
    activity_store.init(tmp_path / "activity.db")
    album = _tagged(tmp_path, _release())
    _store(_release(), age=_stale())
    _serving(monkeypatch, {**_release(), "disambiguation": "expanded edition"})
    gardener.configure(_disambiguating)
    gardener.configure_routing(lambda: GardenerConfig(activity_from=activity_from))

    result = sweep([album])
    album = _observed(result, album)

    assert album.update_significance == owned.Significance.SETTINGS
    assert (result.flagged, len(result.newly_flagged)) == (1, 1)
    assert [message for _, _, message in _named_updates()] == [
        f"Update available from MusicBrainz ({level})" for level in logged
    ]


def test_a_waiting_settings_change_is_not_news_when_musicbrainz_moves_again(tmp_path, monkeypatch):
    """#1024. Already waiting, so an edit upstream that leaves it a Settings
    change says nothing new, even to a user logging Settings."""
    activity_store.init(tmp_path / "activity.db")
    release = {**_release(), "disambiguation": "expanded edition"}
    album = _tagged(tmp_path, release)
    _store(release, age=_stale())
    gardener.configure(_disambiguating)
    gardener.configure_routing(lambda: GardenerConfig(activity_from=owned.Significance.SETTINGS))
    album = gardener.refresh_flag(album, release).album
    assert album.update_significance == owned.Significance.SETTINGS
    _serving(monkeypatch, {**release, "quality": "high"})

    result = sweep([album])
    album = _observed(result, album)

    assert (result.examined, len(result.newly_flagged)) == (1, 0)
    assert album.update_significance == owned.Significance.SETTINGS
    assert _named_updates() == []


def test_the_settings_re_check_logs_nothing_even_when_settings_is_logged(tmp_path):
    """#1024. The user caused those updates a moment ago on the Settings page;
    only a change MusicBrainz made can be news."""
    activity_store.init(tmp_path / "activity.db")
    release = {**_release(), "disambiguation": "expanded edition"}
    album = _tagged(tmp_path, release)
    activity_store.store_release(
        release["id"], "+".join(sorted(mb_lookup.RELEASE_INCLUDES)), release
    )
    gardener.configure(_disambiguating)  # the setting just saved
    gardener.configure_routing(lambda: GardenerConfig(activity_from=owned.Significance.SETTINGS))

    checked = run_pass(
        gardener.recheck_for_settings_async, [album], TaggingChoices(), _disambiguating()
    )
    assert checked.flagged == 1
    album = _observed(checked, album)

    assert album.update_significance == owned.Significance.SETTINGS
    assert _named_updates() == []


def test_a_payload_already_judged_is_not_news_a_second_time(tmp_path):
    """#1024. The album page and the background check can fetch the same moved
    release at once; whichever judges the album second finds it already judged
    against that payload, and logs nothing."""
    activity_store.init(tmp_path / "activity.db")
    album = _tagged(tmp_path, _release())
    moved = _release("Test Album (remastered)")

    for _ in range(2):
        album = run_pass(gardener.refresh_after_fetch_async, album, moved, before=_release()).album

    assert _named_updates() == [
        (album.id, album.label, "Update available from MusicBrainz (identity)")
    ]


def test_a_waiting_settings_change_does_not_hide_news_from_musicbrainz(tmp_path, monkeypatch):
    """#685. The album already had an update — but only a Settings one, which
    was never announced. MusicBrainz now retitles a track, and that IS news:
    "already outstanding" has to mean outstanding from MusicBrainz, or every
    album waiting on a setting would go quiet about real edits for good.
    """
    activity_store.init(tmp_path / "activity.db")
    release = {**_release(), "disambiguation": "expanded edition"}
    album = _tagged(tmp_path, release)
    _store(release, age=_stale())
    gardener.configure(_disambiguating)
    album = gardener.refresh_flag(album, release).album
    assert album.update_significance == owned.Significance.SETTINGS
    retitled = copy.deepcopy(release)
    retitled["medium-list"][0]["track-list"][0]["title"] = "Track One"
    retitled["medium-list"][0]["track-list"][0]["recording"]["title"] = "Track One"
    _serving(monkeypatch, retitled)

    result = sweep([album])
    album = _observed(result, album)

    assert album.update_significance == owned.Significance.IDENTITY
    assert _named_updates() == [
        (album.id, album.label, "Update available from MusicBrainz (identity)")
    ]
    assert len(result.newly_flagged) == 1


def test_an_unchanged_release_never_reaches_the_files(tmp_path, monkeypatch):
    """The early exit, which is what makes a nightly pass over an unchanged
    library cost its requests and nothing else. Asserted as *no plan was built*
    rather than as "the flag came out the same", because the flag comes out the
    same either way — reading every album's files every night would be invisible
    to any assertion about the answer."""
    activity_store.init(tmp_path / "activity.db")
    album = _tagged(tmp_path, _release())
    _store(_release(), age=_stale())
    _serving(monkeypatch, _release())
    monkeypatch.setattr(
        tagger, "plan_album", lambda *a, **k: pytest.fail("the pass read the files")
    )

    assert sweep([album]).examined == 0


def test_an_unchanged_release_does_not_clear_a_flag_already_raised(tmp_path, monkeypatch):
    """The trap the early exit sets. "MusicBrainz has not moved since we last
    looked" and "the files have nothing outstanding" are different facts, and an
    album whose update was never applied keeps it however long MusicBrainz sits
    still. Skipping the album is right; clearing it would empty the filter of
    exactly the albums the user has yet to act on."""
    activity_store.init(tmp_path / "activity.db")
    album = _tagged(tmp_path, _release())
    moved = _release("Test Album (remastered)")
    _store(moved, age=_stale())
    album = gardener.refresh_flag(album, moved).album
    assert album.update_available is True

    _serving(monkeypatch, moved)
    checked = sweep([album])
    album = _observed(checked, album)

    assert album.update_available is True


def test_the_pass_writes_nothing_to_the_files(tmp_path, monkeypatch):
    """Detect-only, stated as a property rather than as a claim in a docstring.
    `owned.AUTO_APPLY` is empty, so there is nothing the classifier permits the
    pass to apply — and this is the assertion that fails the day someone widens
    it without meaning to."""
    activity_store.init(tmp_path / "activity.db")
    album = _tagged(tmp_path, _release())
    before = {p: p.read_bytes() for p in sorted(album.path.iterdir())}
    _store(_release(), age=_stale())
    _serving(monkeypatch, _release("Test Album (remastered)"))

    checked = sweep([album])
    album = _observed(checked, album)

    assert album.update_available is True  # it found the change ...
    assert {p: p.read_bytes() for p in sorted(album.path.iterdir())} == before  # ... and left it


def test_a_second_pass_over_an_unchanged_library_does_nothing_at_all(tmp_path, monkeypatch):
    """Idempotency, stated end to end: the pass runs twice and the second one
    asks nothing, reads nothing and changes nothing. This is the outer of the
    two mechanisms — the recheck window, which keeps the album out of the queue
    entirely; the early exit behind it has its own test, and never gets a turn
    here. Under a timer that fires every hour forever, this is the property that
    decides whether the feature is quiet or unbearable."""
    activity_store.init(tmp_path / "activity.db")
    album = _tagged(tmp_path, _release())
    _store(_release(), age=_stale())
    asked = _serving(monkeypatch, _release("Test Album (remastered)"))

    first = sweep([album])
    album = _observed(first, album)
    second = sweep([album])
    album = _observed(second, album)

    assert (first.asked, first.examined) == (1, 1)
    assert (second.asked, second.examined) == (0, 0)
    assert asked == ["rel-aaa"]
    assert album.update_available is True  # the first pass's answer still stands


def test_an_album_asked_about_recently_is_not_asked_again(tmp_path, monkeypatch):
    """What stops an hourly timer being an hourly request per album. The clock
    is the cache row's own `fetched_at`, so this needs no state of its own — and
    a library the pass has just swept costs nothing until the window is up."""
    activity_store.init(tmp_path / "activity.db")
    album = _tagged(tmp_path, _release())
    _store(_release(), age=gardener.RECHECK_AFTER - timedelta(hours=1))
    asked = _serving(monkeypatch, _release())

    assert sweep([album]).asked == 0
    assert asked == []


def test_status_counts_what_the_pass_would_ask_about(tmp_path):
    """The Settings line's figures come from the same fetch times the pass
    schedules off (#623), so "waiting" is exactly what the next batches take."""
    activity_store.init(tmp_path / "activity.db")
    fresh = _tagged(tmp_path, _release(mbid="rel-fresh"), name="Fresh")
    stale = _tagged(tmp_path, _release(mbid="rel-stale"), name="Stale")
    never = _tagged(tmp_path, _release(mbid="rel-never"), name="Never")
    _store(_release(mbid="rel-fresh"), age=gardener.RECHECK_AFTER - timedelta(hours=1))
    _store(_release(mbid="rel-stale"), age=_stale())
    next_pass = datetime.now(UTC) + timedelta(minutes=4)
    gardener.note_next_pass(next_pass)

    times = activity_store.release_fetch_times(_inc())
    status = gardener.status([fresh, stale, never], times=times)

    assert (status.matched, status.due, status.checked) == (3, 2, 1)
    assert status.next_pass == next_pass
    assert status.backing_off is False
    gardener._consecutive_failures = gardener._GIVE_UP_AFTER
    assert gardener.status([fresh], times=times).backing_off is True


def test_an_album_musicbrainz_was_never_asked_about_goes_first(tmp_path, monkeypatch):
    """Never-fetched sorts before every real timestamp, which puts the albums
    the flag is silent about at the front of the queue. Those are the ones a
    pass is worth most on: the warm-up cannot speak for them, so until the pass
    reaches one, "no update" is a guess rather than an answer."""
    activity_store.init(tmp_path / "activity.db")
    seen = _tagged(tmp_path, _release(mbid="rel-seen"), name="Seen")
    never = _tagged(tmp_path, _release(mbid="rel-never"), name="Never")
    _store(_release(mbid="rel-seen"), age=_stale())
    asked = _serving(monkeypatch, _release(mbid="rel-seen"), _release(mbid="rel-never"))

    checked = sweep([seen, never], limit=1)
    seen = _observed(checked, seen)
    never = _observed(checked, never)

    assert asked == ["rel-never"]


def test_the_stalest_album_goes_first_when_the_cap_bites(tmp_path, monkeypatch):
    """The cap is what bounds one pass; the ordering is what stops the cap
    starving the same albums forever. Least-recently-asked first means every
    album reaches the front eventually, which a stable library order would not
    give — it would sweep the first N albums nightly and never reach the rest."""
    activity_store.init(tmp_path / "activity.db")
    recent = _tagged(tmp_path, _release(mbid="rel-recent"), name="Recent")
    ancient = _tagged(tmp_path, _release(mbid="rel-ancient"), name="Ancient")
    _store(_release(mbid="rel-recent"), age=_stale())
    _store(_release(mbid="rel-ancient"), age=_stale() * 2)
    asked = _serving(monkeypatch, _release(mbid="rel-recent"), _release(mbid="rel-ancient"))

    checked = sweep([recent, ancient], limit=1)
    recent = _observed(checked, recent)
    ancient = _observed(checked, ancient)

    assert asked == ["rel-ancient"]


# --- How big a tick is (#349) ------------------------------------------------
#
# The pass used to ask about a hundred albums an hour because a hundred and an
# hour were the two numbers chosen, and the pair worked out at roughly eight
# times the rate `RECHECK_AFTER` actually asks for — spent in hundred-request
# bursts at a volunteer service. These pin the replacement: the slice is a
# fraction of what is outstanding, so the rate answers to the backlog rather
# than to a constant somebody picked when the library was a different size.


def test_a_tick_asks_about_its_share_of_the_window_and_no_more(tmp_path, monkeypatch):
    """The change itself. A tick is `SWEEP_TICK / SWEEP_WINDOW` of what is due —
    1/144 at the shipped values — so 288 outstanding releases cost two requests,
    not the hundred the old cap would have spent."""
    activity_store.init(tmp_path / "activity.db")
    # Each helper scans its root. Isolate those roots so building N albums
    # visits N albums, rather than re-reading the growing library N times.
    albums = [
        _tagged(tmp_path / str(i), _release(mbid=f"rel-{i:03d}"), name=f"Album {i}")
        for i in range(288)
    ]
    asked = _serving(monkeypatch, *(_release(mbid=f"rel-{i:03d}") for i in range(288)))

    result = sweep(albums, tick=timedelta(minutes=10), window=timedelta(hours=24))

    assert len(asked) == 2
    assert result.asked == 2


@pytest.mark.parametrize("due", [1, 7, 143, 144, 288, 2000, 20000])
def test_whatever_is_due_is_swept_inside_the_window(due):
    """The goal, stated as the property it actually is: a tick's slice, repeated
    for a window's worth of ticks, covers the backlog. That is what makes the
    rate self-stabilising — a first run with the whole library due gets a
    proportionally larger slice and still finishes in a day, while steady state
    settles at the demand rather than at a multiple of it.

    The old pair could not state this, because neither constant knew what was
    outstanding.

    True up to what a tick can physically fetch — past ~43,000 due releases the
    per-tick cap bites and the window stops being reachable at 1 req/s. The
    parametrised sizes stay under that on purpose: it is the honest ceiling of
    the property, not a case the test is dodging."""
    tick, window = timedelta(minutes=10), timedelta(hours=24)
    ticks_per_window = window / tick

    slice_size = gardener._slice_size(due, tick=tick, window=window)

    assert slice_size * ticks_per_window >= due


def test_one_album_due_is_still_asked_about():
    """Rounded up, and this is why: one album is 1/144th of a tick's worth, so a
    floor would leave it at zero and it would never be asked about at all — the
    backlog would sit at one forever while the pass reported nothing wrong."""
    assert gardener._slice_size(1, tick=timedelta(minutes=10), window=timedelta(hours=24)) == 1


def test_nothing_due_asks_about_nothing():
    """The quiet case, and the common one. Rounding up must not round an empty
    queue up to one — that would spend a request per tick, forever, on a library
    with nothing outstanding."""
    assert gardener._slice_size(0, tick=timedelta(minutes=10), window=timedelta(hours=24)) == 0


def test_a_slice_never_outruns_the_tick_that_scheduled_it():
    """A library large enough for the window to hand out more albums than a tick
    has seconds would run each pass into the next, where the lock refuses it and
    the excess is dropped anyway. Bounded here, at half a tick's worth of
    requests, so the drop has a reason rather than being a side effect."""
    tick = timedelta(minutes=10)

    slice_size = gardener._slice_size(1_000_000, tick=tick, window=timedelta(hours=24))

    assert slice_size <= tick.total_seconds() / 2


def test_an_outage_is_not_met_with_a_fresh_slice_every_tick(tmp_path, monkeypatch):
    """The failure run spans ticks (#349), and has to. It was a local of `sweep`,
    which was sound while a pass was a hundred albums: five failures in a row
    ended it. A tick is two or three albums now, so a counter that reset every
    ten minutes could never reach five — and MusicBrainz being down would be met
    with a fresh handful of requests every tick, forever, which is the opposite
    of what the pacing is for.

    Held across ticks, the run reaches the threshold and every later tick ends
    on its first failure: one request per ten minutes until something answers."""
    activity_store.init(tmp_path / "activity.db")
    albums = [
        _tagged(tmp_path, _release(mbid=f"rel-{i:03d}"), name=f"Album {i}") for i in range(20)
    ]
    asked: list[str] = []

    def _down(mbid: str) -> dict:
        asked.append(mbid)
        raise mb_lookup.MBError("MusicBrainz is not answering")

    monkeypatch.setattr(mb_lookup, "fetch_release", _down)

    for _ in range(gardener._GIVE_UP_AFTER):
        sweep(albums, limit=1)
    spent_getting_there = len(asked)
    later = sweep(albums, limit=10)

    assert spent_getting_there == gardener._GIVE_UP_AFTER
    assert later.gave_up is True
    assert later.asked == 1  # the tick ended on its first failure, not its tenth


def test_musicbrainz_answering_again_ends_the_back_off(tmp_path, monkeypatch):
    """Self-healing, and without it the back-off is a one-way door: a wobble
    during the night would leave every later tick ending on its first album for
    the life of the process, with the library quietly going stale behind it.

    The proof has to be a **later failure**, not the successful tick. `gave_up`
    only ever becomes true on a failure, so a tick where everything answered
    reports False whether the run was cleared or not — asserting on it passes
    identically with the reset deleted. So: recover, then fail once, and check
    that one failure is treated as the first of a new run rather than the sixth
    of the old one."""
    activity_store.init(tmp_path / "activity.db")
    albums = [
        _tagged(tmp_path, _release(mbid=f"rel-{i:03d}"), name=f"Album {i}") for i in range(20)
    ]
    failing = True

    def _flaky(mbid: str) -> dict:
        if failing:
            raise mb_lookup.MBError("MusicBrainz is not answering")
        return _release(mbid=mbid)

    monkeypatch.setattr(mb_lookup, "fetch_release", _flaky)
    for _ in range(gardener._GIVE_UP_AFTER):
        sweep(albums, limit=1)

    failing = False
    sweep(albums, limit=3)  # MusicBrainz is back
    failing = True
    wobble = sweep(albums, limit=3)

    assert wobble.failed == 3  # all three tried: a new run, not a resumed one
    assert wobble.gave_up is False


def test_two_albums_on_one_release_cost_one_request(tmp_path, monkeypatch):
    """A duplicate rip in two folders (#243) names one release twice. One fetch
    answers for both, and asking again would spend a second rate-limited request
    on a payload already in hand — invisible in the result, which is correct
    either way."""
    activity_store.init(tmp_path / "activity.db")
    one = _tagged(tmp_path, _release(), name="Test Album")
    two = _tagged(tmp_path, _release(), name="Test Album (copy)")
    _store(_release(), age=_stale())
    asked = _serving(monkeypatch, _release("Test Album (remastered)"))

    result = sweep([one, two])
    one = _observed(result, one)
    two = _observed(result, two)

    assert asked == ["rel-aaa"]
    assert (one.update_available, two.update_available) == (True, True)
    assert result.examined == 2


def test_a_deleted_release_is_not_asked_about_again_next_pass(tmp_path, monkeypatch):
    """A 404 stores nothing — a negative is never cached — so the cache clock
    says "never asked" forever and the album would come back to the front of the
    queue on every pass. Its remedy is a human decision (#194/#210) that
    re-asking brings no closer, so the pass remembers having asked."""
    activity_store.init(tmp_path / "activity.db")
    album = _tagged(tmp_path, _release())
    asked = _serving(monkeypatch)  # nothing answers: MusicBrainz has deleted it

    first = sweep([album])
    album = _observed(first, album)
    second = sweep([album])
    album = _observed(second, album)

    assert first.gone == 1
    assert asked == ["rel-aaa"]  # asked once, across both passes
    assert second.asked == 0


def test_a_merged_release_is_not_asked_about_again_next_pass(tmp_path, monkeypatch):
    """MusicBrainz redirects a merged id, so the row lands under the id it gave
    back (#268) and nothing ever refreshes the one the sidecar names. Same leak
    as the deleted case and a more common one — without the memory, every merged
    album in the library costs a request on every pass, forever."""
    activity_store.init(tmp_path / "activity.db")
    album = _tagged(tmp_path, _release())
    _store(_release(), age=_stale())
    merged = _release(mbid="rel-merged-target")
    asked: list[str] = []

    def _redirects(mbid: str) -> dict:
        """What a merge looks like from here: the id asked for is answered by a
        release carrying a different one."""
        asked.append(mbid)
        return copy.deepcopy(merged)

    monkeypatch.setattr(mb_lookup, "fetch_release", _redirects)

    checked = sweep([album])
    album = _observed(checked, album)
    checked = sweep([album])
    album = _observed(checked, album)

    assert asked == ["rel-aaa"]
    assert album.update_available is True  # the id in the files no longer matches


def test_busy_musicbrainz_logs_one_warning_without_the_response_body(tmp_path, monkeypatch, caplog):
    activity_store.init(tmp_path / "activity.db")
    album = _tagged(tmp_path, _release())
    activity.install_log_handler()
    before = activity.recent()
    calls = []

    def busy(mbid, **kwargs):
        calls.append(mbid)
        raise mb_client.ResponseError("HTTP 503: busy\nprivate response body")

    monkeypatch.setattr(mb_client, "get_release_by_id", busy)
    result = sweep([album], limit=1)
    assert result.failed == 1 and calls == ["rel-aaa"]
    assert activity.recent() == before
    (warning,) = [
        r for r in caplog.records if r.name == gardener.log.name and r.levelno >= logging.WARNING
    ]
    assert warning.levelno == logging.WARNING and not warning.exc_info
    assert "MusicBrainz" in warning.message and "rel-aaa" in warning.message
    assert "HTTP 503" in warning.message and "private response" not in caplog.text


def test_a_musicbrainz_outage_stops_the_pass_rather_than_grinding_through_it(tmp_path, monkeypatch):
    """When MusicBrainz is down every album fails identically. Continuing spends
    a rate-limited request per album to learn the same thing each time, and
    buries the first failure — the only one that says anything — under the rest.
    The next pass retries from the top."""
    activity_store.init(tmp_path / "activity.db")
    albums = []
    for i in range(gardener._GIVE_UP_AFTER + 3):
        albums.append(_tagged(tmp_path, _release(mbid=f"rel-{i:03d}"), name=f"Album {i}"))
    asked: list[str] = []

    def _down(mbid: str) -> dict:
        asked.append(mbid)
        raise mb_lookup.MBError("MusicBrainz is not answering")

    monkeypatch.setattr(mb_lookup, "fetch_release", _down)

    # `limit` rather than the derived slice: this is about how a run of failures
    # is counted, not about how big a tick is, and the derived slice for eight
    # albums is one — which would make the test pass without ever exercising the
    # counter.
    result = sweep(albums, limit=len(albums))

    assert result.gave_up is True
    assert len(asked) == gardener._GIVE_UP_AFTER
    assert result.failed == gardener._GIVE_UP_AFTER


def test_a_deleted_release_does_not_count_towards_giving_up(tmp_path, monkeypatch):
    """A 404 is an answer, not a failure. A library with five albums MusicBrainz
    has deleted — which is a library that has been adopted, not a broken one —
    would otherwise abort every pass at the fifth and never reach the rest."""
    activity_store.init(tmp_path / "activity.db")
    albums = [
        _tagged(tmp_path, _release(mbid=f"rel-{i:03d}"), name=f"Album {i}")
        for i in range(gardener._GIVE_UP_AFTER + 2)
    ]
    asked = _serving(monkeypatch)  # nothing answers for any of them

    result = sweep(albums, limit=len(albums))  # see the outage test above

    assert result.gave_up is False
    assert result.gone == len(albums)
    assert len(asked) == len(albums)


def test_an_album_with_no_release_of_its_own_is_never_asked_about(tmp_path, monkeypatch):
    """An unlinked album has no id to ask with. The pass must skip it rather
    than hand a None to the cache — the same guard the warm-up carries."""
    activity_store.init(tmp_path / "activity.db")
    d = _album_dir(tmp_path)
    album = next(a for a in scanner.scan(tmp_path) if a.path == d)
    assert album.sidecar is None
    asked = _serving(monkeypatch)

    assert sweep([album]).asked == 0
    assert asked == []


def _stub_runner(*, running: bool = False, scanned: bool = True):
    """Enough of a runner for the tick's guards to read."""

    class _Stub:
        is_running = running

        def __init__(self):
            from harmonist.background import Jobs

            self.jobs = Jobs()

        def has_completed(self) -> bool:
            return scanned

        def albums(self) -> list:
            return []

    return _Stub()


def _sweep_signal(monkeypatch) -> threading.Event:
    """Set when the tick actually starts a pass."""
    done = threading.Event()

    async def _sweep(albums, **kwargs):
        done.set()
        return gardener.PassResult(asked=0, assessments=(), newly_flagged=(), gone=0, failed=0)

    monkeypatch.setattr(gardener, "sweep", _sweep)
    return done


def _stub_app(level: str = "review"):
    """Enough of the app for the tick to read the live level off (#312)."""
    from harmonist.config import Config, GardenerConfig, PathsConfig

    cfg = Config(
        paths=PathsConfig(config_dir=Path("/nonexistent"), music_dir=Path("/nonexistent")),
        gardener=GardenerConfig.model_validate({"level": level}),
    )
    return SimpleNamespace(state=SimpleNamespace(cfg=cfg))


def test_a_tick_starts_a_pass_when_nothing_else_is_working(monkeypatch):
    """The positive case the four guards below are exceptions to — without it
    they would all pass against a tick that never runs anything at all."""
    from harmonist.web import main as web_main

    done = _sweep_signal(monkeypatch)

    async def run():
        runner = _stub_runner()
        runner.jobs.attach_loop()
        assert (
            web_main._update_check_if_idle(_stub_app(), _stub_runner(), _stub_runner(), runner)
            is None
        )
        await asyncio.wait_for(runner.jobs.wait_idle(), 5)
        await runner.jobs.close()

    asyncio.run(run())
    assert done.wait(5) is True


@pytest.mark.parametrize(
    ("sync", "reconcile", "scanned"),
    [(True, False, True), (False, True, True), (False, False, False)],
)
def test_a_tick_stands_aside_for_work_with_a_better_claim(monkeypatch, sync, reconcile, scanned):
    """A sync and a reconcile pass are already spending the one shared
    MusicBrainz rate limit, on something the user set in motion; the check's
    albums have waited a week and can wait another hour. Before the first scan
    there is no library to look at — `albums()` is empty, so a tick then would
    report a library of nothing."""
    from harmonist.web import main as web_main

    done = _sweep_signal(monkeypatch)

    reason = web_main._update_check_if_idle(
        _stub_app(),
        _stub_runner(running=sync),
        _stub_runner(running=reconcile),
        _stub_runner(scanned=scanned),
    )

    assert done.wait(0.25) is False
    # Named rather than merely refused, so the reason is there to state; the
    # Settings line says what holds the next batch (#623).
    assert reason


def test_a_tick_does_nothing_while_the_level_is_off(monkeypatch):
    """The default, and now a per-tick decision rather than a task that was
    never created (#312): the timer runs from startup either way, so `off` has
    to be checked here or an install that never asked for the pass gets one."""
    from harmonist.web import main as web_main

    done = _sweep_signal(monkeypatch)

    reason = web_main._update_check_if_idle(
        _stub_app(level="off"), _stub_runner(), _stub_runner(), _stub_runner()
    )

    assert done.wait(0.25) is False
    assert reason


def test_a_pass_still_running_is_not_started_on_top_of_itself(monkeypatch, loop_jobs):
    """A pass is capped and normally takes two minutes, but a MusicBrainz that
    answers slowly rather than failing can stretch one past the hour. Two at
    once would ask about the same albums twice and pay twice for the answer."""
    from harmonist.web import main as web_main

    done = _sweep_signal(monkeypatch)
    entered, release = threading.Event(), threading.Event()
    app = _stub_app()
    args = (_stub_runner(), _stub_runner(), _stub_runner())

    def held():
        entered.set()
        assert release.wait(5)

    jobs = loop_jobs(args[-1].jobs)
    assert jobs.start_async("update-check", lambda: jobs.io.run(held))
    try:
        assert entered.wait(5)
        assert web_main._update_check_waiting(app, *args) == "running"
        reason = web_main._update_check_if_idle(app, *args)
        assert reason == "a check is already running"
    finally:
        release.set()
        asyncio.run(args[-1].jobs.wait_idle())
    assert not done.is_set()
    assert web_main._update_check_waiting(app, *args) is None

    async def run_again():
        assert web_main._update_check_if_idle(app, *args) is None
        await asyncio.wait_for(jobs.wait_idle(), 5)

    jobs.sync(run_again)
    assert done.is_set()


@contextmanager
def _engaged_timers(cfg, monkeypatch):
    """The periodic tasks the lifespan engages, and the app they tick against.

    The actions are captured rather than run, so a test drives a tick when it
    wants one instead of waiting out the interval. The interval each task was
    engaged on is captured beside it, under `f"{name} cadence"`, because the
    lifespan is the only place that decides it.
    """
    from fastapi.testclient import TestClient

    from harmonist.web import main as web_main

    actions: dict[str, object] = {}

    async def _record(interval, action, *, name, events, stop_event=None, on_schedule=None):
        actions[name] = action
        actions[f"{name} cadence"] = interval
        actions[f"{name} schedule"] = on_schedule
        if stop_event is not None:
            await stop_event.wait()

    monkeypatch.setattr(web_main.periodic, "run_periodically", _record)
    app = web_main.create_app(cfg)
    with TestClient(app, headers={"HX-Request": "true"}):
        for _ in range(500):  # the first scan, which the tick waits for
            if app.state.scan_runner.has_completed():
                break
            time.sleep(0.01)
        yield app, actions


@pytest.mark.parametrize("level", ["off", "review"])
def test_the_update_check_timer_is_engaged_whatever_the_level(engaged, monkeypatch, level):
    """The timer starts with the process at every level, on the same generic
    timer the hourly rescan runs on rather than a second pattern beside it
    (#151). It used not to when the level was `off`, on the grounds that a
    default install should carry no idle timer — but the level is a Settings
    control now (#312), and a config change cannot retroactively create a task
    that was never started. One sleeping task per process buys the restart."""
    from harmonist.config import GardenerConfig

    cfg, _ = engaged
    cfg = cfg.model_copy(update={"gardener": GardenerConfig.model_validate({"level": level})})

    with _engaged_timers(cfg, monkeypatch) as (_app, actions):
        assert "update check" in actions


def test_the_check_ticks_on_the_interval_its_slice_is_sized_against(engaged, monkeypatch):
    """The two halves of the rate have to be the same constant (#349). `sweep`
    sizes a slice as `SWEEP_TICK / SWEEP_WINDOW` of the queue, which is only the
    truth if the lifespan schedules it on `SWEEP_TICK` — schedule it on anything
    else and the pass sweeps at a rate nothing in the code states.

    Nothing else would notice. The pass would still run, still stay inside the
    rate limit, and still report identical flags; only the *rate* would be
    wrong, and a rate is not visible in any one pass's result. That is exactly
    how the constants this replaced drifted to eight times the goal."""
    cfg, _ = engaged

    with _engaged_timers(cfg, monkeypatch) as (_app, actions):
        assert actions["update check cadence"] == gardener.SWEEP_TICK
        # ...and tells the gardener when each tick is due, for Settings (#623).
        assert actions["update check schedule"] is gardener.note_next_pass


def test_turning_the_check_on_takes_effect_without_a_restart(engaged, monkeypatch):
    """What the Settings control (#312) is worth: the tick reads the level from
    `app.state.cfg`, which the save replaces. The lifespan closure holds the
    *startup* config, and a tick reading that would leave the setting saved,
    looking applied, and doing nothing until the container came back — worse
    than having required the restart in the first place."""
    from harmonist.config import GardenerConfig

    cfg, _ = engaged  # ships `off`
    done = _sweep_signal(monkeypatch)

    with _engaged_timers(cfg, monkeypatch) as (app, actions):
        tick = actions["update check"]
        tick()
        assert done.wait(0.25) is False

        app.state.cfg = app.state.cfg.model_copy(
            update={"gardener": GardenerConfig(level="review")}
        )
        tick()

        assert done.wait(5) is True


# ---------------------------------------------------------------------------
# The verdict, and Ignore (#271)
# ---------------------------------------------------------------------------
#
# The flag says an album diverges; the significance says how far the difference
# reaches, so a review list can sort and summarise without reading a file. Both
# are derived and neither is stored. The one stored thing is Ignore, which is a
# bookmark against a release version rather than a rejection of a diff — see the
# 7->8 migration in `activity_store` for why that distinction is the design.


def _ignore(album: Album) -> None:
    """Ignore `album`'s update at the version the last look reached.

    What the Ignore button does, with the assertion the button gets from having
    a release in hand: a look must have happened, or there is no version to
    bookmark and nothing to be ignoring.
    """
    assert album.mb_version is not None
    activity_store.ignore_update(album.id, release_version=album.mb_version)


def test_the_verdict_is_the_furthest_reaching_change_in_the_diff(tmp_path):
    """An enrichment arriving beside a retitle does not make the retitle an
    enrichment. The verdict decides how much of the album is in question, so it
    has to be the loudest thing in the diff — not the first, the last, or the
    most numerous."""
    album = _tagged(tmp_path, _release())
    both = _release("Test Album (remastered)")
    both["barcode"] = "5051234567890"

    album = gardener.refresh_flag(album, both).album

    assert album.update_significance == "identity"


def test_an_enrichment_on_its_own_is_recorded_as_one(tmp_path):
    """The other half of the test above: without it, a verdict hard-coded to
    "identity" would pass. This is also the level #273 will let a user trust,
    so it has to be reachable and it has to be right."""
    album = _tagged(tmp_path, _release())
    enriched = _release()
    enriched["barcode"] = "5051234567890"

    album = gardener.refresh_flag(album, enriched).album

    assert album.update_significance == "enrichment"


def test_a_credit_list_arriving_is_an_enrichment_verdict(tmp_path):
    """#389: the flag and the verdict answer different questions here.

    A collaboration with no `albumartists` IS a finding — the joined phrase
    cannot be split safely, so the list is the only record of where one artist
    ends and the next begins (#337, and the flag test above). But MusicBrainz
    filling in a tag no library predating Picard `3.0.0rc1` carries is not the
    album turning out to be a different album, and ranking it Identity put it in
    the Inbox above a genuine retitle.
    """
    from mutagen.mp4 import MP4

    from harmonist.tagger import ATOM_ALBUM_ARTISTS

    release = _release()
    release["artist-credit"] = [
        {"artist": {"id": "art-aaa", "name": "Jane", "sort-name": "Jane"}, "name": "Jane"},
        " & ",
        {"artist": {"id": "art-bbb", "name": "John", "sort-name": "John"}, "name": "John"},
    ]
    album = _tagged(tmp_path, release)
    f = MP4(album.path / "01 Track 1.m4a")
    del f[ATOM_ALBUM_ARTISTS]
    f.save()

    album = gardener.refresh_flag(album, release).album
    assert album.update_available is True
    assert album.update_significance == "enrichment"


def test_a_credit_list_that_names_somebody_else_is_still_identity(tmp_path):
    """The other half: the lowering is for an ABSENCE being filled, never for a
    list that disagrees. A wrong album artist is what the album IS, whatever the
    tag's age — and a rule that lowered on the field rather than on the change
    would hide it under the level #273 lets a user trust."""
    from mutagen.mp4 import MP4

    from harmonist.tagger import ATOM_ALBUM_ARTISTS

    release = _release()
    album = _tagged(tmp_path, release)
    f = MP4(album.path / "01 Track 1.m4a")
    f[ATOM_ALBUM_ARTISTS] = [b"Somebody Else"]
    f.save()

    album = gardener.refresh_flag(album, release).album
    assert album.update_available is True
    assert album.update_significance == "identity"


def test_a_tracklist_that_no_longer_fits_is_a_structural_verdict(tmp_path):
    """No plan can be built for this one, so the verdict cannot come from a
    diff — but "MusicBrainz has changed how many tracks this release has" is
    among the loudest things it can say, and reporting no verdict at all would
    leave the album flagged with nothing to show for it."""
    album = _tagged(tmp_path, _release(tracks=1))

    album = gardener.refresh_flag(album, _release(tracks=3)).album
    assert album.update_available is True
    assert album.update_significance == "structure"


def test_a_ripped_video_on_a_mixed_disc_is_not_a_structural_verdict(tmp_path):
    """*Fear Of Music (Super Deluxe Edition)* (#1056): a Blu-ray of audio and
    concert footage, every track of it on disk. The scan counts the video as
    the track it is (#193), so the album is Complete — and the verdict has to
    agree, or the Library flags a Structural update the album page can't show."""
    release = _release(tracks=1)
    release["medium-list"].append(
        {
            "position": "2",
            "format": "Blu-ray",
            "track-list": [
                {
                    "id": "rt-002",
                    "position": "1",
                    "title": "Track 2",
                    "recording": {"id": "rec-002", "title": "Track 2"},
                },
                {
                    "id": "rt-v1",
                    "position": "2",
                    "title": "Concert",
                    # Unflagged, as Fear Of Music's footage was: the disc is not
                    # all video either way, so the flag can't be what settles it.
                    "recording": {"id": "rec-v1", "title": "Concert"},
                },
            ],
        }
    )
    d = _album_dir(tmp_path, tracks=2)
    # Incomplete, because two audio files are all a tagging can write; the
    # video is then added the way Picard leaves one.
    tagger.tag_album(d, release, incomplete=True)
    write_picard_video(
        d / "2-02 Concert.m4v",
        album_id="rel-aaa",
        release_track_id="rt-v1",
        disc=2,
        track=2,
        track_total=2,
        disc_total=2,
    )
    sc.write(d, Sidecar(mb_release_id="rel-aaa", tagged_at=datetime.now(UTC)))
    album = next(a for a in scanner.scan(tmp_path) if a.path == d)
    # What makes the verdict ask the full question rather than the incomplete one.
    assert album.state is AlbumState.COMPLETE

    judged = gardener.refresh_flag(album, release).album
    assert (judged.update_available, judged.update_significance) == (False, None)


def test_an_album_with_nothing_outstanding_has_no_verdict(tmp_path):
    """The verdict is about an outstanding change, so an album that has none
    must not carry one — otherwise a review list built by significance would
    show every album in the library."""
    release = _release()
    album = _tagged(tmp_path, release)

    album = gardener.refresh_flag(album, release).album

    assert (album.update_available, album.update_significance) == (False, None)


def test_the_verdict_and_the_version_come_from_one_look(tmp_path):
    """They are read together and must be true of the same payload. An album
    carrying a verdict from one release beside a version from another would be
    muted by an Ignore that answered a different change."""
    album = _tagged(tmp_path, _release())
    moved = _release("Test Album (remastered)")

    album = gardener.refresh_flag(album, moved).album

    assert album.mb_version == gardener.release_version(moved)
    assert album.update_significance == "identity"


def test_an_ignore_holds_while_musicbrainz_sits_still(tmp_path):
    """What the user asked for: they have gone off to fix the release upstream,
    and until something lands they do not want to be asked about it again."""
    activity_store.init(tmp_path / "activity.db")
    album = _tagged(tmp_path, _release())
    album = gardener.refresh_flag(album, _release("Test Album (remastered)")).album
    _ignore(album)

    assert gardener.is_ignored(album, activity_store.ignored_updates()) is True
    assert album.update_available is True  # the flag stays a plain fact


def test_an_ignore_lapses_the_moment_musicbrainz_moves(tmp_path):
    """The point of ignoring rather than dismissing, and the reason the version
    is stored: an edit landing upstream is exactly the news the user was waiting
    for, and Harmonist cannot tell whether it was their own."""
    activity_store.init(tmp_path / "activity.db")
    album = _tagged(tmp_path, _release())
    album = gardener.refresh_flag(album, _release("Test Album (remastered)")).album
    _ignore(album)
    ignored = activity_store.ignored_updates()

    album = gardener.refresh_flag(album, _release("Test Album (remastered, expanded)")).album

    assert gardener.is_ignored(album, ignored) is False


def test_an_album_nobody_has_looked_at_is_not_ignored(tmp_path):
    """A stored bookmark plus an album with no version must not compare equal
    to anything. It is not flagged either, so there is nothing to mute — but a
    None matching a None would mute every unlooked-at album at once."""
    activity_store.init(tmp_path / "activity.db")
    album = _tagged(tmp_path, _release())
    assert album.mb_version is None
    activity_store.ignore_update(album.id, release_version="whatever")

    assert gardener.is_ignored(album, activity_store.ignored_updates()) is False


def test_the_pass_keeps_asking_about_an_ignored_album(tmp_path, monkeypatch):
    """Ignoring mutes the surfaces, never the check. Asking is the only thing
    that can ever un-mute an album, so a pass that skipped ignored albums would
    make Ignore permanent — the failure this whole design is arranged to
    avoid."""
    activity_store.init(tmp_path / "activity.db")
    album = _tagged(tmp_path, _release())
    _store(_release(), age=_stale())
    moved = _release("Test Album (remastered)")
    _serving(monkeypatch, moved)
    checked = sweep([album])
    album = _observed(checked, album)
    _ignore(album)

    gardener._asked.clear()
    _store(moved, age=_stale())
    expanded = _release("Test Album (remastered, expanded)")
    asked = _serving(monkeypatch, expanded)
    checked = sweep([album])
    album = _observed(checked, album)

    assert asked == ["rel-aaa"]  # it went and looked ...
    assert album.mb_version == gardener.release_version(expanded)  # ... and moved on
    assert gardener.is_ignored(album, activity_store.ignored_updates()) is False


# ---------------------------------------------------------------------------
# Ignore, from the outside (#271)
# ---------------------------------------------------------------------------


def _flagged(runner, title: str = "Test Album") -> Album:
    """The scanned album by that title, as the app holds it."""
    return next(a for a in runner.albums() if a.title == title)


def test_the_album_page_offers_ignore_and_the_way_to_fix_it_upstream(engaged, monkeypatch):
    """Both halves of the answer to an update you disagree with, and the order
    matters: MusicBrainz is canonical, so editing the release is the real
    remedy and ignoring is only how you wait for it to land."""
    cfg, engage = engaged
    _tagged(cfg.paths.music_dir, _release())
    monkeypatch.setattr(
        mb_lookup, "fetch_release", lambda *a, **k: _release("Test Album (remastered)")
    )
    client, runner = engage()

    body = client.get(f"/library/{_flagged(runner).id}/compare").text

    assert "musicbrainz.org/release/rel-aaa/edit" in body
    assert "Ignore until MusicBrainz changes" in body
    assert 'name="ignore"' in body, "a checkbox, not a button (#366)"


def test_an_update_the_comparison_cannot_see_is_stated_above_its_ignore_box(engaged, monkeypatch):
    """#1057: the Library flagged a Structural update while the album page
    showed nothing but an ignore box, with no finding above it to ignore.

    The verdict comes from the tagger's count guard and the page's account from
    its own comparison, and those two readings can part — they did over Fear Of
    Music's concert films (#1056). Whatever parts them, the page has to say what
    the Library is flagging, and the box has to sit under it. Here the guard is
    made to refuse an album the comparison finds clean, which is that state."""
    cfg, engage = engaged
    release = _release()
    _tagged(cfg.paths.music_dir, release)
    monkeypatch.setattr(mb_lookup, "fetch_release", lambda *a, **k: release)

    def refused(*a, **k):
        raise tagger.TagMismatchError("refused", files=1, tracks=2)

    monkeypatch.setattr(gardener, "plan_for", refused)
    client, runner = engage()
    album = _flagged(runner)

    body = client.get(f"/library/{album.id}/compare").text

    band = re.search(rf'<div id="album-update-{album.id}".*?</div>\s*</div>', body, re.DOTALL)
    assert band is not None
    legend = re.search(r'<h2 class="album-update__legend">(.*?)</h2>', band.group(0), re.DOTALL)
    assert legend is not None, "the band states the update rather than rendering empty"
    assert legend.group(1).strip() == "MusicBrainz lists 2 tracks, 1 on disk"
    assert "sev--structure" in band.group(0), "with the level the Library badged it at"
    assert "Ignore until MusicBrainz changes" in body


def test_an_album_with_nothing_outstanding_is_offered_neither(engaged, monkeypatch):
    """The block is about an update, so an album that has none must not carry
    it. The same template renders both, so this is the condition being tested
    and not a string that happens to be missing."""
    cfg, engage = engaged
    _tagged(cfg.paths.music_dir, _release())
    monkeypatch.setattr(mb_lookup, "fetch_release", lambda *a, **k: _release())
    client, runner = engage()

    body = client.get(f"/library/{_flagged(runner).id}/compare").text

    assert "Ignore until MusicBrainz changes" not in body


def _settings_only(engaged, monkeypatch):
    """An engaged app whose one album differs from its release only by the
    transform's spelling of the title — a Settings-only update (#685)."""
    cfg, engage = engaged
    release = {**_release(), "disambiguation": "expanded edition"}
    _tagged(cfg.paths.music_dir, release)  # the plain title
    monkeypatch.setattr(mb_lookup, "fetch_release", lambda *a, **k: release)
    cfg.tagging.transforms = [TagTransform.ALBUM_DISAMBIGUATION]
    return engage()


def _settings_notice(body: str) -> str | None:
    found = re.search(r'<p class="album-update__settings">(.*?)</p>', body, re.DOTALL)
    return " ".join(found.group(1).split()) if found else None


def test_a_settings_only_update_points_at_the_setting_not_at_ignore(engaged, monkeypatch):
    """#685. Nothing MusicBrainz did is on offer, so neither of the answers to a
    MusicBrainz change applies: there is no edit to make upstream, and Ignore
    would compete with the setting that is the real way out of it."""
    client, runner = _settings_only(engaged, monkeypatch)

    body = client.get(f"/library/{_flagged(runner).id}/compare").text

    assert _flagged(runner).update_significance == owned.Significance.SETTINGS
    chip = re.search(r'<span class="sev sev--settings"[^>]*>(.*?)</span>', body, re.DOTALL)
    assert chip and chip.group(1).split()[-1] == "Settings"
    assert (
        _settings_notice(body)
        == 'These changes follow your <a href="/settings#tagging">Settings</a>.'
    )
    assert 'name="ignore"' not in body
    assert "musicbrainz.org/release/rel-aaa/edit" not in body


def test_a_mixed_update_offers_ignore_and_names_the_settings_part(engaged, monkeypatch):
    """A MusicBrainz change beside the Settings one: Ignore is offered, for the
    MusicBrainz half, and the page still says which part is the user's own."""
    cfg, engage = engaged
    release = {**_release(), "disambiguation": "expanded edition"}
    _tagged(cfg.paths.music_dir, release)
    retitled = copy.deepcopy(release)
    retitled["medium-list"][0]["track-list"][0]["title"] = "Track One"
    retitled["medium-list"][0]["track-list"][0]["recording"]["title"] = "Track One"
    monkeypatch.setattr(mb_lookup, "fetch_release", lambda *a, **k: retitled)
    cfg.tagging.transforms = [TagTransform.ALBUM_DISAMBIGUATION]
    client, runner = engage()

    body = client.get(f"/library/{_flagged(runner).id}/compare").text

    assert _settings_notice(body) == (
        'Some of these changes follow your <a href="/settings#tagging">Settings</a>.'
    )
    assert 'name="ignore"' in body


def test_a_settings_only_update_cannot_be_ignored(engaged, monkeypatch):
    """The route, not just the page: a stale tab or a hand-made POST must not
    leave a bookmark that hides a change the user can only answer in Settings."""
    client, runner = _settings_only(engaged, monkeypatch)
    album_id = _flagged(runner).id
    client.get(f"/library/{album_id}/compare")

    r = client.post(f"/library/{album_id}/ignore-update", data={"ignore": "true"})

    assert r.status_code == 200
    assert album_id not in activity_store.ignored_updates()


def test_an_ignore_never_hides_a_settings_only_update(tmp_path):
    """The read side of the same rule. A mixed update was ignored, and then
    another tool took MusicBrainz's half — the release has not moved, so the
    bookmark still matches, but what is left is only the user's setting and an
    album page that offers no Ignore box to untick."""
    activity_store.init(tmp_path / "activity.db")
    album = _tagged(tmp_path, _release())
    album.update_available = True
    album.update_significance = owned.Significance.SETTINGS
    album.mb_version = "v1"
    activity_store.ignore_update(album.id, release_version="v1")

    assert gardener.is_ignored(album, activity_store.ignored_updates()) is False


def test_ignoring_takes_the_album_out_of_the_update_filter(engaged, monkeypatch):
    """What the user asked Ignore to do: stop being listed as work."""
    cfg, engage = engaged
    _tagged(cfg.paths.music_dir, _release())
    monkeypatch.setattr(
        mb_lookup, "fetch_release", lambda *a, **k: _release("Test Album (remastered)")
    )
    client, runner = engage()
    album_id = _flagged(runner).id
    client.get(f"/library/{album_id}/compare")  # the look that raises the flag
    assert "Test Album" in client.get("/library?filter=update-available").text

    r = client.post(f"/library/{album_id}/ignore-update", data={"ignore": "true"})

    assert r.status_code == 200
    assert "Test Album" not in client.get("/library?filter=update-available").text


def test_ignoring_leaves_the_flag_and_the_files_alone(engaged, monkeypatch):
    """Ignoring is about what gets presented as work, never about what is true.
    The difference is still there, the tile still says so, and nothing has been
    written to the album — so nothing has to be recomputed when the ignore
    lapses."""
    cfg, engage = engaged
    album_dir = _tagged(cfg.paths.music_dir, _release()).path
    monkeypatch.setattr(
        mb_lookup, "fetch_release", lambda *a, **k: _release("Test Album (remastered)")
    )
    client, runner = engage()
    album_id = _flagged(runner).id
    client.get(f"/library/{album_id}/compare")
    before = {p: p.read_bytes() for p in sorted(album_dir.iterdir())}

    client.post(f"/library/{album_id}/ignore-update", data={"ignore": "true"})

    assert _flagged(runner).update_available is True
    assert {p: p.read_bytes() for p in sorted(album_dir.iterdir())} == before


def test_an_ignored_album_says_so_and_offers_the_way_back(engaged, monkeypatch):
    """The escape hatch, and it has to be on the page rather than only in the
    press that set it — the user comes back to this album a week later."""
    cfg, engage = engaged
    _tagged(cfg.paths.music_dir, _release())
    monkeypatch.setattr(
        mb_lookup, "fetch_release", lambda *a, **k: _release("Test Album (remastered)")
    )
    client, runner = engage()
    album_id = _flagged(runner).id
    client.get(f"/library/{album_id}/compare")
    client.post(f"/library/{album_id}/ignore-update", data={"ignore": "true"})

    body = client.get(f"/library/{album_id}/compare").text

    # The tick IS the state since #366 — no second label to read it off.
    assert "checked" in body
    # The promise, not just the state: "ignored" alone reads as "silenced", and
    # someone who believed that would never tick it. It moved to the title,
    # which is where a checkbox has room to explain itself.
    assert "list this album's update again" in body


def test_stopping_ignoring_lists_the_album_again(engaged, monkeypatch):
    """The undo, end to end."""
    cfg, engage = engaged
    _tagged(cfg.paths.music_dir, _release())
    monkeypatch.setattr(
        mb_lookup, "fetch_release", lambda *a, **k: _release("Test Album (remastered)")
    )
    client, runner = engage()
    album_id = _flagged(runner).id
    client.get(f"/library/{album_id}/compare")
    client.post(f"/library/{album_id}/ignore-update", data={"ignore": "true"})

    client.post(f"/library/{album_id}/ignore-update")  # unticked: no field posted

    assert "Test Album" in client.get("/library?filter=update-available").text


def test_ignoring_an_album_nothing_has_compared_is_refused(engaged):
    """There is no version to bookmark, so the mute could never lapse — which
    is the one way this feature could silence an album for good."""
    cfg, engage = engaged
    _tagged(cfg.paths.music_dir, _release())
    client, runner = engage()
    album = _flagged(runner)
    assert album.mb_version is None

    r = client.post(f"/library/{album.id}/ignore-update", data={"ignore": "true"})

    assert r.status_code == 200
    assert "Nothing to ignore" in r.text
    assert activity_store.ignored_updates() == {}


def test_taking_the_update_clears_the_ignore(engaged, monkeypatch, loop_jobs, request):
    """The files now say what MusicBrainz says, so there is nothing to wait for.
    A bookmark left behind would mute the NEXT divergence on this album if
    MusicBrainz happened not to move in between — which is what an external
    re-tag in Picard produces."""
    cfg, engage = engaged
    _tagged(cfg.paths.music_dir, _release())
    monkeypatch.setattr(
        mb_lookup, "fetch_release", lambda *a, **k: _release("Test Album (remastered)")
    )
    # The re-tag path asks the Cover Art Archive, which a test must not.
    monkeypatch.setattr("harmonist.cover_art.front_image", lambda *a, **kw: None)
    client, runner = engage()
    loop_jobs(runner.jobs, client=client)
    from test.artwork_helpers import StubArchive

    archive = StubArchive(runner.jobs)
    client.app.state.cover_archive = archive
    request.addfinalizer(lambda: asyncio.run(archive.close()))
    album_id = _flagged(runner).id
    client.get(f"/library/{album_id}/compare")
    client.post(f"/library/{album_id}/ignore-update", data={"ignore": "true"})
    assert album_id in activity_store.ignored_updates()

    assert client.post(f"/retag/{album_id}").status_code == 200
    finish_writes(client.app)
    assert activity_store.ignored_updates() == {}


def _cell(body: str, label: str) -> str:
    """The `<dd>` for one labelled row, wherever on the page it sits."""
    found = re.search(rf"<dt>{re.escape(label)}</dt>\s*<dd>(.*?)</dd>", body, re.DOTALL)
    assert found, f"no {label} row"
    return found.group(1)


def test_the_band_draws_a_difference_exactly_as_the_album_panel_does(engaged, monkeypatch):
    """#386. A corrected sort name reaches this page twice — `Album artist sort`
    in the Tags panel, `Artist sort` in the band under the tracklist — and the
    two were drawn by different markup: the panel stacked the readings and marked
    what changed inside them, the band put them inline and struck the files'
    reading through, which is the one thing the panel says outright it never does.

    Asserted as the two cells carrying the same structure rather than as one
    cell's expected markup, because the finding was never about either cell
    alone: it is that a reader met the same fact in two shapes on one screen.
    """
    cfg, engage = engaged
    _tagged(cfg.paths.music_dir, _release(tracks=2), tracks=2)
    corrected = copy.deepcopy(_release(tracks=2))
    corrected["artist-credit"][0]["artist"]["sort-name"] = "Test Artist"
    monkeypatch.setattr(mb_lookup, "fetch_release", lambda *a, **k: corrected)
    client, runner = engage()

    body = client.get(f"/library/{runner.albums()[0].id}/compare").text

    panel = _cell(body, "Album artist sort")
    band = _cell(body[body.index("track-foot") :], "Artist sort")
    classes = lambda cell: sorted(re.findall(r'class="([^"]+)"', cell))
    assert classes(band) == classes(panel)
    # And what that structure is, so the pair can't agree by both going wrong:
    # stacked, with the change marked inside the value and MusicBrainz's reading
    # carrying its hexagon.
    assert "tag-pair" in classes(band)
    assert "diff-run" in classes(band)
    assert "mb-mark" in classes(band)


def test_a_cached_archive_cover_is_not_an_update(tmp_path, monkeypatch):
    """The pass is about TAGS, and it said so by passing `cover_path=None` —
    which stopped being enough (#442, #448).

    `decide_artwork` gained a second source: with a cached archive image it can
    now produce a winner without a folder cover, so a plan that was artwork-free
    by construction started carrying an ARTWORK change. `owned.ranked` raises on
    one deliberately, which turned the album page's own comparison into a 500
    for every album whose archive cover happened to be on disk.
    """
    from harmonist import cover_art, formats
    from test.test_artwork import jpeg_bytes

    cover_art.configure_cache(tmp_path / "caa")
    release = _release()
    album = _tagged(tmp_path / "music", release)
    # Art on the tracks and no `cover.jpg` beside them — the album shape #442
    # opened up, and the one where the archive can win without a folder cover.
    for track in album.path.glob("*.m4a"):
        formats.write_cover(track, jpeg_bytes(400, 400))
    # Something the archive holds that beats it — the shape a check leaves
    # behind for a winner, and a press of "load" for a loser.
    cover_art.cache_image(release["id"], jpeg_bytes(3000, 3000), "image/jpeg")

    # Nothing about the tags changed, so there is no update — and asking must
    # not raise.
    assert _flag(album, release) is False
    assert gardener.plan_for(album, release).changes == {}

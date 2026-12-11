"""Barcode discovery uses purchased tags; it never writes to the audio files."""

import asyncio
import re
import shutil
from unittest.mock import Mock

import pytest
from bs4 import BeautifulSoup
from mutagen.flac import FLAC
from mutagen.mp4 import MP4

from harmonist import mb_cache, mb_search, scanner, sidecar
from harmonist.models import FoundBy, MatchCandidate, Sidecar
from harmonist.provenance import Origin
from test import async_reconcile as reconcile
from test import test_web

cfg = test_web.cfg
client = test_web.client

BARCODE = "0801061000332"
MBID = "b1a3a871-16c2-4e8b-b775-22785decf471"
OTHER = "2bf4bf22-ddb6-41da-8870-8913bd7f3f5a"


def album(root, suffix="m4a"):
    path = root / "LFO" / "Frequencies"
    path.mkdir(parents=True)
    file = path / f"01 LFO.{suffix}"
    shutil.copy(f"test/fixtures/sine.{suffix}", file)
    tags = MP4(file) if suffix == "m4a" else FLAC(file)
    tags.clear()
    if suffix == "m4a":
        tags["©alb"] = ["Frequencies"]
        tags["aART"] = ["LFO"]
        tags["----:com.apple.iTunes:UPC"] = [BARCODE.encode()]
    else:
        tags["ALBUM"] = ["Frequencies"]
        tags["ALBUMARTIST"] = ["LFO"]
        tags["UPC"] = [BARCODE]
    tags.save()
    return path, file


def release(mbid=MBID, barcode=BARCODE):
    return {
        "id": mbid,
        "title": "Frequencies",
        "barcode": barcode,
        "artist-credit-phrase": "LFO",
        "medium-list": [
            {
                "position": "1",
                "track-count": "1",
                "track-list": [
                    {
                        "position": "1",
                        "number": "1",
                        "length": "1000",
                        "recording": {"title": "LFO"},
                    }
                ],
            }
        ],
    }


def services(monkeypatch, releases):
    search = Mock(return_value={"release-list": releases, "release-count": len(releases)})
    fetch = Mock(side_effect=lambda mbid, **kw: next(r for r in releases if r["id"] == mbid))

    async def search_async(**kwargs):
        return await asyncio.to_thread(search, **kwargs)

    async def fetch_async(mbid, store, **kwargs):
        return await asyncio.to_thread(fetch, mbid, **kwargs)

    monkeypatch.setattr("harmonist.mb_client.search_releases", search)
    monkeypatch.setattr("harmonist.mb_cache.fetch_release", fetch)
    monkeypatch.setattr("harmonist.mb_client.search_releases_async", search_async)
    monkeypatch.setattr("harmonist.mb_cache.fetch_release_async", fetch_async)
    return search, fetch


def qobuz_album(root):
    path, file = album(root)
    tags = MP4(file)
    tags["----:com.apple.iTunes:QBZ:TID"] = [b"3775344"]
    tags.save()
    return path, file


def qobuz_release(mbid=OTHER):
    result = release(mbid, "801061000332")
    result["medium-list"][0]["format"] = "Digital Media"
    result["medium-list"][0]["track-list"][0]["length"] = "207000"
    result["url-relation-list"] = [
        {
            "type": "purchase for download",
            "target": "https://www.qobuz.com/us-en/album/frequencies-lfo/0801061000332",
        }
    ]
    return result


def test_adoption_narrows_qobuz_barcode_but_preserves_duration_confidence(tmp_path, monkeypatch):
    path, file = qobuz_album(tmp_path)
    before = file.read_bytes()
    search, fetch = services(monkeypatch, [release(), qobuz_release()])

    result = reconcile.reconcile_album(path, fetch_urls=lambda _: [])

    assert result.mb_match_candidate is not None
    assert result.mb_match_candidate.mb_release_id == OTHER
    assert result.mb_match_candidate.confidence == "approximate"
    assert result.mb_match_candidate.found_by == FoundBy.BARCODE
    assert result.mb_release_id is None
    assert file.read_bytes() == before
    assert search.call_count == 1 and fetch.call_count == 2
    assert reconcile.reconcile_album(path, fetch_urls=lambda _: []) is None
    assert search.call_count == 1 and fetch.call_count == 2


@pytest.mark.parametrize("override", [None, Origin.QOBUZ, Origin.CD, Origin.UNKNOWN])
def test_barcode_lookup_uses_effective_qobuz_origin(client, cfg, monkeypatch, override):
    path, file = (
        album(cfg.paths.music_dir) if override is Origin.QOBUZ else qobuz_album(cfg.paths.music_dir)
    )
    sidecar.write(path, Sidecar(origin_override=override))
    aid = scanner.scan(cfg.paths.music_dir)[0].id
    before = file.read_bytes()
    _, fetch = services(monkeypatch, [release(), qobuz_release()])

    response = client.post(f"/manual/{aid}/barcode")

    assert response.status_code == 200
    # A search lists; it stores nothing, a narrowed suggestion included (#933).
    assert sidecar.read(path).mb_match_candidate is None
    assert MBID in response.text and OTHER in response.text
    rows = BeautifulSoup(response.text, "html.parser").select('[role="listitem"]')
    suggested = [row for row in rows if row.get("aria-label") == "Suggested release"]
    if override in {None, Origin.QOBUZ}:
        # The release the Qobuz origin narrows the barcode to leads, marked.
        assert len(suggested) == 1 and rows[0] is suggested[0]
        assert suggested[0].select_one(f'button[hx-get^="/review/{aid}?release={OTHER}"]')
        assert fetch.call_count == 2
        assert all(c.kwargs["max_age"] == mb_cache.FRESH for c in fetch.call_args_list)
    else:
        assert suggested == []
        assert fetch.call_count == 0
    assert sidecar.read(path).mb_release_id is None
    assert file.read_bytes() == before


@pytest.mark.parametrize(
    "case",
    [
        "both",
        "neither",
        "cd",
        "extra_tracks",
        "unknown_media",
        "conflicting_origin",
        "truncated",
        "over_budget",
        "lookalike_host",
    ],
)
def test_qobuz_narrowing_leaves_uncertain_results_for_review(tmp_path, monkeypatch, case):
    path, file = qobuz_album(tmp_path)
    preferred = qobuz_release()
    candidates = [release(), preferred]
    if case == "both":
        candidates[0] = qobuz_release(MBID)
    elif case == "neither":
        preferred["url-relation-list"] = []
    elif case == "cd":
        preferred["medium-list"][0]["format"] = "CD"
    elif case == "extra_tracks":
        preferred["medium-list"][0]["track-list"] *= 2
        preferred["medium-list"][0]["track-count"] = "2"
    elif case == "unknown_media":
        del preferred["medium-list"][0]["format"]
    elif case == "conflicting_origin":
        tags = MP4(file)
        tags["©cmt"] = ["Amazon.com Song ID: 123"]
        tags.save()
    elif case == "over_budget":
        candidates.extend(release(f"other-{i}") for i in range(4))
    elif case == "lookalike_host":
        preferred["url-relation-list"][0]["target"] = "https://qobuz.com.example.org/album/123"
    search, fetch = services(monkeypatch, candidates)
    if case == "truncated":
        search.return_value["release-count"] = 101

    result = reconcile.reconcile_album(path, fetch_urls=lambda _: [])

    assert result is not None and result.mb_match_candidate is None
    assert result.mb_release_id is None
    assert fetch.call_count == (
        0 if case in {"conflicting_origin", "truncated", "over_budget"} else 2
    )


def test_qobuz_candidate_fetch_failure_does_not_hide_ambiguity(client, cfg, monkeypatch):
    from harmonist.mb_lookup import MBError

    path, _ = qobuz_album(cfg.paths.music_dir)
    sidecar.write(path, Sidecar())
    aid = scanner.scan(cfg.paths.music_dir)[0].id
    _, fetch = services(monkeypatch, [qobuz_release(), release()])
    fetch.side_effect = [qobuz_release(), MBError("offline")]
    before = (path / ".harmonist.json").read_bytes()

    response = client.post(f"/manual/{aid}/barcode")

    assert "Barcode lookup failed" in response.text
    assert "offline" in response.text
    assert (path / ".harmonist.json").read_bytes() == before


@pytest.mark.parametrize("change", ["origin", "suggestion", "matched"])
def test_qobuz_lookup_preserves_decisions_made_during_fetch(client, cfg, monkeypatch, change):
    from dataclasses import replace

    path, _ = qobuz_album(cfg.paths.music_dir)
    original = Sidecar()
    sidecar.write(path, original)
    aid = scanner.scan(cfg.paths.music_dir)[0].id
    _, fetch = services(monkeypatch, [release(), qobuz_release()])
    current = {
        "origin": replace(original, origin_override=Origin.CD),
        "suggestion": replace(
            original,
            mb_match_candidate=MatchCandidate(
                mb_release_id=MBID, confidence="approximate", file_count=1, track_count=1
            ),
        ),
        "matched": replace(original, mb_release_id=MBID),
    }[change]
    fetched = fetch.side_effect

    def meanwhile(mbid, **kwargs):
        sidecar.write(path, current)
        return fetched(mbid, **kwargs)

    fetch.side_effect = meanwhile
    response = client.post(f"/manual/{aid}/barcode")

    # A search writes nothing, so what changed while it ran stands (#933).
    assert response.status_code == 200
    assert sidecar.read(path).origin_override == current.origin_override
    assert sidecar.read(path).mb_match_candidate == current.mb_match_candidate
    assert sidecar.read(path).mb_release_id == current.mb_release_id


def test_qobuz_suggestion_follows_a_merged_release_id(tmp_path, monkeypatch):
    path, _ = qobuz_album(tmp_path)
    _, fetch = services(monkeypatch, [release(), qobuz_release()])
    fetch.side_effect = None
    fetch.return_value = qobuz_release()

    result = reconcile.reconcile_album(path, fetch_urls=lambda _: [])

    assert result.mb_match_candidate.mb_release_id == OTHER
    assert fetch.call_count == 2


def test_qobuz_adoption_reuses_cached_candidate_payloads(tmp_path, monkeypatch):
    from harmonist import activity_store, mb_lookup

    activity_store.init_memory()
    candidates = [release(), qobuz_release()]
    search = Mock(return_value={"release-list": candidates, "release-count": 2})
    fetch = Mock(side_effect=lambda mbid: next(r for r in candidates if r["id"] == mbid))

    async def search_async(**kwargs):
        return await asyncio.to_thread(search, **kwargs)

    async def fetch_async(mbid):
        return await asyncio.to_thread(fetch, mbid)

    monkeypatch.setattr("harmonist.mb_client.search_releases", search)
    monkeypatch.setattr(mb_lookup, "fetch_release", fetch)
    monkeypatch.setattr("harmonist.mb_client.search_releases_async", search_async)
    monkeypatch.setattr(mb_lookup, "fetch_release_async", fetch_async)

    for copy in ("first", "second"):
        path, _ = qobuz_album(tmp_path / copy)
        result = reconcile.reconcile_album(path, fetch_urls=lambda _: [])
        assert result.mb_match_candidate.mb_release_id == OTHER

    assert search.call_count == 2
    assert fetch.call_count == 2  # Two releases, reused for the second copy.


def test_qobuz_narrowing_revalidates_even_the_other_candidates_barcode(tmp_path, monkeypatch):
    path, _ = qobuz_album(tmp_path)
    _, fetch = services(monkeypatch, [qobuz_release(), release()])
    fetch.side_effect = [qobuz_release(), release(barcode="0801061000639")]

    with pytest.raises(mb_search.MBSearchError, match="changed"):
        reconcile.reconcile_album(path, fetch_urls=lambda _: [])

    assert sidecar.read(path) is None


@pytest.mark.parametrize("suffix", ["flac", "m4a"])
@pytest.mark.parametrize("media_format", ["Digital Media", "CD"])
def test_adoption_suggests_unique_barcode_without_tagging(
    tmp_path, monkeypatch, suffix, media_format
):
    path, file = album(tmp_path, suffix)
    before = file.read_bytes()
    candidate = release()
    candidate["medium-list"][0]["format"] = media_format
    search, fetch = services(monkeypatch, [candidate])
    result = reconcile.reconcile_album(path, fetch_urls=lambda _: [])
    assert result is not None
    assert result.mb_release_id is None
    assert result.mb_match_candidate.mb_release_id == MBID
    assert file.read_bytes() == before
    assert search.call_count == fetch.call_count == 1
    assert reconcile.reconcile_album(path, fetch_urls=lambda _: []) is None
    assert search.call_count == 1
    sidecar.write(path, Sidecar())  # dismissed / already adopted
    assert reconcile.reconcile_album(path, fetch_urls=lambda _: []) is None
    assert search.call_count == 1


def test_lfo_equivalent_barcodes_are_multiple_candidates(tmp_path, monkeypatch):
    path, file = album(tmp_path)
    before = file.read_bytes()
    variation = {**release(OTHER, "801061000332"), "title": "Frequencies (Remastered)"}
    search, fetch = services(monkeypatch, [release(), variation])
    result = reconcile.reconcile_album(path, fetch_urls=lambda _: [])
    assert result is not None
    assert result.mb_release_id is None
    assert result.mb_match_candidate is None
    assert file.read_bytes() == before
    assert search.call_count == 1
    assert fetch.call_count == 0
    query = search.call_args.kwargs["query"]
    assert "0801061000332" in query and "801061000332" in query


def test_search_hits_must_have_the_same_barcode(tmp_path, monkeypatch):
    path, _ = album(tmp_path)
    search, fetch = services(monkeypatch, [release(barcode="0801061000639")])
    result = reconcile.reconcile_album(path, fetch_urls=lambda _: [])
    assert result is not None and result.mb_match_candidate is None
    assert search.call_count == 1 and fetch.call_count == 0


@pytest.mark.parametrize(
    "artist,title", [("L.F.O.", "Frequencies"), ("LFO", "Frequencies (Remastered)")]
)
def test_name_variations_do_not_hide_barcode_results(tmp_path, monkeypatch, artist, title):
    path, file = album(tmp_path)
    before = file.read_bytes()
    variation = {**release(), "artist-credit-phrase": artist, "title": title}
    services(monkeypatch, [variation])
    result = reconcile.reconcile_album(path, fetch_urls=lambda _: [])
    assert result.mb_match_candidate.mb_release_id == MBID
    assert result.mb_release_id is None
    assert file.read_bytes() == before


def test_barcode_discovery_does_not_require_name_tags(tmp_path, monkeypatch):
    path, file = album(tmp_path)
    tags = MP4(file)
    del tags["aART"]
    del tags["©alb"]
    tags.save()
    services(monkeypatch, [release()])
    result = reconcile.reconcile_album(path, fetch_urls=lambda _: [])
    assert result.mb_match_candidate.mb_release_id == MBID


def test_conflicting_identifiers_skip_lookup(tmp_path, monkeypatch):
    path, file = album(tmp_path)
    tags = MP4(file)
    tags["----:com.apple.iTunes:BARCODE"] = [b"0801061000639"]
    tags.save()
    search, fetch = services(monkeypatch, [release()])
    assert reconcile.reconcile_album(path, fetch_urls=lambda _: []) is None
    assert search.call_count == fetch.call_count == 0


def test_lookup_failure_is_not_adoption(tmp_path, monkeypatch):
    path, _ = album(tmp_path)
    search, _ = services(monkeypatch, [])
    from harmonist import mb_client

    search.side_effect = mb_client.NetworkError("offline")
    with pytest.raises(mb_search.MBSearchError, match="offline"):
        reconcile.reconcile_album(path, fetch_urls=lambda _: [])
    assert sidecar.read(path) is None


def test_barcode_search_lists_lfo_choices(client, cfg, monkeypatch):
    path, file = album(cfg.paths.music_dir)
    sidecar.write(path, Sidecar())
    aid = scanner.scan(cfg.paths.music_dir)[0].id
    before = file.read_bytes()
    services(monkeypatch, [release(), release(OTHER, "801061000332")])
    response = client.post(f"/manual/{aid}/barcode")
    assert response.status_code == 200
    assert MBID in response.text and OTHER in response.text
    assert file.read_bytes() == before
    assert sidecar.read(path).mb_match_candidate is None


def test_barcode_search_marks_its_suggestion_from_a_fresh_release(client, cfg, monkeypatch):
    path, file = album(cfg.paths.music_dir)
    sidecar.write(path, Sidecar())
    aid = scanner.scan(cfg.paths.music_dir)[0].id
    before = file.read_bytes()
    _, fetch = services(monkeypatch, [release()])
    response = client.post(f"/manual/{aid}/barcode")
    assert response.status_code == 200
    row = BeautifulSoup(response.text, "html.parser").select_one(
        '[role="listitem"][aria-label="Suggested release"]'
    )
    assert row is not None and row.select_one(f'button[hx-get^="/review/{aid}?release={MBID}"]')
    assert sidecar.read(path).mb_match_candidate is None
    assert fetch.call_args.kwargs["max_age"] == mb_cache.FRESH
    assert file.read_bytes() == before


def test_truncated_results_never_claim_uniqueness(tmp_path, monkeypatch):
    path, _ = album(tmp_path)
    search, fetch = services(monkeypatch, [release()])
    search.return_value["release-count"] = 101
    result = reconcile.reconcile_album(path, fetch_urls=lambda _: [])
    assert result is not None and result.mb_match_candidate is None
    assert fetch.call_count == 0


@pytest.mark.parametrize("suffix", ["flac", "m4a"])
@pytest.mark.parametrize("second_code", [None, "0801061000639", "0801061000333"])
def test_every_file_must_supply_consistent_valid_evidence(
    tmp_path, monkeypatch, suffix, second_code
):
    path, file = album(tmp_path, suffix)
    second = path / f"02 Other.{suffix}"
    shutil.copy(file, second)
    tags = FLAC(second) if suffix == "flac" else MP4(second)
    key = "UPC" if suffix == "flac" else "----:com.apple.iTunes:UPC"
    if second_code is None:
        del tags[key]
    else:
        tags[key] = [second_code if suffix == "flac" else second_code.encode()]
    tags.save()
    search, _ = services(monkeypatch, [release()])
    assert reconcile.reconcile_album(path, fetch_urls=lambda _: []) is None
    assert search.call_count == 0
    assert scanner.scan(tmp_path)[0].barcode is None


def test_tasks_starts_barcode_adoption(client, cfg, monkeypatch):
    album(cfg.paths.music_dir)
    start = Mock()
    monkeypatch.setattr(client.app.state.reconcile_runner, "start", start)
    assert client.get("/tasks").status_code == 200
    start.assert_called_once()


def test_barcode_selection_requires_review_even_with_exact_lengths(client, cfg, monkeypatch):
    path, file = album(cfg.paths.music_dir)
    sidecar.write(path, Sidecar())
    aid = scanner.scan(cfg.paths.music_dir)[0].id
    before = file.read_bytes()
    exact = release()
    exact["medium-list"][0]["track-list"][0]["length"] = str(round(MP4(file).info.length * 1000))
    # Fetched through the cache, which keeps it for every step of the review.
    monkeypatch.setattr("harmonist.mb_lookup.fetch_release", lambda mbid: exact)
    response = client.get(f"/review/{aid}", params={"release": MBID, "found_by": "barcode"})
    assert response.status_code == 200
    loader = BeautifulSoup(response.text, "html.parser").select_one("[hx-trigger='load']")
    assert loader is not None
    review = client.get(loader["hx-get"])
    assert "Confirm suggestion" in review.text
    assert sidecar.read(path).mb_match_candidate is None
    assert sidecar.read(path).mb_release_id is None
    assert file.read_bytes() == before


def test_barcode_search_failure_is_reported_and_writes_nothing(client, cfg, monkeypatch):
    path, _ = album(cfg.paths.music_dir)
    _, fetch = services(monkeypatch, [release()])
    sidecar.write(path, Sidecar())
    aid = scanner.scan(cfg.paths.music_dir)[0].id
    before = (path / ".harmonist.json").read_bytes()
    from harmonist.mb_lookup import MBError

    fetch.side_effect = MBError("offline")
    response = client.post(f"/manual/{aid}/barcode")
    assert "Barcode lookup failed" in response.text
    assert (path / ".harmonist.json").read_bytes() == before


def test_empty_lookup_remains_retryable_and_offers_harmony(client, cfg, monkeypatch):
    path, _ = album(cfg.paths.music_dir)
    search, fetch = services(monkeypatch, [])
    reconcile.reconcile_album(path, fetch_urls=lambda _: [])
    aid = scanner.scan(cfg.paths.music_dir)[0].id
    page = client.get(f"/album/{aid}")
    # Qobuz's Harmony provider searches the literal spelling; padding this UPC
    # to GTIN-14 loses the Qobuz result even though MB comparison needs padding.
    assert 'value="barcode"' in page.text
    response = client.post(f"/manual/{aid}/barcode")
    assert "No matches" in response.text
    assert "gtin=0801061000332" in response.text
    assert "Open in Harmony" in response.text
    assert search.call_count == 2 and fetch.call_count == 0


def test_search_and_fetched_release_must_agree(tmp_path, monkeypatch):
    path, _ = album(tmp_path)
    _, fetch = services(monkeypatch, [release()])
    fetch.side_effect = None
    fetch.return_value = release(barcode="0801061000639")
    with pytest.raises(mb_search.MBSearchError, match="changed"):
        reconcile.reconcile_album(path, fetch_urls=lambda _: [])
    assert sidecar.read(path) is None


def test_store_url_search_lists_one_release_without_suggesting(client, cfg, monkeypatch):
    path, file = album(cfg.paths.music_dir)
    sidecar.write(path, Sidecar(store_url="https://lfo.bandcamp.com/album/frequencies"))
    aid = scanner.scan(cfg.paths.music_dir)[0].id
    before = file.read_bytes()
    _, fetch = services(monkeypatch, [release()])
    lookup = Mock(return_value=([{"id": MBID}], 1))
    monkeypatch.setattr("harmonist.mb_lookup.candidate_summaries_for_url", lookup)
    response = client.post(f"/manual/{aid}/candidates", data={"suggest": "true"})
    assert response.status_code == 200
    assert response.headers["HX-Retarget"] == f"#mbid-results-{aid}"
    assert "Store URL matches" in response.text
    assert sidecar.read(path).mb_match_candidate is None
    assert sidecar.read(path).mb_release_id is None
    assert file.read_bytes() == before
    assert lookup.call_count == 1
    assert fetch.call_count == 0


@pytest.mark.parametrize("lookup", ["barcode", "candidates"])
def test_a_lookup_never_replaces_a_suggestion_awaiting_the_user(client, cfg, monkeypatch, lookup):
    """#638: after the "wrong match" pencil, the barcode lookup and then the
    store-URL lookup each wrote a suggestion, the second silently replacing the
    first while the user may have been reviewing it.

    A search only lists (#933), so the tools stay usable beside a waiting
    suggestion: the user can look for another release, and the suggestion stays
    as it was until they confirm one."""
    path, _ = album(cfg.paths.music_dir)
    waiting = MatchCandidate(
        mb_release_id=OTHER,
        confidence="approximate",
        file_count=1,
        track_count=1,
        found_by=FoundBy.BARCODE,
    )
    sidecar.write(
        path,
        Sidecar(store_url="https://lfo.bandcamp.com/album/frequencies", mb_match_candidate=waiting),
    )
    aid = scanner.scan(cfg.paths.music_dir)[0].id
    services(monkeypatch, [release()])
    by_url = Mock(return_value=([{"id": MBID}], 1))
    monkeypatch.setattr("harmonist.mb_lookup.candidate_summaries_for_url", by_url)
    before = (path / ".harmonist.json").read_bytes()

    response = client.post(f"/manual/{aid}/{lookup}", data={"suggest": "true"})

    assert response.status_code == 200
    assert f'hx-get="/review/{aid}?release={MBID}' in response.text
    assert (path / ".harmonist.json").read_bytes() == before


@pytest.mark.parametrize("lookup", ["barcode", "candidates"])
def test_a_suggestion_written_while_a_lookup_runs_is_kept(client, cfg, monkeypatch, lookup):
    """#638, the race: a lookup takes seconds against MusicBrainz, and a
    suggestion can land meanwhile. A search writes nothing, so it stands."""
    store_url = "https://lfo.bandcamp.com/album/frequencies"
    path, _ = album(cfg.paths.music_dir)
    sidecar.write(path, Sidecar(store_url=store_url))
    aid = scanner.scan(cfg.paths.music_dir)[0].id
    _, fetch = services(monkeypatch, [release()])
    landed = MatchCandidate(
        mb_release_id=OTHER,
        confidence="approximate",
        file_count=1,
        track_count=1,
        found_by=FoundBy.BARCODE if lookup == "candidates" else FoundBy.STORE_URL,
    )
    fetched = fetch.side_effect

    def meanwhile(mbid, **kwargs):
        sidecar.write(path, Sidecar(store_url=store_url, mb_match_candidate=landed))
        return fetched(mbid, **kwargs)

    fetch.side_effect = meanwhile

    def url_lookup(url):
        sidecar.write(path, Sidecar(store_url=store_url, mb_match_candidate=landed))
        return [{"id": MBID}], 1

    monkeypatch.setattr("harmonist.mb_lookup.candidate_summaries_for_url", url_lookup)

    response = client.post(f"/manual/{aid}/{lookup}", data={"suggest": "true"})

    assert response.status_code == 200
    kept = sidecar.read(path).mb_match_candidate
    assert kept is not None and kept.mb_release_id == OTHER


def _barcode_trigger(html, aid):
    form = re.search(rf'<form hx-post="/manual/{aid}/barcode"[^>]*>', html)
    assert form is not None
    trigger = re.search(r'hx-trigger="([^"]*)"', form.group(0))
    assert trigger is not None
    return trigger.group(1)


@pytest.mark.parametrize("tagged", [False, True])
def test_a_new_album_tagged_with_an_mbid_does_not_look_itself_up(client, cfg, tagged):
    """#671: a CD tagged in Picard, then added, is New until auto-reconcile
    adopts its tag MBID. The card's barcode lookup fired on load and raced
    reconcile, losing with "Album was matched while the lookup ran". The files
    already name their release, so only an untagged album looks itself up; the
    tagged one keeps the lookup for when it's asked for."""
    _, file = album(cfg.paths.music_dir)
    if tagged:
        tags = MP4(file)
        tags["----:com.apple.iTunes:MusicBrainz Album Id"] = [MBID.encode()]
        tags.save()
    aid = scanner.scan(cfg.paths.music_dir)[0].id

    trigger = _barcode_trigger(client.get(f"/album/{aid}").text, aid)

    assert ("load" in trigger) is not tagged
    assert "submit" in trigger

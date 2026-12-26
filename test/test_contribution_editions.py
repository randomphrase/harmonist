"""Scoped digital-edition discovery, bounded requests and honest uncertainty."""

from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from harmonist import activity_store, mb_cache, mb_client, mb_lookup
from harmonist.config import Config, PathsConfig
from harmonist.web.main import create_app
from test.artwork_helpers import StubArchive
from test.helpers import finish_writes
from test.test_contributions import MBID, URL, make_files, release
from test.test_gardener import _release
from test.test_web import _confirmation_fields


@pytest.fixture
def library(tmp_path, loop_jobs, bridge_mb_stubs):
    cfg = Config(paths=PathsConfig(music_dir=tmp_path / "music", config_dir=tmp_path / "config"))
    cfg.paths.config_dir.mkdir()
    activity_store.init(tmp_path / "activity.db")
    make_files(cfg.paths.music_dir, "Download")
    make_files(cfg.paths.music_dir, "Reissue", mbid="other-edition")
    client = TestClient(create_app(cfg), headers={"HX-Request": "true"})
    loop_jobs(client.app.state.scan_runner.jobs, client=client)
    bridge_mb_stubs(client.app.state.scan_runner.jobs)
    archive = StubArchive(client.app.state.scan_runner.jobs)
    client.app.state.cover_archive = archive
    activity_store.store_release(MBID, mb_cache._key(mb_lookup.RELEASE_INCLUDES), release(("CD",)))
    yield client, cfg.paths.music_dir
    client.app.state.scan_runner.jobs.sync(archive.close, completing=True)


def test_contributions_resolve_media_before_store_link(library):
    from bs4 import BeautifulSoup

    client, _ = library
    for fmt in ("CD", "Digital Media"):
        activity_store.store_release(
            MBID, mb_cache._key(mb_lookup.RELEASE_INCLUDES), release((fmt,))
        )
        page = BeautifulSoup(client.get(f"/album/{MBID}").text, "html.parser")
        panel = page.select_one(f"#album-contributions-{MBID}")
        assert panel.select("p > strong") == []
        assert panel.select_one(f'a[href="https://musicbrainz.org/release/{MBID}/edit"]') is None
        assert panel.select_one(f"#contribution-editions-{MBID}") is not None


@pytest.mark.parametrize(
    "kind",
    [
        "linked",
        "physical-linked",
        "unknown-linked",
        "ambiguous",
        "current-linked",
        "absent",
        "different-host",
        "unknown",
        "truncated",
        "failure",
        "private",
    ],
)
def test_missing_store_link_requires_complete_sibling_check(library, monkeypatch, kind):
    from dataclasses import replace

    from bs4 import BeautifulSoup

    from harmonist import sidecar

    client, root = library
    current = release(mbid=MBID)
    current["medium-list"][0]["track-count"] = 1
    activity_store.store_release(MBID, mb_cache._key(mb_lookup.RELEASE_INCLUDES), current)
    sibling = release(
        ("CD",)
        if kind == "physical-linked"
        else ("",)
        if kind in {"unknown", "unknown-linked"}
        else ("Digital Media",),
        urls=(URL,)
        if kind in {"linked", "physical-linked", "unknown-linked", "ambiguous"}
        else ("https://other.bandcamp.com/album/record",)
        if kind == "different-host"
        else (),
        mbid="sibling",
    )
    sibling["medium-list"][0]["track-count"] = 1
    releases = [current, sibling]
    if kind == "ambiguous":
        releases.append(release(urls=(URL,), mbid="second-linked"))
    if kind == "current-linked":
        # The fresh browse can discover an edit newer than the cached observation.
        current["url-relation-list"] = [{"target": URL}]
    if kind == "private":
        sc = sidecar.read(root / "Download")
        assert sc is not None and sc.bandcamp is not None
        sidecar.write(
            root / "Download", replace(sc, bandcamp=replace(sc.bandcamp, is_private=True))
        )
    browse = Mock(
        return_value={
            "release-list": releases,
            "release-count": 101 if kind == "truncated" else len(releases),
        }
    )
    if kind == "failure":
        browse.side_effect = mb_client.NetworkError("offline")
    monkeypatch.setattr(mb_client, "browse_releases", browse)
    fetch = Mock(side_effect=AssertionError("stored release supplies the group"))
    monkeypatch.setattr(mb_lookup, "fetch_release", fetch)
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    page = BeautifulSoup(client.get(f"/library/{MBID}/contributions/editions").text, "html.parser")
    editor = page.select_one(f'a[href="https://musicbrainz.org/release/{MBID}/edit"]')
    # A URL already on another release is not a contribution, even behind a warning.
    assert bool(editor) is (kind in {"absent", "different-host"})
    if editor:
        url_input = page.select_one('input[aria-label="Store URL to copy"]')
        assert url_input is not None and url_input["value"] == URL
        section = editor.find_parent("section")
        assert section is not None
        assert ("hidden" in section["class"]) is (kind in {"linked", "ambiguous"})
    if kind in {"linked", "physical-linked", "unknown-linked", "ambiguous", "current-linked"}:
        if kind in {"linked", "ambiguous"}:
            assert "Your store URL is linked from another release, not the matched one" in page.text
            rows = page.select('[role="listitem"]')
            assert "Current match" in rows[0].text
            assert "Store URL matches" in rows[1].text
        elif kind == "current-linked":
            assert "MusicBrainz now links your store URL to this release" in page.text
        elif kind == "unknown-linked":
            # An incomplete check makes no finding, not even this one.
            assert "The check is incomplete" in page.text
            assert "Your store URL is linked from" not in page.text
        else:
            assert page.select_one(f"#contribution-heading-{MBID}") is None
        assert not [a for a in page.select("a") if "Add Release" in a.text]
        if kind not in {"linked", "ambiguous"}:
            assert "Store URL missing from this release" not in page.text
        if kind in {"linked", "ambiguous"}:
            assert page.select_one('a[href="https://musicbrainz.org/release/sibling"]')
    suggestion = page.select_one('[role="listitem"][aria-label="Suggested digital release"]')
    assert bool(suggestion) is (kind == "linked")
    targets = [
        parse_qs(urlsplit(str(button["hx-get"])).query)["replacement"][0]
        for button in page.select('[role="listitem"] button[hx-get]')
    ]
    assert f"{MBID}:{MBID}" not in targets
    if kind == "linked":
        assert f"{MBID}:sibling" in targets
    assert browse.call_count == 1
    assert fetch.call_count == 0
    assert before == {p: p.read_bytes() for p in before}


@pytest.mark.parametrize(
    "kind", ["unique", "ambiguous", "count", "unlinked", "unknown", "truncated"]
)
def test_suggestion_requires_one_exact_url_and_matching_count(library, monkeypatch, kind):
    from bs4 import BeautifulSoup

    client, _ = library
    first = release(urls=() if kind == "unlinked" else (URL,), mbid="first")
    first["medium-list"][0]["track-count"] = 2 if kind == "count" else 1
    second = release(urls=(URL,) if kind == "ambiguous" else (), mbid="second")
    second["medium-list"][0]["track-count"] = 1
    releases = [second, first]
    if kind == "unknown":
        releases.append(release(("",), mbid="unknown"))
    browse = Mock(
        return_value={
            "release-list": releases,
            "release-count": 101 if kind == "truncated" else len(releases),
        }
    )
    monkeypatch.setattr(mb_client, "browse_releases", browse)
    page = BeautifulSoup(client.get(f"/library/{MBID}/contributions/editions").text, "html.parser")
    suggestion = page.select_one('[role="listitem"][aria-label="Suggested digital release"]')
    assert bool(suggestion) is (kind == "unique")
    if suggestion:
        assert "Store URL matches" in suggestion.text
        assert "bg-warning-soft/40" in suggestion["class"]
    if kind in {"unknown", "truncated"}:
        # No finding, so no choices to review, until the group is compared.
        assert "The check is incomplete" in page.text
        assert page.select('[role="listitem"]') == []
    else:
        # The matched release leads the list, without a Use of its own.
        assert len(page.select('[role="listitem"]')) == 3
        assert "Current match" in page.select('[role="listitem"]')[0].text
        assert len(page.select('[role="listitem"] button[hx-get]')) == 2
        assert "Digital Media" in page.text
    assert browse.call_count == 1


@pytest.mark.parametrize("outcome", ["apply", "cancel", "failure", "changed"])
def test_replacement_review_keeps_original_until_confirmed(library, monkeypatch, outcome):
    from dataclasses import replace

    from harmonist import sidecar

    client, root = library
    if outcome != "changed":
        make_files(root, "Another copy", mbid=MBID)
    aid = next(a.id for a in client.app.state.scan_runner.scan_now() if a.path == root / "Download")
    replacement = _release(mbid="digital")
    fetch = Mock(return_value=replacement)
    monkeypatch.setattr(mb_lookup, "fetch_release", fetch)
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    query = f"replacement={MBID}:digital"
    editor = client.get(f"/assignments/{aid}?{query}&cancel=true&on_album_page=true")
    assert editor.status_code == 200
    fields = _confirmation_fields(editor.text)
    assert fields["candidate_mbid"] == "digital"
    assert "Confirm suggestion" in editor.text
    assert before == {p: p.read_bytes() for p in before}
    assert fetch.call_count == 1
    fetch.side_effect = AssertionError("continuing a reviewed replacement must not fetch")
    if outcome == "cancel":
        return  # closing this read-only editor discards its page-local choice
    if outcome == "changed":
        sc = sidecar.read(root / "Download")
        assert sc is not None
        sidecar.write(root / "Download", replace(sc, mb_release_id="other"))
    if outcome == "failure":
        monkeypatch.setattr(
            "harmonist.retag.tag_with_release", Mock(side_effect=OSError("disk full"))
        )
    response = client.post(f"/confirm/{aid}/accept?{query}", data=fields)
    finish_writes(client.app)
    if outcome == "apply":
        assert "confirmation-applied" in response.headers.get("HX-Trigger", "")
        assert sidecar.read(root / "Download").mb_release_id == "digital"
        assert 'id="contribution-editions-digital"' in client.get("/album/digital").text
        after = {p: p.read_bytes() for p in before}
        repeated = client.post(f"/confirm/{aid}/accept?{query}", data=fields)
        finish_writes(client.app)
        assert "confirmation-applied" not in repeated.headers.get("HX-Trigger", "")
        assert after == {p: p.read_bytes() for p in after}
    elif outcome == "failure":
        # The review had closed by the time the write failed (#1053), so the
        # failure is reported where the album's history is.
        assert "confirmation-applied" in response.headers.get("HX-Trigger", "")
        assert any(e.message == "Tagging failed — disk full" for e in activity_store.recent())
        assert before == {p: p.read_bytes() for p in before}
    else:
        assert response.status_code == 200 and "album&#39;s release changed" in response.text
        assert sidecar.read(root / "Download").mb_release_id == "other"
    assert all(p.read_bytes() == data for p, data in before.items() if "Download" not in p.parts)
    assert fetch.call_count == 1


@pytest.mark.parametrize("kind", ["network", "group", "physical", "merged", "missing-cache"])
def test_unavailable_replacement_is_visible_without_mutation(library, monkeypatch, kind):
    client, root = library
    replacement = _release(mbid="digital")
    if kind == "group":
        replacement["release-group"]["id"] = "different-group"
    elif kind == "physical":
        replacement["medium-list"][0]["format"] = "CD"
    elif kind == "merged":
        replacement["id"] = "merged-digital"
    fetch = Mock(return_value=replacement)
    if kind == "network":
        fetch.side_effect = mb_lookup.MBError("offline")
    monkeypatch.setattr(mb_lookup, "fetch_release", fetch)
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    query = f"replacement={MBID}:digital"
    if kind == "missing-cache":
        # Continuation cannot repopulate a vanished review snapshot.
        response = client.post(
            f"/confirm/{MBID}/accept?{query}",
            data={
                "disk_order": "0",
                "mb_order": "0",
                "disk_fingerprint": "old",
                "release_fingerprint": "old",
            },
        )
        assert fetch.call_count == 0
    else:
        response = client.get(f"/assignments/{MBID}?{query}")
        assert fetch.call_count == 1
    if kind == "missing-cache":
        assert 'role="alert"' in response.text
        assert response.headers["HX-Reswap"] == "innerHTML settle:0ms"
    else:
        assert "Review unavailable" in response.text
        assert "Cancel" in response.text
        assert "HX-Retarget" not in response.headers
    assert "confirmation-applied" not in response.headers.get("HX-Trigger", "")
    assert before == {p: p.read_bytes() for p in before}


def test_replacement_refresh_spends_one_request_even_when_uncached(library, monkeypatch):
    client, _ = library
    fetch = Mock(return_value=_release(mbid="digital"))
    monkeypatch.setattr(mb_lookup, "fetch_release", fetch)
    for count in (1, 2):
        response = client.get(f"/assignments/{MBID}?replacement={MBID}:digital&reread=true")
        assert response.status_code == 200
        assert _confirmation_fields(response.text)["candidate_mbid"] == "digital"
        assert fetch.call_count == count


def test_replacement_artwork_serves_reviewed_release_without_fetching(library, monkeypatch):
    from datetime import UTC, datetime

    from bs4 import BeautifulSoup

    from harmonist import cover_art, images
    from harmonist.retag import release_fingerprint
    from test.test_web import _png

    client, _ = library
    selected = _release(mbid="digital")
    activity_store.store_release("digital", mb_cache._key(mb_lookup.RELEASE_INCLUDES), selected)
    image = _png(77)
    cover_art.cache_image("digital", image, "image/png")
    # The cached bytes belong to a release-specific observation.
    activity_store.store_cover_art(
        "digital",
        activity_store.CachedCoverArt(
            fetched_at=datetime.now(UTC),
            image_url="https://caa.example/front.png",
            source="release",
        ),
    )
    fetch = Mock(side_effect=AssertionError("image requests must use the review cache"))
    monkeypatch.setattr(mb_lookup, "fetch_release", fetch)
    monkeypatch.setattr(cover_art, "fetch_image", fetch)
    query = f"replacement={MBID}:digital"
    response = client.get(
        f"/assignments/{MBID}/artwork?{query}"
        f"&release_fingerprint={release_fingerprint(selected, 'digital')}"
    )
    page = BeautifulSoup(response.text, "html.parser")
    preview = page.find("img", alt="Artwork for selected release")
    assert preview is not None
    served = client.get(preview["src"])
    assert served.status_code == 200 and served.content == image
    assert fetch.call_count == 0
    assert client.get(f"/artwork/image/{MBID}/{images.digest(image)}").status_code == 404
    assert client.get(preview["src"].replace("digital", "unknown")).status_code == 404
    assert fetch.call_count == 0


@pytest.mark.parametrize("cached_group", [False, True])
@pytest.mark.parametrize("outcome", ["absent", "failure", "release", "changed"])
def test_sibling_artwork_is_release_specific_through_confirmation(
    library, monkeypatch, cached_group, outcome
):
    from datetime import UTC, datetime

    from bs4 import BeautifulSoup

    from harmonist import cover_art, formats, images, sidecar
    from test.test_web import _png

    client, root = library
    folder = root / "Download"
    track = next(folder.glob("*.m4a"))
    local, group, selected_image = _png(11), _png(22), _png(33)
    (folder / "cover.png").write_bytes(local)
    formats.write_cover(track, local)
    selected = _release(mbid="digital")
    monkeypatch.setattr(mb_lookup, "fetch_release", Mock(return_value=selected))
    query = f"replacement={MBID}:digital"
    editor = client.get(f"/assignments/{MBID}?{query}&cancel=true&on_album_page=true")
    fields = _confirmation_fields(editor.text)
    forbidden = Mock(side_effect=AssertionError("confirmation must not fetch"))
    monkeypatch.setattr(mb_lookup, "fetch_release", forbidden)

    def seed_group():
        cover_art.cache_image("digital", group, "image/png")
        activity_store.store_cover_art(
            "digital",
            activity_store.CachedCoverArt(
                fetched_at=datetime.now(UTC),
                image_url="https://caa.example/group.png",
                source="release-group",
                etag='"group"',
            ),
        )

    if cached_group:
        seed_group()
    calls = []

    def check(mbid, *, release_group_mbid=None, known=None, **kw):
        calls.append((mbid, release_group_mbid, known))
        if outcome == "failure":
            raise cover_art.CoverArtError("CAA unavailable")
        if release_group_mbid:
            seed_group()
            return activity_store.cached_cover_art("digital")
        if outcome in {"release", "changed"}:
            cover_art.cache_image(mbid, selected_image, "image/png")
            return activity_store.CachedCoverArt(
                fetched_at=datetime.now(UTC),
                image_url="https://caa.example/release.png",
                source="release",
            )
        # Leave old bytes present to test readers independently of cache eviction.
        return activity_store.CachedCoverArt(fetched_at=datetime.now(UTC))

    monkeypatch.setattr(cover_art, "check_front", check)
    monkeypatch.setattr(
        cover_art,
        "fetch_image",
        lambda mbid, url: cover_art.cache_image(mbid, selected_image, "image/png"),
    )
    artwork_url = (
        f"/assignments/{MBID}/artwork?{query}&release_fingerprint={fields['release_fingerprint']}"
    )
    for suffix in ("", "&reread=true"):
        response = client.get(artwork_url + suffix)
        assert response.status_code == 200
        page = BeautifulSoup(response.text, "html.parser")
        checkbox = page.select_one('[name="include_artwork"]')
        assert bool(checkbox) is (outcome in {"release", "changed"})
        assert (
            client.get(f"/artwork/image/{MBID}/{images.digest(group)}?{query}").status_code == 404
        )
        if outcome in {"release", "changed"}:
            preview = page.find("img", alt="Artwork for selected release")
            assert preview is not None
            assert client.get(preview["src"]).content == selected_image
            plan = page.select_one('[name="art_plan"]')
            assert plan is not None
            fields.update(include_artwork="true", art_plan=plan["value"])
        elif outcome == "failure":
            assert "Artwork could not be loaded" in page.text
            assert "No front cover" not in page.text
        else:
            assert "No front cover" in page.text
            assert "Existing images will be kept" in page.text
    assert len(calls) == 2
    assert all(mbid == "digital" and rg is None for mbid, rg, _ in calls)
    assert calls[0][2] is None
    if outcome == "changed":
        seed_group()  # Another ordinary artwork check replaced the reviewed cache.
    monkeypatch.setattr(cover_art, "check_front", forbidden)
    monkeypatch.setattr(cover_art, "fetch_image", forbidden)
    response = client.post(f"/confirm/{MBID}/accept?{query}", data=fields)
    finish_writes(client.app)
    if outcome == "changed":
        assert "Artwork changed since the review" in response.text
        assert sidecar.read(folder).mb_release_id == MBID
    else:
        assert "confirmation-applied" in response.headers.get("HX-Trigger", "")
        assert sidecar.read(folder).mb_release_id == "digital"
        assert formats.read_album_id(track) == "digital"
    expected = selected_image if outcome == "release" else local
    assert (folder / "cover.png").read_bytes() == expected
    embedded = formats.read_cover(track)
    assert embedded is not None and embedded[0] == expected
    assert forbidden.call_count == 0


def test_discovery_is_scoped_read_only_fresh_and_keeps_multiple_editions(library, monkeypatch):
    client, root = library
    linked = release(urls=(URL,), mbid="digital")
    unlinked = release(mbid="digital-reissue")
    browse = Mock(
        return_value={
            "release-list": [release(("CD", "Digital Media")), linked, unlinked],
            "release-count": 3,
        }
    )
    monkeypatch.setattr(mb_client, "browse_releases", browse)
    fetch = Mock(side_effect=AssertionError("the stored release already supplies its group"))
    monkeypatch.setattr(mb_lookup, "fetch_release", fetch)
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    for _ in range(2):
        r = client.get(f"/library/{MBID}/contributions/editions")
        assert r.status_code == 200
        assert 'release/digital"' in r.text and 'release/digital-reissue"' in r.text
        assert "Store URL matches" in r.text
        # Listed as the current match, never offered as its own replacement.
        assert "Current match" in r.text
        assert f"{MBID}%3A{MBID}" not in r.text
        assert "Add Release" not in r.text
    assert browse.call_count == 2
    assert browse.call_args.kwargs["release_group"] == "rg-aaa"
    assert browse.call_args.kwargs["limit"] == 100
    assert {"url-rels", "media"} <= set(browse.call_args.kwargs["includes"])
    assert fetch.call_count == 0
    assert before == {p: p.read_bytes() for p in before}


@pytest.mark.parametrize(
    "kind", ["absent", "unknown", "truncated", "failure", "private", "private-digital"]
)
def test_only_complete_public_absence_offers_harmony(library, monkeypatch, kind):
    client, root = library
    if kind.startswith("private"):
        from dataclasses import replace

        from harmonist import sidecar

        folder = root / "Download"
        sc = sidecar.read(folder)
        assert sc is not None and sc.bandcamp is not None
        sidecar.write(folder, replace(sc, bandcamp=replace(sc.bandcamp, is_private=True)))
    responses = {
        "release-list": [
            release(
                ("",)
                if kind == "unknown"
                else ("Digital Media",)
                if kind == "private-digital"
                else ("CD",)
            )
        ],
        "release-count": 101 if kind == "truncated" else 1,
    }
    browse = Mock(return_value=responses)
    if kind == "failure":
        browse.side_effect = mb_client.NetworkError("offline")
    monkeypatch.setattr(mb_client, "browse_releases", browse)
    r = client.get(f"/library/{MBID}/contributions/editions")
    assert r.status_code == 200
    assert ("Add Release" in r.text) is (kind == "absent")
    if kind in {"unknown", "truncated"}:
        assert "The check is incomplete" in r.text
    elif kind == "failure":
        assert "Could not check digital releases" in r.text
    elif kind.startswith("private"):
        assert URL not in r.text and "harmony.pulsewidth" not in r.text
    assert browse.call_count == 1


def test_no_cached_group_costs_one_release_fetch_and_one_browse(library, monkeypatch):
    client, _root = library
    fetch = Mock(return_value=release(("CD",), mbid="other-edition"))
    browse = Mock(return_value={"release-list": [], "release-count": 0})
    monkeypatch.setattr(mb_lookup, "fetch_release", fetch)
    monkeypatch.setattr(mb_client, "browse_releases", browse)
    response = client.get("/library/other-edition/contributions/editions")
    assert response.status_code == 200 and "Add Release" in response.text
    assert fetch.call_count == browse.call_count == 1


@pytest.mark.parametrize("missing_group", [True, False])
def test_unknown_or_changed_group_does_not_start_an_unscoped_search(
    library, monkeypatch, missing_group
):
    client, _root = library
    payload = release(mbid="other-edition" if missing_group else "merged-id")
    if missing_group:
        payload.pop("release-group")
    monkeypatch.setattr(mb_lookup, "fetch_release", Mock(return_value=payload))
    browse = Mock(side_effect=AssertionError("no group to search"))
    monkeypatch.setattr(mb_client, "browse_releases", browse)
    response = client.get("/library/other-edition/contributions/editions")
    assert response.status_code == 200
    assert (
        "not supplied a release group" if missing_group else "merged this release"
    ) in response.text
    assert browse.call_count == 0

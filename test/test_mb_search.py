"""Tests for mb_search.search_releases."""

from __future__ import annotations

import pytest

from harmonist import mb_client
from harmonist.mb_search import MBSearchError, release_query, search_releases


def test_returns_results_with_expected_fields(monkeypatch):
    response = {
        "release-list": [
            {
                "id": "rel-aaa",
                "title": "Abbey Road",
                "artist-credit-phrase": "The Beatles",
                "date": "1969-09-26",
                "country": "GB",
                "status": "Official",
                "medium-track-count": 17,
                "label-info-list": [
                    {"label": {"name": "Apple Records"}, "catalog-number": "PCS 7088"},
                ],
            },
        ]
    }
    monkeypatch.setattr(mb_client, "search_releases", lambda **kw: response)
    results, _ = search_releases("The Beatles", "Abbey Road")
    assert len(results) == 1
    r = results[0]
    assert r["id"] == "rel-aaa"
    assert r["title"] == "Abbey Road"
    assert r["artist"] == "The Beatles"
    assert r["date"] == "1969-09-26"
    assert r["country"] == "GB"
    assert r["track_count"] == 17
    assert r["label"] == "Apple Records"
    assert r["catalog_number"] == "PCS 7088"


def test_returns_empty_when_both_inputs_empty():
    assert search_releases("", "") == ([], 0)
    assert search_releases("   ", "  ") == ([], 0)


def test_query_uses_lucene_field_syntax(monkeypatch):
    seen = {}

    def fake_search(**kw):
        seen.update(kw)
        return {"release-list": []}

    monkeypatch.setattr(mb_client, "search_releases", fake_search)
    search_releases("The Beatles", "Abbey Road")
    assert 'artist:"The Beatles"' in seen["query"]
    assert 'release:"Abbey Road"' in seen["query"]
    assert " AND " in seen["query"]


def test_query_escapes_quotes_and_backslashes(monkeypatch):
    seen = {}

    def fake_search(**kw):
        seen.update(kw)
        return {"release-list": []}

    monkeypatch.setattr(mb_client, "search_releases", fake_search)
    search_releases('art"ist', "ti\\tle")
    # Embedded quote → escaped
    assert r'artist:"art\"ist"' in seen["query"]
    # Embedded backslash → escaped
    assert r'release:"ti\\tle"' in seen["query"]


def test_artist_only_search(monkeypatch):
    seen = {}

    def fake_search(**kw):
        seen.update(kw)
        return {"release-list": []}

    monkeypatch.setattr(mb_client, "search_releases", fake_search)
    search_releases("Solo Artist", "")
    assert seen["query"] == 'artist:"Solo Artist"'


def test_title_only_search(monkeypatch):
    seen = {}

    def fake_search(**kw):
        seen.update(kw)
        return {"release-list": []}

    monkeypatch.setattr(mb_client, "search_releases", fake_search)
    search_releases("", "Just A Title")
    assert seen["query"] == 'release:"Just A Title"'


def test_falls_back_to_artist_credit_when_phrase_absent(monkeypatch):
    response = {
        "release-list": [
            {
                "id": "rel-aaa",
                "title": "X",
                "artist-credit": [
                    {"name": "A"},
                    # musicbrainzngs emits join phrases as bare strings.
                    " feat. ",
                    {"name": "B"},
                ],
            }
        ]
    }
    monkeypatch.setattr(mb_client, "search_releases", lambda **kw: response)
    results, _ = search_releases("A", "X")
    assert results[0]["artist"] == "A feat. B"


def test_handles_missing_optional_fields(monkeypatch):
    response = {"release-list": [{"id": "r1", "title": "T"}]}
    monkeypatch.setattr(mb_client, "search_releases", lambda **kw: response)
    r = search_releases("a", "t")[0][0]
    assert r["date"] is None
    assert r["country"] is None
    assert r["track_count"] is None
    assert r["label"] is None
    assert r["catalog_number"] is None


def test_passes_limit(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        mb_client,
        "search_releases",
        lambda **kw: (seen.update(kw), {"release-list": []})[1],
    )
    search_releases("a", "t", limit=5)
    assert seen["limit"] == 5


def test_returns_musicbrainz_total_beside_the_page(monkeypatch):
    """The total is MB's, so a caller can tell a truncated answer (#878)."""
    response = {"release-list": [{"id": "r1", "title": "T"}], "release-count": 42}
    monkeypatch.setattr(mb_client, "search_releases", lambda **kw: response)
    results, total = search_releases("a", "t", limit=1)
    assert [r["id"] for r in results] == ["r1"]
    assert total == 42


def test_release_query_is_the_query_sent(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        mb_client,
        "search_releases",
        lambda **kw: (seen.update(kw), {"release-list": [], "release-count": 0})[1],
    )
    search_releases('art"ist', "title")
    assert seen["query"] == release_query('art"ist', "title")


def test_raises_on_network_error(monkeypatch):
    def explode(**kw):
        raise mb_client.NetworkError("boom")

    monkeypatch.setattr(mb_client, "search_releases", explode)
    with pytest.raises(MBSearchError):
        search_releases("a", "t")


def test_returns_empty_when_no_release_list(monkeypatch):
    monkeypatch.setattr(mb_client, "search_releases", lambda **kw: {})
    assert search_releases("a", "t") == ([], 0)

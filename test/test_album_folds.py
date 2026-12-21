"""What an album page section says while folded, and what opens it (#1277)."""

from datetime import UTC, datetime

import pytest
from bs4 import BeautifulSoup

from harmonist import mb_lookup
from test.test_web import (  # noqa: F401
    _id_for,
    _make_tagged_album,
    _release_with_metadata,
    cfg,
    client,
)


@pytest.mark.parametrize(
    ("outcome", "album", "tracks"),
    [
        ("differs", "album tags differ", "not in your files"),
        # Neither is a match, so Album may not fold away as if it were. The
        # tracks of a deleted release are only what the files hold.
        (mb_lookup.ReleaseGoneError("deleted"), "Nothing to compare with", "1 track"),
        (
            mb_lookup.MBError("offline"),
            "Couldn't fetch from MusicBrainz",
            "Couldn't fetch from MusicBrainz",
        ),
    ],
    ids=["differs", "deleted", "offline"],
)
def test_every_comparison_outcome_reports_its_finding(
    client,  # noqa: F811
    cfg,  # noqa: F811
    monkeypatch,
    outcome,
    album,
    tracks,
):
    def fetch(mbid):
        if isinstance(outcome, Exception):
            raise outcome
        return _release_with_metadata(mbid)

    folder = _make_tagged_album(cfg, "Folds", mbid="rel-folds", tagged_at=datetime.now(UTC))
    monkeypatch.setattr(mb_lookup, "fetch_release", fetch)
    album_id = _id_for(cfg, folder)
    page = BeautifulSoup(client.get(f"/album/{album_id}").text, "html.parser")
    response = client.get(f"/library/{album_id}/compare")
    fragment = BeautifulSoup(response.text, "html.parser")
    # Every one of the page's digests that waits on this response is in it.
    waiting = {str(d["id"]) for d in page.select("summary [id$=-digest]")} - {"acoustid-digest"}
    assert waiting == {"album-digest", "tracks-digest", "artwork-digest", "lyrics-digest"}
    for digest in waiting:
        # htmx takes these from a response's top level only.
        assert fragment.select_one(f"#{digest}[hx-swap-oob]").parent is fragment
    assert album in fragment.select_one("#album-digest[data-finding]").text
    told = fragment.select_one("#tracks-digest")
    assert tracks in told.text
    assert told.has_attr("data-finding") == (tracks != "1 track")

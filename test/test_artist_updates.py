"""What MusicBrainz's stored answer says that an identified artist NFO doesn't,
and how far that reaches (#1034, #1054)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import Mock

import pytest

from harmonist import activity_store, artist_nfo, artist_updates, mb_cache, mb_lookup, nfo_writer
from harmonist.activity_store import CachedArtist
from harmonist.artist_updates import ID, judge
from harmonist.formats.owned import Significance

CAROL = "77777777-7777-4777-8777-777777777777"
DAVE = "88888888-8888-4888-8888-888888888888"
CAROL_MB: dict[str, Any] = {
    "id": CAROL,
    "name": "Carol",
    "sort-name": "Carol, The",
    "type": "Group",
    "disambiguation": "",
    "life-span": {"begin": "1999"},
}
# What writing CAROL_MB into an empty file leaves there: the file agrees.
AGREES = (
    f"<artist><name>Carol</name><musicbrainzartistid>{CAROL}</musicbrainzartistid>"
    "<sortname>Carol, The</sortname><type>Group</type><formed>1999</formed></artist>"
)


def stored(payload: dict[str, Any]) -> CachedArtist:
    return CachedArtist(payload=payload, fetched_at=datetime.now(UTC), biography=None)


def held(text: str) -> dict[str, str | None]:
    return nfo_writer.values(text.encode(), dict.fromkeys(nfo_writer.ELEMENTS))


def update_of(text: str, payload: dict[str, Any], *, mbid: str = CAROL):
    return judge(mbid, held(text), stored(payload))


def test_a_file_that_says_what_musicbrainz_says_has_no_update():
    assert update_of(AGREES, CAROL_MB) is None


def test_nothing_is_judged_without_an_id_an_answer_or_a_writable_file():
    assert judge(None, held(AGREES), stored({**CAROL_MB, "name": "Caroline"})) is None
    assert judge(CAROL, held(AGREES), None) is None
    assert judge(CAROL, None, stored({**CAROL_MB, "name": "Caroline"})) is None


@pytest.mark.parametrize(
    ("change", "field", "level"),
    [
        ({"name": "Caroline"}, "name", Significance.IDENTITY),
        ({"name": "CAROL"}, "name", Significance.COSMETIC),
        ({"sort-name": "Carol, A"}, "sortname", Significance.ENRICHMENT),
        ({"sort-name": "carol,  the"}, "sortname", Significance.COSMETIC),
        ({"disambiguation": "UK band"}, "disambiguation", Significance.ENRICHMENT),
        ({"gender": "Female"}, "gender", Significance.ENRICHMENT),
        ({"life-span": {"begin": "1999-03-02"}}, "formed", Significance.ENRICHMENT),
    ],
)
def test_each_change_is_ranked_on_the_albums_scale(change, field, level):
    update = update_of(AGREES, {**CAROL_MB, **change})
    assert update is not None
    assert [(c.field, c.level) for c in update.changes] == [(field, level)]
    assert update.significance is level


def test_a_changed_type_is_identity_and_brings_its_own_dates():
    """A group becoming a person: the type is what the artist is, and the
    dates MusicBrainz now gives go to the pair a person uses."""
    update = update_of(AGREES, {**CAROL_MB, "type": "Person", "life-span": {"begin": "1970"}})
    assert update is not None
    assert [(c.field, c.before, c.after, c.level) for c in update.changes] == [
        ("type", "Group", "Person", Significance.IDENTITY),
        ("born", None, "1970", Significance.ENRICHMENT),
    ]
    assert update.significance is Significance.IDENTITY


def test_a_value_musicbrainz_no_longer_has_is_removed():
    text = AGREES.replace("</artist>", "<gender>Female</gender></artist>")
    update = update_of(text, CAROL_MB)
    assert update is not None
    assert [(c.field, c.before, c.after) for c in update.changes] == [("gender", "Female", None)]


def test_the_update_takes_its_furthest_reaching_change():
    update = update_of(AGREES, {**CAROL_MB, "name": "Caroline", "disambiguation": "UK band"})
    assert update is not None and update.significance is Significance.IDENTITY
    assert update.compared == len(nfo_writer.mapped(CAROL_MB))


def test_a_merge_moves_the_id_without_raising_the_level():
    """The answer stored under the file's ID names another artist only when
    MusicBrainz merged it, and a merge is always applied (#268)."""
    merged = {**CAROL_MB, "id": DAVE, "disambiguation": "UK band"}
    update = update_of(AGREES, merged)
    assert update is not None and update.merged_to == DAVE
    levels = {c.field: c.level for c in update.changes}
    assert levels == {ID: None, "disambiguation": Significance.ENRICHMENT}
    assert update.significance is Significance.ENRICHMENT
    assert update.wanted[ID] == DAVE


def test_a_merge_alone_has_no_level():
    update = update_of(AGREES, {**CAROL_MB, "id": DAVE})
    assert update is not None and update.merged_to == DAVE
    assert update.significance is None


def test_an_id_spelled_in_capitals_is_no_merge():
    lettered = "abcdef01-2345-4678-89ab-cdef01234567"
    text = AGREES.replace(CAROL, lettered.upper())
    update = update_of(text, {**CAROL_MB, "id": lettered}, mbid=lettered)
    assert update is not None and update.merged_to is None
    assert [(c.field, c.level) for c in update.changes] == [(ID, Significance.COSMETIC)]


def test_every_element_a_write_decides_has_a_level():
    """A mapped element added to the writer can't slip through unranked."""
    decided = set(nfo_writer.ELEMENTS) - set(nfo_writer.FILLED) - {ID}
    assert decided == set(artist_updates.LEVELS)


def test_the_update_is_the_write_s_own_plan():
    """The page shows what Apply would write, through the writer's comparison."""
    text = AGREES.replace("<type>Group</type>", "<type>Person</type><gender>X</gender>")
    payload = {**CAROL_MB, "name": "Caroline"}
    update = update_of(text, payload)
    assert update is not None
    planned = nfo_writer.plan(text.encode(), nfo_writer.mapped(payload))
    assert {c.field: (c.before, c.after) for c in update.changes} == planned
    assert nfo_writer.plan(text.encode(), update.wanted) == planned


def test_the_token_names_what_was_shown():
    renamed = update_of(AGREES, {**CAROL_MB, "name": "Caroline"})
    again = update_of(AGREES, {**CAROL_MB, "name": "Caroline"})
    other = update_of(AGREES, {**CAROL_MB, "name": "Carolyn"})
    edited = update_of(
        AGREES.replace("Carol</name>", "Caro</name>"), {**CAROL_MB, "name": "Caroline"}
    )
    assert renamed is not None and again is not None and other is not None and edited is not None
    assert renamed.token == again.token
    assert len({renamed.token, other.token, edited.token}) == 3


def write_nfo(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return artist_nfo.read(path)


def test_a_read_profile_carries_what_a_write_would_find(tmp_path):
    profile = write_nfo(tmp_path / "Carol" / "artist.nfo", AGREES)
    assert dict(profile.held or ()) == held(AGREES)
    assert artist_updates.for_profile(profile, stored({**CAROL_MB, "name": "Caroline"}))


def test_a_file_the_writer_can_t_write_has_no_update(tmp_path):
    repeated = AGREES.replace("</artist>", "<name>Carol again</name></artist>")
    profile = write_nfo(tmp_path / "Carol" / "artist.nfo", repeated)
    assert profile.held is None
    assert artist_updates.for_profile(profile, stored({**CAROL_MB, "name": "Caroline"})) is None


def test_an_artist_s_level_is_the_furthest_among_its_files(tmp_path):
    one = write_nfo(tmp_path / "One" / "artist.nfo", AGREES)
    two = write_nfo(tmp_path / "Two" / "artist.nfo", AGREES.replace("Carol</name>", "CAROL</name>"))
    renamed = {CAROL: stored({**CAROL_MB, "sort-name": "Carol, A"})}
    assert artist_updates.by_artist([one, two], renamed) == {CAROL: Significance.ENRICHMENT}
    merged = {CAROL: stored({**CAROL_MB, "id": DAVE})}
    assert artist_updates.by_artist([one], merged) == {CAROL: None}
    assert artist_updates.by_artist([one], {CAROL: stored(CAROL_MB)}) == {}


def test_a_merged_answer_is_kept_under_both_ids(tmp_path, monkeypatch):
    """So the page of a file still naming the old ID finds it (#1054)."""
    activity_store.init(tmp_path / "activity.db")
    merged = {**CAROL_MB, "id": DAVE}
    monkeypatch.setattr(mb_lookup, "fetch_artist", Mock(return_value=merged))
    assert mb_cache.fetch_artist(CAROL) == merged
    for mbid in (CAROL, DAVE):
        kept = activity_store.cached_artist(mbid)
        assert kept is not None and kept.payload == merged
    assert set(activity_store.cached_artists([CAROL, DAVE, "never-read"])) == {CAROL, DAVE}

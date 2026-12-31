"""What MusicBrainz's stored answer says that an identified artist NFO doesn't,
and how far that reaches (#1034, #1054)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from html import escape
from typing import Any
from unittest.mock import Mock

import pytest

from harmonist import (
    activity_store,
    artist_nfo,
    artist_updates,
    mb_cache,
    mb_lookup,
    mb_payload,
    nfo_history,
    nfo_writer,
    wikimedia,
)
from harmonist.activity_store import CachedArtist
from harmonist.artist_updates import ID, judge
from harmonist.formats.owned import Significance
from harmonist.nfo_history import Credit, CreditedBiography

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


def stored(payload: dict[str, Any], biography: dict[str, Any] | None = None) -> CachedArtist:
    return CachedArtist(payload=payload, fetched_at=datetime.now(UTC), biography=biography)


def held(text: str) -> dict[str, str | None]:
    return nfo_writer.values(text.encode(), dict.fromkeys(nfo_writer.ELEMENTS))


def uncredited(_value: str | bytes) -> None:
    """No text in the file is Harmonist's, as History would say."""


def update_of(
    text: str,
    payload: dict[str, Any],
    *,
    mbid: str = CAROL,
    biography: dict[str, Any] | None = None,
    credit: Credit | None = None,
):
    return judge(mbid, held(text), stored(payload, biography), credited=lambda _value: credit)


def test_a_file_that_says_what_musicbrainz_says_has_no_update():
    assert update_of(AGREES, CAROL_MB) is None


def test_nothing_is_judged_without_an_id_an_answer_or_a_writable_file():
    renamed = stored({**CAROL_MB, "name": "Caroline"})
    assert judge(None, held(AGREES), renamed, credited=uncredited) is None
    assert judge(CAROL, held(AGREES), None, credited=uncredited) is None
    assert judge(CAROL, None, renamed, credited=uncredited) is None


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


def test_every_element_a_write_may_change_has_a_level():
    """An element added to the writer can't slip through unranked: the mapped
    ones, and a filled one, which an update may add or replace (#1074)."""
    assert set(nfo_writer.ELEMENTS) - {ID} == set(artist_updates.LEVELS)


def profile_of(tmp_path, text: str) -> artist_nfo.Profile:
    path = tmp_path / "artist.nfo"
    path.write_text(text)
    return artist_nfo.read(path)


@pytest.mark.parametrize("given", ["nothing", "everything"])
def test_every_change_has_one_row_in_artist_info(tmp_path, given):
    """Artist info is where a difference is drawn (#1185), so a change without
    a row would be counted, and written, and never shown. All of them at once,
    over a file that holds none of the fields and one that holds them all. The
    biography's row is drawn on its own."""
    fields = [field for field in nfo_writer.ELEMENTS if field not in nfo_writer.FILLED]
    values = {field: CAROL if field == ID else f"old {field}" for field in fields}
    held_values = values if given == "everything" else {}
    body = "".join(f"<{field}>{value}</{field}>" for field, value in held_values.items())
    changes = tuple(
        artist_updates.Change(field, held_values.get(field), f"new {field}", None)
        for field in fields
    )
    update = artist_updates.Update(changes, len(changes), None, "", "")

    rows = artist_updates.about(profile_of(tmp_path, f"<artist>{body}</artist>"), update)

    assert sorted(row.change.field for row in rows if row.change) == sorted(fields)
    assert all(row.change and row.label == row.change.label for row in rows)


def test_a_pair_of_dates_is_one_row_until_either_is_changing(tmp_path):
    profile = profile_of(
        tmp_path, AGREES.replace("</artist>", "<disbanded>2004</disbanded></artist>")
    )

    def dates(payload):
        update = judge(CAROL, dict(profile.held or ()), stored(payload), credited=uncredited)
        return [
            (row.label, row.value, row.change.after if row.change else None)
            for row in artist_updates.about(profile, update)
            if row.label in {"Active", "Formed", "Disbanded"}
        ]

    ended = {**CAROL_MB, "life-span": {"begin": "1999", "end": "2004"}}
    assert dates({**ended, "name": "Caroline"}) == [("Active", "1999 – 2004", None)]
    corrected = {**CAROL_MB, "life-span": {"begin": "1999", "end": "2005"}}
    assert dates(corrected) == [("Formed", "1999", None), ("Disbanded", "2004", "2005")]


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
    assert dict(profile.held or ()) == {k: v for k, v in held(AGREES).items() if k != "biography"}
    renamed = stored({**CAROL_MB, "name": "Caroline"})
    assert artist_updates.for_profile(profile, renamed, credited=uncredited)


def test_a_file_the_writer_can_t_write_has_no_update(tmp_path):
    repeated = AGREES.replace("</artist>", "<name>Carol again</name></artist>")
    profile = write_nfo(tmp_path / "Carol" / "artist.nfo", repeated)
    assert profile.held is None
    renamed = stored({**CAROL_MB, "name": "Caroline"})
    assert artist_updates.for_profile(profile, renamed, credited=uncredited) is None


def nobody_s(_key: str, _value: bytes) -> None:
    """No biography in the listing is credited."""


def test_an_artist_s_level_is_the_furthest_among_its_files(tmp_path):
    one = write_nfo(tmp_path / "One" / "artist.nfo", AGREES)
    two = write_nfo(tmp_path / "Two" / "artist.nfo", AGREES.replace("Carol</name>", "CAROL</name>"))
    renamed = {CAROL: stored({**CAROL_MB, "sort-name": "Carol, A"})}
    by_artist = artist_updates.by_artist
    assert by_artist([one, two], renamed, credited=nobody_s) == {CAROL: Significance.ENRICHMENT}
    merged = {CAROL: stored({**CAROL_MB, "id": DAVE})}
    assert by_artist([one], merged, credited=nobody_s) == {CAROL: None}
    assert by_artist([one], {CAROL: stored(CAROL_MB)}, credited=nobody_s) == {}


def test_a_merged_answer_is_kept_under_both_ids(tmp_path, monkeypatch):
    """So the page of a file still naming the old ID finds it (#1054)."""
    activity_store.init(tmp_path / "activity.db")
    merged = {**CAROL_MB, "id": DAVE}
    monkeypatch.setattr(mb_lookup, "fetch_artist", Mock(return_value=merged))
    assert mb_cache.fetch_artist(CAROL) == merged
    for mbid in (CAROL, DAVE):
        kept = activity_store.cached_artist(mbid)
        assert kept is not None and kept.payload == merged


# --- What a read finds new (#1072) -------------------------------------------

CAROLINE = {**CAROL_MB, "name": "Caroline"}
CAROLYN = {**CAROL_MB, "name": "Carolyn"}


def read(
    judgements: artist_updates.Judgements,
    profiles: list[artist_nfo.Profile],
    before: dict[str, Any] | CachedArtist | None,
    after: dict[str, Any] | CachedArtist,
    credits: Mapping[Any, CreditedBiography | None] | None = None,
) -> artist_updates.News | None:
    """What a read finds new, from the answer stored before it, if any, and
    the one it kept: each a payload, or a stored answer with its lookups."""

    def answer(given: dict[str, Any] | CachedArtist) -> CachedArtist:
        return given if isinstance(given, CachedArtist) else stored(given)

    return judgements.news(
        profiles, None if before is None else answer(before), answer(after), credits=credits or {}
    )


def test_a_read_that_brings_an_update_announces_it(tmp_path):
    """Judged before the read and after it: the file agreed with the answer
    stored before, and doesn't with the one read now."""
    profile = write_nfo(tmp_path / "Carol" / "artist.nfo", AGREES)
    news = read(artist_updates.Judgements(), [profile], CAROL_MB, CAROLINE)
    assert news == artist_updates.News(CAROL, "Carol", Significance.IDENTITY)


def test_with_nothing_stored_before_the_read_nothing_is_news(tmp_path):
    """A first read may find an update that has waited for years, as an
    album's first fetch may (#600)."""
    profile = write_nfo(tmp_path / "Carol" / "artist.nfo", AGREES)
    assert read(artist_updates.Judgements(), [profile], None, CAROLINE) is None


def test_an_update_already_waiting_is_not_news_when_musicbrainz_moves_again(tmp_path):
    profile = write_nfo(tmp_path / "Carol" / "artist.nfo", AGREES)
    assert read(artist_updates.Judgements(), [profile], CAROLINE, CAROLYN) is None


def test_a_merge_alone_is_not_news(tmp_path):
    """It has no level: it's always applied, never reviewed (#268)."""
    profile = write_nfo(tmp_path / "Carol" / "artist.nfo", AGREES)
    merged = {**CAROL_MB, "id": DAVE}
    assert read(artist_updates.Judgements(), [profile], CAROL_MB, merged) is None


def test_two_reads_that_keep_the_same_answer_announce_it_once(tmp_path):
    """↻ and the shared read, both begun before either kept its answer."""
    profile = write_nfo(tmp_path / "Carol" / "artist.nfo", AGREES)
    judgements = artist_updates.Judgements()
    assert read(judgements, [profile], CAROL_MB, CAROLINE) is not None
    assert read(judgements, [profile], CAROL_MB, CAROLINE) is None


def test_a_previous_artists_claim_does_not_hide_news_after_reidentification(tmp_path):
    path = tmp_path / "Carol" / "artist.nfo"
    profile = write_nfo(path, AGREES)
    judgements = artist_updates.Judgements()
    assert read(judgements, [profile], CAROL_MB, CAROLINE) is not None
    reidentified = write_nfo(path, AGREES.replace(CAROL, DAVE))
    before, after = {**CAROL_MB, "id": DAVE}, {**CAROLINE, "id": DAVE}
    assert read(judgements, [reidentified], before, after) == artist_updates.News(
        DAVE, "Carol", Significance.IDENTITY
    )
    assert read(judgements, [reidentified], before, after) is None


def test_a_read_judged_after_a_newer_one_doesn_t_announce_its_update_again(tmp_path):
    """The second read began before the first kept its answer, so its
    baseline is the answer from before both. The file has had an update
    since the first, so the second's is no longer news."""
    profile = write_nfo(tmp_path / "Carol" / "artist.nfo", AGREES)
    judgements = artist_updates.Judgements()
    assert read(judgements, [profile], CAROL_MB, CAROLINE) is not None
    assert read(judgements, [profile], CAROL_MB, CAROLYN) is None


def test_an_answer_already_judged_brings_no_news_when_the_file_changed_since(tmp_path):
    """Only a read that brings something can announce it: a second read of an
    answer already judged brings nothing, even where an edit to the file has
    made an update of it since."""
    path = tmp_path / "Carol" / "artist.nfo"
    took_it = write_nfo(path, AGREES.replace("<name>Carol</name>", "<name>Caroline</name>"))
    judgements = artist_updates.Judgements()
    assert read(judgements, [took_it], CAROL_MB, CAROLINE) is None
    edited_back = write_nfo(path, AGREES)
    assert read(judgements, [edited_back], CAROL_MB, CAROLINE) is None


WIKIDATA_URL = "https://www.wikidata.org/wiki/Q123"
PERSON = (
    f"<artist><name>Dave</name><musicbrainzartistid>{DAVE}</musicbrainzartistid>"
    "<sortname>Dave</sortname><type>Person</type><gender>Male</gender>"
    "<disambiguation>singer</disambiguation><born>1980-01-02</born><died>2020-05</died></artist>"
)
#: Two artists as the XML API answered before the JSON client (#26), and as
#: the JSON API answers now, before `mb_payload.normalize` adapts it.
UPGRADED = [
    pytest.param(
        AGREES,
        {
            "id": CAROL,
            "type": "Group",
            "name": "Carol",
            "sort-name": "Carol, The",
            "country": "US",
            "life-span": {"begin": "1999"},
            "url-relation-list": [
                {"type": "wikidata", "target": WIKIDATA_URL, "direction": "forward"}
            ],
        },
        {
            "id": CAROL,
            "type": "Group",
            "type-id": "e431f5f6-b5d2-343d-8b36-72607fffb74b",
            "name": "Carol",
            "sort-name": "Carol, The",
            "disambiguation": "",
            "gender": None,
            "gender-id": None,
            "country": "US",
            "begin-area": None,
            "end-area": None,
            "isnis": [],
            "ipis": [],
            "life-span": {"begin": "1999", "end": None, "ended": False},
            "relations": [
                {
                    "type": "wikidata",
                    "type-id": "689870a4-a1e4-4912-b17f-7b2664215698",
                    "target-type": "url",
                    "direction": "forward",
                    "begin": None,
                    "end": None,
                    "ended": False,
                    "attributes": [],
                    "attribute-values": {},
                    "attribute-ids": {},
                    "source-credit": "",
                    "target-credit": "",
                    "url": {"id": "u-1", "resource": WIKIDATA_URL},
                }
            ],
        },
        id="group",
    ),
    pytest.param(
        PERSON,
        {
            "id": DAVE,
            "type": "Person",
            "name": "Dave",
            "sort-name": "Dave",
            "disambiguation": "singer",
            "gender": "Male",
            "life-span": {"begin": "1980-01-02", "end": "2020-05", "ended": "true"},
        },
        {
            "id": DAVE,
            "type": "Person",
            "type-id": "b6e035f4-3ce9-331c-97df-83397230b0df",
            "name": "Dave",
            "sort-name": "Dave",
            "disambiguation": "singer",
            "gender": "Male",
            "gender-id": "36d3d30a-839d-3eda-8cb3-29be4384e4a9",
            "country": None,
            "life-span": {"begin": "1980-01-02", "end": "2020-05", "ended": True},
            "relations": [],
        },
        id="person",
    ),
]


@pytest.mark.parametrize(("text", "xml_era", "json"), UPGRADED)
def test_an_answer_from_the_json_client_judges_as_the_xml_era_one_it_replaces(
    tmp_path, text, xml_era, json
):
    """The first read after upgrading keeps a JSON answer over the row the XML
    client kept. Unless the two judge alike, every identified artist would show
    an update, and the first check would announce one for each."""
    profile = write_nfo(tmp_path / "artist.nfo", text)
    fresh = mb_payload.normalize(json)
    assert nfo_writer.mapped(fresh) == nfo_writer.mapped(xml_era)
    assert artist_updates.for_profile(profile, stored(xml_era), credited=uncredited) is None
    assert artist_updates.for_profile(profile, stored(fresh), credited=uncredited) is None
    assert read(artist_updates.Judgements(), [profile], xml_era, fresh) is None
    # What a biography is found through reads the same from either.
    assert wikimedia.wikidata_item(fresh) == wikimedia.wikidata_item(xml_era)


def test_an_artist_s_news_takes_the_furthest_reaching_of_its_files(tmp_path):
    one = write_nfo(tmp_path / "One" / "artist.nfo", AGREES)
    two = write_nfo(tmp_path / "Two" / "artist.nfo", AGREES.replace("Carol</name>", "CAROL</name>"))
    news = read(artist_updates.Judgements(), [two, one], CAROL_MB, CAROLINE)
    assert news is not None and news.significance == Significance.IDENTITY


# --- The biography (#1074) ---------------------------------------------------

Q1, Q2 = "Q123", "Q456"
INTRO = "Carol are a band from Pawnee.\nThey formed in 1999."
OTHER_INTRO = "Carol is a saint."
ARTICLE = "https://en.wikipedia.org/wiki/Carol_(band)"


def linked(item: str | None, payload: dict[str, Any] = CAROL_MB) -> dict[str, Any]:
    """`payload`, with MusicBrainz linking the artist to the Wikidata `item`."""
    links = [{"type": "wikidata", "target": f"https://www.wikidata.org/wiki/{item}"}]
    return {**payload, "url-relation-list": links if item else []}


def kept(item: str, text: str = INTRO, *, status: str = "found") -> dict[str, Any]:
    """What a biography lookup for `item` keeps beside the stored answer."""
    lookup: dict[str, Any] = {"item": item, "languages": ["en"], "status": status}
    if status == "found":
        lookup |= {"text": text, "url": ARTICLE, "revision": "42"}
    return lookup


def holding(text: str) -> str:
    """AGREES, with Harmonist's biography of `text` in it, as a write leaves it."""
    written = escape(artist_nfo.biography_html(text), quote=False)
    return AGREES.replace("<formed>", f"<biography>{written}</biography><formed>")


def test_a_biography_the_file_lacks_is_an_addition_of_the_kept_text():
    """Written from what the lookup kept, so Apply asks Wikipedia nothing, and
    credited to the article and the item it was found through."""
    update = update_of(AGREES, linked(Q1), biography=kept(Q1))
    assert update is not None
    html = artist_nfo.biography_html(INTRO)
    assert [(c.field, c.before, c.after, c.level) for c in update.changes] == [
        ("biography", None, html, Significance.ENRICHMENT)
    ]
    assert not update.changes[0].replacement
    assert update.significance is Significance.ENRICHMENT
    assert update.credits == {"biography": Credit(ARTICLE, "42", Q1)}
    assert update.compared == len(nfo_writer.mapped(linked(Q1))) + 1
    # The write's own plan, like every other field.
    assert nfo_writer.plan(AGREES.encode(), update.wanted) == {"biography": (None, html)}


@pytest.mark.parametrize(
    "lookup",
    [
        pytest.param(None, id="never-looked-up"),
        pytest.param(kept(Q2), id="for-another-item"),
        pytest.param(kept(Q1, status="missing"), id="no-article"),
        pytest.param(kept(Q1, status="failed"), id="failed"),
        pytest.param({"item": Q1, "languages": ["en"], "status": "found"}, id="kept-before-1074"),
    ],
)
def test_no_biography_is_offered_without_text_found_for_the_item_linked_now(lookup):
    assert update_of(AGREES, linked(Q1), biography=lookup) is None


def test_harmonist_s_biography_from_another_item_is_a_replacement():
    """MusicBrainz has corrected who the artist is, so the text may describe
    someone else. A person applies it, whatever the threshold."""
    old, new = artist_nfo.biography_html(OTHER_INTRO), artist_nfo.biography_html(INTRO)
    asked: list[str] = []

    def credited(value: str) -> Credit:
        asked.append(value)
        return Credit("https://en.wikipedia.org/wiki/Saint_Carol", "7", Q1)

    update = judge(
        CAROL, held(holding(OTHER_INTRO)), stored(linked(Q2), kept(Q2)), credited=credited
    )
    assert update is not None
    (change,) = update.changes
    assert (change.field, change.before, change.after) == ("biography", old, new)
    assert (change.level, change.replacement) == (Significance.ENRICHMENT, True)
    assert update.credits == {"biography": Credit(ARTICLE, "42", Q2)}
    # Whose the file's text is was asked of what the file holds.
    assert asked == [old]


@pytest.mark.parametrize(
    "credit",
    [
        pytest.param(None, id="kodi-jellyfin-or-the-user"),
        pytest.param(Credit("https://en.wikipedia.org/wiki/Saint_Carol", "7"), id="before-1074"),
        pytest.param(Credit(ARTICLE, "41", Q2), id="from-the-item-linked-now"),
    ],
)
def test_only_harmonist_s_biography_from_another_item_is_replaced(credit):
    held_text = holding(OTHER_INTRO)
    assert update_of(held_text, linked(Q2), biography=kept(Q2), credit=credit) is None


def test_an_item_with_no_article_leaves_harmonist_s_biography_alone():
    credit = Credit("https://en.wikipedia.org/wiki/Saint_Carol", "7", Q1)
    for lookup in (kept(Q2, status="missing"), kept(Q2, status="failed")):
        assert update_of(holding(OTHER_INTRO), linked(Q2), biography=lookup, credit=credit) is None
    assert update_of(holding(OTHER_INTRO), linked(None), biography=kept(Q1), credit=credit) is None


@pytest.mark.parametrize(
    ("text", "credit", "item", "wanted"),
    [
        pytest.param(None, None, Q1, True, id="none-in-the-file"),
        pytest.param("old", Credit(ARTICLE, "7", Q1), Q2, True, id="harmonist-s-from-another-item"),
        pytest.param("old", Credit(ARTICLE, "7", Q2), Q2, False, id="harmonist-s-from-this-item"),
        pytest.param("old", Credit(ARTICLE, "7"), Q2, False, id="harmonist-s-before-1074"),
        pytest.param("old", None, Q2, False, id="someone-else-s"),
        pytest.param(None, None, None, False, id="no-item-to-look-up"),
    ],
)
def test_a_file_wants_a_biography_looked_up_where_one_could_be_written(text, credit, item, wanted):
    digest = artist_nfo.biography_digest(text) if text else None
    assert artist_updates.wants_biography(digest, credit, item) is wanted


def test_a_biography_a_read_finds_is_news_once(tmp_path):
    """The lookup is part of what a read judges and claims, so a biography
    becoming available is an update like any other."""
    profile = write_nfo(tmp_path / "Carol" / "artist.nfo", AGREES)
    judgements = artist_updates.Judgements()
    before, after = stored(linked(Q1)), stored(linked(Q1), kept(Q1))
    news = read(judgements, [profile], before, after)
    assert news == artist_updates.News(CAROL, "Carol", Significance.ENRICHMENT)
    assert read(judgements, [profile], before, after) is None


def test_a_replacement_a_read_finds_is_news(tmp_path):
    profile = write_nfo(tmp_path / "Carol" / "artist.nfo", holding(OTHER_INTRO))
    credit = Credit("https://en.wikipedia.org/wiki/Saint_Carol", "7", Q1)
    credits = {profile.path: CreditedBiography(artist_nfo.biography_html(OTHER_INTRO), credit)}
    before, after = stored(linked(Q1), kept(Q1, OTHER_INTRO)), stored(linked(Q2), kept(Q2))
    news = read(artist_updates.Judgements(), [profile], before, after, credits)
    assert news == artist_updates.News(CAROL, "Carol", Significance.ENRICHMENT, replaces=True)
    assert read(artist_updates.Judgements(), [profile], before, after) is None  # not Harmonist's


def test_a_credit_recorded_with_its_item_says_so_in_history(tmp_path):
    """What the replacement is judged by: the item is recorded on the write
    from now on, beside the article and revision."""
    activity_store.init(tmp_path / "activity.db")
    path = tmp_path / "music" / "Carol" / "artist.nfo"
    path.parent.mkdir(parents=True)
    path.write_text(AGREES)
    html = artist_nfo.biography_html(INTRO)
    credit = Credit(ARTICLE, "42", Q1)
    written = nfo_history.write(
        path,
        root=tmp_path / "music",
        expected=path.read_bytes(),
        wanted={"biography": html},
        credits={"biography": credit},
    )
    assert written is not None
    events = activity_store.artist_history(CAROL)
    detail = activity_store.nfo_changes_for([e.id for e in events])
    writes = nfo_history.history_writes(
        events, detail, root=tmp_path / "music", inventory=artist_nfo.Inventory()
    )
    assert nfo_history.credit_for(writes, "biography", html) == credit
    assert nfo_history.biography_credit(CAROL, html) == credit
    assert nfo_history.biography_credit(CAROL, artist_nfo.biography_html(OTHER_INTRO)) is None

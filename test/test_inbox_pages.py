"""The page arithmetic behind the Inbox's paged groups (#1186, #1201)."""

from harmonist.inbox_pages import LINES, SIZES, Pages


def test_a_group_shows_its_first_twenty_unless_asked_otherwise():
    page = Pages({}).of("nfo", 325)
    assert (page.size, page.number, page.pages) == (20, 1, 17)
    assert (page.start, page.stop, page.first_row) == (0, 20, 1)
    assert (page.previous, page.next) == (None, 21)


def test_the_first_card_names_the_page_it_is_on():
    page = Pages({"first.nfo": "41"}).of("nfo", 325)
    assert (page.number, page.start, page.stop) == (3, 40, 60)
    assert (page.previous, page.next) == (21, 61)


def test_a_bigger_page_keeps_the_cards_being_looked_at():
    # Cards 41-60 at 20 a page are on the second page at 40: 41-80.
    page = Pages({"first.nfo": "41", "show.nfo": "40"}).of("nfo", 325)
    assert (page.size, page.number, page.start, page.stop) == (40, 2, 40, 80)


def test_the_last_page_holds_what_is_left():
    page = Pages({"first.nfo": "321"}).of("nfo", 325)
    assert (page.number, page.start, page.stop, page.next) == (17, 320, 325, None)


def test_a_page_past_the_end_shows_the_last_one():
    # The group shrank under the page: its last cards were applied.
    page = Pages({"first.nfo": "81"}).of("nfo", 70)
    assert (page.number, page.start, page.stop) == (4, 60, 70)


def test_a_page_holds_ten_twenty_or_forty_cards_and_twenty_unless_asked():
    # Forty of the Inbox's cards are as many as can be read at once, a tag
    # update's included; ten, for working through them closely (#1221).
    for asked, size in (("10", 10), ("20", 20), ("40", 40), ("60", 20), (None, 20)):
        query = {} if asked is None else {"show.tags-enrichment": asked}
        assert Pages(query).of("tags-enrichment", 300).size == size, asked


def test_each_group_keeps_its_own_page():
    pages = Pages({"first.nfo": "21", "show.tags-enrichment": "40"})
    assert pages.of("tags-enrichment", 300).size == 40
    assert pages.of("tags-enrichment", 300).number == 1
    assert pages.of("nfo", 300).size == 20
    assert pages.of("nfo", 300).number == 2


def test_a_size_or_card_it_does_not_offer_shows_the_first_page_of_twenty():
    for query in (
        {"show.nfo": "25"},
        {"show.nfo": "60"},
        {"show.nfo": "0"},
        {"show.nfo": "-20"},
        {"first.nfo": "x"},
        {"first.nfo": "0"},
    ):
        page = Pages(query).of("nfo", 325)
        assert (page.size, page.number) == (20, 1), query


def test_sizes_are_offered_once_a_group_outgrows_its_page():
    # A group that fits its page of twenty offers no size, though a page of
    # ten would split it: nobody needs fifteen cards as two pages.
    assert Pages({}).of("nfo", 15).sizes == ()
    assert Pages({}).of("nfo", 20).sizes == ()
    assert Pages({}).of("nfo", 21).sizes == SIZES
    # A size chosen stays changeable after applying shrinks the group into it.
    assert Pages({"show.nfo": "10"}).of("nfo", 8).sizes == SIZES


def test_a_group_of_lines_holds_sixty_a_page_with_no_size_to_choose():
    # A size the cards' own group would offer is not one a group of lines does.
    page = Pages({"first.nfo": "61", "show.nfo": "20"}).of("nfo", 325, lines=True)
    assert LINES == (60,)
    assert (page.size, page.number, page.pages, page.start, page.stop) == (60, 2, 6, 60, 120)
    assert page.sizes == ()


def test_an_empty_group_has_one_empty_page():
    page = Pages({"first.nfo": "21"}).of("nfo", 0)
    assert (page.number, page.pages, page.start, page.stop, page.first_row) == (1, 1, 0, 0, 0)

"""The page of each Inbox section on screen (#1186, #1201, #1221).

Any section can hold hundreds of cards: tag updates after a new mapping,
artists without an NFO, potential downloads on a library that holds a part of
a collection. And the Inbox redraws every section it shows at each refresh.
So each section shows one page of them, and ticking and applying work on that
page: what was applied leaves, and the next cards move up.

Which page each group is on lives in the page, not the server: the Inbox's
refresh sends it back, as `first.<group>` (the first card shown, counted from
1) and `show.<group>` (how many). The first card rather than a page number, so
choosing a bigger page keeps the cards being looked at in view, as the
Library's page size does (#144)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

# Fewer than the Library's tiles: an Inbox card shows a decision, a tag
# update's every change, and forty are as many as can be read at once. Ten,
# for working through them closely; twenty unless asked (#1221).
SIZES = (10, 20, 40)
DEFAULT = 20
# A group whose cards are a line each, as the artists without an NFO are: a
# line is cheap to draw and read, so a page holds sixty, and there is no size
# to choose.
LINES = (60,)


@dataclass(frozen=True)
class Page:
    """One group's page: which of its `total` cards are drawn."""

    group: str
    total: int
    size: int
    number: int
    choices: tuple[int, ...]
    default: int

    @property
    def pages(self) -> int:
        return max(1, -(-self.total // self.size))

    @property
    def start(self) -> int:
        """The index of the first card drawn, for slicing the group."""
        return (self.number - 1) * self.size

    @property
    def stop(self) -> int:
        return min(self.start + self.size, self.total)

    @property
    def first_row(self) -> int:
        """The first card drawn, counted from 1, as the refresh sends it back."""
        return self.start + 1 if self.total else 0

    @property
    def previous(self) -> int | None:
        """The first card of the page before, if there is one."""
        return self.start - self.size + 1 if self.number > 1 else None

    @property
    def next(self) -> int | None:
        return self.start + self.size + 1 if self.number < self.pages else None

    @property
    def sizes(self) -> tuple[int, ...]:
        """The sizes worth offering: none while every card fits the page a
        group shows unless asked, since nobody needs a group that fits as two
        smaller pages, nor for a group with only one. A size chosen stays
        changeable, though, once applying shrinks the group into it."""
        outgrown = self.total > self.size or self.size != self.default
        return self.choices if len(self.choices) > 1 and outgrown else ()


class Pages:
    """The page of every paged group, as one Inbox request names them."""

    def __init__(self, query: Mapping[str, str]) -> None:
        self._query = query

    def of(self, group: str, total: int, *, lines: bool = False) -> Page:
        """`group`'s page of `total` cards, a page of LINES if they are
        `lines`. One the request names no page for, or a page past the end,
        shows the first or last page: a group shrinks as it's applied, and the
        refresh can name a card that's gone."""
        choices, default = (LINES, LINES[0]) if lines else (SIZES, DEFAULT)
        asked = _number(self._query.get(f"show.{group}"))
        size = asked if asked is not None and asked in choices else default
        first = _number(self._query.get(f"first.{group}")) or 1
        pages = max(1, -(-total // size))
        return Page(group, total, size, min((first - 1) // size + 1, pages), choices, default)


def _number(value: str | None) -> int | None:
    """A positive whole number, or None for anything else: the values come
    from the page, and a hand-edited one only shows the first page."""
    if value is None or not value.isdigit():
        return None
    return int(value) or None

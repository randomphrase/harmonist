"""Offline names and three-letter codes shared by the editor and ID3 cleanup."""

from collections.abc import Iterable
from functools import cache


@cache
def _catalog() -> dict[str, tuple[str, str]]:
    """Accept both ISO 639-2 forms, offering one entry per individual or macrolanguage."""
    from iso639 import ALL_LANGUAGES

    return {
        code: (language.part3, language.name)
        for language in ALL_LANGUAGES
        if language.status == "A" and language.scope in {"I", "M"} and language.part3
        for code in (language.part2b, language.part2t, language.part3)
        if code and code != "xxx"
    }


def specific(code: str) -> bool:
    return bool(code) and code.isascii() and code.lower() in _catalog()


def canonical(codes: Iterable[str]) -> tuple[str, ...]:
    """Language sets have no primary member. Reject incomplete or unknown sets."""
    found = set()
    for code in codes:
        if not specific(code):
            return ()
        found.add(_catalog()[code.lower()][0])
    return tuple(sorted(found))


def for_copy(tag: str, language: str, stored: tuple[str, ...]) -> tuple[str, ...]:
    """Only a multilingual USLT needs help from the matching source."""
    if tag != "USLT":
        return stored
    if language.lower() == "mul" and len(stored) > 1:
        return stored
    return (language,) if language else ()


def name(code: str) -> str:
    if code.lower() == "mul":
        return "Multiple languages"
    if code.lower() == "und":
        return "Undetermined"
    return _catalog()[code.lower()][1] if specific(code) else code


def search(query: str) -> list[tuple[str, str]]:
    """Rank exact codes and names ahead of prefixes, then other name matches."""
    term = query.strip().casefold()
    if not term:
        return []
    matches: dict[tuple[str, str], int] = {}
    for code, entry in _catalog().items():
        label = entry[1].casefold()
        if term in (code, label):
            rank = 0
        elif label.startswith(term):
            rank = 1
        elif term in label:
            rank = 2
        else:
            continue
        matches[entry] = min(matches.get(entry, rank), rank)
    return sorted(matches, key=lambda item: (matches[item], item[1]))[:30]

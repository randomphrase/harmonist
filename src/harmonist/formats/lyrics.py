"""Identify lyric timing without keeping the words in the tag cache."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import NamedTuple


class Source(NamedTuple):
    tag: str
    timing: str
    language: str = ""
    description: str = ""


# Ordinary text tags can contain LRC. Count only cues with words, not headers
# or the empty timestamps often used to clear a line during an instrumental.
_TIME = r"[0-9]+:[0-5][0-9](?:\.[0-9]{1,3})?"
_LINE = re.compile(rf"^(?:\[{_TIME}\]\s*)+")
_WORD = re.compile(rf"<{_TIME}>")
_HEADER = re.compile(r"\[[a-zA-Z]+:.*\]")


def timing(text: str) -> str | None:
    result = None
    for raw in text.splitlines():
        line = raw.strip().removeprefix("\ufeff").strip()
        if not line or _HEADER.fullmatch(line):
            continue
        if stamp := _LINE.match(line):
            parts = _WORD.split(line[stamp.end() :])
            if any(part.strip() for part in parts[1:]):
                return "Word-synced"
            if parts[0].strip():
                result = "Line-synced"
        elif result is None:
            result = "Plain text"
    return result


def embedded(tag: str, values: Iterable[str]) -> tuple[Source, ...]:
    return tuple(dict.fromkeys(Source(tag, kind) for value in values if (kind := timing(value))))

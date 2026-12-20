"""Readable lyrics and their timing, from embedded text or a neighbouring file."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class Source:
    tag: str
    timing: str
    text: str = field(repr=False)
    language: str = ""
    description: str = ""

    @property
    def preview(self) -> str:
        """Three sung lines, with a limit for tags written as one paragraph."""
        snippet = self.text[:240]
        if len(self.text) > 240 and not self.text[240].isspace():
            snippet = re.sub(r"\s+\S*$", "", snippet)
        lines = snippet.splitlines()
        count = 0
        for index, line in enumerate(lines):
            if line.strip():
                count += 1
                if count == 3:
                    return "\n".join(lines[: index + 1]).rstrip()
        return "\n".join(lines).rstrip()


# Ordinary text tags can contain LRC. Count only cues with words, not headers
# or the empty timestamps often used to clear a line during an instrumental.
_TIME = r"[0-9]+:[0-5][0-9](?:\.[0-9]{1,3})?"
_LINE = re.compile(rf"^(?:\[{_TIME}\]\s*)+")
_WORD = re.compile(rf"<{_TIME}>")
# A label such as [Chorus: Zoe] is part of the words.
_HEADER = re.compile(
    r"\[(?:ar|al|ti|au|by|offset|re|ve|length|id|la|lang|tool):.*\]", re.IGNORECASE
)


def parse(tag: str, text: str, language: str = "", description: str = "") -> Source | None:
    timing = "Plain text"
    lines: list[str] = []
    for raw in text.splitlines():
        line = raw.strip().removeprefix("\ufeff").strip()
        if _HEADER.fullmatch(line):
            continue
        if stamp := _LINE.match(line):
            parts = _WORD.split(line[stamp.end() :])
            line = "".join(parts).strip()
            if any(part.strip() for part in parts[1:]):
                timing = "Word-synced"
            elif line and timing == "Plain text":
                timing = "Line-synced"
        if line or (lines and lines[-1]):
            lines.append(line)
    if not lines:
        return None
    return Source(tag, timing, "\n".join(lines).rstrip(), language, description)


def embedded(tag: str, values: Iterable[str]) -> tuple[Source, ...]:
    return tuple(dict.fromkeys(source for value in values if (source := parse(tag, value))))

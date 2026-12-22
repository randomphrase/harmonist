"""Readable lyrics and their timing, from embedded text or a neighbouring file."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import astuple, dataclass, field, replace
from enum import IntFlag, auto
from typing import Any, Literal


@dataclass(frozen=True, slots=True)
class Source:
    tag: str
    timing: str
    text: str = field(repr=False)
    language: str = ""
    description: str = ""

    @property
    def preview(self) -> str:
        """Bound each line separately so a long verse never hides the next one."""
        lines = []
        count = 0
        for line in self.text.splitlines():
            snippet = line[:240]
            if len(line) > 240 and not line[240].isspace():
                snippet = re.sub(r"\s+\S*$", "", snippet)
            lines.append(snippet.rstrip())
            if line.strip():
                count += 1
                if count == 3:
                    break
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


class Local(IntFlag):
    """Combine local evidence without retaining words in the Library scan."""

    EMPTY = 0
    LABEL = auto()
    TEXT = auto()
    WORD_SYNCED = auto()
    UNREADABLE = auto()

    @classmethod
    def of(cls, sources: Iterable[Source]) -> Local:
        found = cls.EMPTY
        for source in sources:
            if source.text.casefold().strip(" .\n[]()♪") in {
                "instrumental",
                "instrumental version",
                "instrumental track",
                "no lyrics",
                "music",
            }:
                found |= cls.LABEL
                continue
            found |= cls.TEXT
            if source.timing == "Word-synced":
                found |= cls.WORD_SYNCED
        return found


def digest(text: str) -> str:
    """LRCLIB choices normalise line endings only, retaining every timing cue."""
    return hashlib.sha256(text.replace("\r\n", "\n").replace("\r", "\n").encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class Field:
    """One unambiguous, reversible embedded text field, including empty tags.

    None for the field itself means the file has multiple versions or a native
    SYLT frame. None for its text means the tag is absent and can be added.
    """

    tag: Literal["USLT", "©lyr", "LYRICS", "UNSYNCEDLYRICS"]
    text: str | None = field(default=None, repr=False)
    language: str = ""
    description: str = ""
    encoding: int = 3

    def with_text(self, text: str) -> Field:
        # A timed replacement belongs in LYRICS even if the old words were
        # in UNSYNCEDLYRICS. Undo remembers which comment to put back.
        if self.tag == "UNSYNCEDLYRICS":
            return Field("LYRICS", text)
        return replace(self, text=text, encoding=3)

    @property
    def fingerprint(self) -> str:
        """The exact local value. Even a line-ending edit belongs to the owner."""
        return hashlib.sha256(json.dumps(astuple(self)).encode()).hexdigest()

    @property
    def timing(self) -> str:
        if self.text is None:
            return "Absent"
        source = parse(self.tag, self.text)
        return source.timing if source else "Empty"


def text_field(tags: Any, key: Literal["©lyr", "LYRICS"]) -> Field | None:
    if tags is None:
        return Field(key)
    entries = [Field(key, value) for value in tags.get(key, [])]
    if key == "LYRICS":
        entries.extend(Field("UNSYNCEDLYRICS", v) for v in tags.get("UNSYNCEDLYRICS", []))
    if not entries:
        return Field(key)
    return entries[0] if len(entries) == 1 and isinstance(entries[0].text, str) else None


def write_text(audio: Any, key: Literal["©lyr", "LYRICS"], before: Field, after: Field) -> None:
    allowed = ("©lyr",) if key == "©lyr" else ("LYRICS", "UNSYNCEDLYRICS")
    if text_field(audio.tags, key) != before or after.tag not in allowed:
        raise ValueError("Embedded lyrics changed. Reload the album and try again.")
    if audio.tags is None:
        audio.add_tags()
    if before.text is not None:
        del audio.tags[before.tag]
    if after.text is not None:
        audio.tags[after.tag] = [after.text]
    audio.save()

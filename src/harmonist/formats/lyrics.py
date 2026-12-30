"""Readable lyrics and their timing, from embedded text or a neighbouring file."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import astuple, dataclass, field, replace
from enum import IntFlag, auto
from typing import Any, Literal

from mutagen.mp4 import MP4FreeForm

from .. import lyric_languages


@dataclass(frozen=True, slots=True)
class Source:
    tag: str
    timing: str
    text: str = field(repr=False)
    language: str = ""
    description: str = ""

    @property
    def better_timings(self) -> tuple[str, ...]:
        if self.timing == "Plain text":
            return ("Line-synced", "Word-synced")
        if self.timing == "Line-synced":
            return ("Word-synced",)
        return ()

    @property
    def words(self) -> str:
        """Compare the complete parsed text, preserving punctuation, case and order."""
        return " ".join(self.text.split())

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
    CAN_IMPROVE = auto()
    ADJACENT = auto()

    @classmethod
    def of(cls, sources: Iterable[Source], target: Field | None = None) -> Local:
        found = cls.LABEL if target and target.track_language == "zxx" else cls.EMPTY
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
            if target and source.better_timings:
                found |= cls.CAN_IMPROVE
            if source.timing == "Word-synced":
                found |= cls.WORD_SYNCED
        return found


def digest(text: str) -> str:
    """LRCLIB choices normalise line endings only, retaining every timing cue."""
    return hashlib.sha256(text.replace("\r\n", "\n").replace("\r", "\n").encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class TextLanguage:
    """Vorbis comments or ID3 TLAN, including every value and the ID3 encoding."""

    values: tuple[str, ...]
    encoding: int = 3


@dataclass(frozen=True, slots=True)
class MP4Language:
    """Keep freeform bytes (hex), data format and version reversible in JSON."""

    atoms: tuple[tuple[str, int, int], ...]


# Older text-only backups used "other" for a language they never changed.
type TrackLanguage = Literal["", "zxx", "other"] | TextLanguage | MP4Language


def track_language(values: list[str], encoding: int = 3) -> TrackLanguage:
    if not values:
        return ""
    return "zxx" if values == ["zxx"] else TextLanguage(tuple(values), encoding)


@dataclass(frozen=True, slots=True)
class Copy:
    """The original tag value, before parsing removes timing and headers."""

    tag: Literal["USLT", "©lyr", "LYRICS", "UNSYNCEDLYRICS"]
    text: str | None = field(default=None, repr=False)
    language: str = ""
    description: str = ""
    encoding: int = 3

    @property
    def order(self) -> tuple[str, str, str]:
        # Mutagen sorts USLT frames on save. Vorbis groups values by key.
        if self.tag == "USLT":
            return self.language.casefold(), self.description, self.language
        return self.tag, "", ""

    @property
    def source(self) -> Source:
        return parse(self.tag, self.text or "", self.language, self.description) or Source(
            self.tag, "Empty", "", self.language, self.description
        )


@dataclass(frozen=True, slots=True)
class Cleanup:
    """One-based (remove, keep) positions bound to the reviewed tag values.

    The scan can retain this proposal without retaining the words.
    """

    fingerprint: str
    pairs: tuple[tuple[int, int], ...]


@dataclass(frozen=True, slots=True)
class Field(Copy):
    """The complete reversible snapshot. Keep the first value in the original
    backup shape so older single-copy History entries are still restorable."""

    # Independent of the language of an individual ID3 USLT frame.
    track_language: TrackLanguage = ""
    additional: tuple[Copy, ...] = ()

    @classmethod
    def from_copies(cls, copies: Sequence[Copy], language: TrackLanguage) -> Field:
        first = copies[0]
        return cls(
            first.tag,
            first.text,
            first.language,
            first.description,
            first.encoding,
            language,
            tuple(copies[1:]),
        )

    @property
    def copies(self) -> tuple[Copy, ...]:
        if self.text is None:
            return ()
        first = Copy(self.tag, self.text, self.language, self.description, self.encoding)
        return (first, *self.additional)

    @property
    def source_keys(self) -> tuple[str, ...]:
        """Identify a frame by its ID3 key, or a repeated value by its slot in the tag.
        The source's separate text digest still has to match.
        """
        counts: Counter[str] = Counter()
        keys = []
        for copy in self.copies:
            counts[copy.tag] += 1
            slot = (copy.language, copy.description) if copy.tag == "USLT" else counts[copy.tag]
            keys.append(digest(json.dumps([copy.tag, slot])))
        return tuple(keys)

    @property
    def cleanup(self) -> Cleanup | None:
        """Match complete ID3 text and descriptions, including all timing cues.

        ID3 identifies a USLT frame by language and description. A different
        encoding can represent the same text, but an empty cue is not a lyric.
        """
        if self.tag != "USLT" or not self.additional:
            return None
        copies = self.copies
        if not any(c.language == "XXX" for c in copies):
            return None
        # Count matches per copy. A translation with different words is
        # independent, but two languages matching the same words need review.
        keepers: dict[tuple[str | None, str], list[int]] = defaultdict(list)
        for i, c in enumerate(copies, 1):
            if c.tag == "USLT" and lyric_languages.specific(c.language):
                keepers[c.text, c.description].append(i)
        pairs = tuple(
            (i, matches[0])
            for i, c in enumerate(copies, 1)
            if c.tag == "USLT"
            and c.language == "XXX"
            and (matches := keepers.get((c.text, c.description)))
            and len(matches) == 1
            and c.source.text
        )
        return Cleanup(self.review_fingerprint, pairs) if pairs else None

    def without(self, positions: AbstractSet[int]) -> Field:
        """Positions are one-based within the reviewed snapshot, never the preview."""
        copies = self.copies
        kept = [copy for i, copy in enumerate(copies, 1) if i not in positions]
        if not kept or len(kept) + len(positions) != len(copies):
            raise ValueError("Invalid lyric removal")
        return Field.from_copies(kept, self.track_language)

    def with_no_lyrics(self) -> Field:
        if self.additional:
            raise ValueError("Cannot replace multiple lyrics")
        # Match what a fresh read returns after removing the whole lyrics tag,
        # including the USLT frame's language, description and encoding.
        if self.tag == "USLT":
            return Field("USLT", language="und", track_language="zxx")
        return Field("©lyr" if self.tag == "©lyr" else "LYRICS", track_language="zxx")

    def with_text(self, text: str, *, language: str = "") -> Field:
        if self.additional:
            raise ValueError("Cannot replace multiple lyrics")
        # A timed replacement belongs in LYRICS even if the old words were
        # in UNSYNCEDLYRICS. Undo remembers which comment to put back.
        return replace(
            self,
            tag="LYRICS" if self.tag == "UNSYNCEDLYRICS" else self.tag,
            language=language if language and self.tag == "USLT" else self.language,
            text=text,
            encoding=3,
            track_language="" if self.track_language == "zxx" else self.track_language,
        )

    @property
    def fingerprint(self) -> str:
        """Text-only changes and credits have no claim on other languages."""
        return self._fingerprint(include_language=self.track_language == "zxx")

    @property
    def review_fingerprint(self) -> str:
        """A manual No lyrics choice can replace the reviewed language too."""
        return self._fingerprint(include_language=bool(self.track_language))

    def _fingerprint(self, *, include_language: bool) -> str:
        *values, additional = astuple(self)
        # Preserve historical five-field digests when no language is involved.
        if not include_language:
            values.pop()
        if additional:
            values.append(additional)
        return hashlib.sha256(json.dumps(values).encode()).hexdigest()

    def restore(self, backup: Field, expected: str) -> Field | None:
        if self.track_language == "zxx" or backup.track_language == "zxx":
            if self.review_fingerprint != expected or backup.track_language == "other":
                return None
            return backup
        if self.fingerprint != expected:
            return None
        return replace(backup, track_language=self.track_language)

    @property
    def timing(self) -> str:
        if self.additional:
            return f"{1 + len(self.additional)} copies"
        if self.text is None:
            return "No lyrics (zxx)" if self.track_language == "zxx" else "Absent"
        source = parse(self.tag, self.text)
        return source.timing if source else "Empty"


def _language_key(key: str) -> str:
    return "----:com.apple.iTunes:LANGUAGE" if key == "©lyr" else "LANGUAGE"


def text_field(tags: Any, key: Literal["©lyr", "LYRICS"]) -> Field | None:
    if tags is None:
        return Field(key)
    entries = [Copy(key, value) for value in tags.get(key, [])]
    if key == "LYRICS":
        entries.extend(Copy("UNSYNCEDLYRICS", v) for v in tags.get("UNSYNCEDLYRICS", []))
    if any(not isinstance(entry.text, str) for entry in entries):
        return None
    values = tags.get(_language_key(key), [])
    language: TrackLanguage
    if key == "©lyr" and values:
        language = (
            "zxx"
            if values == [b"zxx"]
            else MP4Language(tuple((v.hex(), int(v.dataformat), v.version) for v in values))
        )
    else:
        language = track_language(values)
    return Field.from_copies(entries, language) if entries else Field(key, track_language=language)


def write_text(audio: Any, key: Literal["©lyr", "LYRICS"], before: Field, after: Field) -> None:
    allowed = ("©lyr",) if key == "©lyr" else ("LYRICS", "UNSYNCEDLYRICS")
    if (
        text_field(audio.tags, key) != before
        or after.tag not in allowed
        or any(copy.tag not in allowed for copy in after.additional)
    ):
        raise ValueError("Embedded lyrics changed. Reload the album and try again.")
    if audio.tags is None:
        audio.add_tags()
    if before.track_language != after.track_language:
        name = _language_key(key)
        language = after.track_language
        if language == "zxx":
            audio.tags[name] = [b"zxx"] if key == "©lyr" else ["zxx"]
        elif not language:
            del audio.tags[name]
        elif key == "©lyr" and isinstance(language, MP4Language):
            audio.tags[name] = [
                MP4FreeForm(bytes.fromhex(data), dataformat=fmt, version=version)
                for data, fmt, version in language.atoms
            ]
        elif key == "LYRICS" and isinstance(language, TextLanguage):
            audio.tags[name] = list(language.values)
        else:
            raise ValueError("Cannot restore this track language.")
    for name in allowed:
        old = [copy.text for copy in before.copies if copy.tag == name]
        new = [copy.text for copy in after.copies if copy.tag == name]
        if old != new:
            if new:
                audio.tags[name] = new
            else:
                del audio.tags[name]
    audio.save()

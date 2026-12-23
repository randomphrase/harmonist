"""Convert LRCLIB's word-timed Lyricsfile v1 transcription to enhanced LRC."""

from __future__ import annotations

from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, Field


class _Loader(yaml.BaseLoader):  # type: ignore[misc]
    """Only strings, sequences and mappings. YAML 1.1 turns words like 'on'
    and 'no' into booleans. Bound structure as well as the HTTP byte limit.
    """

    _depth = 0
    _remaining = 50_000

    def compose_node(self, parent: object, index: object) -> Any:
        if self._depth >= 12 or not self._remaining or self.peek_event().anchor is not None:
            raise ValueError("Unsupported Lyricsfile structure")
        self._remaining -= 1
        self._depth += 1
        node = super().compose_node(parent, index)
        self._depth -= 1
        return node


type _Millis = Annotated[int, Field(ge=0, le=2**31 - 1)]


def _stamp(ms: int) -> str:
    minutes, rest = divmod(ms, 60_000)
    return f"{minutes:02}:{rest // 1000:02}.{rest % 1000:03}"


class _Cue(BaseModel):
    text: str = Field(pattern=r"^[^\x00\r\n]*$")
    start_ms: _Millis
    end_ms: _Millis | None = None

    def model_post_init(self, context: Any) -> None:
        if self.end_ms is not None and self.end_ms < self.start_ms:
            raise ValueError("Invalid cue duration")


class _Line(_Cue):
    words: list[_Cue] = Field(default_factory=list)

    def lrc(self) -> str:
        stamp = f"[{_stamp(self.start_ms)}]"
        if not self.words:
            return stamp + self.text
        if "".join(w.text for w in self.words) != self.text:
            raise ValueError("Inconsistent word text")
        parts = [stamp]
        previous = self.start_ms
        end = None
        for word in self.words:
            if word.start_ms < previous:
                raise ValueError("Unordered words")
            if end is not None and end < word.start_ms:
                parts.append(f"<{_stamp(end)}>")
            parts.append(f"<{_stamp(word.start_ms)}>{word.text}")
            previous, end = word.start_ms, word.end_ms
        if end is None:
            end = self.end_ms
        if end is not None and end >= previous:
            parts.append(f"<{_stamp(end)}>")
        return "".join(parts)


class _Document(BaseModel):
    version: Literal["1.0"]
    lines: list[_Line]


def enhanced_lrc(raw: object) -> str:
    """Keep a complete transcription together. The provider's separate
    syncedLyrics may have different words, breaks and even line timings.
    """
    if not isinstance(raw, str):
        raise TypeError("Missing Lyricsfile")
    try:
        loader = _Loader(raw)
        try:
            document = _Document.model_validate(loader.get_single_data())
        finally:
            loader.dispose()
    except yaml.YAMLError:
        # YAML diagnostics include the source line, which may be private.
        raise ValueError("Invalid Lyricsfile YAML") from None
    if not any(line.words and line.text.strip() for line in document.lines):
        raise ValueError("Missing word timings")
    return "\n".join(line.lrc() for line in document.lines)

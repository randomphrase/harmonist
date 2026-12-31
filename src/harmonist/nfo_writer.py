"""Write what MusicBrainz says about an artist into an artist NFO (#981), and
a biography from the Wikipedia article it links to where the file has none
(#1018).

Only the elements a write is given change. Everything else in the file (the
elements Harmonist doesn't write, comments, attributes, the declaration and the
whitespace between them) is kept byte for byte, because the write edits the
text where those elements sit rather than re-serialising a parsed tree. A tree
would keep the same content but respell it: quotes, empty elements, character
references and indentation would all change, and every write would rewrite the
whole file.

That promise is checked rather than assumed. The new text is parsed and compared
with the old outside the changed elements before anything is written, and the
file is read back afterwards; if it doesn't hold what was meant, the original
goes back.
"""

from __future__ import annotations

import bisect
import codecs
import itertools
import logging
import os
import re
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET
from xml.parsers import expat
from xml.sax.saxutils import escape

log = logging.getLogger(__name__)

#: Every element a write may change, in the order Kodi writes them
#: (`xbmc/music/Artist.cpp`). A new element goes after the nearest one before
#: it in this order that the file has. All but the filled ones are the mapped
#: elements, MusicBrainz's to decide (`mapped`); no list of those is kept, since
#: nothing reads one: a write changes what it is given, and the self-check
#: holds everything else still.
ELEMENTS: tuple[str, ...] = (
    "name",
    "musicbrainzartistid",
    "sortname",
    "type",
    "gender",
    "disambiguation",
    "born",
    "formed",
    "biography",
    "died",
    "disbanded",
)

#: The elements Harmonist fills in only where the file has nothing (#1018):
#: never removed, and replaced only by an update a person applies, where the
#: file still holds Harmonist's own from a Wikidata item MusicBrainz no longer
#: links (#1074). Whether a file has something is `lacks`.
FILLED: tuple[str, ...] = ("biography",)

#: How each element a write may change is named on a page, and the address of
#: the artist's image (`Portrait`), which isn't one of `ELEMENTS`.
LABELS: dict[str, str] = {
    "name": "Name",
    "musicbrainzartistid": "MusicBrainz ID",
    "sortname": "Sort name",
    "type": "Type",
    "gender": "Gender",
    "disambiguation": "Disambiguation",
    "born": "Born",
    "formed": "Formed",
    "biography": "Biography",
    "died": "Died",
    "disbanded": "Disbanded",
    "thumb": "Image URL",
}

# Kodi's own MusicBrainz scraper puts a person's life span in born and died, and
# a group's in formed and disbanded, and gives any other type no dates.
_PEOPLE = frozenset({"Person", "Character"})
_GROUPS = frozenset({"Group", "Orchestra", "Choir"})

_MARKS = (
    # UTF-32 LE's mark begins with UTF-16 LE's, so the longer marks come first.
    (codecs.BOM_UTF32_LE, "utf-32-le"),
    (codecs.BOM_UTF32_BE, "utf-32-be"),
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
)
_DECLARED = re.compile(rb"""\s*<\?xml[^>]*?encoding\s*=\s*["']([A-Za-z][A-Za-z0-9._-]*)["']""")
_INDENT = "\n    "
_NEW_DOCUMENT = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<artist>{}\n</artist>\n'


class NfoWriteError(Exception):
    """The file can't be written as asked. Nothing was changed, or the original
    was put back."""


class NfoChangedError(NfoWriteError):
    """The file isn't what the change was worked out from any more."""


class NfoExistsError(NfoWriteError):
    """The folder an NFO was to be created in has one already."""


def mapped(artist: Mapping[str, Any]) -> dict[str, str | None]:
    """What MusicBrainz's `artist` says each element it decides should hold.

    None removes the element: a field MusicBrainz has no value for is removed,
    as an owned tag is. The dates go to the pair the type uses; for any other
    type, or none, the dates aren't MusicBrainz's to decide here, so they are
    left out and left alone, as is the pair a type doesn't use.
    """

    def value(found: object) -> str | None:
        return (str(found).strip() or None) if found is not None else None

    life = artist.get("life-span") or {}
    kind = value(artist.get("type"))
    fields = {
        "name": value(artist.get("name")),
        "musicbrainzartistid": value(artist.get("id")),
        "sortname": value(artist.get("sort-name")),
        "type": kind,
        "gender": value(artist.get("gender")),
        "disambiguation": value(artist.get("disambiguation")),
    }
    if kind in _PEOPLE:
        fields |= {"born": value(life.get("begin")), "died": value(life.get("end"))}
    elif kind in _GROUPS:
        fields |= {"formed": value(life.get("begin")), "disbanded": value(life.get("end"))}
    return fields


def plan(data: bytes, wanted: Mapping[str, str | None]) -> dict[str, tuple[str | None, str | None]]:
    """The fields that would change if the file `data` held `wanted`, as
    {field: (before, after)}, in the order the elements are written.

    Raises `NfoWriteError` when the file can't be written safely: when it
    repeats an element the write decides, or holds other elements inside one,
    since keeping one of them or flattening it would be a guess.
    """
    return changes(_values(_parse(data), wanted), wanted)


def changes(
    now: Mapping[str, str | None], wanted: Mapping[str, str | None]
) -> dict[str, tuple[str | None, str | None]]:
    """The fields that differ between what a file holds `now`, as `values`
    reads it, and `wanted`, as {field: (before, after)} in the order the
    elements are written. `plan`'s comparison, shared with the update an artist
    page shows (#1054), so the two can't disagree about what a write would do."""
    return {
        field: (now.get(field), wanted[field])
        for field in ELEMENTS
        if field in wanted and now.get(field) != wanted[field]
    }


def values(data: bytes, fields: Mapping[str, object]) -> dict[str, str | None]:
    """What the file `data` holds now in each of `fields`, None where absent.
    Raises `NfoWriteError` as `plan` does."""
    return _values(_parse(data), fields)


def lacks(data: bytes, field: str) -> bool:
    """Whether the file `data` has nothing in `field` for a filled element to
    fill (#1018): no such element, or one that is blank. Several, or one
    holding other elements, are something there, so filling never has to
    choose among them or flatten one. Raises `NfoWriteError` for a file that
    can't be read."""
    tree = _parse(data).tree
    found = tree.findall(field) if tree is not None else []
    return not found or (
        len(found) == 1 and not len(found[0]) and not "".join(found[0].itertext()).strip()
    )


@dataclass(frozen=True)
class Portrait:
    """A `<thumb>` for the artist's portrait, as it sits in a file (#1433),
    with enough to put it back exactly there. Not one of `ELEMENTS`: a file
    may have several, each with attributes, and MusicBrainz decides none."""

    #: How many of the artist's other elements, comments and instructions
    #: come before it. A count survives an edit elsewhere in the file.
    after: int
    #: Its text as written, and the whitespace before it.
    xml: str
    #: What it holds: an address, the name of a file beside the NFO, or "".
    address: str


def is_portrait(element: ET.Element) -> bool:
    """Whether an element is a `<thumb>` for the artist's portrait, as
    Navidrome's plugins judge it. Kodi's other kinds, such as a banner, aren't."""
    return element.tag == "thumb" and element.get("aspect", "") in ("", "thumb")


def portraits(data: bytes) -> tuple[Portrait, ...]:
    """The portraits the file `data` has, in order. Raises `NfoWriteError` for
    a file that can't be read."""
    return _portraits(_parse(data))


def only_portrait(data: bytes, address: str) -> tuple[Portrait, ...]:
    """The portraits `data` should have for `address` to be its image's, or
    with none, for it to give no address.

    One plain `<thumb>` in place of them all: of Navidrome's two plugins one
    reads the last `<thumb>` in the file whatever it's for, and the other the
    first for a portrait. So it goes after any that stays."""
    document = _parse(data)
    here = _portraits(document)
    if not address:
        return () if any(p.address for p in here) else here
    if document.root is None:
        raise NfoWriteError("the file has no artist in it")
    # The last `<thumb>` of either kind is where it goes.
    others, place, stays = 0, None, False
    for node, element in document.nodes:
        others += not is_portrait(element)
        if element.tag == "thumb":
            place = others, _space_before(document.text, node.start)
            stays = not is_portrait(element)
    if not stays and [p.address for p in here] == [address]:
        return here
    after, space = place or (_after_fields(document), _indent(document))
    return (Portrait(after, f"{space}<thumb>{escape(address)}</thumb>", address),)


def apply(
    data: bytes,
    wanted: Mapping[str, str | None],
    *,
    portraits: Sequence[Portrait] | None = None,
) -> bytes:
    """`data` with each of `wanted`'s elements holding its value, `portraits`
    in place of the ones it has where given, and nothing else changed. Checked
    before it is returned, so the bytes are safe to write.

    The portraits go first, since an Undo does this and a write adds its image
    last: their places are counted in the file the fields were already in."""
    if portraits is not None:
        data = _with_portraits(data, portraits)
    document = _parse(data)
    changes = {
        field: value
        for field, value in wanted.items()
        if _values(document, {field: None})[field] != value
    }
    if not changes:
        return data
    if document.root is None:
        body = "".join(
            f"{_INDENT}<{field}>{escape(value)}</{field}>"
            for field in ELEMENTS
            if (value := changes.get(field)) is not None
        )
        result = _NEW_DOCUMENT.format(body).encode("utf-8") if body else data
    else:
        result = _encode(document, _edit(document, changes))
    _check(data, result, changes)
    return result


def _encode(document: _Document, text: str) -> bytes:
    return document.mark + text.encode(document.codec, errors="xmlcharrefreplace")


def check_expected(path: Path, expected: bytes) -> None:
    """Refuse a stale snapshot, including an operation changing only a picture."""
    if _read(path) != expected:
        raise NfoChangedError(f"{path} changed since its changes were worked out")


def write(
    path: Path,
    *,
    expected: bytes,
    wanted: Mapping[str, str | None],
    portraits: Sequence[Portrait] | None = None,
) -> bytes:
    """Put `wanted`, and `portraits` where given, into the NFO at `path`, which
    must still hold `expected`.

    Returns what the file holds now. The file is replaced whole, through a
    temporary file beside it, so it is never half written, and read back after;
    a read-back that doesn't match puts `expected` back and raises. Raises
    `NfoChangedError` without writing when the file no longer holds `expected`.
    """
    result = apply(expected, wanted, portraits=portraits)
    if result == expected:
        return expected
    check_expected(path, expected)
    _replace(path, result)
    if _read(path) != result:
        _replace(path, expected)
        raise NfoWriteError(f"{path} read back differently after writing; the original is back")
    return result


def put_back(path: Path, *, expected: bytes, original: bytes) -> None:
    """Undo a `write` that left the NFO at `path` holding `expected`, because
    the image it went with couldn't be written (#1433). Raises
    `NfoChangedError` when the file has changed since."""
    check_expected(path, expected)
    _replace(path, original)


def create(path: Path, wanted: Mapping[str, str | None]) -> bytes:
    """Create the NFO at `path` holding `wanted`, and return what it holds
    (#1181). Raises `NfoExistsError` when its folder has an artist.nfo, in any
    spelling: on a case-sensitive disk `Artist.NFO` is another file, and would
    be a second NFO in one folder.

    The name is claimed first with an empty file, which only one writer can
    create, and the content then replaces it whole. So nothing that appeared
    meanwhile is overwritten, and a reader, or a crash between the two, finds
    an empty NFO, which is one waiting to be identified, never half of one. A
    failure takes the empty claim away again, and nothing else: a file with
    anything in it by then is another program's."""
    data = apply(b"", wanted)
    try:
        with os.scandir(path.parent) as entries:
            found = next((e.name for e in entries if e.name.lower() == path.name.lower()), None)
        if found is not None:
            raise NfoExistsError(f"{path.parent / found} is there already")
        path.open("xb").close()
    except FileExistsError as exc:
        raise NfoExistsError(f"{path} is there already") from exc
    except OSError as exc:
        raise NfoWriteError(f"Could not create {path}: {exc.strerror}") from exc
    try:
        _replace(path, data)
    except NfoWriteError:
        try:
            if path.stat().st_size == 0:
                path.unlink()
        except FileNotFoundError:
            pass  # Already gone, which is all this wanted.
        except OSError:
            # The failure being raised is what the user is told. What's left is
            # a file of ours they'd have to be told about too, so it's logged.
            log.exception("could not remove %s after failing to create it", path)
        raise
    if _read(path) != data:
        raise NfoWriteError(f"{path} read back differently after it was created")
    return data


@dataclass(frozen=True)
class _Element:
    tag: str
    start: int
    end: int
    open_end: int
    #: Where the text between the tags sits; None for an empty-element tag.
    content: tuple[int, int] | None


@dataclass(frozen=True)
class _Document:
    mark: bytes
    codec: str
    text: str
    root: _Element | None
    #: Everything directly inside the root, comments and instructions too:
    #: where each sits, and what it parsed as.
    nodes: tuple[tuple[_Element, ET.Element], ...]
    tree: ET.Element | None

    @property
    def children(self) -> tuple[_Element, ...]:
        return tuple(node for node, _element in self.nodes if node.tag)


def _parse(data: bytes) -> _Document:
    mark, codec, text = _decode(data)
    if not text.strip():
        return _Document(mark, codec, text, None, (), None)
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
        raise NfoWriteError("DTD and entity declarations are not supported")
    encoded = text.encode("utf-8")
    try:
        root, nodes = _locate(encoded)
        tree = ET.fromstring(
            encoded,
            parser=ET.XMLParser(
                target=ET.TreeBuilder(insert_comments=True, insert_pis=True), encoding="utf-8"
            ),
        )
    except (expat.ExpatError, ET.ParseError) as exc:
        raise NfoWriteError(f"invalid artist XML ({exc})") from exc
    if root.tag != "artist":
        raise NfoWriteError("expected an <artist> root")
    position = _characters(text, encoded)
    return _Document(
        mark,
        codec,
        text,
        _rebase(root, position),
        tuple(
            (_rebase(node, position), element) for node, element in zip(nodes, tree, strict=True)
        ),
        tree,
    )


def _decode(data: bytes) -> tuple[bytes, str, str]:
    """The byte-order mark, the encoding and the text of `data`."""
    mark, codec = b"", "utf-8"
    for candidate, name in _MARKS:
        if data.startswith(candidate):
            mark, codec = candidate, name
            break
    else:
        if data.startswith(b"<\0?\0"):
            codec = "utf-16-le"
        elif data.startswith(b"\0<\0?"):
            codec = "utf-16-be"
        elif declared := _DECLARED.match(data):
            try:
                codec = codecs.lookup(declared.group(1).decode("ascii")).name
            except LookupError as exc:
                raise NfoWriteError(f"unknown encoding {declared.group(1)!r}") from exc
    try:
        return mark, codec, data[len(mark) :].decode(codec)
    except UnicodeDecodeError as exc:
        raise NfoWriteError(f"not valid {codec}") from exc


def _locate(encoded: bytes) -> tuple[_Element, list[_Element]]:
    """Where the root and everything directly inside it sit, in bytes. A comment
    or an instruction has no tag."""
    parser = expat.ParserCreate(encoding="UTF-8")
    stack: list[tuple[str, int]] = []
    found: list[_Element] = []
    nodes: list[_Element] = []

    def untagged(close: bytes) -> None:
        if len(stack) == 1:
            begin = parser.CurrentByteIndex
            end = encoded.index(close, begin) + len(close)
            nodes.append(_Element("", begin, end, end, None))

    def start(name: str, _attributes: object) -> None:
        stack.append((name, parser.CurrentByteIndex))

    def end(name: str) -> None:
        tag, begin = stack.pop()
        at = parser.CurrentByteIndex
        open_end = _tag_end(encoded, begin)
        if encoded[open_end - 2 : open_end] == b"/>":
            element = _Element(tag, begin, open_end, open_end, None)
        else:
            element = _Element(tag, begin, encoded.index(b">", at) + 1, open_end, (open_end, at))
        if not stack:
            found.append(element)
        elif len(stack) == 1:
            nodes.append(element)

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CommentHandler = lambda _text: untagged(b"-->")
    parser.ProcessingInstructionHandler = lambda _target, _text: untagged(b"?>")
    parser.Parse(encoded, True)
    return found[0], nodes


def _tag_end(encoded: bytes, begin: int) -> int:
    """Just past the `>` closing the tag that starts at `begin`, skipping any
    `>` inside a quoted attribute value."""
    quote = 0
    for index in range(begin, len(encoded)):
        byte = encoded[index]
        if quote:
            if byte == quote:
                quote = 0
        elif byte in b"\"'":
            quote = byte
        elif byte == ord(">"):
            return index + 1
    raise NfoWriteError("unterminated tag")


def _characters(text: str, encoded: bytes) -> Callable[[int], int]:
    """A function from a byte offset in `encoded` to a character offset in `text`:
    the number of characters that end at or before it."""
    if len(text) == len(encoded):
        return lambda offset: offset
    ends = list(itertools.accumulate(len(character.encode("utf-8")) for character in text))
    return lambda offset: bisect.bisect_right(ends, offset)


def _rebase(element: _Element, position: Callable[[int], int]) -> _Element:
    return _Element(
        element.tag,
        position(element.start),
        position(element.end),
        position(element.open_end),
        (position(element.content[0]), position(element.content[1])) if element.content else None,
    )


def _values(document: _Document, fields: Mapping[str, object]) -> dict[str, str | None]:
    if document.tree is None:
        return dict.fromkeys(fields)
    out: dict[str, str | None] = {}
    for field in fields:
        found = document.tree.findall(field)
        if len(found) > 1:
            raise NfoWriteError(f"the file has more than one <{field}>")
        if found and len(found[0]):
            raise NfoWriteError(f"<{field}> holds other elements")
        out[field] = ("".join(found[0].itertext()).strip() or None) if found else None
    return out


def _portraits(document: _Document) -> tuple[Portrait, ...]:
    found: list[Portrait] = []
    for index, (node, element) in enumerate(document.nodes):
        if is_portrait(element):
            space = _space_before(document.text, node.start)
            xml = document.text[node.start - len(space) : node.end]
            address = "".join(element.itertext()).strip()
            found.append(Portrait(index - len(found), xml, address))
    return tuple(found)


def _space_before(text: str, start: int) -> str:
    before = text[:start]
    return before[len(before.rstrip(" \t\r\n")) :]


def _after_fields(document: _Document) -> int:
    """How many nodes come before a `<thumb>` in a file without one: Kodi
    writes it after every field Harmonist does, so it follows the last of those
    the file has in that order."""
    places = {node.tag: count for count, (node, _) in enumerate(document.nodes, 1) if node.tag}
    return next((places[field] for field in reversed(ELEMENTS) if field in places), 0)


def _with_portraits(data: bytes, wanted: Sequence[Portrait]) -> bytes:
    """`data` with `wanted` as its portraits, and nothing else changed. Refused
    where what makes way couldn't be put back exactly, as with text beside it:
    an Undo would then lose something."""
    document = _parse(data)
    here = _portraits(document)
    if list(wanted) == list(here):
        return data
    if document.root is None or document.root.content is None:
        raise NfoWriteError("the file has no artist in it")
    result = _encode(document, _swap_portraits(document, here, wanted))
    now = _parse(result)
    if (
        now.root is None
        or [p.xml.strip() for p in _portraits(now)] != [p.xml.strip() for p in wanted]
        or _swap_portraits(now, _portraits(now), here) != document.text
    ):
        raise NfoWriteError("the file's <thumb> couldn't be changed and put back as it is")
    _check(data, result, {}, portraits=True)
    return result


def _swap_portraits(
    document: _Document, here: Sequence[Portrait], wanted: Sequence[Portrait]
) -> str:
    """The text with its portraits, `here`, cut out and `wanted` put in."""
    assert document.root is not None
    thumbs = [node for node, element in document.nodes if is_portrait(element)]
    edits = [
        (node.end - len(portrait.xml), node.end, "")
        for node, portrait in zip(thumbs, here, strict=True)
    ]
    # Each goes right after the node it followed, or the last there is now.
    ends = [document.root.open_end]
    ends += [node.end for node, element in document.nodes if not is_portrait(element)]
    edits += [
        (at, at, portrait.xml)
        for portrait in wanted
        for at in (ends[min(portrait.after, len(ends) - 1)],)
    ]
    return _splice(document.text, edits)


def _edit(document: _Document, changes: Mapping[str, str | None]) -> str:
    """The text with each changed element replaced, removed or added."""
    assert document.root is not None
    text = document.text
    by_tag = {child.tag: child for child in document.children}
    edits: list[tuple[int, int, str]] = []
    additions: dict[int, list[str]] = {}
    for field in ELEMENTS:
        if field not in changes:
            continue
        value = changes[field]
        element = by_tag.get(field)
        if element is not None and value is None:
            # The element and the line it was on, so no blank line is left.
            start = element.start
            while start and text[start - 1] in " \t":
                start -= 1
            if start and text[start - 1] == "\n":
                start -= 1
                if start and text[start - 1] == "\r":
                    start -= 1
            edits.append((start, element.end, ""))
        elif element is not None and value is not None:
            if element.content is None:
                opening = text[element.start : element.open_end - 2].rstrip()
                edits.append(
                    (element.start, element.end, f"{opening}>{escape(value)}</{element.tag}>")
                )
            else:
                edits.append((*element.content, escape(value)))
        elif value is not None:
            anchor = next(
                (
                    by_tag[earlier].end
                    for earlier in reversed(ELEMENTS[: ELEMENTS.index(field)])
                    if earlier in by_tag and changes.get(earlier, "") is not None
                ),
                None,
            )
            additions.setdefault(-1 if anchor is None else anchor, []).append(
                f"{_indent(document)}<{field}>{escape(value)}</{field}>"
            )
    root = document.root
    if additions.get(-1):
        added = "".join(additions.pop(-1))
        if root.content is None:
            opening = text[root.start : root.open_end - 2].rstrip()
            edits.append((root.start, root.end, f"{opening}>{added}\n</{root.tag}>"))
        elif not document.children and not text[slice(*root.content)].strip():
            edits.append((*root.content, f"{added}\n"))
        else:
            edits.append((root.open_end, root.open_end, added))
    edits.extend((at, at, "".join(lines)) for at, lines in additions.items())
    return _splice(text, edits)


def _splice(text: str, edits: Sequence[tuple[int, int, str]]) -> str:
    """`text` with each (start, end, replacement) of `edits` made."""
    pieces: list[str] = []
    position = 0
    for start, end, replacement in sorted(edits, key=lambda edit: (edit[0], edit[1])):
        if start < position:
            raise NfoWriteError("overlapping changes")
        pieces += [text[position:start], replacement]
        position = end
    pieces.append(text[position:])
    return "".join(pieces)


def _indent(document: _Document) -> str:
    """The line break and indentation before the root's first element."""
    root = document.root
    if root is None or root.content is None or not document.children:
        return _INDENT
    before = document.text[root.open_end : document.children[0].start]
    return before if before.strip() == "" and "\n" in before else _INDENT


def _check(
    before: bytes, after: bytes, changes: Mapping[str, str | None], *, portraits: bool = False
) -> None:
    """Refuse `after` unless it differs from `before` only in the changed
    elements: every other element, comment and attribute as it was, nothing
    outside the root moved, and each change holding what it should. With
    `portraits`, those are what the write was given.

    "Every other" includes elements a write may change but this one wasn't
    given: a biography the file already has is the file's (#1018), and a mapped
    element that already agrees with MusicBrainz has no business moving."""
    old, new = _parse(before), _parse(after)
    if new.tree is None:
        raise NfoWriteError("the written file would be empty")
    if old.root is not None and old.tree is not None:
        assert new.root is not None
        if (
            old.text[: old.root.start] != new.text[: new.root.start]
            or old.text[old.root.end :] != new.text[new.root.end :]
            or old.tree.attrib != new.tree.attrib
            or _kept(old.tree, changes, portraits) != _kept(new.tree, changes, portraits)
        ):
            raise NfoWriteError("the write would have changed fields it wasn't given")
    if _values(new, changes) != dict(changes):
        raise NfoWriteError("the write would not have held the values it was meant to")


def _kept(
    root: ET.Element, changes: Mapping[str, object], portraits: bool = False
) -> tuple[object, ...]:
    """Everything in the file a write given `changes` must leave as it was."""
    return (
        (root.text or "").strip(),
        tuple(
            _signature(child)
            for child in root
            if child.tag not in changes and not (portraits and is_portrait(child))
        ),
    )


def _signature(element: ET.Element) -> tuple[object, ...]:
    return (
        str(element.tag),
        tuple(sorted(element.attrib.items())),
        element.text,
        tuple(_signature(child) for child in element),
        (element.tail or "").strip(),
    )


def _read(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise NfoWriteError(f"Could not read {path}: {exc.strerror}") from exc


_TEMPORARY_SUFFIX = ".tmp"


#: The temporary files writes go through: an NFO's, and the picture's beside
#: it (#1020).
_TEMPORARIES = frozenset(
    name + _TEMPORARY_SUFFIX for name in ("artist.nfo", "artist.jpg", "artist.png")
)


def is_temporary(path: Path) -> bool:
    """Whether `path` is the file a write goes through on its way to an NFO,
    or to the picture beside one."""
    return path.name.lower() in _TEMPORARIES


def temporary_for(path: Path) -> Path:
    """The file a write to `path` goes through, beside it."""
    return path.with_name(path.name + _TEMPORARY_SUFFIX)


def _replace(path: Path, data: bytes) -> None:
    """Replace `path` with `data` through a temporary file beside it, keeping
    its permissions: another program, a media server perhaps, reads it too."""
    temporary = temporary_for(path)
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        with open(temporary, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        raise NfoWriteError(f"Could not write {path}: {exc.strerror}") from exc

"""Library membership used by conditional title spelling (#722).

Scans supply identities from tags; sidecar writes update confirmed matches;
MusicBrainz reads supply the latest group of each release. Nothing is persisted
and nothing here fetches. Each tagging takes an immutable snapshot so its files
all receive the same spelling even if the library changes during the write.
"""

from __future__ import annotations

import threading
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import activity_store
from .models import Album, Release, Sidecar
from .transforms import TaggingChoices

Membership = frozenset[tuple[str, str]]
ChangeReader = Callable[[Membership, Membership], None]
_lock = threading.Lock()
_observed_groups: dict[str, str | None] = {}
_generation = 0
_on_change: ChangeReader | None = None


@dataclass(frozen=True)
class Titles:
    # Sidecar writes update paths and folder counts under the title lock.
    # Plans share the scan's membership until the live release IDs change.
    # Rechecks use only IDs with an Album in the published snapshot.
    paths: dict[Path, str] = field(default_factory=dict)
    folders: Counter[str] = field(default_factory=Counter)
    published_ids: frozenset[str] = frozenset()
    tag_groups: dict[str, str | None] = field(default_factory=dict)
    members: Membership = frozenset()
    live_members: Membership | None = None
    generation: int = 0

    def refreshed(self) -> Titles:
        # Each observed group is a single dict lookup. Check for intervening
        # observations at publication, without copying the entire release cache.
        with _lock:
            generation = _generation
        members = _membership(self.published_ids, self.tag_groups)
        return replace(self, generation=generation, members=members, live_members=members)

    def report_changes(self, previous: Titles) -> None:
        _changed(previous.members, self.members)


_current = Titles()


def configure(on_change: ChangeReader | None) -> None:
    """Start a library's lifetime; callbacks run outside the index lock."""
    global _on_change, _current, _generation
    with _lock:
        _observed_groups.clear()
        _generation += 1
        _current = Titles()
        _on_change = on_change


def _membership(ids: Iterable[str], tag_groups: dict[str, str | None]) -> Membership:
    return frozenset(
        (mbid, group) for mbid in ids if (group := _observed_groups.get(mbid, tag_groups.get(mbid)))
    )


def _has_siblings(members: Membership, affected: set[str]) -> bool:
    # Each pair occurs once, so a second occurrence of the group is a
    # distinct release. No need to index every unaffected group.
    seen = set()
    for _, group in members:
        if group in affected:
            if group in seen:
                return True
            seen.add(group)
    return False


def _changed(before: Membership, after: Membership) -> None:
    # A singleton appearing cannot change any existing title. In particular,
    # loading a cold cache must not launch one recheck per release.
    callback = _on_change
    if callback is None or before == after:
        return
    affected = {group for _, group in before ^ after}
    if _has_siblings(before, affected) or _has_siblings(after, affected):
        callback(before, after)


def prepare(albums: Iterable[Album]) -> Titles:
    """Resolve tags and membership without excluding title readers."""
    paths: dict[Path, str] = {}
    groups: dict[str, str | None] = {}
    for album in albums:
        tagged = album.tagged_release_group
        if tagged:
            release, group = tagged
            if groups.setdefault(release, group) != group:
                groups[release] = None  # conflicting tags give no answer
        mbid = album.sidecar.mb_release_id if album.sidecar else tagged[0] if tagged else None
        if mbid:
            for path in album.folders:
                paths[path] = mbid
    folders = Counter(paths.values())
    return Titles(
        paths=paths, folders=folders, published_ids=frozenset(folders), tag_groups=groups
    ).refreshed()


def publish(titles: Titles) -> Titles | None:
    """Swap if the MusicBrainz evidence still holds. Report changes after unlocking."""
    global _current
    with _lock:
        if titles.generation != _generation:
            return None
        previous, _current = _current, titles
        return previous


def reset_from(albums: Iterable[Album]) -> None:
    """Replace membership after a complete or partial scan publishes its albums."""
    titles = prepare(albums)
    while (previous := publish(titles)) is None:
        titles = titles.refreshed()
    titles.report_changes(previous)


def upsert(path: Path, sidecar: Sidecar | None) -> None:
    """Follow confirmed identity changes at the existing sidecar index hook."""
    global _current
    mbid = sidecar.mb_release_id if sidecar else None
    with _lock:
        old = _current.paths.get(path)
        if old == mbid:
            return
        folders = _current.folders
        if old:
            del _current.paths[path]
            folders[old] -= 1
            if not folders[old]:
                del folders[old]
        if mbid:
            _current.paths[path] = mbid
            folders[mbid] += 1
        # Rebuild once on the next read, even after several sidecar writes.
        if (old and old not in folders) or (mbid and folders[mbid] == 1):
            _current = replace(_current, live_members=None)
    # Writes need the new identity immediately. Rechecks wait for publication
    # of the next scan so they also reach the newly added/rematched Album.


def observe(release: Release, *, generation: int | None = None) -> None:
    """Prefer MusicBrainz's current group to a group's older spelling in tags."""
    observe_many((release,), generation=generation)


def observe_many(releases: Iterable[Release], *, generation: int | None = None) -> None:
    """Publish one transition for a batch of cached answers, including corrections."""
    global _current, _generation
    answers: dict[str, str | None] = {}
    for release in releases:
        group = (release.get("release-group") or {}).get("id")
        answers[str(release["id"])] = str(group) if group else None
    if not answers:
        return
    with _lock:
        # Check under the same lock that installs the new library. A read
        # already in flight may still return to its original caller.
        if generation is not None and generation != activity_store.generation():
            return
        changes: set[tuple[str, str]] = set()
        for mbid, group in answers.items():
            if mbid in _observed_groups and _observed_groups[mbid] == group:
                continue
            old = _observed_groups.get(mbid, _current.tag_groups.get(mbid))
            # Even agreement with today's tags supersedes a concurrent scan's
            # potentially different tags. An absent group is also evidence.
            _observed_groups[mbid] = group
            _generation += 1
            if old != group:
                # One final answer per ID. Remove its previous pair, if any,
                # and add the new one in a single symmetric difference.
                if old:
                    changes.add((mbid, old))
                if group:
                    changes.add((mbid, group))
        if not changes:
            return
        before = _current.members
        published = {pair for pair in changes if pair[0] in _current.published_ids}
        after = before ^ published if published else before
        live = _current.live_members
        if live is not None:
            pending = {pair for pair in changes if pair[0] in _current.folders}
            if live is before and pending == published:
                live = after
            elif pending:
                live = live ^ pending
        _current = replace(_current, members=after, live_members=live, generation=_generation)
    if published:
        _changed(before, after)


def choices(settings: TaggingChoices, *, excluding: Iterable[Path] = ()) -> TaggingChoices:
    """Freeze membership for a plan; exclude the album being (re)matched.

    The release in the plan supplies its own membership. Excluding only this
    album's paths keeps other copies visible without counting its old match as
    another release alongside the new one.
    """
    global _current
    excluded = set(excluding)
    removed: Membership = frozenset()
    with _lock:
        members = _current.live_members
        if members is None:
            members = _membership(_current.folders, _current.tag_groups)
            _current = replace(_current, live_members=members)
        if excluded:
            # A release disappears only when all its folders are excluded.
            counts = Counter(mbid for path in excluded if (mbid := _current.paths.get(path)))
            absent = (mbid for mbid, n in counts.items() if n == _current.folders[mbid])
            removed = _membership(absent, _current.tag_groups)
    if removed:
        members = members - removed
    return replace(settings, library_releases=members)

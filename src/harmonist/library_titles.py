"""Library membership used by conditional title spelling (#722).

Scans supply identities from tags; sidecar writes update confirmed matches;
MusicBrainz reads supply the latest group of each release. Nothing is persisted
and nothing here fetches. Each tagging takes an immutable snapshot so its files
all receive the same spelling even if the library changes during the write.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path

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
    # Sidecar writes update paths immediately. Rechecks only see the paths
    # that already have an Album in the published snapshot.
    paths: dict[Path, str] = field(default_factory=dict)
    published_paths: dict[Path, str] = field(default_factory=dict)
    tag_groups: dict[str, str | None] = field(default_factory=dict)
    members: Membership = frozenset()
    generation: int = 0

    def refreshed(self) -> Titles:
        # Each observed group is a single dict lookup. Check for intervening
        # observations at publication, without copying the entire release cache.
        with _lock:
            generation = _generation
        return replace(
            self, generation=generation, members=_membership(self.paths, self.tag_groups)
        )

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


def _membership(
    paths: dict[Path, str], tag_groups: dict[str, str | None], excluding: Iterable[Path] = ()
) -> Membership:
    excluded = set(excluding)
    return frozenset(
        (mbid, group)
        for path, mbid in paths.items()
        if path not in excluded
        if (group := _observed_groups.get(mbid, tag_groups.get(mbid)))
    )


def _multiple(members: Membership) -> frozenset[str]:
    groups: dict[str, set[str]] = {}
    for mbid, group in members:
        groups.setdefault(group, set()).add(mbid)
    return frozenset(group for group, releases in groups.items() if len(releases) > 1)


def _changed(before: Membership, after: Membership) -> None:
    # A singleton appearing cannot change any existing title. In particular,
    # loading a cold cache must not launch one recheck per release.
    callback = _on_change
    if callback is None or before == after:
        return
    affected = {group for _, group in before ^ after}
    if affected & (_multiple(before) | _multiple(after)):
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
    return Titles(paths, paths.copy(), groups).refreshed()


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
    with _lock:
        if sidecar is not None and sidecar.mb_release_id:
            _current.paths[path] = sidecar.mb_release_id
        else:
            _current.paths.pop(path, None)
    # Writes need the new identity immediately. Rechecks wait for publication
    # of the next scan so they also reach the newly added/rematched Album.


def observe(release: Release) -> None:
    """Prefer MusicBrainz's current group to a group's older spelling in tags."""
    global _current, _generation
    mbid = str(release["id"])
    group = (release.get("release-group") or {}).get("id")
    with _lock:
        if mbid in _observed_groups and _observed_groups[mbid] == group:
            return
        before = _current.members
        _observed_groups[mbid] = str(group) if group else None
        _generation += 1
        # Only recheck albums the scanner has already published. A sidecar
        # write can precede that scan; reset_from will recheck its new album.
        after = _membership(_current.published_paths, _current.tag_groups)
        _current = replace(_current, members=after, generation=_generation)
    _changed(before, after)


def choices(settings: TaggingChoices, *, excluding: Iterable[Path] = ()) -> TaggingChoices:
    """Freeze membership for a plan; exclude the album being (re)matched.

    The release in the plan supplies its own membership. Excluding only this
    album's paths keeps other copies visible without counting its old match as
    another release alongside the new one.
    """
    with _lock:
        return replace(
            settings, library_releases=_membership(_current.paths, _current.tag_groups, excluding)
        )

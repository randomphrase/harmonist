"""Finish Ignore cleanup inside an already accepted synchronous file write.

Application workers join their owner's async store. Standalone writers use the
same database synchronously. A cleanup failure is a separate Activity outcome:
it must neither erase the successful file write nor pretend the bookmark cleared.
The caller retains its reservation and action scope through this completion.
"""

from . import activity, activity_store, background


def album_written(album_id: str, requested_id: str, label: str) -> None:
    """Clear both identities after a merge, in one database operation."""
    aliases = (requested_id,) if requested_id != album_id else ()
    try:
        if (jobs := background.current()) is not None:
            jobs.sync(lambda: jobs.store.unignore_update(album_id, *aliases), completing=True)
        else:
            activity_store.unignore_update(album_id, *aliases)
    except activity_store.StoreUnavailableError:
        # The store logged the traceback. Keep the file write's success and
        # record this distinct failure under the same action and live identity.
        activity.record(
            "Tags written, but Ignore could not be cleared — try Unignore again",
            activity_store.Level.ERROR,
            album_id=album_id,
            album_label=label,
        )


def artist_written(mbid: str, key: str, label: str) -> None:
    """Clear the bookmark against the answer whose update was just applied."""
    try:
        if (jobs := background.current()) is not None:
            jobs.sync(lambda: jobs.store.unignore_artist_update(mbid), completing=True)
        else:
            activity_store.unignore_artist_update(mbid)
    except activity_store.StoreUnavailableError:
        activity.record(
            "Artist NFO updated, but Ignore could not be cleared — try Unignore again",
            activity_store.Level.ERROR,
            artist_id=key,
            artist_label=label,
        )

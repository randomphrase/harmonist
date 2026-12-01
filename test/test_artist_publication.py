"""Artist results are published against current provider and local evidence."""

import asyncio
import threading

import pytest

from harmonist import activity_store, artist_fill, artist_updates, mb_lookup, wikimedia
from harmonist.web import artist_work, main
from test.test_artist_biography_updates import (
    BIOGRAPHY,
    LINKED,
    RELINKED,
    SAINT,
    artist_client,
    carol,
    identify,
    linked,
)
from test.test_artist_identify import CAROL, CAROL_MB

__all__ = ["artist_client", "carol", "identify", "linked"]


@pytest.mark.parametrize("new_item,old_fails", [(True, False), (False, False), (False, True)])
def test_older_biography_cannot_replace_a_newer_read(linked, monkeypatch, new_item, old_fails):
    client, _path, _file_key, _lookup, _biography = linked
    runner = client.app.state.scan_runner
    runner.refresh_now()
    monkeypatch.setattr(runner, "is_engaged", lambda: True)
    newer = RELINKED if new_item else LINKED

    async def run():
        work = artist_work.ArtistWork()
        started, release = asyncio.Event(), asyncio.Event()
        answers = iter((LINKED, newer))
        calls = 0

        async def read(_mbid):
            return dict(next(answers))

        async def biography(_item, **_kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                started.set()
                await release.wait()
                if old_fails:
                    raise wikimedia.WikimediaError("old lookup failed")
                return BIOGRAPHY
            return SAINT

        monkeypatch.setattr(mb_lookup, "fetch_artist_async", read)
        monkeypatch.setattr(wikimedia, "biography", biography)

        async def observe():
            return await main._observe_artist(
                work,
                CAROL,
                runner,
                asking=main._asking(client.app.state.cfg),
                deadline=asyncio.get_running_loop().time() + 10,
                ask=True,
            )

        old = asyncio.create_task(observe())
        try:
            await asyncio.wait_for(started.wait(), 5)
            await asyncio.wait_for(observe(), 5)
            current = activity_store.cached_artist(CAROL)
            assert artist_fill.found(current).text == SAINT.text
            release.set()
            _answer, _filled, news = await asyncio.wait_for(old, 5)
            current = activity_store.cached_artist(CAROL)
            assert current.payload == newer
            found = artist_fill.found(current)
            assert found is not None, current.biography
            assert found.text == SAINT.text
            assert news is None
            assert calls == 2
        finally:
            release.set()
            await asyncio.gather(old, return_exceptions=True)
            await work.close()

    asyncio.run(run())


@pytest.mark.parametrize("caught_up", [True, False])
def test_scan_overtaking_provenance_retries_only_the_local_judgement(carol, monkeypatch, caught_up):
    client, path, _file_key, _lookup = carol
    runner = client.app.state.scan_runner
    runner.refresh_now()
    monkeypatch.setattr(runner, "is_engaged", lambda: True)
    original = main._baseline

    async def run():
        work = artist_work.ArtistWork()
        entered = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        baselines = calls = 0

        def baseline(*args):
            nonlocal baselines
            result = original(*args)
            baselines += 1
            if baselines == 2:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(5), "publication did not release the provenance read"
            return result

        async def read(_mbid):
            nonlocal calls
            calls += 1
            return {**CAROL_MB, "name": "Caroline"}

        monkeypatch.setattr(main, "_baseline", baseline)
        monkeypatch.setattr(mb_lookup, "fetch_artist_async", read)

        def edit_and_publish():
            old, new = (
                ("<name>Carol</name>", "<name>Caroline</name>")
                if caught_up
                else ("<style>Kept</style>", "<style>Changed</style>")
            )
            path.write_text(path.read_text().replace(old, new))
            runner.refresh_now()

        pending = asyncio.create_task(
            main._shared_artist_read(
                work,
                CAROL,
                runner,
                due=None,
                announce=False,
                asking=main._asking(client.app.state.cfg),
            )
        )
        try:
            await asyncio.wait_for(entered.wait(), 5)
            await asyncio.to_thread(edit_and_publish)
            release.set()
            news = await asyncio.wait_for(pending, 5)
            assert (news is None) == caught_up
            assert baselines == 3
            assert calls == 1
            assert (
                await main._shared_artist_read(
                    work,
                    CAROL,
                    runner,
                    due=None,
                    announce=False,
                    asking=main._asking(client.app.state.cfg),
                )
                is None
            )
            assert calls == 2
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)
            await work.close()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["caught-up", "removed", "reidentified"])
def test_artist_read_revalidates_local_evidence(carol, monkeypatch, change):
    client, path, _file_key, _lookup = carol
    runner = client.app.state.scan_runner
    runner.refresh_now()
    monkeypatch.setattr(runner, "is_engaged", lambda: True)
    answer = {**CAROL_MB, "name": "Caroline"}

    async def run():
        work = artist_work.ArtistWork()
        started, release = asyncio.Event(), asyncio.Event()
        calls = 0

        async def read(_mbid):
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return answer

        monkeypatch.setattr(mb_lookup, "fetch_artist_async", read)
        pending = asyncio.create_task(
            main._shared_artist_read(
                work,
                CAROL,
                runner,
                due=None,
                announce=False,
                asking=main._asking(client.app.state.cfg),
            )
        )

        def edit_and_publish():
            if change == "removed":
                path.unlink()
            elif change == "reidentified":
                path.write_text(
                    path.read_text().replace(CAROL, "88888888-8888-4888-8888-888888888888")
                )
            else:
                path.write_text(
                    path.read_text().replace("<name>Carol</name>", "<name>Caroline</name>")
                )
            runner.refresh_now()

        try:
            await asyncio.wait_for(started.wait(), 5)
            await asyncio.to_thread(edit_and_publish)
            release.set()
            news = await asyncio.wait_for(pending, 5)
            current = runner.nfo_inventory().by_key.get(CAROL, ())
            assert all(
                artist_updates.for_profile(
                    p,
                    activity_store.cached_artist(CAROL),
                    credited=lambda _text: None,
                )
                is None
                for p in current
            )
            assert news is None
            assert calls == 1
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)
            await work.close()

    asyncio.run(run())

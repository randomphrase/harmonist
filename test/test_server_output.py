"""Server output and pre-route PAM failures must leave the application loop free."""

import asyncio
import logging
import threading
from functools import partial
from io import StringIO

import httpx
import pytest

from harmonist import activity, activity_store, background, config
from harmonist.web import main, tailscale_pam
from harmonist.web.server_output import ServerOutput
from test.pam_signer import HOST, SUBJECT, Signer, serve_keys
from test.test_async_recording import HeldIO
from test.test_security import _full_cfg


def test_held_stdout_preserves_traceback_and_durable_activity(tmp_path, monkeypatch):
    app = main.create_app(_full_cfg(tmp_path))
    jobs = app.state.scan_runner.jobs
    logger = logging.getLogger("harmonist")
    handler = next(h for h in logger.handlers if isinstance(h, ServerOutput))

    async def run():
        jobs.attach_loop()
        lines: list[str] = []
        held = HeldIO(lines.append)

        class Sink(StringIO):
            def write(self, line):
                if "held message" in line:
                    held(line)
                else:
                    lines.append(line)
                return len(line)

        monkeypatch.setattr(handler, "stream", Sink())
        try:
            with activity_store.action() as action:
                await activity.record_async(jobs.store.events, "held message")
                await held.reached()
                try:
                    raise ValueError("exception detail")
                except ValueError:
                    await activity.log_async(
                        jobs.store.events,
                        partial(logger.exception, "refresh failed", extra={"album_id": "album"}),
                    )
                await activity.record_async(jobs.store.events, "last message")
            events = activity.recent(3)
            assert [e.message for e in events] == ["last message", "refresh failed", "held message"]
            assert events[1].album_id == "album"
            assert all(e.action_id == action for e in events)
        finally:
            held.release.set()
            await jobs.close()
        await handler.drain()
        output = "".join(lines)
        assert output.count("refresh failed") == 1
        assert (
            output.index("held message")
            < output.index("refresh failed")
            < output.index("last message")
        )
        assert (
            "Traceback (most recent call last)" in output
            and "ValueError: exception detail" in output
        )

    asyncio.run(run())


def test_full_stdout_drops_only_server_copies_and_drains_in_order(tmp_path, monkeypatch, caplog):
    activity_store.init(tmp_path / "activity.db")
    activity.install_log_handler()
    jobs = background.Jobs()
    logger = logging.getLogger("harmonist")

    async def run():
        lines: list[str] = []
        held = HeldIO(lines.append)

        class Sink(StringIO):
            def write(self, line):
                held(line)
                return len(line)

        output = ServerOutput(Sink(), capacity=2)
        other = [h for h in logger.handlers if not isinstance(h, ServerOutput)]
        monkeypatch.setattr(logger, "handlers", [output, *other])
        monkeypatch.setattr(logger, "propagate", False)
        caplog.set_level(logging.INFO, logger="harmonist")
        joining = asyncio.Event()
        try:
            logger.info("writing")
            await held.reached()
            logger.info("first pending")
            logger.info("second pending")
            await activity.record_async(jobs.store.events, "durable")
            await activity.log_async(jobs.store.events, partial(logger.warning, "mirrored"))
            assert [e.message for e in activity.recent()] == ["mirrored", "durable"]

            writer = output._thread
            join = writer.join
            loop = asyncio.get_running_loop()

            def observed_join(timeout):
                loop.call_soon_threadsafe(joining.set)
                join(timeout)

            monkeypatch.setattr(writer, "join", observed_join)
            shutdown = asyncio.create_task(output.drain())
            await asyncio.wait_for(joining.wait(), 2)
            assert not shutdown.done()
            held.release.set()
            await shutdown
            assert not writer.is_alive()
            assert lines == [
                "writing\n",
                "first pending\n",
                "second pending\n",
                "Dropped 2 server log records while stdout was full\n",
            ]
            logger.info("next lifespan")
            await output.drain()
            assert lines[-1] == "next lifespan\n"
            assert len(activity.recent()) == 2
        finally:
            held.release.set()
            await output.drain()
            await jobs.close()

    asyncio.run(run())


@pytest.mark.parametrize("enrolling", [False, True])
def test_pam_outage_records_once_off_the_request_loop(tmp_path, monkeypatch, enrolling):
    auth = (
        {"mode": "tailscale_pam_setup"}
        if enrolling
        else {"mode": "tailscale_pam", "pam_owner_subject": SUBJECT}
    )
    cfg = _full_cfg(tmp_path, auth=auth, server={"allowed_hosts": [HOST]})
    app = main.create_app(cfg)
    signer = Signer()
    inserts = []
    connect = activity_store.open_async_connection

    def trace(sql):
        if "INSERT INTO events" in sql:
            inserts.append(threading.get_ident())

    def traced_connection():
        conn = connect()
        conn.set_trace_callback(trace)
        return conn

    async def outage():
        raise httpx.ConnectTimeout("offline")

    monkeypatch.setattr(tailscale_pam, "_fetch_keys", outage)
    monkeypatch.setattr(activity_store, "open_async_connection", traced_connection)
    sync = activity_store._ensure()
    sync.set_trace_callback(trace)

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=f"https://{HOST}"
        ) as browser:
            with activity_store.action() as action:
                for _ in range(2):
                    response = await browser.get("/", headers=signer.sign("/"))
                    assert response.status_code == 503
                    assert SUBJECT not in response.text
            assert threading.get_ident() not in inserts
            assert len(inserts) == 1  # a second request within the cooldown only returns 503
            events = [e for e in activity.recent() if "refresh Tailscale PAM" in e.message]
            assert len(events) == 1
            assert events[0].action_id == action and events[0].level == activity_store.Level.ERROR

    try:
        asyncio.run(run())
    finally:
        sync.set_trace_callback(None)


def test_setup_commits_intent_before_save_and_attributes_redacted_failure(tmp_path, monkeypatch):
    cfg = _full_cfg(
        tmp_path, auth={"mode": "tailscale_pam_setup"}, server={"allowed_hosts": [HOST]}
    )
    app = main.create_app(cfg)
    signer = Signer()
    serve_keys(monkeypatch, signer)
    monkeypatch.setattr("signal.raise_signal", lambda _sig: None)

    def refuse(directory, subject):
        [intent] = activity.recent(include_audit=True)
        assert intent.message == "auth.setup_pam" and intent.action_id
        raise PermissionError("private path")

    monkeypatch.setattr(config, "save_pam_owner", refuse)

    async def run():
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=f"https://{HOST}"
            ) as browser,
        ):
            headers = signer.sign("/", "POST") | {"HX-Request": "true"}
            assert (await browser.post("/", headers=headers)).status_code == 500
        failure, intent = activity.recent(include_audit=True)
        assert failure.message == "Could not save PAM owner in harmonist.toml (PermissionError)"
        assert failure.action_id == intent.action_id

    asyncio.run(run())

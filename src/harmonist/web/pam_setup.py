"""One-time Tailscale PAM enrollment for an owner-only service (#1193)."""

from __future__ import annotations

import logging
import signal
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.templating import Jinja2Templates
from starlette.background import BackgroundTask
from starlette.responses import PlainTextResponse
from tomlkit.exceptions import TOMLKitError

from harmonist import activity_store, audit, background, config
from harmonist.web import tailscale_pam
from harmonist.web.security import InvalidEvidence, VerificationUnavailable
from harmonist.web.server_output import ServerOutput

log = logging.getLogger(__name__)


async def _stop_server() -> None:
    # Uvicorn drains the response on SIGTERM. A NAS can then restart the
    # same container with the newly saved settings.
    signal.raise_signal(signal.SIGTERM)


def _save(config_dir: Path, subject: str) -> int:
    with activity_store.action():
        # The worker joins the audit intent before touching the config and
        # owns any failure report even if the browser disconnects.
        audit.record("auth.setup_pam")
        try:
            config.save_pam_owner(config_dir, subject)
        except FileExistsError:
            log.error("PAM setup refused to overwrite existing authentication settings")
            return 409
        except (OSError, ValueError, TOMLKitError) as exc:
            # Parser errors can contain the config, including credentials.
            log.error("Could not save PAM owner in harmonist.toml (%s)", type(exc).__name__)
            return 500
        log.info("Saved Tailscale PAM owner in harmonist.toml")
        return 204


def create_app(config_dir: Path, host: str, templates_dir: Path, output: ServerOutput) -> FastAPI:
    # Enrollment runs without a scanner, so it owns its own lazy store.
    jobs = background.Jobs()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            try:
                await jobs.close()
            finally:
                await output.drain()

    app = FastAPI(openapi_url=None, redirect_slashes=False, lifespan=lifespan)
    templates = Jinja2Templates(directory=templates_dir)
    verifier = tailscale_pam.Verifier(jobs.store.events)
    claimed = False

    @app.get("/healthz")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.api_route("/", methods=["GET", "POST"])
    async def setup(request: Request) -> Response:
        nonlocal claimed
        try:
            identity = await verifier.verify(request)
        except InvalidEvidence:
            return PlainTextResponse("PAM verification failed.", status_code=401)
        except VerificationUnavailable:
            return PlainTextResponse("PAM verification unavailable.", status_code=503)
        if identity.principal.issuer != host:
            return PlainTextResponse("PAM service hostname mismatch.", status_code=403)
        if claimed:
            return Response(status_code=409)
        if request.method == "GET":
            return templates.TemplateResponse(
                request,
                "pam_setup.html",
                headers={
                    "Cache-Control": "private, no-store",
                    "Content-Security-Policy": "frame-ancestors 'none'",
                },
            )

        # The signed POST alone selects the owner. Reserve this single-worker
        # process before yielding, so concurrent sign-ins can't both write.
        claimed = True
        jobs.attach_loop()
        with background.using(jobs):
            status = await jobs.local_io.run(partial(_save, config_dir, identity.principal.subject))
        return Response(status_code=status, background=BackgroundTask(_stop_server))

    return app

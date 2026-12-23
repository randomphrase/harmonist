"""Start isolated demo servers without importing the web stack for every case."""

import multiprocessing
import os
import socket
import tempfile
from pathlib import Path


def _serve(app_module: str, listener: socket.socket, env: dict[str, str], stdout, stderr) -> None:
    # The fork server started under an earlier test's capture and environment.
    for stream, target in ((stdout, 1), (stderr, 2)):
        fd = stream.detach()
        os.dup2(fd, target)
        os.close(fd)
    os.chdir(Path(__file__).resolve().parents[2])
    os.environ.clear()
    os.environ.update(env)
    tempfile.tempdir = None

    import uvicorn

    uvicorn.run(app_module, fd=listener.fileno())


def start_server(app_module: str, listener: socket.socket, env: dict[str, str]):
    # Only browser runs need the POSIX socket and file descriptor support.
    from multiprocessing.reduction import DupFd

    # Never fork a worker that already has Playwright threads. The dedicated
    # interpreter imports main, whose ASGI app is lazy, but never starts it.
    ctx = multiprocessing.get_context("forkserver")
    ctx.set_forkserver_preload(["harmonist.web.main", "uvicorn"])
    proc = ctx.Process(target=_serve, args=(app_module, listener, env, DupFd(1), DupFd(2)))
    proc.start()
    return proc

"""Queue early Docker connections while Harmonist imports and checks its config."""

import socket
from ipaddress import IPv4Address
from pathlib import Path
from typing import Any

from harmonist import config_file

_LISTENER = Path("/tmp/harmonist-listener")


def _address(data: dict[str, Any]) -> tuple[str, int]:
    server = data["server"]
    host = server.get("host", "0.0.0.0")
    if host == "localhost":
        host = "127.0.0.1"
    try:
        host = str(IPv4Address(str(host)))
    except ValueError:
        raise ValueError("server.host must be an IPv4 address or localhost in Docker") from None
    port = server.get("port", config_file.DEFAULT_PORT)
    if isinstance(port, str) and port.isascii() and port.isdecimal():
        port = int(port)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("server.port must be an integer from 1 to 65535")
    server.update(host=host, port=port)
    return host, port


def healthcheck() -> None:
    """Probe the running listener, even if the file has been edited since startup."""
    from http.client import HTTPConnection

    address, port = _LISTENER.read_text().split()
    host = "127.0.0.1" if address == "0.0.0.0" else str(IPv4Address(address))
    # Stay local, bypass HTTP proxies and use a Host accepted even with PAM enabled.
    connection = HTTPConnection(host, int(port), timeout=4, source_address=(host, 0))
    try:
        connection.request("GET", "/healthz", headers={"Host": "127.0.0.1"})
        if (status := connection.getresponse().status) != 200:
            raise SystemExit(f"Harmonist health check returned HTTP {status}")
    finally:
        connection.close()


def serve(listener: socket.socket, data: dict[str, Any]) -> None:
    # A NAS can publish the port before Uvicorn even imports the application.
    # The kernel holds connections until Uvicorn finishes ASGI startup. No
    # request is answered (even /healthz) before the real middleware is ready.
    listener.listen()

    from tempfile import NamedTemporaryFile

    import uvicorn
    from pydantic import ValidationError

    from harmonist import config

    try:
        cfg = config.load(data=data)
    except ValidationError as exc:
        # Pydantic's default traceback includes the supplied values, which
        # can include credentials from the rest of the same section.
        details = "\n".join(
            f"{'.'.join(map(str, e['loc']))}: {e['msg'].removeprefix('Value error, ')}"
            for e in exc.errors(include_input=False, include_context=False)
        )
        raise SystemExit(f"Harmonist configuration error: {details}") from None
    except (OSError, ValueError) as exc:
        raise SystemExit(f"Harmonist configuration error: {exc}") from None

    from harmonist.web.main import create_app

    server = uvicorn.Server(uvicorn.Config(create_app(cfg), workers=1))
    # Publish a complete, private file to the health check, replacing any
    # stale entry from a previous start without opening it for writing.
    with NamedTemporaryFile(dir=_LISTENER.parent, mode="w", delete_on_close=False) as f:
        f.write(f"{cfg.server.host} {cfg.server.port}\n")
        f.close()
        Path(f.name).replace(_LISTENER)
    try:
        server.run(sockets=[listener])
    finally:
        _LISTENER.unlink(missing_ok=True)


def main() -> None:
    try:
        data = config_file.read()
        host, port = _address(data)
    except (OSError, TypeError, ValueError) as exc:
        raise SystemExit(f"Harmonist configuration error: {exc}") from None

    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((host, port))
        except OSError as exc:
            raise SystemExit(f"Harmonist cannot listen on {host}:{port}: {exc}") from None
        serve(listener, data)


if __name__ == "__main__":
    main()

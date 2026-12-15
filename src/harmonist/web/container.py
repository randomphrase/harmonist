"""Queue early Docker connections while Harmonist imports and checks its config."""

import socket


def serve(listener: socket.socket) -> None:
    # A NAS can publish the port before Uvicorn even imports the application.
    # The kernel holds connections until Uvicorn finishes ASGI startup. No
    # request is answered (even /healthz) before the real middleware is ready.
    listener.listen()

    import uvicorn
    from pydantic import ValidationError

    from harmonist import config

    try:
        cfg = config.load()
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
    server.run(sockets=[listener])


if __name__ == "__main__":
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("0.0.0.0", 8000))
        serve(listener)

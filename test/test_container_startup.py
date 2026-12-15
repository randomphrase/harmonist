"""The Docker listener must already queue traffic when app loading starts."""

import socket
from http import client as http_client

import pytest
import uvicorn

from harmonist import config, config_file
from harmonist.web import container, main


@pytest.fixture
def docker_config(tmp_path, monkeypatch):
    monkeypatch.setattr(container, "_LISTENER", tmp_path / "listener")
    monkeypatch.setenv("HARMONIST_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("HARMONIST_MUSIC_DIR", str(tmp_path / "music"))
    for key in ("HARMONIST_HOST", "HARMONIST_PORT"):
        monkeypatch.delenv(key, raising=False)
    return tmp_path / "harmonist.toml"


@pytest.mark.parametrize(
    ("settings", "env", "expected"),
    [
        ("", {}, ("0.0.0.0", 8000)),
        ('host = "127.0.0.1"\nport = 8765', {}, ("127.0.0.1", 8765)),
        ('host = "localhost"', {}, ("127.0.0.1", 8000)),
        ('host = "192.0.2.1"\nport = 9001', {}, ("192.0.2.1", 9001)),
        (
            'host = "0.0.0.0"\nport = 8765',
            {"HARMONIST_HOST": "127.0.0.1", "HARMONIST_PORT": "9876"},
            ("127.0.0.1", 9876),
        ),
    ],
)
def test_docker_binds_the_address_passed_to_the_app(
    docker_config, monkeypatch, mocker, settings, env, expected
):
    if settings:
        docker_config.write_text(f"[server]\n{settings}\n")
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    # Capture the real entry point's bind without publishing a port on the test machine.
    listener = mocker.patch.object(socket, "socket").return_value.__enter__.return_value
    # A file edit after bind must wait for the next start. Neither Settings nor
    # the health check should pick up a different address during this launch.
    listener.listen.side_effect = lambda: docker_config.write_text("[server]\nport = 8766\n")
    create = mocker.patch.object(main, "create_app")
    connection = mocker.patch.object(http_client, "HTTPConnection")
    connection.return_value.getresponse.return_value.status = 200

    def check_running_listener(*, sockets):
        assert sockets == [listener]
        container.healthcheck()

    mocker.patch.object(uvicorn.Server, "run", side_effect=check_running_listener)
    container.main()

    listener.bind.assert_called_once_with(expected)
    server = create.call_args.args[0].server
    assert (server.host, server.port) == expected
    host, port = expected
    assert connection.call_args.args == ("127.0.0.1" if host == "0.0.0.0" else host, port)
    connection.return_value.request.assert_called_once_with(
        "GET", "/healthz", headers={"Host": "127.0.0.1"}
    )


@pytest.mark.parametrize(
    ("key", "value"),
    [("host", '""'), ("host", '"::1"'), ("port", "0"), ("port", "65536"), ("port", "true")],
)
def test_invalid_docker_address_stops_before_binding(docker_config, mocker, key, value):
    docker_config.write_text(f"[server]\n{key} = {value}\n")
    sock = mocker.patch.object(socket, "socket")
    with pytest.raises(SystemExit, match=f"Harmonist configuration error: server.{key}"):
        container.main()
    sock.assert_not_called()


def test_healthcheck_rejects_an_error_response(docker_config, mocker):
    container._LISTENER.write_text("127.0.0.1 9000\n")
    connection = mocker.patch.object(http_client, "HTTPConnection")
    connection.return_value.getresponse.return_value.status = 503
    with pytest.raises(SystemExit, match="503"):
        container.healthcheck()


def test_request_during_config_load_can_connect_but_cannot_skip_validation(
    docker_config, monkeypatch
):
    docker_config.write_text(
        '[auth]\nmode = "tailscale_pam_setup"\npassword_hash = "private-value"\n'
    )
    load = config.load
    with socket.socket() as listener, socket.socket() as client:
        listener.bind(("127.0.0.1", 0))
        client.settimeout(3)

        def load_with_request_waiting(**kwargs):
            client.connect(listener.getsockname())
            client.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
            load(**kwargs)
            pytest.fail("Invalid credentials were accepted during PAM setup")

        monkeypatch.setattr(config, "load", load_with_request_waiting)
        with pytest.raises(SystemExit, match="Harmonist configuration error") as error:
            container.serve(listener, config_file.read())
        assert "Remove Basic auth credentials" in str(error.value)
        assert "private-value" not in str(error.value)

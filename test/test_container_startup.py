"""The Docker listener must already queue traffic when app loading starts."""

import socket

import pytest

from harmonist import config
from harmonist.web import container


def test_request_during_config_load_can_connect_but_cannot_skip_validation(tmp_path, monkeypatch):
    monkeypatch.setenv("HARMONIST_CONFIG_DIR", str(tmp_path))
    (tmp_path / "harmonist.toml").write_text(
        '[auth]\nmode = "tailscale_pam_setup"\npassword_hash = "private-value"\n'
    )
    load = config.load
    with socket.socket() as listener, socket.socket() as client:
        listener.bind(("127.0.0.1", 0))
        client.settimeout(3)

        def load_with_request_waiting():
            client.connect(listener.getsockname())
            client.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
            load()
            pytest.fail("Invalid credentials were accepted during PAM setup")

        monkeypatch.setattr(config, "load", load_with_request_waiting)
        with pytest.raises(SystemExit, match="Harmonist configuration error") as error:
            container.serve(listener)
        assert "Remove Basic auth credentials" in str(error.value)
        assert "private-value" not in str(error.value)

"""The address `serve` listens on: this machine only, unless the environment names another."""

from pathlib import Path

import pytest
from okimono import __main__ as cli


@pytest.fixture
def serve(tmp_path, monkeypatch):
    """Runs `serve` with the server stubbed; gives the address it was told to listen on."""
    monkeypatch.setenv("OKIMONO_DATA", str(tmp_path))
    monkeypatch.setattr(cli.logs, "setup", lambda: None)
    monkeypatch.setattr("okimono.web.create_app", lambda *a, **k: None)
    seen = []
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: seen.append(k["host"]))

    def start():
        assert cli.main(["serve"]) == 0
        return seen.pop()

    return start, seen


def test_serve_listens_on_loopback_unless_told_otherwise(serve, monkeypatch):
    start, _ = serve
    assert start() == "127.0.0.1"
    monkeypatch.setenv("OKIMONO_BIND_ADDRESS", "")
    assert start() == "127.0.0.1"


@pytest.mark.parametrize("address", ["192.0.2.10", "::1"])
def test_serve_listens_on_the_address_it_is_given(serve, monkeypatch, address):
    start, _ = serve
    monkeypatch.setenv("OKIMONO_BIND_ADDRESS", address)
    assert start() == address


@pytest.mark.parametrize("value", ["localhost", "192.0.2.10:8080", "192.0.2.0/24"])
def test_a_value_that_is_not_an_ip_address_stops_the_start(serve, monkeypatch, value):
    start, seen = serve
    monkeypatch.setenv("OKIMONO_BIND_ADDRESS", value)
    with pytest.raises(ValueError, match="OKIMONO_BIND_ADDRESS is not an IP address"):
        start()
    assert not seen


def test_the_image_listens_on_every_interface():
    dockerfile = Path(__file__).resolve().parents[1] / "Dockerfile"
    assert "OKIMONO_BIND_ADDRESS=0.0.0.0" in dockerfile.read_text(encoding="utf-8")

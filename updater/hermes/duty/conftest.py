"""Hermetic ground for the duty tests: a fresh HOME and HERMES_HOME per test, no network, no credentials."""

import os
import socket
import sys
from pathlib import Path

import pytest

sys.path[:0] = [str(Path(__file__).parent), str(Path.cwd())]

from duty_kit import FakeModel, Gateway, clean_env, stop_leftovers


@pytest.fixture(autouse=True)
def hermes_home(tmp_path, monkeypatch):
    """A fresh HOME and HERMES_HOME for this test, and no outbound network from this process."""
    home = tmp_path / "hermes-home"
    home.mkdir()
    (tmp_path / "home").mkdir()
    wanted = clean_env(tmp_path)
    for key in set(os.environ) - set(wanted):
        if not key.startswith("PYTEST_"):
            monkeypatch.delenv(key, raising=False)
    for key, value in wanted.items():
        monkeypatch.setenv(key, value)

    real_connect = socket.socket.connect

    def local_only(sock, address):
        if isinstance(address, tuple) and address[0] not in ("127.0.0.1", "::1", "localhost"):
            raise OSError(f"duty tests have no network (tried {address[0]})")
        return real_connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", local_only)
    yield home
    stop_leftovers(tmp_path)


@pytest.fixture
def fake_model():
    model = FakeModel()
    yield model
    model.close()


@pytest.fixture(scope="session")
def gateway(tmp_path_factory):
    """One real ``hermes gateway run`` for the whole run, wired to a fake model and a fake Signal daemon."""
    gw = Gateway(tmp_path_factory.mktemp("gateway"))
    try:
        gw.start()
        yield gw
    finally:
        gw.stop()

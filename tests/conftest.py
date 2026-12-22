import pytest


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch):
    monkeypatch.setattr("uredni_desky.http.SERVER_INTERVAL", 0.0)


@pytest.fixture(autouse=True)
def _no_read_now(monkeypatch):
    """get_notice must not reach publishers' servers from tests; tests that need it opt in."""
    monkeypatch.setenv("UREDNI_DESKY_READ_NOW", "0")

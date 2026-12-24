"""The shutdown address stops the whole process, so nobody may reach it without the key."""

import importlib.util
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

_SRC = Path(__file__).resolve().parents[2] / "lifecycle" / "middleware.py"
URL = "/api/app/lifecycle/shutdown"


@pytest.fixture
def make(monkeypatch):
    """Build an app around a fresh copy of the module; a shutdown is recorded, never run."""
    def _make(key):
        if key is None:
            monkeypatch.delenv("LIFECYCLE_SHUTDOWN_KEY", raising=False)
        else:
            monkeypatch.setenv("LIFECYCLE_SHUTDOWN_KEY", key)
        spec = importlib.util.spec_from_file_location("lifecycle_under_test", _SRC)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        stops = []

        async def fake_shutdown():
            stops.append(1)

        monkeypatch.setattr(mod, "_do_shutdown", fake_shutdown)
        app = FastAPI()
        mod.add_lifecycle_support(app, prefix="/api/app")
        return TestClient(app), stops
    return _make


@pytest.mark.parametrize("key", [None, "", "   "])
def test_no_key_set_means_no_route(make, key):
    client, stops = make(key)
    assert client.post(URL).status_code == 404
    assert client.post(URL, headers={"X-Lifecycle-Key": ""}).status_code == 404
    assert stops == []


@pytest.mark.parametrize("headers", [{}, {"X-Lifecycle-Key": ""}, {"X-Lifecycle-Key": "wrong"}])
def test_wrong_or_missing_key_is_refused(make, headers):
    client, stops = make("right")
    assert client.post(URL, headers=headers).status_code == 401
    assert stops == []


def test_right_key_shuts_down(make):
    client, stops = make("right")
    r = client.post(URL, headers={"X-Lifecycle-Key": "right"})
    assert r.status_code == 200 and r.json()["status"] == "shutting_down"
    assert stops == [1]


def test_status_stays_open(make):
    client, _ = make(None)
    assert client.get("/api/app/lifecycle/status").json() == {"draining": False, "in_flight": 0}

"""Catalog failures are bounded, preserve good data, and coalesce cold loads."""
from __future__ import annotations

import importlib.util
import os
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

_tmp_home = tempfile.TemporaryDirectory()
with mock.patch.dict(os.environ, {"HOME": _tmp_home.name}):
    spec = importlib.util.spec_from_file_location(
        "dashboard_catalog_cache", Path(__file__).resolve().parents[1] / "dashboard/server.py")
    srv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srv)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    settings = tmp_path / ".claude/settings.json"
    settings.parent.mkdir()
    settings.write_text('{"env":{"ANTHROPIC_BASE_URL":"http://catalog.invalid"}}')
    monkeypatch.setattr(srv, "_catalog_cache", {"at": 0.0, "data": None})
    monkeypatch.setattr(srv, "_agy_cache", {"key": None, "models": None, "error": None})
    monkeypatch.setattr(srv, "cli_catalog", mock.Mock(return_value=([], [])))
    monkeypatch.setattr(srv.svc_chat, "load_chat_hidden_models", lambda: set())
    monkeypatch.setattr(srv.subprocess, "run", mock.Mock(side_effect=AssertionError("real CLI forbidden")))
    monkeypatch.setattr(srv.urllib.request, "urlopen", mock.Mock(side_effect=TimeoutError("mock timeout")))
    clock = [1000.0]
    monkeypatch.setattr(srv, "time", SimpleNamespace(time=lambda: clock[0]))
    return clock


def test_five_failures_fetch_once():
    for _ in range(5):
        assert srv.model_catalog()["error"] == "mock timeout"
    assert srv.urllib.request.urlopen.call_count == 1


def test_failure_preserves_good_catalog(isolated):
    fetch = srv.urllib.request.urlopen
    fetch.side_effect = None
    fetch.return_value = mock.Mock(read=lambda: b'{"data":[{"id":"test/chat-model"}]}')
    good = srv.model_catalog()
    isolated[0] += 301
    fetch.side_effect = TimeoutError("offline")
    stale = srv.model_catalog()
    assert stale["swarm"] == good["swarm"] and stale["swarm"]
    assert stale["fetched_at"] == good["fetched_at"]
    assert stale["error"] == "offline" and stale["stale"] is True
    isolated[0] += 31
    assert srv.model_catalog()["fetched_at"] == good["fetched_at"]
    assert good["error"] is None


def test_negative_ttl_expiry_retries_and_recovers(isolated):
    srv.model_catalog()
    isolated[0] += 29
    srv.model_catalog()
    assert srv.urllib.request.urlopen.call_count == 1
    isolated[0] += 2
    fetch = srv.urllib.request.urlopen
    fetch.side_effect = None
    fetch.return_value = mock.Mock(read=lambda: b'{"data":[]}')
    assert srv.model_catalog()["error"] is None
    isolated[0] += 31
    assert not srv.model_catalog().get("stale", False)
    assert fetch.call_count == 2


def test_concurrent_cold_calls_fetch_once():
    gate = threading.Barrier(5)

    def timeout(*args, **kwargs):
        time.sleep(0.1)
        raise TimeoutError("offline")

    srv.urllib.request.urlopen.side_effect = timeout

    def load(_):
        gate.wait(timeout=3)
        return srv.model_catalog()

    with ThreadPoolExecutor(5) as pool:
        results = list(pool.map(load, range(5)))
    assert all(row["error"] == "offline" for row in results)
    assert srv.urllib.request.urlopen.call_count == 1


def test_agy_error_expires(isolated, monkeypatch):
    monkeypatch.setattr(srv, "_cli_path", lambda name: "/nonexistent/mock-agy")
    run = srv.subprocess.run
    run.side_effect = srv.subprocess.TimeoutExpired("mock-agy", 20)
    for _ in range(5):
        assert srv._agy_cli_models()[1]
    assert run.call_count == 1
    isolated[0] += 31
    run.side_effect = None
    run.return_value = SimpleNamespace(stdout="model-high\tMock model\n")
    assert srv._agy_cli_models() == ({"model-high": "Mock model"}, None)
    assert run.call_count == 2

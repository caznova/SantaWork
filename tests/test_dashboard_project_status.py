"""Project status uses parallel probes and single-flight stale-while-revalidate."""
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
SERVER = Path(__file__).resolve().parents[1] / "dashboard" / "server.py"
with mock.patch.dict(os.environ, {"HOME": _tmp_home.name}):
    spec = importlib.util.spec_from_file_location("dashboard_server_project_status", SERVER)
    srv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srv)


@pytest.fixture(autouse=True)
def isolated_status(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(srv, "DB_PATH", tmp_path / "events.db")
    srv.init_events_db()
    srv._status_cache.clear()
    for name in ("_local_status_cache", "_status_errors", "_status_inflight"):
        if hasattr(srv, name):
            getattr(srv, name).clear()
    monkeypatch.setattr(srv, "_svc_json", mock.Mock(side_effect=AssertionError("unmocked service call")))
    monkeypatch.setattr(srv, "_read_token", mock.Mock(return_value=""))
    monkeypatch.setattr(srv, "session_projects", mock.Mock(return_value={"sid": "SantaClaude"}))
    monkeypatch.setattr(srv, "_skills_injected", mock.Mock(return_value={"injected": 2, "distinct": 1, "top": ["test"]}))
    monkeypatch.setattr(srv, "_worker_memory_status", mock.Mock(return_value={"ok": True, "memories": 3}))
    monkeypatch.setattr(srv, "_code_index_status", mock.Mock(return_value={"ok": True, "indexed": True}))
    monkeypatch.setattr(srv, "_skill_inventory_size", mock.Mock(return_value=7))
    with ThreadPoolExecutor(3) as probes, ThreadPoolExecutor(2) as refreshes:
        monkeypatch.setattr(srv, "_status_probes", probes, raising=False)
        monkeypatch.setattr(srv, "_status_refreshes", refreshes, raising=False)
        yield


def test_cold_probes_run_concurrently_and_warm_skips_local_reads(monkeypatch):
    for name in ("_worker_memory_status", "_code_index_status", "_skill_inventory_size"):
        result = getattr(srv, name).return_value

        def slow(*args, result=result):
            time.sleep(0.5)
            return result

        monkeypatch.setattr(srv, name, mock.Mock(side_effect=slow))
    with mock.patch.object(srv, "_db_read", wraps=srv._db_read) as reads:
        start = time.perf_counter()
        cold = srv.get_project_status("SantaClaude")
        elapsed = time.perf_counter() - start
        print(f"cold={elapsed:.4f}s")
        assert elapsed < 0.9, f"cold={elapsed:.4f}s; three 0.5s probes must overlap"
        start = time.perf_counter()
        warm = srv.get_project_status("SantaClaude")
        print(f"warm={time.perf_counter() - start:.4f}s")
        assert warm == cold
        assert reads.call_count == srv.session_projects.call_count == srv._skills_injected.call_count == 1
        assert cold["skills"]["available"] == 7
        assert not cold["stale"]


def test_expired_snapshot_returns_immediately_single_flight(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(srv, "time", SimpleNamespace(time=lambda: clock[0]))
    first = srv.get_project_status("SantaClaude")
    clock[0] += srv.STATUS_TTL_S + 1
    entered, release = threading.Event(), threading.Event()

    def blocked(project):
        entered.set()
        assert release.wait(3)
        return {"ok": True, "memories": 9}

    monkeypatch.setattr(srv, "_worker_memory_status", mock.Mock(side_effect=blocked))
    gate = threading.Barrier(10)

    def poll():
        gate.wait(timeout=3)
        start = time.perf_counter()
        result = srv.get_project_status("SantaClaude")
        return result, time.perf_counter() - start

    try:
        with ThreadPoolExecutor(10) as callers:
            results = list(callers.map(lambda _: poll(), range(10)))
        assert entered.wait(1)
        elapsed = max(t for _, t in results)
        print(f"stale_max_10_callers={elapsed:.4f}s")
        assert elapsed < 0.05
        assert all(r["stale"] and r["checked_at"] == first["checked_at"] and r["stale_s"] == 61 for r, _ in results)
        assert srv._worker_memory_status.call_count == 1
    finally:
        release.set()
    srv._status_refreshes.shutdown(wait=True)
    fresh = srv.get_project_status("SantaClaude")
    assert not fresh["stale"]
    assert fresh["worker_memory"]["memories"] == 9
    assert fresh["checked_at"] == clock[0]


@pytest.mark.parametrize("failed", ["_worker_memory_status", "_code_index_status", "_skill_inventory_size"])
def test_failed_probe_does_not_poison_other_parts(monkeypatch, failed):
    monkeypatch.setattr(srv, failed, mock.Mock(side_effect=TimeoutError("probe timed out")))
    out = srv.get_project_status("SantaClaude")
    key = {"_worker_memory_status": "worker_memory", "_code_index_status": "code_index", "_skill_inventory_size": "skills"}[failed]
    assert out[key]["ok"] is False
    assert "probe timed out" in out[key]["error"]
    for other in {"worker_memory", "code_index", "skills"} - {key}:
        assert out[other]["ok"] is True
    assert out["skills"]["injected"] == 2
    if key == "skills":
        assert out[key]["available"] is None


def test_concurrent_cold_requests_share_one_compute(monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def blocked(project):
        entered.set()
        assert release.wait(3)
        return {"ok": True}

    monkeypatch.setattr(srv, "_worker_memory_status", mock.Mock(side_effect=blocked))
    with ThreadPoolExecutor(10) as callers:
        first = callers.submit(srv.get_project_status, "SantaClaude")
        try:
            assert entered.wait(1)
            rest = [callers.submit(srv.get_project_status, "SantaClaude") for _ in range(9)]
        finally:
            release.set()
        results = [f.result(timeout=2) for f in [first, *rest]]
    assert srv._worker_memory_status.call_count == srv._skills_injected.call_count == 1
    results[0]["skills"]["top"].append("caller mutation")
    assert srv.get_project_status("SantaClaude")["skills"]["top"] == ["test"]


def test_failed_local_refresh_retains_snapshot_and_can_retry(monkeypatch, capsys):
    clock = [1000.0]
    monkeypatch.setattr(srv, "time", SimpleNamespace(time=lambda: clock[0]))
    first = srv.get_project_status("SantaClaude")
    clock[0] += 16
    srv._skills_injected.side_effect = OSError("transcript disappeared")
    srv.get_project_status("SantaClaude")
    # Drain background work before inspecting cache state or restoring mocks.
    srv._status_refreshes.shutdown(wait=True)
    assert srv._status_cache["SantaClaude"][1]["skills"] == first["skills"]
    assert not srv._status_inflight
    assert "transcript disappeared" in srv._status_errors["SantaClaude"]
    assert "project status refresh failed" in capsys.readouterr().err
    srv._skills_injected.side_effect = None
    with ThreadPoolExecutor(2) as refreshes:
        monkeypatch.setattr(srv, "_status_refreshes", refreshes)
        stale = srv.get_project_status("SantaClaude")
        assert stale["stale"] and "transcript disappeared" in stale["error"]
    assert "SantaClaude" not in srv._status_errors
    assert not srv.get_project_status("SantaClaude")["stale"]


def test_local_ttl_refreshes_without_remote_probes(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(srv, "time", SimpleNamespace(time=lambda: clock[0]))
    first = srv.get_project_status("SantaClaude")
    clock[0] += 16
    srv.get_project_status("SantaClaude")
    srv._status_refreshes.shutdown(wait=True)
    assert srv._skills_injected.call_count == srv.session_projects.call_count == 2
    assert srv._worker_memory_status.call_count == srv._code_index_status.call_count == srv._skill_inventory_size.call_count == 1
    assert srv.get_project_status("SantaClaude")["checked_at"] == first["checked_at"]

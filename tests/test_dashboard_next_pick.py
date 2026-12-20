"""Exercise the real poller with fake time, probes and CLI; never use the live DB."""
from __future__ import annotations

import importlib.util
import os
import tempfile
from pathlib import Path
from unittest import mock

import pytest

_tmp_home = tempfile.TemporaryDirectory()
SERVER = Path(__file__).resolve().parents[1] / "dashboard" / "server.py"
with mock.patch.dict(os.environ, {"HOME": _tmp_home.name}):
    spec = importlib.util.spec_from_file_location("dashboard_server_next_pick", SERVER)
    srv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srv)


@pytest.fixture
def poller(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("SANTAWORK_HOME", raising=False)
    config = tmp_path / "santawork.json"
    config.write_text("{}")
    monkeypatch.setattr(srv, "CONFIG_PATH", config)
    state_dir = tmp_path / ".santawork"
    state_dir.mkdir()
    paths = [config, state_dir / "pool-fast-default.json", state_dir / "model-cooldowns.json"]
    for path in paths[1:]:
        path.write_text("{}")
    clock = [0.0]
    monkeypatch.setattr(srv.time, "monotonic", lambda: clock[0])
    run = mock.Mock(return_value=mock.Mock(stdout="fast:\n  1. [a/test-model] ◀ next\n"))
    mgr = mock.Mock()
    mgr.handle_http.return_value = (200, {"status": "ok"})
    monkeypatch.setattr(srv.subprocess, "run", run)
    monkeypatch.setattr(srv.svc_common, "central_role_info", lambda: {"storage_role": "local"})
    monkeypatch.setattr(srv.svc_common, "get_central_manager", lambda: mgr)

    def drive(count, after_tick=lambda tick: None):
        class StopPoller(Exception):
            pass

        tick = 0

        def sleep(seconds):
            nonlocal tick
            assert seconds == 5
            tick += 1
            after_tick(tick)
            clock[0] += seconds
            if tick == count:
                raise StopPoller

        monkeypatch.setattr(srv.time, "sleep", sleep)
        with pytest.raises(StopPoller):
            srv._background_services_poller()
        assert mgr.handle_http.call_count == count * 3
        assert {(call.args[0], call.args[2]) for call in mgr.handle_http.call_args_list} == {
            ("code-index", "/health"),
            ("skill-resolver", "/health"),
            ("worker-memory", "/healthz"),
        }
        assert all(srv._cached_services[k]["status"] == "online" for k in ("code_index", "skill_resolver", "worker_memory"))
        assert all(call.kwargs["timeout"] == 5 for call in run.call_args_list)

    return drive, run, paths


def test_unchanged_files_spawn_once(poller):
    drive, run, _ = poller
    drive(10)
    assert run.call_count == 1
    assert srv._cached_next["fast"] == "test-model"


@pytest.mark.parametrize("index", [0, 1, 2])
@pytest.mark.parametrize("change", ["mtime", "size", "remove"])
def test_dependency_change_refreshes_once(poller, index, change):
    drive, run, paths = poller

    def mutate(tick):
        if tick != 2:
            return
        path = paths[index]
        before = path.stat()
        if change == "mtime":
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000))
        elif change == "size":
            path.write_text('{"changed":true}')
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        else:
            path.unlink()

    drive(5, mutate)
    assert run.call_count == 2


def test_safety_refresh_at_300_seconds(poller):
    drive, run, _ = poller

    def check(tick):
        assert run.call_count == (1 if tick <= 60 else 2)

    drive(62, check)
    assert run.call_count == 2

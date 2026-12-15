"""Timeline/profiler share bounded, single-flight inputs without rounding response ranges."""
from __future__ import annotations

import importlib.util
import os
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import pytest

# Import initializes the schema; never expose the user's HOME or live DB.
_tmp_home = tempfile.TemporaryDirectory()
SERVER = Path(__file__).resolve().parents[1] / "dashboard" / "server.py"
with mock.patch.dict(os.environ, {"HOME": _tmp_home.name}):
    spec = importlib.util.spec_from_file_location("dashboard_server_timeline_snapshot", SERVER)
    srv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srv)


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(srv, "DB_PATH", tmp_path / "events.db")
    srv.init_events_db()
    srv.init_sessions_table()
    srv.init_ended_table()
    for name in ("_timeline_cache", "_timeline_inflight"):
        getattr(srv, name, {}).clear()


@pytest.mark.parametrize("handler", ["get_timeline", "get_bottleneck_metrics", "mixed"])
def test_live_window_single_flight(handler):
    now = int(time.time()) + 0.9
    start = threading.Barrier(10)
    query = srv._rows_between

    def slow_query(*args):
        time.sleep(0.05)  # Keep the actual SQLite read in flight while all clients arrive.
        return query(*args)

    def request(i):
        start.wait(timeout=5)
        fn = getattr(srv, ("get_timeline" if i % 2 else "get_bottleneck_metrics") if handler == "mixed" else handler)
        until = now - 0.8 + i * 0.01  # Different poll timestamps in the same second/window.
        return fn(until - 900, until)

    with mock.patch.object(srv.time, "time", return_value=now), \
         mock.patch.object(srv, "_rows_between", side_effect=slow_query) as reads:
        with ThreadPoolExecutor(10) as pool:
            list(pool.map(request, range(10)))
    assert reads.call_count == 1, "ten clients must share one row query"


def add_event(ts, aid="boss", kind="PostToolUse"):
    with srv._db() as conn:
        conn.execute("INSERT INTO events (ts, event_type, session_id, agent_id, tool_name, duration_ms) "
                     "VALUES (?, ?, 'session', ?, 'Bash', 1000)", (ts, kind, aid))


@pytest.mark.parametrize("handler", ["get_timeline", "get_bottleneck_metrics"])
def test_new_event_visible_after_ttl(handler):
    now = time.time()
    fn = getattr(srv, handler)
    with mock.patch.object(srv.time, "monotonic", return_value=100) as clock:
        assert not fn(now - 900, now)["agents"]
        add_event(now - 1)
        clock.return_value = 100 + srv.TIMELINE_TTL_S - 0.01
        assert not fn(now - 900, now)["agents"]
        clock.return_value = 100 + srv.TIMELINE_TTL_S
        assert fn(now - 900, now)["agents"]


@pytest.mark.parametrize("handler", ["get_timeline", "get_bottleneck_metrics"])
@pytest.mark.parametrize("age", [0, 3600])
@pytest.mark.parametrize("window", [899.5, 900.49])
def test_exact_ranges_match_uncached_inputs(handler, age, window):
    now = int(time.time()) + 0.9
    until = now - age - 0.6
    since = until - window
    # Query padding boundaries, crossing durations, running spans and dead workers.
    for ts, aid, kind in [(since - 120 - 0.1, "lower", "PostToolUse"),
                          (since - 120 + 0.1, "lower", "PreToolUse"),
                          (until + 600 - 0.1, "upper", "PostToolUse"),
                          (until + 600 + 0.1, "upper", "PostToolUse"),
                          (until - 0.5, "boss", "PostToolUse"),
                          (until - 0.1, "running", "PreToolUse"),
                          (until - 1, "session:w-dead", "PostToolUse")]:
        add_event(ts, aid, kind)
    fn = getattr(srv, handler)
    with mock.patch.object(srv.time, "time", return_value=now):
        for delta in (0, 0.2, -0.2):
            lo, hi = since + delta, until + delta
            cached = fn(lo, hi)
            # Bypass only the cache: query exact bounds and use REAL production rendering.
            with mock.patch.object(srv, "_timeline_snapshot", side_effect=srv._timeline_inputs):
                assert cached == fn(lo, hi)
            assert (cached["since"], cached["until"]) == (lo, hi)
        cached["agents"][0]["label"] = "caller mutation"
        assert all(a["label"] != "caller mutation" for a in fn(since, until)["agents"])


def test_swarm_future_padding_shares_clamped_bucket():
    now = int(time.time()) + 0.2
    with mock.patch.object(srv.time, "time", return_value=now) as clock, \
         mock.patch.object(srv, "_rows_between", wraps=srv._rows_between) as reads:
        first = srv.get_timeline(now - 1800, now + 900)
        clock.return_value = now + 0.1
        second = srv.get_timeline(now - 1800 + 0.1, now + 900 + 0.1)
    assert reads.call_count == 1
    assert first["until"] == now
    assert second["until"] == now + 0.1


def test_historical_lru_is_bounded_and_recent_hit_survives():
    end = time.time() - 3600
    with mock.patch.object(srv.time, "monotonic", return_value=100), \
         mock.patch.object(srv, "_rows_between", wraps=srv._rows_between) as reads:
        for i in range(srv.TIMELINE_CACHE_SIZE):
            srv.get_timeline(end - 900 - i, end - i)
        srv.get_timeline(end - 900, end)  # Promote oldest to MRU.
        srv.get_timeline(end - 999, end - 99)
        srv.get_timeline(end - 900, end)
        assert reads.call_count == srv.TIMELINE_CACHE_SIZE + 1
        srv.get_timeline(end - 901, end - 1)  # Evicted, not the promoted entry.
        assert reads.call_count == srv.TIMELINE_CACHE_SIZE + 2
    assert len(srv._timeline_cache) == srv.TIMELINE_CACHE_SIZE
    assert not srv._timeline_inflight


def test_expired_buckets_are_discarded_on_next_request():
    now = time.time()
    with mock.patch.object(srv.time, "monotonic", return_value=100) as clock:
        srv.get_timeline(now - 900, now)
        clock.return_value += srv.TIMELINE_TTL_S
        srv.get_timeline(now - 901, now - 1)
    assert len(srv._timeline_cache) == 1


@pytest.mark.parametrize("until", [float("nan"), float("-inf")])
def test_timeline_nonfinite_range_does_not_crash(until):
    assert srv.get_timeline(until=until)["agents"] == []


def test_ended_and_released_sessions_disappear_after_expiry(monkeypatch, tmp_path):
    now = time.time()
    add_event(now - 1, "session")
    projects = tmp_path / "projects"
    projects.mkdir()
    monkeypatch.setattr(srv, "CLAUDE_PROJECTS", projects)
    srv._released_cache.clear()
    with mock.patch.object(srv.time, "monotonic", return_value=100) as clock:
        assert srv.get_timeline(now - 900, now)["agents"]
        with srv._db() as conn:
            conn.execute("INSERT INTO ended (session_id, agent_id, ended_at) VALUES ('session', 'session', ?)", (now,))
        clock.return_value += srv.TIMELINE_TTL_S
        assert not srv.get_timeline(now - 900, now)["agents"]
        assert srv.get_bottleneck_metrics(now - 900, now)["agents"]  # profiler retains finished work
        with srv._db() as conn:
            conn.execute("DELETE FROM ended")
        (projects / "p").mkdir()
        (projects / "p/session.desktop-released.json").write_text("{}")
        srv._released_cache.clear()  # existing release-cache policy is outside snapshot ownership
        clock.return_value += srv.TIMELINE_TTL_S
        assert not srv.get_timeline(now - 900, now)["agents"]


def test_failed_flight_releases_waiters_and_retries():
    now = time.time()
    entered, release, waiting = threading.Event(), threading.Event(), threading.Event()
    result = srv.Future.result

    def wait(future):
        waiting.set()
        return result(future, timeout=5)

    def fail(*args):
        assert not srv._timeline_lock.locked(), "I/O must run outside the cache lock"
        entered.set()
        assert release.wait(5)
        raise RuntimeError("read failed")

    with mock.patch.object(srv, "_timeline_inputs", side_effect=fail), \
         mock.patch.object(srv.Future, "result", wait):
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(srv.get_timeline, now - 900, now)
            try:
                assert entered.wait(5)
                second = pool.submit(srv.get_bottleneck_metrics, now - 900, now)
                assert waiting.wait(5)
            finally:
                release.set()
            for future in (first, second):
                with pytest.raises(RuntimeError, match="read failed"):
                    future.result()
    assert not srv._timeline_inflight
    assert not srv._timeline_cache
    assert srv.get_timeline(now - 900, now)["agents"] == []

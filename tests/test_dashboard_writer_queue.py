"""Hook acknowledgements must not wait for SQLite; the writer preserves FIFO semantics."""
from __future__ import annotations

import http.client
import importlib.util
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

_tmp_home = tempfile.TemporaryDirectory()
SERVER = Path(__file__).resolve().parents[1] / "dashboard" / "server.py"
with mock.patch.dict(os.environ, {"HOME": _tmp_home.name}):
    spec = importlib.util.spec_from_file_location("dashboard_server_writer_queue", SERVER)
    srv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srv)


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(srv, "DB_PATH", tmp_path / "events.db")
    srv.init_events_db()
    srv.init_sessions_table()
    srv.init_ended_table()
    if hasattr(srv, "_EventWriter"):
        monkeypatch.setattr(srv, "_writer", srv._EventWriter())
    httpd = srv._ThreadedServer(("127.0.0.1", 0), srv.SantaDashboardHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    def post(data, path="/api/events"):
        conn = http.client.HTTPConnection(*httpd.server_address, timeout=5)
        try:
            conn.request("POST", path, json.dumps(data), {"Content-Type": "application/json"})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    post.address = httpd.server_address
    yield post
    httpd.shutdown()
    httpd.server_close()
    thread.join(2)
    if hasattr(srv, "_writer"):
        assert srv._writer.shutdown(5)


def test_post_ack_does_not_wait_for_db_lock(server):
    held = threading.Event()

    def hold_lock():
        with srv._db_lock:
            held.set()
            time.sleep(2)

    blocker = threading.Thread(target=hold_lock)
    blocker.start()
    assert held.wait(1)
    try:
        start = time.perf_counter()
        code, body = server({"event_type": "ToolCall"})
        elapsed = time.perf_counter() - start
        assert code == 200
        assert elapsed < 0.1, f"POST waited for SQLite: {elapsed:.3f}s"
        assert body == {"status": "ok", "event_id": None, "queued": True}
    finally:
        blocker.join(3)
    assert srv._writer.flush(5)
    assert len(srv.query_events()) == 1


def test_batch_preserves_duration_loop_and_end_order(server, monkeypatch):
    notified = threading.Event()
    lock_held = []
    monkeypatch.setattr(srv, "send_macos_notification",
                        lambda *args: (lock_held.append(srv._db_lock.locked()), notified.set()))
    pre = {"event_type": "PreToolUse", "session_id": "s", "agent_id": "a",
           "tool_name": "Read", "tool_input": "same", "timestamp": 100}
    # All these requests must acknowledge while the transaction cannot begin.
    with srv._db_lock:
        for timestamp in (100, 101, 102):
            assert server(dict(pre, timestamp=timestamp))[0] == 200
        assert server(dict(pre, event_type="PostToolUse", timestamp=102.125))[0] == 200
        assert server({"session_id": "s", "agent_id": "a"}, "/api/agent/end")[0] == 200
    assert srv._writer.flush(5)
    rows = list(reversed(srv.query_events()))
    assert [row["is_loop"] for row in rows] == [0, 0, 1, 0]
    assert rows[-1]["duration_ms"] == 125.0
    with srv._db_read() as conn:
        assert conn.execute("SELECT session_id, agent_id FROM ended").fetchall() == [("s", "a")]
    assert notified.wait(2)
    assert lock_held == [False]
    assert server(dict(pre, timestamp=103))[0] == 200
    assert srv._writer.flush(5)
    with srv._db_read() as conn:
        assert conn.execute("SELECT count(*) FROM ended").fetchone()[0] == 0


def test_full_queue_drops_newest(server, monkeypatch):
    writer = srv._EventWriter(capacity=1)
    monkeypatch.setattr(srv, "_writer", writer)
    # Freeze the consumer, not Queue.put_nowait: exercise the real full-queue path.
    with mock.patch.object(writer, "_run"):
        assert server({"tool_input": "first"})[0] == 200
        code, body = server({"tool_input": "newest"})
        writer._thread.join(2)
    assert code == 503
    assert body["queued"] is False
    assert writer.snapshot()["dropped"] == 1
    assert writer.snapshot()["queue_depth"] == 1
    # Drain the accepted item using the real consumer before fixture cleanup.
    with writer._state:
        writer._closed = True
    writer._run()
    assert srv.query_events()[0]["tool_input"] == "first"


def test_writer_failure_is_logged_once_and_next_batch_commits(server, capsys):
    with mock.patch.object(srv, "_db", side_effect=RuntimeError("disk unavailable")):
        for _ in range(2):
            assert server({"tool_input": "failed"})[0] == 200
            assert srv._writer.flush(2)
    assert capsys.readouterr().err.count("events writer failed: RuntimeError: disk unavailable") == 1
    assert srv._writer.snapshot()["dropped"] == 2
    assert srv._writer.snapshot()["last_error"] == "RuntimeError: disk unavailable"
    assert server({"tool_input": "recovered"})[0] == 200
    assert srv._writer.flush(2)
    assert srv.query_events()[0]["tool_input"] == "recovered"
    assert srv._writer._thread.is_alive()


def test_shutdown_is_bounded_and_drains_after_lock_released(server, capsys):
    with srv._db_lock:
        assert server({})[0] == 200
        start = time.monotonic()
        assert not srv._writer.shutdown(0.05)
        assert time.monotonic() - start < 0.2
        assert srv._writer.snapshot()["queue_depth"] == 1
        assert server({})[0] == 503
    assert srv._writer.shutdown(2)
    srv._writer._thread.join(2)
    assert not srv._writer._thread.is_alive()
    assert len(srv.query_events()) == 1
    assert "shutdown timed out" in capsys.readouterr().err


def test_poison_item_does_not_rollback_healthy_neighbors(server):
    with srv._db_lock:
        for data in ({"tool_input": "good1"}, {"timestamp": float("nan")},
                     {"tool_input": "\ud800"}, {"tool_input": "good2"}):
            assert server(data)[0] == 200
        assert server({"session_id": "s", "agent_id": "a"}, "/api/agent/end")[0] == 200
    assert srv._writer.flush(2)
    assert [row["tool_input"] for row in srv.query_events()] == ["good2", "good1"]
    assert srv._writer.snapshot()["dropped"] == 2
    with srv._db_read() as conn:
        assert conn.execute("SELECT count(*) FROM ended").fetchone()[0] == 1


def test_status_exposes_writer_snapshot(server, monkeypatch):
    monkeypatch.setattr(srv, "get_git_info", lambda: {"branch": "test", "head": "test"})
    monkeypatch.setattr(srv, "get_worker_cards", lambda: [])
    conn = http.client.HTTPConnection(*server.address, timeout=5)
    try:
        conn.request("GET", "/api/status")
        response = conn.getresponse()
        assert response.status == 200
        writer = json.loads(response.read())["observability"]["writer"]
    finally:
        conn.close()
    assert writer == {"queue_depth": 0, "dropped": 0, "last_error": None, "last_batch_ms": 0.0}


def test_validation_is_synchronous(server):
    for data in ({"timestamp": "bad"}, {"duration_ms": "bad"}, [1]):
        assert server(data)[0] == 400
    assert srv._writer.snapshot()["queue_depth"] == 0

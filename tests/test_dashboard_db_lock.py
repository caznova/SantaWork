"""WAL readers must not serialize hook writes; retention commits bounded batches."""
from __future__ import annotations

import contextlib
import importlib.util
import os
import sqlite3
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import pytest

# Import runs schema initialization: never let it see the real HOME/database.
_tmp_home = tempfile.TemporaryDirectory()
SERVER = Path(__file__).resolve().parents[1] / "dashboard" / "server.py"
with mock.patch.dict(os.environ, {"HOME": _tmp_home.name}):
    spec = importlib.util.spec_from_file_location("dashboard_server_db_lock", SERVER)
    srv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srv)


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(srv, "DB_PATH", tmp_path / "events #?.db")
    srv.init_events_db()
    srv.init_sessions_table()
    srv.init_ended_table()


def test_blocked_reader_does_not_delay_record_event():
    srv.record_event({"event_type": "ToolCall"})
    reading, release = threading.Event(), threading.Event()
    connect = sqlite3.connect

    def slow_connect(*args, **kwargs):
        conn = connect(*args, **kwargs)
        if threading.current_thread().name.startswith("reader"):
            def progress():
                if not reading.is_set():
                    reading.set()
                    release.wait(5)
                return 0

            def trace(sql):
                if sql.lstrip().upper().startswith("SELECT"):
                    conn.set_progress_handler(progress, 1)

            conn.set_trace_callback(trace)
        return conn

    with mock.patch.object(srv.sqlite3, "connect", side_effect=slow_connect):
        with ThreadPoolExecutor(1, thread_name_prefix="reader") as readers, ThreadPoolExecutor(1) as writers:
            reader = readers.submit(srv.query_events, limit=2000)
            try:
                assert reading.wait(2), "reader never entered SQLite SELECT"
                start = time.perf_counter()
                writer = writers.submit(srv.record_event, {"event_type": "ToolCall"})
                result = writer.result(timeout=0.5)
                assert time.perf_counter() - start < 0.5
                assert result["status"] == "ok"
                assert not reader.done(), "writer must finish while SELECT is still blocked"
            finally:
                release.set()
            assert reader.result(timeout=2)
    assert len(srv.query_events()) == 2


def test_read_connection_is_read_only_and_closed():
    with srv._db_read() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("DELETE FROM events")
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        conn.execute("SELECT 1")
    with pytest.raises(RuntimeError):
        with srv._db_read() as failed:
            raise RuntimeError("reader failed")
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        failed.execute("SELECT 1")


def test_pruner_commits_batches_releases_lock_and_keeps_recent():
    cutoff = time.time() - 7 * 86400
    with srv._db_lock, srv._db() as conn:
        conn.executemany("INSERT INTO events (ts, event_type) VALUES (?, 'ToolCall')",
                         [(cutoff - 1,)] * 10003 + [(cutoff,), (cutoff + 1,)])
    lock, remaining = srv._db_lock, []

    class ObservedLock:
        def __enter__(self):
            lock.acquire()

        def __exit__(self, *exc):
            lock.release()
            # A separate real connection sees only committed deletes, outside the lock.
            with contextlib.closing(sqlite3.connect(str(srv.DB_PATH))) as conn:
                remaining.append(conn.execute("SELECT count(*) FROM events WHERE ts < ?", (cutoff,)).fetchone()[0])

    class StopPruner(Exception):
        pass

    def sleep(seconds):
        assert not lock.locked(), "pruner slept while holding the write lock"
        if seconds == 3600:
            raise StopPruner

    with mock.patch.object(srv, "_db_lock", ObservedLock()), \
         mock.patch.object(srv.time, "time", return_value=cutoff + 7 * 86400), \
         mock.patch.object(srv.time, "sleep", side_effect=sleep):
        with pytest.raises(StopPruner):
            srv._background_events_pruner()
    assert remaining == [5003, 3, 0], "retention must commit at most 5000 rows per lock acquisition"
    with srv._db() as conn:
        assert conn.execute("SELECT ts FROM events ORDER BY ts").fetchall() == [(cutoff,), (cutoff + 1,)]


def test_pruner_failure_is_logged_and_state_clears_on_success(capsys):
    class StopPruner(Exception):
        pass

    with mock.patch.object(srv, "_db", side_effect=sqlite3.OperationalError("prune failed")), \
         mock.patch.object(srv.time, "sleep", side_effect=StopPruner):
        with pytest.raises(StopPruner):
            srv._background_events_pruner()
    assert srv._pruner_error == "OperationalError: prune failed"
    assert "events pruner failed: OperationalError: prune failed" in capsys.readouterr().err
    assert not srv._db_lock.locked()
    with mock.patch.object(srv.time, "sleep", side_effect=StopPruner):
        with pytest.raises(StopPruner):
            srv._background_events_pruner()
    assert srv._pruner_error is None

import json
import os
from pathlib import Path
import sys
import time
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
import agent_bus
import agent_watcher


@pytest.fixture
def client(tmp_path):
    c = agent_bus.Client({"key": "test", "host": "master", "po_url": "http://127.0.0.1:1"}, tmp_path)
    yield c
    c.close()


def test_idle_spool_avoids_opens_and_sql_but_reads_late_append(client):
    w = agent_watcher.Watcher(client, None, None, None)
    lines = mock.Mock()
    statements = []
    try:
        with w.spool.open("ab") as writer, mock.patch.object(w, "_spool_line", lines):
            writer.write(b"first\n")
            writer.flush()
            w._ingest_spool()
            lines.assert_called_once_with(b"first")
            lines.reset_mock()
            w.db.conn().set_trace_callback(statements.append)
            with mock.patch("builtins.open", wraps=open) as open_file:
                w._ingest_spool()
                open_file.assert_not_called()
            assert statements == []
            lines.assert_not_called()

            writer.write(b"late\n")
            writer.flush()
            w._ingest_spool()
            lines.assert_called_once_with(b"late")
            assert w.db.one("SELECT off FROM spool_files")["off"] == len(b"first\nlate\n")
    finally:
        w.db.close()


def test_expired_partial_spool_warns_once_and_resumes(client, caplog):
    w = agent_watcher.Watcher(client, None, None, None, spool_retain=0)
    spool = w.root / "spool.partial.ingest"
    spool.write_bytes(b"partial")
    lines = mock.Mock()
    statements = []
    try:
        with mock.patch.object(w, "_spool_line", lines), mock.patch.object(agent_watcher.time, "time") as clock:
            clock.return_value = 100
            w._ingest_spool()
            clock.return_value = 101
            w._ingest_spool()
            w.db.conn().set_trace_callback(statements.append)
            w._ingest_spool()
            assert statements == []
            assert caplog.text.count("incomplete line") == 1
            lines.assert_not_called()
            with spool.open("ab") as writer:
                writer.write(b" line\n")
            w._ingest_spool()
            lines.assert_called_once_with(b"partial line")
            assert not spool.exists()
            assert not w.db.q("SELECT * FROM spool_files")
    finally:
        w.db.close()


def test_watcher_caches_notified_pipelines_and_ignores_sidecars(client, tmp_path):
    pipelines = tmp_path / "pipelines"
    pipelines.mkdir()
    w = agent_watcher.Watcher(client, mock.Mock(), None, pipelines)
    statements = []
    try:
        active = pipelines / "active.json"
        active.write_text(json.dumps({"status": "running"}))
        for name in ("finished.json", "extra.cancel.json", "extra.relay.json"):
            (pipelines / name).write_text(json.dumps({"status": "completed"}))
        w.db.conn().set_trace_callback(statements.append)
        w._scan_pipelines()
        assert {r["id"]: r["notified"] for r in w.db.q("SELECT id, notified FROM pipelines")} == {
            "active": 0, "finished": 1}
        active.write_text(json.dumps({"status": "completed"}))
        later = time.time() + 1
        os.utime(active, (later, later))
        w._scan_pipelines()
        assert w.db.one("SELECT notified FROM pipelines WHERE id='active'")["notified"] == 1
        assert statements.count("SELECT id FROM pipelines WHERE notified=1") == 1
        statements.clear()
        w._scan_pipelines()
        assert statements == []
    finally:
        w.db.close()


def test_read_full_without_cache_neither_writes_nor_falls_back(client):
    params = {"thread": "letter:one"}
    key = client.cache_key("thread", params)
    client.cache_put(key, {"messages": ["old"]})
    statements = []
    client._conn().set_trace_callback(statements.append)
    with mock.patch.object(client, "request", side_effect=[(200, {"messages": ["new"]}), (0, {"error": "offline"})]):
        assert client.read_full("thread", params, cache=False) == (200, {"messages": ["new"], "stale": False})
        code, body = client.read_full("thread", params, cache=False)
    assert code == 503
    assert body["error"] == "offline"
    assert "messages" not in body
    assert statements == []
    assert client.cache_get(key)[0] == {"messages": ["old"]}


def test_directory_stats_only_unexpired_pipelines_when_unchanged(client, tmp_path, monkeypatch):
    pipelines = tmp_path / "pipelines"
    pipelines.mkdir()
    d = agent_bus.Directory(client, None, pipelines)
    now = time.time()
    expired = pipelines / "expired.json"
    live = pipelines / "live.json"
    for path in (expired, live):
        path.write_text(json.dumps({"status": "completed", "runner_pid": os.getpid()}))
    old = now - d.PIPELINE_WINDOW + 1
    os.utime(expired, (old, old))
    assert set(d._changed_pipelines(now, resync=True)) == {"master/pipeline:live", "master/pipeline:expired"}
    assert set(d._changed_pipelines(now + 2, resync=False)) == {"master/pipeline:live"}

    real_scandir, real_stat = os.scandir, Path.stat
    checks = []

    def scandir(path):
        assert Path(path) != pipelines, "unchanged pipelines directory was rescanned"
        return real_scandir(path)

    def stat(path, *args, **kwargs):
        if isinstance(path, (str, os.PathLike)) and Path(path).parent == pipelines:
            checks.append(Path(path))
        return real_stat(path, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(os, "scandir", scandir)
        m.setattr(Path, "stat", stat)
        assert set(d._changed_pipelines(now + 5, resync=False)) == {"master/pipeline:live"}
        assert checks == [live]

    expired.unlink()
    live.unlink()
    pipelines.rmdir()
    assert d._changed_pipelines(now + 10, resync=False) == {}
    pipelines.mkdir()
    expired.write_text(json.dumps({"status": "completed"}))
    assert set(d._changed_pipelines(now + 15, resync=False)) == {"master/pipeline:expired"}


@pytest.mark.parametrize("error, during_headers", [(BrokenPipeError, False), (ConnectionResetError, True)])
def test_extra_listener_swallows_disconnect(error, during_headers):
    handler_type = agent_bus._make_po_handler(None)
    handler = handler_type.__new__(handler_type)
    handler.send_response = mock.Mock()
    handler.send_header = mock.Mock()
    handler.end_headers = mock.Mock(side_effect=error if during_headers else None)
    handler.wfile = mock.Mock()
    if not during_headers:
        handler.wfile.write.side_effect = error
    handler._send(200, {"ok": True})
    assert handler.close_connection

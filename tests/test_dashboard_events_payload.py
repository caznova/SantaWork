"""List/status previews stay bounded; the real detail handler retains complete events."""
from __future__ import annotations

import http.client
import importlib.util
import json
import os
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

_tmp_home = tempfile.TemporaryDirectory()
SERVER = Path(__file__).resolve().parents[1] / "dashboard/server.py"
with patch.dict(os.environ, {"HOME": _tmp_home.name}):
    spec = importlib.util.spec_from_file_location("dashboard_events_payload", SERVER)
    srv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srv)


@pytest.fixture
def request_event(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(srv, "DB_PATH", tmp_path / "events.db")
    monkeypatch.setattr(srv, "CONFIG_PATH", tmp_path / "absent.json")
    monkeypatch.setattr(srv, "get_git_info", lambda: {"branch": "fixture", "head": "123"})
    monkeypatch.setattr(srv, "get_worker_cards", lambda: [])
    srv.init_events_db()
    srv.init_sessions_table()
    srv.init_ended_table()
    httpd = srv._ThreadedServer(("127.0.0.1", 0), srv.SantaDashboardHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    def get(path):
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
        try:
            conn.request("GET", path)
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    try:
        yield get
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_large_output_preview_and_full_detail(request_event):
    eid = srv.record_event({"event_type": "PostToolUse", "tool_input": "short", "tool_output": "x" * 50000})["event_id"]
    row = srv.query_events()[0]
    assert len(row["tool_output"]) <= 1000
    assert len(row["tool_output"]) == srv.EVENT_PREVIEW_CHARS
    assert row["tool_output_len"] == 50000
    assert row["tool_input_len"] == 5
    assert row["truncated"] is True
    code, body = request_event("/api/events?limit=50")
    assert code == 200 and body["events"] == [row]
    code, body = request_event("/api/status")
    assert code == 200 and body["observability"]["latest_event"] == row
    code, full = request_event(f"/api/event?id={eid}")
    assert code == 200 and full["tool_output"] == "x" * 50000
    assert full["tool_input"] == "short" and "truncated" not in full


@pytest.mark.parametrize("size", [0, 5, 1000, 1001])
def test_input_boundaries_and_filters(request_event, size):
    value = "ก" * size
    srv.record_event({"event_type": "ToolCall", "tool_input": value, "tool_output": "ok"})
    row = srv.query_events(event_type="ToolCall", is_loop=False)[0]
    assert row["tool_input"] == value[:srv.EVENT_PREVIEW_CHARS]
    assert row["tool_input_len"] == size
    assert row["tool_output"] == "ok" and row["tool_output_len"] == 2
    assert row["truncated"] is (size > srv.EVENT_PREVIEW_CHARS)
    code, full = request_event(f"/api/event?id={row['id']}")
    assert code == 200 and full["tool_input"] == value
    assert srv.query_events(event_type="Absent") == []

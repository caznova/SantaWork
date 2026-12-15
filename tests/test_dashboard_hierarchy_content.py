"""Real hierarchy regression coverage; the golden digest includes the enriched swarm metadata from 3dcc592."""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
from pathlib import Path
import threading
import time
from unittest import mock

import pytest

from hierarchy_fixture import load_server, populate, NOW


@pytest.fixture
def hierarchy(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    source = os.environ.get("HIERARCHY_TEST_SERVER")
    server = load_server(tmp_path, Path(source) if source else None)
    populate(server, tmp_path)
    clock = mock.Mock(return_value=NOW)
    monkeypatch.setattr(server.time, "time", clock)
    yield server, tmp_path, clock
    wait_refresh(server)
    reader = getattr(server, "_hier_reader", None)
    if reader is not None:
        reader.close()


def wait_refresh(server) -> None:
    deadline = time.monotonic() + 10
    while server._hier_refreshing:
        assert time.monotonic() < deadline, "hierarchy refresh did not finish"
        time.sleep(0.005)


def refresh(server):
    server.hierarchy_snapshot()
    wait_refresh(server)
    return server.hierarchy_snapshot()


def bosses(body):
    return [b for p in body["projects"] for b in p["bosses"]]


def workers(body):
    return [w for b in bosses(body) for w in b["children"] if w["kind"] == "swarm"]


def test_byte_equivalence_to_original_fixture(hierarchy):
    server, home, _ = hierarchy
    config = home / "fixture-config.json"
    config.write_text(json.dumps({"engine_policy": {"default_cli": "pi"}}))
    with mock.patch.object(server, "CONFIG_PATH", config):
        body = json.dumps(server.get_hierarchy()).replace(str(home), "<HOME>").encode()
        cached = server.hierarchy_snapshot()
    # Full JSON bytes, including key/list ordering (re-baselined when nodes gained the full untruncated "title").
    assert hashlib.sha256(body).hexdigest() == "12988ca83b0660ec076a3caf7f4690df1cb6edffde083c174e5de575d916aadc"
    cached.pop("cached_at")
    cached.pop("stale_s")
    assert json.dumps(cached).replace(str(home), "<HOME>").encode() == body


def test_unchanged_polls_past_ttl_do_not_recompute(hierarchy):
    server, _, clock = hierarchy
    with mock.patch.object(server, "get_hierarchy", wraps=server.get_hierarchy) as compute:
        first = server.hierarchy_snapshot()
        for elapsed in range(3, 30, 3):
            clock.return_value = NOW + elapsed
            body = refresh(server)
            assert body["projects"] == first["projects"]
        assert compute.call_count == 1
        assert body["stale_s"] == 27


def test_events_invalidate_on_next_poll_inside_ttl(hierarchy):
    server, _, _ = hierarchy
    first = server.hierarchy_snapshot()
    with server._db() as db:
        db.execute("INSERT INTO events(ts,event_type,source_app,session_id,agent_id,tool_name) VALUES (?,?,?,?,?,?)",
                   (NOW, "PreToolUse", "fixture", "sess0000-fixture", "sess0000", "NEW_EVENT"))
    body = refresh(server)
    assert body != first
    assert bosses(body)[0]["events"][0]["tool_name"] == "NEW_EVENT"


def test_pipeline_old_file_edit_worktree_and_runner_invalidate(hierarchy, monkeypatch):
    server, home, _ = hierarchy
    server.hierarchy_snapshot()
    pipeline = home / ".santaclaude/pipelines/fixture-0.json"
    data = json.loads(pipeline.read_text())
    data["tasks"][0]["title"] = "Changed task"
    pipeline.write_text(json.dumps(data))
    os.utime(pipeline, (NOW - 50, NOW - 50))  # max directory file mtime/count remain unchanged
    assert next(w for w in workers(refresh(server)) if w["id"] == "task-0")["title"] == "Changed task"
    (home / "worktree-0").mkdir()
    assert next(w for w in workers(refresh(server)) if w["id"] == "task-0")["worktree_exists"]
    # Check liveness independently of pipeline content or clock changes.
    before = server._hier_change_key()
    monkeypatch.setattr(server, "_pid_alive", lambda pid: False)
    assert server._hier_change_key() != before


def test_sessions_and_ended_updates_invalidate(hierarchy):
    server, _, _ = hierarchy
    first = server.hierarchy_snapshot()
    with server._db() as db:
        db.execute("UPDATE sessions SET n=101 WHERE session_id='sess0000-fixture'")
    body = refresh(server)
    assert bosses(body)[0]["label"].startswith("101:")
    assert body != first
    server.mark_ended("sess0000-fixture", "sess0000")
    assert not any(b["session_id"] == "sess0000-fixture" for b in bosses(refresh(server)))


def test_time_derived_state_recomputed_within_thirty_seconds(hierarchy):
    server, home, clock = hierarchy
    with server._db() as db:
        db.execute("INSERT INTO events(ts,event_type,source_app,session_id,agent_id) VALUES (?,?,?,?,?)",
                   (NOW - 290, "PostToolUse", "fixture", "aging-session", "aging-se"))
        db.execute("INSERT INTO sessions (session_id, day, n, title, created) VALUES ('aging-session','2027-01-15',101,'Aging',?)", (NOW,))
    pipeline = home / ".santaclaude/pipelines/fixture-0.json"
    data = json.loads(pipeline.read_text())
    data["status"] = "failed"
    pipeline.write_text(json.dumps(data))
    os.utime(pipeline, (NOW - 590, NOW - 590))
    first = server.hierarchy_snapshot()
    assert next(b for b in bosses(first) if b["session_id"] == "aging-session")["status"] == "active"
    assert any(w["id"] == "task-0" for w in workers(first))
    clock.return_value = NOW + 30
    body = refresh(server)
    assert body["generated_at"] == NOW + 30
    assert next(b for b in bosses(body) if b["session_id"] == "aging-session")["status"] == "idle"
    assert not any(w["id"] == "task-0" for w in workers(body))
    clock.return_value = NOW + 720
    assert not any(b.get("running") for b in bosses(refresh(server)))
    clock.return_value = NOW + 3601
    assert not bosses(refresh(server))


def test_cold_pollers_share_real_compute(hierarchy):
    server, _, _ = hierarchy
    original = server.get_hierarchy
    entered, release = threading.Event(), threading.Event()
    def delayed():
        entered.set()
        assert release.wait(5)
        return original()
    with mock.patch.object(server, "get_hierarchy", side_effect=delayed) as compute:
        results = []
        threads = [threading.Thread(target=lambda: results.append(server.hierarchy_snapshot())) for _ in range(6)]
        for thread in threads:
            thread.start()
        try:
            assert entered.wait(5)
            time.sleep(0.1)
        finally:
            release.set()
            for thread in threads:
                thread.join(10)
        assert len(results) == 6
        assert compute.call_count == 1


def test_event_racing_refresh_is_not_certified_as_cached(hierarchy):
    server, _, _ = hierarchy
    server.hierarchy_snapshot()
    original = server.get_hierarchy
    def racing():
        body = original()
        with server._db() as db:
            db.execute("UPDATE sessions SET n=102 WHERE session_id='sess0000-fixture'")
        return body
    with server._db() as db:
        db.execute("UPDATE sessions SET n=101 WHERE session_id='sess0000-fixture'")
    with mock.patch.object(server, "get_hierarchy", side_effect=racing):
        server.hierarchy_snapshot()
        wait_refresh(server)
    assert bosses(refresh(server))[0]["label"].startswith("102:")


def test_key_uses_one_read_only_connection_and_covering_index(hierarchy):
    server, _, _ = hierarchy
    server.hierarchy_snapshot()
    with mock.patch.object(server.sqlite3, "connect", wraps=server.sqlite3.connect) as connect:
        for _ in range(5):
            server._hier_change_key()
        assert connect.call_count == 0
    with pytest.raises(server.sqlite3.OperationalError, match="readonly"):
        server._hier_reader.execute("DELETE FROM events")
    plans = server._hier_reader.execute("EXPLAIN QUERY PLAN SELECT (SELECT MAX(id) FROM events), (SELECT COUNT(*) FROM events), data_version FROM pragma_data_version").fetchall()
    assert any("COVERING INDEX" in row[3] for row in plans)


def test_failed_refresh_is_throttled_and_key_errors_are_visible(hierarchy):
    server, _, _ = hierarchy
    first = server.hierarchy_snapshot()
    server._hier_attempt_at -= server.HIERARCHY_TTL_S
    with mock.patch.object(server, "_hier_change_key", side_effect=OSError("key unavailable")):
        with mock.patch.object(server, "get_hierarchy", side_effect=RuntimeError("compute unavailable")) as compute:
            server.hierarchy_snapshot()
            wait_refresh(server)
            for _ in range(10):
                body = server.hierarchy_snapshot()
                assert body["projects"] == first["projects"]
                assert "unavailable" in body["error"]
            assert compute.call_count == 1
    server._hier_attempt_at -= server.HIERARCHY_TTL_S
    assert "error" not in refresh(server)


def test_interrupted_compute_releases_single_flight(hierarchy):
    server, _, _ = hierarchy
    server._hier_refreshing = True
    with mock.patch.object(server, "get_hierarchy", side_effect=SystemExit("interrupted")):
        with pytest.raises(SystemExit):
            server._hier_refresh()
    assert not server._hier_refreshing
    assert server._hier_error == "hierarchy refresh interrupted"


def test_deleting_pipeline_invalidates_and_prunes_parse_cache(hierarchy):
    server, home, _ = hierarchy
    server.hierarchy_snapshot()
    pipeline = home / ".santaclaude/pipelines/fixture-0.json"
    pipeline.unlink()
    assert not any(w["id"] == "task-0" for w in workers(refresh(server)))
    assert pipeline not in server._hier_pipelines


@pytest.mark.parametrize("method", ["_json", "_html"])
@pytest.mark.parametrize("error", [BrokenPipeError, ConnectionResetError])
@pytest.mark.parametrize("stage", ["headers", "body"])
def test_disconnect_writes_log_one_debug_line_without_traceback(hierarchy, caplog, method, error, stage):
    server, home, _ = hierarchy
    handler = object.__new__(server.SantaDashboardHandler)
    handler.send_response = mock.Mock()
    handler.send_header = mock.Mock()
    handler.end_headers = mock.Mock(side_effect=error() if stage == "headers" else None)
    handler.wfile = mock.Mock()
    if stage == "body":
        handler.wfile.write.side_effect = error()
    page = home / "fixture.html"
    page.write_text("<p>fixture</p>")
    with caplog.at_level(logging.DEBUG, logger=server.__name__):
        if method == "_json":
            handler._json(200, {"fixture": True})
        else:
            handler._html(page)
    assert len(caplog.records) == 1
    assert caplog.records[0].exc_info is None
    assert "client disconnected" in caplog.text
    assert "Traceback" not in caplog.text


def test_connected_json_and_html_bytes_unchanged_and_other_errors_propagate(hierarchy):
    server, home, _ = hierarchy
    handler = object.__new__(server.SantaDashboardHandler)
    handler.send_response = mock.Mock()
    handler.send_header = mock.Mock()
    handler.end_headers = mock.Mock()
    handler.wfile = io.BytesIO()
    obj = {"unicode": "ทดสอบ", "projects": []}
    handler._json(200, obj)
    assert handler.wfile.getvalue() == json.dumps(obj).encode("utf-8")
    page = home / "fixture.html"
    page.write_text("<p>fixture</p>")
    handler.wfile = io.BytesIO()
    handler._html(page)
    assert handler.wfile.getvalue() == server.versioned_html(page)
    handler.wfile = mock.Mock()
    handler.wfile.write.side_effect = OSError("not a disconnect")
    with pytest.raises(OSError, match="not a disconnect"):
        handler._json(200, obj)

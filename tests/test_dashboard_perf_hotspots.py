from __future__ import annotations

import json
import os
import time
from unittest.mock import Mock

import pytest

from hierarchy_fixture import load_server
from test_agent_bus_store import T0, call, env, letter, ok, po, upsert


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    srv = load_server(tmp_path)
    yield srv
    if srv._hier_reader is not None:
        srv._hier_reader.close()


@pytest.fixture
def busy_thread(po, env):
    authored = ok(letter(po, "peer", frm="peer/boss", to="master/worker"))
    tid = authored["thread"]
    with po._tx() as c:
        c.executemany(
            "INSERT INTO messages (id, thread, from_addr, from_host, from_role, to_addr, to_host, kind, kclass, "
            "text, text_sha, created_at, updated_at, read_at) "
            "VALUES (?, ?, 'master/worker', 'master', 'worker', 'peer/boss', 'peer', 'turn_ended', 'peer', "
            "'noise', '', ?, ?, ?)",
            ((f"peer-{i}", tid, T0 + i, T0 + i, T0 if i % 2 else None) for i in range(1200)),
        )
    return authored


def test_busy_thread_summary_only_evaluates_warning_candidates(po, env, busy_thread, monkeypatch):
    tid = busy_thread["thread"]
    held, accepted, offline, queued, refused, unconfirmed, delivered = [
        ok(letter(po, "master", frm="master/worker", to=to, kind="answer", thread=tid, text=state))["id"]
        for state, to in [("held", "peer/boss"), ("accepted", "peer/boss"), ("offline", "master/worker"),
                          ("queued", "peer/boss"), ("refused", "peer/boss"), ("unconfirmed", "peer/boss"),
                          ("delivered", "peer/boss")]
    ]
    with po._tx() as c:
        c.executemany("UPDATE receipts SET state=?, reason=?, updated_at=? WHERE message_id=?", [
            ("held", "followup_failed", T0 + 1, held), ("accepted", None, T0 + 2, accepted),
            ("accepted", None, T0, offline), ("queued", None, T0, queued), ("refused", None, T0, refused),
            ("unconfirmed", None, T0, unconfirmed), ("delivered", None, T0, delivered),
        ])
        env.clock.advance(po.cfg["undelivered_after"] + 3)
        c.execute("INSERT INTO presence(host,last_poll_at) VALUES ('peer',?)", (env.clock(),))
    warning = Mock(wraps=po._delivery_warning)
    monkeypatch.setattr(po, "_delivery_warning", warning)
    start = time.perf_counter()
    summary, = ok(call(po, "GET", "threads", "peer"))["threads"]
    elapsed = time.perf_counter() - start
    assert (summary["count"], summary["unread"]) == (1208, 606)
    assert summary["delivery_attention"] == {"id": held, "from": "master/worker", "code": "followup_failed",
                                              "since": T0 + 1, "count": 2}
    assert warning.call_count <= 7
    assert elapsed < 0.25


def test_thread_exclude_peer_is_opt_in(po, busy_thread):
    query = {"thread": busy_thread["thread"]}
    original = ok(call(po, "GET", "thread", "peer", query))
    assert len(original["messages"]) == 1201
    assert ok(call(po, "GET", "thread", "peer", {**query, "exclude_peer": "0"})) == original
    filtered = ok(call(po, "GET", "thread", "peer", {**query, "exclude_peer": "1"}))
    keep_ids = {original["messages"][0]["id"]}
    assert filtered == {**original,
                        "messages": [original["messages"][0]],
                        "receipts": [r for r in original["receipts"] if r["id"] in keep_ids],
                        "events": [e for e in original["events"] if e["event"] == "system"]}
    assert filtered["messages"][0]["id"] == busy_thread["id"]


def test_ended_watch_subscribers_are_skipped_after_settle(po, env):
    peer = "master/worker"
    upsert(po, "master", {"address": peer, "status": "running"})
    for sid, status in [("done", "done"), ("failed", "failed"), ("live", "running"), ("dashboard-human", "done")]:
        upsert(po, "peer", {"session_id": sid, "status": status})
    for sid in ("done", "failed", "live", "dashboard-human", "unknown"):
        ok(call(po, "POST", "watch", "peer", {"subscriber": f"peer/{sid}", "peer": peer}))
    event = {"session_address": peer, "event": "turn_ended"}
    sent = ok(call(po, "POST", "events", "master", {**event, "id": "first"}))
    assert {item["to"] for item in sent["letters"]} == {
        "peer/live", "peer/dashboard-human", "peer/unknown", "peer/done", "peer/failed"}
    env.clock.advance(po.cfg['purge_settle_s'] + 1)
    sent = ok(call(po, "POST", "events", "master", {**event, "id": "second"}))
    assert {item["to"] for item in sent["letters"]} == {"peer/live", "peer/dashboard-human", "peer/unknown"}
    upsert(po, "peer", {"session_id": "done", "status": "running"})
    sent = ok(call(po, "POST", "events", "master", {**event, "id": "third"}))
    assert "peer/done" in {item["to"] for item in sent["letters"]}


def test_find_transcript_caches_misses_within_ttl(server, monkeypatch):
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(server.time, "monotonic", clock)
    rollout = Mock(return_value=None)
    pi = Mock(return_value=None)
    monkeypatch.setattr(server, "find_rollout", rollout)
    monkeypatch.setattr(server, "_pi_transcript", pi)
    assert server._find_transcript("new-session") is None
    clock.return_value += 29
    assert server._find_transcript("new-session") is None
    assert rollout.call_count == pi.call_count == 1
    clock.return_value += 2
    path = server.CLAUDE_PROJECTS / "project" / "new-session.jsonl"
    path.parent.mkdir(parents=True)
    path.touch()
    assert server._find_transcript("new-session") == path


def test_transcript_title_does_not_reread_head_on_append(server, tmp_path, monkeypatch):
    path = tmp_path / "pi.jsonl"
    noise = b'{"type":"message","message":{"role":"assistant","content":"' + b'x' * 1024 + b'"}}\n'

    def prompt(text):
        return (json.dumps({"type": "message", "message": {"role": "user", "content": text}}) + "\n").encode()

    path.write_bytes(prompt("First prompt") + noise * 1024)
    monkeypatch.setattr(server, "_find_transcript", lambda _: path)
    assert server.transcript_title("pi") == "First prompt"

    starts = []
    parser = server._title_from_lines

    def track(lines):
        def record():
            for i, line in enumerate(lines):
                if not i:
                    starts.append(line)
                yield line
        return parser(record())

    with monkeypatch.context() as m:
        m.setattr(server, "_title_from_lines", track)
        with path.open("ab") as f:
            f.write(prompt("Not the first prompt"))
        assert server.transcript_title("pi") == "First prompt"
        assert len(starts) == 1 and "First prompt" not in starts[0]
        with path.open("ab") as f:
            f.write(b'{"type":"custom-title","customTitle":"7: Renamed"}\n')
        assert server.transcript_title("pi") == "Renamed"

    path.write_bytes(prompt("Truncated"))
    assert server.transcript_title("pi") == "Truncated"
    replacement = tmp_path / "replacement.jsonl"
    replacement.write_bytes(prompt("Replacement") + noise * 1024)
    replacement.replace(path)
    assert server.transcript_title("pi") == "Replacement"


def test_pipeline_polls_skip_terminal_stale_stats(server, monkeypatch):
    directory = server.pipelines_dir()
    directory.mkdir(parents=True)
    now = time.time()
    for i in range(30):
        path = directory / f"old-{i}.json"
        path.write_text('{"status":"completed"}')
        os.utime(path, (now - 1000, now - 1000))
    live = directory / "live.json"
    live.write_text('{"status":"running","runner_pid":123,"launch_harness":"pi",'
                    '"tasks":[{"id":"step","status":"running"}]}')
    os.utime(live, (now - 1000, now - 1000))
    alive = Mock(return_value=True)
    monkeypatch.setattr(server, "_pid_alive", alive)
    assert len(server.get_worker_cards()) == 1
    before = server._hier_change_key()
    stat = Mock(wraps=server._hier_file_key)
    monkeypatch.setattr(server, "_hier_file_key", stat)
    assert server._hier_change_key() == before
    assert len(server.pipeline_files()) == 31
    assert len(server.get_worker_cards()) == 1
    alive.return_value = False
    assert server._hier_change_key() != before
    assert server.get_worker_cards() == []
    assert not any(args[0].name.startswith("old-") for args, _ in stat.call_args_list)
    replacement = directory / "replacement"
    replacement.write_text(live.read_text().replace('"step"', '"revived"'))
    replacement.replace(directory / "old-0.json")
    assert [c["id"] for c in server.get_worker_cards()] == ["revived"]


@pytest.mark.parametrize("error", [BrokenPipeError, ConnectionResetError])
def test_disconnect_closes_request_loop(server, monkeypatch, error):
    handler = object.__new__(server.SantaDashboardHandler)
    base = server.http.server.SimpleHTTPRequestHandler
    monkeypatch.setattr(base, "handle", Mock(side_effect=error))
    handler.handle()
    assert handler.close_connection is True

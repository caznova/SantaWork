"""Host side of a post-office purge (§6.7) over the REAL watcher, REAL Client/outbox, REAL PO and REAL HTTP.

The PO announces a purge only as `purged_threads: [thread]` in the poll body (no message/receipt/event rows: those
change rows are deleted with the thread). The host must consume it: drop queued local deliveries and not-yet-opened
spawns of that thread, never wake or open a session for it afterwards, and treat `409 purged` answers to queued
outbox writes as final with one warning per thread instead of one per row.
"""
from __future__ import annotations

import logging
import sys
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_agent_bus_live import FAST, PROJECT, agent_watcher, free_port, pair, stub, until  # noqa: E402,F401
from test_agent_bus_corefix_watcher import letter_msg, watcher  # noqa: E402


def purge(master, thread: str, *, delivered: bool = False) -> None:
    """Close and purge `thread` at the master PO through the production `purge_threads`."""
    if delivered:
        # The recipient's PO receipt already says delivered, while this host still holds the item locally (the
        # race the poll note must close). Without it the PO refuses with `undelivered` for a live recipient.
        master.rt.po._conn().execute("UPDATE messages SET delivered_at=updated_at WHERE thread=?", (thread,))
    res = master.rt.po.purge_threads([thread], min_age_hours=0, dry_run=False)
    assert [x["thread"] for x in res["purged"]] == [thread], res


def poll_once(w) -> dict:
    """Run the watcher's real poll loop for exactly one successful long-poll (the real HTTP request)."""
    real = w.client.request
    seen: dict = {}

    def once(method, path, *a, **kw):
        code, body = real(method, path, *a, **kw)
        if path == "poll":
            seen.update(body)
            w._stop.set()
        return code, body

    w._need_catchup = False
    with mock.patch.object(w.client, "request", side_effect=once):
        w._run_poll()
    w._stop.clear()
    return seen


def cursor_now(host) -> int:
    code, body = host.rt.client.request("GET", "poll", {"since": 0, "timeout": 0})
    assert code == 200, body
    return int(body["cursor"])


def test_poll_purge_drops_a_queued_chat_delivery_and_the_session_is_never_woken(pair):
    mac, master = pair()
    master.start(watcher=False)
    mac.start(watcher=False)
    sid = master.new_session("master side")
    sent = mac.ok("POST", "messages", {"to": f"master/{sid}", "kind": "request", "project": PROJECT,
                                       "text": "purged before delivery"})
    msg = letter_msg(master, sent["id"])
    w = watcher(master)
    try:
        w._on_message(msg)  # queued for the idle chat, not handed over yet
        assert w.db.one("SELECT state FROM items WHERE key=?", ("letter:" + sent["id"],))["state"] == "pending"
        mac.ok("POST", "threads/close", {"thread": sent["thread"]})
        w._cursor = cursor_now(master)
        purge(master, sent["thread"], delivered=True)
        body = poll_once(w)
        assert body.get("purged_threads") == [sent["thread"]] and not body.get("messages"), body
        n_inputs = len(master.inputs(sid))
        for _ in range(5):  # the real worker step: inq, retry sweep, spawns, delivery flush
            w._step()
        time.sleep(0.5)
        assert len(master.inputs(sid)) == n_inputs, "a purged thread's letter woke the session"
        assert not any("purged before delivery" in t for t in master.inputs(sid))
        assert w.db.one("SELECT state FROM items WHERE key=?", ("letter:" + sent["id"],))["state"] == "dropped"
        assert w.db.one("SELECT state FROM letters WHERE id=?", (sent["id"],))["state"] == "purged"
        # a replay of the letter (late poll page, catch-up) is never routed again
        w._on_message(msg)
        w._on_catchup({"threads": [{"thread": {"thread": sent["thread"]}, "messages": [msg]}]})
        w._step()
        assert w.db.one("SELECT COUNT(*) n FROM items WHERE state='pending'")["n"] == 0
        assert len(master.inputs(sid)) == n_inputs
    finally:
        w.db.close()


def test_reconnect_catchup_drops_queue_after_change_log_pruned(pair):
    mac, master = pair()
    master.start(watcher=False)
    mac.start(watcher=False)
    sid = master.new_session("reconnect")
    sent = mac.ok("POST", "messages", {"to": f"master/{sid}", "kind": "request", "project": PROJECT, "text": "old"})
    w = watcher(master)
    try:
        w._on_message(letter_msg(master, sent["id"]))
        mac.ok("POST", "threads/close", {"thread": sent["thread"]})
        purge(master, sent["thread"], delivered=True)
        master.rt.po._conn().execute("DELETE FROM changes")
        before = len(master.inputs(sid))
        w._delivery_ready = False
        w._step()
        assert len(master.inputs(sid)) == before
        w._handle_inq("catchup", w._catchup_walk())
        w._step()
        assert w.db.one("SELECT state FROM letters WHERE id=?", (sent["id"],))["state"] == "purged"
        assert len(master.inputs(sid)) == before
    finally:
        w.db.close()


def test_poll_purge_failure_does_not_ack_cursor_or_flush(pair):
    import sqlite3
    import pytest
    mac, master = pair()
    master.start(watcher=False)
    w = watcher(master)
    try:
        w._delivery_ready = True
        w._need_catchup = False
        w._inq.put(("poll", {"purged_threads": ["letter:test"]}))
        w._inq.put(("cursor", 42))
        with mock.patch.object(w, "_purge_notices", side_effect=sqlite3.OperationalError("locked")):
            with pytest.raises(sqlite3.OperationalError):
                w._step()
        with mock.patch.object(w, "_flush_all") as flush:
            w._step()
        assert w.db.kv_get("cursor") != "42"
        assert w._need_catchup and not w._delivery_ready and not flush.called
        assert w._is_purged("letter:test")
    finally:
        w.db.close()


def test_file_retraction_failure_is_retried(pair):
    import pytest
    mac, master = pair()
    master.start(watcher=False)
    w = watcher(master)
    try:
        w._add_item("target", "digest:letter:test", "digest", "fixture", [], None)
        with mock.patch.object(agent_watcher.os, "rename", side_effect=PermissionError("denied")) as rename:
            with pytest.raises(PermissionError):
                w._on_purged("letter:test")
        assert rename.call_count == 1
        with mock.patch.object(agent_watcher.os, "rename", side_effect=FileNotFoundError) as rename:
            w._on_purged("letter:test")
        assert rename.call_count == 1
        assert w.db.one("SELECT token FROM items")["token"] == "purged"
    finally:
        w.db.close()


def test_catchup_error_requests_retry_instead_of_wedging_gate(pair):
    import sqlite3
    import pytest
    mac, master = pair()
    master.start(watcher=False)
    w = watcher(master)
    try:
        w._delivery_ready = False
        w._need_catchup = False
        with mock.patch.object(w, "_on_catchup", side_effect=sqlite3.OperationalError("locked")):
            with pytest.raises(sqlite3.OperationalError):
                w._handle_inq("catchup", {})
        assert w._need_catchup is True
        w._handle_inq("catchup", w._catchup_walk())
        assert w._delivery_ready is True
    finally:
        w.db.close()


def test_peer_message_notice_drops_old_letter_but_accepts_new_pair_letter(pair):
    mac, master = pair()
    master.start(watcher=False)
    mac.start(watcher=False)
    sid = master.new_session("peer queue")
    sent = mac.ok("POST", "messages", {"to": f"master/{sid}", "kind": "request", "project": PROJECT, "text": "old"})
    msg = letter_msg(master, sent["id"])
    w = watcher(master)
    try:
        w._on_message(msg)
        w._handle_inq("poll", {"purged_messages": [sent["id"]]})
        assert not w._is_purged(sent["thread"])
        assert w.db.one("SELECT state FROM letters WHERE id=?", (sent["id"],))["state"] == "purged"
        w._on_message(msg)
        fresh = mac.ok("POST", "messages", {"thread": sent["thread"], "to": f"master/{sid}", "kind": "question", "project": PROJECT, "text": "new"})
        w._on_message(letter_msg(master, fresh["id"]))
        assert w.db.one("SELECT state FROM items WHERE key=?", ("letter:" + fresh["id"],))["state"] == "pending"
        import json
        with w.db.tx() as c:
            c.execute("INSERT INTO spawns(letter_id,thread,spawn_kind,session_id,claim_rid,state) VALUES (?,?,'worker','new-session','new-rid','claiming')", (fresh["id"], sent["thread"]))
        w._add_item(sid, "mixed", "digest", "fixture", [sent["id"], fresh["id"]], None)
        real_digest = w._digest
        def unlocked_digest(*args, **kwargs):
            assert not w.db.conn().in_transaction, "rendering can perform network I/O"
            return real_digest(*args, **kwargs)
        with mock.patch.object(w, "_digest", side_effect=unlocked_digest):
            w._handle_inq("catchup", {"purged_messages": [sent["id"]]})
        assert w.db.one("SELECT state FROM spawns WHERE letter_id=?", (fresh["id"],))["state"] == "claiming"
        mixed = w.db.one("SELECT state,letter_ids FROM items WHERE key='mixed'")
        assert mixed["state"] == "pending" and json.loads(mixed["letter_ids"]) == [fresh["id"]]
    finally:
        w.db.close()


def test_poll_purge_ends_a_pending_local_spawn_and_a_replay_never_opens_one(pair):
    mac, master = pair()
    master.start(watcher=False)
    mac.start(watcher=False)
    sent = mac.ok("POST", "messages", {"to": "host:master", "kind": "request", "project": PROJECT,
                                       "text": "spawn me later"})
    msg = letter_msg(master, sent["id"])
    w = watcher(master)
    try:
        with mock.patch.object(w, "_spawn_models_now", return_value=[]):
            w._on_message(msg)
            w._advance_spawns()  # no live model yet: the local claim waits, nothing reached the PO
        assert w.db.one("SELECT state FROM spawns WHERE letter_id=?", (sent["id"],))["state"] == "claiming"
        mac.ok("POST", "threads/close", {"thread": sent["thread"]})
        w._cursor = cursor_now(master)
        purge(master, sent["thread"])
        assert poll_once(w).get("purged_threads") == [sent["thread"]]
        for _ in range(5):
            w._step()
        row = w.db.one("SELECT state, sent FROM spawns WHERE letter_id=?", (sent["id"],))
        assert (row["state"], row["sent"]) == ("purged", 0), dict(row)
        assert not [r for r in master.rt.client.outbox_rows() if r["sub"].startswith("spawn-claim")]
        w._on_catchup({"threads": [{"thread": {"thread": sent["thread"]}, "messages": [msg]}]})
        w._advance_spawns()
        assert master.mail_sessions() == []
        assert w.db.one("SELECT COUNT(*) n FROM spawns WHERE state IN ('claiming','granted','spawned')")["n"] == 0
    finally:
        w.db.close()


def _offline(host):
    """Point the host's real client at a closed port so writes stay queued (the PO is still running)."""
    po_url = host.rt.client.po_url
    host.rt.client.po_url = f"http://127.0.0.1:{free_port()}/api/agents/po"
    return po_url


def test_poll_purge_discards_queued_outbox_writes_for_the_thread_with_a_final_answer(pair):
    mac, master = pair()
    master.start(watcher=False)
    mac.start(watcher=False)
    keep = mac.ok("POST", "messages", {"to": "host:master", "kind": "request", "project": PROJECT, "text": "keep"})
    gone = mac.ok("POST", "messages", {"to": "host:master", "kind": "request", "project": PROJECT, "text": "gone"})
    mac.ok("POST", "threads/close", {"thread": gone["thread"]})
    po_url = _offline(mac)
    c = mac.rt.client
    rid = c.enqueue("messages", {"to": "host:master", "kind": "answer", "thread": gone["thread"], "text": "late"})
    other = c.enqueue("messages", {"to": "host:master", "kind": "answer", "thread": keep["thread"], "text": "kept"})
    purge(master, gone["thread"])
    w = watcher(mac)
    try:
        w._handle_inq("poll", {"purged_threads": [gone["thread"]]})
        assert c.result(rid) == (409, {"error": "purged", "thread": gone["thread"], "discarded": True})
        assert [r["uuid"] for r in c.outbox_rows() if r["sub"] == "messages"] == [other]
        assert c.status()["purged_total"] == 1
    finally:
        c.po_url = po_url
        c.kick.set()
        w.db.close()
    until(lambda: c.result(other), what="the other thread's write still lands")
    assert c.result(other)[0] == 200


def test_queued_writes_refused_409_purged_are_final_with_one_warning_per_thread(pair, caplog):
    mac, master = pair()
    master.start(watcher=False)
    mac.start(watcher=False)
    sent = mac.ok("POST", "messages", {"to": "host:master", "kind": "request", "project": PROJECT, "text": "x"})
    mac.ok("POST", "threads/close", {"thread": sent["thread"]})
    po_url = _offline(mac)
    c = mac.rt.client
    rids = [c.enqueue("messages", {"to": "host:master", "kind": kind, "thread": sent["thread"], "text": kind})
            for kind in ("answer", "question", "done")]
    purge(master, sent["thread"])
    caplog.set_level(logging.WARNING, logger="santaclaude.agent_bus")
    c.po_url = po_url
    c.kick.set()
    c.wake.set()
    until(lambda: all(c.result(r) for r in rids), what="every queued write got a final answer")
    assert [c.result(r)[0] for r in rids] == [409, 409, 409]
    assert all(c.result(r)[1]["error"] == "purged" for r in rids)
    assert not [r for r in c.outbox_rows() if r["uuid"] in rids], "a purged write must never be retried"
    warned = [r for r in caplog.records if r.name == "santaclaude.agent_bus" and r.levelno == logging.WARNING
              and ("purged" in r.getMessage())]
    assert len(warned) == 1, [r.getMessage() for r in warned]
    assert c.status()["purged_total"] == 3

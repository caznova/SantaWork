"""Purge exercises the production post office with a real SQLite database."""
from __future__ import annotations

import importlib.util
import json
import os
import stat
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("purge_store", Path(__file__).resolve().parents[1] / "dashboard/agent_bus_store.py")
store = importlib.util.module_from_spec(spec)
spec.loader.exec_module(store)


@pytest.fixture
def po(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "confirm_operator", lambda review: True)
    p = store.PostOffice(tmp_path / "po.db", clock=lambda: 1_800_000_000.0)
    p._known_hosts = lambda: {"peer": "x", "master": "y", "other": "z"}
    p._mail_keys = {h: "a" * 64 for h in p._known_hosts()}
    yield p
    p.close()


def call(po, method, route, data, host="peer"):
    if route in ("thread/reopen", "thread/continue", "thread/close"):
        data = {"by": "dashboard-human", **data}
        data.update(po._approve(host, {"action": route.split("/")[1], "body": data})[1])
    if method == "POST" and route.startswith("spawn-claim"):
        data = dict(data, mail_proof=store.route_proof("a" * 64, host, route, data))
    if method == "POST" and route == "messages":
        data = dict(data, session_proof=store.session_proof("a" * 64, data))
    return po.dispatch(method, route, host, data)


def send(po, ident, thread=None, kind="request"):
    d = {"id": ident, "to": "master/worker", "kind": kind, "text": "fixture", "project": "fixture"}
    if thread:
        d["thread"] = thread
    return call(po, "POST", "messages", d)


def terminal(po, ident):
    code, result = send(po, ident)
    assert code == 200
    thread = result["thread"]
    assert send(po, ident + "-done", thread, "done")[0] == 200
    return thread


def test_all_threads_derived_status_and_guards(po):
    done = [terminal(po, f"id{i}") for i in range(55)]
    active = send(po, "active")[1]["thread"]
    gone = send(po, "gone")[1]["thread"]
    call(po, "POST", "sessions/upsert", {"batch": [{"session_id": "worker", "status": "running"}]}, "master")
    c = po._conn()
    c.execute("UPDATE messages SET delivered_at=updated_at WHERE thread IN (?,?)", (active, gone))
    call(po, "POST", "sessions/upsert", {"batch": [{"session_id": "worker", "status": "done"}]}, "master")
    c = po._conn()
    c.execute("UPDATE threads SET updated_at=updated_at-50000")
    c.execute("UPDATE threads SET updated_at=1800000000 WHERE thread=?", (done[1],))
    # A pending claim is protected even if the thread is terminal.
    c.execute("INSERT INTO thread_sessions(claim_id,thread,host,letter_id,spawn_kind,hop,state,active,created_at,expires_at) "
              "VALUES ('claim',?,'master','x','worker',1,'pending',1,0,1)", (done[2],))
    # Summary derives recipient-gone, rather than using the stored requested value.
    result = po.purge_threads(stale=True, dry_run=True, protect=[done[0]])
    picked = {x["thread"]: x["status"] for x in result["purged"]}
    skipped = {x["thread"]: x["reason"] for x in result["skipped"]}
    assert len(picked) > 50 and picked[gone] == "recipient-gone"
    assert skipped[done[0]] == "protected" and skipped[done[1]] == "young"
    assert skipped[done[2]] == "active_claim"
    assert active in picked  # same ended recipient, so summary is recipient-gone
    assert c.execute("SELECT COUNT(*) FROM threads").fetchone()[0] == 57
    assert not (po.db_path.parent / "purged").exists()


def test_export_replay_and_unrelated_unchanged(po):
    victim = terminal(po, "victim")
    other = terminal(po, "other")
    c = po._conn()
    c.execute("UPDATE threads SET updated_at=updated_at-50000")
    before = tuple(c.execute("SELECT * FROM threads WHERE thread=?", (other,)).fetchone())
    result = po.purge_threads([victim], dry_run=False)
    path = Path(result["export_path"])
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    exported = json.loads(path.read_text())["threads"][0]
    assert exported["thread"]["thread"] == victim and len(exported["messages"]) == 2
    for table in ("threads", "messages", "receipts", "thread_sessions", "events"):
        assert c.execute(f"SELECT COUNT(*) FROM {table} WHERE thread=?", (victim,)).fetchone()[0] == 0
    assert tuple(c.execute("SELECT * FROM threads WHERE thread=?", (other,)).fetchone()) == before
    assert send(po, "victim") == (409, {"error": "purged"})
    assert send(po, "new-reply", victim, "done") == (409, {"error": "purged"})
    for route in ("thread/reopen", "thread/continue", "thread/close"):
        assert call(po, "POST", route, {"thread": victim}) == (409, {"error": "purged"})
    assert po._conn().execute("SELECT COUNT(*) FROM threads WHERE thread=?", (victim,)).fetchone()[0] == 0


def test_catchup_retains_tombstones_after_change_log_pruning(po):
    victim = terminal(po, "victim")
    po._conn().execute("UPDATE threads SET updated_at=updated_at-50000")
    po.purge_threads([victim], dry_run=False)
    po._conn().execute("DELETE FROM changes")
    for host in ("peer", "master"):
        code, page = call(po, "GET", "catchup", {}, host)
        assert code == 200 and page["purged_threads"] == [victim]
    assert call(po, "GET", "catchup", {}, "other")[1]["purged_threads"] == []


def test_export_failure_rolls_back(po, monkeypatch):
    victim = terminal(po, "victim")
    po._conn().execute("UPDATE threads SET updated_at=updated_at-50000")
    def fail(*args):
        raise OSError("export failure")
    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match="export failure"):
        po.purge_threads([victim], dry_run=False)
    assert po._conn().execute("SELECT COUNT(*) FROM threads WHERE thread=?", (victim,)).fetchone()[0] == 1
    assert po._conn().execute("SELECT COUNT(*) FROM purged_threads").fetchone()[0] == 0


def test_human_label_does_not_authorize_purge_or_reopen(po):
    tid = terminal(po, "preview")
    _age(po)
    assert po.purge_threads([tid])["dry_run"] is True
    assert po.dispatch("POST", "thread/purge", "peer", {"threads": [tid]})[1]["dry_run"] is True
    for route, data in (("purge", {"threads": [tid], "dry_run": False}), ("reopen", {"thread": tid})):
        data.update(by="dashboard-human", confirmed_action=route, human_proof="0" * 64)
        assert po.dispatch("POST", "thread/" + route, "peer", data) == (403, {"error": "human_only"})
    assert po._conn().execute("SELECT 1 FROM threads WHERE thread=?", (tid,)).fetchone()


def test_http_auth_party_and_open(po):
    victim = terminal(po, "victim")
    open_thread = send(po, "open")[1]["thread"]
    po._conn().execute("UPDATE threads SET updated_at=updated_at-50000")
    assert call(po, "POST", "threads/purge", {"threads": [victim]}, "other") == (403, {"error": "not_party"})
    assert call(po, "POST", "threads/purge", {"threads": [victim], "by": "worker"}) == (403, {"error": "human_only"})
    code, result = call(po, "POST", "thread/purge", {"threads": [open_thread], "dry_run": True})
    assert code == 200 and result["skipped"][0]["reason"] == "open_status"
    assert call(po, "POST", "thread/purge", {"threads": [victim]}, "unknown") == (401, {"error": "unauthorized"})

def _age(po):
    po._conn().execute("UPDATE threads SET updated_at=updated_at-50000")

def test_event_hinting_purged_thread_still_records_lifecycle(po):
    victim = terminal(po, "victim")
    _age(po)
    assert po.purge_threads([victim], dry_run=False)["purged"]
    call(po, "POST", "sessions/upsert", {"batch": [{"session_id": "worker", "status": "running"}]}, "master")
    code, _ = call(po, "POST", "events", {"id": "end1", "session_address": "master/worker", "event": "session_ended",
                                          "thread": victim}, "master")
    assert code == 200  # was 409 purged: the hint must not drop the lifecycle event
    row = po._conn().execute("SELECT state, ended_at FROM sessions WHERE address='master/worker'").fetchone()
    assert row["state"] == "ended" and row["ended_at"] is not None
    ev = po._conn().execute("SELECT thread FROM events WHERE id='end1'").fetchone()
    assert ev is not None and ev["thread"] is None
    # a hint to a thread that never existed is still a client error
    assert call(po, "POST", "events", {"id": "end2", "session_address": "master/worker", "event": "turn_ended",
                                       "thread": "letter:nope"}, "master")[0] == 404

def _claim(po, thread, session, created_at, state="ended", active=None):
    po._conn().execute(
        "INSERT INTO thread_sessions(claim_id,thread,host,letter_id,spawn_kind,hop,session,state,active,created_at,expires_at) "
        "VALUES (?,?,'master','x','worker',1,?,?,?,?,?)",
        (f"c-{session}-{created_at}", thread, session, state, active, created_at, created_at + 1))

def test_recent_claim_and_live_origin_keep_thread(po):
    recent, live, safe = terminal(po, "recent"), terminal(po, "live"), terminal(po, "safe")
    for sid in ("liveorigin", "deadorigin"):
        call(po, "POST", "sessions/upsert", {"batch": [{"session_id": sid, "status": "running"}]}, "master")
    call(po, "POST", "sessions/upsert", {"batch": [{"session_id": "deadorigin", "status": "done"}]}, "master")
    _age(po)
    now = po.clock()
    _claim(po, recent, "master/deadorigin1", now - 600)           # inside the hourly spawn-rate window
    _claim(po, live, "master/liveorigin", now - 90000)            # old claim, but its session still runs
    _claim(po, safe, "master/deadorigin", now - 90000)            # old claim, session finally ended
    skipped = {x["thread"]: x["reason"] for x in po.purge_threads(stale=True, dry_run=True)["skipped"]}
    assert skipped[recent] == "recent_claim" and skipped[live] == "live_origin" and safe not in skipped

def test_resumed_peer_session_is_never_silenced(po):
    for sid, host in (("sub", "peer"), ("peer", "master")):
        call(po, "POST", "sessions/upsert", {"batch": [{"session_id": sid, "status": "running"}]}, host)
    call(po, "POST", "watch", {"subscriber": "peer/sub", "peer": "master/peer"})
    _, ev = call(po, "POST", "events", {"id": "e1", "session_address": "master/peer", "event": "turn_ended"}, "master")
    tid = ev["letters"][0]["thread"]
    po._conn().execute("UPDATE messages SET delivered_at=1 WHERE thread=?", (tid,))
    _age(po)
    now = po.clock()
    # Subscriber is live; the peer ended but resumed (ended_at alone is not final).
    call(po, "POST", "sessions/upsert", {"batch": [{"session_id": "peer", "status": "done", "ended_at": now}]}, "master")
    po._conn().execute("UPDATE sessions SET status='running', state='busy' WHERE address='master/peer'")
    assert po.purge_threads([tid], dry_run=True)["skipped"][0]["reason"] == "peer_live"
    # a session whose later activity is only visible through last_seen / a post-end event is also kept
    po._conn().execute("UPDATE sessions SET status='done', state='ended', last_seen=? WHERE address='master/peer'", (now + 60,))
    assert po.purge_threads([tid], dry_run=True)["skipped"][0]["reason"] == "peer_live"
    po._conn().execute("UPDATE sessions SET last_seen=NULL WHERE address='master/peer'")
    po._conn().execute("INSERT INTO events(id,host,session_address,event,created_at) VALUES ('late','master','master/peer','turn_started',?)", (now + 60,))
    assert po.purge_threads([tid], dry_run=True)["skipped"][0]["reason"] == "peer_live"
    po._conn().execute("DELETE FROM events WHERE id='late'")
    assert po.purge_threads([tid], dry_run=True)["purged"][0]["thread"] == tid  # one finally ended: allowed

def test_undelivered_letter_for_live_recipient_keeps_thread(po):
    victim = terminal(po, "victim")
    call(po, "POST", "sessions/upsert", {"batch": [{"session_id": "worker", "status": "running"}]}, "master")
    _age(po)
    # worker is live and the done letter's receipt is not delivered: a watcher may still be holding it
    assert po.purge_threads([victim], dry_run=True)["skipped"][0]["reason"] in ("undelivered", "open_status")
    po._conn().execute("UPDATE messages SET delivered_at=1 WHERE thread=?", (victim,))
    assert po.purge_threads([victim], dry_run=True)["purged"][0]["thread"] == victim


def test_approval_expiry_replay_and_exact_stale_set(po):
    first = terminal(po, "approved")
    _age(po)
    request = {"stale": True, "dry_run": False, "by": "dashboard-human", "client_id": "purge-once"}

    def approval():
        code, token = po.dispatch("POST", "approval", "peer", {"action": "purge", "body": request})
        assert code == 200
        return {**request, **token}

    proof = approval()
    assert po.dispatch("POST", "thread/purge", "peer", dict(proof, dry_run=True))[1]["dry_run"]
    second = terminal(po, "later")
    po._conn().execute("UPDATE threads SET updated_at=updated_at-50000 WHERE thread=?", (second,))
    assert po.dispatch("POST", "thread/purge", "peer", proof)[0] == 403
    assert len(po.purge_threads(stale=True)["purged"]) == 2
    proof = approval()
    now = po.clock()
    po.clock = lambda: now + 61
    assert po.dispatch("POST", "thread/purge", "peer", proof)[0] == 403
    proof = approval()
    code, applied = po.dispatch("POST", "thread/purge", "peer", proof)
    assert code == 200 and {r["thread"] for r in applied["purged"]} == {first, second}
    assert po.dispatch("POST", "thread/purge", "peer", proof)[0] == 403
    empty = approval()
    assert po.dispatch("POST", "thread/purge", "peer", empty)[0] == 200
    assert po.dispatch("POST", "thread/purge", "peer", empty)[0] == 403

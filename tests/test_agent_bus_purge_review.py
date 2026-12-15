"""Regression cases from the independent purge safety review."""
from __future__ import annotations

from test_agent_bus_purge import po, call, terminal, _age


def test_resumed_recipient_is_not_purgeable(po):
    for host, sid in (("peer", "boss"), ("master", "worker")):
        call(po, "POST", "sessions/upsert", {"batch": [{"session_id": sid, "status": "running"}]}, host)
    _, sent = call(po, "POST", "messages", {"id": "request", "from_session_id": "boss", "to": "master/worker", "kind": "request", "project": "p", "text": "fixture"})
    call(po, "POST", "receipts", {"id": "request", "recipient": "master/worker", "state": "delivered"}, "master")
    call(po, "POST", "sessions/upsert", {"batch": [{"session_id": "worker", "status": "done", "ended_at": po.clock()}]}, "master")
    call(po, "POST", "sessions/upsert", {"batch": [{"session_id": "worker", "status": "running", "state": "busy"}]}, "master")
    _age(po)
    result = po.purge_threads([sent["thread"]], dry_run=False)
    assert not result["purged"] and result["skipped"][0]["reason"] == "recipient_resumed"


def test_third_host_gets_poll_and_durable_catchup_notice(po):
    tid = terminal(po, "third")
    call(po, "POST", "messages", {"id": "copy", "thread": tid, "to": "other/worker", "kind": "progress", "text": "fixture"})
    _age(po)
    assert po.purge_threads([tid], dry_run=False)["purged"]
    assert call(po, "GET", "poll", {"since": 0}, "other")[1]["purged_threads"] == [tid]
    po._conn().execute("DELETE FROM changes")
    assert call(po, "GET", "catchup", {}, "other")[1]["purged_threads"] == [tid]


def test_claim_of_purged_thread_returns_terminal_purged(po):
    tid = terminal(po, "claim")
    _age(po)
    po.purge_threads([tid], dry_run=False)
    assert call(po, "POST", "spawn-claim", {"thread": tid, "letter_id": "claim", "spawn_kind": "worker"}, "master") == (409, {"error": "purged"})


def test_peer_event_replay_after_audit_pruning_cannot_resurrect(po):
    call(po, "POST", "sessions/upsert", {"batch": [{"session_id": "sub", "status": "done"}]})
    call(po, "POST", "sessions/upsert", {"batch": [{"session_id": "peer", "status": "done"}]}, "master")
    call(po, "POST", "watch", {"subscriber": "peer/sub", "peer": "master/peer"})
    event = {"id": "old-event", "session_address": "master/peer", "event": "session_ended"}
    _, body = call(po, "POST", "events", event, "master")
    tid = body["letters"][0]["thread"]
    _age(po)
    assert po.purge_threads([tid], dry_run=False)["purged"]
    po._conn().execute("DELETE FROM events WHERE id='old-event'")
    code, replay = call(po, "POST", "events", event, "master")
    assert code == 200 and replay["letters"] == []
    assert po._conn().execute("SELECT 1 FROM threads WHERE thread=?", (tid,)).fetchone() is None


def test_purged_origin_keeps_resumed_worker_hop(po):
    tid = terminal(po, "origin")
    call(po, "POST", "sessions/upsert", {"batch": [{"session_id": "origin", "status": "done"}]}, "master")
    po._conn().execute("INSERT INTO thread_sessions(claim_id,thread,host,letter_id,spawn_kind,hop,session,state,created_at,expires_at) VALUES ('origin',?,'master','origin','worker',2,'master/origin','ended',0,1)", (tid,))
    _age(po)
    assert po.purge_threads([tid], dry_run=False)["purged"]
    call(po, "POST", "sessions/upsert", {"batch": [{"session_id": "origin", "status": "running"}]}, "master")
    code, result = call(po, "POST", "messages", {"id": "resumed", "from_session_id": "origin", "to": "host:peer", "kind": "request", "project": "p", "text": "fixture"}, "master")
    assert code == 409 and result["error"] == "hop_limit"

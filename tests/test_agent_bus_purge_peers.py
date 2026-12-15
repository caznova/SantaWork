"""Peer status purge uses real deterministic peer-thread generation."""
from __future__ import annotations

from test_agent_bus_purge import po, call


def test_peer_guard_and_new_session_pair(po):
    call(po, "POST", "sessions/upsert", {"batch": [{"session_id": "sub", "status": "running"}]})
    call(po, "POST", "sessions/upsert", {"batch": [{"session_id": "peer", "status": "running"}]}, "master")
    assert call(po, "POST", "watch", {"subscriber": "peer/sub", "peer": "master/peer"})[0] == 200
    code, event = call(po, "POST", "events", {"id": "event1", "session_address": "master/peer", "event": "turn_ended"}, "master")
    assert code == 200
    tid = event["letters"][0]["thread"]
    assert tid.startswith("letter:peer-")
    po._conn().execute("UPDATE threads SET updated_at=updated_at-50000")
    dry = po.purge_threads([tid], dry_run=True)
    assert dry["skipped"][0]["reason"] == "peer_live"
    call(po, "POST", "sessions/upsert", {"batch": [{"session_id": "peer", "status": "done"}]}, "master")
    # One party finally ended is enough; aliases, not a permanent thread tombstone, bar old mail.
    old_id = "peer-note"
    assert call(po, "POST", "messages", {"id": old_id, "thread": tid, "to": "peer/sub", "kind": "progress", "text": "old"}, "master")[0] == 200
    po._conn().execute("UPDATE threads SET updated_at=updated_at-50000 WHERE thread=?", (tid,))
    po._conn().execute("UPDATE messages SET delivered_at=1 WHERE thread=?", (tid,))
    assert po.purge_threads([tid], dry_run=False)["purged"][0]["thread"] == tid
    assert po._conn().execute("SELECT 1 FROM purged_threads WHERE thread=?", (tid,)).fetchone() is None
    assert call(po, "POST", "messages", {"id": old_id, "to": "peer/sub", "kind": "progress", "text": "old"}, "master") == (409, {"error": "purged"})
    # A new event for the resumed pair may recreate the deterministic thread.
    call(po, "POST", "sessions/upsert", {"batch": [{"session_id": "peer", "status": "running"}]}, "master")
    _, late = call(po, "POST", "events", {"id": "event2", "session_address": "master/peer", "event": "turn_ended"}, "master")
    assert len(late["letters"]) == 1 and late["letters"][0]["thread"] == tid
    call(po, "POST", "sessions/upsert", {"batch": [{"session_id": "newpeer", "status": "running"}]}, "master")
    call(po, "POST", "watch", {"subscriber": "peer/sub", "peer": "master/newpeer"})
    _, new = call(po, "POST", "events", {"id": "event3", "session_address": "master/newpeer", "event": "turn_ended"}, "master")
    assert len(new["letters"]) == 1 and new["letters"][0]["thread"] != tid

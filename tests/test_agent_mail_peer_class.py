"""Authored progress survives automatic peer events: real HTTP, watchers, temp HOME and stub claude."""
from __future__ import annotations

import json
import threading
import time

import pytest

from test_agent_bus_live import PROJECT, agent_watcher, pair, stub, thread_view, until  # noqa: F401


def test_legacy_pending_peer_slot_is_moved_without_touching_progress(tmp_path):
    path = tmp_path / "watcher.db"
    ledger = agent_watcher._Ledger(path)
    with ledger.tx() as c:
        for lid, kind in (("p", "progress"), ("e", "turn_ended")):
            c.execute("INSERT INTO letters(id, kind, state) VALUES (?,?,'pending')", (lid, kind))
            c.execute("INSERT INTO items(target, key, kind, text, letter_ids, state) VALUES "
                      "('sender',?,'status',?,?,'pending')",
                      (f"status:letter:t:{lid}", kind, json.dumps([lid])))
    ledger.close()
    reopened = agent_watcher._Ledger(path)
    try:
        rows = reopened.q("SELECT key, kind, text FROM items ORDER BY n")
        assert [tuple(r) for r in rows] == [("status:letter:t:p", "status", "progress"),
                                           ("peer:letter:t:e", "peer", "turn_ended")]
    finally:
        reopened.close()


def message(host, mid: str) -> dict:
    code, body = host.rt.client.read_full("messages", {"id": mid})
    assert code == 200, body
    return body["message"]


def event(host, peer: str, thread: str, kind: str, recap: str = "") -> None:
    code, body = host.rt.client.write("events", {"session_address": peer, "thread": thread,
                                                "event": kind, "recap": recap})
    assert code == 200, body


def test_opened_boss_progress_survives_turn_end_and_restart(pair, monkeypatch):
    mac, master = pair()
    master.start()
    mac.start(peer_note_interval=0.2)
    sid = mac.new_session("original sender")
    gate = threading.Event()
    flush = mac.rt.watcher._flush_chat
    monkeypatch.setattr(mac.rt.watcher, "_flush_chat", lambda target: flush(target)
                        if target != sid or gate.is_set() else None)
    req = mac.ok("POST", "messages", {"from_session_id": sid, "to": "host:master", "kind": "request",
                                       "project": PROJECT, "text": "open a boss for peer class regression"})
    boss = until(lambda: master.mail_sessions("worker"), what="opened boss")[0]
    until(lambda: master.inputs(boss), what="boss received request")
    master.wait_idle(boss)
    until(lambda: any(m["kind"] == "progress" and m["text"] == f"opened session master/{boss}"
                      for m in thread_view(mac, req["thread"])["messages"]), what="opened progress accepted")
    # Flush the real turn-end first, then post milestones and the next pair of lifecycle events.
    until(lambda: any(m["kind"] == "turn_ended" for m in thread_view(mac, req["thread"])["messages"]),
          what="boss turn ended")
    base = {"from_session_id": boss, "to": f"peer/{sid}", "thread": req["thread"]}
    started = master.ok("POST", "messages", {**base, "kind": "started", "text": "worker started milestone"})
    master.ok("POST", "messages", {**base, "kind": "progress", "text": "first authored progress"})
    text = "real progress revision three: " + "full authored details must survive. " * 8
    progress = master.ok("POST", "messages", {**base, "kind": "progress", "text": text})
    peer = f"master/{boss}"
    event(master, peer, req["thread"], "turn_ended", "separate automatic recap")
    event(master, peer, req["thread"], "turn_started")
    stored = message(mac, progress["id"])
    assert (stored["kind"], stored["revision"], stored["text"]) == ("progress", 3, text)
    until(lambda: mac.rt.watcher.db.one("SELECT 1 FROM letters WHERE id=? AND revision=?",
                                       (progress["id"], 3)), what="progress queued")
    until(lambda: any("turn_started" in r["text"] for r in mac.rt.watcher._pending(sid)
                      if r["kind"] == "peer"), what="latest peer queued independently")
    pending = mac.rt.watcher._pending(sid)
    status = [r for r in pending if r["kind"] == "status"]
    peers = [r for r in pending if r["kind"] == "peer"]
    assert len(status) == len(peers) == 1
    assert json.loads(status[0]["revs"]) == {progress["id"]: 3}
    assert progress["id"] not in json.loads(peers[0]["revs"])
    gate.set()
    until(lambda: any(text in t for t in mac.inputs(sid)), what="full progress delivered")
    until(lambda: message(mac, progress["id"])["read_at"], what="progress read receipt")
    inputs = "\n".join(mac.inputs(sid))
    assert "worker started milestone" in inputs and "[Agent mail peer event]" in inputs
    assert "turn_started" in inputs
    # Receipts travel as separate outbox rows, one POST each, in pending-item order — the `started` letter's
    # item was created last (the opened note and the boss's own turn_started beat it into the ledger), so its
    # read receipt is applied at the PO after the progress one. No atomic visibility: wait for it.
    until(lambda: message(mac, started["id"])["read_at"], what="started read receipt")
    code, receipts = mac.rt.client.read_full("receipts", {"id": progress["id"]})
    assert code == 200
    history = receipts["receipts"][0]["history"]
    assert {(h["state"], h.get("revision")) for h in history} >= {("delivered", 3), ("read", 3)}
    mac.wait_idle(sid)
    before = len(mac.inputs(sid))
    event(master, peer, req["thread"], "turn_ended", "peer alone never wakes")
    time.sleep(1)
    assert len(mac.inputs(sid)) == before


def test_catchup_displays_each_peer_revision_it_acknowledges(pair):
    mac, master = pair()
    master.start(watcher=False)
    mac.start(watcher=False)
    sid = mac.new_session("multi-peer subscriber")
    peers = ("master/first-peer", "master/second-peer")
    req = mac.ok("POST", "messages", {"from_session_id": sid, "to": peers[0], "kind": "request",
                                       "project": PROJECT, "text": "shared thread"})
    for i, peer in enumerate(peers):
        code, reply = master.rt.client.write("messages", master.rt.client.session_message({"from": peer, "to": f"peer/{sid}",
            "thread": req["thread"], "kind": "progress", "text": f"authored by peer {i}"}))
        assert code == 200, reply
        mac.ok("POST", "watch", {"address": peer, "as_session_id": sid})
        event(master, peer, req["thread"], "turn_ended", f"recap from peer {i}")
    incoming = [m for m in thread_view(mac, req["thread"])["messages"] if m["from"] in peers]
    assert len(incoming) == 4
    before = len(mac.inputs(sid))
    mac.stop()
    mac.start()
    got = until(lambda: mac.inputs(sid)[before:], what="multi-peer digest")
    assert len(got) == 1
    for m in incoming:
        assert m["text"] in got[0]
        until(lambda m=m: message(mac, m["id"])["read_at"], what="shown revision read")


@pytest.mark.parametrize("catchup", [False, True])
def test_progress_and_peer_each_coalesce_without_cross_receipts(pair, monkeypatch, catchup):
    mac, master = pair()
    master.start(watcher=False)
    mac.start(watcher=not catchup, peer_note_interval=0.2)
    sid = mac.new_session("subscriber")
    gate = threading.Event()
    if not catchup:
        flush = mac.rt.watcher._flush_chat
        monkeypatch.setattr(mac.rt.watcher, "_flush_chat", lambda target: flush(target) if gate.is_set() else None)
    peer = "master/peer-boss"
    code, body = master.rt.client.write("sessions/upsert", {"batch": [{"address": peer, "role": "boss",
        "origin": "chat", "status": "idle", "name": "peer"}]})
    assert code == 200, body
    req = mac.ok("POST", "messages", {"from_session_id": sid, "to": peer, "kind": "request",
                                       "project": PROJECT, "text": "subscribe to peer"})
    for i in range(30):
        code, progress = master.rt.client.write("messages", master.rt.client.session_message({"from": peer, "to": f"peer/{sid}",
            "thread": req["thread"], "kind": "progress", "text": f"authored update {i + 1}"}))
        assert code == 200, progress
    for i in range(20):
        event(master, peer, req["thread"], "turn_ended", f"automatic recap {i + 1}")
    incoming = [m for m in thread_view(mac, req["thread"])["messages"] if m["from"] == peer]
    assert len(incoming) == 2
    status, = [m for m in incoming if m["kind_class"] == "status"]
    note, = [m for m in incoming if m["kind_class"] == "peer"]
    assert (status["revision"], status["text"]) == (30, "authored update 30")
    assert (note["revision"], note["text"]) == (20, "automatic recap 20")
    # A peer receipt cannot close or mark the separate authored revision read.
    code, body = mac.rt.client.write("receipts", {"id": note["id"], "recipient": f"peer/{sid}",
                                                 "state": "delivered", "revision": 20})
    assert code == 200, body
    assert message(mac, status["id"])["delivered_at"] is None
    assert message(mac, status["id"])["read_at"] is None
    before = len(mac.inputs(sid))
    if catchup:
        mac.stop()
        mac.start(peer_note_interval=0.2)
    else:
        until(lambda: mac.rt.watcher.db.one("SELECT 1 FROM letters WHERE id=? AND revision=20", (note["id"],)),
              what="all peer updates observed")
        gate.set()
    got = until(lambda: [t for t in mac.inputs(sid)[before:] if "authored update 30" in t], what="latest delivered")
    assert "automatic recap 20" in got[0]
    assert ("Agent mail digest" in got[0]) == catchup
    until(lambda: message(mac, status["id"])["read_at"] and message(mac, note["id"])["read_at"],
          what="both independent rows read")
    mac.wait_idle(sid)
    time.sleep(0.5)
    assert len(mac.inputs(sid)) == before + 1

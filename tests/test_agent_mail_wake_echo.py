"""Regression: peer-event wake/echo storm between two dashboard chats (E2E S4, 2026-10-23).

Real code end to end (two dashboards, real watchers, real HTTP, temp HOMEs). The `claude` stub also does what the
real CLI's hooks do for a dashboard chat subprocess: every turn writes raw UserPromptSubmit/Stop hook payloads and,
because each chat turn is its own `claude -p` process, a raw SessionEnd payload into that HOME's agent-bus spool.

Before the fix the watcher forwarded that SessionEnd of a still-registered chat as `session_ended`, and every
peer-event status letter (turn_ended/session_ended/...) woke the subscriber on its own; the woken subscriber's turn
ended with another SessionEnd, which woke the peer again: an endless ~peer_note_interval ping-pong.

Contract now: a registered dashboard chat ends only when it leaves the chat registry (svc_chat's stream supplies
its turn events); a peer-event note never wakes a session by itself, it waits (latest state per peer) and rides
along with the next real wake (letter, digest, progress/note mail, pipeline, alert). CLI SessionEnd is unchanged.
"""
from __future__ import annotations

import json
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_agent_bus_live import (FAST, PROJECT, _events_db, _spool, http_json, pair, stub,  # noqa: E402,F401
                                 until)

FASTER = {**FAST, "peer_note_interval": 0.2}
OBSERVE_S = 8.0


def raw_hooks(host) -> None:
    p = host.home / "stub.json"
    cfg = json.loads(p.read_text())
    cfg["raw_hooks"] = True
    p.write_text(json.dumps(cfg))


def po_events(host, addr: str) -> list[dict]:
    code, body = host.rt.client.read_full("events", {"session": addr, "limit": 200})
    assert code == 200, body
    return body.get("events") or []


def pending_items(host, sid: str) -> list[dict]:
    """Pending delivery items, without quiet receipt notes (those never wake a session either)."""
    return [dict(r) for r in host.rt.watcher.db.q(
        "SELECT * FROM items WHERE target=? AND state='pending' AND kind!='receipt' ORDER BY n", (sid,))]


def test_chat_subprocess_session_end_and_peer_notes_never_wake_alone(pair):
    mac, master = pair()
    master.start(**FASTER)
    mac.start(**FASTER)
    for h in (mac, master):
        raw_hooks(h)
    s = mac.new_session("mac boss")
    w = master.new_session("master boss")
    sent = mac.ok("POST", "messages", {"from_session_id": s, "to": f"master/{w}", "kind": "request",
                                       "project": PROJECT, "text": "one piece of work"})
    until(lambda: any("one piece of work" in t for t in master.inputs(w)), what="request delivered (real wake)")
    master.wait_idle(w)
    # the raw hooks really ran for both chat subprocesses
    for h, sid in ((mac, s), (master, w)):
        until(lambda h=h: h.rt.watcher._st["spool_lines"] >= 3, what=f"{h.name} spool ingested")

    # ---- N peer_note_interval cycles: nothing but the request may wake anyone
    t0 = time.monotonic()
    while time.monotonic() - t0 < OBSERVE_S:
        time.sleep(1.0)
        print(f"[wake-echo] t={time.monotonic() - t0:4.1f}s peer/{s[:8]} inputs={len(mac.inputs(s))} "
              f"master/{w[:8]} inputs={len(master.inputs(w))}", flush=True)
    mac_in, master_in = mac.inputs(s), master.inputs(w)
    print(f"[wake-echo] mac inputs: {[t[:70] for t in mac_in]}", flush=True)
    print(f"[wake-echo] master inputs: {[t[:70] for t in master_in]}", flush=True)
    assert len(mac_in) == 1, f"mac chat woken {len(mac_in) - 1} extra time(s) by peer notes"
    assert len(master_in) == 2, f"master chat woken {len(master_in) - 2} extra time(s) by peer notes"
    # a still-registered chat is not ended, whatever its subprocess's SessionEnd hook says
    for addr in (f"master/{w}", f"peer/{s}"):
        ends = [e for e in po_events(master, addr) if e["event"] == "session_ended"]
        assert ends == [], (addr, ends)
    assert w in master.registry() and s in mac.registry()
    # the master turn-end note is not lost: it waits for the mac chat's next real wake
    waiting = pending_items(mac, s)
    assert [(i["kind"], i["peer"]) for i in waiting] == [("peer", f"master/{w}")], waiting
    assert "[Agent mail peer event] master/" in waiting[0]["text"]

    # ---- CLI/desktop sessions: a raw SessionEnd still ends them (unchanged)
    cli = str(uuid.uuid4())
    _events_db(mac.home, cli, age=30)
    _spool(mac.bus, {"hook_event_name": "SessionEnd", "session_id": cli, "reason": "prompt_input_exit"})
    until(lambda: mac.rt.watcher.db.one("SELECT 1 FROM cli_ended WHERE sid=?", (cli,)), what="cli_ended")
    until(lambda: [e for e in po_events(mac, f"peer/{cli}") if e["event"] == "session_ended"],
          what="CLI session_ended at the PO")

    # ---- the real end of a chat (removed from the registry) -> one true session_ended, still no wake alone
    before = len(mac.inputs(s))
    code, res = http_json("POST", f"{master.dash.url}/api/svc/chat/delete", {"session_id": w})
    assert code == 200, res
    until(lambda: [e for e in po_events(master, f"master/{w}") if e["event"] == "session_ended"],
          what="session_ended after registry removal")
    until(lambda: any("session_ended" in i["text"] for i in pending_items(mac, s)), what="ended note pending")
    time.sleep(1.5)
    assert len(mac.inputs(s)) == before, "a session_ended note alone woke the subscriber"
    assert [i["kind"] for i in pending_items(mac, s)] == ["peer"]

    # ---- the next real letter wakes once and carries the waiting peer note with it
    master.ok("POST", "messages", {"to": f"peer/{s}", "kind": "answer", "thread": sent["thread"],
                                   "text": "real mail after the peer ended"})
    got = until(lambda: [t for t in mac.inputs(s)[before:] if "real mail after the peer ended" in t],
                what="real wake")
    assert len(mac.inputs(s)) == before + 1
    assert f"[Agent mail peer event] master/{w}" in got[0] and "session_ended" in got[0]
    assert all(i["kind"] == "peer" for i in pending_items(mac, s))
    assert mac.mail_sessions() == [] and master.mail_sessions() == []


def test_real_progress_mail_still_wakes_and_carries_the_waiting_peer_note(pair):
    """Real status mail (started/progress/note) keeps its wake semantics while a peer note from the same sender
    waits: they are separate PO slots (class `status` vs class `peer`), so progress neither overwrites nor is
    overwritten by the peer note, and the waiting peer recap rides along with the progress wake."""
    mac, master = pair()
    master.start(watcher=False)
    mac.start(**FASTER)
    s = mac.new_session("subscriber")
    peer = "master/peer-boss-1"
    master.rt.client.write("sessions/upsert", {"batch": [{"address": peer, "role": "boss", "origin": "chat",
                                                          "status": "idle", "name": "peer boss"}]})
    mac.ok("POST", "watch", {"address": peer, "as_session_id": s})
    before = len(mac.inputs(s))
    assert master.rt.client.write("events", {"session_address": peer, "event": "turn_ended",
                                             "recap": "finished step one"})[0] == 200
    until(lambda: mac.rt.watcher.db.q("SELECT 1 FROM letters WHERE from_addr=?", (peer,)), what="peer letter seen")
    time.sleep(1.5)
    assert len(mac.inputs(s)) == before, "a turn_ended peer note alone woke the subscriber"
    assert [i["kind"] for i in pending_items(mac, s)] == ["peer"]
    # a peer-event letter's thread: the progress mail from that peer lands in its own (status-class) slot
    lid = json.loads(pending_items(mac, s)[0]["letter_ids"])[0]
    thread = mac.rt.watcher.db.one("SELECT thread FROM letters WHERE id=?", (lid,))["thread"]
    code, res = master.rt.client.write("messages", master.rt.client.session_message({"from": peer, "to": f"peer/{s}", "kind": "progress",
                                                    "thread": thread, "text": "real progress 50%"}))
    assert code == 200, res
    got = until(lambda: [t for t in mac.inputs(s)[before:] if "real progress 50%" in t], what="progress wakes")
    assert len(mac.inputs(s)) == before + 1 and "[Agent mail from master/" in got[0]
    # the waiting peer recap was not superseded: it is included with the real progress wake (peer note first)
    assert "[Agent mail peer event] master/" in got[0] and "finished step one" in got[0], got[0]
    assert got[0].index("[Agent mail peer event]") < got[0].index("[Agent mail from master/")

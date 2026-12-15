"""Revision-aware acknowledgements (phase-1 blocker): a delivered/read ack of an OLD revision must never mark the
replacement read and drop it. Real code end to end over test_agent_bus_live's two-host fixture: real PO over HTTP,
real Client outbox, real Watcher + svc_chat with the stub `claude`, the real compiled CLI.

Rule under test (docs/agent-bus.md, "Revision-aware acknowledgements"): `body_rev` = the revision at which a letter's
kind+text last changed. An ack naming revision < body_rev is stale and changes nothing; an identical-text bump keeps
body_rev, so the delivered body's ack still counts. An ack without a revision (legacy) acknowledges the current one.
"""
from __future__ import annotations

import http.server
import json
import os
import sys
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_agent_bus_live import (FAST, PROJECT, _events_db, agent_watcher, http_json, pair, stub,  # noqa: E402,F401
                                 until)
from test_agent_bus_integration import cli  # noqa: E402

def po(host, method, sub, data=None):
    if method == "POST" and sub == "messages" and data and (data.get("from") or data.get("from_session_id")):
        data = host.rt.client.session_message(data)
    return host.rt.client.request(method, sub, data or {}, timeout=10)

def ok(host, method, sub, data=None):
    code, body = po(host, method, sub, data)
    assert code == 200, (code, body)
    return body

def message(host, mid):
    return ok(host, "GET", "messages", {"id": mid})["message"]

def receipt(host, mid):
    return ok(host, "GET", "receipts", {"id": mid})["receipts"][0]

def start_pair(pair):
    mac, master = pair()
    master.start(watcher=False)
    mac.start(watcher=False)
    return mac, master

def thread_to(mac, master, to="peer/boss", sender="master/worker"):
    """A thread whose status letters go master -> mac (mac is the recipient host that acknowledges)."""
    req = ok(mac, "POST", "messages", {"from": to, "to": sender, "kind": "request", "project": PROJECT,
                                       "text": "work", "id": "req-" + uuid.uuid4().hex[:8]})
    return req["thread"]

# ---------------------------------------------------------------- PO: stale acks never mark a replaced body read
def test_checker_acknowledges_once_on_original_thread(pair):
    mac, master = start_pair(pair)
    thread = thread_to(mac, master)
    reply = {"from": "master/worker", "to": "peer/boss", "thread": thread, "text": "verified"}
    code, err = po(master, "POST", "messages", dict(reply, id="bad-note", kind="note"))
    assert code == 409 and err["error"] == "note_requires_checker"
    done = ok(master, "POST", "messages", dict(reply, id="finished", kind="done"))
    claim = ok(mac, "POST", "spawn-claim", {"thread": thread, "letter_id": done["id"],
                                             "spawn_kind": "checker", "session_address": "peer/check"})
    ok(mac, "POST", f"spawn-claim/{claim['claim_id']}/opened", {"session_address": "peer/check"})
    note = dict(reply, id="ack", kind="note", **{"from": "peer/check", "to": "master/worker"})
    assert master.rt.po.dispatch("POST", "messages", "peer", note)[0] == 403
    assert mac.api("POST", "messages", {"from_session_id": "check", "kind": "note", "to": "master/worker",
                                        "thread": thread, "text": "spoofed"})[0] == 403
    ack = message(mac, ok(mac, "POST", "messages", note)["id"])
    assert (ack["kind"], ack["to"], ack["sender_spawn_kind"]) == ("note", "master/worker", "checker")
    code, err = po(mac, "POST", "messages", dict(reply, id="again", kind="note", **{"from": "peer/check", "to": "master/worker"}))
    assert code == 409 and err["error"] == "checker_limit"

def test_stale_read_of_replaced_revision_keeps_the_replacement_unread(pair):
    mac, master = start_pair(pair)
    thread = thread_to(mac, master)
    p1 = ok(master, "POST", "messages", {"from": "master/worker", "to": "peer/boss", "kind": "progress",
                                         "thread": thread, "text": "rev one", "id": "pa1"})
    p2 = ok(master, "POST", "messages", {"from": "master/worker", "to": "peer/boss", "kind": "progress",
                                         "thread": thread, "text": "rev two", "id": "pa2"})
    assert p2["id"] == p1["id"] and p2["revision"] == 2
    res = ok(mac, "POST", "read", {"ids": [p1["id"]], "revisions": {p1["id"]: 1}})  # the reader saw rev one
    assert res["read"] == [] and res["skipped"][0]["error"] == "stale_revision"
    m = message(mac, p1["id"])
    assert m["read_at"] is None and (m["revision"], m["body_rev"], m["text"]) == (2, 2, "rev two")
    # the chain is still open: the next update coalesces into the same unread letter (nothing was dropped)
    p3 = ok(master, "POST", "messages", {"from": "master/worker", "to": "peer/boss", "kind": "progress",
                                         "thread": thread, "text": "rev three", "id": "pa3"})
    assert p3["id"] == p1["id"] and p3["revision"] == 3
    # acknowledging the revision actually shown works, and starts a new chain
    ok(mac, "POST", "read", {"ids": [{"id": p1["id"], "revision": 3}]})
    assert message(mac, p1["id"])["read_at"] is not None
    r = receipt(mac, p1["id"])
    assert (r["state"], r["revision"]) == ("read", 3)

def test_stale_delivered_and_read_receipts_do_not_touch_the_replacement(pair):
    mac, master = start_pair(pair)
    thread = thread_to(mac, master)
    p1 = ok(master, "POST", "messages", {"from": "master/worker", "to": "peer/boss", "kind": "progress",
                                         "thread": thread, "text": "first body", "id": "pb1"})
    base = {"id": p1["id"], "recipient": "peer/boss"}
    ok(mac, "POST", "receipts", {**base, "state": "delivered", "revision": 1})
    ok(master, "POST", "messages", {"from": "master/worker", "to": "peer/boss", "kind": "progress",
                                    "thread": thread, "text": "second body", "id": "pb2"})
    m = message(mac, p1["id"])
    assert m["delivered_at"] is None and m["body_rev"] == 2  # the replacement is not delivered yet
    late = ok(mac, "POST", "receipts", {**base, "state": "delivered", "revision": 1})  # late ack of the old body
    assert late["stale"] is True and late["changed"] is False
    read1 = ok(mac, "POST", "receipts", {**base, "state": "read", "revision": 1})
    assert read1["stale"] is True
    m = message(mac, p1["id"])
    assert m["read_at"] is None and m["delivered_at"] is None
    r = receipt(mac, p1["id"])  # mac does not poll here: a stored `accepted` renders as `queued`
    assert r.get("stored_state", r["state"]) == "accepted"
    ok(mac, "POST", "receipts", {**base, "state": "delivered", "revision": 2})
    ok(mac, "POST", "receipts", {**base, "state": "read", "revision": 2})
    r = receipt(mac, p1["id"])
    assert (r["state"], r["revision"]) == ("read", 2)
    assert [(h["state"], h.get("revision")) for h in r["history"]] == \
        [("accepted", None), ("delivered", 1), ("delivered", 2), ("read", 2)]

def test_identical_text_bump_keeps_body_rev_so_the_delivered_body_can_be_read(pair):
    mac, master = start_pair(pair)
    thread = thread_to(mac, master)
    body = {"from": "master/worker", "to": "peer/boss", "kind": "progress", "thread": thread, "text": "same"}
    p1 = ok(master, "POST", "messages", {**body, "id": "pc1"})
    ok(mac, "POST", "receipts", {"id": p1["id"], "recipient": "peer/boss", "state": "delivered", "revision": 1})
    p2 = ok(master, "POST", "messages", {**body, "id": "pc2"})
    m = message(mac, p1["id"])
    assert (p2["revision"], m["revision"], m["body_rev"]) == (2, 2, 1)
    assert m["delivered_at"] is not None  # an identical body does not undo the delivery
    ok(mac, "POST", "read", {"ids": [p1["id"]], "revisions": {p1["id"]: 1}})
    assert message(mac, p1["id"])["read_at"] is not None

def test_legacy_read_without_revision_still_acknowledges_the_current_letter(pair):
    mac, master = start_pair(pair)
    thread = thread_to(mac, master)
    for i in range(3):
        p = ok(master, "POST", "messages", {"from": "master/worker", "to": "peer/boss", "kind": "progress",
                                            "thread": thread, "text": f"legacy {i}", "id": f"pd{i}"})
    assert ok(mac, "POST", "read", {"ids": [p["id"]]})["read"] == [p["id"]]
    assert message(mac, p["id"])["read_at"] is not None
    assert receipt(mac, p["id"])["revision"] == 3
    code, body = po(mac, "POST", "read", {"ids": [p["id"]], "revisions": {p["id"]: 0}})
    assert code == 400 and body["error"] == "invalid:revision"

def test_dashboard_read_route_forwards_observed_revisions(pair):
    mac, master = start_pair(pair)
    thread = thread_to(mac, master)
    p1 = ok(master, "POST", "messages", {"from": "master/worker", "to": "peer/boss", "kind": "progress",
                                         "thread": thread, "text": "seen", "id": "pe1"})
    ok(master, "POST", "messages", {"from": "master/worker", "to": "peer/boss", "kind": "progress",
                                    "thread": thread, "text": "unseen", "id": "pe2"})
    res = mac.ok("POST", "read", {"ids": [p1["id"]], "revisions": {p1["id"]: 1}})
    assert res["read"] == [] and res["skipped"][0]["error"] == "stale_revision"
    assert message(mac, p1["id"])["read_at"] is None
    code, body = mac.api("POST", "read", {"ids": [p1["id"]], "revisions": {p1["id"]: "1"}})
    assert code == 400

# ---------------------------------------------------------------- watcher: the delivered rev 1 read never drops rev 2
def test_read_of_injected_rev1_does_not_mark_replacing_rev2_read_and_rev2_is_delivered_once(pair):
    """The known gap: progress rev 1 is injected; while the session works on it the sender replaces the body (rev 2,
    same letter id). The session's first assistant event marks rev 1 read. Old code: that read marked the letter
    (now rev 2) read at the PO and the watcher never delivered rev 2 (a delivered progress letter was not routed
    again) -> rev 2 lost. Now: the read names revision 1 (stale), rev 2 is routed into the one status slot and
    delivered exactly once at the turn end, then read as revision 2."""
    mac, master = pair()
    master.start()
    mac.start()
    w = master.new_session("recipient")
    # sender = peer/dashboard-human: no turn events of its own share this letter's coalescing key
    req = mac.ok("POST", "messages", {"to": f"master/{w}", "kind": "request", "project": PROJECT, "text": "start"})
    until(lambda: receipt(mac, req["id"])["state"] == "read", what="request read")
    master.wait_idle(w)
    p1 = mac.ok("POST", "messages", {"to": f"master/{w}", "kind": "progress",
                                     "thread": req["thread"], "text": "progress one @@sleep=3@@"})
    assert p1["revision"] == 1
    until(lambda: any("progress one" in t for t in master.inputs(w)), what="rev 1 injected")
    until(lambda: receipt(mac, p1["id"])["state"] == "delivered", what="rev 1 delivered")
    p2 = mac.ok("POST", "messages", {"to": f"master/{w}", "kind": "progress",
                                     "thread": req["thread"], "text": "progress two"})
    assert p2["id"] == p1["id"] and p2["revision"] == 2   # coalesced into the delivered, unread letter
    assert master.busy(w)                                  # still working on rev 1: its read is still to come
    until(lambda: any("progress two" in t for t in master.inputs(w)), timeout=25, what="rev 2 delivered")
    master.wait_idle(w)
    until(lambda: receipt(mac, p1["id"]).get("revision") == 2 and receipt(mac, p1["id"])["state"] == "read",
          what="rev 2 read")
    time.sleep(1.5)
    texts = master.inputs(w)
    assert sum("progress one" in t for t in texts) == 1 and sum("progress two" in t for t in texts) == 1
    hist = [(h["state"], h.get("revision")) for h in receipt(mac, p1["id"])["history"]]
    assert ("read", 1) not in hist and hist[-1] == ("read", 2), hist
    assert ("delivered", 1) in hist and ("delivered", 2) in hist, hist
    m = message(mac, p1["id"])
    assert m["read_at"] is not None and m["text"] == "progress two"

# ---------------------------------------------------------------- CLI: `msg read` acknowledges what it printed
class _RaceProxy:
    """Real CLI -> this proxy -> the real dashboard. Right before forwarding the CLI's POST read, the sender replaces
    the letter's body at the PO: the deterministic version of "a new revision lands between fetch and ack"."""

    def __init__(self, target: str, before_read) -> None:
        self.posts: list[dict] = []
        me = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):  # noqa: A002
                return

            def _go(self, method):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}") if method == "POST" else None
                if method == "POST" and urllib.parse.urlparse(self.path).path == "/api/agents/read":
                    me.posts.append(body)
                    before_read()
                code, obj = http_json(method, target + self.path, body)
                raw = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):  # noqa: N802
                self._go("GET")

            def do_POST(self):  # noqa: N802
                self._go("POST")

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()

def test_real_cli_msg_read_sends_the_printed_revision_and_a_later_replacement_stays_unread(pair):
    mac, master = start_pair(pair)
    thread = thread_to(mac, master)
    p1 = ok(master, "POST", "messages", {"from": "master/worker", "to": "peer/boss", "kind": "progress",
                                         "thread": thread, "text": "printed body", "id": "pf1"})

    def sender_replaces():
        ok(master, "POST", "messages", {"from": "master/worker", "to": "peer/boss", "kind": "progress",
                                        "thread": thread, "text": "replacement body", "id": "pf2"})

    proxy = _RaceProxy(mac.dash.url, sender_replaces)
    try:
        real_url = mac.dash.url
        mac.dash.url = proxy.url  # cli() points SANTA_DASHBOARD_URL at host.dash.url
        out = cli(mac, "msg", "read", thread).stdout
    finally:
        mac.dash.url = real_url
        proxy.close()
    assert "printed body" in out
    assert proxy.posts and proxy.posts[0]["revisions"][p1["id"]] == 1, proxy.posts
    m = message(mac, p1["id"])
    assert m["read_at"] is None and m["text"] == "replacement body" and m["revision"] == 2
    # reading again prints and acknowledges revision 2
    out = cli(mac, "msg", "read", thread).stdout
    assert "replacement body" in out and message(mac, p1["id"])["read_at"] is not None

# ---------------------------------------------------------------- at-most-once ambiguity is visible to the sender
def test_unknown_chat_handover_outcome_posts_held_handover_outcome_unknown(pair):
    mac, master = pair()
    master.start(watcher=False)
    mac.start(watcher=False)
    s = mac.new_session("mac boss")
    w = master.new_session("master side")
    sent = mac.ok("POST", "messages", {"from_session_id": s, "to": f"master/{w}", "kind": "request",
                                       "project": PROJECT, "text": "maybe lost"})
    real = master.chat.handle_post_send

    def send_then_raise(body, **kw):
        real(body, **kw)
        raise RuntimeError("connection reset after the write")

    dw = agent_watcher.Watcher(master.rt.client, master.chat, master.rt.events_db, master.rt.pipelines_dir, **FAST)
    try:
        dw._on_message({**message(master, sent["id"]), "to_host": "master"})
        with mock.patch.object(master.chat, "handle_post_send", send_then_raise):
            dw._flush_chat(w)
        assert dw.db.one("SELECT state FROM letters WHERE id=?", (sent["id"],))["state"] == "unconfirmed"
        until(lambda: master.rt.client.depth() == 0, what="outbox flushed")
    finally:
        dw.db.close()
    r = until(lambda: [r for r in [receipt(mac, sent["id"])] if r["state"] == "held"], what="held receipt")[0]
    assert r["reason"] == "handover_outcome_unknown"

def test_stale_cli_claim_posts_held_hook_claim_unacknowledged(pair):
    mac, master = pair()
    cli_sid = str(uuid.uuid4())
    _events_db(mac.home, cli_sid, age=300)  # live, idle CLI session
    master.start(watcher=False)
    mac.start()
    sent = master.ok("POST", "messages", {"to": f"peer/{cli_sid}", "kind": "request", "project": PROJECT,
                                          "text": "for the cli"})
    deliver = mac.bus / "deliver" / f"{cli_sid}.json"
    until(lambda: deliver.exists(), what="delivery file")
    os.rename(deliver, deliver.parent / f"{cli_sid}.{uuid.uuid4().hex[:8]}.taken")  # the hook claims, then dies
    r = until(lambda: [x for x in [receipt(master, sent["id"])] if x["reason"] == "hook_claim_unacknowledged"],
              timeout=FAST["taken_stale"] + 15, what="held hook_claim_unacknowledged")[0]
    assert r["state"] == "held"
    assert [h["reason"] for h in r["history"] if h["state"] == "held"] == ["idle_cli_session",
                                                                           "hook_claim_unacknowledged"]

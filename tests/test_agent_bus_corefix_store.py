"""PO core fixes (dashboard/agent_bus_store.py) over real HTTP: peer events as peer-class letters, durable catch-up
snapshots, offline queued receipts, subagent role.

Reuses test_agent_bus_live's two-host fixture: master is the post office (its real listener on a loopback port),
mac talks to it through its real Client; nothing is mocked and no watcher runs, so the tests are the only reader.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_agent_bus_live import PROJECT, pair, stub  # noqa: E402,F401


def po(host, method, sub, data=None):
    if method == "POST" and sub == "messages" and data and (data.get("from") or data.get("from_session_id")):
        data = host.rt.client.session_message(data)
    return host.rt.client.request(method, sub, data or {}, timeout=10)


def ok(host, method, sub, data=None):
    code, body = po(host, method, sub, data)
    assert code == 200, (code, body)
    return body


def inbox(host, **q):
    return ok(host, "GET", "inbox", {"agent": f"host:{host.name}", **q})["messages"]


def start_pair(pair, **limits):
    mac, master = pair(limits=limits or None)
    master.start(watcher=False)
    mac.start(watcher=False)
    return mac, master


# ---------------------------------------------------------------- 2. peer events are peer-class letters
def test_peer_events_become_peer_letters_separate_from_the_progress_row(pair):
    mac, master = start_pair(pair)
    boss, peer = "peer/boss1", "master/s1"
    req = ok(mac, "POST", "messages", {"from": boss, "to": peer, "kind": "request", "project": PROJECT,
                                       "text": "do it", "id": "r1"})
    thread = req["thread"]
    cur = ok(mac, "GET", "poll", {"since": 0})["cursor"]
    ok(master, "POST", "messages", {"from": peer, "to": boss, "kind": "progress", "thread": thread,
                                    "text": "step 1", "id": "p1"})
    # event WITHOUT a thread: inferred from the subscribed conversation (auto-watch from the request)
    ev = ok(master, "POST", "events", {"session_address": peer, "event": "turn_ended", "id": "e1",
                                       "recap": "finished the first part"})
    assert ev["letters"] and ev["letters"][0]["thread"] == thread
    letters = [m for m in inbox(mac) if m["from"] == peer and m["thread"] == thread]
    assert len(letters) == 2, letters  # progress (status class) and the peer event (peer class): separate rows
    status = next(m for m in letters if m["id"] == "p1")
    peer_row = next(m for m in letters if m["id"] != "p1")
    # the progress row is untouched by the peer event
    assert (status["kind"], status["revision"], status["text"]) == ("progress", 1, "step 1")
    assert [e["kind"] for e in status["changelog"]] == ["progress"]
    assert (peer_row["kind"], peer_row["revision"], peer_row["text"]) == ("turn_ended", 1, "finished the first part")
    assert [e["kind"] for e in peer_row["changelog"]] == ["turn_ended"]
    # a failed event is an informational `stopped` letter (kind `failed` would be spawnable by a checker);
    # it replaces the peer row in place and never touches the progress row
    ok(master, "POST", "events", {"session_address": peer, "event": "failed", "id": "e2", "recap": "crashed"})
    after = [m for m in inbox(mac) if m["from"] == peer and m["thread"] == thread]
    assert len(after) == 2
    assert next(m for m in after if m["id"] == "p1")["revision"] == 1
    peer_row = next(m for m in after if m["id"] != "p1")
    assert (peer_row["kind"], peer_row["revision"]) == ("stopped", 2)
    # delivery is by letter only: the poll carries both messages, never a separate peer-event record
    polled = ok(mac, "GET", "poll", {"since": cur})
    assert sorted(m["id"] for m in polled["messages"]) == sorted(m["id"] for m in after) and polled["events"] == []
    # the audit row stays
    assert [e["id"] for e in ok(mac, "GET", "events", {"session": peer})["events"]] == ["e1", "e2"]
    # independent read chains: reading the progress letter leaves the peer row unread (it keeps coalescing) ...
    ok(mac, "POST", "read", {"ids": ["p1"]})
    ok(master, "POST", "events", {"session_address": peer, "event": "turn_started", "id": "e3"})
    again = [m for m in inbox(mac) if m["from"] == peer and m["thread"] == thread]
    assert len(again) == 2
    assert next(m for m in again if m["id"] != "p1")["revision"] == 3
    # ... and a new progress after that read starts a NEW status chain; the peer row is not affected
    ok(master, "POST", "messages", {"from": peer, "to": boss, "kind": "progress", "thread": thread,
                                    "text": "step 2", "id": "p2"})
    chain = [m for m in inbox(mac) if m["from"] == peer and m["thread"] == thread]
    assert len(chain) == 3
    assert next(m for m in chain if m["id"] == "p2")["revision"] == 1
    # reading the peer row starts a new peer chain without touching the unread progress row
    pid = next(m["id"] for m in chain if m["id"] not in ("p1", "p2"))
    ok(mac, "POST", "read", {"ids": [pid]})
    ok(master, "POST", "events", {"session_address": peer, "event": "turn_ended", "id": "e4", "recap": "next"})
    last = [m for m in inbox(mac) if m["from"] == peer and m["thread"] == thread]
    assert len(last) == 4
    assert next(m for m in last if m["id"] == "p2")["revision"] == 1
    assert sorted(m["revision"] for m in last if m["kind"] in ("turn_ended", "turn_started", "stopped")) == [1, 3]


def test_explicit_watch_without_a_thread_gets_one_stable_peer_thread(pair):
    mac, master = start_pair(pair)
    boss, peer = "peer/boss2", "master/s2"
    ok(mac, "POST", "watch", {"subscriber": boss, "peer": peer})
    for i, event in enumerate(["turn_started", "turn_ended", "waiting_on_user"]):
        ok(master, "POST", "events", {"session_address": peer, "event": event, "id": f"w{i}", "recap": f"r{i}"})
    letters = [m for m in inbox(mac) if m["from"] == peer]
    assert len(letters) == 1 and letters[0]["revision"] == 3 and letters[0]["kind"] == "waiting_on_user"
    thread = letters[0]["thread"]
    assert thread.startswith("letter:") and len(thread) <= 107
    ok(mac, "POST", "read", {"ids": [letters[0]["id"]]})
    ok(master, "POST", "events", {"session_address": peer, "event": "session_ended", "id": "w9"})
    assert {m["thread"] for m in inbox(mac) if m["from"] == peer} == {thread}  # same deterministic thread
    view = ok(mac, "GET", "thread", {"thread": thread})
    assert view["thread"]["count"] == 2 and view["thread"]["status"] not in ("requested", "in_progress", "blocked")


def test_peer_letters_never_wake_the_sender_host_with_receipts(pair):
    mac, master = start_pair(pair)
    ok(mac, "POST", "watch", {"subscriber": "peer/boss3", "peer": "master/s3"})
    cur = ok(master, "GET", "poll", {"since": 0})["cursor"]
    ok(master, "POST", "events", {"session_address": "master/s3", "event": "turn_ended", "id": "n1", "recap": "x"})
    ok(master, "POST", "events", {"session_address": "master/s3", "event": "turn_ended", "id": "n2", "recap": "y"})
    got = ok(master, "GET", "poll", {"since": cur})
    assert got["receipts"] == [] and got["messages"] == [] and got["events"] == []


def test_peer_event_thread_hint_requires_peer_party(pair):
    mac, master = start_pair(pair)
    private = ok(mac, "POST", "messages", {"from": "peer/a", "to": "peer/b", "kind": "request",
                                            "project": PROJECT, "text": "local only", "id": "private"})
    ok(master, "POST", "messages", {"from": "master/peer", "to": "peer/a", "kind": "request",
                                     "project": PROJECT, "text": "subscribe", "id": "subscribe"})
    code, result = po(master, "POST", "events", {"session_address": "master/peer", "event": "turn_ended",
                                                  "id": "foreign-event", "thread": private["thread"]})
    assert (code, result.get("error")) == (403, "not_party")
    assert len(ok(mac, "GET", "thread", {"thread": private["thread"]})["messages"]) == 1


def test_peer_letter_ids_use_full_event_id_and_retry_after_audit_pruning(pair):
    mac, master = start_pair(pair, events_keep_per_session=1)
    ok(mac, "POST", "watch", {"subscriber": "peer/sub", "peer": "master/peer"})
    event = {"session_address": "master/peer", "event": "turn_ended", "recap": "one"}
    first = ok(master, "POST", "events", {**event, "id": "x" * 60 + "first"})
    ok(mac, "POST", "read", {"ids": [first["letters"][0]["id"]]})
    second = ok(master, "POST", "events", {**event, "id": "x" * 60 + "second"})
    assert first["letters"][0]["id"] != second["letters"][0]["id"]
    before = [(m["id"], m["revision"]) for m in inbox(mac)]
    ok(master, "POST", "events", {**event, "id": "x" * 60 + "first"})
    assert [(m["id"], m["revision"]) for m in inbox(mac)] == before


def test_peer_letter_namespace_cannot_be_presquatted(pair):
    mac, master = start_pair(pair)
    code, body = po(mac, "POST", "messages", {"to": "host:master", "kind": "request", "project": PROJECT,
                                               "text": "reserved id", "id": "peer:reserved"})
    assert code == 400 and body["error"] == "invalid:id"


# ---------------------------------------------------------------- 3. stable catch-up snapshots
def test_catchup_pages_are_a_frozen_snapshot_chained_by_tokens(pair):
    mac, master = start_pair(pair)
    sent = [ok(mac, "POST", "messages", {"to": "host:master", "kind": "request", "project": PROJECT,
                                         "text": f"request {i}", "id": f"q{i}"}) for i in range(5)]
    threads = [s["thread"] for s in sent]
    first = ok(master, "GET", "catchup", {"limit": 2})
    assert first["next_page"] and first["page_index"] == 0 and first["total_threads"] == 5
    # the world moves while the host walks the pages: a new thread, a coalesced update, a read
    late = ok(mac, "POST", "messages", {"to": "host:master", "kind": "request", "project": PROJECT,
                                        "text": "too late", "id": "late"})
    ok(mac, "POST", "messages", {"to": "host:master", "kind": "progress", "thread": threads[4],
                                 "text": "newer body", "id": "pp"})
    ok(master, "POST", "read", {"ids": ["q2"]})
    ok(mac, "POST", "messages", {"to": "host:master", "kind": "request", "project": PROJECT,
                                 "text": "also late", "id": "late2"})
    pages, tok = [first], first["next_page"]
    while tok:
        page = ok(master, "GET", "catchup", {"page": tok})
        pages.append(page)
        tok = page["next_page"]
    assert [p["page_index"] for p in pages] == [0, 1, 2]
    assert len({p["snapshot"] for p in pages}) == 1 and len({p["cursor"] for p in pages}) == 1
    got = [t["thread"]["thread"] for p in pages for t in p["threads"]]
    assert got == threads  # every original thread exactly once, in the frozen order, nothing from after
    assert late["thread"] not in got
    last = pages[-1]["threads"][-1]
    assert [m["text"] for m in last["messages"]] == ["request 4"]  # frozen body, not "newer body"
    # a page can be re-read: tokens are durable, not consumed
    assert ok(master, "GET", "catchup", {"page": first["next_page"]})["threads"] == pages[1]["threads"]
    # changes after the frozen cursor still arrive through poll
    assert any(m["text"] == "newer body" for m in ok(master, "GET", "poll", {"since": first["cursor"]})["messages"])


def test_catchup_tokens_are_bound_to_the_host_and_unknown_tokens_404(pair):
    mac, master = start_pair(pair)
    ok(master, "POST", "messages", {"to": "host:peer", "kind": "request", "project": PROJECT, "text": "hi", "id": "z"})
    page = ok(mac, "GET", "catchup", {"limit": 1})
    assert [t["thread"]["thread"] for t in page["threads"]]
    code, body = po(master, "GET", "catchup", {"page": page["page"]})
    assert code == 403 and body["error"] == "not_page_host"
    assert po(mac, "GET", "catchup", {"page": "no-such-token-123456"})[0] == 404
    assert po(mac, "GET", "catchup", {"host": "master"})[0] == 403
    assert po(mac, "GET", "catchup", {"page": "../etc"})[0] == 400


def test_catchup_snapshot_expires(pair):
    mac, master = start_pair(pair, catchup_ttl=1)
    for i in range(3):
        ok(master, "POST", "messages", {"to": "host:peer", "kind": "request", "project": PROJECT,
                                        "text": f"r{i}", "id": f"x{i}"})
    first = ok(mac, "GET", "catchup", {"limit": 1})
    assert first["expires_at"] > time.time()
    time.sleep(1.3)
    code, body = po(mac, "GET", "catchup", {"page": first["next_page"]})
    assert code == 410 and body["error"] == "page_expired"
    assert ok(mac, "GET", "catchup", {"limit": 1})["next_page"]  # a fresh snapshot works


# ---------------------------------------------------------------- 6. offline recipient: ONE queued receipt
def test_offline_recipient_has_one_queued_receipt_updated_in_place(pair):
    mac, master = start_pair(pair, offline_after=1)
    first = ok(mac, "POST", "messages", {"to": "master/s9", "kind": "request", "project": PROJECT,
                                         "text": "wake up", "id": "o1", "subject": "w"})
    thread = first["thread"]
    cur = ok(mac, "GET", "poll", {"since": 0})["cursor"]
    rec = ok(mac, "GET", "receipts", {"id": "o1"})["receipts"][0]
    created = ok(mac, "GET", "messages", {"id": "o1"})["message"]["created_at"]
    # master never polled: queued, and "since" is meaningful (the letter's creation), not null
    assert (rec["state"], rec["recipient_offline"], rec["offline"]) == ("queued", True, True)
    assert rec["recipient_offline_since"] == created == rec["offline_since"]
    ok(mac, "POST", "messages", {"to": "master/s9", "kind": "progress", "thread": thread, "text": "p0", "id": "pg0"})
    cur = ok(mac, "GET", "poll", {"since": cur})["cursor"]  # the progress letter has its own (one) receipt
    for i in range(1, 11):  # the master keeps working for days: updates coalesce, no new receipt notice
        ok(mac, "POST", "messages", {"to": "master/s9", "kind": "progress", "thread": thread,
                                     "text": f"p{i}", "id": f"pg{i}"})
    after = ok(mac, "GET", "poll", {"since": cur})
    assert after["receipts"] == []
    recs = ok(mac, "GET", "receipts", {"thread": thread})["receipts"]
    assert len([r for r in recs if r["id"] == "o1"]) == 1 and recs[0]["history"][-1]["state"] == "accepted"
    # master comes online (polls): the same receipt row turns accepted, offline_since public but null
    ok(master, "GET", "poll", {"since": 0})
    rec = ok(mac, "GET", "receipts", {"id": "o1"})["receipts"][0]
    assert (rec["state"], rec["recipient_offline"], rec["offline_since"]) == ("accepted", False, None)
    # online progression is preserved: accepted -> delivered -> read
    base = {"id": "o1", "recipient": "master/s9"}
    ok(master, "POST", "receipts", {**base, "state": "delivered", "opened_session": "master/s9"})
    ok(master, "POST", "receipts", {**base, "state": "read"})
    rec = ok(mac, "GET", "receipts", {"id": "o1"})["receipts"][0]
    assert rec["state"] == "read" and [h["state"] for h in rec["history"]] == ["accepted", "delivered", "read"]


def test_offline_since_is_the_hosts_last_poll_when_it_polled_before(pair):
    mac, master = start_pair(pair, offline_after=1)
    ok(master, "GET", "poll", {"since": 0})
    last = ok(mac, "GET", "status")["presence"]["master"]
    time.sleep(1.3)
    ok(mac, "POST", "messages", {"to": "host:master", "kind": "request", "project": PROJECT, "text": "x", "id": "k1"})
    rec = ok(mac, "GET", "receipts", {"id": "k1"})["receipts"][0]
    assert rec["state"] == "queued" and rec["offline_since"] == last
    thread = ok(mac, "GET", "messages", {"id": "k1"})["message"]["thread"]
    # the public thread view (svc_agents) exposes the same fields to the UI/CLI
    view = mac.ok("GET", "thread", thread=thread)
    receipts = [r for m in view["messages"] for r in m["receipts"]]
    assert receipts and receipts[0]["offline_since"] == last


def test_unread_delivered_status_revision_waits_queued_when_host_goes_offline(pair):
    mac, master = start_pair(pair, offline_after=1)
    req = ok(mac, "POST", "messages", {"to": "master/s9", "kind": "request", "project": PROJECT,
                                        "text": "work", "id": "offline-revision-request"})
    progress = {"to": "master/s9", "kind": "progress", "thread": req["thread"], "text": "first"}
    sent = ok(mac, "POST", "messages", {**progress, "id": "offline-revision"})
    ok(master, "GET", "poll", {"since": 0})
    ok(master, "POST", "receipts", {"id": sent["id"], "recipient": "master/s9", "state": "delivered"})
    time.sleep(1.3)
    revised = ok(mac, "POST", "messages", {**progress, "id": "offline-revision-new", "text": "new body"})
    assert revised["id"] == sent["id"] and revised["revision"] == 2
    receipt = ok(mac, "GET", "receipts", {"id": sent["id"]})["receipts"][0]
    assert receipt["state"] == "queued" and receipt["offline_since"]
    assert ok(mac, "GET", "messages", {"id": sent["id"]})["message"]["delivered_at"] is None


def test_ended_recipient_redirects_even_when_its_host_is_polling(pair):
    mac, master = start_pair(pair)
    ok(master, "POST", "sessions/upsert", {"batch": [
        {"session_id": "gone", "status": "done", "state": "ended", "ended_at": 123.0}]})
    ok(master, "GET", "poll", {"since": 0})
    sent = ok(mac, "POST", "messages", {"to": "master/gone", "kind": "request", "project": PROJECT,
                                         "text": "waiting", "id": "offline-ended"})
    receipt = ok(mac, "GET", "receipts", {"id": sent["id"]})["receipts"][0]
    assert receipt["state"] == "accepted" and receipt["recipient"] == "host:master"
    assert receipt["reason"] == "redirected from master/gone (new boss)"
    assert sent["to"] == "host:master" and sent["redirected_from"] == "master/gone"
    ok(master, "POST", "sessions/upsert", {"batch": [
        {"session_id": "gone", "status": "idle", "state": "idle", "ended_at": None}]})
    assert ok(mac, "GET", "receipts", {"id": sent["id"]})["receipts"][0]["state"] == "accepted"


# ---------------------------------------------------------------- ROLES
def test_subagent_role_is_accepted_and_filterable(pair):
    mac, master = start_pair(pair)
    res = ok(mac, "POST", "sessions/upsert", {"batch": [
        {"session_id": "sub:abc:def", "role": "subagent", "status": "running", "name": "Explore def"}]})
    assert res["upserted"] == 1 and res["errors"] == []
    rows = ok(mac, "GET", "sessions", {"role": "subagent"})["sessions"]
    assert [r["address"] for r in rows] == ["peer/sub:abc:def"]

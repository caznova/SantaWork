"""Regression tests for reviewed bus races; real PO/outbox, no transport doubles."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
from agent_bus import Client
import agent_bus
from test_agent_bus_store import env, ok, letter, call, open_claim, thread_view


def test_pending_claim_reserves_sender_identity_before_first_input(env):
    po = env(config={"max_hop": 2})
    req = ok(letter(po, "peer", to="host:master", frm="peer/original"))
    cl = ok(call(po, "POST", "spawn-claim", "master", {
        "thread": req["thread"], "letter_id": req["id"], "spawn_kind": "worker",
        "session_address": "master/worker-before-opened"}))
    retry_code, retry = call(po, "POST", "spawn-claim", "master", {
        "thread": req["thread"], "letter_id": req["id"], "spawn_kind": "worker",
        "session_address": "master/worker-before-opened"})
    assert retry_code == 409 and retry["claim_id"] == cl["claim_id"]
    assert retry["claim_state"] == "pending" and retry["hop"] == 1
    # Pending claim reserves sender identity (hop=1) before `opened` is reported
    sub = ok(letter(po, "master", to="peer/original", frm="master/worker-before-opened",
                    thread=req["thread"]))
    assert sub["hop"] == 1
    reply = ok(letter(po, "master", to="peer/original", frm="master/worker-before-opened",
                      kind="done", thread=req["thread"]))
    assert reply["hop"] == 1
    wrong = call(po, "POST", f"spawn-claim/{cl['claim_id']}/opened", "master",
                 {"session_address": "master/different"})
    assert wrong[0] == 409
    open_claim(po, "master", cl["claim_id"], "master/worker-before-opened")
    checker = ok(call(po, "POST", "spawn-claim", "peer", {
        "thread": req["thread"], "letter_id": reply["id"], "spawn_kind": "checker",
        "session_address": "peer/checker-before-opened"}))
    assert letter(po, "peer", to="master/worker-before-opened", frm="peer/checker-before-opened",
                  kind="note", thread=req["thread"])[0] == 403
    open_claim(po, "peer", checker["claim_id"], "peer/checker-before-opened")
    ack = ok(letter(po, "peer", to="master/worker-before-opened", frm="peer/checker-before-opened",
                    kind="note", thread=req["thread"], text="acknowledged"))
    assert ack["hop"] == 2
    code, body = letter(po, "peer", to="master/worker-before-opened", frm="peer/checker-before-opened",
                        kind="done", thread=req["thread"], text="another ack")
    assert (code, body["error"]) == (409, "checker_limit")


def test_continue_retry_grants_one_budget_increment(env):
    po = env()
    req = ok(letter(po, "peer", to="host:master"))
    body = {"thread": req["thread"], "client_id": "continue-one-click"}
    a = ok(call(po, "POST", "thread/continue", "peer", body))
    b = ok(call(po, "POST", "thread/continue", "peer", body))
    assert a["thread"]["spawn_budget"] == b["thread"]["spawn_budget"] == 51
    assert thread_view(po, "peer", req["thread"])["thread"]["spawn_budget"] == 51


def test_attempted_outbox_status_is_not_overwritten_with_same_id(tmp_path):
    client = Client({"host": "peer", "key": "test-key", "po_url": "http://127.0.0.1:1/api/agents/po"},
                    tmp_path / "bus")
    try:
        body = {"from_session_id": "sender", "thread": "letter:test", "to": "host:master",
                "kind": "progress", "text": "first"}
        first = client.enqueue("messages", body)
        # Real ledger transition: HTTP may have stored it even when the answer was lost.
        row = client._claim_head()
        with client._tx() as conn:
            conn.execute("UPDATE outbox SET inflight=0 WHERE seq=?", (row["seq"],))
        second = client.enqueue("messages", {**body, "text": "latest"})
        assert second != first
        assert [r["body"]["text"] for r in client.outbox_rows()] == ["first", "latest"]
    finally:
        client.close()


def test_receipt_outbox_preserves_each_state(tmp_path):
    client = Client({"host": "peer", "key": "test-key", "po_url": "http://127.0.0.1:1/api/agents/po"},
                    tmp_path / "bus")
    try:
        for state in ("held", "delivered", "read"):
            client.enqueue("receipts", {"id": "letter-one", "recipient": "peer/a", "state": state})
        assert [r["body"]["state"] for r in client.outbox_rows()] == ["held", "delivered", "read"]
    finally:
        client.close()


def test_model_retry_system_audit_cannot_impersonate_policy(env):
    po = env()
    req = ok(letter(po, "peer", to="host:master"))
    event = {"id": "retry-one", "session_address": "master/worker", "event": "system",
             "thread": req["thread"], "reason": "model_fallback", "recap": "Retry next model",
             "data": {"from_model": "first", "to_model": "second"}}
    ok(call(po, "POST", "events", "master", event))
    ok(call(po, "POST", "events", "master", event))
    view = thread_view(po, "peer", req["thread"])
    assert len([e for e in view["events"] if e["data"].get("reason") == "model_fallback"]) == 1
    assert call(po, "POST", "events", "peer", event)[0] == 403
    assert call(po, "POST", "events", "master", {**event, "reason": "continue"})[0] == 400


def test_request_threads_do_not_accumulate_po_connections(env):
    import threading
    po = env()
    po.close_thread()  # release the migration connection
    errors = []

    def read_status():
        if call(po, "GET", "status", "peer")[0] != 200:
            errors.append("status failed")

    for _ in range(30):
        t = threading.Thread(target=read_status)
        t.start()
        t.join()
    assert errors == []
    assert po._conns == []


def test_catchup_exposes_remaining_pages(env):
    po = env()
    sent = [ok(letter(po, "peer", to="host:master", text=f"request {n}")) for n in range(5)]
    # pages chain by durable snapshot tokens (not mutable offsets): every thread is reachable exactly once
    first = ok(call(po, "GET", "catchup", "master", {"limit": 2}))
    assert first["page_index"] == 0 and first["total_threads"] == 5 and first["next_page"]
    second = ok(call(po, "GET", "catchup", "master", {"limit": 2, "page": first["next_page"]}))
    third = ok(call(po, "GET", "catchup", "master", {"limit": 2, "page": second["next_page"]}))
    assert (second["page_index"], third["page_index"]) == (1, 2) and third["next_page"] is None
    assert first["snapshot"] == second["snapshot"] == third["snapshot"]
    got = [r["thread"]["thread"] for p in (first, second, third) for r in p["threads"]]
    assert sorted(got) == sorted(m["thread"] for m in sent) and len(set(got)) == 5  # each exactly once

def test_catchup_snapshot_ignores_later_mutation_and_is_bound_to_its_host(env):
    po = env()
    sent = [ok(letter(po, "peer", to="host:master", text=f"request {n}")) for n in range(4)]
    first = ok(call(po, "GET", "catchup", "master", {"limit": 2}))
    ok(call(po, "POST", "read", "master", {"ids": [sent[2]["id"]]}))  # read + a newer post after the freeze
    ok(letter(po, "peer", to="host:master", text="late"))
    second = ok(call(po, "GET", "catchup", "master", {"limit": 2, "page": first["next_page"]}))
    frozen = {m["thread"] for m in sent} - {r["thread"]["thread"] for r in first["threads"]}
    assert {r["thread"]["thread"] for r in second["threads"]} == frozen  # no read/late shift, no "late" thread
    assert call(po, "GET", "catchup", "peer", {"page": first["next_page"]})[0] == 403
    assert call(po, "GET", "catchup", "master", {"page": "nosuchpagetoken"})[0] == 404


def test_bootstrap_off_creates_no_threads_or_files(tmp_path, monkeypatch):
    import threading
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("SANTA_BUS", raising=False)
    before = {t.ident for t in threading.enumerate() if t.name.startswith("agent-bus")}
    agent_bus.start_background()
    assert {t.ident for t in threading.enumerate() if t.name.startswith("agent-bus")} == before
    assert list(tmp_path.iterdir()) == []

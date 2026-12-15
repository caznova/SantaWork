"""Integration review regressions: real HTTP services, isolated host homes and compiled CLI."""
from __future__ import annotations

from test_agent_bus_live import PROJECT, pair, stub  # noqa: F401
from test_agent_bus_integration import cli
from test_agent_bus_corefix_store import ok


def test_real_cli_renders_queued_recipient_offline(pair):
    mac, master = pair()
    master.start(watcher=False)
    mac.start(watcher=False)
    sent = master.ok("POST", "messages", {"to": "peer/gone", "kind": "request", "project": PROJECT,
                                           "text": "offline receipt display"})
    view = master.ok("GET", "thread", thread=sent["thread"])
    receipt = view["messages"][0]["receipts"][0]
    assert receipt["state"] == "queued" and receipt["offline_since"]
    output = cli(master, "msg", "read", sent["thread"]).stdout
    assert "queued (recipient offline since " in output


def test_checker_ack_budget_survives_peer_status_overwriting_note(pair):
    mac, master = pair()
    master.start(watcher=False)
    mac.start(watcher=False)
    sent = master.ok("POST", "messages", {"from_session_id": "worker", "to": "peer/gone",
                                           "kind": "request", "project": PROJECT, "text": "request"})
    # A reply to a dead sender can open a checker. Reserve/report it through the real PO HTTP API.
    reply = mac.ok("POST", "messages", {"from_session_id": "reply", "to": "master/worker", "kind": "done",
                                        "thread": sent["thread"], "text": "finished"})
    claim = ok(master, "POST", "spawn-claim", {"thread": sent["thread"], "letter_id": reply["id"],
                                              "spawn_kind": "checker", "session_address": "master/checker"})
    ok(master, "POST", f"spawn-claim/{claim['claim_id']}/opened", {"session_address": "master/checker"})
    note = {"from_session_id": "checker", "to": "peer/reply", "kind": "note",
            "thread": sent["thread"], "text": "one acknowledgement"}
    assert master.api("POST", "messages", note)[0] == 403
    assert master.rt.client.write("messages", master.rt.client.session_message(dict(note, to="peer/other")))[0] == 403
    code, ack = master.rt.client.write("messages", master.rt.client.session_message(note))
    assert code == 200
    ok(master, "POST", "events", {"id": "checker-event", "session_address": "master/checker",
                                   "event": "turn_ended", "thread": sent["thread"], "recap": "checked"})
    code, body = master.rt.client.write("messages", master.rt.client.session_message({"from_session_id": "checker", "to": "peer/reply", "kind": "note",
                                                  "thread": sent["thread"], "text": "forbidden second ack"}))
    assert code == 409 and body["error"] == "checker_limit", (ack, code, body)

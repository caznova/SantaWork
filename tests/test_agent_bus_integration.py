"""Cross-branch integration: real CLI/hooks against the live dashboard services."""
from __future__ import annotations

import json
import os
import pty
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from test_agent_bus_live import (
    ROOT, PROJECT, pair, stub, until, thread_view, receipt_history, _events_db, waiting_notes,
)


def cli(host, *args: str, payload: dict | None = None) -> subprocess.CompletedProcess:
    env = {"PATH": os.environ["PATH"], "HOME": str(host.home), "SANTA_NO_DELEGATE": "1",
           "SANTA_DASHBOARD_URL": host.dash.url, "CLAUDE_PLUGIN_ROOT": str(ROOT / "mods/claude-mod")}
    if "--as" in args:
        env["SANTA_MAIL_TOKEN"] = host.rt.client.session_token(args[args.index("--as") + 1])
    command = [shutil.which("node"), str(ROOT / "mods/claude-mod/dist/index.js"), *args]
    if args == ("hook-spool", "Stop"):
        hooks = json.loads((ROOT / "mods/claude-mod/hooks/hooks.json").read_text())
        command = ["/bin/sh", "-c", hooks["hooks"]["Stop"][0]["hooks"][-1]["command"]]
    if args[:2] == ("msg", "reopen"):
        master, slave = pty.openpty()
        try:
            result = subprocess.run(command, stdin=slave, text=True, capture_output=True, env=env, cwd=host.project, timeout=15)
        finally:
            os.close(slave)
            os.close(master)
    else:
        result = subprocess.run(command, input=json.dumps(payload) if payload is not None else "", text=True,
                                capture_output=True, env=env, cwd=host.project, timeout=15)
    assert result.returncode == 0, (result.stdout, result.stderr)
    return result


def provision(host) -> None:
    """Recreate the fixture's configuration through the supported stdin-only provisioning CLI."""
    config = json.loads((host.bus / "client.json").read_text())
    env = {"PATH": os.environ["PATH"], "HOME": str(host.home)}
    result = subprocess.run([sys.executable, str(ROOT / "scripts/agent_bus_provision.py"), "client-config",
                             "--host", host.name, "--po-url", config["po_url"],
                             "--dashboard-url", host.dash.url], input=config["key"] + "\n" + config["mail_key"],
                            text=True, capture_output=True, env=env, timeout=10)
    assert result.returncode == 0, "client provisioning failed"


def test_real_cli_watch_and_chat_delivery(pair):
    mac, master = pair()
    po = json.loads((master.bus / "po.json").read_text())
    command = [sys.executable, str(ROOT / "scripts/agent_bus_provision.py")]
    env = {"PATH": os.environ["PATH"], "HOME": str(master.home)}
    initialized = subprocess.run([*command, "po-init", "--listen", po["listen"][0]],
                                 env=env, capture_output=True, timeout=10)
    assert initialized.returncode == 0, "post office provisioning failed"
    for host in (master, mac):
        cfg = json.loads((host.bus / "client.json").read_text())
        added = subprocess.run([*command, "po-add-host", host.name], input=cfg["key"] + "\n" + cfg["mail_key"], text=True,
                               env=env, capture_output=True, timeout=10)
        assert added.returncode == 0, "host key provisioning failed"
    for host in (master, mac):
        provision(host)
        host.start()
    sender = mac.new_session("integration sender")
    sent = json.loads(cli(mac, "msg", "send", "--as", sender, "--to", "host:master", "--project", PROJECT,
                          "--json", "integration request @@reply=done@@").stdout)
    worker = until(lambda: master.mail_sessions("worker"))[0]
    until(lambda: receipt_history(mac, sent["id"])[-1:] == ["read"])
    assert receipt_history(mac, sent["id"]) == ["accepted", "delivered", "read"]
    until(lambda: any("kind done" in text for text in mac.inputs(sender)))
    # the worker's turn-end note reaches the mac watcher but never wakes the sender alone: it waits for a real wake
    until(lambda: any("turn_ended" in text and worker in text
                      for text in mac.inputs(sender) + waiting_notes(mac, sender)))
    rows = until(lambda: [r for r in mac.ok("GET", "sessions")["sessions"] if r["session_id"] == worker])
    assert (rows[0]["host"], rows[0]["role"], rows[0]["origin"]) == ("master", "boss", "mail")
    assert len(master.mail_sessions()) == 1
    watched = json.loads(cli(mac, "msg", "watch", f"master/{worker}", "--as", sender, "--json").stdout)
    assert watched["subscriber"] == f"peer/{sender}"
    print(f"CLI request {sent['thread']}: master boss={worker}; accepted/delivered/read; done + turn_ended in mac")
    renderer = os.environ.get("AGENT_BUS_LIVE_RENDER")
    if renderer:
        rendered = subprocess.run([shutil.which("node"), renderer, mac.dash.url, sent["thread"]],
                                  text=True, capture_output=True, timeout=45)
        print(rendered.stdout)
        assert rendered.returncode == 0, rendered.stderr


@pytest.mark.parametrize("sender_ended", [False, True])
def test_real_cli_reopen_ended_worker_via_dashboard_opens_new_worker(pair, sender_ended):
    mac, master = pair()
    master.start()
    mac.start()
    sender = mac.new_session("original requester")
    until(lambda: any(r["session_id"] == sender for r in mac.ok("GET", "sessions")["sessions"]))
    sent = json.loads(cli(mac, "msg", "send", "--as", sender, "--to", "host:master", "--project", PROJECT,
                          "--json", "keep working").stdout)
    t = sent["thread"]
    old = until(lambda: master.mail_sessions("worker"))[0]
    until(lambda: receipt_history(mac, sent["id"])[-1:] == ["read"])
    until(lambda: any(m["text"] == f"opened session master/{old}"
                      for m in thread_view(mac, t)["messages"]))
    until(lambda: old in (master.rt.watcher._reg_known or set()))
    master.wait_idle(old)
    # Address the last authored letter to the worker while it is still live. Once ended,
    # new letters redirect instead of leaving a deliberately parked recipient-gone letter.
    followup = mac.ok("POST", "messages", {"to": f"master/{old}", "kind": "progress", "thread": t,
                                             "text": "please retain the previous evidence"})
    until(lambda: receipt_history(mac, followup["id"])[-1:] == ["read"])
    master.wait_idle(old)
    code, result = master.chat.handle_post("delete", {"session_id": old})
    assert code == 200, result
    until(lambda: mac.ok("GET", "session", address=f"master/{old}").get("state") == "ended")
    gone = until(lambda: (s if (s := thread_view(mac, t)["thread"])["status"] == "recipient_gone" else None))
    assert gone["gone_session"] == f"master/{old}"
    if sender_ended:
        until(lambda: sender in (mac.rt.watcher._reg_known or set()))
        mac.wait_idle(sender)
        code, result = mac.chat.handle_post("delete", {"session_id": sender})
        assert code == 200, result
        until(lambda: mac.ok("GET", "session", address=f"peer/{sender}").get("state") == "ended")
    reopened = json.loads(cli(mac, "msg", "reopen", t, "--json").stdout)
    assert reopened["ok"] and reopened["letter"]["kind"] == "request"
    assert reopened["letter"]["to"] == "host:master" and reopened["letter"]["thread"] == t
    assert reopened["thread"]["spawn_budget"] == gone["spawn_budget"] + 1
    fresh = until(lambda: [sid for sid in master.mail_sessions("worker") if sid != old])[0]
    until(lambda: any(m["text"] == f"opened session master/{fresh}"
                      for m in thread_view(mac, t)["messages"]))
    view = thread_view(mac, t)
    assert not view["thread"]["recipient_gone"] and view["thread"]["status"] != "recipient_gone"
    assert view["thread"]["opened_session"] == f"master/{fresh}"
    assert any(s["session"] == f"master/{fresh}" and s["spawn_kind"] == "worker" and s["state"] == "opened"
               for s in view["spawns"])
    assert any(s["session"] == f"master/{old}" and s["state"] == "ended" for s in view["spawns"])
    assert any(e["name"] == "reopen" for e in view["events"])
    assert master.registry()[fresh]["hop"] == 1
    assert master.registry()[fresh]["thread"] == t
    replied = json.loads(cli(master, "msg", "reply", t, "--as", fresh, "--kind", "started",
                             "--json", "resumed by new worker").stdout)
    letter = next(m for m in thread_view(mac, t)["messages"] if m["id"] == replied["id"])
    assert letter["to"] == ("peer/dashboard-human" if sender_ended else f"peer/{sender}")
    assert letter["to"] not in view["thread"]["ended_parties"]


def test_real_worker_explicit_reply_to_ended_boss_redirects_to_human(pair):
    mac, master = pair()
    master.start()
    mac.start()
    sender = mac.new_session("requester that will end")
    until(lambda: any(r["session_id"] == sender for r in mac.ok("GET", "sessions")["sessions"]))
    sent = json.loads(cli(mac, "msg", "send", "--as", sender, "--to", "host:master", "--project", PROJECT,
                          "--json", "report after the requester ends").stdout)
    worker = until(lambda: master.mail_sessions("worker"))[0]
    until(lambda: receipt_history(mac, sent["id"])[-1:] == ["read"])
    until(lambda: sender in (mac.rt.watcher._reg_known or set()))
    mac.wait_idle(sender)
    code, result = mac.chat.handle_post("delete", {"session_id": sender})
    assert code == 200, result
    ended = f"peer/{sender}"
    until(lambda: mac.ok("GET", "session", address=ended).get("state") == "ended")
    # msg reply has no explicit --to override; use the real dashboard POST like an older CLI.
    posted = master.ok("POST", "messages", {"from_session_id": worker, "to": ended, "kind": "done",
                                            "thread": sent["thread"], "text": "result for the ended boss"})
    letter = next(m for m in thread_view(mac, sent["thread"])["messages"] if m["id"] == posted["id"])
    assert letter["to"] == "peer/dashboard-human"
    assert posted["to"] == letter["to"] and posted["redirected_from"] == ended
    inbox = until(lambda: [m for m in mac.ok("GET", "inbox", agent="peer/dashboard-human")["messages"]
                           if m["id"] == posted["id"]])
    assert inbox[0]["refs"]["redirected_from"] == ended
    assert inbox[0]["redirected_from"] == ended
    receipts = mac.ok("GET", "receipts", id=posted["id"])["receipts"]
    assert receipts and all(r["recipient"] == "peer/dashboard-human" for r in receipts)
    assert all(r["reason"] == f"redirected from {ended}" for r in receipts)
    assert not any(r["recipient"] == ended and r["state"] in ("queued", "accepted") for r in receipts)


def test_real_worker_answer_to_ended_boss_opens_new_boss_on_that_host(pair):
    mac, master = pair()
    master.start()
    mac.start()
    sender = mac.new_session("boss that will end")
    until(lambda: any(r["session_id"] == sender for r in mac.ok("GET", "sessions")["sessions"]))
    sent = mac.ok("POST", "messages", {"from_session_id": sender, "to": "host:master", "kind": "request",
                                       "project": PROJECT, "subject": "ship it",
                                       "text": "original order: build the parser"})
    t = sent["thread"]
    worker = until(lambda: master.mail_sessions("worker"))[0]
    until(lambda: receipt_history(mac, sent["id"])[-1:] == ["read"])
    until(lambda: sender in (mac.rt.watcher._reg_known or set()))
    mac.wait_idle(sender)
    code, result = mac.chat.handle_post("delete", {"session_id": sender})
    assert code == 200, result
    ended = f"peer/{sender}"
    until(lambda: mac.ok("GET", "session", address=ended).get("state") == "ended")
    assert mac.mail_sessions() == []
    posted = master.ok("POST", "messages", {"from_session_id": worker, "to": ended, "kind": "answer", "thread": t,
                                            "text": "the answer for the boss @@reply=progress@@"})
    assert posted["to"] == "host:peer" and posted["redirected_from"] == ended
    boss = until(lambda: mac.mail_sessions("worker"), what="new boss on peer")
    assert len(boss) == 1
    entry = mac.registry()[boss[0]]
    assert (entry["thread"], entry["hop"], entry["spawn_kind"]) == (t, 2, "worker")
    first = until(lambda: mac.inputs(boss[0]), what="new boss prompt")[0]
    assert f"was addressed to {ended}, which ended" in first and f"waiting on this thread is master/{worker}" in first
    assert "Original request:" in first and first.count("original order: build the parser") == 1
    assert "kind answer" in first and "the answer for the boss" in first
    assert mac.rt.watcher.authority_line in first  # full inherited authority across hops on private tailnet
    letter = next(m for m in thread_view(mac, t)["messages"] if m["id"] == posted["id"])
    assert letter["kind"] == "answer" and letter["opened_session"] == f"peer/{boss[0]}"
    receipts = mac.ok("GET", "receipts", id=posted["id"])["receipts"]
    assert [r["reason"] for r in receipts] == [f"redirected from {ended} (new boss)"]
    # the new boss's reply reaches the live worker; nothing else is spawned on either host
    until(lambda: any(f"reply progress from {boss[0]}" in x for x in master.inputs(worker)), what="reply at worker")
    time.sleep(1)
    assert mac.mail_sessions() == boss and master.mail_sessions() == [worker]


@pytest.mark.parametrize("state", ["accepted", "queued"])
def test_public_redirect_preserves_origin_and_receipt_reason(state):
    from svc_agents import pub_message

    result = pub_message({"id": "redirected", "refs": {"redirected_from": "peer/ended"}},
                         [{"recipient": "peer/dashboard-human", "state": state,
                           "reason": "redirected from peer/ended", "recipient_offline": True,
                           "recipient_offline_since": 100}])
    assert result["redirected_from"] == "peer/ended"
    assert result["receipt"]["reason"] == "redirected from peer/ended"
    assert result["receipts"][0]["reason"] == "redirected from peer/ended"


def test_real_prompt_submit_claim_and_acknowledgement(pair):
    mac, master = pair()
    sid = str(uuid.uuid4())
    _events_db(mac.home, sid, age=300)
    master.start()
    mac.start()
    sent = master.ok("POST", "messages", {"to": f"peer/{sid}", "kind": "request", "project": PROJECT,
                                            "text": "real prompt-submit integration result"})
    delivery = mac.bus / "deliver" / f"{sid}.json"
    until(lambda: delivery.exists())
    stopped = cli(mac, "hook-spool", "Stop", payload={"hook_event_name": "Stop", "session_id": sid})
    assert stopped.stdout == ""
    assert delivery.exists(), "async Stop must not claim the delivery"
    prompt = cli(mac, "prompt-submit", payload={"hook_event_name": "UserPromptSubmit", "session_id": sid,
                                                   "prompt": "continue the task", "cwd": str(mac.project)})
    assert "real prompt-submit integration result" in prompt.stdout
    until(lambda: "delivered" in receipt_history(master, sent["id"]))
    until(lambda: not list(delivery.parent.glob(f"{sid}.*.taken")), what="watcher claim cleanup")
    delivered = [m for m in thread_view(master, sent["thread"])["messages"] if m["id"] == sent["id"]][0]
    assert delivered["receipts"][0]["state"] == "delivered"
    assert receipt_history(master, sent["id"]) == ["accepted", "held", "delivered"]
    print("Real Stop: async spool only; UserPromptSubmit claimed mail once and watcher acknowledged delivered")


def test_real_cli_offline_revision_and_single_digest(pair):
    mac, master = pair()
    master.start()
    mac.start()
    sid = mac.new_session("offline recipient")
    until(lambda: any(r["session_id"] == sid for r in master.ok("GET", "sessions")["sessions"]))
    sent = master.ok("POST", "messages", {"to": f"peer/{sid}", "kind": "request", "project": PROJECT,
                                           "text": "track offline progress"})
    until(lambda: receipt_history(master, sent["id"])[-1:] == ["read"])
    mac.wait_idle(sid)
    mac.stop()
    thread = sent["thread"]
    for n in range(1, 501):
        master.ok("POST", "messages", {"to": f"peer/{sid}", "kind": "progress", "thread": thread,
                                        "project": PROJECT, "text": f"offline progress {n}"})
        if n == 250:
            # An independent peer lifecycle event is its own letter, not part of the progress revision chain.
            code, event = master.rt.client.write("events", {
                "id": "offline-peer-250", "event": "turn_ended", "session_address": "master/anonymous",
                "thread": thread, "recap": "offline peer recap", "project": PROJECT})
            assert code == 200, event
        if n == 200:
            view = thread_view(master, thread)
            local = [m for m in view["messages"] if m["from_host"] == "master"]
            assert len(local) == 2 and local[-1]["revision"] == 200
            assert view["thread"]["revision"] == 200
    view = thread_view(master, thread)
    local = [m for m in view["messages"] if m["from_host"] == "master"]
    assert len(local) == 3
    progress = [m for m in local if m["kind"] == "progress"]
    assert len(progress) == 1 and progress[0]["revision"] == 500
    # Peer status from the recipient is now a real letter in the opposite direction, not another progress row.
    assert all(m["kind_class"] == "status" for m in view["messages"] if m["from_host"] == "peer" and m["kind"] == "progress")
    assert all(m["kind_class"] == "peer" for m in view["messages"] if m["kind"] == "turn_ended")
    assert view["thread"]["revision"] == 500
    # Do not read as the recipient before reconnect: that intentionally acknowledges the inbox.
    assert "updated 500x, last" in cli(master, "msg", "threads").stdout
    assert "updated 500x, last" in cli(master, "msg", "read", thread).stdout
    before = len(mac.inputs(sid))
    mac.start()
    until(lambda: len(mac.inputs(sid)) > before)
    time.sleep(1)
    received = mac.inputs(sid)[before:]
    assert len(received) == 1 and "offline progress 500" in received[0] and "offline peer recap" in received[0]
    print("Offline updates: revision 200 then 500, one row; real CLI updated 500x; reconnect one digest")


def test_post_office_down_queues_then_delivers_once(pair):
    mac, master = pair()
    master.start()
    mac.start()
    master.stop()
    sent = json.loads(cli(mac, "msg", "send", "--to", "host:master", "--project", PROJECT,
                          "--json", "queued during post office outage").stdout)
    assert sent["queued"] is True
    master.start()
    worker = until(lambda: master.mail_sessions("worker"), timeout=30)[0]
    until(lambda: receipt_history(mac, sent["id"])[-1:] == ["read"], timeout=30)
    time.sleep(1)
    assert len(master.mail_sessions()) == 1
    assert sum("queued during post office outage" in t for t in master.inputs(worker)) == 1
    print("PO down: real CLI queued=true; PO restart: one boss, one input, read receipt")

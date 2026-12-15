"""Agent mail CLI identity + reply routing (live E2E S1/S2 failure, 2026-10-23).

Real code end to end: the REAL compiled CLI (mods/claude-mod/dist/index.js) against two real dashboards from
test_agent_bus_live's pair fixture (separate temp HOMEs, real svc_agents / agent_bus client / post office over
HTTP, the real watcher opening the boss session for a `host:<h>` request). Nothing is copied into a double.

Live failure this pins: the mail-opened boss replied `started/progress/done` with `--as <sid>` exactly as its
footer says, and every reply went to `host:<its own host>` instead of the original sender, because the CLI
compared the bare session id with full `<host>/<sid>` addresses and ignored the thread's opened session. The
original sender's replies must likewise reach the concrete opened session, never the host fan-out address.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_agent_bus_live import PROJECT, ROOT, pair, stub, until  # noqa: E402,F401

INDEX = ROOT / "mods/claude-mod" / "dist" / "index.js"
OUTER = "outer-driver-session"  # a session id some launcher exported before starting the CLI (S1 driver mistake)


def msg(host, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    """Run the real compiled CLI against `host`'s dashboard with exactly the identity env given."""
    assert INDEX.is_file(), "build mods/claude-mod first (npx tsc)"
    base = {"PATH": os.environ["PATH"], "HOME": str(host.home), "SANTA_NO_DELEGATE": "1",
            "SANTA_DASHBOARD_URL": host.dash.url}
    sid = args[args.index("--as") + 1] if "--as" in args else (env or {}).get("CLAUDE_CODE_SESSION_ID")
    if sid:
        base["SANTA_MAIL_TOKEN"] = host.rt.client.session_token(sid.split("/")[-1])
    return subprocess.run([shutil.which("node"), str(INDEX), "msg", *args], input="", text=True,
                          capture_output=True, env={**base, **(env or {})}, cwd=host.project, timeout=30)


def sent(result: subprocess.CompletedProcess) -> dict:
    assert result.returncode == 0, (result.stdout, result.stderr)
    return json.loads(result.stdout)


def letter(host, thread: str, letter_id: str) -> dict:
    view = host.ok("GET", "thread", thread=thread)
    hit = [m for m in view["messages"] if m["id"] == letter_id]
    assert hit, (letter_id, [(m["id"], m["kind"], m["from"], m["to"]) for m in view["messages"]])
    return hit[0]


def route(host, thread: str, result: subprocess.CompletedProcess) -> tuple[str, str]:
    got = letter(host, thread, sent(result)["id"])
    return got["from"], got["to"]


def open_thread(pair, direction: str):
    """A real `host:<target>` request from a live sender chat session; returns once the target's watcher opened
    the boss session and both dashboards show it as the thread's opened_session."""
    mac, master = pair()
    master.start()
    mac.start()
    sender, target = (mac, master) if direction == "peer->master" else (master, mac)
    s = sender.new_session("sender boss")
    req = sent(msg(sender, "send", "--to", f"host:{target.name}", "--project", PROJECT, "--subject", "routing", "--as", s,
                   "--json", "do the work"))
    thread = req["thread"]
    assert letter(sender, thread, req["id"])["from"] == f"{sender.name}/{s}"
    w = until(lambda: target.mail_sessions("worker"), what="opened boss on target")[0]
    opened = f"{target.name}/{w}"
    for h in (sender, target):
        until(lambda h=h: h.ok("GET", "thread", thread=thread)["thread"].get("opened_session") == opened,
              what=f"opened_session visible on {h.name}")
    return sender, target, thread, s, w


@pytest.mark.parametrize("direction", ["peer->master", "master->peer"])
def test_opened_session_replies_reach_original_sender_and_sender_reaches_opened_session(pair, direction):
    sender, target, thread, s, w = open_thread(pair, direction)
    origin, opened = f"{sender.name}/{s}", f"{target.name}/{w}"
    # Exactly the footer command (`--as <bare sid>`), no identity env: the controlled S1 repeat.
    for kind in ("started", "progress", "done"):
        assert route(target, thread, msg(target, "reply", thread, "--kind", kind, "--as", w, "--json",
                                         f"{kind} from opened")) == (opened, origin), kind
    # The full address form of the same identity is accepted too.
    assert route(target, thread, msg(target, "reply", thread, "--kind", "question", "--as", opened, "--json",
                                     "question from opened")) == (opened, origin)
    # Original sender -> the concrete opened session, never the `host:<target>` fan-out.
    assert route(sender, thread, msg(sender, "reply", thread, "--kind", "answer", "--as", s, "--json",
                                     "answer from sender")) == (origin, opened)
    # started is a distinct lifecycle letter; only progress/notes share the latest-status chain.
    replies = [m for m in target.ok("GET", "thread", thread=thread)["messages"] if m["kind"] != "request"]
    assert {"done", "question", "answer"} <= {m["kind"] for m in replies}
    assert not [m for m in replies if str(m["to"]).startswith("host:")], \
        [(m["kind"], m["from"], m["to"]) for m in replies]
    # The opened session's inbox query is a real address (a bare id is rejected by the post office).
    inbox = msg(target, "inbox", "--as", w, "--json")
    assert inbox.returncode == 0, inbox.stderr
    assert {m["kind"] for m in json.loads(inbox.stdout)["messages"] if m["thread"] == thread} >= {"request", "answer"}


@pytest.mark.parametrize("direction", ["peer->master", "master->peer"])
def test_started_survives_progress_and_bypasses_peer_rate_gate(pair, direction):
    sender, target, thread, s, w = open_thread(pair, direction)
    watcher = sender.rt.watcher
    watcher.stop()  # deterministically queue both letters before delivery, not a timing-dependent race
    sender.wait_idle(s)
    watcher.peer_note_interval = 60.0
    with watcher.db.tx() as c:
        c.execute("INSERT OR REPLACE INTO peer_rate(target, peer, last_at) VALUES (?,?,?)",
                  (s, f"{target.name}/{w}", time.time()))
    started = sent(msg(target, "reply", thread, "--kind", "started", "--as", w, "--json", "milestone began"))
    duplicate = sent(msg(target, "reply", thread, "--kind", "started", "--as", w, "--json", "milestone began"))
    assert duplicate["id"] == started["id"] and duplicate["revision"] == 2
    # Close the opened-note/peer-event status chain so the 30 progress updates start at revision 1.
    prior = [m["id"] for m in sender.ok("GET", "thread", thread=thread)["messages"]
             if m["to"] == f"{sender.name}/{s}" and m["kind"] != "started"]
    if prior:
        sender.ok("POST", "read", {"ids": prior, "as_session_id": s})
    progress = [target.ok("POST", "messages", {"to": f"{sender.name}/{s}", "from_session_id": w,
                "thread": thread, "kind": "progress", "text": f"milestone progress {i}"}) for i in range(30)]
    assert len({p["id"] for p in progress}) == 1 and progress[-1]["revision"] == 30
    assert progress[-1]["id"] != started["id"]
    first = letter(sender, thread, started["id"])
    latest = letter(sender, thread, progress[-1]["id"])
    assert first["kind"] == "started" and first["revision"] == 2
    for m in (first, latest):
        watcher._on_message(m)
    before = len(sender.inputs(s))
    watcher._flush_chat(s)
    until(lambda: len(sender.inputs(s)) > before, what="started delivered inside the peer rate window")
    sender.wait_idle(s)
    delivered = "\n".join(sender.inputs(s)[before:])
    assert "milestone began" in delivered and "milestone progress" not in delivered
    # Expire the real persisted rate gate without sleeping a minute; progress retains its normal rate limit.
    with watcher.db.tx() as c:
        c.execute("UPDATE peer_rate SET last_at=? WHERE target=? AND peer=?",
                  (time.time() - 61, s, f"{target.name}/{w}"))
    watcher._flush_chat(s)
    until(lambda: any("milestone progress 29" in t for t in sender.inputs(s)[before:]),
          what="coalesced progress delivered after started")
    delivered = "\n".join(sender.inputs(s)[before:])
    assert delivered.index("milestone began") < delivered.index("milestone progress 29")
    digest, shown = watcher._digest(thread, [first, latest], s)
    assert shown == [first, latest]
    assert digest.index("milestone began") < digest.index("milestone progress 29")


def test_running_chat_identity_beats_inherited_outer_session_id_and_explicit_as_beats_env(pair):
    sender, target, thread, s, w = open_thread(pair, "peer->master")
    origin, opened = f"{sender.name}/{s}", f"{target.name}/{w}"
    # Claude Code sets CLAUDE_CODE_SESSION_ID for the tool subprocesses of the RUNNING session; a CLAUDE_SESSION_ID
    # inherited from an outer launcher must not override it.
    running = {"CLAUDE_CODE_SESSION_ID": w, "CLAUDE_SESSION_ID": OUTER}
    assert route(target, thread, msg(target, "reply", thread, "--kind", "progress", "--json", "via env",
                                     env=running)) == (opened, origin)
    # An explicit --as wins over every environment identity (the watcher footer passes it on purpose).
    stale = {"CLAUDE_CODE_SESSION_ID": OUTER, "CLAUDE_SESSION_ID": OUTER, "SANTA_PARENT_SESSION": OUTER}
    assert route(target, thread, msg(target, "reply", thread, "--kind", "done", "--as", w, "--json", "via --as",
                                     env=stale)) == (opened, origin)
    assert route(sender, thread, msg(sender, "reply", thread, "--kind", "answer", "--json", "sender via env",
                                     env={"CLAUDE_CODE_SESSION_ID": s, "CLAUDE_SESSION_ID": OUTER})) == (origin, opened)
    # Why CLAUDE_CODE_SESSION_ID is the trusted one: the dashboard chat strips every inherited CLAUDE_CODE_* key,
    # so inside a chat it can only come from that chat's own Claude Code; CLAUDE_SESSION_ID passes through.
    child = target.chat.child_env({"PATH": "/bin", "CLAUDE_SESSION_ID": OUTER, "CLAUDE_CODE_SESSION_ID": OUTER})
    assert "CLAUDE_CODE_SESSION_ID" not in child and child.get("CLAUDE_SESSION_ID") == OUTER
    # An inherited outer id alone is not a party of the thread: an error, never a misroute.
    bad = msg(target, "reply", thread, "--kind", "progress", "outer only", env={"CLAUDE_SESSION_ID": OUTER})
    assert bad.returncode == 1 and "not a party" in bad.stderr, (bad.stdout, bad.stderr)


def test_worker_fallback_renders_only_the_target_hint_and_preserves_peer_text(pair, monkeypatch):
    mac, master = pair()
    config = master.home / "stub.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "fail_models": ["cx/gpt-6-astra[1m]"]}))
    master.chat.MAKI_BIN = master.chat.CLAUDE_BIN
    master.chat.MAKI_PROMPT_ENRICH = False
    send = master.chat.handle_post_send

    def switch_backend(body, *, _bus=None, **kwargs):
        if body.get("session_id") and (_bus or {}).get("spawn_kind") == "worker":
            with master.chat._registry_lock:
                registry = master.registry()
                registry[body["session_id"]]["cli"] = "maki"
                master.chat._save_registry(registry)
        return send(body, _bus=_bus, **kwargs)

    monkeypatch.setattr(master.chat, "handle_post_send", switch_backend)
    master.start()
    mac.start()
    line = master.chat._PROMPTS["mailToolsLine"]
    recap = "  peer recap\r\nงาน\n" + line
    watcher = master.rt.watcher
    peer = {"kind": "turn_ended", "from": "peer/boss-1", "text": recap}
    assert watcher._wrap(peer, "target").endswith(": " + recap)
    mac.ok("POST", "messages", {"from_session_id": "boss-1", "to": "host:master", "kind": "request",
                                "project": PROJECT, "subject": "fallback", "text": recap})
    sid = until(lambda: master.mail_sessions("worker"))[0]
    until(lambda: len(master.inputs(sid)) >= 2, what="model fallback")
    first, retry = master.inputs(sid)[:2]
    stored = watcher.db.one("SELECT prompt FROM spawns WHERE session_id=?", (sid,))["prompt"]
    assert recap in stored and stored.count(line) == 1
    assert first == stored + "\n" + line
    assert retry.split("\n\n", 1)[1] == stored + "\nIn Maki, use Bash, Read, Write and Edit directly."


def test_unknown_or_foreign_identity_is_an_error_not_a_misroute(pair):
    sender, target, thread, s, w = open_thread(pair, "master->peer")
    stranger = msg(target, "reply", thread, "--kind", "progress", "--as", "stranger-session", "x")
    assert stranger.returncode == 1 and "not a party" in stranger.stderr, (stranger.stdout, stranger.stderr)
    # The sender's address belongs to the other host: this dashboard cannot send as it.
    foreign = msg(target, "reply", thread, "--kind", "progress", "--as", f"{sender.name}/{s}", "x")
    assert foreign.returncode == 1 and f"host {sender.name}" in foreign.stderr, (foreign.stdout, foreign.stderr)
    # No identity at all = this host's dashboard-human, which is not a party of a session-to-session thread.
    anonymous = msg(target, "reply", thread, "--kind", "progress", "x")
    assert anonymous.returncode == 1 and "not a party" in anonymous.stderr, (anonymous.stdout, anonymous.stderr)
    after = target.ok("GET", "thread", thread=thread)["messages"]
    assert not [m for m in after if m.get("text") == "x"], [(m["kind"], m["from"], m["to"]) for m in after]
    # Without an identity the human's own inbox still resolves to <host>/dashboard-human.
    inbox = msg(target, "inbox", "--json")
    assert inbox.returncode == 0, inbox.stderr


def test_bare_name_and_explicit_host_routes_from_cli(pair):
    mac, master = pair()
    master.start(watcher=False)
    mac.start(watcher=False)
    code, result = mac.rt.client.write("sessions/upsert", {"batch": [
        {"address": "peer/s1", "name": "Daisy", "role": "boss", "status": "idle"},
        {"address": "peer/s2", "name": "master", "role": "boss", "status": "idle"},
    ]})
    assert code == 200, result
    for target, address in [("Daisy", "peer/s1"), ("master", "peer/s2"), ("host:master", "host:master"), ("peer/s1", "peer/s1")]:
        request = sent(msg(mac, "send", "--as", "sender", "--to", target, "--project", PROJECT, "--json", target))
        assert letter(mac, request["thread"], request["id"])["to"] == address


@pytest.mark.parametrize("unwritable", [False, True])
def test_registered_standalone_hook_reply_without_injected_proof(pair, unwritable):
    from test_agent_bus_live import _events_db, http_json
    mac, master = pair()
    sid = "local-hook-recipient"
    _events_db(mac.home, sid, age=30)
    master.start()
    mac.start()
    sender = master.new_session()
    body = "standalone task\nReply: literal body\nงาน  end"
    req = master.ok("POST", "messages", {"from_session_id": sender, "to": f"peer/{sid}", "kind": "request",
                                          "project": PROJECT, "text": body})
    slot = mac.bus / "deliver" / f"{sid}.json"
    until(slot.exists, what="standalone delivery")
    envelope = json.loads(slot.read_text())
    assert body in envelope["items"][0]["text"] and "msg reply" not in envelope["items"][0]["text"]
    assert "msg reply" in envelope["reply_footer"]["authenticated"]
    if unwritable:
        (mac.bus / "sessions").write_text("not a directory")
    env = {"PATH": os.environ["PATH"], "HOME": str(mac.home), "SANTA_NO_DELEGATE": "1",
           "SANTA_DASHBOARD_URL": mac.dash.url, "CLAUDE_CODE_SESSION_ID": sid}
    def run(*args, payload="", identity=sid):
        return subprocess.run([shutil.which("node"), str(INDEX), *args], input=payload, text=True,
                              capture_output=True, env=dict(env, CLAUDE_CODE_SESSION_ID=identity), cwd=mac.project, timeout=30)
    hook = run("prompt-submit", payload=json.dumps({"session_id": sid, "prompt": "continue", "cwd": str(mac.project)}))
    assert hook.returncode == 0, hook.stderr
    context = json.loads(hook.stdout)["hookSpecificOutput"]["additionalContext"]
    assert body in context
    if unwritable:
        assert "Receive-only" in context and "msg reply" not in context and "--kind may instead" not in context
        return
    assert "msg reply" in context
    credential = mac.bus / "sessions" / f"{sid}.reply"
    assert credential.stat().st_mode & 0o777 == 0o600 and credential.read_text() not in hook.stdout + hook.stderr
    args = ("msg", "reply", req["thread"], "--as", sid, "--kind", "progress", "--in-reply-to", req["id"],
            "--json", "working")
    # SANTA_MAIL_TOKEN is retired on the private tailnet: any trusted caller with --as passes directly
    assert route(mac, req["thread"], run(*args)) == (f"peer/{sid}", f"master/{sender}")
    assert run(*args, identity="").returncode == 0


def test_reused_worker_can_reply_to_second_writer_only_as_assigned(pair):
    target, sender = pair()
    sender.start()
    target.start()
    first = sender.ok("POST", "messages", {"from_session_id": sender.new_session(), "to": "peer/a",
                                           "project": PROJECT, "kind": "request", "text": "original work"})
    thread = first["thread"]
    worker = until(lambda: target.mail_sessions("worker"))[0]
    other = sender.new_session("second writer")
    done = sender.ok("POST", "messages", {"from_session_id": other, "to": "peer/a", "thread": thread,
                                          "kind": "done", "text": "second writer result"})
    until(lambda: any("--in-reply-to " + done["id"] in text for text in target.inputs(worker)), what="reused reply")
    args = ("--in-reply-to", done["id"], "--kind", "progress", "--json", "reviewed")
    outsider = msg(target, "reply", thread, "--as", target.new_session(), *args)
    assert outsider.returncode != 0 and "not the recipient" in outsider.stderr
    assert route(target, thread, msg(target, "reply", thread, "--as", worker, *args)) == (f"peer/{worker}", f"master/{other}")

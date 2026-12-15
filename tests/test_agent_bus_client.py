"""Agent mail client runtime (dashboard/agent_bus.py), HTTP adapter (dashboard/svc_agents.py) and provisioning
(scripts/agent_bus_provision.py). Real SQLite files, real HTTP on ephemeral loopback ports, real threads, temp
HOME directories; nothing is mocked. server.py is never imported here."""
from __future__ import annotations

import hashlib
import http.server
import importlib.util
import json
import os
import secrets
import socket
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
DASH = ROOT / "dashboard"
PROVISION = ROOT / "scripts" / "agent_bus_provision.py"
if str(DASH) not in sys.path:
    sys.path.insert(0, str(DASH))

import agent_bus  # noqa: E402
import svc_agents  # noqa: E402

PROJECT = "SantaClaude"


# ---------------------------------------------------------------- helpers
def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def until(fn, timeout: float = 8.0, step: float = 0.05):
    deadline = time.monotonic() + timeout
    while True:
        v = fn()
        if v:
            return v
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        time.sleep(step)


def write_private(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    path.chmod(0o600)


def make_home(base: Path, name: str, host: str, key: str, po_url: str, *, po_listen=None, keys=None,
              enabled=True) -> Path:
    home = base / name
    bus = home / ".santaclaude" / "agent-bus"
    (home / "projects" / PROJECT).mkdir(parents=True, exist_ok=True)
    write_private(bus / "client.json", {"enabled": enabled, "host": host, "po_url": po_url, "key": key, "mail_key": hashlib.sha256(host.encode()).hexdigest(),
                                        "dashboard_url": f"https://{host}.example.test", "accept_requests": True,
                                        "projects_root": "~/projects"})
    if po_listen is not None:
        write_private(bus / "po.json", {"listen": po_listen})
        write_private(bus / "po-keys.json", {"mail_keys": {h: hashlib.sha256(h.encode()).hexdigest() for h in keys}, "hosts": {h: hashlib.sha256(k.encode()).hexdigest()
                                                       for h, k in keys.items()}})
    return home


def load_chat(home: Path):
    """A separate svc_chat module object bound to `home` (its paths are computed at import)."""
    name = f"svc_chat_{uuid.uuid4().hex[:8]}"
    with mock.patch.dict(os.environ, {"HOME": str(home)}):
        spec = importlib.util.spec_from_file_location(name, DASH / "svc_chat.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod  # dataclasses resolve string annotations through sys.modules
        spec.loader.exec_module(mod)
    assert str(mod.STATE_DIR).startswith(str(home))
    return mod


def http_json(method: str, url: str, body=None, headers=None, timeout=5.0):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data, method=method, headers={"Content-Type": "application/json",
                                                                    **(headers or {})})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raw = e.read()
        return e.code, json.loads(raw) if raw else {}


class DashboardStub:
    """What server.py's wiring does for /api/agents/*: hand the request to svc_agents.handle (real HTTP)."""

    def __init__(self) -> None:
        self.runtime = None
        stub = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):  # noqa: A002
                return

            def _go(self, method):
                p = urllib.parse.urlparse(self.path)
                body = None
                if method == "POST":
                    n = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(n) or b"{}")
                code, obj = svc_agents.handle(method, p.path, urllib.parse.parse_qs(p.query), body, self.headers,
                                              runtime=stub.runtime)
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
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def keys():
    return {"peer": secrets.token_urlsafe(32), "master": secrets.token_urlsafe(32)}


@pytest.fixture
def bus(tmp_path, keys, monkeypatch):
    monkeypatch.setattr(agent_bus.agent_bus_store, "confirm_operator", lambda review: True)
    """Master = post office (loopback route through DashboardStub + extra listener), mac = remote client."""
    dash = DashboardStub()
    lport = free_port()
    master_home = make_home(tmp_path, "master", "master", keys["master"],
                            f"http://127.0.0.1:{dash.port}/api/agents/po", po_listen=[f"127.0.0.1:{lport}"], keys=keys)
    mac_home = make_home(tmp_path, "peer", "peer", keys["peer"], f"http://127.0.0.1:{lport}/api/agents/po")
    mac_chat, master_chat = load_chat(mac_home), load_chat(master_home)
    made = []

    def start(home, chat, **kw):
        kw.setdefault("watcher", False)
        rt = agent_bus.start(home=home, chat=chat, env={}, make_current=False, directory_interval=0.2, **kw)
        assert rt is not None
        made.append(rt)
        return rt

    master = start(master_home, master_chat)
    dash.runtime = master
    until(lambda: master.listeners[0].bound)
    mac = start(mac_home, mac_chat)

    class B:
        pass

    b = B()
    b.master, b.mac, b.dash, b.lport, b.keys = master, mac, dash, lport, keys
    b.master_home, b.mac_home, b.mac_chat, b.master_chat, b.start = master_home, mac_home, mac_chat, master_chat, start
    b.tmp = tmp_path
    yield b
    for rt in made:
        rt.close()
    dash.close()


def H(rt, method, sub, query=None, body=None, headers=None):
    return svc_agents.handle(method, "/api/agents/" + sub, query or {}, body, headers or {}, runtime=rt)


def ok(res):
    code, body = res
    assert code == 200, (code, body)
    return body


# ---------------------------------------------------------------- bus OFF
def _bus_threads():
    return [t.name for t in threading.enumerate() if t.name.startswith("agent-bus")]


@pytest.mark.parametrize("case", ["missing", "disabled", "env_off", "malformed"])
def test_off_starts_nothing(tmp_path, keys, case):
    lport = free_port()
    home = tmp_path / "h"
    if case != "missing":
        make_home(tmp_path, "h", "master", keys["master"], "http://127.0.0.1:1/api/agents/po",
                  po_listen=[f"127.0.0.1:{lport}"], keys=keys, enabled=(case != "disabled"))
    if case == "malformed":
        (home / ".santaclaude" / "agent-bus" / "client.json").write_text("{not json")
    before_files = sorted(p.name for p in (home / ".santaclaude" / "agent-bus").glob("*")) if home.exists() else []
    before_threads = _bus_threads()
    rt = agent_bus.start(home=home, env={"SANTA_BUS": "0"} if case == "env_off" else {}, make_current=False)
    assert rt is None
    assert _bus_threads() == before_threads
    after_files = sorted(p.name for p in (home / ".santaclaude" / "agent-bus").glob("*")) if home.exists() else []
    assert after_files == before_files  # no outbox.db, no po.db
    with socket.socket() as s:  # the PO port was never bound
        s.bind(("127.0.0.1", lport))
    assert svc_agents.handle("GET", "/api/agents/status", {}, None, {}, runtime=None) == \
        (503, {"configured": False})
    code, body = svc_agents.handle("POST", "/api/agents/messages", {}, {"to": "host:peer"}, {}, runtime=None)
    assert code == 503 and body["configured"] is False
    code, _ = svc_agents.handle("GET", "/api/agents/po/status", {}, None, {}, runtime=None)
    assert code == 503


# ---------------------------------------------------------------- two clients, one PO
@pytest.mark.parametrize("value", [False, "false", "0", "", None, 1, "true", True])
def test_autoland_requires_boolean(tmp_path, value):
    import agent_watcher
    home = make_home(tmp_path, "local", "peer", "key", "http://localhost")
    root = agent_bus.bus_dir(home)
    path = root / "client.json"
    write_private(path, {**json.loads(path.read_text()), "cross_host_autoland": value})
    cfg = agent_bus.load_client_config(home)
    assert cfg["cross_host_autoland"] is (value is True)
    client = agent_bus.Client({**cfg, "cross_host_autoland": value}, root)
    watcher = agent_watcher.Watcher(client, None, None, None)
    assert watcher.cross_host_autoland is (value is True)
    watcher.db.close()
    client.close()


def test_human_composer_contract(bus):
    kinds = ok(H(bus.mac, "GET", "status"))["human_kinds"]
    assert kinds["new"] == ("request",)
    assert set(kinds["reply"]) == set(svc_agents.store.KINDS) - {"note"}
    assert "directive" in kinds["reply"]
    static = DASH / "v2/static"
    assert 'src="tabs/agents.js?' in (static / "index.html").read_text()
    assert 'human_kinds?.[thread ? "reply" : "new"]' in (static / "tabs/agents.js").read_text()


def test_two_clients_letter_receipts_status(bus):
    mac, master = bus.mac, bus.master
    sent = ok(H(mac, "POST", "messages", body={"to": "host:master", "kind": "request", "project": PROJECT,
                                              "subject": "build it", "text": "please build", "from_session_id": "boss-1", "session_token": mac.client.session_token("boss-1")}))
    assert sent["queued"] is False and sent["accepted"] is True
    assert sent["thread"].startswith("letter:")
    inbox = ok(H(master, "GET", "inbox", {"agent": ["all-local"], "unread": ["1"]}))
    assert [m["id"] for m in inbox["messages"]] == [sent["id"]] and inbox["stale"] is False
    msg = inbox["messages"][0]
    assert msg["from"] == "peer/boss-1" and msg["revision"] == 1 and msg["updated_at"]
    # master has not polled yet: the public receipt is `queued` with a non-null offline_since (retained, not "accepted")
    assert msg["receipts"][0]["recipient"] == "host:master" and msg["receipts"][0]["state"] == "queued"
    assert msg["receipts"][0]["offline"] is True and msg["receipts"][0]["offline_since"]
    # master replies (master's own client goes through the loopback dashboard route)
    rep = ok(H(master, "POST", "messages", body={"to": "peer/boss-1", "kind": "started", "thread": sent["thread"],
                                                "text": "on it"}))
    assert rep["queued"] is False
    view = ok(H(mac, "GET", "thread", {"thread": [sent["thread"]]}))
    assert [m["kind"] for m in view["messages"]] == ["request", "started"]
    assert view["thread"]["status"] == "started" and view["thread"]["revision"] == 1
    # mac's own host is not polling in this fixture either: the thread row carries the offline qualifier too
    assert view["thread"]["receipt_state"] == "queued" and view["thread"]["offline_since"]
    ok(H(mac, "POST", "read", body={"ids": [rep["id"]]}))
    view = ok(H(master, "GET", "thread", {"thread": sent["thread"]}))
    started = [m for m in view["messages"] if m["kind"] == "started"][0]
    assert started["receipts"][0]["state"] == "read" and started["read_at"]
    threads = ok(H(mac, "GET", "threads"))
    assert threads["threads"][0]["thread"] == sent["thread"] and threads["threads"][0]["receipt_state"] == "read"
    assert threads["threads"][0]["receipt_reason"] is None
    for rt in (mac, master):
        st = ok(H(rt, "GET", "status"))
        assert st["configured"] and st["enabled"] and st["po_reachable"] is True and st["outbox_depth"] == 0
        dumped = json.dumps(st)
        assert bus.keys["peer"] not in dumped and bus.keys["master"] not in dumped
    st = ok(H(master, "GET", "status"))
    assert st["is_post_office"] is True and st["extra_listeners"][0]["bound"] is True
    assert ok(H(mac, "GET", "status"))["is_post_office"] is False


def test_reopen_note_through_dashboard_preserves_digest(bus, monkeypatch):
    mac, master = bus.mac, bus.master
    ok(master.client.write("sessions/upsert", {"batch": [{"session_id": "gone", "status": "running"}]}))
    sent = ok(H(mac, "POST", "messages", body={"to": "master/gone", "project": PROJECT, "text": "original task"}))
    ok(master.client.write("receipts", {"id": sent["id"], "recipient": "master/gone", "state": "delivered"}))
    ok(master.client.write("sessions/upsert", {"batch": [{"session_id": "gone", "status": "done"}]}))
    for note, error in (("x" * 4001, "too_long:note"), (42, "invalid:note"), ("bad\x00note", "invalid:note")):
        assert H(mac, "POST", "threads/reopen", body={"thread": sent["thread"], "note": note}) == (400, {"error": error})
    note = "Human direction\n" + "x" * (4000 - len("Human direction\n"))
    body = {"thread": sent["thread"], "note": note, "by": "dashboard-human"}
    headers = {"Origin": "http://localhost", "Host": "localhost", "Sec-Fetch-Site": "same-origin"}
    # Strict GUI approval mode still enforces human_only when SANTA_MAIL_REQUIRE_GUI_APPROVAL=1
    with monkeypatch.context() as mp:
        mp.setenv("SANTA_MAIL_REQUIRE_GUI_APPROVAL", "1")
        assert H(mac, "POST", "threads/reopen", body=body)[0] == 403
        strict_body = {**body, "confirmed_action": "reopen"}
        for key in ("from_session_id", "agent_id", "by", "actor", "as_session_id"):
            assert H(mac, "POST", "threads/reopen", body={**strict_body, key: "worker"}, headers=headers)[0] == 403
    body["confirmed_action"] = "reopen"
    out = ok(H(mac, "POST", "threads/reopen", body=body, headers=headers))
    assert out["letter"]["text"].startswith(note + "\n\n")
    assert "original task" in "\n".join(out["letter"]["refs"]["untrusted_recap"]) and "Reopened by" in out["letter"]["text"]


def test_threads_purge_route_goes_straight_to_po_and_validates(bus, monkeypatch):
    mac, master = bus.mac, bus.master
    sent = ok(H(mac, "POST", "messages", body={"to": "host:master", "project": PROJECT, "text": "x"}))
    ok(H(master, "POST", "threads/close", body={"thread": sent["thread"], "by": "dashboard-human", "confirmed_action": "close"}, headers={"X-Santa-Human-Confirmation": "close"}))
    for body in ({}, {"stale": True, "threads": [sent["thread"]]}, {"threads": ["bad thread"]},
                 {"stale": "yes"}, {"stale": True, "min_age_hours": -1}, {"stale": True, "min_age_hours": True},
                 {"threads": [sent["thread"]], "protect": "x"}):
        assert H(mac, "POST", "threads/purge", body=body)[0] == 400, body
    assert mac.client.depth() == 0, "destructive writes are never queued"
    dry = ok(H(mac, "POST", "threads/purge", body={"threads": [sent["thread"]], "dry_run": True, "min_age_hours": 0}))
    assert dry["dry_run"] is True and [x["thread"] for x in dry["purged"]] == [sent["thread"]]
    assert dry["export_path"] is None
    assert ok(H(mac, "GET", "thread", query={"thread": sent["thread"]}))["thread"]["thread"] == sent["thread"]
    protected = ok(H(mac, "POST", "thread/purge", body={"stale": True, "min_age_hours": 0, "protect": [sent["thread"]]}))
    assert protected["purged"] == [] and protected["skipped"][0]["reason"] == "protected"
    body = {"threads": [sent["thread"]], "min_age_hours": 0, "by": "dashboard-human"}
    assert ok(H(mac, "POST", "threads/purge", body=body))["dry_run"]
    body.update(dry_run=False, confirmed_action="purge")
    with monkeypatch.context() as mp:
        mp.setenv("SANTA_MAIL_REQUIRE_GUI_APPROVAL", "1")
        assert H(mac, "POST", "threads/purge", body=body)[0] == 403
    real = ok(H(mac, "POST", "threads/purge", body=body))
    assert real["ok"] is True and real["export_path"] and os.path.isfile(real["export_path"])
    assert [x["thread"] for x in real["purged"]] == [sent["thread"]]
    code, gone = H(mac, "GET", "thread", query={"thread": sent["thread"]})
    assert code == 409 and gone["error"] == "purged"

class _PurgeStubPO:
    """A real loopback 'PO' whose purge answer is slow, dropped or garbled, to prove the outcome is reported unknown."""

    def __init__(self, mode: str) -> None:
        stub = self
        self.mode, self.hits, self.release = mode, 0, threading.Event()

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):  # noqa: A002
                return

            def do_POST(self):  # noqa: N802
                stub.hits += 1
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if stub.mode == "slow":
                    stub.release.wait(5)
                    self.close_connection = True
                    return
                if stub.mode == "drop":
                    self.connection.close()
                    return
                raw = b"<html>not json</html>"
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.release.set()
        self.srv.shutdown()
        self.srv.server_close()

@pytest.mark.parametrize("mode", ["slow", "drop", "garbled"])
def test_threads_purge_reports_unknown_outcome_when_po_answer_is_lost(bus, monkeypatch, mode):
    mac = bus.mac
    monkeypatch.setattr(svc_agents, "PURGE_TIMEOUT", 0.4)
    monkeypatch.setattr(mac.client, "confirm_human", lambda action, body: True)
    po = _PurgeStubPO(mode)
    mac.client.po_url = f"http://127.0.0.1:{po.port}/api/agents/po"
    try:
        body = {"threads": ["letter:t-1"], "min_age_hours": 0, "by": "dashboard-human", "confirmed_action": "purge", "dry_run": False}
        code, res = H(mac, "POST", "threads/purge", body=body, headers={"X-Santa-Human-Confirmation": "purge"})
        assert po.hits == 1, "the purge request did reach the PO, so it may have run"
        assert code == 504 and res["ok"] is False
        assert res["error"] == "purge_outcome_unknown" and res["outcome"] == "unknown"
        assert "may" in res["message"] and "already be purged" in res["message"]
        assert res.get("error") != "po_unreachable"
        # A dry run changes nothing, so a lost answer there is an ordinary failure.
        code, res = H(mac, "POST", "threads/purge", body={**body, "dry_run": True})
        assert code != 504 and res["ok"] is False and res["error"] != "purge_outcome_unknown"
    finally:
        po.close()

def test_threads_purge_refused_connection_is_plain_unreachable_not_unknown(bus, monkeypatch):
    mac = bus.mac
    monkeypatch.setattr(svc_agents, "PURGE_TIMEOUT", 0.4)
    mac.client.po_url = f"http://127.0.0.1:{free_port()}/api/agents/po"
    code, res = H(mac, "POST", "threads/purge", body={"stale": True})
    assert code == 502 and res["ok"] is False and res["error"] == "po_unreachable"

def test_threads_continue_close_watch_session_routes(bus):
    mac, master = bus.mac, bus.master
    sent = ok(H(mac, "POST", "messages", body={"to": "host:master", "project": PROJECT, "text": "x"}))
    res = ok(H(mac, "POST", "threads/continue", body={"thread": sent["thread"], "by": "dashboard-human", "confirmed_action": "continue"}, headers={"X-Santa-Human-Confirmation": "continue"}))
    assert res["ok"] is True and res["thread"]["thread"] == sent["thread"] and res["thread"]["spawn_budget"] == 51
    res = ok(H(master, "POST", "threads/close", body={"thread": sent["thread"], "by": "dashboard-human", "confirmed_action": "close"}, headers={"X-Santa-Human-Confirmation": "close"}))
    assert res["ok"] is True and res["thread"]["status"] == "closed"
    # watch: public {address, as_session_id}
    ok(H(mac, "POST", "watch", body={"address": "master/peer-1", "as_session_id": "boss-1"}))
    w = ok(H(mac, "POST", "watch", body={"address": "master/peer-2"}))
    assert w["ok"] is True and w["subscriber"] == "peer/dashboard-human" and w["peer"] == "master/peer-2"
    ok(H(mac, "POST", "unwatch", body={"address": "master/peer-2"}))
    # the PO route itself also accepts the public shape
    code, w2 = http_json("POST", f"http://127.0.0.1:{bus.lport}/api/agents/po/watch",
                         {"address": "master/peer-3", "as_session_id": "boss-1"},
                         {"Authorization": "Bearer " + bus.keys["peer"]})
    assert code == 200 and w2["ok"] is True and w2["subscriber"] == "peer/boss-1"
    ok(mac.client.write("sessions/upsert", {"batch": [{"address": "peer/boss-1", "role": "boss", "origin": "chat",
                                                       "status": "idle", "last_seen": time.time()}]}))
    s = ok(H(mac, "GET", "session", {"address": "peer/boss-1"}))
    assert sorted(s["watching"]) == ["master/peer-1", "master/peer-3"] and s["watched_by"] == []
    assert s["letters"] == [] and s["events"] == []
    # a peer event from master shows up in the session's events (type peer)
    ok(master.client.write("sessions/upsert", {"batch": [{"address": "master/peer-1", "role": "boss",
                                                          "origin": "chat", "status": "idle"}]}))
    ok(master.client.write("events", {"session_address": "master/peer-1", "event": "turn_ended", "recap": "done"}))
    s = ok(H(mac, "GET", "session", {"address": "master/peer-1"}))
    assert s["watched_by"] == ["peer/boss-1"]
    assert [(e["type"], e["name"], e["text"]) for e in s["events"]] == [("peer", "turn_ended", "done")]
    # a system event in a thread view
    view = ok(H(mac, "GET", "thread", {"thread": sent["thread"]}))
    assert any(e["type"] == "system" and e["name"] == "closed" for e in view["events"])
    code, _ = H(mac, "POST", "messages", body={"to": "host:master", "project": PROJECT, "text": "x"},
                headers={"Origin": "https://evil.example", "Host": "127.0.0.1:19888"})
    assert code == 403


def test_spawn_claim_correlated_result_through_outbox(bus):
    master = bus.master
    sent = ok(H(bus.mac, "POST", "messages", body={"to": "host:master", "project": PROJECT, "text": "work"}))
    code, claim = master.client.write("spawn-claim", {"thread": sent["thread"], "letter_id": sent["id"],
                                                      "spawn_kind": "worker"})
    assert code == 200 and claim["granted"] is True and claim["hop"] == 1
    code, again = master.client.write("spawn-claim", {"thread": sent["thread"], "letter_id": sent["id"],
                                                      "spawn_kind": "worker"})
    assert code == 409 and again["granted"] is False and again["claim_id"] == claim["claim_id"]
    code, opened = master.client.write(f"spawn-claim/{claim['claim_id']}/opened",
                                       {"session_address": "master/new-boss"})
    assert code == 200 and opened["state"] == "opened"
    assert master.client.depth() == 0  # the 409 was final, nothing stays queued behind it


def test_extra_listener_serves_only_po_routes_with_auth_and_origin(bus):
    base = f"http://127.0.0.1:{bus.lport}"
    auth = {"Authorization": "Bearer " + bus.keys["peer"]}
    assert http_json("GET", base + "/api/agents/status", headers=auth)[0] == 404
    assert http_json("GET", base + "/", headers=auth)[0] == 404
    assert http_json("GET", base + "/api/events", headers=auth)[0] == 404
    assert http_json("GET", base + "/api/agents/po/status")[0] == 401
    assert http_json("GET", base + "/api/agents/po/status", headers={"Authorization": "Bearer wrong-key-xxxxxxxx"})[0] == 401
    code, st = http_json("GET", base + "/api/agents/po/status", headers=auth)
    assert code == 200 and st["host"] == "peer"  # host derived from the key
    code, _ = http_json("GET", base + "/api/agents/po/status", headers={**auth, "Origin": "https://evil.example"})
    assert code == 403
    code, _ = http_json("GET", base + "/api/agents/po/status",
                        headers={**auth, "Origin": f"http://127.0.0.1:{bus.lport}"})
    assert code == 200
    # client-supplied sender host is ignored: mac's key can never post as master
    code, body = http_json("POST", base + "/api/agents/po/messages",
                           {"id": "forged-1", "from": "master/x", "to": "host:peer", "kind": "request",
                            "project": PROJECT, "text": "t"}, auth)
    assert code == 403 and body["error"] == "sender_host_mismatch"
    # loopback dashboard route needs the key as well
    dash = f"http://127.0.0.1:{bus.dash.port}"
    assert http_json("GET", dash + "/api/agents/po/status")[0] == 401
    assert http_json("GET", dash + "/api/agents/po/status", headers={"Origin": "https://evil.example"})[0] == 403
    # PO-side alias threads/continue
    sent = ok(H(bus.mac, "POST", "messages", body={"to": "host:master", "project": PROJECT, "text": "y"}))
    data = {"thread": sent["thread"]}
    bus.mac.client.confirm_human("continue", data)
    code, body = http_json("POST", base + "/api/agents/po/threads/continue", data, auth)
    assert code == 200 and body["thread"]["thread"] == sent["thread"]


def test_bind_failure_flags_and_retries_without_blocking(tmp_path, keys):
    blocker = socket.socket()
    blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    port = blocker.getsockname()[1]
    home = make_home(tmp_path, "s", "master", keys["master"], "http://127.0.0.1:1/api/agents/po",
                     po_listen=[f"127.0.0.1:{port}"], keys=keys)
    t0 = time.monotonic()
    rt = agent_bus.start(home=home, env={}, make_current=False, listener_retry=0.2, watcher=False)
    try:
        assert time.monotonic() - t0 < 1.0
        st = until(lambda: (lambda s: s if s["extra_listeners"][0]["error"] else None)(rt.status()))
        assert st["extra_listeners"][0]["bound"] is False and "bind failed" in st["extra_listeners"][0]["error"]
        assert st["is_post_office"] is True
        until(lambda: rt.listeners[0].attempts >= 2)  # retrying
        blocker.close()
        until(lambda: rt.listeners[0].bound)
        assert rt.status()["extra_listeners"][0]["error"] is None
        code, _ = http_json("GET", f"http://127.0.0.1:{port}/api/agents/po/status",
                            headers={"Authorization": "Bearer " + keys["peer"]})
        assert code == 200
    finally:
        blocker.close()
        rt.close()


# ---------------------------------------------------------------- outbox: offline, FIFO, restart, coalescing, cache
def _offline_client(tmp_path, keys, port):
    home = make_home(tmp_path, "m", "peer", keys["peer"], f"http://127.0.0.1:{port}/api/agents/po")
    cfg = agent_bus.load_client_config(home)
    return home, agent_bus.Client(cfg, agent_bus.bus_dir(home))


def _po_runtime(tmp_path, keys, port, **kw):
    home = make_home(tmp_path, "po", "master", keys["master"], "http://127.0.0.1:1/api/agents/po",
                     po_listen=[f"127.0.0.1:{port}"], keys=keys)
    rt = agent_bus.start(home=home, env={}, make_current=False, watcher=False, **kw)
    until(lambda: rt.listeners[0].bound)
    return rt


def test_offline_fifo_restart_coalescing_and_permanent_refusal(tmp_path, keys):
    port = free_port()
    _, c = _offline_client(tmp_path, keys, port)
    thread = f"letter:{uuid.uuid4().hex}"
    t0 = time.monotonic()
    code, res = c.write("messages", {"to": "host:master", "kind": "request", "project": PROJECT, "thread": thread,
                                     "text": "first"}, timeout=5)
    assert code == 202 and res["queued"] is True and time.monotonic() - t0 < 2.0  # unreachable -> queued at once
    req_id = res["id"]
    prog_ids = {c.enqueue("messages", {"to": "host:master", "kind": "progress", "thread": thread,
                                       "text": f"step {i}"}) for i in range(5)}
    assert len(prog_ids) == 1  # pending status letters collapse into one row (same id)
    bad = c.enqueue("messages", {"to": "host:master", "kind": "progress", "thread": "letter:nope", "text": "orphan"})
    done = c.enqueue("messages", {"to": "host:master", "kind": "done", "thread": thread, "text": "finished"})
    rows = c.outbox_rows()
    assert [r["body"]["kind"] for r in rows] == ["request", "progress", "progress", "done"]
    assert rows[1]["body"]["text"] == "step 4" and rows[1]["uuid"] == next(iter(prog_ids))
    assert c.status()["last_flush_error"].startswith("po_unreachable")
    assert c.flush_once() == 0 and c.depth() == 4
    c.close()

    _, c2 = _offline_client(tmp_path, keys, port)  # dashboard restart: the queue survived on disk
    assert [r["uuid"] for r in c2.outbox_rows()] == [req_id, next(iter(prog_ids)), bad, done]
    po = _po_runtime(tmp_path, keys, port)
    try:
        assert c2.flush_once() == 4 and c2.depth() == 0
        assert c2.result(bad)[0] == 404 and c2.result(bad)[1]["error"] == "unknown_thread"  # final, not blocking
        assert c2.status()["last_refused"]["error"] == "unknown_thread"
        code, view = c2.read_full("thread", {"thread": thread})
        assert code == 200
        assert [(m["kind"], m["text"], m["revision"]) for m in view["messages"]] == \
            [("request", "first", 1), ("progress", "step 4", 1), ("done", "finished", 1)]
        assert c2.flush_once() == 0  # delivered exactly once
        # online status updates coalesce at the PO: same letter, revision grows
        for i in (5, 6):
            code, r = c2.write("messages", {"to": "host:master", "kind": "progress", "thread": thread,
                                            "text": f"step {i}"})
            assert code == 200 and r["coalesced"] is True
        rt = type("RT", (), {"client": c2})()
        threads = ok(svc_agents._get(rt, "threads", {}))
        assert threads["threads"][0]["revision"] == 3 and threads["threads"][0]["display"].startswith("updated 2x")
    finally:
        po.close()
        c2.close()


def _historical_bus_module(tmp_path, revision, module="agent_bus"):
    """Import the actual git object, not a replica of enqueue or the hub."""
    source = subprocess.check_output(["git", "show", f"{revision}:dashboard/{module}.py"], cwd=ROOT, text=True)
    path = tmp_path / f"{module}_{revision}.py"
    path.write_text(source)
    name = f"historical_{module}_{revision}"
    spec = importlib.util.spec_from_file_location(name, path)
    historical = importlib.util.module_from_spec(spec)
    sys.modules[name] = historical
    spec.loader.exec_module(historical)
    return historical


def _c4_client(module, root):
    return module.Client({"key": "fixture", "host": "peer", "po_url": "http://127.0.0.1:1"}, root,
                         clock=lambda: 1000.0)


def _c4_rows(client):
    rows = [dict(r) for r in client._conn().execute("SELECT * FROM outbox ORDER BY seq")]
    for row in rows:
        row["body"] = json.loads(row["body"])
    return rows


def test_C4_a_collapsed_event_keeps_body_id_and_row_identity(tmp_path):
    c = _c4_client(agent_bus, tmp_path / "bus")
    try:
        old = {"id": "old", "session_address": "peer/worker", "event": "turn_started", "epoch": 10}
        assert c.enqueue("events", old) == "old"
        before, = _c4_rows(c)
        new = {**old, "id": "new", "epoch": 11}
        assert c.enqueue("events", new) == "old"
        row, = _c4_rows(c)
        assert row == {**before, "body": {**new, "id": "old", "own_id": "new"}}
        assert row["uuid"] == row["body"]["id"] == "old"
    finally:
        c.close()


@pytest.mark.parametrize("sub", ["messages", "spawn-claim"])
def test_C4_b_non_event_collapse_matches_base(tmp_path, sub):
    base = _historical_bus_module(tmp_path, "eb648a688e33c348a303b7a3a3f9e1ad53ce2411")
    snapshots = []
    for i, module in enumerate((agent_bus, base)):
        c = _c4_client(module, tmp_path / str(i))
        try:
            field = "id" if sub == "messages" else "client_id"
            body = {field: "first", "thread": "letter:work", "to": "host:master", "kind": "progress"}
            assert c.enqueue(sub, body, ckey="collapse") == "first"
            assert c.enqueue(sub, {**body, field: "later", "text": "new"}, ckey="collapse") == "first"
            row, = _c4_rows(c)
            assert row["uuid"] == row["body"][field] == "first"
            snapshots.append(row)
        finally:
            c.close()
    assert snapshots[0] == snapshots[1]


@pytest.mark.parametrize("sub", sorted(agent_bus.WRITE_SUBS) + ["spawn-claim/fixture/opened"])
def test_C4_c_first_id_retry_updates_in_place(tmp_path, sub):
    c = _c4_client(agent_bus, tmp_path / "bus")
    try:
        field = "id" if sub in ("events", "messages") else "client_id"
        body = {field: "first", "session_address": "peer/worker", "event": "turn_ended", "epoch": 10}
        c.enqueue(sub, body)
        before, = _c4_rows(c)
        retry = {**body, "epoch": 11, "text": "retry"}
        assert c.enqueue(sub, retry) == "first"
        row, = _c4_rows(c)
        assert row == {**before, "body": retry}
    finally:
        c.close()


def test_C4_d_lower_epoch_queues_separately(tmp_path):
    c = _c4_client(agent_bus, tmp_path / "bus")
    try:
        body = {"id": "higher", "session_address": "peer/worker", "event": "turn_started", "epoch": 10}
        c.enqueue("events", body)
        assert c.enqueue("events", {**body, "id": "lower", "epoch": 9}) == "lower"
        assert [(r["uuid"], r["body"]["epoch"]) for r in c.outbox_rows()] == [("higher", 10), ("lower", 9)]
    finally:
        c.close()


@pytest.mark.parametrize("inflight", [True, False], ids=["inflight", "attempted"])
def test_C4_e_attempted_row_is_not_replaced(tmp_path, inflight):
    c = _c4_client(agent_bus, tmp_path / "bus")
    try:
        body = {"id": "first", "session_address": "peer/worker", "event": "turn_ended", "epoch": 10}
        c.enqueue("events", body)
        c.enqueue("events", {**body, "id": "later"})
        c._claim_head()
        if not inflight:
            with c._tx() as conn:
                conn.execute("UPDATE outbox SET inflight=0")
        before, = _c4_rows(c)
        assert c.enqueue("events", {**body, "epoch": 11}) == "first"
        assert _c4_rows(c) == [before]
        assert c.enqueue("events", {**body, "id": "fresh", "epoch": 11}) == "fresh"
        old, new = _c4_rows(c)
        assert old == before and old["attempts"] == 1 and bool(old["inflight"]) == inflight
        assert new["uuid"] == new["body"]["id"] == "fresh"
    finally:
        c.close()


@pytest.mark.parametrize("revision", ["723f6d45f951781f83d7ab78fa62cf22ba6c6fa7",
                                      "8cb4cc384e6d4d221a2c48b73843f0d097613acd"], ids=["rev11", "rev12"])
def test_C4_f_open_historical_database(tmp_path, revision):
    historical = _historical_bus_module(tmp_path, revision)
    root = tmp_path / "bus"
    c = _c4_client(historical, root)
    body = {"id": "first", "session_address": "peer/worker", "event": "turn_ended", "epoch": 10}
    try:
        c.enqueue("events", body)
        c.enqueue("events", {**body, "id": "later"})
        before = _c4_rows(c)
        if revision.startswith("723"):
            assert c._conn().execute("SELECT COUNT(*) FROM outbox_alias").fetchone()[0] == 1
        else:
            assert before[0]["origin"] == "first"
    finally:
        c.close()
    c = _c4_client(agent_bus, root)
    try:
        assert _c4_rows(c) == before
        assert not c._conn().execute("SELECT 1 FROM sqlite_master WHERE name='outbox_alias'").fetchone()
        assert c.enqueue("events", {**body, "id": "fresh", "epoch": 11}) == before[0]["uuid"]
        row, = _c4_rows(c)
        assert row["uuid"] == before[0]["uuid"]
        assert row["body"]["id"] == before[0]["body"].get("id", before[0]["uuid"])
        assert row["body"]["own_id"] == "fresh"
        if revision.startswith("8cb"):
            assert row["origin"] == "first"  # Left in place, not consulted or backfilled.
    finally:
        c.close()


def test_C5_h_cross_sub_collapse_matches_base(tmp_path):
    base = _historical_bus_module(tmp_path, "eb648a688e33c348a303b7a3a3f9e1ad53ce2411")
    for first_sub, later_sub in (("messages", "events"), ("events", "messages")):
        snapshots = []
        for i, module in enumerate((agent_bus, base)):
            c = _c4_client(module, tmp_path / f"{first_sub}-{later_sub}-{i}")
            try:
                first = {"id": "X", "from": "master/worker", "to": "peer/dashboard-human",
                         "kind": "request", "text": "old", "project": "fixture"}
                later = {**first, "id": "Y", "text": "new", "session_address": "master/worker",
                         "event": "turn_ended", "epoch": 10}
                assert c.enqueue(first_sub, first, ckey="public-shared") == "X"
                assert c.enqueue(later_sub, later, ckey="public-shared") == "X"
                row, = _c4_rows(c)
                assert row["seq"] == 1 and row["uuid"] == "X" and row["sub"] == first_sub
                assert row["body"] == {**later, "id": "X"}
                snapshots.append(row)
            finally:
                c.close()
        if first_sub != later_sub:
            assert snapshots[0] == snapshots[1]


def test_F1_i_composed_cross_route_inherits_row_id(tmp_path):
    base = _historical_bus_module(tmp_path, "eb648a688e33c348a303b7a3a3f9e1ad53ce2411")
    hub = _historical_bus_module(tmp_path, "eb648a688e33c348a303b7a3a3f9e1ad53ce2411", "agent_bus_store")
    snapshots = []
    for i, module in enumerate((agent_bus, base)):
        c = _c4_client(module, tmp_path / f"client-{i}")
        po = hub.PostOffice(tmp_path / f"hub-{i}.db", clock=lambda: 1000.0)
        po._known_hosts = lambda: {"peer": "fixture", "master": "fixture"}

        def transport(method, sub, body, **kwargs):
            return po.dispatch(method, sub, "peer", body)

        def lost(*args, **kwargs):
            assert transport(*args, **kwargs)[0] == 200
            return 0, {"error": "lost response"}

        try:
            x = {"id": "X", "session_address": "peer/worker", "event": "turn_ended", "epoch": 10, "recap": "first"}
            y = {**x, "id": "Y"}
            c.enqueue("events", x, ckey="public-shared")
            c.enqueue("events", y, ckey="public-shared")
            c.request = lost
            assert c._drain() == (0, True, False)
            c.request = transport
            assert c._drain() == (1, False, False)
            assert transport("POST", "events", {**x, "id": "end", "event": "session_ended"})[0] == 200
            c.enqueue("events", {**x, "id": "X2"}, ckey="public-shared")
            c.enqueue("events", y, ckey="public-shared")
            message = {"id": "Z", "from": "peer/worker", "to": "master/dashboard-human", "kind": "request",
                       "text": "new", "project": "fixture", "session_address": "peer/worker",
                       "event": "turn_started", "epoch": 20, "recap": "NEW WORK"}
            assert c.enqueue("messages", message, ckey="public-shared") == "X2"
            row, = _c4_rows(c)
            assert row["uuid"] == row["body"]["id"] == "X2"
            assert row["sub"] == "events" and row["body"] == {**message, "id": "X2"}
            snapshots.append(row)
        finally:
            c.close()
            po.close()
    assert snapshots[0] == snapshots[1]


@pytest.mark.parametrize("later_sub", ["events", "messages"])
def test_F1_j_stored_claim_extra_id_matches_base(tmp_path, later_sub):
    base = _historical_bus_module(tmp_path, "eb648a688e33c348a303b7a3a3f9e1ad53ce2411")
    snapshots = []
    for i, module in enumerate((agent_bus, base)):
        c = _c4_client(module, tmp_path / str(i))
        try:
            c.enqueue("spawn-claim", {"client_id": "claim", "id": "extra"}, ckey="public-shared")
            body = {"id": "new", "session_address": "peer/worker", "event": "turn_started", "epoch": 20}
            assert c.enqueue(later_sub, body, ckey="public-shared") == "claim"
            row, = _c4_rows(c)
            assert row["uuid"] == "claim" and row["sub"] == "spawn-claim"
            assert row["body"] == {**body, "id": "extra"}
            snapshots.append(row)
        finally:
            c.close()
    assert snapshots[0] == snapshots[1]


def test_C4_g_seeded_whole_outbox_parity_twice(tmp_path):

    import random

    base = _historical_bus_module(tmp_path, "eb648a688e33c348a303b7a3a3f9e1ad53ce2411")
    rng = random.Random(12071162)
    schedule = []
    subs = ["events", "messages", "sessions/upsert", "spawn-claim"]
    # Deliberately prime first/later retries and all epoch directions before the random continuation.
    for sub in subs:
        for ident, epoch in (("first", 10), ("later", 11), ("first", 9), ("later", 12), ("first", 12)):
            schedule.append(("enqueue", sub, ident, epoch, 0))
    for slot, (first_sub, later_sub) in enumerate((("messages", "events"), ("spawn-claim", "events"),
                                                  ("events", "messages"), ("events", "spawn-claim")), 3):
        schedule.extend([("enqueue", first_sub, "cross-first", 10, slot),
                         ("enqueue", later_sub, "cross-later", 11, slot),
                         ("drain", later_sub, "unused", 11, slot)])
    for step in range(180):
        op = rng.choices(["enqueue", "drain", "discard"], [8, 1, 1])[0]
        schedule.append((op, rng.choice(subs), rng.choice(["first", "later", f"new-{step}"]),
                         rng.choice([9, 10, 11, 12]), rng.randrange(3)))
    schedule.extend([("enqueue", "events", "compose-X", 10, 7),
                     ("enqueue", "events", "compose-Y", 11, 7),
                     ("enqueue", "messages", "compose-Z", 20, 7)])
    assert len(schedule) == 215 and {op[0] for op in schedule} == {"enqueue", "drain", "discard"}
    runs = []
    for repeat in range(2):
        clients = [_c4_client(module, tmp_path / f"{repeat}-{i}") for i, module in enumerate((agent_bus, base))]
        history = []
        # Real _drain owns claims, results and deletion; only the HTTP response is stubbed.
        for c in clients:
            c.request = lambda method, sub, body, **kw: (200, {"accepted": True})
        try:
            for op, sub, ident, epoch, slot in schedule:
                ident = sub.replace("/", "-") + "-" + ident
                body = {"id" if sub in ("events", "messages") else "client_id": ident}
                if sub == "events":
                    body.update(session_address=f"peer/worker-{slot}", event="turn_ended", epoch=epoch)
                elif sub == "sessions/upsert":
                    body["batch"] = [{"session_id": f"worker-{slot}", "status": "running", "epoch": epoch}]
                else:
                    body.update(thread=f"letter:work-{slot}", to="host:master", kind="progress", text=str(epoch), from_session_id="worker")
                results = []
                for c in clients:
                    if op == "enqueue":
                        key = f"cross-{slot}" if slot >= 3 else f"claims-{slot}" if sub == "spawn-claim" else None
                        results.append(c.enqueue(sub, body, ckey=key))
                    elif op == "drain":
                        rows = c.outbox_rows()
                        results.append(c._drain(stop_after=rows[0]["uuid"] if rows else None))
                    else:
                        results.append(c.discard_thread(f"letter:work-{slot}"))
                assert results[0] == results[1]
                n, b = [_c4_rows(c) for c in clients]
                assert len(n) == len(b)
                for nr, br in zip(n, b):
                    nr = {**nr, "body": {k: v for k, v in nr["body"].items() if k != "own_id"}}
                    assert nr == br  # No id exemption: uuid, seq, bodies, timestamps, attempts and inflight.
                history.append((results, n, b))
            for route in ("sessions/upsert", "thread/close", "thread/continue", "thread/reopen",
                          "watch", "receipts", "spawn-claim"):
                for same_uuid in (False, True):
                    for c in clients:
                        c._drain()
                    for sub, body, key in (
                        ("events", {"id": "X", "session_address": "peer/worker", "event": "turn_ended"}, "shared"),
                        (route, {"client_id": "X" if same_uuid else "carrier", "id": "extra", "batch": []},
                         None if same_uuid else "shared"),
                        ("messages", {"id": "Z", "session_address": "peer/worker", "event": "turn_started"}, "shared"),
                    ):
                        results = [c.enqueue(sub, body, ckey=key) for c in clients]
                        assert results[0] == results[1]
                        n, b = [_c4_rows(c) for c in clients]
                        for row in n:
                            row["body"].pop("own_id", None)
                        assert n == b, (route, same_uuid, sub, n, b)
                        history.append((results, n, b))
                    assert n[0]["body"]["id"] == "extra"
            runs.append(history)
        finally:
            for c in clients:
                c.close()
    assert runs[0] == runs[1]


def test_inflight_row_is_not_collapsed_and_resent_after_restart(tmp_path, keys):
    port = free_port()
    _, c = _offline_client(tmp_path, keys, port)
    th = f"letter:{uuid.uuid4().hex}"
    c.enqueue("messages", {"to": "host:master", "kind": "request", "project": PROJECT, "thread": th, "text": "r"})
    a = c.enqueue("messages", {"to": "host:master", "kind": "progress", "thread": th, "text": "p1"})
    c._claim_head()  # request now on the wire (in flight)
    b = c.enqueue("messages", {"to": "host:master", "kind": "request", "project": PROJECT, "thread": th, "text": "r"})
    assert b != c.outbox_rows()[0]["uuid"]  # requests never collapse
    a2 = c.enqueue("messages", {"to": "host:master", "kind": "progress", "thread": th, "text": "p2"})
    assert a2 == a and c.depth() == 3
    c.close()
    _, c2 = _offline_client(tmp_path, keys, port)
    assert not any(r["inflight"] for r in c2.outbox_rows())
    po = _po_runtime(tmp_path, keys, port)
    try:
        assert c2.flush_once() == 3
        _, view = c2.read_full("thread", {"thread": th})
        # identical request resent -> PO bumps the revision of the same letter (coalesce contract)
        assert [(m["kind"], m["revision"]) for m in view["messages"]] == [("request", 2), ("progress", 1)]
        assert view["messages"][1]["text"] == "p2"
    finally:
        po.close()
        c2.close()


def test_flusher_backoff_then_delivers_when_po_comes_up(tmp_path, keys):
    port = free_port()
    _, c = _offline_client(tmp_path, keys, port)
    c.backoff_base, c.backoff_max = 0.05, 0.2
    stop = threading.Event()
    t = threading.Thread(target=c.run_flusher, args=(stop,), daemon=True)
    t.start()
    po = None
    try:
        th = f"letter:{uuid.uuid4().hex}"
        ids = [c.enqueue("messages", {"to": "host:master", "kind": k, "project": PROJECT, "thread": th, "text": k})
               for k in ("request", "question", "done")]
        until(lambda: c.status()["backoff_s"] == 0.2)  # capped exponential backoff
        assert c.depth() == 3
        po = _po_runtime(tmp_path, keys, port)
        until(lambda: c.depth() == 0)
        assert [c.result(i)[0] for i in ids] == [200, 200, 200]
        _, view = c.read_full("thread", {"thread": th})
        assert [m["kind"] for m in view["messages"]] == ["request", "question", "done"]
        until(lambda: c.status()["backoff_s"] == 0.0)
    finally:
        stop.set()
        c.wake.set()
        c.kick.set()
        t.join(5)
        if po:
            po.close()
        c.close()


def test_reads_fall_back_to_cache_marked_stale(tmp_path, keys):
    port = free_port()
    _, c = _offline_client(tmp_path, keys, port)
    po = _po_runtime(tmp_path, keys, port)
    try:
        c.write("messages", {"to": "host:master", "kind": "request", "project": PROJECT, "text": "hello"})
        rt = type("RT", (), {"client": c, "status": lambda self: {}})()
        assert ok(svc_agents._get(rt, "threads", {"limit": "5"}))["threads"][0]["revision"] == 1  # caches details
        code, fresh = c.read_full("threads", {"limit": 5})
        assert code == 200 and fresh["stale"] is False and len(fresh["threads"]) == 1
    finally:
        po.close()
    t0 = time.monotonic()
    code, stale = c.read_full("threads", {"limit": 5})
    assert time.monotonic() - t0 < 3.5
    assert code == 200 and stale["stale"] is True and stale["threads"] == fresh["threads"]
    assert stale["error"] == "po_unreachable"
    code, none = c.read_full("sessions", {})
    assert code == 503 and none["stale"] is True
    code, body = svc_agents._get(rt, "threads", {"limit": "5"})
    assert code == 200 and body["stale"] is True and body["threads"][0]["revision"] == 1
    c.close()


# ---------------------------------------------------------------- directory
EVENTS_SCHEMA = (
    """CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, event_type TEXT NOT NULL,
       source_app TEXT, session_id TEXT, agent_id TEXT, role TEXT, model TEXT, tool_name TEXT, tool_input TEXT,
       tool_output TEXT, duration_ms REAL, status TEXT, is_loop INTEGER DEFAULT 0, cwd TEXT)""",
    "CREATE TABLE sessions (session_id TEXT PRIMARY KEY, day TEXT NOT NULL, n INTEGER NOT NULL, title TEXT, "
    "created REAL NOT NULL, UNIQUE(day, n))",
    "CREATE TABLE ended (session_id TEXT NOT NULL, agent_id TEXT NOT NULL, ended_at REAL NOT NULL, reason TEXT, "
    "PRIMARY KEY (session_id, agent_id))",
)


def test_directory_from_fixture_sources_changed_rows_only(tmp_path, keys):
    port = free_port()
    home, c = _offline_client(tmp_path, keys, port)
    chat = load_chat(home)
    now = time.time()
    proj = str(home / "projects" / PROJECT)
    ev = home / ".santaclaude" / "events.db"
    conn = sqlite3.connect(ev)
    for s in EVENTS_SCHEMA:
        conn.execute(s)
    s_run, s_idle, s_end, s_marked = (str(uuid.uuid4()) for _ in range(4))
    rows = [(now - 400, "PreToolUse", s_run, s_run[:8], "Bash", proj), (now - 30, "PostToolUse", s_run, s_run[:8], "Read", proj),
            (now - 600, "PreToolUse", s_idle, s_idle[:8], "Edit", proj + "/dashboard"),
            (now - 50, "PreToolUse", s_end, s_end[:8], "Bash", proj), (now - 40, "SessionEnd", s_end, s_end[:8], None, proj),
            (now - 20, "PreToolUse", s_marked, s_marked[:8], "Bash", "/tmp/elsewhere")]
    conn.executemany("INSERT INTO events(ts, event_type, session_id, agent_id, tool_name, cwd) VALUES (?,?,?,?,?,?)", rows)
    conn.execute("INSERT INTO sessions VALUES (?,?,?,?,?)", (s_run, "2026-10-21", 1, "Fix the bus", now))
    conn.execute("INSERT INTO ended VALUES (?,?,?,?)", (s_marked, s_marked[:8], now - 10, "exit"))
    conn.commit()
    conn.close()
    pdir = home / ".santaclaude" / "pipelines"
    pdir.mkdir(parents=True)
    (pdir / "pipe_abc.json").write_text(json.dumps({
        "pipelineId": "pipe_abc", "name": "demo swarm", "status": "running", "cwd": proj, "session_id": s_run,
        "runner_pid": os.getpid(), "updated_at": now * 1000,
        "tasks": [{"id": "t1", "title": "Write code", "status": "running", "model": "a/opus-4", "live_log": ["l1", "l2"]},
                  {"id": "t2", "title": "Review", "status": "completed", "model": None}]}))
    chat_sid, mail_sid = str(uuid.uuid4()), str(uuid.uuid4())
    reg = {chat_sid: {"session_id": chat_sid, "title": "Human chat", "cwd": proj, "model": "a/sonnet",
                      "created": now - 100, "updated": now - 5},
           mail_sid: {"session_id": mail_sid, "title": "✉ peer: build", "cwd": proj, "origin": "mail",
                      "parent": "master/boss-9", "created": now - 50, "updated": now - 1}}
    write_private(Path(chat.STATE_DIR) / "chats.json", {"sessions": reg})
    st = chat.SessionState()
    st.busy = True
    chat._session_states[mail_sid] = st

    d = agent_bus.Directory(c, ev, pdir, chat)
    assert d.build_once() == 9
    batch = {e["address"]: e for r in c.outbox_rows() for e in r["body"]["batch"]}
    h = "peer/"
    assert batch[h + s_run]["status"] == "running" and batch[h + s_run]["role"] == "boss"
    assert batch[h + s_run]["origin"] == "hook" and batch[h + s_run]["project"] == PROJECT
    assert batch[h + s_run]["title"] == "Fix the bus" and batch[h + s_run]["last_activity"] == "PostToolUse Read"
    assert batch[h + s_idle]["status"] == "idle" and batch[h + s_idle]["project"] == PROJECT
    assert batch[h + s_end]["status"] == "done" and batch[h + s_end]["ended_at"] == pytest.approx(now - 40)
    assert batch[h + s_marked]["status"] == "done" and batch[h + s_marked]["project"] == "elsewhere"
    assert batch[h + "pipeline:pipe_abc"]["role"] == "pipeline" and batch[h + "pipeline:pipe_abc"]["parent"] == h + s_run
    assert batch[h + "pipeline:pipe_abc"]["last_activity"] == "1/2 tasks running"
    w1 = batch[h + "pipeline:pipe_abc:t1"]
    assert (w1["role"], w1["status"], w1["provider"], w1["model"], w1["parent"], w1["last_activity"]) == \
        ("worker", "running", "a", "opus-4", h + "pipeline:pipe_abc", "l2")
    assert batch[h + "pipeline:pipe_abc:t2"]["status"] == "done"
    assert (batch[h + chat_sid]["role"], batch[h + chat_sid]["origin"], batch[h + chat_sid]["status"]) == \
        ("human", "chat", "idle")
    m = batch[h + mail_sid]
    assert (m["role"], m["origin"], m["status"], m["parent"]) == ("boss", "mail", "running", "master/boss-9")

    assert d.build_once() == 0  # nothing changed -> nothing queued
    reg[chat_sid]["title"] = "Renamed chat"
    write_private(Path(chat.STATE_DIR) / "chats.json", {"sessions": reg})
    assert d.build_once() == 1
    del reg[chat_sid]
    write_private(Path(chat.STATE_DIR) / "chats.json", {"sessions": reg})
    assert d.build_once() == 1
    assert c.depth() == 1  # every pending directory batch merged into ONE outbox row
    merged = {e["address"]: e for e in c.outbox_rows()[0]["body"]["batch"]}
    assert merged[h + chat_sid]["state"] == "ended" and merged[h + chat_sid]["name"] == "Renamed chat"
    conn = sqlite3.connect(ev)
    conn.execute("INSERT INTO events(ts, event_type, session_id, agent_id, tool_name, cwd) VALUES (?,?,?,?,?,?)",
                 (now - 1, "PreToolUse", s_idle, s_idle[:8], "Grep", proj))
    conn.commit()
    conn.close()
    assert d.build_once() == 1  # incremental by event id: only the touched session

    po = _po_runtime(tmp_path, keys, port)
    try:
        assert c.flush_once() == 1
        _, listed = c.read_full("sessions", {"host": "peer", "limit": 50})
        by = {s["address"]: s for s in listed["sessions"]}
        assert len(by) == 9 and by[h + chat_sid]["state"] == "ended"
        assert by[h + s_idle]["status"] == "running"
        _, active = c.read_full("sessions", {"host": "peer", "active": 1})
        assert h + chat_sid not in {s["address"] for s in active["sessions"]}
    finally:
        po.close()
        c.close()


def test_directory_thread_publishes_chat_sessions_end_to_end(bus):
    sid = str(uuid.uuid4())
    write_private(Path(bus.mac_chat.STATE_DIR) / "chats.json",
                  {"sessions": {sid: {"session_id": sid, "title": "Mac chat", "cwd": str(bus.mac_home / "projects" / PROJECT),
                                      "created": time.time(), "updated": time.time()}}})
    found = until(lambda: [s for s in ok(H(bus.master, "GET", "sessions", {"host": "peer"}))["sessions"]
                           if s["session_id"] == sid])
    assert found[0]["project"] == PROJECT and found[0]["role"] == "human" and found[0]["dashboard_url"]


# ---------------------------------------------------------------- watcher hook-up
def test_real_watcher_is_started_lazily_and_stopped_with_the_runtime(tmp_path, keys):
    import agent_watcher

    home = make_home(tmp_path, "w", "peer", keys["peer"], "http://127.0.0.1:1/api/agents/po")
    chat = load_chat(home)
    rt = agent_bus.start(home=home, chat=chat, env={}, make_current=False)  # default factory: agent_watcher
    try:
        w = rt.watcher
        assert isinstance(w, agent_watcher.Watcher) and rt.watcher_error is None
        assert w.client is rt.client and w.chat is chat
        assert w.events_db == home / ".santaclaude" / "events.db"
        assert w.pipelines_dir == home / ".santaclaude" / "pipelines"
        # the writer takes watcher.lock first; only then the stream hook feeds it and the poll thread exists
        until(lambda: w.status()["lock"] == "held" and w._events in chat._bus_sinks)
        assert {"agent-bus-watcher", "agent-bus-watcher-poll"} <= set(_bus_threads())
        st = until(lambda: (lambda s: s if s["watcher"]["last_error"] else None)(rt.status()))
        assert st["watcher"]["running"] is True and st["watcher"]["online"] is False  # PO unreachable: flagged
        assert "po_unreachable" in st["watcher"]["last_error"] and st["watcher"]["opened_total"] == 0
    finally:
        rt.close()
    assert chat._bus_sinks == ()
    until(lambda: not {"agent-bus-watcher", "agent-bus-watcher-poll"} & set(_bus_threads()))

    def broken(*a):
        raise RuntimeError("boom")

    rt = agent_bus.start(home=home, env={}, make_current=False, watcher_factory=broken)
    try:
        st = rt.status()
        assert st["watcher"]["running"] is False and "boom" in st["watcher"]["last_error"]
        assert st["configured"] is True
    finally:
        rt.close()


# ---------------------------------------------------------------- provisioning (subprocess, temp HOME)
def _prov(home: Path, *args, stdin: str | None = None):
    env = {k: v for k, v in os.environ.items() if k not in ("HOME",)}
    env["HOME"] = str(home)
    return subprocess.run([sys.executable, str(PROVISION), *args], input=stdin, capture_output=True, text=True,
                          env=env, timeout=30)


def test_provision_end_to_end(tmp_path, keys):
    home = tmp_path / "ph"
    home.mkdir()
    bus = home / ".santaclaude" / "agent-bus"
    r = _prov(home, "po-init", "--listen", f"127.0.0.1:{free_port()}")
    assert r.returncode == 0, r.stderr
    for host in ("peer", "master"):
        r = _prov(home, "po-add-host", host, stdin=keys[host] + "\n")
        assert r.returncode == 0, r.stderr
        assert keys[host] not in r.stdout + r.stderr
    r = _prov(home, "client-config", "--host", "master", "--po-url", "http://127.0.0.1:9/api/agents/po",
              "--dashboard-url", "https://scs.example.test", stdin=keys["master"])
    assert r.returncode == 0, r.stderr
    assert keys["master"] not in r.stdout + r.stderr
    assert stat.S_IMODE(bus.stat().st_mode) == 0o700
    for f in ("po.json", "po-keys.json", "client.json"):
        assert stat.S_IMODE((bus / f).stat().st_mode) == 0o600, f
    stored = json.loads((bus / "po-keys.json").read_text())["hosts"]
    assert stored == {h: hashlib.sha256(k.encode()).hexdigest() for h, k in keys.items()}
    assert keys["peer"] not in (bus / "po-keys.json").read_text()
    cfg = json.loads((bus / "client.json").read_text())
    assert cfg["enabled"] is True and cfg["key"] == keys["master"] and cfg["host"] == "master"
    assert not list(bus.glob("*.tmp")) and not list(bus.glob(".*.tmp"))
    # refusals: empty / short key, reused key, key never accepted as an argument
    assert _prov(home, "po-add-host", "other", stdin="").returncode != 0
    assert _prov(home, "po-add-host", "other", stdin="short").returncode != 0
    assert _prov(home, "po-add-host", "other", stdin=keys["peer"]).returncode != 0
    assert _prov(home, "client-config", "--host", "x", "--po-url", "http://a/b", "--dashboard-url", "http://c",
                 "--key", keys["peer"]).returncode != 0
    assert _prov(home, "disable").returncode == 0
    assert agent_bus.load_client_config(home) is None
    assert agent_bus.start(home=home, env={}, make_current=False) is None
    assert _prov(home, "enable").returncode == 0
    assert stat.S_IMODE((bus / "client.json").stat().st_mode) == 0o600
    rt = agent_bus.start(home=home, env={}, make_current=False, watcher=False)
    try:
        assert rt is not None and rt.po is not None
        assert rt.po.authenticate("Bearer " + keys["peer"]) == "peer"
        assert rt.po.authenticate("Bearer " + keys["master"]) == "master"
        until(lambda: rt.listeners[0].bound)
    finally:
        rt.close()


def test_native_approval_and_session_provenance(bus, monkeypatch):
    mac, po = bus.mac, bus.master.po
    base = {"to": "host:master", "project": PROJECT, "text": "review me"}
    sent = ok(H(mac, "POST", "messages", body=dict(base, from_role="boss")))
    letter = ok(po.dispatch("GET", "messages", "peer", {"id": sent["id"]}))["message"]
    assert (letter["from"], letter["from_role"], letter["verified"]) == ("peer/anonymous", "unknown", False)
    # SANTA_MAIL_TOKEN is retired on the private tailnet: messages pass with or without session_token
    for sid in ("boss", "checker"):
        msg = dict(base, from_session_id=sid, id=f"no-tok-{sid}", kind="request")
        assert H(mac, "POST", "messages", body=msg)[0] == 200
        assert H(mac, "POST", "messages", body=dict(msg, id=f"any-tok-{sid}", session_token=mac.client.session_token("other")))[0] == 200
        assert po.dispatch("POST", "messages", "peer", dict(msg, id=f"direct-{sid}"))[0] == 200
    message = dict(base, by="dashboard-human", confirmed_action="messages")
    monkeypatch.setenv("SANTA_MAIL_REQUIRE_GUI_APPROVAL", "1")
    monkeypatch.setattr(agent_bus.agent_bus_store, "confirm_operator", lambda review: False)
    assert H(mac, "POST", "messages", body=message)[0] == 403
    headers = {"Origin": "http://localhost", "Host": "localhost", "Sec-Fetch-Site": "same-origin"}
    action = {"thread": sent["thread"], "by": "dashboard-human"}
    for name in ("close", "continue", "reopen"):
        assert H(mac, "POST", "threads/" + name, body=dict(action, confirmed_action=name), headers=headers)[0] == 403
        assert po.dispatch("POST", "thread/" + name, "peer", {"thread": sent["thread"]})[0] == 403
    reviews = []
    monkeypatch.setattr(agent_bus.agent_bus_store, "confirm_operator", lambda review: not reviews.append(json.loads(review)))
    conflict = dict(message, thread=sent["thread"], project="other")
    assert H(mac, "POST", "messages", body=conflict, headers=headers)[0] == 403
    assert not reviews
    human = ok(H(mac, "POST", "messages", body=message, headers=headers))
    letter = ok(po.dispatch("GET", "messages", "peer", {"id": human["id"]}))["message"]
    assert letter["verified"] and letter["from"] == "peer/dashboard-human"
    assert reviews[-1]["reviewed_target"] == "host:master"
    assert mac.client.confirm_human("continue", action)
    for change in ({"thread": human["thread"]}, {"by": "boss"}, {"client_id": "new"}):
        assert po.dispatch("POST", "thread/continue", "peer", {**action, **change})[0] == 403
    assert po.dispatch("POST", "thread/close", "peer", action)[0] == 403
    first = ok(po.dispatch("POST", "thread/continue", "peer", action))
    retry = ok(po.dispatch("POST", "thread/continue", "peer", action))
    assert retry["duplicate"] and first["thread"]["spawn_budget"] == retry["thread"]["spawn_budget"]
    ok(H(mac, "POST", "threads/close", body={"thread": sent["thread"], "by": "dashboard-human",
                                           "confirmed_action": "close"}, headers=headers))
    assert po._conn().execute("SELECT closed_by FROM threads WHERE thread=?", (sent["thread"],)).fetchone()[0] == "peer/dashboard-human"


def test_provision_preserves_policy_and_requires_matching_keys(bus):
    path = bus.mac.root / "client.json"
    cfg = json.loads(path.read_text())
    mail_key = cfg.pop("mail_key")
    policy = dict(cross_host_autoland=False, projects_roots=[str(bus.mac_home / "projects")],
                  accept_requests=False, custom={"keep": 1})
    write_private(path, {**cfg, **policy})
    args = ("client-config", "--host", "peer", "--po-url", cfg["po_url"], "--dashboard-url", cfg["dashboard_url"])
    for key in (cfg["key"], cfg["key"] + "\n" + "a" * 64, cfg["key"] + "\n" + mail_key):
        assert _prov(bus.mac_home, *args, stdin=key).returncode == 0
        stored = json.loads(path.read_text())
        assert all(stored[k] == v for k, v in policy.items())
        config = agent_bus.load_client_config(bus.mac_home)
        assert config["cross_host_autoland"] is False
        rt = agent_bus.Runtime(bus.mac_home, config, watcher=False)
        try:
            status = rt.status()
            assert not status["accept_requests"]
            assert status["authenticated_mail"] == key.endswith(mail_key)
            if status["authenticated_mail"]:
                with mock.patch.object(rt.client, "request", return_value=(404, {})):
                    old_po = rt.status()
                    assert not old_po["authenticated_mail"] and "Incompatible PO" in old_po["mail_error"]
            else:
                assert ("mismatched" if "\n" in key else "Missing") in status["mail_error"]
                assert rt.client.request("POST", "spawn-claim", {})[0] == 503
        finally:
            rt.close()


def test_delivery_readiness_rejects_nonce_only_and_unsigned_capabilities(bus, tmp_path):
    (tmp_path / "dashboard").mkdir()
    (tmp_path / "templates").symlink_to(ROOT / "templates")
    old = _historical_bus_module(tmp_path / "dashboard", "2619f3f", "agent_bus_store")
    po = old.PostOffice(tmp_path / "m6.db", keys_path=bus.master.root / "po-keys.json")
    try:
        with mock.patch.object(bus.master, "po", po):
            assert bus.mac.client.request("POST", "handoff", {})[0] == 404
            status = bus.mac.status()
            assert status["po_reachable"] and not status["authenticated_mail"]
            assert status["mail_error"] == "po_capability_missing:handoff"
    finally:
        po.close()
    assert bus.mac.status()["delivery_ready"]
    store = agent_bus.agent_bus_store
    for missing in (*store.MAIL_CAPABILITIES, "version"):
        caps = [cap for cap in store.MAIL_CAPABILITIES if cap != missing]
        def partial(method, sub, data, timeout):
            ready = dict(protocol_version=0 if missing == "version" else store.MAIL_PROTOCOL, capabilities=caps)
            proof = store.route_proof(bus.mac.client._mail_key, "peer", "mail-ready-response", {**data, **ready})
            return 200, dict(ready, proof=proof)
        with mock.patch.object(bus.mac.client, "request", partial):
            error = bus.mac.client.mail_error()
            assert error == (agent_bus._MAIL_ERRORS["protocol"] if missing == "version" else "po_capability_missing:" + missing)
    request = bus.mac.client.request
    def tamper(*args, **kwargs):
        code, reply = request(*args, **kwargs)
        reply["capabilities"].append("unverified")
        return code, reply
    with mock.patch.object(bus.mac.client, "request", tamper):
        assert not bus.mac.client.mail_ready()


@pytest.mark.parametrize("fault", ["hub", "registered", "rename", "published", "commit", "committed"])
def test_interrupted_rotation_retry(tmp_path, keys, monkeypatch, fault):
    import agent_bus_provision as prov
    port = free_port()
    home, client = _offline_client(tmp_path, keys, port)
    monkeypatch.setenv("HOME", str(home))
    po = _po_runtime(tmp_path, keys, port)
    root = client.root
    body = client.session_message(dict(id="signed", from_session_id="boss", to="host:master", kind="request",
                                       project=PROJECT, text="queued job"))
    client.enqueue("messages", body)
    client.close()
    write, connect = prov._write, sqlite3.connect
    args = ["join", "--rotate", "--host", "peer", "--hub", "master", "--po-url", client.po_url]
    def hub(a, *remote, stdin_text):
        if fault == "hub":
            raise OSError("before hub")
        result = _prov(po.home, *remote, stdin=stdin_text)
        assert result.returncode == 0
        if fault == "registered":
            raise OSError("lost confirmation")
        return 0, "", ""
    def publish(path, cfg):
        if path.name == "client.json" and fault == "rename":
            raise OSError("before rename")
        write(path, cfg)
        if path.name == "client.json" and fault == "published":
            raise OSError("after rename")
    class DB(sqlite3.Connection):
        def commit(self):
            if fault == "commit":
                raise sqlite3.OperationalError("before commit")
            super().commit()
            if fault == "committed":
                raise sqlite3.OperationalError("after commit")
    monkeypatch.setattr(prov, "_hub_run", hub)
    try:
        with mock.patch.object(prov, "_write", publish), mock.patch.object(prov.sqlite3, "connect",
                lambda *a, **kw: connect(*a, factory=DB, **kw)), pytest.raises((OSError, SystemExit)):
            prov.main(args)
        marker = root / "pending_rotation.json"
        client = agent_bus.Client(agent_bus.load_client_config(home), root)
        assert client.mail_error() == "migration_incomplete" and not client.mail_ready()
        assert stat.S_IMODE(marker.stat().st_mode) == 0o600
        assert not client.flush_once() and client.depth() == 1
        saved = client.outbox_rows()[0]["body"]
        assert saved["text"] == body["text"] and saved["id"] == body["id"]
        client._conn().execute("UPDATE outbox SET body=?", (json.dumps(dict(saved, text="tampered")),))
        published = fault in ("published", "commit", "committed")
        fault = None
        with pytest.raises(SystemExit):
            prov.main(args)
        assert marker.exists() and not client.mail_ready()
        client._conn().execute("UPDATE outbox SET body=?", (json.dumps(saved),))
        client.close()
        rt = agent_bus.start(home=home, threads=False, make_current=False)
        try:
            status = rt.status()
            assert status["delivery_ready"] == status["authenticated_mail"] == published
            if not published:
                assert status["mail_error"] == "migration_incomplete"
                assert prov.main(args) == 0
        finally:
            rt.close()
        client = agent_bus.Client(agent_bus.load_client_config(home), root)
        assert not marker.exists() and client.mail_ready()
        assert client.flush_once() == 1 and ok(client.result("signed"))["accepted"]
    finally:
        client.close()
        po.close()


def test_rotate_queued_request_and_checker_after_lost_response(tmp_path, keys):
    import agent_watcher
    port = free_port()
    home, client = _offline_client(tmp_path, keys, port)
    po = _po_runtime(tmp_path, keys, port)
    thread, sid = "letter:check", "checker"
    def watcher():
        return agent_watcher.Watcher(client, None, None, None)
    w = watcher()
    try:
        ok(client.write("messages", dict(id="job", to="host:master", kind="request", thread=thread, project=PROJECT, text="job")))
        done = po.client.session_message({"id": "done", "from": "master/worker", "to": "peer/gone", "kind": "done",
                                          "thread": thread, "text": "done"})
        ok(po.po.dispatch("POST", "messages", "master", done))
        claim = ok(client.write("spawn-claim", dict(thread=thread, letter_id="done", spawn_kind="checker")))["claim_id"]
        ok(client.write(f"spawn-claim/{claim}/opened", dict(session_address="peer/checker")))
        answer = json.dumps(dict(verdict="verified", evidence="checked"))
        with w.db.tx() as c:
            c.execute("INSERT INTO spawns(letter_id,thread,spawn_kind,session_id,claim_rid,claim_id,state) "
                      "VALUES ('done',?,'checker',?,'rid',?,'opened')", (thread, sid, claim))
            c.execute("INSERT INTO verifications(assignment_id,expected_token,thread,sender,chat_sid,state,answer) "
                      "VALUES (?,'original',?,'master/worker',?,'ready',?)", (claim, thread, sid, answer))
        w._drain_checker_notes()
        assert tuple(w.db.one("SELECT state,answer FROM verifications")) == ("ready", answer)
        note = "check-" + claim
        req = client.enqueue("messages", client.session_message(dict(id="queued", from_session_id="boss", to="host:master",
                                                                     kind="request", project=PROJECT, text="queued job")))
        request = client.request
        def lost(*args, **kwargs):
            assert ok(request(*args, **kwargs))["id"] == note
            return 0, {"detail": "lost response"}
        with mock.patch.object(client, "request", lost):
            assert client.flush_once() == 0
        w.db.close()
        key = secrets.token_urlsafe(32) + "\n" + secrets.token_hex(32)
        assert _prov(tmp_path / "po", "po-add-host", "peer", stdin=key).returncode == 0
        rotated = _prov(home, "client-config", "--host", "peer", "--po-url", client.po_url,
                        "--dashboard-url", client.po_url, stdin=key)
        assert rotated.returncode == 0, rotated.stderr
        assert client.flush_once() == 0
        client.close()
        client = agent_bus.Client(agent_bus.load_client_config(home), agent_bus.bus_dir(home))
        w = watcher()
        w._drain_checker_notes()
        assert client.mail_ready() and [r["uuid"] for r in client.outbox_rows()] == [note, req]
        assert client.flush_once() == 2
        assert ok(client.result(note))["duplicate"] and ok(client.result(req))["accepted"]
        w.db.close()
        w = watcher()
        w._drain_checker_notes()
        assert tuple(w.db.one("SELECT state,answer FROM verifications")) == ("sent", None)
        assert client.depth() == 0
    finally:
        w.db.close()
        client.close()
        po.close()


def test_rotation_fences_unverifiable_outbox(tmp_path, keys):
    home, client = _offline_client(tmp_path, keys, free_port())
    body = client.session_message(dict(id="signed", from_session_id="boss", to="host:master", kind="request",
                                       project=PROJECT, text="queued job"))
    client.enqueue("messages", body)
    client._conn().execute("UPDATE outbox SET body=?", (json.dumps(dict(body, text="tampered")),))
    key = secrets.token_urlsafe(32) + "\n" + secrets.token_hex(32)
    result = _prov(home, "client-config", "--host", "peer", "--po-url", client.po_url, "--dashboard-url", client.po_url, stdin=key)
    assert result.returncode and "outbox" in result.stderr
    with mock.patch.object(client, "request", return_value=(403, {"error": "session_proof_required"})) as send:
        assert client.flush_once() == 0 and client.result("signed") is None
        send.assert_not_called()
        assert "proof" in client.status()["last_flush_error"]
        assert not client.mail_ready()
        assert client.outbox_rows()[0]["body"] == dict(body, text="tampered")
        client._conn().execute("UPDATE outbox SET body=?", (json.dumps(body),))
        assert client.flush_once() == 0 and client.depth() == 1
        send.assert_called_once()
    client.close()


@pytest.mark.parametrize("ids", [["one"], ["one", "two"], ["ambiguous"]])
def test_m6_deferred_re_admission(tmp_path, monkeypatch, ids):
    import agent_watcher
    dashboard = tmp_path / "dashboard"
    dashboard.mkdir()
    (tmp_path / "templates").symlink_to(ROOT / "templates")
    old_store, old_bus, old_watcher = [_historical_bus_module(dashboard, "2619f3f", name)
                                       for name in ("agent_bus_store", "agent_bus", "agent_watcher")]
    root = agent_bus.bus_dir(tmp_path)
    root.mkdir(parents=True)
    (tmp_path / "projects/P").mkdir(parents=True)
    config = dict(host="peer", enabled=True, key="x" * 40, mail_key="a" * 64, po_url="http://127.0.0.1")
    (root / "client.json").write_text(json.dumps(config))
    chat = mock.Mock(_session_states={}, _old_to_new_session_id={})
    chat._load_registry.return_value = {}
    chat.handle_post_send.return_value = 200, {}
    thread = "letter:m6"
    for legacy, store, bus, watcher in [(True, old_store, old_bus, old_watcher),
                                        (False, agent_bus.agent_bus_store, agent_bus, agent_watcher)]:
        po = store.PostOffice(tmp_path / "po.db")
        po.cfg["max_spawns_per_hour"] = 0
        po._known_hosts = lambda: {"peer": "test", "master": "test"}
        po._mail_keys = {"peer": "a" * 64, "master": "a" * 64}
        client = bus.Client(bus.load_client_config(tmp_path), root)
        def request(method, sub, data, **kw):
            if method == "POST":
                data = dict(data)
                data.pop("_local_project", None)
                data["mail_proof"] = store.route_proof("a" * 64, "peer", sub, data)
            return po.dispatch(method, sub, "peer", data)
        client.request = request
        w = watcher.Watcher(client, chat, None, None)
        w._spawn_models_now = lambda **kw: ["model"]
        try:
            if legacy:
                for mid in ids:
                    msg = {"id": mid, "from": "master/root", "to": "peer/a", "project": "P",
                           "thread": thread, "text": mid, "kind": "request"}
                    po._post_message("master", dict(msg, session_proof=store.session_proof("a" * 64, msg)))
                w._on_catchup(po._catchup("peer", {})[1])
                for _ in range(2):
                    w._advance_spawns()
                    client.flush_once()
                assert w.db.one("SELECT state FROM spawns")[0] == "deferred"
                assert po._conn().execute("SELECT COUNT(*) FROM messages WHERE spawn_deferred").fetchone()[0] == 1
                if ids == ["ambiguous"]:
                    with w.db.tx() as c:
                        c.execute("UPDATE spawns SET token='attempted'")
            else:
                reviews = []
                monkeypatch.setattr(store, "confirm_operator", lambda text: not reviews.append(json.loads(text)))
                body = dict(thread=thread, by="dashboard-human", client_id="resume")
                w._repair_letters()
                w._on_catchup(po._catchup("peer", {})[1])
                code, proof = po.dispatch("POST", "approval", "peer", {"action": "continue", "body": body})
                if ids == ["ambiguous"]:
                    assert code == 409 and proof["error"] == "legacy_deferred_recovery_required"
                    code, error = svc_agents._post(mock.Mock(client=client), "threads/continue",
                                                   dict(thread=thread, by="dashboard-human", confirmed_action="continue"),
                                                   {"X-Santa-Human-Confirmation": "continue"})
                    assert code == 409 and error["action"] == "restore_recipient_watcher_ledger"
                    chat.handle_post_send.assert_not_called()
                    continue
                assert code == 200 and reviews[-1]["effective"]["deferred"] == ids
                assert po.dispatch("POST", "thread/continue", "peer", dict(body, **proof))[0] == 200
                w._on_catchup(po._catchup("peer", {})[1])
                for _ in range(3):
                    w._advance_spawns()
                    client.flush_once()
                chat.handle_post_send.assert_called_once()
                assert all(mid + " rev 1" in chat.handle_post_send.call_args.args[0]["prompt"] for mid in ids)
        finally:
            w.db.close()
            client.close()
            po.close()


def test_pre_journal_mismatched_outbox_blocks_readiness_and_recovers_safely(tmp_path, keys, monkeypatch):
    import io
    import stat
    import agent_bus_provision as prov
    port = free_port()
    home, client = _offline_client(tmp_path, keys, port)
    monkeypatch.setenv("HOME", str(home))
    po = _po_runtime(tmp_path, keys, port)
    root = client.root
    try:
        m1 = json.loads((root / "client.json").read_text())["mail_key"]
        k2, m2 = "bearer-key-two-00000000000000000", "2" * 64
        m3 = "3" * 64
        body1 = client.session_message({"id": "m7-row-1", "from": "peer/a", "to": "master/b", "kind": "request",
                                        "project": PROJECT, "thread": "letter:m7-1", "text": "first"})
        body2 = client.session_message({"id": "m7-row-2", "from": "peer/a", "to": "master/b", "kind": "progress",
                                        "project": PROJECT, "thread": "letter:m7-1", "text": "second"})
        client.enqueue("messages", body1)
        client.enqueue("messages", body2)
        client.close()
        # Simulate pre-journal interrupted M7 rotation: hub + client.json switched to (k2, m2) with NO pending_rotation.json.
        assert _prov(po.home, "po-add-host", "peer", stdin=f"{k2}\n{m2}\n").returncode == 0
        cfg = json.loads((root / "client.json").read_text())
        cfg.update(key=k2, mail_key=m2)
        (root / "client.json").write_text(json.dumps(cfg))
        assert not (root / "pending_rotation.json").exists()
        rt = agent_bus.start(home=home, threads=False, make_current=False)
        try:
            # Must block BEFORE the first drain attempt.
            status = rt.status()
            assert not status["delivery_ready"] and not status["authenticated_mail"]
            assert status["mail_error"].startswith("outbox_session_proof_unverified")
            assert "outbox-recover" in status["mail_error"]
            assert rt.client.flush_once() == 0 and rt.client.depth() == 2
        finally:
            rt.close()
        # Wrong previous key must fail closed without modifying outbox (no blind re-signing).
        with mock.patch.object(sys, "stdin", io.StringIO(f"{m3}\n")):
            assert prov.main(["outbox-recover", "--verify-previous"]) != 0
        c_check = agent_bus.Client(agent_bus.load_client_config(home), root)
        assert not c_check.mail_ready() and [r["uuid"] for r in c_check.outbox_rows()] == ["m7-row-1", "m7-row-2"]
        c_check.close()
        # Correct previous key re-signs preserving IDs and FIFO order; delivery_ready turns true and drains cleanly.
        with mock.patch.object(sys, "stdin", io.StringIO(f"{m1}\n")):
            assert prov.main(["outbox-recover", "--verify-previous"]) == 0
        rt2 = agent_bus.start(home=home, threads=False, make_current=False)
        try:
            assert rt2.status()["delivery_ready"] is True
            assert [r["uuid"] for r in rt2.client.outbox_rows()] == ["m7-row-1", "m7-row-2"]
            assert rt2.client.flush_once() == 2 and rt2.client.depth() == 0
            # Lost-response dedup: resending the same ID/body stays deduplicated on PO.
            dup = rt2.client.session_message({k: v for k, v in body1.items() if k != "session_proof"})
            assert rt2.client.request("POST", "messages", dup)[0] == 200
            assert po.po._conn().execute("SELECT COUNT(*) FROM messages WHERE id='m7-row-1'").fetchone()[0] == 1
        finally:
            rt2.close()
        # Unverifiable quarantine path: dry-run preserves, --confirm exports 0600 JSON and removes only unverifiable rows.
        c3 = agent_bus.Client(agent_bus.load_client_config(home), root)
        bad = c3.session_message({"id": "bad-row", "from": "peer/a", "to": "master/b", "kind": "request",
                                  "project": PROJECT, "thread": "letter:bad", "text": "original"})
        good = c3.session_message({"id": "good-row", "from": "peer/a", "to": "master/b", "kind": "request",
                                   "project": PROJECT, "thread": "letter:good", "text": "valid"})
        c3.enqueue("messages", bad)
        c3.enqueue("messages", good)
        with c3._tx() as conn:
            conn.execute("UPDATE outbox SET body=? WHERE uuid='bad-row'",
                         (json.dumps({**bad, "text": "tampered"}),))
        assert not c3.mail_ready()
        c3.close()
        buf = io.StringIO()
        with mock.patch.object(sys, "stdout", buf):
            assert prov.main(["outbox-recover", "--quarantine"]) == 0
        dry = json.loads(buf.getvalue())
        assert dry["dry_run"] is True and dry["unverified"] == 1 and dry["rows"][0]["uuid"] == "bad-row"
        buf = io.StringIO()
        with mock.patch.object(sys, "stdout", buf):
            assert prov.main(["outbox-recover", "--quarantine", "--confirm"]) == 0
        done = json.loads(buf.getvalue())
        assert done["quarantined"] == 1 and done["export"]
        export_path = Path(done["export"])
        assert export_path.is_file() and stat.S_IMODE(export_path.stat().st_mode) == 0o600
        assert json.loads(export_path.read_text())["rows"][0]["uuid"] == "bad-row"
        c4 = agent_bus.Client(agent_bus.load_client_config(home), root)
        try:
            assert c4.mail_ready() and [r["uuid"] for r in c4.outbox_rows()] == ["good-row"]
            assert c4.flush_once() == 1 and c4.depth() == 0
        finally:
            c4.close()
    finally:
        po.close()

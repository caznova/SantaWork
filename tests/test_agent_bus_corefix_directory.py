"""Directory rows for Agent-tool subagents, through the real dashboard handler.

Real code end to end: server.py (temp HOME, its own events.db + hook writer), the real hook routes
(/api/events, /api/agent/end), agent_bus.Directory -> outbox -> post office (this same server, /api/agents/po)
-> /api/agents/sessions. Nothing is mocked; the only fixture is the temp HOME and a bus configured in it.
"""
from __future__ import annotations

import hashlib
import json
import importlib.util
import os
import pwd
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
DASH = ROOT / "dashboard"
if str(DASH) not in sys.path:
    sys.path.insert(0, str(DASH))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import agent_bus  # noqa: E402
import svc_chat  # noqa: E402
from test_agent_bus_live import http_json, until, write_private  # noqa: E402

PROJECT = "SantaClaude"

class Dash:
    def __init__(self, tmp_path: Path) -> None:
        self.home = tmp_path / "home"
        (self.home / "projects" / PROJECT).mkdir(parents=True)
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            spec = importlib.util.spec_from_file_location(f"dashboard_server_dir_{uuid.uuid4().hex[:6]}",
                                                          DASH / "server.py")
            self.srv = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.srv)
        # svc_chat is cached across server reloads; this fixture must own its home-derived paths.
        self.chat_paths = mock.patch.multiple(
            self.srv.svc_chat,
            CLAUDE_SETTINGS=self.home / ".claude" / "settings.json",
            CLAUDE_PROJECTS=self.home / ".claude" / "projects",
            PROJECTS_DIR=self.home / "projects",
            STATE_DIR=self.home / ".santaclaude" / "chat",
        )
        self.chat_paths.start()
        assert str(self.srv.DB_PATH).startswith(str(self.home))
        self.httpd = self.srv._ThreadedServer(("127.0.0.1", 0), self.srv.SantaDashboardHandler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        key = "k" * 40
        bus = self.home / ".santaclaude" / "agent-bus"
        write_private(bus / "client.json", {"enabled": True, "host": "peer", "key": key, "mail_key": "a" * 64,
                                            "po_url": f"{self.url}/api/agents/po",
                                            "dashboard_url": self.url, "projects_root": "~/projects"})
        write_private(bus / "po.json", {"listen": []})
        write_private(bus / "po-keys.json", {"mail_keys": {"peer": "a" * 64}, "hosts": {"peer": hashlib.sha256(key.encode()).hexdigest()}})
        self.rt = agent_bus.start(home=self.home, events_db=self.srv.DB_PATH, env={}, watcher=False,
                                  directory_interval=0.2)
        assert self.rt is not None

    def close(self) -> None:
        self.rt.close()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.srv._writer.flush()
        self.chat_paths.stop()

    def hook(self, sid: str, agent: str | None, role: str, etype: str = "PreToolUse", tool: str = "Bash") -> None:
        """What mods/claude-mod's hook posts for one tool event (agent_id '<boss8>:<sub8>' for an Agent-tool subagent)."""
        code, res = http_json("POST", self.url + "/api/events", {
            "timestamp": time.time(), "event_type": etype, "source_app": PROJECT,
            "cwd": str(self.home / "projects" / PROJECT), "session_id": sid,
            "agent_id": agent or sid[:8], "role": role, "tool_name": tool, "tool_input": f"{etype}-{time.time_ns()}"})
        assert code == 200, res
        assert self.srv._writer.flush(10)

    def end(self, sid: str, agent: str, reason: str = "SubagentStop") -> None:
        code, res = http_json("POST", self.url + "/api/agent/end", {"session_id": sid, "agent_id": agent,
                                                                    "reason": reason})
        assert code == 200, res
        assert self.srv._writer.flush(10)

    def sessions(self, **q) -> tuple[int, dict]:
        qs = "&".join(f"{k}={v}" for k, v in q.items())
        return http_json("GET", f"{self.url}/api/agents/sessions" + ("?" + qs if qs else ""))

@pytest.fixture
def leaked_chat_home(tmp_path, monkeypatch):
    """Simulate svc_chat retaining the first server importer's registered chats."""
    home = tmp_path / "first-importer-home"
    state = home / ".santaclaude" / "chat"
    sid = str(uuid.uuid4())
    write_private(state / "chats.json",
                  {"sessions": {sid: {"session_id": sid, "title": "First importer chat",
                                      "cwd": str(home / "projects" / PROJECT),
                                      "created": time.time(), "updated": time.time()}}})
    monkeypatch.setattr(svc_chat, "STATE_DIR", state)


@pytest.fixture
def dash(tmp_path):
    d = Dash(tmp_path)
    try:
        yield d
    finally:
        d.close()
        agent_bus.set_current(None)

def rows_by_address(d: Dash, **q) -> dict:
    code, body = d.sessions(**q)
    assert code == 200, body
    return {s["address"]: s for s in body["sessions"]}

def test_chat_sessions_come_from_the_fixture_home_not_the_first_importer(leaked_chat_home, dash):
    code, body = http_json("GET", dash.url + "/api/svc/chat/sessions")
    assert code == 200, body
    assert body["sessions"] == []


def test_directory_requires_authoritative_registry_removal(tmp_path, monkeypatch):
    monkeypatch.setattr(svc_chat, 'STATE_DIR', tmp_path)
    client = agent_bus.Client(dict(host='peer', key='x' * 40, po_url='http://127.0.0.1'), tmp_path / 'bus')
    directory = agent_bus.Directory(client, None, None, svc_chat)
    path = tmp_path / 'chats.json'
    backup = tmp_path / 'backup'
    sid, mail = str(uuid.uuid4()), str(uuid.uuid4())
    addr = 'peer/' + mail
    try:
        assert directory.build_once() == 0 and not client.dir_state()
        svc_chat._save_registry({sid: dict(session_id=sid, mail_sid=mail, aliases=[mail], origin='mail')})
        assert directory.build_once() == 1
        other = str(uuid.uuid4())
        for corrupt in (None, '{broken', {sid: {'session_id': other}}, {'!': {}}, {sid: {'mail_sid': None}},
                        {sid: {'aliases': [mail]}}, {sid: {'aliases': [mail], 'mail_sid': other}},
                        {other: {'aliases': [mail]}},
                        {sid: {'mail_sid': mail}, other: {'mail_sid': mail}},
                        {sid: {'aliases': [mail]}, other: {'mail_sid': mail}}, {sid: {'aliases': ['!']}}):
            path.rename(backup)
            if corrupt is not None:
                path.write_text(corrupt if isinstance(corrupt, str) else json.dumps({'sessions': corrupt}))
            for _ in range(2):
                directory._last_resync = None
                assert directory.build_once() == 0
                assert directory._status['registry_error']
                assert addr in directory._chat_cache and not client.dir_state()[addr]['ended']
            backup.replace(path)
            assert directory.build_once() == 0
        svc_chat._save_registry({other: dict(session_id=other, mail_sid=mail, aliases=[sid], origin='mail')})
        directory.build_once()
        assert not client.dir_state()[addr]['ended']
        svc_chat._save_registry({})
        assert directory.build_once() == 1 and client.dir_state()[addr]['ended']
        assert directory.build_once() == 0
        svc_chat._save_registry({sid: {'session_id': sid}})
        assert directory.build_once() == 1 and not client.dir_state()['peer/' + sid]['ended']
        # Multi-rekey chain O -> N -> K: alias N cannot transfer to unrelated owner X without explicit retirement.
        o, n, k, x = (str(uuid.uuid4()) for _ in range(4))
        svc_chat._save_registry({o: dict(session_id=o)})
        directory.build_once()
        svc_chat._save_registry({n: dict(session_id=n, mail_sid=o, aliases=[o])})
        directory.build_once()
        svc_chat._save_registry({k: dict(session_id=k, mail_sid=o, aliases=[o, n])})
        directory.build_once()
        o_addr = 'peer/' + o
        assert not client.dir_state()[o_addr]['ended']
        for steal in (
            {x: dict(session_id=x, mail_sid=x, aliases=[n])},
            {k: dict(session_id=k, mail_sid=o, aliases=[o]), x: dict(session_id=x, mail_sid=x, aliases=[n])},
        ):
            path.rename(backup)
            path.write_text(json.dumps({'sessions': steal}))
            directory._last_resync = None
            assert directory.build_once() == 0
            assert directory._status['registry_error']
            assert o_addr in directory._chat_cache and not client.dir_state()[o_addr]['ended']
            backup.replace(path)
            directory._last_resync = None
            directory.build_once()
        svc_chat._save_registry({})
        assert directory.build_once() == 1 and client.dir_state()[o_addr]['ended']
    finally:
        directory.close()
        client.close()


def test_subagents_appear_in_directory_with_parent_role_and_end_state(dash):
    boss = str(uuid.uuid4())
    sub_a, sub_b, worker = f"{boss[:8]}:a1b2c3d4", f"{boss[:8]}:e5f6a7b8", f"{boss[:8]}:w-task1"
    dash.hook(boss, None, "boss")
    dash.hook(boss, sub_a, "Explore", tool="Grep")
    dash.hook(boss, sub_b, "general-purpose", tool="Read")
    dash.hook(boss, worker, "swarm", tool="Edit")
    dash.end(boss, sub_b)  # SubagentStop reaches the dashboard through the real hook route
    addr_a, addr_b = f"peer/subagent:{boss}:a1b2c3d4", f"peer/subagent:{boss}:e5f6a7b8"

    def ready():
        rows = rows_by_address(dash)
        return rows if addr_a in rows and addr_b in rows and rows[addr_b]["status"] == "done" else None

    rows = until(ready, what="subagent rows in the directory")
    a, b = rows[addr_a], rows[addr_b]
    assert (a["role"], a["origin"], a["parent"]) == ("subagent", "hook", f"peer/{boss}")
    assert a["name"] == "Explore a1b2c3d4" and a["status"] == "running" and a["ended_at"] is None
    assert a["project"] == PROJECT and a["last_activity"] == "PreToolUse Grep"
    assert b["name"] == "general-purpose e5f6a7b8" and b["status"] == "done" and b["ended_at"]
    assert rows[f"peer/{boss}"]["role"] == "boss"
    assert not [r for r in rows.values() if "w-task1" in r["address"]]  # swarm workers are the pipeline's rows
    # the role filter the directory UI sends is accepted by the post office and selects only subagents
    only = rows_by_address(dash, role="subagent")
    assert set(only) == {addr_a, addr_b}
    code, detail = http_json("GET", f"{dash.url}/api/agents/session?address={addr_a}")
    assert code == 200 and detail["role"] == "subagent" and detail["parent"] == f"peer/{boss}"
    code, parent = http_json("GET", f"{dash.url}/api/agents/session?address=peer/{boss}")
    assert code == 200 and {c["address"] for c in parent["children"]} == {addr_a, addr_b}

def test_subagent_resumes_and_ends_with_its_boss(dash):
    boss = str(uuid.uuid4())
    sub = f"{boss[:8]}:c0ffee11"
    addr = f"peer/subagent:{boss}:c0ffee11"
    dash.hook(boss, None, "boss")
    dash.hook(boss, sub, "Explore")
    dash.end(boss, sub)
    until(lambda: rows_by_address(dash).get(addr, {}).get("status") == "done", what="subagent done")
    dash.hook(boss, sub, "Explore", tool="Glob")  # a new tool event clears the end mark (resumed)
    row = until(lambda: (lambda r: r if r.get("status") == "running" else None)(rows_by_address(dash).get(addr, {})),
                what="subagent running again")
    assert row["ended_at"] is None
    dash.end(boss, boss[:8], "SessionEnd")  # the boss is over: so is every subagent under it
    until(lambda: all(r["status"] == "done" for r in rows_by_address(dash).values()
                      if r["address"] in (addr, f"peer/{boss}")) and rows_by_address(dash).get(addr),
          what="boss and subagent done")

def test_unbound_subagent_id_is_not_a_row(dash):
    """A subagent whose parent session has no valid boss row (or an unusable id) never breaks the build."""
    dash.hook("not a valid session id", "zzzzzzzz:aaaaaaaa", "Explore")
    boss = str(uuid.uuid4())
    dash.hook(boss, None, "boss")
    until(lambda: f"peer/{boss}" in rows_by_address(dash), what="boss row")
    assert [r for r in rows_by_address(dash, role="subagent").values()] == []
    assert dash.rt.directory.status()["last_error"] is None

@pytest.mark.skipif(shutil.which("node") is None or not Path("/tmp/santa-pw/node_modules/playwright").is_dir(),
                    reason="needs node and /tmp/santa-pw playwright")
def test_directory_and_thread_render_at_phone_width_from_real_server(dash, tmp_path):
    boss = str(uuid.uuid4())
    dash.hook(boss, None, "boss")
    for n in range(3):
        dash.hook(boss, f"{boss[:8]}:{n}abcdef0", "general-purpose-with-a-very-long-agent-type-name" * 2)
    code, sent = http_json("POST", dash.url + "/api/agents/messages", {
        "from_session_id": boss, "session_token": dash.rt.client.session_token(boss), "to": "host:peer", "kind": "request", "project": PROJECT, "subject": "phone width",
        "text": "a letter with an unbroken " + "token" * 80})
    assert code == 200 and sent["thread"], sent
    until(lambda: len(rows_by_address(dash, role="subagent")) == 3, what="3 subagent rows")
    out = Path(os.environ["AGENT_BUS_RENDER_DIR"]) if os.environ.get("AGENT_BUS_RENDER_DIR") else tmp_path / "render"
    out.mkdir(parents=True, exist_ok=True)
    # svc_chat paths bind at the first server.py import (e.g. test_config_bootstrap.py) and survive
    # server reloads; Dash redirects them above. Independently, find Chromium under the real HOME.
    env = {**os.environ, "HOME": pwd.getpwuid(os.getuid()).pw_dir}
    result = subprocess.run([shutil.which("node"), str(ROOT / "tests" / "agent_bus_server_render.cjs"), dash.url,
                             sent["thread"], str(out)], capture_output=True, text=True, timeout=120, env=env)
    assert result.returncode == 0, (result.stdout, result.stderr)
    print(result.stdout)
    assert "directory scrollWidth=" in result.stdout and "thread scrollWidth=" in result.stdout
    assert "subagent rows=3" in result.stdout

def test_subagent_type_with_control_characters_still_gets_a_clean_row(dash):
    """agent_type is hook-supplied text; a newline in it must not make the post office reject the whole row."""
    boss = str(uuid.uuid4())
    dash.hook(boss, None, "boss")
    dash.hook(boss, f"{boss[:8]}:badc0de1", "Explore\nagent\x07  type")
    addr = f"peer/subagent:{boss}:badc0de1"
    row = until(lambda: rows_by_address(dash).get(addr), what="subagent row with a hostile type")
    assert row["name"] == "Explore agent type badc0de1"
    assert dash.rt.client.status()["last_refused"] is None

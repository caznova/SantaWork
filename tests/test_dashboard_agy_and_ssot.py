from __future__ import annotations

import http.client
import http.server
import json
import sqlite3
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
import agent_watcher
import server
import svc_chat

from scripts.boss_policy import render_boss_policy


@pytest.mark.parametrize("enabled", [True, False])
def test_chat_child_policy(monkeypatch, tmp_path, enabled):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SANTA_SWARM", "1")  # Parent may be a worker; web chat never is.
    monkeypatch.setenv("SANTA_BOSS_INJECTED", "1")
    monkeypatch.setattr(svc_chat, "BOSS_MODE", enabled)
    monkeypatch.setattr(svc_chat, "CLAUDE_SETTINGS", tmp_path / "settings.json")
    cwd = str(tmp_path / "projects" / "demo")
    cmd = svc_chat._turn_cmd("claude", cli="claude", perm_mode="default", add_dirs=[], mcp=True,
                             effort="", model="", no_project=True, cwd=cwd,
                             session_id="example", is_new=True)
    with patch.object(svc_chat.subprocess, "Popen") as spawn:
        svc_chat._popen_turn(cmd, cwd)
    env = spawn.call_args.kwargs["env"]
    if enabled:
        assert env["SANTA_BOSS_INJECTED"] == "1"
        assert cmd[cmd.index("--append-system-prompt") + 1] == render_boss_policy(
            harness="claude", cwd=cwd, no_project=True, santa_cli=str(svc_chat.SANTA_CLI), env=env)
    else:
        assert "--append-system-prompt" not in cmd
        assert "SANTA_BOSS_INJECTED" not in env


@pytest.mark.parametrize("cli", ["claude", "pi", "maki"])
def test_physical_binding_matches_guard_and_chat(monkeypatch, tmp_path, cli):
    from scripts.boss_policy import session_kind
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("SANTA_SWARM", raising=False)
    monkeypatch.setattr(svc_chat, "BOSS_MODE", True)
    demo = tmp_path / "projects/Demo"
    (demo / "child").mkdir(parents=True)
    (tmp_path / "alias").symlink_to(demo / "child")
    for cwd, override, project in [(tmp_path / "alias/..", "", True), (tmp_path, "\ufeff\u0085", False),
                                   (tmp_path, "\u0085~/external/plans\ufeff", True)]:
        monkeypatch.setenv("SANTACLAUDE_PLANS_DIR", override)
        context = svc_chat._boss_context(False, str(cwd), cli, "boss")
        assert context["mode"] == session_kind(cwd) == ("project" if project else "free")
        assert context["cwd"] == str(cwd.resolve())
        assert context["workDir"] != str(tmp_path / "external")
        cmd = svc_chat._turn_cmd(cli, cli=cli, perm_mode="default", add_dirs=[], mcp=False, effort="", model="",
                                 no_project=False, cwd=str(cwd), session_id="s", is_new=True, context=context)
        assert ("Swarm flow" in cmd[cmd.index("--append-system-prompt") + 1]) == project
        if cli == "maki":
            assert ("--disallowed-tools" in cmd) == project

def _transcript(path, *records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record) + "\n" for record in records))


@pytest.mark.parametrize("claude", [False, True])
def test_mission_control_transcript(monkeypatch, tmp_path, claude):
    sid = "example-session"
    monkeypatch.setenv("HOME", str(tmp_path))
    projects = tmp_path / ".claude/projects"
    monkeypatch.setattr(server, "CLAUDE_PROJECTS", projects)
    for cache in ("_transcript_path", "_title_cache", "_model_cache"):
        monkeypatch.setattr(server, cache, {})
    assert server._find_transcript(sid) is None
    path = tmp_path / ".gemini/antigravity/brain" / sid / ".system_generated/logs/transcript.jsonl"
    _transcript(path, {"type": "USER_INPUT", "content": "<USER_REQUEST>\nAGY title\n</USER_REQUEST>"},
                {"type": "PLANNER_RESPONSE", "model": "gemini", "content": "Earlier"},
                {"type": "PLANNER_RESPONSE", "model": "gemini-latest", "content": "AGY recap"},
                {"type": "PLANNER_RESPONSE", "content": "  "})
    if claude:
        # Even after Mission Control has displayed AGY, a Claude transcript wins.
        assert server.transcript_title(sid) == "AGY title"
        path = projects / "project" / f"{sid}.jsonl"
        _transcript(path, {"type": "user", "message": {"content": "Claude title"}},
                    {"type": "assistant", "message": {"model": "opus", "content": [
                        {"type": "text", "text": "Claude recap"}]}})
    assert server._find_transcript(sid) == path
    assert server.transcript_title(sid) == ("Claude title" if claude else "AGY title")
    assert server.agent_model(sid, sid[:8]) == ("opus" if claude else "gemini-latest")
    assert server.agent_model(sid, "audit-core-ts-supervisor") is None
    assert agent_watcher.Watcher._transcript_recap(str(path)) == ("Claude recap" if claude else "AGY recap")


@pytest.mark.parametrize("rpc_mode", [False, True], ids=["pi-cli", "pi-rpc"])
def test_pi_transcript(monkeypatch, tmp_path, rpc_mode):
    sid = "pi-rpc-chat" if rpc_mode else "pi-session"
    agent = tmp_path / "agent"
    monkeypatch.setattr(server, "CLAUDE_PROJECTS", tmp_path / "projects")
    monkeypatch.setattr(server, "AGY_BRAIN_DIR", tmp_path / "brain")
    monkeypatch.setattr(server, "_transcript_path", {})
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent))
    path = agent / "sessions" / "project" / ("date_unrelated.jsonl" if rpc_mode else f"date_{sid}.jsonl")
    content = [{"type": "text", "text": "First prompt"}] if rpc_mode else "First prompt"
    records = [{"type": "session", "id": sid if rpc_mode else "different-header"},
               {"type": "model_change", "modelId": "initial-model"},
               {"type": "message", "message": {"role": "assistant", "content": "Ignore assistant"}},
               {"type": "message", "message": {"role": "user", "content": "<system>"}},
               {"type": "message", "message": {"role": "user", "content": content}}]
    _transcript(path, *records)
    assert server._find_transcript(sid) == path
    assert server._transcript_path[sid] == path
    assert server.transcript_title(sid) == "First prompt"
    assert server.agent_model(sid, "boss") == "initial-model"
    _transcript(path, *records, {"type": "session_info", "name": "Custom name"},
                {"type": "session_info", "name": ""},
                {"type": "message", "message": {"role": "assistant", "model": "reply-model"}})
    assert server.transcript_title(sid) == "Custom name"
    assert server.agent_model(sid, sid[:8]) == "reply-model"
    assert server.agent_model(sid, "") == "reply-model"
    assert server.agent_model(sid, sid) is None


def test_pi_header_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "CLAUDE_PROJECTS", tmp_path / "projects")
    monkeypatch.setattr(server, "AGY_BRAIN_DIR", tmp_path / "brain")
    monkeypatch.setattr(server, "PI_SESSIONS_DIR", tmp_path / "pi", raising=False)
    monkeypatch.setattr(server, "_transcript_path", {})
    path = tmp_path / "pi/project/chat.jsonl"
    _transcript(path, {"type": "session", "id": "original-header"}, {"type": "session", "id": "second-line"})
    assert server._find_transcript("second-line") is None
    with patch.object(Path, "open", side_effect=AssertionError("re-read unchanged header")):
        assert server._find_transcript("original-header") == path
    _transcript(path, {"type": "session", "id": "changed-header"})
    assert server._find_transcript("changed-header") == path


@pytest.fixture
def local_dashboard(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / ".santaclaude"
    monkeypatch.setattr(server, "DB_PATH", root / "events.db")
    monkeypatch.setattr(server, "CONFIG_PATH", tmp_path / "config/santaclaude.json")
    for name, directory in {"CLAUDE_PROJECTS": ".claude/projects", "AGY_BRAIN_DIR": ".gemini/antigravity/brain",
                            "PI_SESSIONS_DIR": ".pi/agent/sessions", "CODEX_SESSIONS_DIR": ".codex/sessions",
                            "MAKI_SESSIONS_DIR": ".santaclaude/chat/maki-state/maki/sessions"}.items():
        monkeypatch.setattr(server, name, tmp_path / directory)
    for cache in ("_transcript_path", "_title_cache", "_model_cache", "_pi_headers"):
        monkeypatch.setattr(server, cache, {})
    server.init_events_db()
    server.init_sessions_table()
    server.init_ended_table()
    return root


def test_harness_migration_and_origin_precedence(local_dashboard):
    # Repeated initialization must be harmless, including on databases created before harness columns existed.
    with sqlite3.connect(server.DB_PATH) as conn:
        conn.execute("ALTER TABLE sessions RENAME TO sessions_with_harness")
        conn.execute("CREATE TABLE sessions AS SELECT session_id, day, n, title, created FROM sessions_with_harness")
        conn.execute("ALTER TABLE events RENAME TO events_with_harness")
        conn.execute("""CREATE TABLE events AS SELECT id, ts, event_type, source_app, session_id, agent_id, role,
                     model, tool_name, tool_input, tool_output, duration_ms, status, is_loop, cwd FROM events_with_harness""")
        conn.execute("INSERT INTO sessions VALUES ('session-old', '2026-01-01', 1, NULL, 0)")
    for _ in range(2):
        server.init_events_db()
        server.init_sessions_table()
    sid = "session-old"
    event = {"session_id": sid, "agent_id": sid[:8], "event_type": "PreToolUse", "harness": "codex"}
    server.record_event(event)
    server.record_event({**event, "agent_id": "worker-1", "role": "swarm", "harness": "pi"})
    with server._db_read() as conn:
        assert conn.execute("SELECT harness FROM events ORDER BY rowid").fetchall() == [("codex",), ("pi",)]
    assert server.session_harness(sid) == "codex"
    server.register_session(sid, title="Old session", harness="agy")
    server.register_session(sid, harness="claude")
    server.register_session(sid, day="2026-01-02", renew=True)
    assert server.session_harness(sid) == "agy"


def test_transcript_harness_detection(local_dashboard):
    sid = "sess_example"
    _transcript(server.CLAUDE_PROJECTS / f"project/{sid}.jsonl", {"type": "user"})
    _transcript(server.AGY_BRAIN_DIR / sid / ".system_generated/logs/transcript.jsonl", {"type": "USER_INPUT"})
    assert server.session_harness(sid) == "agy"
    assert server.session_harness("sess_no_transcript") == "zcode"
    _transcript(server.PI_SESSIONS_DIR / "project/date_pi-session.jsonl", {"type": "session", "id": "pi-session"})
    _transcript(server.CODEX_SESSIONS_DIR / "2026/01/01/rollout-codex-session.jsonl", {"type": "session_meta"})
    _transcript(server.CLAUDE_PROJECTS / "project/claude-session.jsonl", {"type": "user"})
    assert [server.session_harness(s) for s in ("pi-session", "codex-session", "claude-session", "unknown")] == [
        "pi", "codex", "claude", None]


def test_live_worker_folding_and_model_attribution(local_dashboard, monkeypatch):
    sid, tid = "boss-session-id", "audit-core-ts-supervisor"
    canonical = server.worker_agent_id(sid, tid)
    log = local_dashboard / "runs/p1" / f"{tid}.log"
    _transcript(log, {"type": "session"})
    _transcript(server.AGY_BRAIN_DIR / sid / ".system_generated/logs/transcript.jsonl",
                {"type": "PLANNER_RESPONSE", "model": "gemini-4-carbon-high"})
    rich = {"effort": "high", "backend": "gateway", "task_mode": "sandbox", "requested_mode": "sandbox",
            "mode_reason": "policy", "pool_remap": {"from": "default"}, "pinned_card": "card-1", "pinned_job": "job-1",
            "jev_line": "queued", "jev_meta": {"pool": "test"}, "attempts": [{"status": "running"}], "cancellation": None,
            "started_at": 1, "depends_on": ["prep"], "scope": ["dashboard"], "headSha": "abc123", "hasUncommittedChanges": True,
            "log_file": str(log), "summary_file": str(log.with_suffix(".summary.json"))}
    state = local_dashboard / "pipelines/p1.json"
    _transcript(state, {"pipelineId": "p1", "session_id": sid, "mode": "sandbox", "status": "running", "tasks": [
        {"id": tid, "status": "running", "model": "a/gpt-6.2-astra[1m]", **rich},
        {"id": "done-task", "status": "completed"}]})
    now = time.time()
    monkeypatch.setattr(server, "workflow_finished_agents", lambda sessions: set())
    monkeypatch.setattr(server, "_is_released", lambda session: False)
    for i, (aid, role) in enumerate(((sid[:8], "boss"), (tid, "swarm"), (canonical, "swarm"), ("done-task", "swarm"))):
        server.record_event({"timestamp": now + i, "session_id": sid, "agent_id": aid, "role": role,
                             "event_type": "PreToolUse", "tool_name": "bash"})
    assert server.running_workers() == {(sid, tid), (sid, canonical)}
    graph = server.get_agent_graph()
    assert {n["agent_id"] for n in graph["nodes"]} == {sid[:8], tid, canonical}
    assert all(n["model"] is None for n in graph["nodes"] if n["role"] == "swarm")
    boss = server.get_hierarchy()["projects"][0]["bosses"][0]
    assert (boss["model"], boss["harness"]) == ("gemini-4-carbon-high", "agy")
    children = boss["children"]
    assert [c["id"] for c in children] == [tid]
    worker = children[0]
    assert (worker["kind"], worker["model"], worker["cli"], worker["launch_harness"], worker["pipeline_mode"]) == (
        "swarm", "a/gpt-6.2-astra[1m]", "pi", "agy", "sandbox")
    assert {k: worker[k] for k in rich} == rich
    assert worker["event_count"] == 2
    assert [e["ts"] for e in worker["events"]] == [now + 2, now + 1]
    with server._db() as conn:
        conn.execute("DELETE FROM events WHERE agent_id = ?", (sid[:8],))
    assert next(n for n in server.get_agent_graph()["nodes"] if n["type"] == "boss")["harness"] == "agy"

MAKI_SID = "0f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"
MAKI_MODEL = "cx/gpt-6.1-terra[1m]"


def _maki_transcript(name):
    path = server.MAKI_SESSIONS_DIR / name
    _transcript(path, {"t": "header", "v": 3, "id": MAKI_SID, "model": f"9router/{MAKI_MODEL}", "cwd": "/tmp",
                       "created_at": 1797242068},
                {"t": "msg", "d": {"role": "user", "content": [{"type": "text", "text": "Fix the badge"}],
                                   "created_at": 1797242074274}},
                {"t": "msg", "d": {"role": "assistant", "content": [{"type": "thinking", "thinking": "Plan"},
                                   {"type": "text", "text": "Maki recap"}], "created_at": 1797242075000}},
                {"t": "meta", "title": "Maki title", "updated_at": 1797242076})
    return path


def test_maki_transcript_model():
    from v2.serve_v2 import transcript_model
    assert transcript_model({"t": "header", "model": "9router/cx/x"}) == "cx/x"
    assert transcript_model({"t": "header", "model": "anthropic/claude-x"}) == "anthropic/claude-x"
    assert transcript_model({"t": "header", "model": ""}) is None


@pytest.mark.parametrize("b58", [False, True])
def test_maki_boss_transcript(local_dashboard, monkeypatch, b58):
    sid = MAKI_SID
    path = _maki_transcript(f"{svc_chat._uuid_to_base58(sid) if b58 else sid}.jsonl")
    assert server._find_transcript(sid) == path
    assert server.session_harness(sid) == "maki"
    assert server.agent_model(sid, sid[:8]) == server.agent_model(sid, "boss") == MAKI_MODEL
    assert server.transcript_title(sid) == "Maki title"
    assert agent_watcher.Watcher._transcript_recap(str(path)) == "Maki recap"
    monkeypatch.setattr(server, "workflow_finished_agents", lambda sessions: set())
    monkeypatch.setattr(server, "_is_released", lambda session: False)
    # Subagent seen without any boss event in window: the synthetic boss node still carries the model.
    server.record_event({"timestamp": time.time(), "session_id": sid, "agent_id": f"{sid[:8]}:abcd1234",
                         "role": "Explore", "event_type": "PreToolUse", "tool_name": "bash"})
    synthetic = next(n for n in server.get_agent_graph()["nodes"] if n["type"] == "boss")
    assert (synthetic["model"], synthetic["harness"]) == (MAKI_MODEL, "maki")
    server.record_event({"timestamp": time.time(), "session_id": sid, "agent_id": sid[:8], "role": "boss",
                         "event_type": "PreToolUse", "tool_name": "bash"})
    boss = server.get_hierarchy()["projects"][0]["bosses"][0]
    assert (boss["model"], boss["harness"]) == (MAKI_MODEL, "maki")


def test_maki_title_without_meta(local_dashboard):
    path = server.MAKI_SESSIONS_DIR / f"{MAKI_SID}.jsonl"
    _transcript(path, {"t": "header", "v": 3, "id": MAKI_SID, "model": "9router/x"},
                {"t": "msg", "d": {"role": "user", "content": [{"type": "text", "text": "<ctx>"}]}},
                {"t": "msg", "d": {"role": "user", "content": [{"type": "text", "text": "First prompt"}]}})
    assert server.transcript_title(MAKI_SID) == "First prompt"


def test_maki_boss_model_event_fallback(local_dashboard):
    sid, now = "maki-no-transcript", time.time()
    for i, (aid, role, model) in enumerate(((sid[:8], "boss", f"9router/{MAKI_MODEL}"), (sid[:8], "boss", "Unknown"),
                                            ("p1:w-task", "swarm", "swarm-model"))):
        server.record_event({"timestamp": now + i, "session_id": sid, "agent_id": aid, "role": role,
                             "event_type": "PreToolUse", "model": model})
    assert server.agent_model(sid, sid[:8]) == server.agent_model(sid, "boss") == MAKI_MODEL
    assert server.agent_model(sid, "p1:w-task") is None
    server.record_event({"timestamp": now, "session_id": "maki-unknown", "agent_id": "maki-unk", "event_type": "Stop"})
    assert server.agent_model("maki-unknown", "maki-unk") is None
    assert server.session_harness("maki-no-transcript-at-all") is None


@pytest.mark.parametrize("default_cli", ["pi", "claude"])
def test_pipeline_cli_inference(local_dashboard, default_cli):
    _transcript(server.CONFIG_PATH, {"engine_policy": {"default_cli": default_cli}})
    claude = local_dashboard / "runs/p1/claude.log"
    pi = claude.with_name("pi.log")
    _transcript(claude, {"type": "system"})
    pi.write_text("🤖 pi worker\n")
    state = local_dashboard / "pipelines/p1.json"
    _transcript(state, {"launch_harness": "codex", "tasks": [
        {"id": "explicit", "cli": "pi", "model": "agy/gemini"}, {"id": "script", "type": "script_only"},
        {"id": "agy", "model": "agy/gemini"}, {"id": "muse", "model": "muse/mimo"},
        {"id": "claude", "log_file": str(claude)}, {"id": "pi", "log_file": str(pi)}, {"id": "default"}]})
    cards = server._load_pipeline_cards(state, time.time())
    assert [t["cli"] for t in cards] == ["pi", "script", "agy", "muse", "claude", "pi", default_cli]
    assert {t["launch_harness"] for t in cards} == {"codex"}


def test_tool_kinds():
    for kind, names in {"bash": ("Bash", "bash", "run_command", "shell", "exec_command", "local_shell"),
                        "delegate": ("Agent", "Task", "invoke_subagent", "subagent", "spawn_agent"), "tools": ("Read",)}.items():
        assert all(server._tool_kind(name) == kind for name in names)


def _task_state(root, **task):
    tid, sid = "worker-1", "boss-session"
    _transcript(root / "pipelines/p1.json", {"session_id": sid, "launch_harness": "agy", "mode": "parallel",
                                          "tasks": [{"id": tid, **task}]})
    return sid, tid, root / "runs/p1" / f"{tid}.log"


def _task_log(**params):
    return server.task_log_response({k: [str(v)] for k, v in {"pipeline_id": "p1", "task_id": "worker-1", **params}.items()})


def test_task_log_pi_pairing_hooks_summary_and_limits(local_dashboard):
    sid, tid, log = _task_state(local_dashboard, model="a/astra", effort="high", prompt="private prompt")
    _transcript(log.with_suffix(".summary.json"), {"status": "completed"})
    args = {"path": "README.md"}
    output = "x" * 9000
    records = [
        {"type": "session"},
        {"type": "message_update", "assistantMessageEvent": {"type": "thinking_end", "content": "idea"}},
        {"type": "message_end", "message": {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "idea"}, {"type": "text", "text": "answer"},
            {"type": "toolCall", "name": "read", "id": "call-1", "arguments": args}]}},
        {"type": "tool_execution_start", "toolCallId": "call-1", "toolName": "read", "args": args},
        {"type": "tool_execution_end", "toolCallId": "call-1", "toolName": "read", "isError": True,
         "result": {"content": [{"type": "text", "text": output}, {"type": "text", "text": "full result"}]}},
    ]
    log.write_text("=== runner banner\njev → configured\n" + "".join(json.dumps(r) + "\n" for r in records)
                   + "[ERR] Authorization: Bearer test-credential\nstdout line\n")
    event = {"session_id": sid, "agent_id": tid, "tool_name": "read", "role": "swarm"}
    server.record_event({**event, "event_type": "PreToolUse", "tool_input": json.dumps(args), "timestamp": 123})
    # Pi's non-bash PostToolUse hooks have no tool_input.
    server.record_event({**event, "event_type": "PostToolUse", "tool_output": "hook preview", "duration_ms": 500, "timestamp": 123.5})
    status, data = _task_log(raw_bytes=1024)
    assert status == 200 and data["available"]
    assert data["meta"]["cli"] == "pi" and data["meta"]["launch_harness"] == "agy"
    assert data["meta"]["summary"] == {"status": "completed"} and "prompt" not in data["meta"]
    assert data["counts"] == {"system": 3, "thinking": 1, "text": 1, "tool": 1, "stderr": 1, "stdout": 1}
    tool = next(e for e in data["entries"] if e["kind"] == "tool")
    assert json.loads(tool["tool_input"]) == args and tool["tool_output"] == output + "\nfull result"
    assert (tool["is_error"], tool["duration_ms"], tool["ts"]) == (True, 500, 123)
    assert data["raw_truncated"] and len(data["raw_tail"].encode()) <= 1024
    assert "test-credential" not in json.dumps(data)
    assert _task_log(limit=2)[1]["entries"] == data["entries"][-2:]


def test_task_log_claude_agy_muse_and_script(local_dashboard):
    _, _, log = _task_state(local_dashboard)
    _transcript(log,
        {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "Claude thought"},
            {"type": "text", "text": "Claude answer"}, {"type": "tool_use", "id": "c", "name": "Bash", "input": {"command": "pwd"}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "c", "content": "cwd", "is_error": False}]}},
        {"event": "step_update", "step_update": {"step_index": 1, "step_type": "tool", "tool_name": "run_command",
            "state": "ERROR", "tool_info": {"parameters": {"CommandLine": "pwd"}, "error": {"message": "failed"}}}},
        {"event": "result", "result": {"status": "SUCCESS", "response": "AGY answer"}},
        {"payload_type": "tool.result", "payload": {"text": "Muse output", "correlation_facts": {"tool_name": "shell", "outcome": "success"}}},
        {"payload_type": "run.terminal.failed", "payload": {"terminal": "failed", "reason": "Muse reason"}})
    entries = _task_log()[1]["entries"]
    assert [e["kind"] for e in entries] == ["thinking", "text", "tool", "tool", "text", "tool", "text"]
    assert entries[2]["tool_output"] == "cwd" and not entries[2]["is_error"]
    assert entries[3]["is_error"] and json.loads(entries[3]["tool_output"]) == {"message": "failed"}
    assert entries[4]["text"] == "AGY answer" and not entries[4]["is_error"]
    assert entries[5]["tool_output"] == "Muse output"
    assert entries[6]["text"] == "Muse reason" and entries[6]["is_error"]
    _task_state(local_dashboard, type="script_only")
    log.write_text('=== start\n{"type":"session"}\n[ERR] oops\n=== end\n')
    data = _task_log()[1]
    assert data["meta"]["cli"] == "script"
    assert [e["kind"] for e in data["entries"]] == ["system", "stdout", "stderr", "system"]
    assert not data["raw_truncated"]


def test_task_log_http_route(local_dashboard):
    _, _, log = _task_state(local_dashboard, type="script_only")
    log.parent.mkdir(parents=True)
    log.write_text("line from script\n")
    with http.server.HTTPServer(("127.0.0.1", 0), server.SantaDashboardHandler) as httpd:
        thread = threading.Thread(target=httpd.handle_request, daemon=True)
        thread.start()
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=5)
        try:
            conn.request("GET", "/api/swarm/task_log?pipeline_id=p1&task_id=worker-1")
            response = conn.getresponse()
            assert response.status == 200
            assert json.loads(response.read())["entries"] == [{"kind": "stdout", "text": "line from script", "ts": None}]
        finally:
            conn.close()
            thread.join(timeout=5)


def test_task_log_hook_fallback_and_path_validation(local_dashboard, tmp_path):
    sid, tid, log = _task_state(local_dashboard)
    assert _task_log()[1]["available"] is False
    canonical = server.worker_agent_id(sid, tid)
    large = "x" * 9000
    for i, aid in enumerate((canonical, tid, "other-task")):
        event = {"session_id": sid, "agent_id": aid, "tool_name": f"tool-{i}", "tool_input": large}
        server.record_event({**event, "event_type": "PreToolUse", "timestamp": i + 1})
        server.record_event({**event, "event_type": "PostToolUse", "timestamp": i + 1.5,
                             "tool_output": large, "duration_ms": 250, "status": "error"})
    data = _task_log()[1]
    assert data["available"] and not data["raw_tail"]
    assert [(e["tool"], len(e["tool_input"]), len(e["tool_output"]), e["duration_ms"], e["is_error"]) for e in data["entries"]] == [
        ("tool-0", 8000, 8000, 250, True), ("tool-1", 8000, 8000, 250, True)]
    assert server.task_log_response({})[0] == 400
    for params in ({"pipeline_id": ".."}, {"task_id": "../private"}, {"task_id": ""}, {"limit": 0}, {"limit": 2001},
                   {"limit": "nan"}, {"raw_bytes": 1023}, {"raw_bytes": 262145}, {"extra": 1}):
        assert _task_log(**params)[0] == 400
    log.parent.mkdir(parents=True)
    outside = tmp_path / "private.log"
    outside.write_text("secret")
    for path in (log, log.with_suffix(".summary.json"), local_dashboard / "pipelines/p1.json"):
        if path.exists():
            path.unlink()
        path.symlink_to(outside)
        assert _task_log()[0] == 403
        path.unlink()


@pytest.mark.parametrize("key", ["projects_root", "projects_roots", "projects"])
def test_external_mail_project_matches_guard_and_chat(tmp_path, monkeypatch, key):
    import agent_bus
    from scripts.boss_policy import resolve_boss_context, session_kind
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("SANTA_SWARM", raising=False)
    monkeypatch.delenv("SANTACLAUDE_PLANS_DIR", raising=False)
    bus = agent_bus.bus_dir(home)
    bus.mkdir(parents=True)
    roots = [tmp_path / "one", tmp_path / "two"]
    for root in roots:
        (root / "Demo").mkdir(parents=True)
    (roots[0] / "Other").mkdir()
    config = dict(enabled=True, host="mac", po_url="http://localhost", key="test")

    def watcher():
        (bus / "client.json").write_text(json.dumps(config))
        client = agent_bus.Client(agent_bus.load_client_config(home), bus)
        return agent_watcher.Watcher(client, None, None, None)

    paths = set()
    for root in roots:
        config[key] = [str(root)] if key == "projects_roots" else str(root)
        w = watcher()
        directory = agent_bus.Directory(w.client, None, None)
        for project in root.iterdir():
            assert directory._project(str(project / "sub")) == project.name
            assert w._project_dir(project.name.lower()) == project
            assert session_kind(project) == "project"
            context = svc_chat._boss_context(False, str(project / "sub"), "pi", "boss")
            work = w._work_dir(project)
            assert context["project"] == svc_chat._chat_project(context, False) == project.name
            assert context["mode"] == "project" and str(work) == context["workDir"]
            assert context["plansDir"] == str(work / "plans")
            assert work not in paths and work.name != "misc-work"
            paths.add(work)
            override = tmp_path / "shared" / "plans"
            guard = resolve_boss_context(cwd=project, env={"HOME": str(home), "SANTACLAUDE_PLANS_DIR": str(override)})
            assert guard["workDir"] == str(work) != str(override.parent)
            assert guard["plansDir"] == str(override) and str(work) in guard["text"]
        w.db.close()
        w.client.close()
    config["projects_roots"] = list(map(str, roots))
    w = watcher()
    assert w._project_dir("Demo") is None
    assert w._project_dir("Other") == roots[0] / "Other"
    w.db.close()
    w.client.close()

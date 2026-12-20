"""Isolated, deterministic hierarchy workload shared by regression tests and profiling."""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_800_000_000.0


def load_server(home: Path, source: Path | None = None):
    """Import the real server only after redirecting all home-relative state."""
    os.environ["HOME"] = str(home)
    sys.path.insert(0, str(ROOT / "dashboard"))
    spec = importlib.util.spec_from_file_location("hierarchy_fixture_server", source or ROOT / "dashboard/server.py")
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    return server


def populate(server, home: Path, rows: int = 120_000, sessions: int = 60) -> None:
    """Seven-day history, one hour of tool events, transcripts and three running swarms."""
    projects = home / ".claude/projects"
    for i in range(40):
        (projects / f"project-{i:02}").mkdir(parents=True, exist_ok=True)
    with server._db() as db:
        db.executemany(
            "INSERT INTO events(ts,event_type,source_app,session_id,agent_id,role,tool_name,tool_input,tool_output,status) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ((NOW - (rows - i) * 0.2, "PreToolUse" if i % 2 else "PostToolUse", "fixture",
              f"sess{(i // 2) % sessions:04}-fixture", f"sess{(i // 2) % sessions:04}" if (i // (sessions * 2)) % 3 == 0 else f"sess{(i // 2) % sessions:04}:agent001",
              "builder", "Read", '{"file_path":"fixture.py"}', "x" * 256, "ok") for i in range(rows)),
        )
        db.executemany("INSERT INTO sessions (session_id, day, n, title, created) VALUES (?, '2027-01-15', ?, ?, ?)",
                       ((f"sess{i:04}-fixture", i + 1, f"Fixture {i}", NOW - 86400) for i in range(sessions)))
    registry = {}
    for i in range(sessions):
        sid = f"sess{i:04}-fixture"
        project = projects / f"project-{i % 40:02}"
        (project / f"{sid}.jsonl").write_text(json.dumps({"type": "custom-title", "customTitle": f"Fixture {i}"}) + "\n" + json.dumps({"type": "assistant", "message": {"model": "fixture-model"}}) + "\n")
        subs = project / sid / "subagents"
        subs.mkdir(parents=True)
        (subs / "agent-agent001.jsonl").write_text(json.dumps({"message": {"model": "fixture-model"}}) + "\n")
        registry[sid] = {"session_id": sid, "title": f"Fixture {i}", "status": "idle"}
    state = home / ".santawork"
    state.mkdir(parents=True, exist_ok=True)
    (state / "chats.json").write_text(json.dumps({"sessions": registry}))
    pipelines = state / "pipelines"
    pipelines.mkdir()
    for i in range(3):
        f = pipelines / f"fixture-{i}.json"
        f.write_text(json.dumps({"pipelineId": f"fixture-{i}", "name": f"Fixture {i}", "status": "running", "runner_pid": os.getpid(), "session_id": f"sess{i:04}-fixture", "tasks": [{"id": f"task-{i}", "title": "Fixture task", "status": "running", "worktree": str(home / f"worktree-{i}")}]}))
        os.utime(f, (NOW, NOW))

"""Synthetic source fixture for the agent-bus Directory idle-cost tests and the offline profiler.

Builds a throwaway HOME with a realistic events.db (thousands of hook events), pipeline snapshots and a chat
registry, so `Directory.build_once` sees the same row COUNTS and shape as a busy Mac without any real user
content. Counts only, never data: session ids, titles and paths here are invented.

Used as-is by tests/test_agent_bus_directory_idle.py and by the profiling script (which imports this file).
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

PROJECT = "SantaClaude"

EVENTS_SCHEMA = (
    """CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, event_type TEXT NOT NULL,
       source_app TEXT, session_id TEXT, agent_id TEXT, role TEXT, model TEXT, tool_name TEXT, tool_input TEXT,
       tool_output TEXT, duration_ms REAL, status TEXT, is_loop INTEGER DEFAULT 0, cwd TEXT)""",
    "CREATE TABLE sessions (session_id TEXT PRIMARY KEY, day TEXT NOT NULL, n INTEGER NOT NULL, title TEXT, "
    "created REAL NOT NULL, UNIQUE(day, n))",
    "CREATE TABLE ended (session_id TEXT NOT NULL, agent_id TEXT NOT NULL, ended_at REAL NOT NULL, reason TEXT, "
    "PRIMARY KEY (session_id, agent_id))",
    "CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts)",
    "CREATE INDEX IF NOT EXISTS idx_events_sess ON events(session_id)",
)


def sid(i: int) -> str:
    """A valid SID_RE session id, deterministic in i."""
    return f"deadbeef{i:024d}"


def sub_id(boss: str, i: int) -> str:
    return f"{boss[:8]}:sub{i:04d}"


class DirFixture:
    """One synthetic HOME. `build()` writes every source file; counts are the constructor knobs."""

    def __init__(self, base: Path, *, bosses: int = 400, subs: int = 200, events_per: int = 6,
                 old_events: int = 2000, pipelines: int = 60, tasks_per: int = 3, chats: int = 300,
                 now: float | None = None) -> None:
        self.home = Path(base) / "home"
        self.now = now if now is not None else time.time()
        self.bosses, self.subs, self.events_per = bosses, subs, events_per
        self.old_events, self.pipelines, self.tasks_per, self.chats = old_events, pipelines, tasks_per, chats
        self.events_db = self.home / ".santaclaude" / "events.db"
        self.pipelines_dir = self.home / ".santaclaude" / "pipelines"
        self.chat_dir = self.home / ".santaclaude" / "chat"
        self.project_dir = self.home / "projects" / PROJECT

    # ---------------------------------------------------------------- write
    def build(self) -> "DirFixture":
        self.project_dir.mkdir(parents=True, exist_ok=True)
        self.pipelines_dir.mkdir(parents=True, exist_ok=True)
        self.chat_dir.mkdir(parents=True, exist_ok=True)
        self._write_events()
        self._write_pipelines()
        self._write_chats()
        return self

    def _write_events(self) -> None:
        self.events_db.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.events_db))
        try:
            for s in EVENTS_SCHEMA:
                conn.execute(s)
            now, proj = self.now, str(self.project_dir)
            ev: list[tuple] = []
            titles: list[tuple] = []
            ended: list[tuple] = []
            for i in range(self.bosses):
                s = sid(i)
                first = now - 3600 + (i % 500)
                for k in range(self.events_per):
                    ev.append((first + k * 30, "PreToolUse" if k % 2 == 0 else "PostToolUse", s, s[:8], "Bash",
                               proj if k % 3 else proj + "/dashboard"))
                titles.append((s, "2026-10-22", i + 1, f"Synthetic session {i}", first))
                if i % 4 == 0:  # a quarter of the bosses already ended
                    ev.append((first + 200, "SessionEnd", s, s[:8], None, proj))
            for j in range(self.subs):
                boss = sid(j % max(self.bosses, 1))
                a = sub_id(boss, j)
                first = now - 2400 + (j % 300)
                for k in range(max(self.events_per // 2, 1)):
                    ev.append((first + k * 40, "PreToolUse", boss, a, "Read", proj))
                if j % 3 == 0:
                    ended.append((boss, a, first + 120, "SubagentStop"))
            for k in range(self.old_events):  # outside HOOK_WINDOW: history the directory must ignore
                ev.append((now - 2 * 86400 - k, "PreToolUse", sid(k % 50), sid(k % 50)[:8], "Bash", proj))
            conn.executemany(
                "INSERT INTO events(ts, event_type, session_id, agent_id, tool_name, cwd) VALUES (?,?,?,?,?,?)",
                sorted(ev, key=lambda row: row[0]))
            conn.executemany("INSERT INTO sessions(session_id, day, n, title, created) VALUES (?,?,?,?,?)", titles)
            conn.executemany("INSERT INTO ended(session_id, agent_id, ended_at, reason) VALUES (?,?,?,?)", ended)
            conn.commit()
        finally:
            conn.close()

    def _write_pipelines(self) -> None:
        now = self.now
        for p in range(self.pipelines):
            pid = f"pipe_{p:04d}"
            boss = sid(p % max(self.bosses, 1))
            tasks = [{"id": f"t{t}", "title": f"Task {t} of {pid}", "status": "running" if t == 0 else "completed",
                      "model": "a/opus-4" if t % 2 == 0 else None,
                      "live_log": [f"{pid} line {n}" for n in range(3)], "worktree": str(self.project_dir)}
                     for t in range(self.tasks_per)]
            snap = {"pipelineId": pid, "name": f"Synthetic swarm {p}", "status": "running", "cwd": str(self.project_dir),
                    "session_id": boss, "runner_pid": os.getpid(), "updated_at": (now - 60) * 1000, "tasks": tasks}
            (self.pipelines_dir / f"{pid}.json").write_text(json.dumps(snap), encoding="utf-8")

    def _write_chats(self) -> None:
        now = self.now
        reg: dict[str, dict] = {}
        for i in range(self.chats):
            s = sid(100000 + i)
            reg[s] = {"session_id": s, "title": f"Chat {i}", "cwd": str(self.project_dir),
                      "model": "a/sonnet", "created": now - 5000 + i, "updated": now - 30 + (i % 20)}
        (self.chat_dir / "chats.json").write_text(json.dumps({"sessions": reg}), encoding="utf-8")

    # ---------------------------------------------------------------- mutate (for change-check tests)
    def add_event(self, session: str, *, etype: str = "PreToolUse", tool: str = "Grep", ts: float | None = None) -> None:
        conn = sqlite3.connect(str(self.events_db))
        try:
            conn.execute("INSERT INTO events(ts, event_type, session_id, agent_id, tool_name, cwd) VALUES (?,?,?,?,?,?)",
                         (ts if ts is not None else self.now, etype, session, session[:8], tool,
                          str(self.project_dir)))
            conn.commit()
        finally:
            conn.close()

    def mark_ended(self, session: str, agent: str | None = None, at: float | None = None) -> None:
        conn = sqlite3.connect(str(self.events_db))
        try:
            conn.execute("INSERT OR REPLACE INTO ended(session_id, agent_id, ended_at, reason) VALUES (?,?,?,?)",
                         (session, agent or session[:8], at if at is not None else self.now, "SubagentStop"))
            conn.commit()
        finally:
            conn.close()

    def touch_pipeline(self, pid: str, **over) -> None:
        f = self.pipelines_dir / f"{pid}.json"
        snap = json.loads(f.read_text(encoding="utf-8"))
        snap.update(over)
        f.write_text(json.dumps(snap), encoding="utf-8")

    def write_chats(self, reg: dict) -> None:
        (self.chat_dir / "chats.json").write_text(json.dumps({"sessions": reg}), encoding="utf-8")

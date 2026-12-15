"""Synthetic, real-path regression tests for the agent-bus directory idle fast path."""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(Path(__file__).resolve().parent / "helpers"))
import agent_bus  # noqa: E402
from dir_idle_fixture import DirFixture, sid  # noqa: E402


class Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Chat:
    def __init__(self, fixture: DirFixture) -> None:
        self.STATE_DIR = str(fixture.chat_dir)
        self._session_states: dict = {}

    def _load_registry(self) -> dict:
        return json.loads((Path(self.STATE_DIR) / "chats.json").read_text(encoding="utf-8"))["sessions"]


def original_module(tmp_path: Path):
    """Load the pre-optimization implementation, not a copied/reimplemented row builder."""
    path = tmp_path / "agent_bus_original.py"
    original = subprocess.run(["git", "show", "d5c4868:dashboard/agent_bus.py"], cwd=ROOT,
                              capture_output=True, text=True, check=True)
    path.write_text(original.stdout, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("agent_bus_original", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def source(tmp_path: Path, module=agent_bus, **kwargs):
    fixture = DirFixture(tmp_path, **kwargs).build()
    clock = Clock(fixture.now)
    config = {"host": "peer", "key": "test-only", "po_url": "http://127.0.0.1:1",
              "projects_root": str(fixture.home / "projects"), "dashboard_url": "http://localhost:8765"}
    client = module.Client(config, fixture.home / ".santaclaude" / "agent-bus", clock=clock)
    directory = module.Directory(client, fixture.events_db, fixture.pipelines_dir, Chat(fixture), clock=clock)
    return fixture, clock, client, directory


def queued(client: agent_bus.Client) -> dict:
    return {r["address"]: r for item in client.outbox_rows() for r in item["body"]["batch"]}


def test_initial_and_changed_rows_equal_original(tmp_path):
    old = original_module(tmp_path)
    fixture, clock, client, directory = source(tmp_path / "new", bosses=15, subs=8, pipelines=4, chats=7)
    old_fixture, old_clock, old_client, old_directory = source(tmp_path / "old", module=old,
                                                                bosses=15, subs=8, pipelines=4, chats=7,
                                                                now=clock.now)
    for f in (fixture, old_fixture):
        for path in f.pipelines_dir.glob("*.json"):
            os.utime(path, (clock.now - 60, clock.now - 60))
        for i in range(8):
            f.add_event(sid(i), ts=clock.now - 1200, etype="SessionEnd" if i % 4 == 0 else "PostToolUse")
    # The two roots are different but both contain the same shape/content. Normalize the synthetic cwd before
    # comparison (only the test fixture's absolute root differs).
    def normalized(rows: dict, root: Path) -> dict:
        return json.loads(json.dumps(rows).replace(str(root), "<HOME>"))
    try:
        assert directory.build_once() == old_directory.build_once()
        assert normalized(queued(client), fixture.home) == normalized(queued(old_client), old_fixture.home)
        for f, d in ((fixture, directory), (old_fixture, old_directory)):
            f.add_event(sid(0), ts=clock.now)
            f.mark_ended(sid(1), at=clock.now)
            f.touch_pipeline("pipe_0000", status="completed")
            reg = d.chat._load_registry()
            reg[sid(100000)]["title"] = "Renamed synthetic chat"
            f.write_chats(reg)
        clock.now += 5
        old_clock.now = clock.now
        assert directory.build_once() == old_directory.build_once()
        assert normalized(queued(client), fixture.home) == normalized(queued(old_client), old_fixture.home)
        clock.now += agent_bus.DIRECTORY_RESYNC
        old_clock.now = clock.now
        assert directory.build_once() == old_directory.build_once()
        assert normalized(queued(client), fixture.home) == normalized(queued(old_client), old_fixture.home)
    finally:
        directory.close()
        client.close()
        old_client.close()


def test_event_and_status_changes_within_one_cycle(tmp_path):
    fixture, clock, client, directory = source(tmp_path, bosses=1, subs=0, old_events=0,
                                                pipelines=0, chats=0, events_per=1)
    try:
        recent = clock.now - 119
        fixture.add_event(sid(0), ts=recent)
        directory.build_once()
        addr = f"peer/{sid(0)}"
        assert queued(client)[addr]["status"] == "running"
        clock.now += 5
        assert directory.build_once() == 1
        assert queued(client)[addr]["status"] == "idle"
        clock.now = recent + 1800
        assert directory.build_once() == 1
        assert queued(client)[addr]["status"] == "done"
        clock.now += 5
        fixture.add_event(sid(0), ts=clock.now)
        assert directory.build_once() == 1
        assert queued(client)[addr]["status"] == "running"
        assert queued(client)[addr]["last_seen"] == clock.now
    finally:
        directory.close()
        client.close()


def test_retained_old_pipeline_is_skipped_on_idle_cycles(tmp_path, monkeypatch):
    fixture, clock, client, directory = source(tmp_path, bosses=0, subs=0, pipelines=1, chats=0)
    try:
        old = clock.now - 15 * 86400
        os.utime(next(fixture.pipelines_dir.glob('*.json')), (old, old))
        directory.build_once()
        assert not queued(client)

        def unexpected(*args, **kwargs):
            raise AssertionError('idle cycle rebuilt an expired pipeline')
        monkeypatch.setattr(directory, '_pipeline_rows', unexpected)
        for _ in range(3):
            clock.now += 5
            assert directory.build_once() == 0
    finally:
        directory.close()
        client.close()

def test_metadata_only_and_registry_busy_changes(tmp_path):
    fixture, clock, client, directory = source(tmp_path, bosses=2, subs=0, pipelines=0, chats=1)
    try:
        directory.build_once()
        conn = sqlite3.connect(fixture.events_db)
        try:
            conn.execute("UPDATE sessions SET title=? WHERE session_id=?", ("Updated title", sid(0)))
            conn.commit()
        finally:
            conn.close()
        assert directory.build_once() == 1
        assert queued(client)[f"peer/{sid(0)}"]["title"] == "Updated title"
        chat_sid = sid(100000)
        directory.chat._session_states[chat_sid] = SimpleNamespace(busy=True)
        assert directory.build_once() == 1
        assert queued(client)[f"peer/{chat_sid}"]["status"] == "running"
        directory.chat._session_states[chat_sid].busy = False
        assert directory.build_once() == 1
        assert queued(client)[f"peer/{chat_sid}"]["status"] == "idle"
    finally:
        directory.close()
        client.close()


def test_replaced_events_db_reopens_and_sees_new_event(tmp_path):
    fixture, clock, client, directory = source(tmp_path, bosses=1, subs=0, old_events=0,
                                                pipelines=0, chats=0, events_per=1)
    try:
        directory.build_once()
        replacement = fixture.events_db.with_suffix(".next")
        original_conn = sqlite3.connect(fixture.events_db)
        target = sqlite3.connect(replacement)
        try:
            original_conn.backup(target)
        finally:
            original_conn.close()
            target.close()
        os.replace(replacement, fixture.events_db)
        fixture.add_event(sid(0), ts=clock.now)
        assert directory.build_once() == 1
        assert queued(client)[f"peer/{sid(0)}"]["last_seen"] == clock.now
    finally:
        directory.close()
        client.close()


def test_idle_cycle_avoids_build_and_hash(tmp_path, monkeypatch):
    _, clock, client, directory = source(tmp_path, bosses=25, subs=12, pipelines=4, chats=10)
    try:
        directory.build_once()
        def fail(*args, **kwargs):
            raise AssertionError("unchanged source was rebuilt")
        monkeypatch.setattr(agent_bus.hashlib, "sha256", fail)
        monkeypatch.setattr(directory, "_pipeline_rows", fail)
        monkeypatch.setattr(directory.chat, "_load_registry", fail)
        assert directory.build_once() == 0
        clock.now += 5
        assert directory.build_once() == 0
    finally:
        directory.close()
        client.close()


def test_synthetic_idle_cpu_reduction(tmp_path):
    old = original_module(tmp_path)
    _, _, old_client, old_dir = source(tmp_path / "old", module=old)
    _, _, client, directory = source(tmp_path / "new")
    for path in old_dir.pipelines_dir.glob("*.json"):
        os.utime(path, (old_dir.clock() - 60, old_dir.clock() - 60))
    try:
        old_dir.build_once()
        directory.build_once()
        runs = 8
        start = time.process_time()
        for _ in range(runs):
            assert old_dir.build_once() == 0
        before = (time.process_time() - start) / runs
        start = time.process_time()
        for _ in range(runs):
            assert directory.build_once() == 0
        after = (time.process_time() - start) / runs
        assert before >= after * 10, (before, after)
    finally:
        directory.close()
        client.close()
        old_client.close()

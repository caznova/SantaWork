"""Offline tests for the collection migration CLI's real code paths."""
from __future__ import annotations

import importlib.util
import json
import socket
import sqlite3
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app import db

spec = importlib.util.spec_from_file_location("reindex_collection", ROOT / "scripts/reindex_collection.py")
reindex = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reindex)


class FakeEngine:
    def __init__(self):
        self.vectors = {}
        self.add_calls = []
        self.deletes = []

    def count_points(self, collection):
        return len(self.vectors)

    def add(self, **kwargs):
        self.add_calls.append(kwargs)
        vector = str(uuid.uuid4())
        self.vectors[vector] = kwargs
        return vector

    def delete_vector(self, vector_id):
        self.deletes.append(vector_id)
        self.vectors.pop(vector_id, None)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    path = tmp_path / "authority.db"
    conn = sqlite3.connect(path)
    conn.executescript(db.SCHEMA)
    conn.close()
    monkeypatch.setenv("WM_GATEWAY_ENV_FILE", str(tmp_path / "gateway.env"))
    monkeypatch.setenv("WM_MEM0_COLLECTION", "new_collection")
    monkeypatch.setenv("WM_EMBED_URL", "http://unused.invalid")
    monkeypatch.setenv("WM_EMBED_DIMS", "768")
    monkeypatch.setenv("WM_EMBED_MODEL", "test-model")
    monkeypatch.setenv("WM_MEM0_HISTORY_DB", str(tmp_path / "history.db"))
    monkeypatch.setenv("WM_GATEWAY_HOST", "127.0.0.1")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        monkeypatch.setenv("WM_GATEWAY_PORT", str(sock.getsockname()[1]))
    return path, tmp_path / "map.json", FakeEngine()


def insert(path, mid, *, status="approved", revision=1, vector_id=None, indexed=0):
    with sqlite3.connect(path) as conn:
        conn.execute("INSERT INTO memories (mem_id, scope, project, kind, text, status, revision, lineage_id, created_at, updated_at, vector_id, indexed) VALUES (?, 'project', 'p', 'fact', ?, ?, ?, ?, 1, 1, ?, ?)",
                     (mid, "text-" + mid, status, revision, "lin-" + mid, vector_id, indexed))


def rows(path):
    with sqlite3.connect(path) as conn:
        return {r[0]: r[1:] for r in conn.execute("SELECT mem_id, vector_id, indexed FROM memories")}


def test_build_readonly_resume_and_metadata(setup):
    path, map_path, engine = setup
    insert(path, "a")
    insert(path, "pending", status="pending")
    conn = reindex.read_only_db(path)
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("UPDATE memories SET indexed=1")
    finally:
        conn.close()
    assert reindex.build("new_collection", map_path, database=str(path), engine=engine) == {"added": 1, "skipped": 0}
    assert engine.add_calls == [{"mem_id": "a", "text": "text-a", "scope": "project", "project": "p", "revision": 1, "lineage_id": "lin-a"}]
    data = json.loads(map_path.read_text())
    assert (data["collection"], data["model"], data["dims"]) == ("new_collection", "test-model", 768)
    assert data["entries"]["a"]["vector_id"] in engine.vectors
    assert reindex.build("new_collection", map_path, database=str(path), engine=engine) == {"added": 0, "skipped": 1}
    assert len(engine.add_calls) == 1
    assert rows(path)["a"] == (None, 0)


def test_build_guards(setup, monkeypatch):
    path, map_path, engine = setup
    with pytest.raises(ValueError, match="live"):
        reindex.build(reindex.live_collection(), map_path, database=str(path), engine=engine)
    with pytest.raises(ValueError, match="match"):
        reindex.build("wrong", map_path, database=str(path), engine=engine)
    monkeypatch.setenv("WM_MEM0_HISTORY_DB", str(reindex.DEFAULT_HISTORY))
    with pytest.raises(ValueError, match="default"):
        reindex.build("new_collection", map_path, database=str(path), engine=engine)
    monkeypatch.setenv("WM_MEM0_HISTORY_DB", str(path.parent / "history.db"))
    engine.vectors["already"] = {}
    with pytest.raises(ValueError, match="already contains"):
        reindex.build("new_collection", map_path, database=str(path), engine=engine)
    assert not map_path.exists()


@pytest.mark.parametrize("operation", ["build", "sync", "apply"])
@pytest.mark.parametrize("collection", ["worker_memory_mem0_santaclaude", "worker_memory_g2_768"])
def test_live_collection_refused(setup, tmp_path, monkeypatch, operation, collection):
    path, map_path, engine = setup
    (tmp_path / "gateway.env").write_text(
        f"WM_ADMIN_KEY=sekrit123\nWM_MEM0_COLLECTION={collection}\nOTHER_KEY=unused\n"
    )
    monkeypatch.setenv("WM_MEM0_COLLECTION", collection)
    insert(path, "a", vector_id="old-a", indexed=1)
    backup = tmp_path / "backup.json"
    if operation != "build":
        map_path.write_text(json.dumps({"collection": collection, "model": "test-model",
                                        "dims": 768, "entries": {}}))
    if operation == "apply":
        def unexpected_db_open(*args):
            pytest.fail("live collection guard must run before opening the DB")
        monkeypatch.setattr(reindex, "_write_conn", unexpected_db_open)
        with pytest.raises(ValueError, match="invalid") as exc:
            reindex.apply(map_path, backup, gateway_stopped=True, database=str(path))
    else:
        with pytest.raises(ValueError, match="live") as exc:
            getattr(reindex, operation)(collection, map_path, database=str(path), engine=engine)
    assert "sekrit123" not in str(exc.value)
    assert engine.add_calls == []
    assert engine.deletes == []
    assert not backup.exists()
    assert rows(path)["a"] == ("old-a", 1)


@pytest.mark.parametrize("content, expected", [
    ('export WM_MEM0_COLLECTION="x"\n', "x"),
    ("WM_MEM0_COLLECTION='single'\n", "single"),
    ("\n  # WM_MEM0_COLLECTION=y\nWM_ADMIN_KEY=sekrit123\n", "worker_memory_mem0"),
    ('WM_MEM0_COLLECTION=first\nexport WM_MEM0_COLLECTION="last"\n', "last"),
    (None, "worker_memory_mem0"),
    ("WM_ADMIN_KEY=sekrit123\n", "worker_memory_mem0"),
])
def test_live_collection_parser(setup, tmp_path, content, expected):
    if content is not None:
        (tmp_path / "gateway.env").write_text(content)
    assert reindex.live_collection() == expected


def test_live_collection_unreadable(setup, tmp_path, monkeypatch):
    gateway_env = tmp_path / "gateway.env"
    gateway_env.write_text("WM_ADMIN_KEY=sekrit123\nWM_MEM0_COLLECTION=live\n")
    original_open = Path.open

    def unreadable(path, *args, **kwargs):
        if path == gateway_env:
            raise PermissionError("sekrit123")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", unreadable)
    with pytest.raises(ValueError) as exc:
        reindex.live_collection()
    assert "sekrit123" not in str(exc.value)


def test_sync_adds_changes_and_deletes(setup):
    path, map_path, engine = setup
    insert(path, "changed")
    insert(path, "removed")
    reindex.build("new_collection", map_path, database=str(path), engine=engine)
    old = json.loads(map_path.read_text())["entries"]
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE memories SET revision=2 WHERE mem_id='changed'")
        conn.execute("UPDATE memories SET status='rejected' WHERE mem_id='removed'")
    insert(path, "new")
    assert reindex.sync("new_collection", map_path, database=str(path), engine=engine) == {"added": 2, "deleted": 2, "skipped": 0}
    assert set(engine.deletes) == {old["changed"]["vector_id"], old["removed"]["vector_id"]}
    current = json.loads(map_path.read_text())["entries"]
    assert set(current) == {"changed", "new"}
    assert current["changed"]["revision"] == 2
    assert current["changed"]["vector_id"] != old["changed"]["vector_id"]


def test_apply_backup_rollback_and_gateway_guard(setup, tmp_path, monkeypatch):
    path, map_path, engine = setup
    backup = tmp_path / "backup.json"
    insert(path, "match", vector_id="old-match", indexed=1)
    insert(path, "changed", vector_id="old-changed", indexed=1)
    insert(path, "stale", status="deleted", vector_id="old-stale")
    reindex.build("new_collection", map_path, database=str(path), engine=engine)
    new_vector = json.loads(map_path.read_text())["entries"]["match"]["vector_id"]
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE memories SET revision=2 WHERE mem_id='changed'")
    with pytest.raises(ValueError, match="gateway-stopped"):
        reindex.apply(map_path, backup, database=str(path))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        monkeypatch.setenv("WM_GATEWAY_PORT", str(listener.getsockname()[1]))
        with pytest.raises(RuntimeError, match="listening"):
            reindex.apply(map_path, backup, gateway_stopped=True, database=str(path))
        with pytest.raises(RuntimeError, match="listening"):
            reindex.rollback(backup, gateway_stopped=True, database=str(path))
    assert not backup.exists()
    assert reindex.apply(map_path, backup, gateway_stopped=True, database=str(path)) == {"swapped": 1, "cleared": 1}
    saved = {r["mem_id"]: r for r in json.loads(backup.read_text())["rows"]}
    assert saved["match"]["vector_id"] == "old-match"
    assert saved["changed"]["revision"] == 2
    assert saved["stale"]["vector_id"] == "old-stale"
    assert rows(path)["match"] == (new_vector, 1)
    assert rows(path)["changed"] == (None, 0)
    insert(path, "later", vector_id="new-later", indexed=1)
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE memories SET revision=3 WHERE mem_id='changed'")
    assert reindex.rollback(backup, gateway_stopped=True, database=str(path)) == {"restored": 2, "cleared": 2}
    state = rows(path)
    assert state["match"] == ("old-match", 1)
    assert state["stale"] == ("old-stale", 0)
    assert state["changed"] == (None, 0)
    assert state["later"] == (None, 0)
    with sqlite3.connect(path) as conn:
        assert [r[0] for r in conn.execute("SELECT action FROM audit ORDER BY id")] == ["memory.reindex.apply", "memory.reindex.rollback"]

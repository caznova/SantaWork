"""M4b: built-in Memory Reorganize + CodeIndex folder watcher, zero launchd/.plist, zero Telegram."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "dashboard"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

from dashboard.central.cpu_embedder import CpuEmbedder
from dashboard.central.memory_reorganizer import validate_merge_tokens
from dashboard.central.router import CentralServicesManager
from test_builtin_central_cpu import _MasterHandler, hash_embed

def mk_manager(path: Path) -> CentralServicesManager:
    m = CentralServicesManager(path, embedder=CpuEmbedder(embed_fn=lambda t, kind="passage": hash_embed(t)))
    m.watcher.temp_prefixes = []  # pytest tmp_path lives under /var/folders; tested separately below
    return m

# ---------------------------------------------------------------- (a) no plist / no telegram

def test_no_plist_and_no_telegram():
    plists = subprocess.run(["git", "ls-files", "scripts", "services"], cwd=REPO_ROOT,
                            capture_output=True, text=True).stdout.split()
    assert not [p for p in plists if p.endswith(".plist") or "/launchd/" in p]
    assert not list((REPO_ROOT / "scripts").rglob("*.plist"))
    assert not list((REPO_ROOT / "services").rglob("*.plist"))
    for rel in ("dashboard/central/memory_reorganizer.py",
                "services/worker-memory/scripts/memory_reorganize.py"):
        text = (REPO_ROOT / rel).read_text()
        assert "TELEGRAM_" not in text and "send_telegram" not in text
    assert "launchctl" not in (REPO_ROOT / "scripts/ensure-project-watcher.py").read_text()
    assert "launchctl" not in (REPO_ROOT / "scripts/agent_bus_join.sh").read_text()

# ---------------------------------------------------------------- (b) memory reorganize

def test_merge_token_guard():
    assert validate_merge_tokens(["run pytest -q in tests/"], "run pytest -q in tests/ always") == []
    missing = validate_merge_tokens(["server listens on localhost:19898"], "server listens on localhost")
    assert "localhost:19898" in missing

def test_memory_reorganize_snapshot_merge_guard_secret_restore(tmp_path):
    m = mk_manager(tmp_path)
    mem = m.memory
    ids = {}
    for key, text in {
        "a": "deploy the dashboard with make deploy from the repo root",
        "b": "deploy the dashboard with make deploy from the repo root",
        "c": "dashboard port is 19898 and config lives in ~/.santawork/desktop.json",
        "d": "dashboard port is 19899 and config lives in ~/.santawork/desktop.json",
        "e": "unrelated memory about coffee preferences of the team",
        "f": "remember zebra giraffe lion animals list",
        "g": "ok",
    }.items():
        ids[key] = mem.remember({"text": text, "origin": "human"})[1]["id"]
    # a leaked secret that slipped past the gate (e.g. legacy import)
    leak = "mem_" + "ab" * 8
    with mem._con:
        mem._con.execute("INSERT INTO memories (id, text, kind, scope, project, status, created_at,"
                         " updated_at) VALUES (?,?,?,?,?,?,?,?)",
                         (leak, "token = sk-abcdefghijklmnopqrstuv", "fact", "shared", "", "approved", 1, 1))
    reorg = m.reorganizer

    plan = reorg.run(apply=False, max_remove_frac=1.0)
    snap = Path(plan["snapshot"])
    assert snap.is_file() and stat.S_IMODE(snap.stat().st_mode) == 0o600
    assert mem._con.execute("SELECT COUNT(*) FROM memories WHERE status='approved'").fetchone()[0] == 8

    run = reorg.run(apply=True, max_remove_frac=1.0)
    status = dict(mem._con.execute("SELECT id, status FROM memories").fetchall())
    assert sorted([status[ids["a"]], status[ids["b"]]]) == ["approved", "archived"]  # exact dup merged
    assert status[ids["c"]] == status[ids["d"]] == "approved"  # 19898 vs 19899: fact_loss keeps both
    assert any("19899" in f["why"] or "19898" in f["why"] for f in run["fact_loss"])
    assert status[leak] == "quarantined" and status[ids["g"]] == "archived"
    assert status[ids["e"]] == status[ids["f"]] == "approved"
    assert (tmp_path / "central/reorganize/runs" / run["run_id"] / "applied.jsonl").is_file()
    assert reorg.list_runs()[0]["run_id"] == run["run_id"]

    preview = reorg.restore(run["run_id"], apply=False)
    assert len(preview["restored"]) == 3
    res = reorg.restore(run["run_id"], apply=True)
    assert res["drifted"] == []
    status = dict(mem._con.execute("SELECT id, status FROM memories").fetchall())
    assert set(status.values()) == {"approved"}

    code, res = mem.handle("POST", "v1/santa/reorganize/settings", {}, {"auto_enabled": True,
                                                                        "interval_hours": 6})
    assert code == 200 and res["settings"]["auto_enabled"] is True
    assert json.loads((tmp_path / "central/reorganize/settings.json").read_text())["interval_hours"] == 6

# ---------------------------------------------------------------- (c) code index watcher

def _git_repo(path: Path) -> Path:
    (path / ".git").mkdir(parents=True)
    (path / "app.py").write_text("def authenticate_user(token):\n    return bool(token)\n")
    return path

def test_watcher_manual_auto_and_incremental(tmp_path):
    m = mk_manager(tmp_path / "state")
    w = m.watcher
    repo = _git_repo(tmp_path / "proj_one")
    res = w.add_folder(repo)
    assert res["status"] == "ok" and res["folder"]["status"] == "ready"
    code, hits = m.handle_http("code-index", "POST", "api/v1/search", {},
                               {"project_id": "proj_one", "query": "authenticate_user"})
    assert hits["results"]
    saved = json.loads((tmp_path / "state/central/codeindex_watcher.json").read_text())
    assert saved["folders"][0]["added_by"] == "manual"

    # idle tick: unchanged; then edit -> re-indexed
    assert w.tick()[str(repo.resolve())] == "unchanged"
    (repo / "app.py").write_text("def rotate_refresh_token(user):\n    return user\n")
    os.utime(repo / "app.py", ns=(1, 2))
    assert w.tick()[str(repo.resolve())] == "ok"
    code, hits = m.handle_http("code-index", "POST", "api/v1/search", {},
                               {"project_id": "proj_one", "query": "rotate_refresh_token", "mode": "structural"})
    assert hits["results"][0]["symbol"] == "rotate_refresh_token"
    code, st = m.codeindex.index_status({"project_id": "proj_one"})
    assert st["state"] == "ready" and st["structural_counts"]["files"] == 1

    # auto-add via active cwd (subdir of a git repo); linked worktree + temp dirs ignored
    auto = _git_repo(tmp_path / "proj_two")
    (auto / "src").mkdir()
    m.notify_active_cwd(auto / "src")
    assert any(f["added_by"] == "auto_session" and f["path"] == str(auto.resolve()) for f in w.cfg["folders"])
    linked = tmp_path / "proj_two" / ".worktrees" / "feat"
    linked.mkdir(parents=True)
    (linked / ".git").write_text("gitdir: ../../.git/worktrees/feat\n")
    assert m.notify_active_cwd(linked) is None
    w.temp_prefixes = [str(tmp_path.resolve())]
    assert w.add_folder(_git_repo(tmp_path / "proj_tmp"))["status"] == "error"
    w.temp_prefixes = []

    # HTTP routes + removal
    code, res = m.handle_http("code-index", "GET", "api/v1/watchers", {}, None)
    assert code == 200 and len(res["folders"]) == 2
    code, res = m.handle_http("code-index", "POST", "api/v1/watchers/remove", {},
                              {"project_id": "proj_two", "delete_index": True})
    assert code == 200 and len(w.cfg["folders"]) == 1

def test_watcher_follower_delta_syncs_to_master(tmp_path):
    master = mk_manager(tmp_path / "master")
    _MasterHandler.manager = master
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MasterHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        peer = mk_manager(tmp_path / "peer")
        peer.configure_mesh_routing(False, f"http://127.0.0.1:{server.server_address[1]}", "tok")
        repo = _git_repo(tmp_path / "peer_proj")
        res = peer.watcher.add_folder(repo)
        assert res["folder"]["status"] == "ready", res
        code, hits = master.codeindex.search({"project_id": "peer_proj", "query": "authenticate_user"})
        assert hits["results"]
        (repo / "extra.py").write_text("def brand_new_helper():\n    pass\n")
        assert peer.watcher.tick()[str(repo.resolve())] == "ok"
        _c, hits = master.codeindex.symbol_search({"project_id": "peer_proj", "query": "brand_new_helper"})
        assert hits["results"]
        assert peer.codeindex.projects()[1]["projects"] == []  # nothing indexed locally on the peer
    finally:
        server.shutdown()
        server.server_close()

# ---------------------------------------------------------------- (d) dashboard handlers

def test_svc_handlers_return_200(tmp_path, monkeypatch):
    import svc_codeindex, svc_common, svc_memory, svc_settings
    m = mk_manager(tmp_path / "state")
    m.memory.remember({"text": "the build uses make all", "origin": "human"})
    repo = _git_repo(tmp_path / "svc_proj")
    monkeypatch.setattr(svc_common, "_central_manager", m)
    monkeypatch.setattr(svc_settings, "DESKTOP_CONFIG", tmp_path / "desktop.json")

    import time
    try:
        assert svc_codeindex.handle_post("watch_add", {"path": str(repo)})[0] == 200
        assert svc_codeindex.handle_post("watch_sync", {"project_id": "svc_proj"})[0] == 200
        assert svc_codeindex.handle_post("watch_settings", {"auto_discover_roots": True})[0] == 200
        deadline = time.time() + 5.0
        code, ov = 200, {}
        while time.time() < deadline:
            code, ov = svc_codeindex.handle_get("overview", {"fresh": ["1"]})
            if ov.get("projects") and ov["projects"][0].get("state") == "ready":
                break
            time.sleep(0.05)
        assert code == 200 and ov["watchers"][0]["project_id"] == "svc_proj"
        assert ov["projects"][0]["state"] == "ready"
        assert svc_codeindex.handle_post("watch_remove", {"project_id": "svc_proj"})[0] == 200
    finally:
        m.watcher.stop()

    assert svc_memory.handle_get("overview", {"refresh": ["1"]})[0] == 200
    assert svc_memory.handle_get("reorganize_status", {})[0] == 200
    code, run = svc_memory.handle_post("reorganize", {"apply": False})
    assert code == 200 and run["result"]["mode"] == "dry_run"
    assert svc_memory.handle_post("reorganize_settings", {"auto_enabled": False})[0] == 200
    assert svc_memory.handle_post("reorganize_restore", {"run_id": run["result"]["run_id"]})[0] == 200

    code, st = svc_settings.handle_get("overview", {})
    assert code == 200 and "codeindex_watcher" in st and "memory_reorganize" in st and "desktop" in st
    assert svc_settings.handle_post("codeindex_watcher", {"enabled": True})[0] == 200
    assert svc_settings.handle_post("memory_reorganize", {"interval_hours": 12})[0] == 200
    assert svc_settings.handle_post("desktop", {"server_url": "http://127.0.0.1:19898"})[0] == 200

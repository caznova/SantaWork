"""Tests for built-in multi-master Mesh Network Config Sync + provider model auto-reload/prune."""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
DASH = ROOT / "dashboard"
if str(DASH) not in sys.path:
    sys.path.insert(0, str(DASH))

import mesh_config_sync  # noqa: E402
import mesh_manager  # noqa: E402
import provider_gateway  # noqa: E402
import svc_mesh  # noqa: E402

SECRET = "mesh-test-secret"
API_KEY = "sk-super-secret-key-1"

BASE_CFG = {
    "project_name": "SantaWork",
    "custom_providers": [
        {"id": "p1", "name": "P1", "enabled": True, "api_format": "openai-completions",
         "base_url": "http://up1.example/v1", "models": ["m1", "m2"], "ignored_models": []},
    ],
    "mode_routes": {"enabled": ["pinned"],
                    "pinned": {"cards": [{"title": "c1", "names": [{"name": "j1"}],
                                          "models": [{"provider": "p1", "model": "m1"}]}]}},
}

ALL_NODES = [{"node_id": "master", "url": "http://master"},
             {"node_id": "peer-a", "url": "http://peer-a"},
             {"node_id": "peer-b", "url": "http://peer-b"}]


class FakeMesh:
    def __init__(self, node_id: str, role: str, home: Path, topology: list[dict]):
        self.home, self.secret = home, SECRET
        self._id, self._role, self._topo = node_id, role, topology

    def status(self) -> dict:
        return {"role": self._role, "node_id": self._id,
                "peers": [n for n in self._topo if n["node_id"] != self._id]}

    def nodes(self) -> list[dict]:
        return [dict(n, is_self=n["node_id"] == self._id) for n in self._topo]

    def authorized(self, token: str) -> bool:
        return token == self.secret


def make_node(tmp_path: Path, name: str, role: str, topology: list[dict] | None = None,
              models=("m1", "m2")) -> SimpleNamespace:
    base = tmp_path / name
    home = base / "home"
    home.mkdir(parents=True)
    cfg_path = base / "santawork.json"
    cfg = json.loads(json.dumps(BASE_CFG))
    cfg["custom_providers"][0]["models"] = list(models)
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    return SimpleNamespace(name=name, home=home, cfg_path=cfg_path,
                           mgr=FakeMesh(name, role, home, topology or ALL_NODES))


def wait_until(cond, timeout: float = 5.0) -> None:
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met within timeout")


def drain_background() -> None:
    wait_until(lambda: not mesh_config_sync._bg_busy and not mesh_config_sync._bg_pending)


@pytest.fixture
def mesh(tmp_path, monkeypatch):
    nodes = {name: make_node(tmp_path, name, "master" if name == "master" else "peer")
             for name in ("master", "peer-a", "peer-b")}
    monkeypatch.setenv("SANTAWORK_HOME", str(nodes["master"].home))
    monkeypatch.setenv("SANTAWORK_CONFIG", str(nodes["master"].cfg_path))
    monkeypatch.setattr(mesh_config_sync, "_on_applied", [])
    by_url = {n["url"]: nodes[n["node_id"]] for n in ALL_NODES}
    blocked: set = set()

    def fake_post(base_url, payload, token):
        assert token == SECRET
        node = by_url[base_url.rstrip("/")]
        if (str(payload.get("from_node")), node.name) in blocked:
            return {"ok": False, "error": "blocked"}
        return mesh_config_sync.apply_incoming_sync(
            payload, config_path=node.cfg_path, home=node.home, manager=node.mgr)

    monkeypatch.setattr(mesh_config_sync, "_post_sync", fake_post)
    return SimpleNamespace(nodes=nodes, blocked=blocked)


def edit_cards(node, title: str) -> None:
    cfg = json.loads(node.cfg_path.read_text())
    cfg["mode_routes"]["pinned"]["cards"][0]["title"] = title
    node.cfg_path.write_text(json.dumps(cfg), encoding="utf-8")


def edit_providers(node, pid: str, api_key: str) -> None:
    cfg = json.loads(node.cfg_path.read_text())
    cfg["custom_providers"].append({"id": pid, "name": pid.upper(), "enabled": True,
                                   "api_format": "openai-completions",
                                   "base_url": f"http://up-{pid}.example/v1",
                                   "models": ["x1", "x2"], "ignored_models": []})
    node.cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    spath = node.home / "provider-secrets.json"
    sec = json.loads(spath.read_text()) if spath.exists() else {}
    sec.setdefault("providers", {})[pid] = {"api_key": api_key}
    spath.write_text(json.dumps(sec), encoding="utf-8")
    os.chmod(spath, 0o600)


def edit_ignore(node, pid: str, ignored) -> None:
    cfg = json.loads(node.cfg_path.read_text())
    for p in cfg["custom_providers"]:
        if p["id"] == pid:
            p["ignored_models"] = list(ignored)
    node.cfg_path.write_text(json.dumps(cfg), encoding="utf-8")


def node_view(node) -> dict:
    cfg = json.loads(node.cfg_path.read_text())
    spath = node.home / "provider-secrets.json"
    sec = json.loads(spath.read_text()) if spath.exists() else {}
    return {
        "providers": [{k: p.get(k) for k in ("id", "name", "enabled", "api_format", "base_url",
                                             "models", "ignored_models")}
                      for p in cfg["custom_providers"]],
        "cards": cfg.get("mode_routes"),
        "keys": {pid: rec.get("api_key") for pid, rec in (sec.get("providers") or {}).items()
                 if rec.get("api_key")},
    }


def sync(node, bump=("custom_providers", "ignore_list", "cards")):
    return mesh_config_sync.sync_with_mesh_now(config_path=node.cfg_path, home=node.home,
                                               manager=node.mgr, bump_sections=bump)


@pytest.mark.parametrize("editor,use_async", [("master", False), ("peer-a", False), ("peer-b", True)])
def test_multi_node_convergence_all_sections_all_editors(mesh, editor: str, use_async: bool) -> None:
    master, pa, pb = mesh.nodes["master"], mesh.nodes["peer-a"], mesh.nodes["peer-b"]
    time.sleep(0.02)
    calls: list = []
    mesh_config_sync.register_on_applied(lambda sections: calls.append(tuple(sections)))
    ed = mesh.nodes[editor]

    edit_cards(ed, "converged-cards")
    edit_providers(ed, "p2", API_KEY)
    edit_ignore(ed, "p1", ["m2"])

    if use_async:
        mesh_config_sync.trigger_sync_async(config_path=ed.cfg_path, home=ed.home, manager=ed.mgr,
                                            bump_sections=("custom_providers", "ignore_list", "cards"))
        wait_until(lambda: all(node_view(n) == node_view(master) for n in (pa, pb)))
    else:
        res = sync(ed)
        assert res["ok"] and res["error"] is None and res["synced_nodes"] == 2
        assert sorted(res["pushed"]) == ["cards", "custom_providers", "ignore_list"]

    views = [node_view(n) for n in (master, pa, pb)]
    assert views[0] == views[1] == views[2]
    assert views[0]["cards"]["pinned"]["cards"][0]["title"] == "converged-cards"
    assert [p["id"] for p in views[0]["providers"]] == ["p1", "p2"]
    assert views[0]["keys"]["p2"] == API_KEY
    for n in (master, pa, pb):
        assert (n.home / "provider-secrets.json").stat().st_mode & 0o777 == 0o600
        assert API_KEY not in n.cfg_path.read_text()
    assert {"cards", "custom_providers", "ignore_list"} <= {s for call in calls for s in call}


def test_star_fanout_master_reaches_other_peer(mesh) -> None:
    master, pa, pb = mesh.nodes["master"], mesh.nodes["peer-a"], mesh.nodes["peer-b"]
    time.sleep(0.02)
    mesh.blocked.add(("peer-a", "peer-b"))
    edit_cards(pa, "fanout-cards")
    res = sync(pa, bump=("cards",))
    assert res["ok"] and res["synced_nodes"] == 1
    wait_until(lambda: node_view(pb)["cards"] == node_view(master)["cards"])
    assert node_view(pb)["cards"]["pinned"]["cards"][0]["title"] == "fanout-cards"


def test_per_section_and_master_toggles(mesh) -> None:
    master, pa, pb = mesh.nodes["master"], mesh.nodes["peer-a"], mesh.nodes["peer-b"]
    time.sleep(0.02)
    assert mesh_config_sync.get_sync_settings(pa.cfg_path) == mesh_config_sync.DEFAULT_MESH_SYNC

    ov = mesh_config_sync.save_sync_settings(pa.cfg_path, {"cards": False}, manager=pa.mgr)
    assert ov["cards"] is False and ov["custom_providers"] is True and ov["enabled"] is True
    assert ov["node_id"] == "peer-a" and ov["role"] == "peer"
    drain_background()

    edit_cards(master, "master-cards")
    edit_providers(master, "p2", API_KEY)
    edit_ignore(master, "p1", ["m2"])
    sync(master)

    assert node_view(pa)["cards"] != node_view(master)["cards"]
    assert node_view(pa)["providers"] == node_view(master)["providers"]
    assert node_view(pa)["keys"] == node_view(master)["keys"]
    assert node_view(pb) == node_view(master)

    edit_cards(pa, "peer-a-local-cards")
    sync(pa, bump=("cards",))
    assert node_view(master)["cards"]["pinned"]["cards"][0]["title"] == "master-cards"

    mesh_config_sync.save_sync_settings(pb.cfg_path, {"enabled": False}, manager=pb.mgr)
    drain_background()
    before = pb.cfg_path.read_bytes()
    edit_cards(master, "later-cards")
    edit_ignore(master, "p1", ["m1", "m2"])
    res = sync(master)
    assert sorted(res["pushed"]) == ["ignore_list"]
    assert pb.cfg_path.read_bytes() == before
    assert mesh_config_sync.sync_with_mesh_now(config_path=pb.cfg_path, home=pb.home,
                                               manager=pb.mgr)["synced_nodes"] == 0

    with pytest.raises(ValueError):
        mesh_config_sync.save_sync_settings(pa.cfg_path, {"cards": "yes"}, manager=pa.mgr)


def test_hlc_beats_clock_skew_and_skips_redundant_writes(tmp_path, monkeypatch) -> None:
    node = make_node(tmp_path, "n1", "master")
    state_file = node.home / "mesh-config-sync.json"
    digests = mesh_config_sync.local_digests(config_path=node.cfg_path, home=node.home, node_id="n1")
    assert set(digests) == {"custom_providers", "ignore_list", "cards"}
    assert state_file.stat().st_mode & 0o777 == 0o600

    cfg_before, st_before = node.cfg_path.stat(), state_file.read_bytes()
    again = mesh_config_sync.local_digests(config_path=node.cfg_path, home=node.home, node_id="n1")
    assert again == digests
    assert state_file.read_bytes() == st_before
    assert node.cfg_path.stat().st_ino == cfg_before.st_ino

    ts0 = digests["cards"]["ts"]
    edit_cards(node, "edited")
    with monkeypatch.context() as m:
        m.setattr(time, "time", lambda: ts0 / 1000.0 - 50)
        bumped = mesh_config_sync.local_digests(config_path=node.cfg_path, home=node.home, node_id="n1")
    assert bumped["cards"]["ts"] == ts0 + 1
    assert bumped["cards"]["fp"] != digests["cards"]["fp"]


def test_hlc_tiebreak_converges_without_stall(tmp_path, monkeypatch) -> None:
    topo = [{"node_id": "node-a", "url": "http://node-a"}, {"node_id": "node-b", "url": "http://node-b"}]
    a = make_node(tmp_path, "node-a", "master", topo)
    b = make_node(tmp_path, "node-b", "peer", topo)
    by_url = {"http://node-a": a, "http://node-b": b}
    monkeypatch.setattr(mesh_config_sync, "_post_sync",
                        lambda url, payload, token: mesh_config_sync.apply_incoming_sync(
                            payload, config_path=by_url[url.rstrip("/")].cfg_path,
                            home=by_url[url.rstrip("/")].home, manager=by_url[url.rstrip("/")].mgr))
    edit_cards(a, "from-a")
    edit_cards(b, "from-b")
    da = mesh_config_sync.local_digests(config_path=a.cfg_path, home=a.home, node_id="node-a")
    db = mesh_config_sync.local_digests(config_path=b.cfg_path, home=b.home, node_id="node-b")
    for node, dig, origin in ((a, da, "node-a"), (b, db, "node-b")):
        st = json.loads((node.home / "mesh-config-sync.json").read_text())
        for sec in st:
            st[sec] = {"ts": 5000, "origin": origin, "fp": dig[sec]["fp"]}
        (node.home / "mesh-config-sync.json").write_text(json.dumps(st))

    res = mesh_config_sync.sync_with_mesh_now(config_path=a.cfg_path, home=a.home, manager=a.mgr)
    assert res["ok"] and res["synced_nodes"] == 1
    assert res["applied"] == ["cards"]
    assert json.loads(a.cfg_path.read_text())["mode_routes"] == json.loads(b.cfg_path.read_text())["mode_routes"]
    assert "from-b" in a.cfg_path.read_text()

    a_stat, b_stat = a.cfg_path.stat(), b.cfg_path.stat()
    res2 = mesh_config_sync.sync_with_mesh_now(config_path=a.cfg_path, home=a.home, manager=a.mgr)
    assert res2["applied"] == [] and res2["pushed"] == []
    assert a.cfg_path.stat().st_ino == a_stat.st_ino and b.cfg_path.stat().st_ino == b_stat.st_ino


def test_preserves_per_node_models_and_secret_removal(mesh) -> None:
    master, pa, pb = mesh.nodes["master"], mesh.nodes["peer-a"], mesh.nodes["peer-b"]
    time.sleep(0.02)
    edit_providers(pa, "p2", API_KEY)
    sync(pa, bump=("custom_providers",))
    assert {p["id"]: p["models"] for p in node_view(pa)["providers"]} == {"p1": ["m1", "m2"], "p2": ["x1", "x2"]}

    cfg = json.loads(master.cfg_path.read_text())
    for p in cfg["custom_providers"]:
        if p["id"] == "p2":
            p["models"], p["name"] = ["master-local"], "Renamed"
    master.cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    sync(master, bump=("custom_providers",))
    for n, models in ((master, ["master-local"]), (pa, ["x1", "x2"]), (pb, ["x1", "x2"])):
        by_id = {p["id"]: p for p in node_view(n)["providers"]}
        assert by_id["p2"]["models"] == models
        assert by_id["p2"]["name"] == "Renamed"

    cfg = json.loads(pa.cfg_path.read_text())
    cfg["custom_providers"] = [p for p in cfg["custom_providers"] if p["id"] != "p2"]
    pa.cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    sec = json.loads((pa.home / "provider-secrets.json").read_text())
    sec["providers"].pop("p2", None)
    (pa.home / "provider-secrets.json").write_text(json.dumps(sec), encoding="utf-8")
    sync(pa, bump=("custom_providers",))
    for n in (master, pb):
        assert [p["id"] for p in node_view(n)["providers"]] == ["p1"]
        assert "p2" not in node_view(n)["keys"]


def test_config_sync_endpoints_require_mesh_auth(tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    cfg_path = tmp_path / "santawork.json"
    cfg_path.write_text(json.dumps(BASE_CFG), encoding="utf-8")
    (home / "mesh.json").write_text(json.dumps({"node_id": "master", "role": "master",
                                                "mesh_secret": SECRET, "peers": []}), encoding="utf-8")
    monkeypatch.setenv("SANTAWORK_HOME", str(home))
    monkeypatch.setenv("SANTAWORK_CONFIG", str(cfg_path))
    m = mesh_manager.MeshManager(home=home)

    code, _ = svc_mesh.handle_api("POST", "config-sync", {}, {"sections": {}}, headers={}, manager=m)
    assert code == 401
    code, res = svc_mesh.handle_api("POST", "config-sync", {}, {"sections": {}},
                                    headers={"Authorization": "Bearer " + SECRET}, manager=m)
    assert code == 200 and res["ok"] is True and res["applied"] == []
    code, res = svc_mesh.handle_api("POST", "config-sync-now", {}, {}, manager=m)
    assert code == 200 and res["ok"] is True and res["role"] == "master" and res["synced_nodes"] == 0
    assert m.ping()["config_digests"].keys() >= {"custom_providers", "ignore_list", "cards"}


def test_heartbeat_triggers_sync_on_digest_drift(tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "mesh.json").write_text(json.dumps({"node_id": "peer-a", "role": "peer", "mesh_secret": SECRET,
                                                "master_node_id": "master", "master_url": "http://master:1",
                                                "peers": []}), encoding="utf-8")
    monkeypatch.setenv("SANTAWORK_HOME", str(home))
    m = mesh_manager.MeshManager(home=home)
    remote = {"config_digests": {"cards": {"ts": 1, "origin": "master", "fp": "aaa"}}}
    monkeypatch.setattr(mesh_manager, "_request", lambda *a, **k: (200, {"node_id": "master", **remote}))
    monkeypatch.setattr(mesh_config_sync, "local_digests",
                        lambda **k: {"cards": {"ts": 2, "origin": "peer-a", "fp": "bbb"}})
    calls: list = []
    monkeypatch.setattr(mesh_config_sync, "sync_with_mesh_now", lambda **k: calls.append(k) or {"ok": True})

    m.heartbeat_once()
    assert len(calls) == 1 and calls[0]["manager"] is m
    remote["config_digests"] = {"cards": {"ts": 2, "origin": "peer-a", "fp": "bbb"}}
    m.heartbeat_once()
    assert len(calls) == 1


def _reload_setup(tmp_path, monkeypatch, ignored=("m2", "gone")):
    cfg_path = tmp_path / "santawork.json"
    cfg = json.loads(json.dumps(BASE_CFG))
    cfg["custom_providers"][0]["ignored_models"] = list(ignored)
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    (tmp_path / "home").mkdir(exist_ok=True)
    monkeypatch.setenv("SANTAWORK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("SANTAWORK_CONFIG", str(cfg_path))
    return cfg_path


def test_reload_provider_models_updates_and_prunes(tmp_path, monkeypatch) -> None:
    cfg_path = _reload_setup(tmp_path, monkeypatch)
    monkeypatch.setattr(provider_gateway, "_discover",
                        lambda p, d, s: {"ok": True, "models": ["m1", "m2"], "http_status": 200})
    changed: list = []
    monkeypatch.setattr(mesh_config_sync, "trigger_sync_async", lambda **kw: changed.append(kw))
    res = provider_gateway.reload_provider_models(cfg_path, on_change=lambda: changed.append("on_change"))
    assert res == {"ok": True, "reloaded": ["p1"], "pruned_ignored": {"p1": ["gone"]}}
    cfg = json.loads(cfg_path.read_text())
    assert cfg["custom_providers"][0]["models"] == ["m1", "m2"]
    assert cfg["custom_providers"][0]["ignored_models"] == ["m2"]
    assert "on_change" in changed
    assert {"config_path": cfg_path, "bump_sections": ("ignore_list",)} in changed


def test_reload_provider_models_keeps_state_on_upstream_failure(tmp_path, monkeypatch) -> None:
    cfg_path = _reload_setup(tmp_path, monkeypatch)
    before = cfg_path.read_bytes()

    def boom(p, d, s):
        raise urllib.error.URLError("down")

    monkeypatch.setattr(provider_gateway, "_discover", boom)
    res = provider_gateway.reload_provider_models(cfg_path)
    assert res == {"ok": True, "reloaded": [], "pruned_ignored": {}}
    assert cfg_path.read_bytes() == before

    monkeypatch.setattr(provider_gateway, "_discover", lambda p, d, s: {"ok": True, "models": []})
    res = provider_gateway.reload_provider_models(cfg_path)
    assert res["reloaded"] == []
    assert cfg_path.read_bytes() == before

    monkeypatch.setattr(provider_gateway, "_discover", lambda p, d, s: {"ok": False, "models": ["m9"]})
    res = provider_gateway.reload_provider_models(cfg_path)
    assert res["reloaded"] == []
    assert cfg_path.read_bytes() == before


def test_discover_models_save_prunes_stale_ignored(tmp_path, monkeypatch) -> None:
    cfg_path = _reload_setup(tmp_path, monkeypatch)
    triggers: list = []
    monkeypatch.setattr(mesh_config_sync, "trigger_sync_async", lambda **kw: triggers.append(kw))
    monkeypatch.setattr(provider_gateway, "_discover",
                        lambda p, d, s: {"ok": True, "models": ["m1", "m2", "m3"], "http_status": 200})
    code, res = provider_gateway.handle(cfg_path, "discover-models",
                                        {"id": "p1", "save": True, "keep_manual": True})
    assert code == 200
    assert res["pruned_ignored"] == ["gone"]
    cfg = json.loads(cfg_path.read_text())
    assert cfg["custom_providers"][0]["models"] == ["m1", "m2", "m3"]
    assert cfg["custom_providers"][0]["ignored_models"] == ["m2"]
    assert triggers == [{"config_path": cfg_path, "bump_sections": ("ignore_list",)}]


def test_discover_models_error_leaves_state(tmp_path, monkeypatch) -> None:
    cfg_path = _reload_setup(tmp_path, monkeypatch)
    before = cfg_path.read_bytes()

    def boom(p, d, s):
        raise urllib.error.URLError("down")

    monkeypatch.setattr(provider_gateway, "_discover", boom)
    code, res = provider_gateway.handle(cfg_path, "discover-models", {"id": "p1", "save": True})
    assert code == 502 and res["ok"] is False
    assert cfg_path.read_bytes() == before


def test_provider_mutations_trigger_mesh_sync(tmp_path, monkeypatch) -> None:
    cfg_path = _reload_setup(tmp_path, monkeypatch, ignored=())
    cfg = json.loads(cfg_path.read_text())
    cfg["mode_routes"]["pinned"]["cards"][0]["models"].append({"provider": "p1", "model": "m2"})
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    triggers: list = []
    reloads: list = []
    monkeypatch.setattr(mesh_config_sync, "trigger_sync_async", lambda **kw: triggers.append(kw))
    monkeypatch.setattr(provider_gateway, "trigger_auto_reload_async",
                        lambda *a, **kw: reloads.append((a, kw)))

    code, res = provider_gateway.handle(cfg_path, "set-ignored", {"id": "p1", "model": "m1", "ignored": True})
    assert code == 200
    assert triggers[-1]["bump_sections"] == ("ignore_list", "cards")

    code, res = provider_gateway.handle(cfg_path, "save",
                                        {"id": "pnew", "name": "New", "enabled": True,
                                         "api_format": "openai-completions",
                                         "base_url": "http://up-new.example/v1", "models": []})
    assert code == 200 and res["created"] is True
    assert triggers[-1]["bump_sections"] == ("custom_providers", "ignore_list")
    assert reloads and reloads[-1][1].get("provider_id") == "pnew"

    code, res = provider_gateway.handle(cfg_path, "delete", {"id": "p1"})
    assert code == 200
    assert triggers[-1]["bump_sections"] == ("custom_providers", "cards")


def test_prune_stale_ignored_models_helper() -> None:
    kept, pruned = provider_gateway.prune_stale_ignored_models(["m1", "m2"], ["m2", "gone", "m1"])
    assert kept == ["m2", "m1"] and pruned == ["gone"]
    kept, pruned = provider_gateway.prune_stale_ignored_models([], ["x"])
    assert kept == [] and pruned == ["x"]


def test_sync_with_mesh_now_isolates_explicit_home_from_singleton(tmp_path, monkeypatch) -> None:
    singleton_home = tmp_path / "singleton"
    singleton_home.mkdir()
    (singleton_home / "mesh.json").write_text(
        json.dumps({"node_id": "real", "role": "peer", "mesh_secret": SECRET,
                    "master_node_id": "studio", "master_url": "http://127.0.0.1:9",
                    "peers": [{"node_id": "studio", "url": "http://127.0.0.1:9", "role": "master"}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(svc_mesh, "_manager", mesh_manager.MeshManager(home=singleton_home))
    isolated_home = tmp_path / "isolated"
    isolated_home.mkdir()
    cfg_path = tmp_path / "santawork.json"
    cfg_path.write_text(json.dumps(BASE_CFG), encoding="utf-8")
    posted: list = []
    monkeypatch.setattr(mesh_config_sync, "_post_sync", lambda *a, **k: posted.append(a) or {"ok": True})
    res = mesh_config_sync.sync_with_mesh_now(config_path=cfg_path, home=isolated_home)
    assert res["role"] == "standalone" and posted == []

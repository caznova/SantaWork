"""Default gateway CLI is a pool-editor setting, never a pool entry provider."""
from __future__ import annotations

from http.client import HTTPConnection
import importlib.util
import json
import re
import threading
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
POOLS = {"fast": [{"provider": "a", "model": "glm-5.3-flash"}]}
POLICY = {"step_timeout_seconds": 321, "cli_concurrency": {"agy": 2}}


@pytest.fixture
def srv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.setenv("HOME", str(tmp_path))
    spec = importlib.util.spec_from_file_location("dashboard_default_cli", ROOT / "dashboard/server.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(mod, "POOL_HISTORY_PATH", tmp_path / "history.jsonl")
    monkeypatch.setattr(mod, "_refresh_next_fast", lambda: None)
    monkeypatch.setattr(mod, "_trigger_mesh_sync", lambda _: None)
    mod.CONFIG_PATH.write_text(json.dumps({"engine_policy": POLICY,
        "mode_routes": {"fast": {"rotation": POOLS["fast"]}}}))
    return mod


@pytest.fixture
def http(srv: ModuleType) -> Iterator[HTTPConnection]:
    with srv._ThreadedServer(("127.0.0.1", 0), srv.SantaDashboardHandler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        conn = HTTPConnection(*server.server_address, timeout=10)
        try:
            yield conn
        finally:
            conn.close()
            server.shutdown()
            thread.join()


def _post(conn: HTTPConnection, base_hash: str, cli: object) -> tuple[int, dict]:
    conn.request("POST", "/api/pools/save", json.dumps({**POOLS, "base_hash": base_hash, "default_cli": cli}),
                 {"Content-Type": "application/json"})
    resp = conn.getresponse()
    return resp.status, json.loads(resp.read())


def test_read_defaults_to_maki(srv: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(srv, "_cli_path", lambda name, cfg=None: "/bin/claude" if name == "claude" else None)
    config = srv.read_pool_config()
    assert config["default_cli"] == "maki"
    assert config["claude_found"] is True and config["pi_found"] is False and config["maki_found"] is False


@pytest.mark.parametrize("route", [False, True], ids=["write", "http"])
def test_save_pi_and_reject_stale_hash(srv: ModuleType, http: HTTPConnection, route: bool) -> None:
    base = srv.read_pool_config()["hash"]

    def save(cli: str) -> tuple[int, dict]:
        return _post(http, base, cli) if route else srv.write_pools(POOLS, base, "save", default_cli=cli)

    status, result = save("pi")
    assert status == 200, result
    assert json.loads(srv.CONFIG_PATH.read_text())["engine_policy"] == {**POLICY, "default_cli": "pi"}
    assert srv.read_pool_config()["default_cli"] == "pi"
    line = "default_cli: maki -> pi"
    assert line in result["changes"] and line in srv.pool_history()[0]["changes"]
    before = srv.CONFIG_PATH.read_bytes(), srv.pool_history()
    assert save("maki")[0] == 409
    assert (srv.CONFIG_PATH.read_bytes(), srv.pool_history()) == before


def test_claude_models_survive_harness_switch(srv: ModuleType) -> None:
    entry = {"provider": "a", "model": "vercel/anthropic/claude-test"}
    pools = {"fast": [entry]}
    pinned = {"cards": [{"names": [{"name": "review"}], "models": [entry]}]}
    for cli in ("pi", "maki"):
        code, result = srv.write_pools(pools, srv.read_pool_config()["hash"], "save", pinned=pinned, default_cli=cli)
        assert code == 200, result
        config = srv.read_pool_config()
        assert config["default_cli"] == cli
        assert config["fast"] == pools["fast"]
        assert config["pinned"]["cards"][0]["models"] == [entry]

def test_legacy_save_preserves_pi(srv: ModuleType) -> None:
    cfg = json.loads(srv.CONFIG_PATH.read_text())
    cfg["engine_policy"]["default_cli"] = "pi"
    srv.CONFIG_PATH.write_text(json.dumps(cfg))
    assert srv.write_pools(POOLS, srv.read_pool_config()["hash"], "save")[0] == 200
    assert json.loads(srv.CONFIG_PATH.read_text())["engine_policy"] == cfg["engine_policy"]


def test_legacy_save_preserves_maki(srv: ModuleType) -> None:
    cfg = json.loads(srv.CONFIG_PATH.read_text())
    cfg["engine_policy"]["default_cli"] = "maki"
    srv.CONFIG_PATH.write_text(json.dumps(cfg))
    assert srv.read_pool_config()["default_cli"] == "maki"
    assert srv.write_pools(POOLS, srv.read_pool_config()["hash"], "save")[0] == 200
    assert json.loads(srv.CONFIG_PATH.read_text())["engine_policy"] == cfg["engine_policy"]
    assert srv.cli_usable("cc/claude-opus-5-5", "a", "maki") is True


def test_task_cli_distinguishes_maki_from_claude(srv: ModuleType, tmp_path: Path) -> None:
    maki_log = tmp_path / "maki.log"
    maki_log.write_text('{"type":"system","subtype":"init","tools":["index","bash","read"]}\n')
    claude_log = tmp_path / "claude.log"
    claude_log.write_text('{"type":"system","subtype":"init","tools":["Task","Bash","Read"]}\n')
    assert srv._task_cli({"log_file": str(maki_log)}, "claude") == "maki"
    assert srv._task_cli({"log_file": str(claude_log)}, "maki") == "claude"


@pytest.mark.parametrize("cli", ["claude", "codex", 123, ""])
def test_invalid_save_rejected(srv: ModuleType, http: HTTPConnection, cli: object) -> None:
    before = srv.CONFIG_PATH.read_bytes()
    status, result = _post(http, srv.read_pool_config()["hash"], cli)
    assert status == 400, result
    assert 'default_cli must be "pi" or "maki"' in result["errors"]
    assert srv.CONFIG_PATH.read_bytes() == before
    assert not srv.pool_history()


def test_pool_entries_preserve_provider_slugs(srv: ModuleType) -> None:
    entry = {"provider": "custom-pi", "model": "glm-5.3-flash"}
    pools, errors = srv.validate_pools({"fast": [entry]})
    assert not errors
    assert pools["fast"][0]["provider"] == "custom-pi"
    pinned, errors = srv.validate_pinned_cards({"cards": [{"models": [entry]}]})
    assert not errors
    assert pinned["cards"][0]["models"][0]["provider"] == "custom-pi"


def test_editors_submit_cli_without_changing_worker_providers(srv: ModuleType) -> None:
    assert srv.WORKER_CLIS == ("agy", "muse", "claude", "codex")
    v2 = (ROOT / "dashboard/v2/static/tabs/pool.js").read_text()
    assert re.search(r'WORKER_CLIS\s*=\s*new Set\(\["agy",\s*"muse",\s*"claude",\s*"codex"\]\)', v2)
    assert "(gateway a)" not in v2.lower()
    assert re.search(r'''["']/api/pools/save["'],\s*\{[^}]*\bdefault_cli:\s*[^,}]*[Dd]raft''', v2)

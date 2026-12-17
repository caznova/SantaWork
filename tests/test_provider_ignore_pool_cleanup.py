"""Tests for custom provider model ignore warning dialog + automatic pool removal."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
DASH = ROOT / "dashboard"
STATIC = DASH / "v2" / "static"
if str(DASH) not in sys.path:
    sys.path.insert(0, str(DASH))

import provider_gateway  # noqa: E402
from test_dashboard_v2_memory import DOM_JS  # noqa: E402

_tmp_home = TemporaryDirectory()
with patch.dict(os.environ, {"SANTAWORK_HOME": _tmp_home.name}):
    spec = importlib.util.spec_from_file_location("dashboard_server_provider_ignore", DASH / "server.py")
    srv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srv)


def _seed_config(cfg_path: Path) -> None:
    cfg = {
        "project_name": "SantaWork",
        "custom_providers": [
            {
                "id": "a",
                "name": "9router",
                "enabled": True,
                "api_format": "auto",
                "base_url": "http://127.0.0.1:20128/v1",
                "models": ["glm/glm-5.4", "cx/gpt-6.3-astra[1m]", "xmtp/mimo-v2.6-flash"],
                "ignored_models": [],
            },
            {
                "id": "openrouter",
                "name": "OpenRouter",
                "enabled": True,
                "api_format": "openai-completions",
                "base_url": "https://openrouter.ai/api/v1",
                "models": ["glm/glm-5.4", "deepseek/deepseek-r1"],
                "ignored_models": [],
            },
        ],
        "mode_routes": {
            "enabled": ["fast", "pinned"],
            "fast": {
                "effort": "medium",
                "rotation": [
                    {"provider": "a", "model": "glm/glm-5.4"},
                ],
            },
            "pinned": {
                "jev": True,
                "default_job": "coding",
                "default_boss": "engineering",
                "cards": [
                    {
                        "title": "engineering",
                        "names": [{"name": "coding"}],
                        "models": [
                            {"provider": "a", "model": "glm/glm-5.4"},
                            {"provider": "a", "model": "cx/gpt-6.3-astra[1m]"},
                            {"provider": "openrouter", "model": "glm/glm-5.4"},
                            {"provider": "agy", "model": "gemini-4-neon"},
                        ],
                    },
                    {
                        "title": "quick-check",
                        "names": [{"name": "triage"}],
                        "models": [
                            {"provider": "openrouter", "model": "deepseek/deepseek-r1"},
                        ],
                    },
                ],
            },
        },
    }
    cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")


def test_backend_ignore_dry_run_and_auto_pool_removal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / ".santawork"
    home.mkdir()
    cfg_path = tmp_path / "santawork.json"
    _seed_config(cfg_path)
    monkeypatch.setenv("SANTAWORK_HOME", str(home))
    monkeypatch.setenv("SANTAWORK_CONFIG", str(cfg_path))

    # 1. list_providers reports exact pool_usage per provider without mixing identical model names across providers
    listed = provider_gateway.list_providers(cfg_path)
    by_id = {p["id"]: p for p in listed["providers"]}
    assert by_id["a"]["pool_usage"] == {
        "glm/glm-5.4": ["Fast pool", "Pinned · engineering"],
        "cx/gpt-6.3-astra[1m]": ["Pinned · engineering"],
    }
    assert by_id["openrouter"]["pool_usage"] == {
        "glm/glm-5.4": ["Pinned · engineering"],
        "deepseek/deepseek-r1": ["Pinned · quick-check"],
    }

    # 2. dry_run previews newly_ignored + removed_from_pools without touching disk
    before_bytes = cfg_path.read_bytes()
    code, preview = provider_gateway.handle(
        cfg_path,
        "set-ignored",
        {"id": "a", "model": "glm/glm-5.4", "ignored": True, "dry_run": True},
    )
    assert code == 200 and preview["dry_run"] is True
    assert preview["newly_ignored"] == ["glm/glm-5.4"]
    assert [r["label"] for r in preview["removed_from_pools"]] == ["Fast pool", "Pinned · engineering"]
    assert preview["removed_from_pools"][0]["emptied"] is True
    assert preview["removed_from_pools"][1]["emptied"] is False
    assert cfg_path.read_bytes() == before_bytes

    # 3. Live set-ignored removes only provider 'a' glm/glm-5.4 from fast & engineering,
    #    disables fast mode because fast became empty, and leaves openrouter/glm/glm-5.4 + agy intact
    code, res = provider_gateway.handle(
        cfg_path,
        "set-ignored",
        {"id": "a", "model": "glm/glm-5.4", "ignored": True},
    )
    assert code == 200
    assert res["provider"]["ignored_models"] == ["glm/glm-5.4"]
    assert res["provider"]["pool_usage"] == {"cx/gpt-6.3-astra[1m]": ["Pinned · engineering"]}
    assert "fast: - a/glm/glm-5.4" in res["pool_changes"]
    assert "pinned/engineering: - a/glm/glm-5.4" in res["pool_changes"]
    assert "modes: enabled fast, pinned -> pinned" in res["pool_changes"]

    saved_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved_cfg["mode_routes"]["fast"]["rotation"] == []
    assert saved_cfg["mode_routes"]["enabled"] == ["pinned"]
    eng_models = saved_cfg["mode_routes"]["pinned"]["cards"][0]["models"]
    assert eng_models == [
        {"provider": "a", "model": "cx/gpt-6.3-astra[1m]"},
        {"provider": "openrouter", "model": "glm/glm-5.4"},
        {"provider": "agy", "model": "gemini-4-neon"},
    ]

    # 4. Save endpoint with ignored_models also removes ignored models from pools
    code, res2 = provider_gateway.handle(
        cfg_path,
        "save",
        {
            "id": "openrouter",
            "name": "OpenRouter",
            "enabled": True,
            "api_format": "openai-completions",
            "base_url": "https://openrouter.ai/api/v1",
            "models": ["glm/glm-5.4", "deepseek/deepseek-r1"],
            "ignored_models": ["deepseek/deepseek-r1"],
        },
    )
    assert code == 200
    assert [r["label"] for r in res2["removed_from_pools"]] == ["Pinned · quick-check"]
    saved_cfg2 = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved_cfg2["mode_routes"]["pinned"]["cards"][1]["models"] == []


def test_http_server_set_ignored_logs_pool_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import http.server
    import threading
    import urllib.request

    home = tmp_path / ".santawork"
    home.mkdir()
    cfg_path = tmp_path / "santawork.json"
    hist_path = home / "pool-changes.jsonl"
    _seed_config(cfg_path)
    monkeypatch.setenv("SANTAWORK_HOME", str(home))
    monkeypatch.setenv("SANTAWORK_CONFIG", str(cfg_path))
    monkeypatch.setattr(srv, "CONFIG_PATH", cfg_path)
    monkeypatch.setattr(srv, "POOL_HISTORY_PATH", hist_path)
    monkeypatch.setattr(srv, "_refresh_next_fast", lambda: None)
    monkeypatch.setattr(srv, "cli_catalog", lambda: ([], []))
    syncs = []
    monkeypatch.setattr(provider_gateway.mesh_config_sync, "trigger_sync_async",
                        lambda **kw: syncs.append(kw["bump_sections"]))

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), srv.SantaDashboardHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        def post_json(path: str, payload: dict) -> dict:
            req = urllib.request.Request(
                base + path,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "Origin": base},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                return json.loads(resp.read().decode("utf-8"))

        assert any(m["model"] == "cx/gpt-6.3-astra[1m]" for m in srv.model_catalog()["swarm"])
        dry = post_json("/api/providers/set-ignored", {"id": "a", "model": "cx/gpt-6.3-astra[1m]", "ignored": True, "dry_run": True})
        assert dry["dry_run"] is True
        assert not hist_path.exists() and syncs == []

        live = post_json("/api/providers/set-ignored", {"id": "a", "model": "cx/gpt-6.3-astra[1m]", "ignored": True})
        assert live["status"] == "ok"
        assert all(m["model"] != "cx/gpt-6.3-astra[1m]" for m in srv.model_catalog()["swarm"])
        assert [r["label"] for r in live["removed_from_pools"]] == ["Pinned · engineering"]
        entries = [json.loads(line) for line in hist_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert len(entries) == 1
        assert entries[0]["action"] == "provider-ignore"
        assert entries[0]["changes"] == ["pinned/engineering: - a/cx/gpt-6.3-astra[1m]"]
        assert syncs == [("ignore_list", "cards")]

        monkeypatch.setattr(provider_gateway, "_discover", lambda *_: {"ok": True, "models": ["new-model"]})
        assert post_json("/api/providers/reload", {"id": "a"})["reloaded"] == ["a"]
        assert any(m["model"] == "new-model" for m in srv.model_catalog()["swarm"])
        assert syncs[-1] == ("ignore_list",)
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.skipif(shutil.which("node") is None, reason="node unavailable")
def test_ui_providers_warns_before_ignore_and_syncs_pool_draft() -> None:
    script = DOM_JS + r"""
const assert = require('node:assert/strict');
const addReplace = (n) => {
  n.replaceChildren = function (...items) { this.textContent = ''; this.append(...items); };
  n.setCustomValidity = () => {};
  n.reportValidity = () => true;
  return n;
};
for (const el of ids.values()) addReplace(el);
const origCreate = document.createElement;
document.createElement = (tag) => addReplace(origCreate(tag));
vm.runInThisContext(fs.readFileSync(process.env.APPJS_PATH, 'utf8'));
globalThis.V2 = window.V2;
vm.runInThisContext(fs.readFileSync(process.env.POOLJS_PATH, 'utf8'));
vm.runInThisContext(fs.readFileSync(process.env.PROVIDERSJS_PATH, 'utf8'));

const poolSpec = V2.tab('pool');
const provSpec = V2.tab('providers');
const root = ids.get('page');
const overlays = ids.get('overlays');
const toasts = [];
const ctx = {
  params: {},
  actions: ids.get('page-actions'),
  setFreshness() {},
  announce() {},
  setParams(patch) { Object.assign(this.params, patch); },
  toast(msg) { toasts.push(msg); },
  confirm: V2.confirm,
  poll() { return { stop() {} }; },
};
const click = (node) => node.dispatchEvent({ type: 'click' });
const tick = () => new Promise((done) => setImmediate(done));
const flush = async (n = 6) => { for (let i = 0; i < n; i++) await tick(); };

let currentHash = 'h1';
const state = {
  provider: {
    id: 'a',
    name: '9router',
    enabled: true,
    api_format: 'auto',
    base_url: 'http://127.0.0.1:20128/v1',
    models: ['glm/glm-5.4', 'xmtp/mimo-v2.6-flash'],
    ignored_models: [],
    active_models: ['glm/glm-5.4', 'xmtp/mimo-v2.6-flash'],
    pool_usage: { 'glm/glm-5.4': ['Fast pool', 'Pinned · engineering'] },
    has_api_key: true,
    api_key_masked: 'sk-…1234',
  },
  fast: [{ provider: 'a', model: 'glm/glm-5.4' }, { provider: 'agy', model: 'gemini-4-hydrogen' }],
  cards: [{
    title: 'engineering',
    names: [{ name: 'coding' }],
    models: [{ provider: 'a', model: 'glm/glm-5.4' }, { provider: 'agy', model: 'gemini-4-neon' }],
  }],
};
const postCalls = [];

V2.api.get = async (path) => {
  if (path === '/api/pools/config') {
    return {
      hash: currentHash,
      fast: state.fast,
      fast_effort: 'medium',
      default_cli: 'maki',
      enabled: ['fast', 'pinned'],
      pinned: { jev: true, default_job: 'coding', default_boss: 'engineering', cards: state.cards },
      history: [],
      cooldowns: {},
    };
  }
  if (path === '/api/models/catalog') {
    return { swarm: [], claude: [], clis: [], cli_errors: [], error: null };
  }
  if (path === '/api/providers') {
    return { providers: [JSON.parse(JSON.stringify(state.provider))], gateway: { enabled: true } };
  }
  return {};
};

V2.api.post = async (path, body) => {
  postCalls.push({ path, body: JSON.parse(JSON.stringify(body)) });
  if (path === '/api/providers/set-ignored') {
    const prevSet = new Set(state.provider.ignored_models);
    let nextIgnored;
    if ('ignored_models' in body) nextIgnored = [...body.ignored_models];
    else {
      const s = new Set(state.provider.ignored_models);
      if (body.ignored) s.add(body.model); else s.delete(body.model);
      nextIgnored = [...s];
    }
    const newly = nextIgnored.filter((m) => !prevSet.has(m));
    const dropSet = new Set(nextIgnored);
    const removed = [];
    if (state.fast.some((e) => e.provider === 'a' && dropSet.has(e.model))) {
      for (const e of state.fast) {
        if (e.provider === 'a' && dropSet.has(e.model)) {
          removed.push({ model: e.model, pool: 'fast', card: null, label: 'Fast pool', emptied: false });
        }
      }
    }
    for (const c of state.cards) {
      for (const e of c.models) {
        if (e.provider === 'a' && dropSet.has(e.model)) {
          removed.push({ model: e.model, pool: 'pinned', card: c.title, label: 'Pinned · ' + c.title, emptied: false });
        }
      }
    }
    if (body.dry_run) {
      return {
        status: 'ok',
        dry_run: true,
        newly_ignored: newly,
        removed_from_pools: removed,
        pool_changes: [],
        provider: JSON.parse(JSON.stringify(state.provider)),
      };
    }
    const prevHash = currentHash;
    currentHash = 'h2';
    state.provider.ignored_models = nextIgnored;
    state.provider.active_models = state.provider.models.filter((m) => !dropSet.has(m));
    state.fast = state.fast.filter((e) => !(e.provider === 'a' && dropSet.has(e.model)));
    for (const c of state.cards) {
      c.models = c.models.filter((e) => !(e.provider === 'a' && dropSet.has(e.model)));
    }
    state.provider.pool_usage = {};
    return {
      status: 'ok',
      newly_ignored: newly,
      removed_from_pools: removed,
      pool_changes: ['fast: - a/glm/glm-5.4', 'pinned/engineering: - a/glm/glm-5.4'],
      prev_config_hash: prevHash,
      config_hash: currentHash,
      provider: JSON.parse(JSON.stringify(state.provider)),
    };
  }
  return { status: 'ok' };
};

(async () => {
  // Prime pool tab first so saved/draft are cached in pool.js
  poolSpec.mount(root, ctx);
  await new Promise((r) => setTimeout(r, 20));
  poolSpec.unmount();

  // Mount providers tab (auto-selects single provider 'a')
  root.textContent = '';
  provSpec.mount(root, ctx);
  await flush();

  // Verify pool usage chip is shown on glm/glm-5.4
  const chips = root.querySelectorAll('.chip').map((n) => n.textContent);
  assert.ok(chips.includes('In 2 pools'), 'Expected pool usage chip on pooled model, got: ' + JSON.stringify(chips));

  const findToggle = (label) => root.querySelectorAll('button').find((b) => b.getAttribute('aria-label') === label);

  // 1. Click Ignore on pooled model -> warning dialog opens BEFORE real apply; Cancel aborts
  click(findToggle('Ignore glm/glm-5.4'));
  await flush();
  assert.equal(postCalls.length, 1);
  assert.equal(postCalls[0].body.dry_run, true);
  let dlgTitle = overlays.querySelector('.v2-dialog-title');
  let dlgBody = overlays.querySelector('.v2-dialog-body');
  assert.ok(dlgTitle && dlgTitle.textContent.includes('glm/glm-5.4'), 'Expected ignore confirmation dialog');
  assert.ok(dlgBody.textContent.includes('Fast pool') && dlgBody.textContent.includes('Pinned · engineering'));
  // Click Cancel
  const cancelBtn = overlays.querySelectorAll('button').find((b) => b.textContent === 'Cancel');
  click(cancelBtn);
  await flush();
  assert.equal(postCalls.length, 1, 'Cancel must not send live set-ignored');
  assert.deepEqual(state.provider.ignored_models, []);

  // 2. Click Ignore on pooled model again and Confirm -> removes from pools & updates UI
  click(findToggle('Ignore glm/glm-5.4'));
  await flush();
  const confirmBtn = overlays.querySelectorAll('button').find((b) => b.textContent === 'Ignore & remove from pools');
  assert.ok(confirmBtn, 'Expected Ignore & remove from pools button');
  click(confirmBtn);
  await flush();
  assert.equal(postCalls.length, 3);
  assert.equal(postCalls[2].body.dry_run, undefined);
  assert.deepEqual(state.provider.ignored_models, ['glm/glm-5.4']);
  assert.deepEqual(state.fast.map((e) => e.model), ['gemini-4-hydrogen']);
  assert.deepEqual(state.cards[0].models.map((e) => e.model), ['gemini-4-neon']);
  assert.ok(findToggle('Include glm/glm-5.4'), 'Button should flip to Include after ignoring');
  assert.ok(toasts.some((t) => t.includes('glm/glm-5.4') && t.includes('Fast pool')));

  // 3. Click Ignore on non-pooled model -> STILL warns before ignoring
  click(findToggle('Ignore xmtp/mimo-v2.6-flash'));
  await flush();
  dlgTitle = overlays.querySelector('.v2-dialog-title');
  assert.ok(dlgTitle && dlgTitle.textContent.includes('xmtp/mimo-v2.6-flash'), 'Non-pooled model must also warn before ignore');
  const confirmNonPooled = overlays.querySelectorAll('button').find((b) => b.textContent === 'Ignore model');
  click(confirmNonPooled);
  await flush();
  assert.deepEqual(state.provider.ignored_models, ['glm/glm-5.4', 'xmtp/mimo-v2.6-flash']);

  // 4. Click Include -> NO warning dialog needed, re-enables immediately
  const beforeIncludeCalls = postCalls.length;
  click(findToggle('Include xmtp/mimo-v2.6-flash'));
  await flush();
  assert.equal(overlays.querySelector('.v2-dialog'), null, 'Include should not show warning dialog');
  assert.equal(postCalls.length, beforeIncludeCalls + 1);
  assert.deepEqual(state.provider.ignored_models, ['glm/glm-5.4']);
})().then(() => process.stdout.write('passed', () => process.exit(0))).catch((err) => {
  console.error(err.stack || err);
  process.exit(1);
});
"""
    env = dict(
        os.environ,
        APPJS_PATH=str(STATIC / "app.js"),
        POOLJS_PATH=str(STATIC / "tabs" / "pool.js"),
        PROVIDERSJS_PATH=str(STATIC / "tabs" / "providers.js"),
    )
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, env=env, timeout=15)
    assert proc.returncode == 0 and proc.stdout == "passed", proc.stderr or proc.stdout

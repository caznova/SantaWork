"""Network Config Sync settings + Auto-Set Pi/Maki CLI model lists: UI, plus the backend wiring they call.

Ported from SantaClaude c3246c5. The backend half is still unmerged in SantaWork (svc_settings
mesh_sync/cli_models_sync, server /api/cli-models/sync + _trigger_mesh_sync): until the backend sync lands
those two tests stay xfail(strict) so they flip to failures the moment the wiring arrives."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DASH = ROOT / "dashboard"
STATIC = DASH / "v2" / "static"
if str(DASH) not in sys.path:
    sys.path.insert(0, str(DASH))

import server as srv  # noqa: E402
import svc_settings  # noqa: E402
from test_dashboard_v2_memory import DOM_JS  # noqa: E402


def _cli_result(targets):
    targets = list(targets)
    return {"status": "ok", "targets": {t: {"ok": True, "path": f"/tmp/{t}", "models_count": 23, "providers": ["a"]} for t in targets},
            "total_models": 23, "providers": ["a"]}


@pytest.fixture
def fakes(tmp_path, monkeypatch):
    cfg_path = tmp_path / "santawork.json"
    cfg_path.write_text(json.dumps({"mode_routes": {"enabled": ["pinned"], "fast": {"rotation": []},
                                                    "pinned": {"cards": [{"title": "eng", "names": [{"name": "coding"}], "models": []}]}}}))
    monkeypatch.setenv("SANTAWORK_CONFIG", str(cfg_path))
    monkeypatch.setenv("SANTAWORK_HOME", str(tmp_path / "home"))
    calls: list = []
    mesh = types.ModuleType("mesh_config_sync")
    mesh.get_sync_overview = lambda config_path=None, manager=None: {
        "enabled": True, "custom_providers": True, "ignore_list": False, "cards": True,
        "role": "master", "node_id": "n1", "peer_count": 2, "last_sync_at": None, "last_sync_error": None}
    mesh.save_sync_settings = lambda config_path=None, body=None, manager=None: calls.append(("save", body)) or dict(body)
    mesh.sync_with_mesh_now = lambda config_path=None, home=None, manager=None, bump_sections=None: calls.append(("now",)) or {"ok": True}
    mesh.trigger_sync_async = lambda config_path=None, home=None, manager=None, bump_sections=None: calls.append(("trigger", bump_sections))
    cli = types.ModuleType("cli_model_sync")
    cli.sync_cli_models = lambda config_path=None, targets=("pi", "maki"), home=None: calls.append(("cli", list(targets))) or _cli_result(targets)
    monkeypatch.setitem(sys.modules, "mesh_config_sync", mesh)
    monkeypatch.setitem(sys.modules, "cli_model_sync", cli)
    return cfg_path, calls


BACKEND_WIP = "backend wiring not merged yet: svc_settings mesh_sync/cli_models_sync, server /api/cli-models/sync"


@pytest.mark.xfail(strict=True, reason=BACKEND_WIP)
def test_svc_settings_mesh_sync_and_cli_models(fakes, monkeypatch):
    cfg_path, calls = fakes
    code, ov = svc_settings.handle_get("overview", {})
    assert code == 200 and ov["mesh_sync"]["role"] == "master" and ov["mesh_sync"]["ignore_list"] is False

    body = {"enabled": False, "custom_providers": True, "ignore_list": True, "cards": False}
    assert svc_settings.handle_post("mesh_sync", body) == (200, {"status": "ok", "mesh_sync": body})
    assert svc_settings.handle_post("mesh_sync_now", {}) == (200, {"status": "ok", "result": {"ok": True}})
    code, res = svc_settings.handle_post("cli_models_sync", {"targets": ["pi"]})
    assert code == 200 and list(res["targets"]) == ["pi"]
    code, res = svc_settings.handle_post("cli_models_sync", {})
    assert list(res["targets"]) == ["pi", "maki"]
    assert calls == [("save", body), ("now",), ("cli", ["pi"]), ("cli", ["pi", "maki"])]

    # Sibling module absent: overview + save fall back to cfg["mesh_sync"]
    monkeypatch.setitem(sys.modules, "mesh_config_sync", None)
    code, ov = svc_settings.handle_get("overview", {})
    assert {k: ov["mesh_sync"][k] for k in svc_settings.DEFAULT_MESH_SYNC} == svc_settings.DEFAULT_MESH_SYNC
    code, res = svc_settings.handle_post("mesh_sync", {"cards": False})
    assert res["mesh_sync"] == {**svc_settings.DEFAULT_MESH_SYNC, "cards": False}
    assert json.loads(cfg_path.read_text())["mesh_sync"]["cards"] is False
    _, ov = svc_settings.handle_get("overview", {})
    assert ov["mesh_sync"]["cards"] is False and ov["mesh_sync"]["enabled"] is True


@pytest.mark.xfail(strict=True, reason=BACKEND_WIP)
def test_server_p2p_cli_endpoint_and_pool_hooks(fakes, monkeypatch):
    import http.server
    import threading
    import urllib.error
    import urllib.request

    cfg_path, calls = fakes
    monkeypatch.setattr(srv, "CONFIG_PATH", cfg_path)
    monkeypatch.setattr(srv, "POOL_HISTORY_PATH", cfg_path.parent / "hist.jsonl")
    monkeypatch.setattr(srv, "_refresh_next_fast", lambda: None)

    fake_self = types.SimpleNamespace(headers={})
    assert srv.SantaDashboardHandler._is_mesh_p2p(fake_self, "/api/mesh/config-sync") is True
    assert srv.SantaDashboardHandler._is_mesh_p2p(fake_self, "/api/mesh/other") is False

    assert srv.write_default_pinned({"default_pinned": "eng"})[0] == 200
    assert calls[-1] == ("trigger", ("cards",))
    calls.clear()
    monkeypatch.setattr(srv, "validate_pools", lambda pools, deduped: ({"fast": []}, []))
    code, resp = srv.write_pools({"fast": []}, "", "save")
    assert code == 200, resp
    assert calls == [("trigger", ("cards",))]
    calls.clear()

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), srv.SantaDashboardHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"

    def post(payload):
        req = urllib.request.Request(base + "/api/cli-models/sync", data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json", "Origin": base}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    try:
        assert post({})[1]["targets"].keys() == {"pi", "maki"}
        assert list(post({"cli": "maki"})[1]["targets"]) == ["maki"]
        assert list(post({"targets": ["pi"]})[1]["targets"]) == ["pi"]

        def bad(config_path=None, targets=(), home=None):
            raise ValueError("unknown target: zz")
        monkeypatch.setattr(sys.modules["cli_model_sync"], "sync_cli_models", bad)
        assert post({"targets": ["zz"]}) == (400, {"status": "error", "error": "unknown target: zz", "message": "unknown target: zz"})
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert calls == [("cli", ["pi", "maki"]), ("cli", ["maki"]), ("cli", ["pi"])]


# Tiny HTML parser + #id / [attr="v"] selectors on top of the shared fake DOM (settings.js renders via innerHTML).
_DOM_EXTRA = r"""
const assert = require('node:assert/strict');
const VOID = new Set(['input', 'br', 'hr', 'img']);
const unesc = (s) => s.replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&quot;/g, '"').replace(/&#39;/g, "'");
const baseMatch = simpleMatch;
simpleMatch = (n, sel) => {
  if (n.nodeType !== 1) return false;
  const m = sel.match(/^([a-z0-9]*)(?:#([\w-]+))?((?:\.[\w-]+)*)((?:\[[^\]]+\])*)$/i);
  if (!m) return false;
  if (m[2] && n.id !== m[2]) return false;
  for (const a of m[4].match(/\[[^\]]+\]/g) || []) {
    const [k, v] = a.slice(1, -1).split('=');
    if (v != null && n.getAttribute(k) !== v.replace(/^["']|["']$/g, '')) return false;
  }
  return baseMatch(n, m[1] + m[3] + m[4].replace(/=[^\]]*/g, ''));
};
function parseInto(parent, html) {
  const re = /<!--[\s\S]*?-->|<\/([a-zA-Z0-9]+)\s*>|<([a-zA-Z0-9]+)((?:\s+[^\s=>\/]+(?:\s*=\s*"[^"]*")?)*)\s*\/?>|([^<]+)/g;
  let cur = parent, m;
  while ((m = re.exec(html))) {
    if (m[1]) { if (cur !== parent) cur = cur.parentElement; }
    else if (m[2]) {
      const n = document.createElement(m[2]);
      for (const a of m[3].matchAll(/([^\s=]+)(?:\s*=\s*"([^"]*)")?/g)) {
        const v = unesc(a[2] ?? '');
        n.setAttribute(a[1], v);
        if (a[1] === 'checked') n.checked = true;
        if (a[1] === 'disabled') n.disabled = true;
        if (a[1] === 'type') n.type = v;
        if (a[1] === 'value') n.value = v;
      }
      cur.appendChild(n);
      if (!VOID.has(m[2].toLowerCase())) cur = n;
    } else if (m[4] && m[4].trim()) cur.appendChild(document.createTextNode(unesc(m[4])));
  }
}
const root = ids.get('page');
Object.defineProperty(root, 'innerHTML', { set(v) { for (const c of this.children) c.parentElement = null; this.children = []; this._text = null; parseInto(this, String(v)); }, get() { return ''; } });
const addReplace = (n) => { n.replaceChildren = function (...items) { this.textContent = ''; this.append(...items); }; return n; };
for (const e of ids.values()) addReplace(e);
const origCreate = document.createElement;
document.createElement = (tag) => addReplace(origCreate(tag));
vm.runInThisContext(fs.readFileSync(process.env.APPJS_PATH, 'utf8'));
globalThis.V2 = window.V2;
const toasts = [];
const ctx = {
  params: {}, actions: ids.get('page-actions'), setFreshness() {}, announce() {},
  setParams(p) { Object.assign(this.params, p); }, toast(msg, o) { toasts.push([msg, (o && o.kind) || 'info']); },
  confirm: async () => true, poll() { return { stop() {} }; },
};
const click = (node) => node.dispatchEvent({ type: 'click' });
const flush = async (n = 8) => { for (let i = 0; i < n; i++) await new Promise((r) => setImmediate(r)); };
const posts = [];
"""

_SETTINGS_JS = r"""
vm.runInThisContext(fs.readFileSync(process.env.SETTINGSJS_PATH, 'utf8'));
V2.api.get = async () => ({
  status: 'ok', preferences: { response_language: 'Thai', supported_languages: ['English', 'Thai'] },
  jev: {}, mods: [], codeindex_watcher: {}, memory_reorganize: {},
  mesh_sync: { enabled: true, custom_providers: true, ignore_list: true, cards: true, role: 'master', peer_count: 2 },
});
V2.api.post = async (path, body) => {
  posts.push([path, JSON.parse(JSON.stringify(body))]);
  if (path.endsWith('/mesh_sync_now')) return { status: 'ok', result: { ok: true, peers: 2 } };
  if (path.endsWith('/cli_models_sync')) return { status: 'ok', targets: { pi: { models_count: 23 }, maki: { models_count: 21 } } };
  return { status: 'ok' };
};
(async () => {
  V2.tab('settings').mount(root, ctx);
  await flush();
  const sec = root.querySelector('#st-mesh-sync');
  assert.ok(sec, 'Network Config Sync card rendered');
  const order = root.querySelectorAll('section').map((s) => s.id);
  assert.equal(order[order.indexOf('st-lang') + 1], 'st-mesh-sync');
  assert.ok(sec.textContent.includes('Active (master) · 2 peer(s) in network'));
  const box = (k) => sec.querySelector(`input[data-k="${k}"]`);
  for (const k of ['enabled', 'custom_providers', 'ignore_list', 'cards']) assert.equal(box(k).checked, true, k);
  const btn = (a) => root.querySelector(`button[data-act="${a}"]`);

  box('enabled').checked = false;
  box('enabled').dispatchEvent({ type: 'change' });
  assert.equal(box('cards').disabled, true);
  assert.equal(box('cards').checked, true, 'domain state preserved while master off');
  assert.ok(box('cards').parentElement.classList.contains('st-dim'));
  box('ignore_list').checked = false;
  click(btn('save-mesh-sync'));
  await flush();
  assert.deepEqual(posts.pop(), ['/api/svc/settings/mesh_sync', { enabled: false, custom_providers: true, ignore_list: false, cards: true }]);
  // re-render from GET resets to server state (enabled)
  assert.equal(root.querySelector('#st-mesh-sync').querySelector('input[data-k="cards"]').disabled, false);

  click(btn('mesh-sync-now'));
  await flush();
  assert.deepEqual(posts.pop(), ['/api/svc/settings/mesh_sync_now', {}]);
  assert.equal(toasts.at(-1)[1], 'ok');

  click(btn('cli-models-sync'));
  await flush();
  assert.deepEqual(posts.pop(), ['/api/svc/settings/cli_models_sync', { targets: ['pi', 'maki'] }]);
  assert.ok(root.querySelector('#st-mods').contains(btn('cli-models-sync')));
  assert.deepEqual(toasts.at(-1), ['Configured Pi (23 models) & Maki (21 models).', 'ok']);
})().then(() => process.stdout.write('passed', () => process.exit(0))).catch((e) => { console.error(e.stack || e); process.exit(1); });
"""

_POOL_JS = r"""
vm.runInThisContext(fs.readFileSync(process.env.POOLJS_PATH, 'utf8'));
V2.api.get = async (path) => {
  if (path === '/api/pools/config') return { hash: 'h1', fast: [], fast_effort: 'low', default_cli: 'maki', enabled: ['pinned'],
    pinned: { cards: [] }, history: [], cooldowns: {} };
  if (path === '/api/models/catalog') return { swarm: [], claude: [], clis: [], cli_errors: [], error: null };
  return {};
};
let fail = false;
V2.api.post = async (path, body) => {
  posts.push([path, JSON.parse(JSON.stringify(body))]);
  const bar = root.querySelector('.t-cli-sync-bar');
  assert.ok(bar.querySelectorAll('button').every((b) => b.disabled), 'buttons disabled in flight');
  if (fail) throw new Error('boom');
  return { status: 'ok', targets: Object.fromEntries(body.targets.map((t) => [t, { models_count: t === 'pi' ? 23 : 21 }])) };
};
(async () => {
  V2.tab('pool').mount(root, ctx);
  await flush();
  const harness = root.querySelector('.t-harness-panel');
  const btn = (k) => harness.querySelector(`button[data-cli-sync="${k}"]`);
  assert.equal(btn('all').textContent, 'Auto-Set Pi & Maki Models');
  assert.ok(harness.querySelector('.t-cli-sync-bar').textContent.includes('~/.config/maki/init.lua'));
  click(btn('all')); await flush();
  click(btn('pi')); await flush();
  click(btn('maki')); await flush();
  assert.deepEqual(posts.map((p) => p[1].targets), [['pi', 'maki'], ['pi'], ['maki']]);
  assert.ok(posts.every((p) => p[0] === '/api/cli-models/sync'));
  assert.deepEqual(toasts.slice(-3), [['Updated Pi (23 models) & Maki (21 models)', 'ok'], ['Updated Pi (23 models)', 'ok'], ['Updated Maki (21 models)', 'ok']]);
  assert.equal(btn('all').disabled, false);
  fail = true;
  click(btn('pi')); await flush();
  assert.deepEqual(toasts.at(-1), ['boom', 'error']);
  V2.tab('pool').unmount();
})().then(() => process.stdout.write('passed', () => process.exit(0))).catch((e) => { console.error(e.stack || e); process.exit(1); });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node unavailable")
@pytest.mark.parametrize("script", [_SETTINGS_JS, _POOL_JS], ids=["settings", "pool"])
def test_ui_sync_buttons(script):
    env = dict(os.environ, APPJS_PATH=str(STATIC / "app.js"), POOLJS_PATH=str(STATIC / "tabs" / "pool.js"),
               SETTINGSJS_PATH=str(STATIC / "tabs" / "settings.js"))
    proc = subprocess.run(["node", "-e", DOM_JS + _DOM_EXTRA + script], capture_output=True, text=True, env=env, timeout=15)
    assert proc.returncode == 0 and proc.stdout == "passed", proc.stderr or proc.stdout

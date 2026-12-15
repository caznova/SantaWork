"""Navigation and request-order regressions using real tabs, fake DOM and deferred I/O."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from test_dashboard_v2_memory import DOM_JS

STATIC = Path(__file__).resolve().parents[1] / "dashboard/v2/static"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node unavailable")

TAB_SETUP = DOM_JS + r"""
vm.runInThisContext(fs.readFileSync(process.env.APPJS_PATH, 'utf8'));
globalThis.V2 = window.V2;
vm.runInThisContext(fs.readFileSync(process.env.TABJS_PATH, 'utf8'));
const spec = V2.tab(process.env.TAB);
const root = ids.get('page'), overlays = ids.get('overlays');
const toasts = [], polls = [];
const ctx = { params: {}, actions: ids.get('page-actions'), setFreshness() {}, announce() {},
  setParams(patch) { Object.assign(this.params, patch); },
  toast(msg) { toasts.push(msg); }, poll(fn) { polls.push(fn); } };
const click = (node) => node.dispatchEvent({ type: 'click' });
const button = (node, text) => node.querySelectorAll('button').find((b) => b.textContent === text);
const tick = () => new Promise((done) => setImmediate(done));
function deferred() { let resolve, reject; const promise = new Promise((a, b) => { resolve = a; reject = b; });
  return { promise, resolve, reject }; }
"""


def run_js(tab: str, scenario: str, setup: str = TAB_SETUP) -> None:
    env = dict(os.environ, APPJS_PATH=str(STATIC / "app.js"), TAB=tab,
               TABJS_PATH=str(STATIC / "tabs" / f"{tab}.js"), SWARMJS_PATH=str(STATIC / "tabs/swarm.js"))
    script = setup + '\nconst assert = require("node:assert/strict");\n(async () => {\n' + scenario + r"""
      assert.deepEqual(out.errors, []);
    })().then(() => process.stdout.write('passed', () => process.exit(0))).catch((error) => { console.error(error.stack); process.exit(1); });
    """
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, env=env, timeout=15)
    assert proc.returncode == 0 and proc.stdout == "passed", proc.stderr or proc.stdout


def test_pool_unmount_ignores_late_boot_and_cancels_skeleton() -> None:
    run_js("pool", r"""
    for (const fail of [false, true]) {
      const config = deferred();
      V2.api.get = async (path) => path.endsWith('/config') ? config.promise : {};
      spec.mount(root, ctx);
      spec.unmount();
      const next = makeEl('article'); root.textContent = ''; root.append(next);
      root.setAttribute('aria-busy', 'true'); // belongs to the new route
      await new Promise((done) => setTimeout(done, 320));
      assert.deepEqual(root.children, [next]);
      if (fail) config.reject(new Error('old config unavailable')); else config.resolve({});
      await tick();
      assert.deepEqual(root.children, [next]);
      assert.equal(root.getAttribute('aria-busy'), 'true');
      assert.equal(polls.length, 0);
    }
    """)


def test_pool_preserves_draft_and_renders_no_benchmarks() -> None:
    run_js("pool", r"""
    const model = 'cc/example[1m]-high';
    const config = { hash: 'h1', fast: [{ model, provider: 'a' }], normal: [],
      benchmarks: { source: 'benchlm.ai', snapshot: '2026-10-19', models: { example: { overall: 82.5 } } } };
    V2.api.get = async (path) => path.endsWith('/config') ? config : {};
    spec.mount(root, ctx); await tick();
    function assertNoBenchmarks() {
      for (const cls of ['.t-pool-cat-item', '.t-fast-row']) {
        const nodes = root.querySelectorAll(cls);
        assert.ok(nodes.length > 0);
        for (const node of nodes) {
          assert.doesNotMatch(node.textContent, /BenchLM/i);
          for (const span of node.querySelectorAll('span')) {
            assert.doesNotMatch(span.textContent, /BenchLM/i);
            assert.doesNotMatch(span.getAttribute('title') || '', /benchlm/i);
          }
        }
      }
    }
    assertNoBenchmarks();
    const cli = (name) => root.querySelectorAll('[data-default-cli]').find((b) => b.dataset.defaultCli === name);
    click(cli('pi')); assert.equal((await spec.navMeta()).text, 'unsaved');
    spec.unmount(); root.textContent = '';
    spec.mount(root, ctx); await tick();
    assert.equal(cli('pi').getAttribute('aria-pressed'), 'true');
    assert.equal((await spec.navMeta()).text, 'unsaved');
    assertNoBenchmarks();
    click(button(ctx.actions, 'Discard'));
    assert.equal(cli('claude').getAttribute('aria-pressed'), 'true');
    assert.notEqual((await spec.navMeta()).text, 'unsaved');
    assertNoBenchmarks();
    spec.unmount();
    """)


def test_pool_harness_switch_updates_all_pi_only_badges_and_saves() -> None:
    run_js("pool", r"""
    const model = 'vercel/anthropic/claude-test', entry = { provider: 'a', model };
    const config = { hash: 'h1', default_cli: 'claude', pi_found: false, maki_found: false, fast: [entry],
      pinned: { cards: [{ names: [{ name: 'review' }], models: [entry] }] } };
    const catalog = { swarm: [{ ...entry, id: model, usable: true, pi_only: true }] };
    V2.api.get = async (path) => path.endsWith('/config') ? config : path.endsWith('/catalog') ? catalog : {};
    const posts = [];
    V2.api.post = async (path, body) => { posts.push([path, body]); Object.assign(config, body, { hash: 'h' + (posts.length + 1) }); return {}; };
    spec.mount(root, ctx); await tick();
    const harness = root.querySelector('.t-harness-panel'), pools = root.querySelector('.t-pools-section');
    assert.equal(harness.parentElement, pools.parentElement);
    assert.equal(harness.querySelector('h2').textContent, 'Backend harness');
    assert.match(harness.querySelector('.t-harness-desc').textContent, /new Dashboard Chat \(Boss\) sessions and swarm workers/i);
    assert.equal(pools.querySelector('h2').textContent, 'Model pools');
    assert.doesNotMatch(root.textContent, /\(gateway a\)/i);
    const cli = (name) => harness.querySelectorAll('[data-default-cli]').find((b) => b.dataset.defaultCli === name);
    assert.ok(cli('claude') && cli('pi') && cli('maki'));
    function check(nonClaude) {
      const badge = nonClaude ? '.pi-only' : '.skipped';
      const item = pools.querySelector('.t-pool-cat-item');
      assert.equal(item.getAttribute('draggable'), 'true'); assert.ok(button(item, 'Add'));
      assert.equal(item.querySelector(badge).textContent, nonClaude ? 'Pi / Maki' : 'Pi / Maki · skipped on Claude');
      for (const cls of ['.t-fast-row', '.t-pin-row']) {
        const row = pools.querySelector(cls);
        assert.equal(row.classList.contains('is-skipped'), !nonClaude);
        assert.equal(row.querySelector(badge).textContent, nonClaude ? 'Pi / Maki' : 'skipped on Claude');
      }
      assert.equal(harness.querySelector('.t-harness-warn').hidden, !nonClaude);
    }
    check(false); click(cli('pi')); check(true);
    click(button(ctx.actions, 'Discard')); check(false);
    click(cli('pi')); click(button(ctx.actions, 'Save')); await tick();
    assert.equal(posts.length, 1); assert.equal(posts[0][0], '/api/pools/save');
    assert.equal(posts[0][1].default_cli, 'pi');
    assert.notEqual((await spec.navMeta()).text, 'unsaved'); check(true);
    click(cli('maki')); check(true);
    assert.match(harness.querySelector('.t-harness-warn').textContent, /Maki binary not found.*new chats and workers fall back to Claude CLI/i);
    click(button(ctx.actions, 'Save')); await tick();
    assert.equal(posts.length, 2); assert.equal(posts[1][1].default_cli, 'maki');
    spec.unmount();
    """)

def test_pool_mobile_picker_and_sticky_actions_share_the_draft() -> None:
    run_js("pool", r"""
    const entry = { provider: 'a', model: 'initial' };
    const config = { hash: 'h1', fast: [entry, { ...entry, model: 'backup' }],
      pinned: { cards: [{ names: [{ name: 'review' }], models: [entry] }] } };
    const catalog = { swarm: [{ ...entry, id: 'initial' }, { ...entry, model: 'boss', usable: false }],
      clis: [{ provider: 'muse', model: 'worker-low' }] };
    const posts = [];
    V2.api.get = async (path) => path.endsWith('/config') ? config : path.endsWith('/catalog') ? catalog : {};
    V2.api.post = async (path, body) => { posts.push([path, body]); Object.assign(config, body, { hash: 'h2' }); return {}; };
    spec.mount(root, ctx); await tick();
    const section = root.querySelector('.t-pools-section'), bar = root.querySelector('.t-pool-sticky-bar');
    const tabs = section.querySelector('.t-pool-mob-tabs'), toolbar = section.querySelector('.t-pool-mob-toolbar');
    assert.equal(section.dataset.mobTab, 'pinned'); assert.equal(bar.hidden, true);
    const disclosure = toolbar.querySelector('.t-pool-catalog-toggle');
    assert.equal(disclosure.getAttribute('aria-expanded'), 'false');
    assert.ok(section.querySelector('.t-pool-cat-item'));
    click(disclosure); assert.equal(disclosure.getAttribute('aria-expanded'), 'true');
    click(disclosure);
    click(button(tabs, 'Fast'));
    assert.equal(section.dataset.mobTab, 'fast');
    assert.equal(button(tabs, 'Fast').getAttribute('aria-pressed'), 'true');
    click(button(toolbar, '+ Add model'));
    const drawer = overlays.querySelector('.v2-drawer');
    assert.match(drawer.textContent, /Add model to Fast/);
    assert.match(drawer.textContent, /Already added/);
    assert.match(drawer.textContent, /Boss only/);
    const search = drawer.querySelector('input');
    click(button(drawer, 'muse')); assert.doesNotMatch(drawer.textContent, /initial/);
    search.value = 'missing'; search.dispatchEvent({ type: 'input' });
    assert.match(drawer.textContent, /No matching models/);
    search.value = 'worker'; search.dispatchEvent({ type: 'input' });
    click(button(drawer, '+ Add'));
    assert.equal(overlays.querySelector('.v2-drawer'), null);
    assert.match(toasts.at(-1), /Added worker to Fast/);
    assert.equal(bar.hidden, false); assert.match(bar.textContent, /1 unsaved change/);
    assert.equal(button(ctx.actions, 'Save').disabled, false);
    click(button(bar, 'Discard')); assert.equal(bar.hidden, true);
    assert.equal(button(ctx.actions, 'Save').disabled, true);
    click(button(section.querySelector('.t-fast-row'), '↓'));
    assert.equal(bar.hidden, false); assert.match(bar.textContent, /1 unsaved change/);
    click(button(bar, 'Save')); await tick();
    assert.equal(posts[0][0], '/api/pools/save');
    assert.deepEqual(posts[0][1].fast.map((m) => m.model), ['backup', 'initial']);
    assert.equal(bar.hidden, true);
    click(button(tabs, 'Pinned')); click(button(toolbar, '+ Add model'));
    assert.ok(overlays.querySelector('.v2-drawer'));
    spec.unmount(); assert.equal(overlays.querySelector('.v2-drawer'), null);
    """)


def test_codeindex_bulk_guard_rechecks_latest_state_before_post() -> None:
    run_js("codeindex", r"""
    let state = 'building'; const posts = [];
    V2.api.get = async (path) => path.endsWith('/overview') ? {
      projects: [{ project_id: 'p', worktree_id: 'main', state }], upstream: { ok: true }
    } : {};
    V2.api.post = async (...args) => { posts.push(args); return {}; };
    spec.mount(root, ctx); await polls[0]();
    const check = root.querySelector('tbody input'); check.checked = true; check.dispatchEvent({ type: 'change' });
    click(button(root, 'Delete 1 indexes'));
    assert.equal(overlays.querySelector('.delete-dialog'), null);
    assert.match(toasts.pop(), /indexing/i);
    state = 'ready'; await polls[0](); click(button(root, 'Delete 1 indexes'));
    assert.ok(overlays.querySelector('.delete-dialog'));
    state = 'indexing'; await polls[0](); click(button(overlays, 'Delete p/main')); await tick();
    assert.match(toasts.join(' '), /indexing/i); assert.deepEqual(posts, []);

    // A timeout leaves the index listed, but deletion cannot safely be retried yet.
    state = 'ready'; await polls[0]();
    V2.api.post = async (...args) => { posts.push(args); throw Object.assign(new Error('timeout'), { status: 504 }); };
    click(button(root, 'Delete 1 indexes')); click(button(overlays, 'Delete p/main')); await tick();
    click(button(root, 'Delete 1 indexes'));
    assert.equal(overlays.querySelector('.delete-dialog'), null);
    assert.match(toasts.pop(), /may still be completing/);
    assert.equal(posts.length, 1);
    spec.unmount();
    """)


def test_codeindex_newest_search_and_lsp_win() -> None:
    run_js("codeindex", r"""
    const searches = [], lsps = [];
    V2.api.get = async (path) => {
      if (path.endsWith('/overview')) return { projects: [{ project_id: 'p', worktree_id: 'main', state: 'ready' }] };
      const call = deferred(); (path.endsWith('/search') ? searches : lsps).push(call); return call.promise;
    };
    spec.mount(root, ctx); await polls[0]();
    for (const q of ['old', 'new']) {
      root.querySelector('form input').value = q;
      root.querySelector('form').dispatchEvent({ type: 'submit' });
    }
    click(button(root, 'Refresh LSP'));
    assert.equal(searches.length, 2); assert.equal(lsps.length, 2);
    searches[1].resolve({ results: [{ path: 'new.js', line: 1 }] });
    lsps[1].resolve({ backends: { newest: { installed: true } } });
    await tick(); searches[0].reject(new Error('old')); lsps[0].resolve({}); await tick();
    assert.match(root.querySelector('.search-out').textContent, /new\.js/);
    assert.match(root.querySelector('.lsp-out').textContent, /newest installed/);
    spec.unmount();
    """)


def test_swarm_chat_target_highlights_worker_without_agent_param() -> None:
    harness = Path(__file__).with_name("dashboard_v2_swarm_harness.js").read_text()
    setup = harness.split("async function run()", 1)[0]
    run_js("swarm", r"""
    location.hash = '#/swarm?session=session-boss&target=session-boss|worker-a';
    Object.assign(params, Object.fromEntries(new URLSearchParams(location.hash.split('?')[1])));
    spec.mount(root, ctx); await new Promise((done) => setTimeout(done, 30));
    const cards = root.querySelectorAll('.sw-ev-card');
    assert.equal(cards.length, 2);
    assert.equal(cards.find((c) => c.getAttribute('aria-current') === 'true').dataset.agentKey, params.target);
    spec.unmount();
    """, setup)

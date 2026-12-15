"""Exercise shell polling and large Agents threads with real scripts and deterministic I/O."""
from __future__ import annotations

from test_dashboard_v2_phase2_ui import pytestmark, run_js


def test_shell_shares_requests_and_runs_nav_meta_concurrently() -> None:
    run_js("overview", r"""
    const path = require('node:path');
    const tabs = ['overview', 'swarm', 'knowledge', 'codeindex', 'memory', 'skills'];
    for (const tab of tabs.slice(1)) {
      vm.runInThisContext(fs.readFileSync(path.join(path.dirname(process.env.TABJS_PATH), tab + '.js'), 'utf8'));
    }
    for (const id of ['page-purpose', 'nav', 'theme-btn', 'menu-btn', 'sidebar', 'swarm-chip', 'loop-alert-slot']) {
      ids.set(id, makeEl('div'));
    }
    const slots = () => ids.get('nav').querySelectorAll('[data-nav-meta]');
    document.querySelector = (selector) => slots().find((slot) => selector === `[data-nav-meta="${slot.dataset.navMeta}"]`);
    document.querySelectorAll = (selector) => ids.get('nav').querySelectorAll(selector);
    V2.register({ id: 'test-shell', title: 'Test shell', mount() {} });
    location.hash = '#/test-shell';

    const seen = new Map();
    for (const tab of tabs) {
      const spec = V2.tab(tab), original = spec.navMeta;
      spec.navMeta = function (shared) { seen.set(tab, shared); return original.call(this, shared); };
    }
    const calls = [], status = { services: {
      code_index: { status: 'online', latency_ms: 11 },
      worker_memory: { status: 'online', latency_ms: 22 },
      skill_resolver: { status: 'online', latency_ms: 33 },
    } };
    const hierarchy = deferred();
    const knowledge = '/api/svc/knowledge/overview';
    V2.api.get = async (path, query) => {
      calls.push([path, query]);
      if (path === '/api/status') return status;
      if (path === '/api/hierarchy') return hierarchy.promise;
      if (path === knowledge) return { queue: [{}] };
      throw Error('unexpected request: ' + path);
    };
    for (const fn of listeners.get(document).get('DOMContentLoaded')) fn();
    await tick();
    assert.equal(seen.size, tabs.length, 'all hooks start before hierarchy resolves');
    const shared = seen.get('overview');
    assert.ok([...seen.values()].every((ctx) => ctx === shared && ctx.status === status));
    assert.equal(await shared.get('/api/status'), status);
    assert.deepEqual(calls, [['/api/status', undefined], ['/api/hierarchy', undefined], [knowledge, { days: 1 }]]);
    hierarchy.resolve({ projects: [{ bosses: [{ status: 'running' }] }] });
    await tick();
    const badge = (tab) => document.querySelector(`[data-nav-meta="${tab}"]`).textContent;
    assert.match(badge('swarm'), /1/);
    assert.match(badge('knowledge'), /1/);
    assert.match(badge('codeindex'), /11 ms/);
    assert.match(badge('memory'), /22 ms/);
    assert.match(badge('skills'), /33 ms/);

    calls.length = 0;
    for (const fn of listeners.get(document).get('visibilitychange')) fn();
    await tick();
    assert.notEqual(seen.get('overview'), shared, 'requests are cached only for one cycle');
    assert.deepEqual(calls, [['/api/status', undefined], ['/api/hierarchy', undefined], [knowledge, { days: 1 }]]);

    calls.length = 0;
    for (const tab of tabs) await V2.tab(tab).navMeta();
    assert.equal(calls.filter(([path]) => path === '/api/status').length, 4);
    assert.equal(calls.filter(([path]) => path === '/api/hierarchy').length, 2);
    """)


def test_agents_limits_dom_and_uses_indexed_session_lookup() -> None:
    run_js("agents", r"""
    const create = document.createElement;
    document.createElement = (tag) => Object.assign(create(tag), {
      replaceChildren(...children) { this.textContent = ''; this.append(...children); },
      querySelector(selector) {
        const attr = selector.match(/^\[([\w-]+)="([^"]+)"\]$/);
        return attr ? this.querySelectorAll(`[${attr[1]}]`).find((el) => el.getAttribute(attr[1]) === attr[2]) :
          this.querySelectorAll(selector)[0] || null;
      },
    });
    V2.ui.skeleton = () => ({ cancel() {} });
    ctx.params.thread = 'large-thread';
    const status = { host: 'peer', configured: true, enabled: true, po_reachable: true };
    const thread = { thread: ctx.params.thread, from: 'master/sender', to: 'peer/reader',
      subject: 'Large thread', status: 'needs_human', count: 301, unread: 1 };
    let addressReads = 0;
    const sessions = Array.from({ length: 200 }, (_, i) => ({
      get address() { addressReads++; return i < 198 ? 'master/' + i : i === 198 ? thread.from : thread.to; },
      host: i === 199 ? 'peer' : 'master', name: i === 198 ? 'Indexed sender' : 'Session ' + i,
      toJSON() { assert.fail('do not serialize entire sessions'); },
    }));
    const messages = Array.from({ length: 301 }, (_, i) => ({
      id: 'm' + i, created_at: i * 2, kind: i === 298 ? 'turn_ended' : 'progress',
      kind_class: i === 298 ? 'peer' : 'mail', from: thread.from, to: thread.to,
      revision: 2, read_at: i ? 700 : null, text: 'x'.repeat(8000),
      toJSON() { assert.fail('do not serialize entire messages'); },
    }));
    const events = [{ id: 'recap', at: 599, name: 'turn_ended', text: 'Finished' }];
    const posts = [];
    V2.api.get = async (path) => ({ status, sessions: { sessions }, threads: { threads: [thread] },
      thread: { thread, messages: messages.slice(), events } })[path.split('/').at(-1)];
    V2.api.post = async (path, body) => { posts.push([path, body]); };
    spec.mount(root, ctx);
    const [detailPoll, listPoll] = polls;
    await listPoll();
    const row = root.querySelector('.agents-thread-row');
    assert.match(row.textContent, /Indexed sender/);
    await detailPoll();
    assert.ok(addressReads <= 600, 'building the index is linear in sessions, not sessions × messages');

    const timeline = () => root.querySelector('.agents-timeline');
    const entries = () => timeline().querySelectorAll('[data-letter], [data-event]');
    const earlier = () => timeline().querySelector('button');
    const firstLetter = () => entries()[0].dataset.letter;
    assert.equal(entries().length, 150);
    assert.equal(firstLetter(), 'm152');
    assert.equal(earlier().textContent, 'Show earlier (152 remaining)');
    assert.match(timeline().textContent, /Indexed sender/);
    assert.equal(entries().find((el) => el.dataset.kind === 'turn_ended').dataset.class, 'peer');
    assert.ok(timeline().querySelector('details[data-disclosure]'));
    assert.ok(button(root, 'Continue'));
    assert.ok(button(root, 'Close thread'));
    assert.ok(button(root, 'Reply'));
    click(button(root, 'Mark read'));
    await tick();
    assert.deepEqual(posts, [['/api/agents/read', {
      ids: ['m0'], revisions: { m0: 2 },
      routes: { m0: { body_rev: 2, recipient: 'peer/reader', reply_counterparty: 'master/sender', route_version: 1 } }
    }]], 'unread includes hidden letters');

    click(earlier());
    assert.equal(entries().length, 300);
    assert.equal(firstLetter(), 'm2');
    assert.equal(earlier().textContent, 'Show earlier (2 remaining)');
    const expanded = timeline();
    thread.ended_parties = ['unused'];
    sessions[0].name = 'Unrelated rename';
    await listPoll();
    await detailPoll();
    assert.equal(root.querySelector('.agents-thread-row'), row);
    assert.equal(timeline(), expanded, 'irrelevant changes do not replace the DOM');

    sessions[198].name = 'Renamed sender';
    await listPoll();
    await detailPoll();
    assert.notEqual(timeline(), expanded);
    assert.equal(entries().length, 300, 'polling preserves the expanded window');
    assert.match(timeline().textContent, /Renamed sender/);
    assert.match(root.querySelector('.agents-thread-row').textContent, /Renamed sender/);

    messages[200] = { ...messages[200], receipts: [{ recipient: thread.to, state: 'delivered' }] };
    await detailPoll();
    assert.ok(timeline().querySelector('.agents-receipt'), 'middle receipts can change without touching summary metadata');
    click(earlier());
    assert.equal(entries().length, 302);
    assert.equal(firstLetter(), 'm0');
    assert.equal(earlier(), null);
    spec.unmount();
    """)

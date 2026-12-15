// Run with: node --test tests/role_band_state.test.js (or node --experimental-strip-types --test tests/role_band_state.test.js)
const test = require('node:test');
const assert = require('node:assert');
const { nextRole, isOffline, STALE_MS } = require('../mods/claude-mod/hooks/roleBandState.ts');

const sampleBoss = {
  label: '2:Worker swarm',
  children: [
    { id: 'w1', label: 'worker-1', kind: 'swarm', status: 'running', model: 'anthropic/claude-opus-4-6', pipeline: 'pipe-123' },
    { id: 'w2', label: 'done-worker', kind: 'swarm', status: 'completed', model: 'gpt-5.4' },
    { id: 's1', title: 'sub-1', kind: 'subagent', status: 'ACTIVE', model: null },
  ],
};

test('standalone sidecar and Claude hook agree across the stale boundary and recovery', async () => {
  const claude = require('../mods/claude-mod/hooks/roleBandState.ts');
  const sidecar = await import('../mods/antigravity-mod/sidecars/mission_control/roleBandState.mjs');
  function snapshots(api) {
    let role = null;
    return [[0, false], [1, true], [5001, false], [30000, false], [30001, false], [31000, true]].map(([now, ok]) => {
      role = api.nextRole(role, { ok, boss: sampleBoss }, now);
      return { role, offline: api.isOffline(role, now), view: api.formatRoleBand(role, now) };
    });
  }
  const states = snapshots(claude);
  assert.deepStrictEqual(snapshots(sidecar), states);
  assert.deepStrictEqual(states.map(s => s.offline), [true, false, false, false, true, false]);
  assert.deepStrictEqual(states.map(s => s.view.staleSec), [null, null, 5, 29, null, null]);
  assert.deepStrictEqual(states[2].view.subagentItems, ['sub-1']);
  assert.strictEqual(states[2].view.swarmLine, '🐝 swarm pipe-123 · 1 running: worker-1 (claude-opus-4-6)');
  assert.strictEqual(states[4].view.swarmLine, null);
});

test('success populates kids and fetchedAt', () => {
  const t0 = 1000000;
  const r = nextRole(null, { ok: true, boss: sampleBoss }, t0);
  assert.strictEqual(r.online, true);
  assert.strictEqual(r.failing, false);
  assert.strictEqual(r.fetchedAt, t0);
  assert.strictEqual(r.label, '2:Worker swarm');
  assert.strictEqual(r.pipeline, 'pipe-123');
  assert.strictEqual(r.kids.length, 2);
  assert.deepStrictEqual(r.kids[0], {
    name: 'worker-1',
    kind: 'swarm',
    status: 'running',
    model: 'anthropic/claude-opus-4-6',
  });
  assert.deepStrictEqual(r.kids[1], {
    name: 'sub-1',
    kind: 'subagent',
    status: 'ACTIVE',
    model: null,
  });
  assert.strictEqual(isOffline(r, t0), false);
});

test('failure 5 s later keeps kids, failing=true, online=true', () => {
  const t0 = 1000000;
  const r0 = nextRole(null, { ok: true, boss: sampleBoss }, t0);
  const t1 = t0 + 5000;
  const r1 = nextRole(r0, { ok: false }, t1);
  assert.strictEqual(r1.online, true);
  assert.strictEqual(r1.failing, true);
  assert.strictEqual(r1.fetchedAt, t0);
  assert.strictEqual(r1.label, '2:Worker swarm');
  assert.strictEqual(r1.pipeline, 'pipe-123');
  assert.deepStrictEqual(r1.kids, r0.kids);
  assert.strictEqual(isOffline(r1, t1), false);

  // Subsequent failure still within STALE_MS produces identical state so JSON.stringify(prev) === JSON.stringify(next) is a no-op
  const t2 = t0 + 15000;
  const r2 = nextRole(r1, { ok: false }, t2);
  assert.strictEqual(JSON.stringify(r1), JSON.stringify(r2));
});

test('failure 31 s later sets online=false, keeps kids, and isOffline returns true', () => {
  const t0 = 1000000;
  const r0 = nextRole(null, { ok: true, boss: sampleBoss }, t0);
  const t1 = t0 + 31000;
  assert.ok(31000 >= STALE_MS);
  const r1 = nextRole(r0, { ok: false }, t1);
  assert.strictEqual(r1.online, false);
  assert.strictEqual(r1.failing, true);
  assert.strictEqual(r1.fetchedAt, t0);
  assert.deepStrictEqual(r1.kids, r0.kids);
  assert.strictEqual(isOffline(r1, t1), true);
});

test('success after failures clears failing and updates fetchedAt', () => {
  const t0 = 1000000;
  const r0 = nextRole(null, { ok: true, boss: sampleBoss }, t0);
  const rFail = nextRole(r0, { ok: false }, t0 + 5000);
  assert.strictEqual(rFail.failing, true);

  const t2 = t0 + 8000;
  const rRecovered = nextRole(rFail, { ok: true, boss: sampleBoss }, t2);
  assert.strictEqual(rRecovered.online, true);
  assert.strictEqual(rRecovered.failing, false);
  assert.strictEqual(rRecovered.fetchedAt, t2);
  assert.deepStrictEqual(rRecovered.kids, r0.kids);
  assert.strictEqual(isOffline(rRecovered, t2), false);
});

test('initial failure with no prior success starts offline', () => {
  const t0 = 1000000;
  const r = nextRole(null, { ok: false }, t0);
  assert.strictEqual(r.online, false);
  assert.strictEqual(r.failing, true);
  assert.strictEqual(r.fetchedAt, null);
  assert.deepStrictEqual(r.kids, []);
  assert.strictEqual(isOffline(r, t0), true);
});

// Real DAGPipelineRunner + CliSlots from this worktree's dist; only external services/processes are fake.
const test = require('node:test');
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const cp = require('node:child_process');
const { stripInheritedEnv } = require('./helpers/env');

stripInheritedEnv();
const home = fs.mkdtempSync(path.join(os.tmpdir(), 'parallel-slots-'));
process.env.HOME = home;
const dist = path.join(__dirname, '..', 'mods/claude-mod', 'dist', 'supervisor');
const { DAGPipelineRunner } = require(path.join(dist, 'dagRunner.js'));
const { CliSlots } = require(path.join(dist, 'cliSlots.js'));
const backends = require(path.join(dist, 'cliBackends.js'));
const badge = provider => ({ provider, model: provider === 'agy' ? 'gem-a' : 'sonnet', effort: 'low', backend: '9router' });
const task = (id, provider = 'a', extra = {}) => ({ id, title: id, type: 'llm_worker', prompt: id,
  scope: [], dependsOn: [], status: 'pending', liveLog: [], modelBadge: badge(provider), ...extra });
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
const until = async predicate => { const end = Date.now() + 10000;
  while (!predicate() && Date.now() < end) await delay(10);
  return predicate();
};

function fixture(t, tasks, options = {}) {
  const root = fs.mkdtempSync(path.join(home, 'repo-'));
  cp.execFileSync('git', ['init', '-q', root]);
  t.mock.method(require(path.join(dist, 'processTree.js')), 'snapshotProcessTree',
    () => ({ processes: [], runnerPgid: 0 })); // fake PIDs have no OS process tree
  t.mock.method(require(path.join(dist, 'workerPreamble.js')), 'buildWorkerPreamble',
    async () => ({ text: '', warnings: [] }));
  const slots = new CliSlots(() => ({ agy: 1 }), path.join(root, 'slots'));
  const p = { pipelineId: path.basename(root), name: 'parallel', status: 'idle', mode: 'fast',
    activeModelPool: [], roundRobinIndex: 0, tasks };
  const starts = [], snapshots = [], worktrees = new Set();
  let running = 0, peak = 0, peakTrees = 0;
  const models = [badge('agy'), badge('a')];
  const finishers = new Set();
  const begin = (id, finish) => {
    starts.push(id);
    peak = Math.max(peak, ++running);
    let done = false;
    const end = () => { if (done) return; done = true; running--; finishers.delete(end); finish(); };
    finishers.add(end);
    setTimeout(end, options.duration ?? 100);
  };
  const bridge = {
    stepTimeoutSeconds: 60, configPath: path.join(root, 'absent.json'),
    router: { pool: () => models, failover: (_mode, _current, tried) => options.relay
      ? models.find(m => !tried.has(m.model)) || null : null },
    mainRepositoryRoot: () => root, sendMacNotification: () => {},
    buildCachePolicy: () => ({ enabled: false }),
    createInstantWorktree: id => { const dir = path.join(root, id); fs.mkdirSync(dir);
      worktrees.add(dir); peakTrees = Math.max(peakTrees, worktrees.size); return dir; },
    releaseWorktree: dir => worktrees.delete(dir),
    executeScriptTask: async task => { task.status = 'running';
      return new Promise(resolve => begin(task.id, () => resolve(0))); },
  };
  const originalSpawn = cp.spawn, originalModels = backends.getAgyModels;
  backends.getAgyModels = () => ({ ok: true, models: new Set(['gem-a-low']) });
  cp.spawn = (_command, _args, opts) => {
    const baseCmd = path.basename(_command);
    if (!['maki', 'pi', 'claude', 'agy', 'muse'].includes(baseCmd)) return originalSpawn(_command, _args, opts);
    const id = path.basename(opts.cwd);
    if (options.throwSpawn === id) throw Error('fake spawn failure');
    const child = new EventEmitter();
    child.stdout = new EventEmitter(); child.stderr = new EventEmitter();
    child.stdin = new EventEmitter(); child.stdin.end = () => {};
    child.pid = 900000000 + starts.length; child.kill = () => true;
    begin(id, () => {
      const text = baseCmd === 'agy'
        ? '{"event":"result","result":{"status":"SUCCESS","response":"ok\\n**JOB DONE**"}}\n'
        : '{"type":"result","result":"ok\\n**JOB DONE**"}\n';
      child.stdout.emit('data', Buffer.from(text));
      child.emit('close', options.relay && starts.filter(s => s === id).length === 1 ? 1 : 0, null);
    });
    return child;
  };
  const skills = { resolveSkills: async () => ({ shortlist: [] }), exportSkill: async () => null,
    proposeTaskSkill: async () => { throw Error('unexpected skill proposal'); } };
  const tokens = { mintRunToken: options.mint || (async () => null) };
  const runner = new DAGPipelineRunner(bridge, 2, tokens, slots, skills, options.sync || (async () => ({ line: 'fake MCP' })));
  t.after(() => { for (const finish of finishers) finish(); cp.spawn = originalSpawn; backends.getAgyModels = originalModels; });
  return { p, slots, starts, worktrees, run: () => runner.executePipeline(p, root,
    () => snapshots.push(tasks.map(({ id, status }) => ({ id, status })))), snapshots,
    stats: () => ({ running, peak, peakTrees }) };
}

test('three pinned agy waiters do not block provider a; in-flight worktrees stay bounded', async t => {
  const f = fixture(t, [task('A1', 'agy'), task('A2', 'agy'), task('A3', 'agy'), task('B')]);
  const release = f.slots.tryAcquire('agy');
  assert.ok(release);
  const done = f.run();
  try {
    assert.ok(await until(() => f.starts.includes('B')), 'B must start before the externally held agy slot is released');
    assert.deepEqual(f.starts, ['B']);
    assert.equal(f.stats().peakTrees, 4);
    assert.ok(f.p.tasks.slice(0, 3).every(t => t.status === 'queued'));
    assert.ok(!f.snapshots.some(s => s.some(t => t.id.startsWith('A') && t.status === 'running')));
  } finally { release(); await done; }
  assert.equal(f.p.status, 'completed');
  assert.ok(f.stats().peak <= 2);
  assert.ok(f.stats().peakTrees <= 4);
  assert.equal(f.worktrees.size, 0);
  assert.equal(f.slots.busy('agy'), 0);
});

test('simultaneously ready LLM and script workers share the running cap, including command tasks', async t => {
  let ready = 0, unblock;
  const gate = new Promise(resolve => { unblock = resolve; });
  const f = fixture(t, [task('L1'), task('L2'), task('L3'), task('L4'),
    task('S1', 'a', { type: 'script_only', command: 'fake' }), task('S2', 'a', { command: 'fake' }), task('L5')],
  { duration: 120, mint: async () => { if (++ready === 4) unblock(); await gate; return null; } });
  const done = f.run();
  try { assert.ok(await until(() => ready === 4), 'up to four attempts may prepare while no worker is running'); }
  finally { unblock(); await done; }
  assert.equal(f.p.status, 'completed');
  assert.equal(f.starts.length, 7);
  assert.equal(f.stats().peak, 2, 'maxParallel bounds actual spawned workers, not just scheduler admission');
  assert.ok(f.stats().peakTrees <= 4);
  assert.ok(f.snapshots.every(s => s.filter(t => t.status === 'running').length <= 2));
});

test('a CLI-slot waiter exhausts its task deadline with 124 and fails its dependent', async t => {
  let elapsed = 0;
  const now = Date.now;
  t.mock.method(Date, 'now', () => now() + elapsed);
  const f = fixture(t, [task('expired', 'agy', { maxDurationMinutes: 0.5 }),
    task('dependent', 'a', { dependsOn: ['expired'] }), task('independent')]);
  const release = f.slots.tryAcquire('agy');
  const done = f.run();
  try {
    assert.ok(await until(() => f.p.tasks[0].liveLog.some(line => /waiting for a agy slot/.test(line))));
    elapsed = 30_001; // advance past the budget, but not CliSlots' 60s stale-lock threshold
    assert.equal(await done, false);
    assert.equal(f.p.tasks[0].exitCode, 124);
    assert.match(f.p.tasks[0].liveLog.join('\n'), /max_duration:/);
    assert.equal(f.p.tasks[1].status, 'failed');
    assert.deepEqual(f.starts, ['independent']);
    assert.equal(f.slots.busy('agy'), 1, 'the external holder still owns its slot');
  } finally { release(); await done; }
  assert.equal(f.slots.busy('agy'), 0);
});

test('a running-permit waiter times out without spawning and releases its CLI slot', async t => {
  let ready = 0, unblock, elapsed = 0;
  const now = Date.now;
  t.mock.method(Date, 'now', () => now() + elapsed);
  const gate = new Promise(resolve => { unblock = resolve; });
  const f = fixture(t, [task('L1'), task('L2'), task('expired', 'agy', { maxDurationMinutes: 0.5 })],
    { duration: 800, mint: async (_project, runId) => {
      if (++ready === 3) unblock(); await gate;
      // Establish two occupied running permits before releasing the budgeted contender.
      if (runId.includes('/expired/')) assert.ok(await until(() => f.starts.length === 2));
      return null;
    } });
  const done = f.run();
  try {
    assert.ok(await until(() => f.starts.length === 2));
    await delay(50);
    assert.equal(f.p.tasks[2].status, 'queued');
    assert.equal(f.slots.busy('agy'), 1, 'waiter already holds its CLI slot');
    elapsed = 30_001; // advance past the budget, but not CliSlots' 60s stale-lock threshold
  } finally { unblock(); await done; }
  assert.deepEqual([...f.starts].sort(), ['L1', 'L2']);
  assert.equal(f.p.tasks[2].exitCode, 124);
  assert.equal(f.slots.busy('agy'), 0);
  assert.ok(f.stats().peak <= 2);
});

test('relay re-acquires running capacity and leaves dependency ordering intact', async t => {
  const f = fixture(t, [task('relay', 'agy'), task('sibling'), task('dependent', 'a', { dependsOn: ['relay'] })], { relay: true });
  assert.equal(await f.run(), true);
  assert.equal(f.starts.filter(id => id === 'relay').length, 2);
  assert.ok(f.starts.lastIndexOf('relay') < f.starts.indexOf('dependent'));
  assert.ok(f.stats().peak <= 2);
  assert.equal(f.slots.busy('agy'), 0);
});

test('an exception during pre-spawn preparation releases the CLI slot', async t => {
  let calls = 0;
  const f = fixture(t, [task('broken', 'agy'), task('next', 'agy')], {
    sync: () => { if (++calls === 1) throw Error('fake preparation failure'); return Promise.resolve({ line: 'fake MCP' }); },
  });
  assert.equal(await f.run(), false);
  // Async worktree preparation deliberately does not guarantee spec-order slot acquisition.
  const failed = f.p.tasks.filter(task => task.status === 'failed');
  assert.equal(failed.length, 1);
  assert.match(failed[0].liveLog.join('\n'), /Worker crashed: fake preparation failure/);
  assert.equal(f.p.tasks.filter(task => task.status === 'completed').length, 1);
  assert.equal(f.slots.busy('agy'), 0);
});

test('a thrown spawn releases both permits so queued siblings finish', async t => {
  const f = fixture(t, [task('broken', 'agy'), task('next', 'agy'), task('other')], { throwSpawn: 'broken' });
  assert.equal(await f.run(), false);
  assert.match(f.p.tasks[0].liveLog.join('\n'), /Worker crashed: fake spawn failure/);
  assert.match(fs.readFileSync(path.join(home, '.santawork', 'runs', f.p.pipelineId, 'broken.log'), 'utf8'),
    /=== attempt ended before completion ===/);
  assert.deepEqual(f.p.tasks.map(t => t.status), ['failed', 'completed', 'completed']);
  assert.equal(f.slots.busy('agy'), 0);
  assert.equal(f.worktrees.size, 0);
});

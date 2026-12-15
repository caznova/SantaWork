// SF4: real built CLI, state files and OS PIDs; never use the operator's HOME.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawnSync } = require('node:child_process');
const { cleanEnv, stripInheritedEnv } = require('./helpers/env');
stripInheritedEnv();
const root = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'sf4-')));
process.env.HOME = path.join(root, 'home');
fs.mkdirSync(process.env.HOME);
process.env.SANTACLAUDE_ROOT = root;
const index = path.resolve(__dirname, '../mods/claude-mod/dist/index.js');
const state = require('../mods/claude-mod/dist/supervisor/pipelineState');
const repoA = path.join(root, 'a'), repoB = path.join(root, 'b');
for (const repo of [repoA, repoB]) fs.mkdirSync(path.join(repo, '.git'), { recursive: true });
fs.mkdirSync(path.join(repoA, 'nested'));
const deadPid = spawnSync(process.execPath, ['-e', ''], { env: cleanEnv() }).pid;
const env = () => cleanEnv({ HOME: process.env.HOME, CLAUDE_CONFIG_DIR: path.join(process.env.HOME, '.claude'),
  SANTACLAUDE_ROOT: root, SANTA_STUDIO_HOST: '127.0.0.1', SANTA_SKILL_RESOLVER_PORT: '1',
  SANTA_WORKER_MEMORY_PORT: '1', SANTA_NO_DELEGATE: '1', SANTA_WAIT_GONE_GRACE_MS: '0' });
const cli = (...args) => runAs({}, ...args);
function runAs(extra, ...args) {
  const r = spawnSync(process.execPath, [index, ...args], { cwd: path.join(repoA, 'nested'), env: { ...env(), ...extra },
    input: JSON.stringify({ cwd: path.join(repoA, 'nested') }), encoding: 'utf8', timeout: 10000 });
  assert.ifError(r.error);
  return { code: r.status, out: r.stdout, err: r.stderr };
}
function put(id, status, extra = {}) {
  fs.mkdirSync(state.pipelinesDir(), { recursive: true });
  const doc = { pipelineId: id, name: `name-${id}`, status, cwd: repoA, repositoryRoot: repoA,
    runner_pid: process.pid, updated_at: Date.now(), tasks: [{ id: 'work', status }], ...extra };
  fs.writeFileSync(state.pipelineStatePath(id), JSON.stringify(doc));
  return doc;
}
function clear() {
  fs.rmSync(state.pipelinesDir(), { recursive: true, force: true });
}

test('owner delivery is generation-scoped and independent of global status', () => {
  clear();
  process.env.SANTA_DASHBOARD_CHAT = '1';
  process.env.SANTA_CHAT_SID = 'chat';
  try {
    const persist = state.createPipelinePersister({ cwd: repoA, sessionId: 'tool' });
    const pipeline = { pipelineId: 'quick', status: 'completed', tasks: [{ id: 't', status: 'completed', liveLog: [], attempts: [] }] };
    const save = () => {
      persist(pipeline, true);
      return JSON.parse(fs.readFileSync(state.pipelineStatePath('quick'), 'utf8'));
    };
    const doc = save();
    assert.equal(doc.chat_sid, 'chat');
    assert.equal(doc.terminalSeq, 1);
    assert.ok(doc.terminalGen);
    const file = path.join(state.pipelinesDir(), 'quick.reported');
    assert.match(cli('status').out, /quick/);
    assert.ok(!fs.existsSync(file));
    assert.match(state.sessionPipelineReport(repoA), /quick/);
    const finish = state.reservePipelineReport(doc);
    assert.ok(finish);
    assert.equal(state.reservePipelineReport(doc), undefined);
    assert.equal(state.sessionPipelineReport(repoA), '');
    finish(false);
    assert.ok(!fs.existsSync(file));
    const old = state.reservePipelineReport(doc);
    assert.equal(save().terminalGen, doc.terminalGen);
    old(true);
    const marker = () => JSON.parse(fs.readFileSync(file));
    assert.equal(marker().owner_sid, 'chat');
    assert.equal(marker().terminalGen, doc.terminalGen);
    assert.equal(state.reservePipelineReport(save()), undefined);
    pipeline.status = 'running'; save();
    pipeline.status = 'completed'; pipeline.tasks[0].attempts.push({});
    const next = save();
    assert.equal(next.terminalSeq, 2);
    assert.notEqual(next.terminalGen, doc.terminalGen);
    state.reservePipelineReport(next)(true);
    old(true);
    assert.equal(state.reservePipelineReport(doc), undefined);
    assert.equal(marker().terminalGen, next.terminalGen);
  } finally {
    delete process.env.SANTA_CHAT_SID;
    delete process.env.SANTA_DASHBOARD_CHAT;
  }
});

test('T1: session-start reports only this repository; wait/status acknowledge, not the hook', () => {
  clear();
  put('finished', 'completed', { updated_at: Date.now() - 5000 });
  put('failed', 'failed', { updated_at: Date.now() - 4000 });
  put('gone', 'running', { runner_pid: deadPid, updated_at: Date.now() - 60000 });
  put('active', 'running');
  put('other', 'failed', { cwd: repoA, repositoryRoot: repoB }); // canonical root wins over cwd
  const first = cli('session-start');
  assert.equal(first.code, 0);
  for (const id of ['finished', 'failed', 'gone', 'active']) {
    assert.match(first.out, new RegExp(`name-${id} \\[${id}\\]`));
    assert.match(first.out, new RegExp(`wait ${id}`));
  }
  assert.doesNotMatch(first.out, /name-other/);
  assert.match(first.out, /runner_gone/);
  assert.match(first.out, /completed=1/);
  assert.match(first.out, /finished-at:/);
  assert.ok(first.out.indexOf('name-failed') < first.out.indexOf('name-finished'));
  assert.equal(cli('session-start').out, first.out, 'hook does not acknowledge');
  const before = fs.readFileSync(state.pipelineStatePath('finished'), 'utf8');
  assert.equal(cli('wait', 'finished').code, 0);
  assert.equal(fs.readFileSync(state.pipelineStatePath('finished'), 'utf8'), before, 'reader never rewrites runner state');
  assert.doesNotMatch(cli('session-start').out, /name-finished/);
  const marker = JSON.parse(fs.readFileSync(path.join(state.pipelinesDir(), 'finished.reported'), 'utf8'));
  assert.ok(marker.reported_at > 0);
  put('finished', 'completed', { updated_at: Date.now() + 1 });
  assert.doesNotMatch(cli('session-start').out, /name-finished/, 'same outcome remains reported');
  assert.equal(cli('wait', 'finished').code, 0);
  assert.equal(cli('wait', 'failed').code, 1);
  assert.doesNotMatch(cli('session-start').out, /name-failed/);
  assert.equal(cli('status').code, 0);
  const after = cli('session-start');
  assert.doesNotMatch(after.out, /name-gone/);
  assert.match(after.out, /name-active.*wait active/);
  clear();
  const idle = cli('session-start');
  assert.doesNotMatch(idle.out, /Pipeline follow-up|wait active/);
  assert.equal(idle.out, '');
});

test('T1: cancelled and legacy cwd fallback; bounded to ten, no git calls, 2000 states under 200ms', () => {
  clear();
  for (let i = 0; i < 2000; i++) put(`bulk${i}`, 'cancelled', {
    repositoryRoot: undefined, updated_at: 1000000 + i,
  });
  const start = performance.now();
  const block = state.sessionPipelineReport(path.join(repoA, 'nested'));
  const elapsed = performance.now() - start;
  assert.ok(elapsed < 200, `2000 state files: ${elapsed.toFixed(1)}ms`);
  assert.equal((block.match(/wait bulk/g) || []).length, 8);
  assert.equal(block.split('\n').length, 10, 'header and overflow footer count in the budget');
  assert.match(block.split('\n').at(-1), /1992 pipelines omitted; run status --all$/);
  assert.match(block, /bulk1999.*cancelled/);
  assert.doesNotMatch(block, /bulk1989/);
  console.log(`SF4 2000-state scan: ${elapsed.toFixed(1)}ms`);
});

test('suppressed owner wait points to both retained results', () => {
  clear();
  const owner = (...args) => runAs({ SANTA_CHAT_SID: 'owner', SANTA_DASHBOARD_CHAT: '1' }, ...args);
  put('old', 'completed', { chat_sid: 'owner', updated_at: Date.now() - 3 * 3600 * 1000 });
  put('recent', 'completed', { chat_sid: 'owner' });
  assert.match(owner('wait', 'old').out, /name-old.*COMPLETED/);
  assert.match(owner('wait', 'old').out, /already handled or pending for old.*status --all/);
  assert.doesNotMatch(owner('status').out, /name-old/);
  const all = owner('status', '--all').out;
  assert.match(all, /name-old/);
  assert.match(all, /name-recent/);
});

test('T2: status --all includes a result from three hours ago and acknowledges it', () => {
  clear();
  put('old', 'failed', { updated_at: Date.now() - 3 * 3600 * 1000 });
  put('current', 'running'); // avoid the existing empty-status browser opener
  assert.doesNotMatch(cli('status').out, /name-old/);
  assert.match(cli('session-start').out, /name-old/);
  const all = cli('status', '--all');
  assert.equal(all.code, 0);
  assert.match(all.out, /name-old/);
  assert.doesNotMatch(cli('session-start').out, /name-old/);
});

test('T1: report errors warn without failing session-start', () => {
  clear();
  fs.writeFileSync(state.pipelinesDir(), 'not a directory');
  try {
    const r = cli('session-start');
    assert.equal(r.code, 0);
    assert.doesNotMatch(r.out, /Pipeline follow-up/);
    assert.match(r.err, /pipeline report.*warning/i);
  } finally { fs.unlinkSync(state.pipelinesDir()); }
});

test('swarm and non-boss roles cannot reserve or settle a matching owner receipt', () => {
  clear();
  const owner = { SANTA_CHAT_SID: 'boss', SANTA_DASHBOARD_CHAT: '1' };
  const doc = put('boss-job', 'completed', { chat_sid: 'boss' });
  const base = path.join(state.pipelinesDir(), 'boss-job');
  const previous = process.env;
  try {
    for (const role of [{ SANTA_SWARM: '1' }, { SANTA_SWARM: '1', SANTA_ROLE: 'boss' },
      { SANTA_ROLE: 'worker' }, { SANTA_ROLE: 'checker' }, { SANTA_DASHBOARD_CHAT: '0' }]) {
      const extra = { ...owner, ...role };
      process.env = { ...env(), ...extra };
      assert.equal(state.reservePipelineReport(doc), undefined);
      assert.equal(state.sessionPipelineReport(repoA, []), '');
      assert.doesNotMatch(runAs(extra, 'session-start').out, /name-boss-job/);
      assert.match(runAs(extra, 'wait', 'boss-job').out, /name-boss-job.*COMPLETED/);
      assert.ok(!fs.existsSync(base + '.reported') && !fs.existsSync(base + '.wake'));
    }
    process.env = { ...env(), ...owner };
    const settle = state.reservePipelineReport(doc);
    process.env.SANTA_SWARM = '1';
    settle(true);
    assert.ok(!fs.existsSync(base + '.reported'));
    delete process.env.SANTA_SWARM;
    settle(false);
    assert.match(runAs(owner, 'session-start').out, /name-boss-job/);
    assert.ok(fs.existsSync(base + '.reported'));
  } finally { process.env = previous; }
});

test('real owner and foreign output: settlement, suppression, overflow and mixed timeout', () => {
  clear();
  const owner = (...args) => runAs({ SANTA_CHAT_SID: 'owner', SANTA_DASHBOARD_CHAT: '1' }, ...args);
  const foreign = (...args) => runAs({ SANTA_CHAT_SID: 'foreign' }, ...args);
  const marked = id => fs.existsSync(path.join(state.pipelinesDir(), id + '.reported'));
  const owned = { chat_sid: 'owner' };
  const doc = put('owned', 'completed', owned);
  assert.match(foreign('status').out, /name-owned/);
  assert.match(foreign('wait', 'owned').out, /name-owned.*COMPLETED/);
  assert.doesNotMatch(foreign('session-start').out, /name-owned/);
  assert.match(owner('status').out, /name-owned/);
  assert.ok(!marked('owned'));
  process.env.SANTA_DASHBOARD_CHAT = '1';
  process.env.SANTA_CHAT_SID = 'owner';
  const pending = state.reservePipelineReport(doc);
  delete process.env.SANTA_CHAT_SID;
  assert.ok(pending);
  const suppressed = owner('wait', 'owned');
  assert.equal(suppressed.code, 0);
  assert.match(suppressed.out, /already handled or pending for owned/);
  assert.doesNotMatch(suppressed.out, /COMPLETED/);
  assert.doesNotMatch(owner('session-start').out, /name-owned/);
  assert.ok(!marked('owned'));
  process.env.SANTA_CHAT_SID = 'owner';
  pending(false);
  delete process.env.SANTA_CHAT_SID;
  delete process.env.SANTA_DASHBOARD_CHAT;
  assert.match(owner('session-start').out, /name-owned/);
  assert.ok(marked('owned'));
  assert.match(owner('wait', 'owned').out, /already handled or pending/);
  put('done', 'completed', owned);
  put('busy', 'running', owned);
  const timed = owner('wait', 'done', 'busy', '--timeout', '1', '--interval', '100');
  assert.equal(timed.code, 124);
  assert.match(timed.out, /name-done.*COMPLETED[\s\S]*name-busy.*timed out/);
  assert.ok(marked('done') && !marked('busy'));
  clear();
  for (let i = 0; i < 9; i++) put(`row${i}`, 'completed', { ...owned, updated_at: 1000000 + i });
  const report = owner('session-start').out;
  assert.match(report, /omitted; run status --all/);
  assert.doesNotMatch(report, /name-row0/);
  assert.ok(!marked('row0') && marked('row1'));
});

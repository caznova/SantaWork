const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { randomUUID } = require('node:crypto');
const { spawnSync } = require('node:child_process');
const { withWorktreeMetadata, worktreeGit } = require('../mods/claude-mod/dist/supervisor/worktreeMetadata');
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
function fixture(t) {
  const repo = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'wt-lock-')));
  const r = spawnSync('git', ['init', '-q'], { cwd: repo, encoding: 'utf8' });
  assert.equal(r.status, 0, r.stderr);
  t.after(() => fs.rmSync(repo, { recursive: true, force: true }));
  return { repo, lock: path.join(repo, '.git/santa-worktree.lock') };
}
function owner(lock, pid = process.pid) {
  fs.mkdirSync(lock);
  const record = { pid, token: randomUUID() };
  fs.writeFileSync(path.join(lock, 'owner.json'), JSON.stringify(record));
  return record;
}

test('metadata lock: FIFO, independent repositories, bounded queue, error release', async t => {
  const a = fixture(t), b = fixture(t), order = [];
  let unlock, entered;
  const ready = new Promise(resolve => { entered = resolve; });
  const held = withWorktreeMetadata(a.repo, async () => {
    entered(); await new Promise(resolve => { unlock = resolve; });
  });
  await ready;
  try {
    await withWorktreeMetadata(b.repo, async () => { order.push('other'); }, 500);
    await assert.rejects(withWorktreeMetadata(a.repo, async () => { order.push('expired'); }, 100), /Timed out waiting for worktree metadata lock/);
    const queued = withWorktreeMetadata(a.repo, async () => { order.push('queued'); });
    unlock(); await held; await queued;
    assert.deepEqual(order, ['other', 'queued']);
    await assert.rejects(withWorktreeMetadata(a.repo, async () => { throw new Error('operation failed'); }), /operation failed/);
    assert.ok(!fs.existsSync(a.lock));
    await withWorktreeMetadata(a.repo, async () => {});
  } finally { unlock(); await held; }
});

for (const state of ['live', 'missing', 'malformed']) {
  test(`metadata lock: ${state} owner is never reclaimed on age`, async t => {
    const { repo, lock } = fixture(t);
    owner(lock);
    if (state === 'missing') fs.unlinkSync(path.join(lock, 'owner.json'));
    if (state === 'malformed') fs.writeFileSync(path.join(lock, 'owner.json'), '{');
    fs.utimesSync(lock, new Date(0), new Date(0));
    await assert.rejects(withWorktreeMetadata(repo, async () => assert.fail('must not enter'), 150), /Timed out waiting for worktree metadata lock/);
    assert.ok(fs.existsSync(lock));
  });
}

test('metadata lock: dead owner reclaimed atomically, stale second reaper cannot steal successor', async t => {
  const { repo, lock } = fixture(t);
  const child = spawnSync(process.execPath, ['-e', 'process.stdout.write(String(process.pid))'], { encoding: 'utf8' });
  assert.equal(child.status, 0);
  const pid = Number(child.stdout);
  assert.throws(() => process.kill(pid, 0), { code: 'ESRCH' });
  const stale = owner(lock, pid);
  await withWorktreeMetadata(repo, async () => {
    assert.equal(JSON.parse(fs.readFileSync(path.join(lock, 'owner.json'))).pid, process.pid);
  });
  const tombstone = `${lock}.dead-${stale.token}`;
  assert.ok(fs.existsSync(path.join(tombstone, 'owner.json')));
  const successor = owner(lock);
  // Simulate a paused contender resuming its already-read stale observation. The real
  // lock implementation must fail its rename and preserve the current live owner.
  const read = fs.readFileSync;
  let injected = false;
  fs.readFileSync = function(file, ...args) {
    if (String(file) === path.join(lock, 'owner.json') && !injected) {
      injected = true; return JSON.stringify(stale);
    }
    return read.call(this, file, ...args);
  };
  try {
    await assert.rejects(withWorktreeMetadata(repo, async () => assert.fail('stolen live lock'), 150), /Timed out/);
  } finally { fs.readFileSync = read; }
  assert.ok(injected);
  assert.deepEqual(JSON.parse(fs.readFileSync(path.join(lock, 'owner.json'))), successor);
});

test('metadata listing waits for writer, and symlink aliases share the queue', async t => {
  const { repo } = fixture(t), alias = repo + '-alias';
  fs.symlinkSync(repo, alias); t.after(() => fs.unlinkSync(alias));
  let entered, unlock, readDone = false;
  const ready = new Promise(resolve => { entered = resolve; });
  const writing = withWorktreeMetadata(repo, async () => {
    entered(); await new Promise(resolve => { unlock = resolve; });
  });
  await ready;
  const reading = worktreeGit(alias, ['worktree', 'list', '--porcelain']).then(() => { readDone = true; });
  try { await delay(100); assert.equal(readDone, false); }
  finally { unlock(); await writing; await reading; }
  assert.equal(readDone, true);
});

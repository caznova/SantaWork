// Real foreground CLI -> runner -> script workers, with a private HOME and repository per test.
const test = require('node:test'), assert = require('node:assert/strict');
const fs = require('node:fs'), os = require('node:os'), path = require('node:path');
const { spawn, spawnSync, execFileSync } = require('node:child_process');
const { cleanEnv } = require('./helpers/env');
const entry = path.resolve(__dirname, '../mods/claude-mod/dist/index.js');
const delay = ms => new Promise(r => setTimeout(r, ms));
async function until(check) {
  const end = Date.now() + 15000;
  while (Date.now() < end) { if (check()) return; await delay(25); }
  assert.ok(check(), 'condition not reached before deadline');
}
function fixture(t) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'exclusive-')));
  const home = path.join(dir, 'home'), repo = path.join(dir, 'repo');
  for (const p of [home, repo, path.join(dir, 'config')]) fs.mkdirSync(p);
  const rotation = [{ provider: 'a', model: 'stub', weight: 1 }];
  fs.writeFileSync(path.join(dir, 'config/santaclaude.json'), JSON.stringify({ mode_routes: { fast: { rotation } }, shared_pool: { rotation } }));
  const env = cleanEnv({ HOME: home, CLAUDE_CONFIG_DIR: home, XDG_DATA_HOME: home,
    SANTACLAUDE_ROOT: dir, SANTA_NO_DELEGATE: '1', SANTA_STUDIO_HOST: '127.0.0.1',
    SANTA_WORKER_MEMORY_PORT: '1', SANTA_SKILL_RESOLVER_PORT: '1' });
  execFileSync('git', ['init', '-q'], { cwd: repo, env });
  execFileSync('git', ['-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'initial', '--allow-empty'], { cwd: repo, env });
  const children = [], read = file => JSON.parse(fs.readFileSync(file, 'utf8'));
  const file = name => path.join(home, name), has = name => fs.existsSync(file(name));
  const lock = key => file('.santaclaude/locks/exclusive-' + key);
  const stamp = name => read(file(name));
  const task = (id, exclusive, extra = {}) => ({ id, exclusive, type: 'script_only', worktree: 'none',
    command: `${JSON.stringify(process.execPath)} -e ${JSON.stringify(`const fs=require('fs'),p=process.env.HOME+'/'; fs.writeFileSync(p+'${id}.start',JSON.stringify(Date.now())); const timer=setInterval(()=>{if(fs.existsSync(p+'${id}.go')){clearInterval(timer);fs.writeFileSync(p+'${id}.end',JSON.stringify(Date.now()));}},25);`)}`, ...extra });
  const run = (id, tasks, parallel = 4, extraEnv = {}) => {
    const spec = path.join(dir, id + '.json'); fs.writeFileSync(spec, JSON.stringify({ tasks }));
    const child = spawn(process.execPath, [entry, 'run', spec, '--foreground', '--pipeline-id', id, '--parallel', String(parallel)],
      { cwd: repo, env: { ...env, ...extraEnv }, stdio: ['ignore', 'pipe', 'pipe'] });
    let text = ''; child.stdout.on('data', d => { text += d; }); child.stderr.on('data', d => { text += d; });
    const closed = new Promise(resolve => child.once('close', (code, signal) => resolve({ code, signal })));
    const state = () => { try { return read(file('.santaclaude/pipelines/' + id + '.json')); } catch { return null; } };
    const result = { child, closed, state, text: () => text, cancel: taskId => {
      const r = spawnSync(process.execPath, [entry, 'cancel', id, ...(taskId ? ['--task', taskId] : []), '--reason', 'test stop'], { cwd: repo, env, encoding: 'utf8', timeout: 10000 });
      assert.ifError(r.error); assert.equal(r.status, 0, r.stderr + r.stdout);
    } }; children.push(result); return result;
  };
  t.after(async () => {
    for (const c of children) if (c.child.exitCode === null && c.child.signalCode === null) c.child.kill('SIGTERM');
    await Promise.all(children.map(c => c.closed)); fs.rmSync(dir, { recursive: true, force: true });
  });
  const owner = (key, runnerPid) => {
    fs.mkdirSync(lock(key), { recursive: true });
    fs.writeFileSync(path.join(lock(key), 'owner.json'), JSON.stringify({ runnerPid, pipelineId: 'holder', taskId: 'held', acquiredAt: '2026-01-01T00:00:00Z' }));
  };
  const waiting = (r, id, key, holder) => r.state()?.tasks.find(t => t.id === id)?.live_log.some(l => l === `⏳ waiting for exclusive "${key}" held by ${holder}`);
  return { dir, home, env, repo, run, task, lock, owner, waiting, has, stamp, read, file,
    go: id => fs.writeFileSync(file(id + '.go'), '') };
}
async function completed(r) { await r.closed; assert.equal(r.state()?.status, 'completed', r.text()); }

for (const samePipeline of [false, true]) test(`same key serializes (same pipeline=${samePipeline})`, { timeout: 30000 }, async t => {
  const f = fixture(t), a = f.run('one', [f.task('a', true), ...(samePipeline ? [f.task('b', 'default')] : [])]);
  await until(() => f.has('a.start'));
  const b = samePipeline ? a : f.run('two', [f.task('b', 'default')]);
  await until(() => f.waiting(b, 'b', 'default', 'one/a'));
  assert.equal(f.has('b.start'), false);
  assert.equal(fs.existsSync(f.file('.santaclaude/scratch/' + (samePipeline ? 'one' : 'two') + '/b')), false, 'waiting must precede preparation');
  const owner = f.read(path.join(f.lock('default'), 'owner.json'));
  assert.equal(owner.runnerPid, a.child.pid); assert.equal(owner.pipelineId, 'one'); assert.equal(owner.taskId, 'a'); assert.ok(Date.parse(owner.acquiredAt));
  f.go('a'); await until(() => f.has('b.start')); f.go('b');
  await completed(a); await completed(b);
  assert.ok(f.stamp('a.end') <= f.stamp('b.start')); assert.equal(fs.existsSync(f.lock('default')), false);
});

test('different keys overlap across pipelines and same-pipeline waiters consume no slots', { timeout: 30000 }, async t => {
  const f = fixture(t), a = f.run('one', [f.task('a', 'host-a')]);
  await until(() => f.has('a.start'));
  const b = f.run('two', [f.task('wait1', 'host-a'), f.task('wait2', 'host-a'), f.task('b', 'host-b'), f.task('plain', undefined)], 1);
  await until(() => f.has('b.start'));
  await until(() => f.waiting(b, 'wait1', 'host-a', 'one/a') && f.waiting(b, 'wait2', 'host-a', 'one/a'));
  f.go('b'); await until(() => f.has('plain.start')); f.go('plain');
  assert.equal(f.has('a.end'), false); assert.ok(f.stamp('b.start') >= f.stamp('a.start'));
  b.cancel('wait1'); await until(() => b.state()?.tasks.find(t => t.id === 'wait1')?.status === 'failed');
  b.cancel('wait2'); await b.closed;
  assert.equal(f.has('wait1.start'), false); assert.equal(f.has('wait2.start'), false);
  f.go('a'); await completed(a); assert.ok(f.stamp('b.end') <= f.stamp('a.end'));
});

test('dead owner is atomically reclaimed by competing pipelines; live owner is not', { timeout: 30000 }, async t => {
  const f = fixture(t), deadPid = spawnSync(process.execPath, ['-e', ''], { env: f.env }).pid;
  f.owner('deploy', deadPid); f.owner('live', process.pid);
  const a = f.run('one', [f.task('a', 'deploy'), f.task('live', 'live')]);
  const b = f.run('two', [f.task('b', 'deploy')]);
  await until(() => f.has('a.start') || f.has('b.start'));
  const first = f.has('a.start') ? 'a' : 'b', second = first === 'a' ? 'b' : 'a';
  await until(() => f.waiting(first === 'a' ? b : a, second, 'deploy', first === 'a' ? 'one/a' : 'two/b'));
  assert.equal(f.has(second + '.start'), false); f.go(first);
  await until(() => f.has(second + '.start')); f.go(second);
  await until(() => f.waiting(a, 'live', 'live', 'holder/held'));
  assert.equal(f.has('live.start'), false); assert.equal(f.read(path.join(f.lock('live'), 'owner.json')).runnerPid, process.pid);
  a.cancel('live'); await a.closed; await completed(b);
  assert.ok(f.stamp(first + '.end') <= f.stamp(second + '.start'));
  assert.equal(fs.existsSync(f.lock('deploy')), false); assert.equal(fs.existsSync(f.lock('live')), true);
});

test('a paused stale reaper cannot rename the replacement live owner', { timeout: 30000 }, async t => {
  const f = fixture(t), deadPid = spawnSync(process.execPath, ['-e', ''], { env: f.env }).pid;
  f.owner('deploy', deadPid);
  // Interpose only the filesystem boundary: both real runners still use the production lock.
  const hook = path.join(f.dir, 'pause.cjs');
  fs.writeFileSync(hook, `const fs=require('fs'),rename=fs.renameSync; fs.renameSync=function(from,to){
    if(String(from).endsWith('/exclusive-deploy')){
      fs.writeFileSync(process.env.HOME+'/observed',''); const end=Date.now()+12000;
      while(!fs.existsSync(process.env.HOME+'/resume')) { if(Date.now()>end) throw Error('pause timed out'); Atomics.wait(new Int32Array(new SharedArrayBuffer(4)),0,0,25); }
    } return rename.apply(this,arguments); };`);
  const a = f.run('one', [f.task('a', 'deploy')], 4, { NODE_OPTIONS: '--require=' + hook });
  await until(() => f.has('observed'));
  const b = f.run('two', [f.task('b', 'deploy')]); await until(() => f.has('b.start'));
  fs.writeFileSync(f.file('resume'), '');
  await until(() => f.waiting(a, 'a', 'deploy', 'two/b'));
  assert.equal(f.has('a.start'), false); assert.equal(f.read(path.join(f.lock('deploy'), 'owner.json')).runnerPid, b.child.pid);
  f.go('b'); await completed(b); await until(() => f.has('a.start')); f.go('a'); await completed(a);
  assert.ok(f.stamp('b.end') <= f.stamp('a.start'));
});

for (const end of ['failure', 'cancel', 'shutdown']) test(`lock releases after ${end}`, { timeout: 30000 }, async t => {
  const f = fixture(t), task = f.task('a', 'deploy');
  if (end === 'failure') task.command += '; exit 7';
  const a = f.run('one', [task]); await until(() => f.has('a.start'));
  assert.equal(fs.existsSync(f.lock('deploy')), true);
  if (end === 'failure') f.go('a'); else if (end === 'cancel') a.cancel(); else a.child.kill('SIGTERM');
  await a.closed; assert.equal(fs.existsSync(f.lock('deploy')), false, 'release, not recovery by the next runner');
  const b = f.run('two', [f.task('b', 'deploy')]); await until(() => f.has('b.start')); f.go('b'); await completed(b);
  assert.equal(fs.existsSync(f.lock('deploy')), false);
});

test('claim follows dependencies and precedes git worktree preparation; preparation errors release it', { timeout: 30000 }, async t => {
  const f = fixture(t);
  fs.mkdirSync(path.join(f.repo, '.worktrees/task_bad'), { recursive: true });
  fs.writeFileSync(path.join(f.repo, '.worktrees/task_bad/foreign'), 'not a worktree');
  const a = f.run('one', [f.task('dep', undefined), f.task('bad', 'main-checkout', { worktree: undefined, continueWorktree: true, dependsOn: ['dep'] })]);
  await until(() => f.has('dep.start')); assert.equal(fs.existsSync(f.lock('main-checkout')), false);
  const b = f.run('two', [f.task('b', 'main-checkout')]); await until(() => f.has('b.start'));
  f.go('dep'); await until(() => f.waiting(a, 'bad', 'main-checkout', 'two/b'));
  assert.equal(a.state().tasks.find(t => t.id === 'bad').status, 'pending');
  f.go('b'); await completed(b); await a.closed;
  assert.equal(a.state().tasks.find(t => t.id === 'bad').status, 'failed', a.text());
  assert.match(a.text(), /refus|not.*worktree|foreign/i); assert.equal(fs.existsSync(f.lock('main-checkout')), false);
});

for (const value of [false, null, 1, {}, [], '', '../escape', 'a b', 'a'.repeat(65)]) test(`exclusive validation rejects ${JSON.stringify(value)}`, { timeout: 20000 }, async t => {
  const f = fixture(t), r = f.run('invalid', [f.task('bad', value, { command: 'true' })]);
  await r.closed; assert.match(r.text(), /🎅 spec task "bad".*exclusive/); assert.equal(r.state(), null);
});

// MF5: exercise the real foreground CLI/runner; only model executables are stubs.
const { test, retainFixture } = require('./helpers/retained_fixture');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn, spawnSync } = require('node:child_process');
const { cleanEnv } = require('./helpers/env');
const entry = path.resolve(__dirname, '../mods/claude-mod/dist/index.js');
const alive = pid => { try { process.kill(pid, 0); return true; } catch { return false; } };
async function until(check, ms = 10000) {
  const end = Date.now() + ms;
  while (Date.now() < end) { if (check()) return; await new Promise(r => setTimeout(r, 25)); }
  assert.ok(check(), 'condition did not become true before deadline');
}
function fixture(t, tasks, config = {}, blocking = 'exec sleep 60') {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'swarm-cancel-'));
  const home = path.join(dir, 'home'), root = path.join(dir, 'root'), bin = path.join(dir, 'bin');
  for (const p of [home, path.join(root, 'config'), bin]) fs.mkdirSync(p, { recursive: true });
  const rotation = ['first', 'second'].map(model => ({ provider: 'a', model, weight: 1 }));
  fs.writeFileSync(path.join(root, 'config/santawork.json'), JSON.stringify({
    mode_routes: { fast: { rotation } }, shared_pool: { rotation },
    engine_policy: { step_timeout_seconds: 60, ...config },
  }));
  const launchesFile = path.join(dir, 'launches');
  fs.writeFileSync(path.join(bin, 'maki'), `#!/bin/sh
m=""; prev=""; for a in "$@"; do [ "$prev" = "--model" ] && m="\${a#9router/}"; m="\${m#a/}"; prev="$a"; done
printf '%s %s %s\\n' "$$" "$SANTA_TASK_ID" "$m" >> '${launchesFile}'
if [ "$m" = first ] && [ "$SANTA_TASK_ID" != t3 ]; then ${blocking}; fi
printf '%s\\n' '{"type":"result","subtype":"success","is_error":false,"result":"done"}'
`, { mode: 0o755 });
  const spec = path.join(dir, 'spec.json');
  fs.writeFileSync(spec, JSON.stringify({ name: 'cancel-test', mode: 'fast', tasks: tasks.map(task => ({
    type: 'llm_worker', prompt: 'fixture', provider: 'a', model: 'first', ...task,
  })) }));
  const env = cleanEnv({ HOME: home, CLAUDE_CONFIG_DIR: home, SANTACLAUDE_ROOT: root,
    PATH: `${bin}:${process.env.PATH}`, SANTA_NO_DELEGATE: '1', SANTA_STUDIO_HOST: '127.0.0.1',
    SANTA_WORKER_MEMORY_PORT: '1', SANTA_SKILL_RESOLVER_PORT: '1', CLAUDE_SESSION_ID: '', SANTA_PARENT_SESSION: '' });
  const child = spawn(process.execPath, [entry, 'run', spec, '--foreground', '--pipeline-id', 'pipe_cancel'], {
    cwd: dir, env, stdio: ['ignore', 'pipe', 'pipe'],
  });
  let output = '';
  child.stdout.on('data', d => { output += d; }); child.stderr.on('data', d => { output += d; });
  const closed = new Promise(resolve => child.once('close', (code, signal) => resolve({ code, signal })));
  const launches = () => fs.existsSync(launchesFile) ? fs.readFileSync(launchesFile, 'utf8').trim().split('\n').filter(Boolean).map(l => {
    const [pid, task, model] = l.split(' '); return { pid: Number(pid), task, model };
  }) : [];
  const cleanup = retainFixture(t, dir);
  t.after(async () => {
    if (child.exitCode === null && child.signalCode === null) child.kill('SIGKILL');
    await closed;
    // Only PIDs spawned by this fixture (and their own groups), never name/pattern matches.
    for (const { pid } of launches()) if (alive(pid)) { try { process.kill(-pid, 'SIGKILL'); } catch {} }
    await until(() => launches().every(({ pid }) => !alive(pid)));
    cleanup();
  });
  const stateFile = path.join(home, '.santawork/pipelines/pipe_cancel.json');
  return { child, closed, launches, stateFile, dir, env, output: () => output,
    cancel: (...args) => spawnSync(process.execPath, [entry, 'cancel', 'pipe_cancel', ...args], { cwd: dir, env, encoding: 'utf8', timeout: 5000 }),
    state: () => JSON.parse(fs.readFileSync(stateFile, 'utf8')),
    ledger: () => fs.readFileSync(path.join(home, '.santawork/model-attempts.jsonl'), 'utf8').trim().split('\n').map(JSON.parse),
  };
}

test('task cancel kills once without relay, aborts ledger and fails dependents while independent work completes', { timeout: 20000 }, async t => {
  const f = fixture(t, [{ id: 't1' }, { id: 't2', dependsOn: ['t1'] }, { id: 't3' },
    { id: 'grandchild', dependsOn: ['child'] }, { id: 'child', dependsOn: ['t2'] }]);
  await until(() => f.launches().some(l => l.task === 't1'));
  const request = f.cancel('--task', 't1', '--reason', 'test stop');
  assert.equal(request.status, 0, request.stderr);
  assert.match(request.stdout, /Cancellation requested/);
  await until(() => f.child.exitCode !== null, 5000);
  assert.notEqual((await f.closed).code, 0);
  assert.equal(f.launches().filter(l => l.task === 't1').length, 1);
  assert.ok(f.launches().every(l => !alive(l.pid)));
  const attempt = f.ledger().find(l => l.task_id === 't1');
  assert.equal(attempt.outcome, 'aborted');
  assert.equal(attempt.reason, 'cancelled by cli: test stop');
  assert.equal(attempt.relay_to, null);
  const [t1, t2, t3] = f.state().tasks;
  assert.equal(t1.status, 'failed'); assert.match(t1.live_log.join('\n'), /⛔ Cancelled by cli: test stop/);
  assert.equal(t2.status, 'failed'); assert.match(t2.live_log.join('\n'), /❌ Cancelled: upstream t1 was cancelled \(test stop\)/);
  assert.equal(t3.status, 'completed');
  for (const dependent of f.state().tasks.slice(3)) {
    assert.equal(dependent.status, 'failed');
    assert.match(dependent.live_log.join('\n'), /upstream t1 was cancelled \(test stop\)/);
  }
  assert.match(fs.readFileSync(t1.log_file, 'utf8'), /Cancelled by cli: test stop/);
  assert.ok(!fs.existsSync(f.stateFile.replace(/\.json$/, '.cancel.json')));
});

test('cancellation survives noisy SIGTERM cleanup and forced SIGKILL with one attributed attempt', { timeout: 20000 }, async t => {
  const f = fixture(t, [{ id: 't1' }], {}, `trap 'printf "cleanup\\\\n%.0s" 1 2 3 4 5 6 7 8 9 10' TERM; while :; do sleep 1; done`);
  await until(() => f.launches().length === 1);
  assert.equal(f.cancel('--reason', 'forced stop').status, 0);
  await until(() => f.child.exitCode !== null, 5000);
  assert.notEqual((await f.closed).code, 0);
  assert.ok(f.launches().every(l => !alive(l.pid)));
  assert.equal(f.ledger().length, 1);
  assert.equal(f.ledger()[0].reason, 'cancelled by cli: forced stop');
  assert.match(f.state().tasks[0].live_log.join('\n'), /⛔ Cancelled by cli: forced stop/);
});

test('separate queued stops retain both operators and reasons after marker consumption', { timeout: 20000 }, async t => {
  const f = fixture(t, [{ id: 't1' }, { id: 't2', dependsOn: ['t1'] }, { id: 't4', dependsOn: ['t1'] }]);
  await until(() => f.launches().length === 1);
  f.env.CLAUDE_SESSION_ID = 'boss-test';
  for (const id of ['t2', 't4']) {
    assert.equal(f.cancel('--task', id, '--reason', `stop ${id}`).status, 0);
    await until(() => f.state().tasks.find(t => t.id === id).status === 'failed');
  }
  for (const id of ['t2', 't4']) {
    const task = f.state().tasks.find(t => t.id === id);
    assert.match(task.live_log.join('\n'), new RegExp(`Cancelled by cli \\(boss-test\\): stop ${id}`));
    assert.deepEqual(task.cancellation, { task: id, by: 'cli (boss-test)', reason: `stop ${id}`, at: task.cancellation?.at });
    assert.match(task.cancellation.at, /^\d{4}-.*Z$/);
  }
  assert.equal(f.cancel('--reason', 'cleanup').status, 0);
  await until(() => f.child.exitCode !== null, 5000);
});

test('pipeline cancel stops all running workers and pending tasks, consumes marker and exits nonzero', { timeout: 20000 }, async t => {
  const f = fixture(t, [{ id: 't1' }, { id: 't2' }, { id: 'later', dependsOn: ['t1'] }]);
  await until(() => f.launches().length === 2);
  assert.equal(f.cancel('--reason', 'pipeline stop').status, 0);
  await until(() => f.child.exitCode !== null, 5000);
  assert.notEqual((await f.closed).code, 0);
  assert.equal(f.launches().length, 2);
  assert.ok(f.launches().every(l => !alive(l.pid)));
  assert.equal(f.state().status, 'failed');
  for (const task of f.state().tasks) {
    assert.equal(task.status, 'failed');
    assert.match(task.live_log.join('\n'), task.id === 'later'
      ? /⛔ Cancelled before start: pipeline stop/ : /⛔ Cancelled by cli: pipeline stop/);
  }
  assert.ok(f.ledger().every(l => l.outcome === 'aborted' && l.reason === 'cancelled by cli: pipeline stop' && l.relay_to === null));
  assert.ok(!fs.existsSync(f.stateFile.replace(/\.json$/, '.cancel.json')));
});

test('queued cancellation never spawns even while a CLI slot stays occupied', { timeout: 20000 }, async t => {
  // Establish the holder before admitting t2; ready-task prep no longer implies spawn order.
  const f = fixture(t, [{ id: 't1' }, { id: 't2', dependsOn: ['gate'] }, { id: 'later', dependsOn: ['t2'] },
    { id: 'gate', type: 'script_only', command: 'while test ! -s "$(dirname "$HOME")/launches"; do sleep 0.02; done' }],
    { cli_concurrency: { maki: 1 } });
  await until(() => f.launches().length === 1 && f.state().tasks[1].live_log.some(l => l.includes('waiting for a maki slot')));
  assert.equal(f.cancel('--task', 't2', '--reason', 'queued stop').status, 0);
  await until(() => f.state().tasks[1].status === 'failed', 5000);
  assert.match(f.state().tasks[1].live_log.join('\n'), /Cancelled by cli: queued stop/);
  await until(() => f.state().tasks[2].status === 'failed', 2000);
  assert.match(f.state().tasks[2].live_log.join('\n'), /upstream t2 was cancelled \(queued stop\)/);
  assert.deepEqual(f.launches().map(l => l.task), ['t1']);
  assert.equal(f.cancel('--reason', 'cleanup').status, 0);
  await until(() => f.child.exitCode !== null, 5000);
});

test('pipeline cancel kills a script tree too and preserves the operator reason', { timeout: 20000 }, async t => {
  const f = fixture(t, [{ id: 't1', type: 'script_only', command: 'exec maki -p --model first' }]);
  await until(() => f.launches().length === 1);
  assert.equal(f.cancel('--reason', 'script stop').status, 0);
  await until(() => f.child.exitCode !== null, 5000);
  assert.notEqual((await f.closed).code, 0);
  assert.ok(f.launches().every(l => !alive(l.pid)));
  assert.equal(f.state().tasks[0].status, 'failed');
  assert.match(f.state().tasks[0].live_log.join('\n'), /Cancelled by cli: script stop/);
  assert.match(fs.readFileSync(f.state().tasks[0].log_file, 'utf8'), /Cancelled by cli: script stop/);
});

test('cancel refuses invalid requests without changing state or writing markers', { timeout: 20000 }, async t => {
  const f = fixture(t, [{ id: 't1' }]);
  await until(() => f.launches().length === 1);
  for (const args of [[], ['--reason', ''], ['--reason', 'x'.repeat(201)], ['--task', 'missing', '--reason', 'stop']]) {
    const result = f.cancel(...args);
    assert.notEqual(result.status, 0, result.stdout);
    assert.ok(!fs.existsSync(f.stateFile.replace(/\.json$/, '.cancel.json')));
  }
  for (const [name, state, expected] of [
    ['unknown', null, /unknown pipeline/],
    ['finished', { status: 'completed', runner_pid: f.child.pid }, /finished/],
    ['dead', { status: 'running', runner_pid: 2147483647 }, /runner is not alive/],
    ['task-done', { status: 'running', runner_pid: f.child.pid, tasks: [{ id: 'done', status: 'failed' }] }, /task done is finished/],
  ]) {
    const file = path.join(path.dirname(f.stateFile), `${name}.json`);
    const body = JSON.stringify(state);
    if (state) fs.writeFileSync(file, body);
    const r = spawnSync(process.execPath, [entry, 'cancel', name, '--task', 'done', '--reason', 'stop'], { cwd: f.dir, env: f.env, encoding: 'utf8' });
    assert.notEqual(r.status, 0); assert.match(r.stdout, expected);
    assert.ok(!fs.existsSync(file.replace(/\.json$/, '.cancel.json')));
    if (state) assert.equal(fs.readFileSync(file, 'utf8'), body);
  }
});

test('operator request sidecars are not reported as pipelines', { timeout: 20000 }, async t => {
  const f = fixture(t, [{ id: 't1' }]);
  await until(() => f.launches().length === 1);
  for (const name of ['other.cancel.json', 'other.json.123.relay.json']) {
    fs.writeFileSync(path.join(path.dirname(f.stateFile), name), JSON.stringify({ task: 't1', by: 'cli', reason: 'stop' }));
  }
  const read = spawnSync(process.execPath, ['-e', `console.log(JSON.stringify(require(${JSON.stringify(path.join(path.dirname(entry), 'supervisor/pipelineState.js'))}).readPipelineSnapshots().map(p => p.pipelineId)))`], { env: f.env, encoding: 'utf8' });
  assert.equal(read.status, 0, read.stderr);
  assert.deepEqual(JSON.parse(read.stdout), ['pipe_cancel']);
});

test('dashboard relay marker attributes aborted attempt and still relays', { timeout: 20000 }, async t => {
  const f = fixture(t, [{ id: 't1' }]);
  await until(() => f.launches().length === 1);
  const { pid } = f.launches()[0];
  const marker = `${f.stateFile}.${pid}.relay.json`;
  fs.writeFileSync(marker, JSON.stringify({ task: 't1', pid, action: 'relay', by: 'dashboard', reason: 'killed from the dashboard', at: new Date().toISOString() }));
  process.kill(-pid, 'SIGKILL');
  await until(() => f.child.exitCode !== null, 10000);
  assert.equal((await f.closed).code, 0, f.output());
  const [first, second] = f.ledger();
  assert.equal(first.outcome, 'aborted');
  assert.equal(first.reason, 'killed from the dashboard (relay)');
  assert.equal(first.relay_to, 'a/second'); assert.equal(second.outcome, 'ok');
  assert.deepEqual(f.launches().map(l => l.model), ['first', 'second']);
  assert.equal(f.state().status, 'completed');
  assert.ok(!fs.existsSync(marker));
});

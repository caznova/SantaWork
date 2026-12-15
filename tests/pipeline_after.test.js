// Exercise the real CLI/runner with isolated HOME, state files and git repositories.
const test = require('node:test'), assert = require('node:assert/strict');
const fs = require('node:fs'), os = require('node:os'), path = require('node:path');
const { spawn, spawnSync, execFileSync } = require('node:child_process');
const { cleanEnv } = require('./helpers/env');
const entry = path.resolve(__dirname, '../mods/claude-mod/dist/index.js');
const delay = ms => new Promise(r => setTimeout(r, ms));
async function until(check, label) {
  const deadline = Date.now() + 15000;
  while (Date.now() < deadline) { const value = check(); if (value) return value; await delay(25); }
  assert.fail(`timed out: ${label}`);
}
function fixture(t) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'pipeline-after-')));
  const home = path.join(dir, 'home'), repo = path.join(dir, 'repo'), children = [];
  for (const p of [home, repo, path.join(dir, 'config'), path.join(home, '.santaclaude/pipelines')]) fs.mkdirSync(p, { recursive: true });
  const env = cleanEnv({ HOME: home, CLAUDE_CONFIG_DIR: home, SANTACLAUDE_ROOT: dir, SANTA_NO_DELEGATE: '1',
    SANTA_STUDIO_HOST: '127.0.0.1', SANTA_WORKER_MEMORY_PORT: '1', SANTA_SKILL_RESOLVER_PORT: '1', SANTA_WAIT_GONE_GRACE_MS: '300' });
  execFileSync('git', ['init', '-q', repo], { env });
  execFileSync('git', ['-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'initial', '--allow-empty'], { cwd: repo, env });
  const rotation = [{ provider: 'a', model: 'stub', weight: 1 }];
  fs.writeFileSync(path.join(dir, 'config/santaclaude.json'), JSON.stringify({ mode_routes: { fast: { rotation } }, shared_pool: { rotation } }));
  const file = id => path.join(home, '.santaclaude/pipelines', id + '.json');
  const state = id => { try { return JSON.parse(fs.readFileSync(file(id), 'utf8')); } catch { return null; } };
  const write = (id, status = 'running', runner_pid = process.pid) => {
    fs.writeFileSync(file(id) + '.tmp', JSON.stringify({ pipelineId: id, name: id, status, runner_pid, tasks: [] }));
    fs.renameSync(file(id) + '.tmp', file(id));
  };
  const cli = (...args) => {
    const child = spawn(process.execPath, [entry, ...args], { cwd: repo, env, stdio: ['ignore', 'pipe', 'pipe'] });
    let text = ''; child.stdout.on('data', b => { text += b; }); child.stderr.on('data', b => { text += b; });
    const done = new Promise(resolve => child.on('close', code => resolve({ code, text })));
    children.push({ child, done }); return { child, done };
  };
  const run = (spec = {}, args = []) => {
    fs.writeFileSync(path.join(dir, 'spec.json'), JSON.stringify({ mode: 'fast', tasks: [
      { id: 's', type: 'script_only', worktree: 'none', command: 'date +%s > "$HOME/started"' },
    ], ...spec }));
    return cli('run', path.join(dir, 'spec.json'), '--foreground', '--pipeline-id', 'pipe_b', ...args);
  };
  t.after(async () => {
    for (const { child } of children) if (child.exitCode === null && child.signalCode === null) child.kill('SIGTERM');
    await Promise.all(children.map(c => c.done)); fs.rmSync(dir, { recursive: true, force: true });
  });
  const waiting = () => state('pipe_b')?.tasks.every(t => t.live_log.some(l => l.includes('waiting for pipeline')));
  return { home, file, state, write, cli, run, waiting, started: () => fs.existsSync(path.join(home, 'started')),
    firstStartAt: () => fs.statSync(path.join(home, 'started')).mtimeMs };
}

test('after merges spec and repeated CLI ids; no preparation/slot/worker until all upstreams complete', async t => {
  const f = fixture(t); for (const id of ['a', 'c', 'd']) f.write(id);
  const run = f.run({ after: ['a'] }, ['--after', 'c', '--after', 'd', '--parallel', '1']);
  await until(f.waiting, 'visible after gate');
  assert.equal(f.started(), false);
  assert.equal(fs.existsSync(path.join(f.home, '.santaclaude/scratch/pipe_b')), false);
  assert.equal(fs.existsSync(path.join(f.home, '.santaclaude/slots')), false);
  assert.deepEqual(f.state('pipe_b').after, ['a', 'c', 'd']);
  f.write('a', 'completed'); f.write('c', 'completed');
  await delay(2200); assert.equal(f.started(), false, 'must still wait for d');
  const now = Date.now(); f.write('d', 'completed');
  await until(f.started, 'first task start marker');
  const startLatency = f.firstStartAt() - now;
  const r = await run.done;
  assert.equal(f.state('pipe_b').status, 'completed', r.text);
  assert.ok(startLatency >= 0 && startLatency < 2600,
    `first task start after ${startLatency}ms: one 2s interval plus scheduling/I/O allowance`);
});

for (const status of ['failed', 'cancelled']) for (const policy of ['completed', 'finished']) {
  test(`afterPolicy ${policy} with upstream ${status}`, async t => {
    const f = fixture(t); f.write('a');
    const run = f.run({ after: ['a'], afterPolicy: policy });
    await until(f.waiting, 'waiting before terminal transition'); f.write('a', status);
    const r = await run.done, state = f.state('pipe_b');
    assert.equal(state.status, policy === 'completed' ? 'failed' : 'completed', r.text);
    assert.equal(f.started(), policy === 'finished');
    assert.match(state.tasks[0].live_log.join('\n'), new RegExp(`after-pipeline a ended ${status.toUpperCase()}`));
    if (policy === 'completed') assert.match(state.tasks[0].live_log.join('\n'), /⛔ Blocked:/);
  });
}

for (const policy of ['completed', 'finished']) test(`after handles runner death with gone grace (${policy})`, async t => {
  const f = fixture(t), upstream = spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)']);
  const exited = new Promise(r => upstream.on('close', r));
  t.after(async () => { if (upstream.exitCode === null) upstream.kill('SIGTERM'); await exited; });
  f.write('a', 'running', upstream.pid);
  const run = f.run({ after: ['a'], afterPolicy: policy }); await until(f.waiting, 'alive upstream');
  upstream.kill('SIGTERM'); await exited;
  const r = await run.done;
  assert.equal(f.started(), policy === 'finished', r.text);
  assert.match(f.state('pipe_b').tasks[0].live_log.join('\n'), /after-pipeline a ended RUNNER GONE/);
});

test('pipeline cancellation while waiting is terminal and never starts work', async t => {
  const f = fixture(t); f.write('a'); const run = f.run({ after: ['a'] });
  await until(f.waiting, 'waiting before cancel');
  const cancel = await f.cli('cancel', 'pipe_b', '--reason', 'stop waiting').done;
  assert.equal(cancel.code, 0, cancel.text); await run.done;
  assert.equal(f.state('pipe_b').status, 'failed'); assert.equal(f.started(), false);
  assert.match(f.state('pipe_b').tasks[0].live_log.join('\n'), /Cancelled before start: stop waiting/);
});

for (const [label, spec, args, error] of [
  ['not array', { after: 'a' }, [], /after.*array/],
  ['invalid id', { after: ['../a'] }, [], /after.*invalid/],
  ['non-string', { after: [1] }, [], /after.*invalid/],
  ['empty id', { after: [''] }, [], /after.*invalid/],
  ['missing state', { after: ['missing'] }, [], /after.*state file/],
  ['self', { after: ['pipe_b'] }, [], /after.*itself/],
  ['limit', { after: Array(21).fill('a') }, [], /after.*20/],
  ['policy', { afterPolicy: 'always' }, [], /afterPolicy/],
  ['null policy', { afterPolicy: null }, [], /afterPolicy/],
  ['missing CLI value', {}, ['--after'], /after.*requires/],
  ['flag as CLI value', {}, ['--after', '--parallel', '1'], /after.*requires/],
]) test(`after launch validation: ${label}`, async t => {
  const f = fixture(t); f.write('a'); const r = await f.run(spec, args).done;
  assert.match(r.text, /🎅 spec/); assert.match(r.text, error); assert.equal(f.state('pipe_b'), null);
});

for (const any of [false, true]) test(`multi-id wait ${any ? '--any' : 'all'}, summaries and failure exit`, async t => {
  const f = fixture(t); f.write('a'); f.write('c', 'failed');
  const wait = f.cli('wait', 'a', 'c', ...(any ? ['--any'] : []), '--interval', '50', '--timeout', '5');
  if (!any) { await delay(400); assert.equal(wait.child.exitCode, null); f.write('a', 'completed'); }
  const r = await wait.done; assert.equal(r.code, 1, r.text); assert.match(r.text, /\[c\]: FAILED/);
  if (any) { assert.match(r.text, /First finished: c/); assert.doesNotMatch(r.text, /\[a\]:/); }
  else assert.match(r.text, /\[a\]: COMPLETED/);
  // Preserve exact single-id output (no multi-id prefix) and exit status.
  const single = await f.cli('wait', 'c').done;
  assert.equal(single.code, 1); assert.equal(single.text, '🎅 Pipeline c [c]: FAILED (0 task(s))\nNext: verify with `status` and the task logs before reporting.\n');
});

test('after retains an old terminal source through launcher pruning', async t => {
  const f = fixture(t), dead = spawnSync(process.execPath, ['-e', '']).pid;
  f.write('a', 'completed', dead);
  const old = new Date(Date.now() - 2 * 86400000); fs.utimesSync(f.file('a'), old, old);
  const r = await f.run({ after: ['a'] }).done;
  assert.equal(f.state('pipe_b').status, 'completed', r.text);
  assert.match(r.text, /after-pipeline a ended COMPLETED/);
  assert.ok(f.state('a'), 'launcher must not prune its own validated after source');
});

test('multi-id wait successful all, shared timeout and invalid-id preflight', async t => {
  const f = fixture(t); f.write('a', 'completed'); f.write('c', 'completed');
  const ok = await f.cli('wait', 'a', 'c').done; assert.equal(ok.code, 0, ok.text);
  assert.match(ok.text, /\[a\]: COMPLETED/); assert.match(ok.text, /\[c\]: COMPLETED/);
  f.write('a'); f.write('c');
  const timeout = await f.cli('wait', 'a', 'c', '--timeout', '.1', '--interval', '20').done;
  assert.equal(timeout.code, 124); assert.equal((timeout.text.match(/STILL RUNNING/g) || []).length, 2);
  const missing = await f.cli('wait', 'a', 'missing', '--any').done;
  assert.equal(missing.code, 2); assert.match(missing.text, /no pipeline state file/);
});

// MF2: real foreground CLI + real dist runner, with only the model CLI stubbed.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');
const { cleanEnv } = require('./helpers/env');
const DIST = path.resolve(__dirname, '../mods/claude-mod/dist');
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const alive = pid => { try { process.kill(pid, 0); return true; } catch { return false; } };
async function until(check, ms = 10000) {
  const end = Date.now() + ms;
  while (Date.now() < end) { if (check()) return; await sleep(25); }
  assert.ok(check(), 'condition did not become true before deadline');
}
function fixture(t, behavior, beforeSpawn = false) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'signal-abort-'));
  const home = path.join(dir, 'home');
  const root = path.join(dir, 'root');
  const bin = path.join(dir, 'bin');
  for (const p of [home, path.join(root, 'config'), bin]) fs.mkdirSync(p, { recursive: true });
  const rotation = ['first', 'second'].map(model => ({ provider: 'a', model, weight: 1 }));
  fs.writeFileSync(path.join(root, 'config/santawork.json'), JSON.stringify({
    mode_routes: { fast: { rotation } }, shared_pool: { rotation }, engine_policy: { step_timeout_seconds: 60 },
  }));
  const launchesFile = path.join(dir, 'launches');
  fs.writeFileSync(path.join(bin, 'maki'), `#!/bin/sh
m=""; prev=""; for a in "$@"; do [ "$prev" = "--model" ] && m="\${a#9router/}"; m="\${m#a/}"; prev="$a"; done
printf '%s %s\\n' "$$" "$m" >> '${launchesFile}'
if [ "$m" = first ]; then
  ${behavior}
fi
printf '%s\\n' '{"type":"result","subtype":"success","is_error":false,"result":"done"}'
`, { mode: 0o755 });
  const spec = path.join(dir, 'spec.json');
  fs.writeFileSync(spec, JSON.stringify({ name: 'signal-test', mode: 'fast', tasks: [
    { id: 'worker', type: 'llm_worker', prompt: 'test fixture', model: 'first', provider: 'a' },
  ] }));
  // Test-only barrier in preparation: the real foreground index has created its pipeline, but no spawn yet.
  const preload = path.join(dir, 'preload.cjs');
  fs.writeFileSync(preload, beforeSpawn ? `
    const skills = require(${JSON.stringify(path.join(DIST, 'skills/taskSkills.js'))});
    skills.stageTaskSkills = async () => {
      require('fs').writeFileSync(${JSON.stringify(path.join(dir, 'preparing'))}, 'ready');
      await new Promise(() => { setInterval(() => {}, 1000); });
    };
  ` : '');
  const child = spawn(process.execPath, ['--require', preload, path.join(DIST, 'index.js'), 'run', spec,
    '--foreground', '--pipeline-id', 'pipe_signal'], {
    cwd: dir, env: cleanEnv({ HOME: home, CLAUDE_CONFIG_DIR: home, SANTACLAUDE_ROOT: root,
      PATH: `${bin}:${process.env.PATH}`, SANTA_NO_DELEGATE: '1', SANTA_STUDIO_HOST: '127.0.0.1',
      SANTA_WORKER_MEMORY_PORT: '1', SANTA_SKILL_RESOLVER_PORT: '1' }), stdio: ['ignore', 'pipe', 'pipe'],
  });
  let output = '';
  child.stdout.on('data', d => { output += d; });
  child.stderr.on('data', d => { output += d; });
  const closed = new Promise(resolve => child.once('close', (code, signal) => resolve({ code, signal })));
  const launches = () => fs.existsSync(launchesFile) ? fs.readFileSync(launchesFile, 'utf8').trim().split('\n').filter(Boolean).map(l => {
    const [pid, model] = l.split(' '); return { pid: Number(pid), model };
  }) : [];
  t.after(async () => {
    // Only this fixture's own runner and recorded worker PIDs may be signalled, including on assertion failure.
    if (child.exitCode === null && child.signalCode === null) child.kill('SIGKILL');
    await closed;
    for (const { pid } of launches()) if (alive(pid)) { try { process.kill(pid, 'SIGKILL'); } catch {} }
    await until(() => launches().every(({ pid }) => !alive(pid)));
    fs.rmSync(dir, { recursive: true, force: true });
  });
  return { child, closed, launches, dir, output: () => output,
    ledger: () => fs.readFileSync(path.join(home, '.santawork/model-attempts.jsonl'), 'utf8').trim().split('\n').map(JSON.parse),
    state: () => JSON.parse(fs.readFileSync(path.join(home, '.santawork/pipelines/pipe_signal.json'), 'utf8')),
    cooldown: path.join(home, '.santawork/model-cooldowns.json') };
}

test('runner SIGTERM records aborted, persists signal/time, kills worker and never relays', { timeout: 20000 }, async t => {
  const f = fixture(t, 'exec sleep 60');
  await until(() => f.launches().length === 1);
  f.child.kill('SIGTERM');
  const exit = await f.closed;
  assert.deepEqual(exit, { code: 143, signal: null });
  assert.equal(f.launches().length, 1, 'shutdown must not launch a relay');
  const [attempt] = f.ledger();
  assert.equal(attempt.outcome, 'aborted');
  assert.match(attempt.reason, /^runner shutdown: SIGTERM at \d{4}-.*Z$/);
  assert.equal(attempt.relay_to, null);
  const state = f.state();
  assert.equal(state.status, 'failed');
  assert.match(state.tasks[0].live_log.join('\n'), /❌ Aborted: runner received SIGTERM at .* \(runner pid \d+\)/);
  assert.equal(state.tasks[0].live_log.filter(l => l.startsWith('⛔')).length, 1);
  assert.match(f.output(), /runner: received SIGTERM at .*; stopping 1 worker\(s\)/);
  assert.ok(f.launches().every(({ pid }) => !alive(pid)), 'no stub left alive');
});

test('external worker SIGTERM is aborted, waits before relay, completes and never benches', { timeout: 20000 }, async t => {
  const f = fixture(t, "printf '%s\\n' 'Usage limit reached for 5 hours' 'Not logged in · Please run /login' >&2; kill -TERM $$");
  await f.closed;
  const attempts = f.ledger();
  assert.equal(attempts[0].outcome, 'aborted');
  assert.match(attempts[0].reason, /killed by external SIGTERM \(not sent by the runner\)/);
  assert.equal(attempts[0].relay_to, 'a/second');
  assert.ok(attempts[1].ts_start - attempts[0].ts_start >= 1.8, 'allow simultaneous runner shutdown to arrive before relay');
  assert.equal(attempts[1].outcome, 'ok');
  assert.deepEqual(f.launches().map(x => x.model), ['first', 'second']);
  assert.equal(f.state().status, 'completed');
  assert.ok(!fs.existsSync(f.cooldown), 'outside signals must not bench a model');
});

test('worker signal followed by runner shutdown during grace never relays', { timeout: 20000 }, async t => {
  const f = fixture(t, 'kill -TERM $$');
  await until(() => f.launches().length === 1 && !alive(f.launches()[0].pid));
  f.child.kill('SIGTERM');
  assert.deepEqual(await f.closed, { code: 143, signal: null });
  assert.equal(f.launches().length, 1);
  assert.equal(f.ledger().length, 1);
  assert.equal(f.ledger()[0].outcome, 'aborted');
  assert.match(f.ledger()[0].reason, /^runner shutdown: SIGTERM at/);
  assert.equal(f.ledger()[0].relay_to, null);
  assert.equal(f.state().status, 'failed');
});

test('runner records aborted even when worker ignores SIGTERM until forced kill', { timeout: 20000 }, async t => {
  const f = fixture(t, `trap '' TERM; exec sleep 60`);
  await until(() => f.launches().length === 1);
  f.child.kill('SIGTERM');
  assert.deepEqual(await f.closed, { code: 143, signal: null });
  assert.equal(f.launches().length, 1);
  assert.equal(f.ledger().length, 1);
  assert.equal(f.ledger()[0].outcome, 'aborted');
  assert.equal(f.ledger()[0].relay_to, null);
  assert.equal(f.state().status, 'failed');
  assert.match(f.state().tasks[0].live_log.join('\n'), /⛔ runner shutdown: SIGTERM at/);
  await until(() => f.launches().every(({ pid }) => !alive(pid)));
});

for (const [code, signal] of [[129, 'SIGHUP'], [130, 'SIGINT'], [137, 'SIGKILL'], [143, 'SIGTERM']]) {
  test(`wrapper exit ${code} is external ${signal}, not a model failure`, { timeout: 20000 }, async t => {
    const f = fixture(t, `exit ${code}`);
    await f.closed;
    const attempts = f.ledger();
    assert.equal(attempts[0].outcome, 'aborted');
    assert.equal(attempts[0].exit_code, code);
    assert.equal(attempts[0].reason, `killed by external ${signal} (not sent by the runner)`);
    assert.equal(attempts[1].outcome, 'ok');
    assert.equal(f.state().status, 'completed');
  });
}

test('runner SIGTERM during preparation before the first worker persists failed state', { timeout: 20000 }, async t => {
  const f = fixture(t, 'exec sleep 60', true);
  await until(() => fs.existsSync(path.join(f.dir, 'preparing')));
  f.child.kill('SIGTERM');
  assert.deepEqual(await f.closed, { code: 143, signal: null });
  assert.equal(f.launches().length, 0);
  assert.equal(f.state().status, 'failed');
  assert.match(f.state().tasks[0].live_log.join('\n'), /Aborted: runner received SIGTERM at/);
  assert.match(f.output(), /stopping 0 worker\(s\)/);
});

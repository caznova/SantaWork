// SF6: built CLI and real subprocesses, only worker CLI executables are fixtures.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawnSync } = require('node:child_process');
const { cleanEnv } = require('./helpers/env');
const entry = path.resolve(__dirname, '../mods/claude-mod/dist/index.js');
function fixture(t, providers = ['a', 'a']) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'sf6-'));
  const home = path.join(dir, 'home'), root = path.join(dir, 'root'), bin = path.join(dir, 'bin');
  for (const p of [home, path.join(root, 'config'), bin]) fs.mkdirSync(p, { recursive: true });
  const rotation = ['first', 'second'].map((model, i) => ({ provider: providers[i], model, weight: 1 }));
  fs.writeFileSync(path.join(root, 'config/santawork.json'), JSON.stringify({
    mode_routes: { fast: { rotation } }, shared_pool: { rotation }, engine_policy: { step_timeout_seconds: 60 },
  }));
  const env = cleanEnv({ HOME: home, CLAUDE_CONFIG_DIR: path.join(home, '.claude'), SANTACLAUDE_ROOT: root,
    PATH: `${bin}:${process.env.PATH}`, SANTA_NO_DELEGATE: '1', SANTA_STUDIO_HOST: '127.0.0.1',
    SANTA_WORKER_MEMORY_PORT: '1', SANTA_SKILL_RESOLVER_PORT: '1', SANTA_WAIT_GONE_GRACE_MS: '0' });
  const cli = (...args) => {
    const r = spawnSync(process.execPath, [entry, ...args], { cwd: dir, env, encoding: 'utf8', timeout: 20000 });
    assert.ifError(r.error);
    return r;
  };
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  for (const args of [['init', '-q'], ['-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-q', '--allow-empty', '-m', 'fixture']]) {
    const r = spawnSync('git', args, { cwd: dir, env, encoding: 'utf8' });
    assert.equal(r.status, 0, r.stderr);
  }
  const stateFile = path.join(home, '.santawork/pipelines/pipe_reason.json');
  const run = tasks => {
    const spec = path.join(dir, 'spec.json');
    fs.writeFileSync(spec, JSON.stringify({ name: 'reasons', mode: 'fast', tasks }));
    const r = cli('run', spec, '--foreground', '--pipeline-id', 'pipe_reason');
    return { ...r, doc: JSON.parse(fs.readFileSync(stateFile, 'utf8')) };
  };
  return { dir, home, bin, env, cli, run, stateFile };
}

for (const cause of ['auth', 'usage limit']) {
  test(`T5: relay attributes ${cause} in both handoff and live log`, t => {
    const f = fixture(t, ['a', 'muse']);
    const capture = path.join(f.dir, 'cause-prompt');
    fs.writeFileSync(path.join(f.bin, 'maki'), `#!${process.execPath}
console.log(${JSON.stringify(cause === 'auth' ? 'Not logged in · Please run /login' : 'Usage limit reached for 5 hour.')});
process.exit(2);
`, { mode: 0o755 });
    fs.writeFileSync(path.join(f.bin, 'muse'), `#!${process.execPath}
const fs = require('node:fs');
const file = process.argv.at(-1).match(/instructions in (.*)\\.$/)[1];
fs.writeFileSync(${JSON.stringify(capture)}, fs.readFileSync(file));
console.log(JSON.stringify({ schema_version: 1, stream: { kind: 'session', id: 'fixture' }, record_type: 'event',
  payload_type: 'run.terminal.completed', payload: { kind: 'run_terminal', terminal: 'completed', text: 'done' } }));
`, { mode: 0o755 });
    const r = f.run([{ id: 'work', type: 'llm_worker', prompt: 'fixture', provider: 'a', model: 'first' }]);
    assert.equal(r.doc.status, 'completed', r.stdout + r.stderr);
    assert.match(fs.readFileSync(capture, 'utf8'), new RegExp(`Previous worker .*${cause}`));
    assert.match(r.doc.tasks[0].live_log.join('\n'), new RegExp(`Relay Failover.*${cause}.*handing off`));
  });
}

for (const cause of ['exit', 'stalled']) {
  test(`T5: relay prompt and live log describe previous ${cause} attempt`, { timeout: 25000 }, t => {
    const f = fixture(t);
    const capture = path.join(f.dir, 'relay-prompt');
    fs.writeFileSync(path.join(f.bin, 'maki'), `#!${process.execPath}
const fs = require('node:fs');
const args = process.argv.slice(2), model = (args[args.indexOf('--model') + 1] || '').replace(/^(?:a|9router)\\//, '');
let prompt = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', d => { prompt += d; });
process.stdin.on('end', () => {
  if (model === 'first') {
    ${cause === 'exit' ? 'process.exit(2);' : 'setInterval(() => {}, 1000);'}
  } else {
    fs.writeFileSync(${JSON.stringify(capture)}, prompt);
    console.log(JSON.stringify({ type: 'result', subtype: 'success', is_error: false, result: 'done' }));
  }
});
`, { mode: 0o755 });
    const r = f.run([{ id: 'work', type: 'llm_worker', prompt: 'fixture', provider: 'a', model: 'first',
      idleTimeoutMinutes: cause === 'stalled' ? 0.002 : 1 }]);
    assert.equal(r.doc.status, 'completed', r.stdout + r.stderr);
    const prompt = fs.readFileSync(capture, 'utf8');
    const expected = cause === 'exit' ? /Previous worker .*exit 2/ : /Previous worker .*stalled \(.*no stream-json event/;
    assert.match(prompt, expected);
    assert.match(r.doc.tasks[0].live_log.join('\n'), cause === 'exit'
      ? /Relay Failover.*exited 2.*handing off/ : /Relay Failover.*stalled \(.*no stream-json event.*handing off/);
    if (cause === 'exit') assert.doesNotMatch(prompt, /stalled on this task/);
  });
}

test('T4: RUNNER GONE includes a bounded runner log tail and each task log path', t => {
  const f = fixture(t);
  const dead = spawnSync(process.execPath, ['-e', ''], { env: f.env });
  fs.mkdirSync(path.dirname(f.stateFile), { recursive: true });
  const runs = path.join(f.home, '.santawork/runs');
  fs.mkdirSync(runs);
  const log = path.join(runs, 'pipe_reason.log');
  const rows = Array.from({ length: 50 }, (_, i) => `runner-${i}: ${'x'.repeat(120)}`);
  fs.writeFileSync(log, rows.join('\n') + '\n');
  fs.writeFileSync(f.stateFile, JSON.stringify({ pipelineId: 'pipe_reason', status: 'running',
    runner_pid: dead.pid, updated_at: Date.now() - 60000,
    tasks: [{ id: 'one', status: 'running', log_file: path.join(runs, 'one.log') }, { id: 'two', status: 'queued' }] }));
  const r = f.cli('wait', 'pipe_reason');
  assert.equal(r.status, 3);
  assert.match(r.stdout, /RUNNER GONE/);
  assert.ok(r.stdout.includes(path.join(runs, 'one.log')));
  assert.ok(r.stdout.includes(path.join(runs, 'pipe_reason/two.log')));
  assert.match(r.stdout, /runner-49:/);
  assert.doesNotMatch(r.stdout, /runner-29:/);
  const tail = r.stdout.split(`Runner log tail (${log}):\n`)[1]?.trimEnd();
  assert.ok(tail, r.stdout);
  assert.ok(tail.length <= 2000, `tail ${tail.length} chars`);
  assert.ok(tail.split('\n').length <= 20);
  fs.unlinkSync(log);
  assert.equal(f.cli('wait', 'pipe_reason').status, 3, 'missing runner log is not fatal');
});

test('T3: silent script failure reports its exit code, not the log-file breadcrumb', t => {
  const f = fixture(t);
  const r = f.run([{ id: 'silent', type: 'script_only', command: 'exit 7' },
    { id: 'next', type: 'script_only', command: 'true', dependsOn: ['silent'] }]);
  assert.match(r.doc.tasks[1].live_log.join('\n'), /upstream silent failed \(exit 7\)/);
});

test('T3: failed dependency cancellation names the dependency and bounded last reason, including multiple failures', t => {
  const f = fixture(t);
  const reason = `compiler rejected ${'x'.repeat(250)}`;
  const r = f.run([
    { id: 'build', type: 'script_only', command: `printf '%s\\n' '${reason}'; exit 2` },
    { id: 'left', type: 'script_only', command: 'true', dependsOn: ['build'] },
    { id: 'right', type: 'script_only', command: 'true', dependsOn: ['build'] },
    { id: 'join', type: 'script_only', command: 'true', dependsOn: ['left', 'right'] },
  ]);
  assert.equal(r.doc.status, 'failed');
  const [, left, right, join] = r.doc.tasks;
  for (const task of [left, right]) {
    const line = task.live_log.find(l => l.startsWith('❌ Cancelled:'));
    assert.match(line, /^❌ Cancelled: upstream build failed \(.*compiler rejected/);
    const detail = line.match(/failed \((.*)\)$/)[1];
    assert.ok(detail.length <= 200, `${detail.length} reason chars`);
  }
  assert.match(join.live_log.join('\n'), /upstream left failed \(.*\) \+1 more/);
});

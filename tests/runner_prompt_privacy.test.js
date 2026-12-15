// Real built CLI and OS processes; only the model executable is a stub.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn, spawnSync, execFileSync } = require('node:child_process');
const { cleanEnv } = require('./helpers/env');
const { randomUUID, createHash } = require('node:crypto');
const entry = path.resolve(__dirname, '../mods/claude-mod/dist/index.js');
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
const alive = pid => {
  try { process.kill(pid, 0); return true; }
  catch (error) { if (error.code === 'ESRCH') return false; throw error; }
};
async function until(predicate, message) {
  for (let i = 0; i < 400; i++) { if (predicate()) return; await delay(25); }
  assert.fail(message);
}
function fixture(provider) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'runner-privacy-'));
  const home = path.join(dir, 'home'), root = path.join(dir, 'root'), bin = path.join(dir, 'bin');
  for (const p of [home, path.join(root, 'config'), bin]) fs.mkdirSync(p, { recursive: true });
  const rotation = [{ provider, model: 'stub', weight: 1 }];
  fs.writeFileSync(path.join(root, 'config/santaclaude.json'), JSON.stringify({
    mode_routes: { fast: { rotation } }, shared_pool: { rotation }, engine_policy: { step_timeout_seconds: 60 },
  }));
  const env = cleanEnv({ HOME: home, XDG_DATA_HOME: home, CLAUDE_CONFIG_DIR: home,
    SANTACLAUDE_ROOT: root, PATH: `${bin}:${process.env.PATH}`, SANTA_NO_DELEGATE: '1',
    SANTA_STUDIO_HOST: '127.0.0.1', SANTA_WORKER_MEMORY_PORT: '1', SANTA_SKILL_RESOLVER_PORT: '1',
    CLAUDE_SESSION_ID: '', SANTA_PARENT_SESSION: '' });
  return { dir, home, bin, env, ready: path.join(dir, 'ready') };
}

test('detached inline task stays off every live argv and preserves its launch identity', { timeout: 30000 }, async () => {
  const f = fixture('a');
  const token = `RUNNER-PRIVATE-${randomUUID()}`;
  const prompt = `${token}\nภาษาไทย 🦌\n-p --flag\ntrailing whitespace  \n`;
  const capture = path.join(f.dir, 'stdin'), release = path.join(f.dir, 'release');
  fs.writeFileSync(path.join(f.bin, 'claude'), `#!${process.execPath}
const fs = require('node:fs');
fs.writeFileSync(${JSON.stringify(capture)}, fs.readFileSync(0));
fs.writeFileSync(${JSON.stringify(f.ready)}, JSON.stringify({ pid: process.pid, taskId: process.env.SANTA_TASK_ID }));
const timer = setInterval(() => {
  if (!fs.existsSync(${JSON.stringify(release)})) return;
  clearInterval(timer);
  console.log(JSON.stringify({ type: 'result', subtype: 'success', is_error: false, result: 'PONG' }));
}, 20);
setTimeout(() => process.exit(90), 20000).unref();
`, { mode: 0o755 });
  const stateDir = path.join(f.home, '.santaclaude/pipelines');
  fs.mkdirSync(stateDir, { recursive: true });
  const inputDir = path.join(f.home, '.santaclaude/runner-inputs');
  fs.mkdirSync(inputDir, { mode: 0o755 }); // The launcher must tighten an existing directory too.
  const observed = path.join(f.dir, 'handoff-observed.json'), preload = path.join(f.dir, 'observe.cjs');
  fs.writeFileSync(preload, `
if (process.argv.includes('--runner-input')) {
  const fs = require('node:fs'), path = require('node:path');
  const file = process.argv[process.argv.indexOf('--runner-input') + 1];
  const bytes = fs.readFileSync(file);
  const id = process.argv[process.argv.indexOf('--pipeline-id') + 1];
  fs.writeFileSync(${JSON.stringify(observed)}, JSON.stringify({
    mode: fs.statSync(file).mode & 0o777, dirMode: fs.statSync(path.dirname(file)).mode & 0o777,
    input: JSON.parse(bytes), sha256: require('node:crypto').createHash('sha256').update(bytes).digest('hex'),
    initial: JSON.parse(fs.readFileSync(path.join(${JSON.stringify(stateDir)}, id + '.json'))),
  }));
}
`);
  f.env.NODE_OPTIONS = `--require=${preload}`;
  const launcher = spawn(process.execPath, [entry, 'run', '--task', prompt, '--mode', 'fast', '--parallel', '2'],
    { cwd: f.dir, env: f.env, stdio: ['ignore', 'pipe', 'pipe'] });
  let receipt = '', errors = '', runnerPid, worker;
  launcher.stdout.on('data', d => { receipt += d; }); launcher.stderr.on('data', d => { errors += d; });
  const closed = new Promise(resolve => launcher.once('close', code => resolve(code)));
  try {
    assert.equal(await closed, 0, errors);
    runnerPid = Number(receipt.match(/Runner:\s+pid (\d+)/)?.[1]);
    const id = receipt.match(/\[(pipe_[a-z0-9]+)\]/)?.[1];
    assert.ok(id && runnerPid, receipt);
    assert.deepEqual(fs.readdirSync(inputDir), [], 'F receipt acknowledges handoff consumption');
    await until(() => fs.existsSync(f.ready), 'Claude did not receive stdin');
    worker = JSON.parse(fs.readFileSync(f.ready));
    const processes = execFileSync('ps', ['-A', '-o', 'pid=,command='], { encoding: 'utf8' });
    assert.ok(!processes.includes(token), 'inline task token is visible in long-lived process argv');
    assert.ok(fs.existsSync(observed), 'deterministically observed private handoff before consumption');
    const handoff = JSON.parse(fs.readFileSync(observed));
    const initial = handoff.initial;
    assert.equal(initial.runner_pid, launcher.pid, 'captured launcher-persisted state before runner startup');
    assert.equal(worker.taskId, initial.tasks[0].id, 'runner keeps the launch task id');
    assert.equal(initial.pipelineId, id);
    assert.equal(initial.mode, 'fast');
    assert.equal(handoff.input.tasks[0].id, initial.tasks[0].id);
    assert.equal(handoff.sha256, createHash('sha256').update(JSON.stringify(handoff.input)).digest('hex'));
    assert.equal(handoff.dirMode, 0o700);
    assert.equal(handoff.mode, 0o600);
    assert.equal(fs.statSync(inputDir).mode & 0o777, 0o700);
    assert.equal(handoff.input.tasks[0].prompt, prompt);
    assert.deepEqual(handoff.input.args, ['--task', prompt, '--mode', 'fast', '--parallel', '2']);
    assert.deepEqual(fs.readdirSync(inputDir), [], 'handoff consumed before worker starts');
    const actual = fs.readFileSync(capture);
    assert.deepEqual(actual.subarray(0, Buffer.byteLength(prompt)), Buffer.from(prompt), 'full task bytes reach stdin unchanged');
    assert.match(actual.toString(), /Never kill by name\/pattern \(pkill\/killall\/pgrep\|kill\/ps\|grep\|kill\)/);
    fs.writeFileSync(release, '');
    const wait = spawnSync(process.execPath, [entry, 'wait', id], { cwd: f.dir, env: f.env, encoding: 'utf8', timeout: 15000 });
    assert.equal(wait.status, 0, wait.stdout + wait.stderr);
    const final = JSON.parse(fs.readFileSync(path.join(stateDir, `${id}.json`)));
    assert.equal(final.status, 'completed');
    assert.equal(final.tasks[0].id, initial.tasks[0].id);
    assert.equal(final.tasks[0].status, 'completed');
    await until(() => !alive(runnerPid) && !alive(worker.pid), 'runner or worker did not exit');
    assert.deepEqual(fs.readdirSync(path.join(f.home, '.santaclaude/runner-inputs')), [], 'handoff removed after parsing');
  } finally {
    fs.writeFileSync(release, '');
    if (launcher.exitCode === null && launcher.signalCode === null) launcher.kill('SIGKILL');
    await closed;
    runnerPid ||= Number(receipt.match(/Runner:\s+pid (\d+)/)?.[1]);
    if (!worker && fs.existsSync(f.ready)) worker = JSON.parse(fs.readFileSync(f.ready));
    // Every PID below belongs to this fixture; never match a process by prompt/name.
    for (const pid of [runnerPid, worker?.pid].filter(Boolean)) {
      if (alive(pid)) process.kill(pid, 'SIGTERM');
      await until(() => !alive(pid), 'fixture process cleanup timed out');
    }
    fs.rmSync(f.dir, { recursive: true, force: true });
  }
});

test('forced runner SIGTERM removes the private Muse prompt and records the abort', { timeout: 20000 }, async () => {
  const f = fixture('muse');
  fs.writeFileSync(path.join(f.bin, 'muse'), `#!${process.execPath}
const fs = require('node:fs');
process.on('SIGTERM', () => {});
const file = process.argv.at(-1).match(/instructions in (.*)\\.$/)[1];
fs.readFileSync(file);
fs.writeFileSync(${JSON.stringify(f.ready)}, JSON.stringify({ pid: process.pid, file }));
setInterval(() => {}, 1000);
`, { mode: 0o755 });
  const spec = path.join(f.dir, 'spec.json');
  fs.writeFileSync(spec, JSON.stringify({ name: 'ignore-term', mode: 'fast', tasks: [
    { id: 'worker', type: 'llm_worker', provider: 'muse', model: 'stub', prompt: 'Private shutdown fixture.' },
  ] }));
  const child = spawn(process.execPath, [entry, 'run', spec, '--foreground', '--pipeline-id', 'pipe_ignoreterm'],
    { cwd: f.dir, env: f.env, stdio: ['ignore', 'pipe', 'pipe'] });
  let output = '';
  child.stdout.on('data', d => { output += d; }); child.stderr.on('data', d => { output += d; });
  const closed = new Promise(resolve => child.once('close', (code, signal) => resolve({ code, signal })));
  const deadline = setTimeout(() => child.kill('SIGKILL'), 15000);
  let worker;
  try {
    await until(() => fs.existsSync(f.ready), 'Muse did not read its private prompt');
    worker = JSON.parse(fs.readFileSync(f.ready));
    assert.ok(fs.existsSync(worker.file));
    child.kill('SIGTERM'); // Signal only the runner created by this test.
    assert.deepEqual(await closed, { code: 143, signal: null }, output);
    const ledger = fs.readFileSync(path.join(f.home, '.santaclaude/model-attempts.jsonl'), 'utf8').trim().split('\n').map(JSON.parse);
    assert.equal(ledger.length, 1);
    assert.equal(ledger[0].outcome, 'aborted');
    assert.equal(ledger[0].exit_code, 143);
    assert.match(ledger[0].reason, /^runner shutdown: SIGTERM at/);
    await until(() => !alive(worker.pid), 'Muse stub survived runner escalation');
    assert.ok(!fs.existsSync(worker.file), 'private prompt remains after forced runner exit');
    assert.deepEqual(fs.readdirSync(path.dirname(worker.file)), []);
  } finally {
    clearTimeout(deadline);
    if (child.exitCode === null && child.signalCode === null) child.kill('SIGKILL');
    await closed;
    if (!worker && fs.existsSync(f.ready)) worker = JSON.parse(fs.readFileSync(f.ready));
    if (worker && alive(worker.pid)) {
      process.kill(worker.pid, 'SIGKILL');
      await until(() => !alive(worker.pid), 'fixture worker cleanup timed out');
    }
    fs.rmSync(f.dir, { recursive: true, force: true });
  }
});

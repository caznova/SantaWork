const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawn, spawnSync } = require('child_process');
const { cleanEnv, stripInheritedEnv } = require('./helpers/env');

const hostHome = os.homedir();
const home = fs.mkdtempSync(path.join(os.tmpdir(), 'pw-home-'));
stripInheritedEnv();
process.env.HOME = home;
process.env.SANTACLAUDE_ROOT = path.join(__dirname, '..');
const DIST = path.join(__dirname, '..', 'mods/claude-mod', 'dist');
const INDEX = path.join(DIST, 'index.js');

const pipelinesDir = () => path.join(home, '.santaclaude', 'pipelines');
const stateFile = id => path.join(pipelinesDir(), `${id}.json`);
const writeState = (id, doc) => {
  fs.mkdirSync(pipelinesDir(), { recursive: true });
  const file = stateFile(id);
  const tmp = `${file}.${process.pid}.tmp`;
  fs.writeFileSync(tmp, JSON.stringify(doc));
  fs.renameSync(tmp, file);
  return file;
};

const stubRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'pw-root-'));
fs.mkdirSync(path.join(stubRoot, 'config'));
fs.writeFileSync(path.join(stubRoot, 'config', 'santaclaude.json'), JSON.stringify({
  mode_routes: { fast: { rotation: [{ provider: 'agy', model: 'fast-m', weight: 1 }] } },
  shared_pool: { rotation: [{ provider: 'muse', model: 'normal-m', weight: 1 }] },
  engine_policy: { step_timeout_seconds: 60 },
}));
const cliEnv = (extra = {}) => cleanEnv({
  HOME: home, SANTACLAUDE_ROOT: stubRoot, SANTA_STUDIO_HOST: '127.0.0.1',
  SANTA_WORKER_MEMORY_PORT: '1', SANTA_SKILL_RESOLVER_PORT: '1', SANTA_NO_DELEGATE: '1',
  ...extra,
});

const cli = (...args) => cliWithEnv({}, ...args);
const cliWithEnv = (extraEnv, ...args) => new Promise(resolve => {
  let out = '', err = '';
  const child = spawn(process.execPath, [INDEX, ...args], {
    cwd: fs.mkdtempSync(path.join(os.tmpdir(), 'pw-cwd-')), env: cliEnv(extraEnv), stdio: ['ignore', 'pipe', 'pipe'],
  });
  child.stdout.on('data', d => { out += d; });
  child.stderr.on('data', d => { err += d; });
  child.on('close', code => resolve({ code, out, err, child }));
});

const scriptSpec = (name, command) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pw-spec-'));
  const spec = path.join(dir, 'spec.json');
  fs.writeFileSync(spec, JSON.stringify({ name, tasks: [{ id: 's1', title: 's1', type: 'script_only', command }] }));
  return spec;
};

// Parse `  node "<path>" wait <id>` from the receipt into argv tokens
function parseReceiptWaitLine(receiptOut) {
  const line = receiptOut.split('\n').map(l => l.trim()).find(l => /^node\s+"[^"]+"\s+wait\s+\S+$/.test(l));
  assert.ok(line, `receipt must contain a 'node "<path>" wait <id>' line; got:\n${receiptOut}`);
  const m = line.match(/^node\s+"([^"]+)"\s+wait\s+(\S+)$/);
  assert.ok(m, `could not parse wait line: ${line}`);
  return { line, scriptPath: m[1], pipelineId: m[2] };
}

let receiptWaitLineFromA = null;

test('(a) end-to-end: run spec without --foreground -> parse receipt wait line -> execute -> exit 0, COMPLETED', async () => {
  const spec = scriptSpec('wait-ok', 'echo hi-from-task');
  const r = await cli('run', spec);
  assert.strictEqual(r.code, 0, `run failed: ${r.err}`);
  const { line, scriptPath, pipelineId } = parseReceiptWaitLine(r.out);
  receiptWaitLineFromA = line;
  assert.strictEqual(scriptPath, fs.realpathSync(INDEX));

  const w = await new Promise(resolve => {
    let out = '', err = '';
    const child = spawn(process.execPath, [scriptPath, 'wait', pipelineId, '--interval', '100'], {
      cwd: fs.mkdtempSync(path.join(os.tmpdir(), 'pw-cwd-')), env: cliEnv(), stdio: ['ignore', 'pipe', 'pipe'],
    });
    child.stdout.on('data', d => { out += d; });
    child.stderr.on('data', d => { err += d; });
    child.on('close', code => resolve({ code, out, err }));
  });
  assert.strictEqual(w.code, 0, `wait exit code should be 0, got ${w.code}\nstdout:\n${w.out}\nstderr:\n${w.err}`);
  const ssot = require('../scripts/render-harness.cjs');
  assert.match(r.out, /node "[^"]+" status/);
  assert.doesNotMatch(r.out + w.out, /END TURN|run_in_background|\/santaclaude:|Bash tool|wakes/);
  for (const harness of Object.keys(ssot.loadHarnesses().harnesses)) {
    const actions = ['run', 'status'].map(cmd => harness === 'claude'
      ? fs.readFileSync(path.join(DIST, '..', 'commands', `${cmd}.md`), 'utf8')
      : ssot.renderSkillMarkdown(harness, cmd)).join('\n');
    assert.match(actions, /inherited work owned by another or unknown session, do not expect a wake here/);
    assert.match(actions, /Claude and Maki .*stream_event.*Pi .*message_update.*thinking_end.*liveness.*Agy .*step_update.*Muse .*run.output.delta/);
    for (const channel of ['cli', 'dashboard']) for (const watcherAvailable of [true, false]) {
      const { text } = ssot.resolveBossContext({ harness, channel, watcherAvailable, cwd: `${home}/projects/Demo`, env: { HOME: home } });
      const full = [text, actions, r.out, w.out].join('\n');
      if (harness === 'maki') assert.doesNotMatch(full, /run_in_background|via `bash`|without ending your turn/);
      else assert.match(full, /Dashboard Chat with no watcher: .*foreground.*registered watcher: .*skip .*registered owner session.*standalone CLI only:/);
      if (channel === 'dashboard' || harness === 'maki') {
        assert.match(text, watcherAvailable ? /skip .*registered owner session/ : /No watcher is available.*foreground/);
        assert.doesNotMatch(text, /run_in_background/);
        if (!watcherAvailable) assert.doesNotMatch(text, /END TURN|wakes/);
      } else if (harness === 'pi') assert.match(text, /without ending your turn/);
      else assert.match(text, /Immediately launch .*wait <pipelineId>/);
    }
  }
  const lines = w.out.trim().split('\n');
  assert.match(lines[0], new RegExp(`^🎅 Pipeline wait-ok \\[${pipelineId}\\]: COMPLETED \\(1 task\\(s\\)\\)$`));
  assert.strictEqual(lines.length, 3, `expected header + 1 task + footer, got:\n${w.out}`);
  assert.match(lines[1], /^\s+s1\s+COMPLETED\s+-\s+\d+s\s+log:\s+\S+/);
  assert.ok(!lines[1].includes(' — '), `completed task should not append live_log tail: ${lines[1]}`);
  assert.strictEqual(lines[2], 'Next: verify with `status` and the task logs before reporting.');
});

test('(b) failed pipeline (script exit 3) -> exit 1, task line FAILED with live_log tail', async () => {
  const spec = scriptSpec('wait-fail', 'echo boom-reason; exit 3');
  const r = await cli('run', spec);
  const { scriptPath, pipelineId } = parseReceiptWaitLine(r.out);

  const w = await new Promise(resolve => {
    let out = '', err = '';
    const child = spawn(process.execPath, [scriptPath, 'wait', pipelineId, '--interval', '100'], {
      cwd: fs.mkdtempSync(path.join(os.tmpdir(), 'pw-cwd-')), env: cliEnv(), stdio: ['ignore', 'pipe', 'pipe'],
    });
    child.stdout.on('data', d => { out += d; });
    child.stderr.on('data', d => { err += d; });
    child.on('close', code => resolve({ code, out, err }));
  });
  assert.strictEqual(w.code, 1, `wait exit code should be 1, got ${w.code}\nstdout:\n${w.out}\nstderr:\n${w.err}`);
  const lines = w.out.trim().split('\n');
  assert.match(lines[0], new RegExp(`^🎅 Pipeline wait-fail \\[${pipelineId}\\]: FAILED \\(1 task\\(s\\)\\)$`));
  assert.match(lines[1], /^\s+s1\s+FAILED\s+-\s+\d+s\s+log:\s+\S+\s+—\s+.*boom-reason/);
  assert.strictEqual(lines[2], 'Next: verify with `status` and the task logs before reporting.');
});

test('(c) unknown id or usage error -> exit 2 immediately, nothing written under the temp HOME', async () => {
  const emptyHome = fs.mkdtempSync(path.join(os.tmpdir(), 'pw-empty-home-'));
  const t0 = Date.now();
  const w = await cliWithEnv({ HOME: emptyHome }, 'wait', 'pipe_does_not_exist', '--interval', '100');
  const elapsed = Date.now() - t0;
  assert.strictEqual(w.code, 2, `expected exit 2, got ${w.code} (stdout: ${w.out}, stderr: ${w.err})`);
  assert.ok(elapsed < 2000, `must exit immediately, took ${elapsed}ms`);
  assert.ok(w.err.trim().length > 0, 'error message on stderr');
  assert.deepStrictEqual(fs.readdirSync(emptyHome), [], 'nothing written under temp HOME');

  const noArgs = await cliWithEnv({ HOME: emptyHome }, 'wait');
  assert.strictEqual(noArgs.code, 2);
  const badFlag = await cliWithEnv({ HOME: emptyHome }, 'wait', 'pipe_123', '--unknown');
  assert.strictEqual(badFlag.code, 2);
  assert.deepStrictEqual(fs.readdirSync(emptyHome), [], 'still nothing written under temp HOME');
});

test('(d) timeout: running state with alive runner_pid -> --timeout 1 exits 124 with STILL', async () => {
  const id = 'pipe_timeout_test';
  writeState(id, {
    pipelineId: id, name: 'slow-pipe', status: 'running', runner_pid: process.pid, updated_at: Date.now(),
    tasks: [{ id: 't1', status: 'running', model: 'agy/fast-m', duration_ms: 5000, log_file: '/tmp/t1.log', live_log: ['working hard...'] }],
  });
  const w = await cli('wait', id, '--timeout', '1', '--interval', '100');
  assert.strictEqual(w.code, 124, `expected exit 124, got ${w.code}\nstdout:\n${w.out}\nstderr:\n${w.err}`);
  const lines = w.out.trim().split('\n');
  assert.match(lines[0], /^🎅 Pipeline slow-pipe \[pipe_timeout_test\]: STILL RUNNING \(timed out after 1s\) \(1 task\(s\)\)$/);
  assert.match(lines[1], /^\s+t1\s+RUNNING\s+agy\/fast-m\s+5s\s+log:\s+\/tmp\/t1\.log\s+—\s+working hard\.\.\.$/);
  assert.strictEqual(lines[2], 'Next: verify with `status` and the task logs before reporting.');
});

test('(e) runner gone: dead runner_pid + old mtime -> exit 3; fresh mtime + default grace does NOT exit within 1 s', async () => {
  // Spawn a child that exits immediately to get a guaranteed dead PID
  const deadChild = spawnSync(process.execPath, ['-e', 'process.exit(0)']);
  const deadPid = deadChild.pid;

  const idGone = 'pipe_gone_old';
  const fileGone = writeState(idGone, {
    pipelineId: idGone, name: 'crashed-pipe', status: 'running', runner_pid: deadPid, updated_at: Date.now() - 60000,
    tasks: [{ id: 't1', status: 'running', model: null, duration_ms: 12000, log_file: '/tmp/t1.log', live_log: ['last words'] }],
  });
  const oldTime = new Date(Date.now() - 60000);
  fs.utimesSync(fileGone, oldTime, oldTime);

  const wGone = await cliWithEnv({ SANTA_WAIT_GONE_GRACE_MS: '50' }, 'wait', idGone, '--interval', '50');
  assert.strictEqual(wGone.code, 3, `expected exit 3 for runner gone, got ${wGone.code}\nstdout:\n${wGone.out}\nstderr:\n${wGone.err}`);
  assert.match(wGone.out, /RUNNER GONE/);
  assert.match(wGone.out, /last words/);

  // Fresh mtime with default grace (30s): must NOT exit within 1s (instead times out at 1s with 124)
  const idFresh = 'pipe_gone_fresh';
  writeState(idFresh, {
    pipelineId: idFresh, name: 'fresh-launch', status: 'idle', runner_pid: deadPid, updated_at: Date.now(),
    tasks: [{ id: 't1', status: 'pending', model: null, duration_ms: 0, log_file: '/tmp/t1.log', live_log: [] }],
  });
  const t0 = Date.now();
  const wFresh = await cli('wait', idFresh, '--timeout', '1', '--interval', '100');
  const elapsed = Date.now() - t0;
  assert.strictEqual(wFresh.code, 124, `fresh dead-pid state within default grace must not exit 3; got code ${wFresh.code}`);
  assert.ok(elapsed >= 900, `held for the 1s timeout (took ${elapsed}ms)`);
});

test('(f) wait returns promptly after state flips from running to completed (and tolerates half-written JSON)', async () => {
  const id = 'pipe_flip';
  const file = writeState(id, {
    pipelineId: id, name: 'flip-pipe', status: 'running', runner_pid: process.pid, updated_at: Date.now(),
    tasks: [{ id: 't1', status: 'running', model: 'a/claude-m', duration_ms: 1000, log_file: '/tmp/flip.log', live_log: ['step 1'] }],
  });
  const t0 = Date.now();
  setTimeout(() => {
    fs.writeFileSync(file, '{"pipelineId":"pipe_flip","status":'); // half-written JSON
  }, 120);
  setTimeout(() => {
    writeState(id, {
      pipelineId: id, name: 'flip-pipe', status: 'completed', runner_pid: process.pid, updated_at: Date.now(),
      tasks: [{ id: 't1', status: 'completed', model: 'a/claude-m', duration_ms: 195000, log_file: '/tmp/flip.log', live_log: ['done'] }],
    });
  }, 300);
  const w = await cli('wait', id, '--interval', '50', '--timeout', '10');
  const elapsed = Date.now() - t0;
  assert.strictEqual(w.code, 0, `expected exit 0, got ${w.code}`);
  assert.ok(elapsed < 2000, `expected prompt return (<2000ms), took ${elapsed}ms`);
  assert.match(w.out, /COMPLETED/);
  assert.match(w.out, /3m15s/);
});

test('(g) boss-mode-guard allows the exact wait command from receipt (and plugin cache path) and denies sleep 5', (t) => {
  const guardPath = path.join(hostHome, '.claude/hooks/boss-mode-guard.py');
  if (!fs.existsSync(guardPath)) {
    t.skip('boss-mode-guard.py not present');
    return;
  }
  assert.ok(receiptWaitLineFromA, 'receipt wait line from test (a) must be captured');

  const guardHome = fs.mkdtempSync(path.join(os.tmpdir(), 'pw-guard-home-'));
  const guardCwd = path.join(guardHome, 'projects', 'SantaClaude');
  fs.mkdirSync(guardCwd, { recursive: true });

  const runGuard = (command) => {
    const env = cleanEnv({ HOME: guardHome });
    delete env.SANTA_SWARM;
    delete env.SANTACLAUDE_PLANS_DIR;
    const payload = JSON.stringify({
      tool_name: 'Bash',
      tool_input: { command, run_in_background: true },
      cwd: guardCwd,
    });
    return spawnSync('python3', [guardPath], { input: payload, encoding: 'utf8', env });
  };

  const accountHome = require('child_process').execFileSync('python3', ['-c',
    'import os,pwd; print(os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir))'], { env: cliEnv(), encoding: 'utf8' }).trim();
  const receipt = parseReceiptWaitLine(receiptWaitLineFromA);
  assert.strictEqual(receipt.scriptPath, fs.realpathSync(INDEX));
  // The receipt was executed verbatim in (a). Guard trust is intentionally installation-specific,
  // so only substitute its executable path here; keep the real receipt's command and pipeline id.
  for (const entry of [
    path.join(accountHome, 'projects/SantaClaude/mods/claude-mod/dist/index.js'),
    path.join(accountHome, 'projects/SantaClaude/.worktrees/guard-fixture/mods/claude-mod/dist/index.js'),
    path.join(accountHome, '.claude/plugins/cache/santaclaude/santaclaude/guard-fixture/dist/index.js'),
  ]) {
    const line = receipt.line.replace(`"${receipt.scriptPath}"`, `"${entry}"`);
    const allowed = runGuard(line);
    assert.strictEqual(allowed.status, 0);
    assert.strictEqual(allowed.stdout.trim(), '', `${line}: ${allowed.stdout}`);
  }
  const untrusted = runGuard(receipt.line.replace(`"${receipt.scriptPath}"`, '"/tmp/untrusted/mods/claude-mod/dist/index.js"'));
  assert.strictEqual(untrusted.status, 0);
  assert.match(untrusted.stdout, /"permissionDecision": "deny"/);

  // 3. Control case: sleep 5 -> deny
  const denySleep = runGuard('sleep 5');
  assert.strictEqual(denySleep.status, 0);
  assert.ok(denySleep.stdout.includes('"permissionDecision": "deny"'), `guard must deny 'sleep 5', got: ${denySleep.stdout}`);
});

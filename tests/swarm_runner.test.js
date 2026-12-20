// Regressions in the swarm runner (mods/claude-mod/dist, real code):
//  - a task waiting on an unknown dependency id stayed "pending" while the pipeline reported COMPLETED / all passed
//  - a worker whose spawn threw rejected an un-caught promise → runner crashed, sibling workers orphaned
//  - workers are detached, so killing the runner left them running forever
//  - a passing pipeline synthesized a templated skill per task and approved every pending memory, unreviewed
//  - `run` must launch-and-return (detached runner); only --foreground blocks; `status` reads persisted pipelines
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawn, execSync } = require('child_process');
const { cleanEnv, stripInheritedEnv } = require('./helpers/env');

const home = fs.mkdtempSync(path.join(os.tmpdir(), 'sr-home-'));
stripInheritedEnv();
process.env.HOME = home; // pool turn state goes here, not ~/.santawork
process.env.SANTACLAUDE_ROOT = path.join(__dirname, '..');
const DIST = path.join(__dirname, '..', 'mods/claude-mod', 'dist');
const INDEX = path.join(DIST, 'index.js');
const { SupervisorBridge } = require(path.join(DIST, 'supervisor', 'supervisorBridge.js'));
const { DAGPipelineRunner } = require(path.join(DIST, 'supervisor', 'dagRunner.js'));

const task = (id, extra) => ({ id, title: id, type: 'script_only', scope: [], dependsOn: [], status: 'pending', liveLog: [], ...extra });
const pipeline = tasks => ({ pipelineId: `pipe_test_${Date.now().toString(36)}`, name: 't', status: 'idle', mode: 'fast', activeModelPool: [], roundRobinIndex: 0, tasks });
const skills = { resolveSkills: async () => ({ shortlist: [] }), exportSkill: async () => null,
  proposeTaskSkill: async () => { throw Error('no task skill should be proposed'); } };
function runner() {
  const bridge = new SupervisorBridge();
  bridge.sendMacNotification = () => {};
  bridge.defaultCli = () => 'maki';
  return new DAGPipelineRunner(bridge, 4, { mintRunToken: async () => null }, undefined, skills);
}
const alive = pid => { try { process.kill(pid, 0); return true; } catch { return false; } };

test('task with an unknown dependency fails the pipeline instead of passing it', async () => {
  const p = pipeline([task('a', { command: 'true' }), task('b', { command: 'true', dependsOn: ['aa'] })]);
  const ok = await runner().executePipeline(p, fs.mkdtempSync(path.join(os.tmpdir(), 'sr-')));
  assert.strictEqual(ok, false);
  assert.strictEqual(p.status, 'failed');
  assert.deepStrictEqual(p.tasks.map(t => t.status), ['completed', 'failed']);
  assert.match(p.tasks[1].liveLog.join('\n'), /dependency never completed.*aa/);
});

test('script_only progress reaches onUpdate while the script is still running', { timeout: 30000 }, async () => {
  const p = pipeline([task('ticks', { command: 'printf "tick-1\\n"; sleep 2; printf "tick-2\\n"; sleep 2' })]);
  const snapshots = [];
  const ok = await runner().executePipeline(p, fs.mkdtempSync(path.join(os.tmpdir(), 'sr-')), updated => {
    const current = updated.tasks[0];
    snapshots.push({ status: current.status, liveLog: current.liveLog.join('\n') });
  });
  assert.strictEqual(ok, true);
  assert.ok(snapshots.some(s => s.status === 'running' && s.liveLog.includes('tick-1') && !s.liveLog.includes('tick-2')),
    'onUpdate must include tick-1 while the task is running, before tick-2 and before exit');
  assert.strictEqual(p.tasks[0].status, 'completed');
  assert.match(p.tasks[0].liveLog.join('\n'), /tick-2/);
});

test('a worker that throws fails its own task and leaves siblings running', async () => {
  // NUL in a prompt no longer makes spawn throw: prompts now travel over stdin, not argv.
  // Throw at the actual worker spawn boundary while allowing the sibling script to run.
  const childProcess = require('child_process');
  const originalSpawn = childProcess.spawn;
  let attempted = false;
  childProcess.spawn = (command, ...args) => {
    if (command === 'maki' || command === 'claude') { attempted = true; throw new Error('worker spawn fixture failure'); }
    return originalSpawn(command, ...args);
  };
  const p = pipeline([task('ok', { command: 'sleep 0.3' }), task('throws', { type: 'llm_worker', prompt: 'do it',
    modelBadge: { provider: 'a', model: 'stub', effort: 'low' } })]);
  try {
    const ok = await runner().executePipeline(p, fs.mkdtempSync(path.join(os.tmpdir(), 'sr-')));
    assert.strictEqual(attempted, true);
    assert.strictEqual(ok, false);
    assert.deepStrictEqual(p.tasks.map(t => t.status), ['completed', 'failed']);
    assert.match(p.tasks[1].liveLog.join('\n'), /Worker crashed.*worker spawn fixture failure/);
  } finally { childProcess.spawn = originalSpawn; }
});

test('killing the runner takes its detached workers down with it', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'sr-'));
  const pidFile = path.join(dir, 'worker.pid');
  const script = `
    process.env.HOME = ${JSON.stringify(home)};
    const { SupervisorBridge } = require(${JSON.stringify(path.join(DIST, 'supervisor', 'supervisorBridge.js'))});
    new SupervisorBridge().executeScriptTask(
      { id: 'w', title: 'w', type: 'script_only', scope: [], dependsOn: [], status: 'pending', liveLog: [],
        command: 'echo $$ > ${pidFile}; exec sleep 60' }, ${JSON.stringify(dir)});`;
  const parent = spawn(process.execPath, ['-e', script], { stdio: 'ignore', env: cleanEnv({ HOME: home, SANTACLAUDE_ROOT: path.join(__dirname, '..') }) });
  const until = async (cond, ms) => { const end = Date.now() + ms; while (!cond() && Date.now() < end) await new Promise(r => setTimeout(r, 50)); return cond(); };
  assert.ok(await until(() => fs.existsSync(pidFile) && fs.readFileSync(pidFile, 'utf8').trim(), 5000), 'worker started');
  const workerPid = parseInt(fs.readFileSync(pidFile, 'utf8'), 10);
  try {
    assert.ok(alive(workerPid));
    parent.kill('SIGTERM');
    assert.ok(await until(() => !alive(workerPid), 5000), 'worker must die with the runner');
  } finally {
    try { execSync(`kill -9 ${workerPid}`, { stdio: 'ignore' }); } catch {}
  }
});

test('a passing pipeline writes no skill and approves no memory', async () => {
  process.env.SANTA_STUDIO_HOST = '127.0.0.1'; // if anything still calls out, never reach the live services
  const http = require('http');
  const calls = [];
  const realRequest = http.request;
  http.request = (...args) => { const o = args.find(a => a && typeof a === 'object' && !(a instanceof URL)) || {};
                                calls.push(String(args[0] && args[0].href || o.path || args[0])); return realRequest(...args); };
  try {
    const p = pipeline([task('learnme', { command: 'echo git commit && echo test ok' })]);
    const ok = await runner().executePipeline(p, fs.mkdtempSync(path.join(os.tmpdir(), 'sr-')));
    await new Promise(r => setTimeout(r, 200)); // let any fire-and-forget request start
    assert.strictEqual(ok, true);
    assert.ok(p.tasks[0].liveLog.length > 0, 'task produced log lines a learner would have used');
    assert.deepStrictEqual(calls.filter(c => /\/rpc|boss-review/.test(c)), []);
    assert.ok(!fs.existsSync(path.join(home, '.santawork', 'skills', 'learned')), 'no learned skill written');
  } finally {
    http.request = realRequest;
  }
});

// ---- `run` / `status` as the boss's Claude Code runs them: real CLI, fresh processes ----

const until = async (cond, ms) => { const end = Date.now() + ms; while (!cond() && Date.now() < end) await new Promise(r => setTimeout(r, 50)); return cond(); };
const json = file => JSON.parse(fs.readFileSync(file, 'utf8'));
const pipelinesDir = () => path.join(home, '.santawork', 'pipelines');
const stateFile = id => path.join(pipelinesDir(), `${id}.json`);

// stub model pools so the pool checks pass without any real provider (script_only tasks call no CLI)
const stubRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'sr-root-'));
fs.mkdirSync(path.join(stubRoot, 'config'));
fs.writeFileSync(path.join(stubRoot, 'config', 'santawork.json'), JSON.stringify({
  mode_routes: { fast: { rotation: [{ provider: 'agy', model: 'fast-m', weight: 1 }] } },
  shared_pool: { rotation: [{ provider: 'muse', model: 'normal-m', weight: 1 }] },
  engine_policy: { step_timeout_seconds: 60 },
}));
const cliEnv = () => cleanEnv({ HOME: home, SANTACLAUDE_ROOT: stubRoot, SANTA_STUDIO_HOST: '127.0.0.1',
                                SANTA_WORKER_MEMORY_PORT: '1', SANTA_SKILL_RESOLVER_PORT: '1', SANTA_NO_DELEGATE: '1' });

/** Run the real CLI in a fresh process inside its own throwaway dir; resolves on exit with { code, out, err, child }. */
const cli = (...args) => new Promise(resolve => {
  let out = '', err = '';
  const child = spawn(process.execPath, [INDEX, ...args], {
    cwd: fs.mkdtempSync(path.join(os.tmpdir(), 'sr-cwd-')), env: cliEnv(), stdio: ['ignore', 'pipe', 'pipe'],
  });
  child.stdout.on('data', d => { out += d; });
  child.stderr.on('data', d => { err += d; });
  child.on('close', code => resolve({ code, out, err, child }));
});
const scriptSpec = (name, command) => { const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'sr-spec-'));
  const spec = path.join(dir, 'spec.json');
  fs.writeFileSync(spec, JSON.stringify({ name, tasks: [{ id: 's1', title: 's1', type: 'script_only', command }] }));
  return spec; };

test('run (default) launches detached: receipt in < 3 s, pipeline file at once, task done after the launcher exits', async () => {
  const spec = scriptSpec('detach-ok', 'sleep 6; echo hi');
  const t0 = Date.now();
  const r = await cli('run', spec);
  const elapsed = Date.now() - t0;
  assert.ok(elapsed < 3000, `run must return immediately, took ${elapsed}ms\nstdout: ${r.out}\nstderr: ${r.err}`);
  const id = (r.out.match(/pipe_[0-9a-z]+/) || [])[0];
  assert.ok(id, `launch receipt names the pipeline id; stdout:\n${r.out}`);
  const logPath = path.join(home, '.santawork', 'runs', `${id}.log`);
  assert.ok(r.out.includes(logPath), `launch receipt names the log path; stdout:\n${r.out}`);
  assert.ok(fs.existsSync(stateFile(id)), `pipeline file exists immediately: ${stateFile(id)}`);
  const initial = json(stateFile(id));
  assert.ok(['idle', 'queued', 'running'].includes(initial.status), `initial state is a launch state, got ${initial.status}`);
  r.child.kill('SIGKILL'); // the launcher itself must be irrelevant: nothing may depend on it staying alive
  const done = await until(() => { try { return json(stateFile(id)).status === 'completed'; } catch { return false; } }, 20000);
  const doc = json(stateFile(id));
  assert.ok(done, `detached runner finished the pipeline; status=${doc.status} tasks=${JSON.stringify(doc.tasks)}`);
  assert.strictEqual(doc.tasks[0].status, 'completed');
  assert.ok(await until(() => fs.existsSync(logPath) && fs.readFileSync(logPath, 'utf8').length > 0, 5000),
    'runner wrote its output to the log file');
});

test('run --foreground still blocks until completion and prints the final dashboard', async () => {
  const spec = scriptSpec('fg-ok', 'echo fg-done');
  const r = await cli('run', spec, '--foreground', '--pipeline-id', 'pipe_fg_manual');
  assert.match(r.out, /Mission Control/, `final dashboard printed; stdout:\n${r.out}`);
  assert.match(r.out, /COMPLETED/);
  assert.match(r.out, /all tasks passed/);
  const doc = json(stateFile('pipe_fg_manual'));
  assert.strictEqual(doc.status, 'completed', '--pipeline-id: the runner keeps updating the given pipeline file');
  assert.strictEqual(doc.tasks[0].status, 'completed');
});

test('status as a fresh process lists a pipeline that is running right now', async () => {
  const spec = scriptSpec('status-slow', 'sleep 8; echo slow');
  const r = await cli('run', spec);
  const id = (r.out.match(/pipe_[0-9a-z]+/) || [])[0];
  assert.ok(id, `launch receipt names the pipeline id; stdout:\n${r.out}`);
  assert.ok(await until(() => { try { return json(stateFile(id)).status === 'running'; } catch { return false; } }, 8000),
            'pipeline reached running');
  const s = await cli('status');
  assert.match(s.out, new RegExp(id), `status lists the running pipeline; stdout:\n${s.out}\nstderr:\n${s.err}`);
  assert.match(s.out, /RUNNING/);
  const finished = await until(() => { try { return json(stateFile(id)).status === 'completed'; } catch { return false; } }, 20000);
  if (!finished) { // never leave the detached runner behind
    try { process.kill(json(stateFile(id)).runner_pid, 'SIGTERM'); } catch {}
  }
});


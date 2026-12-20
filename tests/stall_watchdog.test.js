// Regression tests for workers that stop streaming while a tool child stays busy, terminal API errors,
// and a task-wide duration budget. The real runner and CLI load from mods/claude-mod/dist.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { execFileSync, spawn } = require('child_process');
const { stripInheritedEnv, cleanEnv } = require('./helpers/env');

const tmp = prefix => fs.mkdtempSync(path.join(os.tmpdir(), prefix));
const home = tmp('stall-home-');
const root = tmp('stall-root-');
const bin = tmp('stall-bin-');
fs.mkdirSync(path.join(root, 'config'));
const models = ['idle-busy', 'ctxlimit', 'usage-busy', 'prose', 'good', 'retryable-error', 'chatty', 'chatty-second'];
const rotation = models.map(model => ({ provider: 'a', model, weight: 1 }));
fs.writeFileSync(path.join(root, 'config', 'santawork.json'), JSON.stringify({
  mode_routes: { fast: { rotation } }, shared_pool: { rotation }, engine_policy: { step_timeout_seconds: 60 },
}));
const pids = tmp('stall-pids-');
fs.writeFileSync(path.join(bin, 'maki'), `#!/bin/sh
m=""; prev=""; for a in "$@"; do [ "$prev" = "--model" ] && m="\${a#9router/}"; m="\${m#a/}"; prev="$a"; done
printf '%s\\n' "$$" > "$SW_PIDS/root-$m-$$"
case "$m" in
  idle-busy)
    echo '{"type":"stream_event","event":{"type":"message_start"}}'
    perl -e 'setpgrp(0,0); exec @ARGV' /bin/sh -c 'while :; do :; done' &
    echo "$!" > "$SW_PIDS/busy-$$"
    sleep 60 ;;
  ps-unavailable)
    echo '{"type":"stream_event","event":{"type":"message_start"}}'
    sleep 60 ;;
  ctxlimit)
    echo '{"type":"assistant","message":{"content":[{"type":"text","text":"API Error: The model has reached its context window limit."}]}}'
    echo '{"type":"result","is_error":true,"result":"API Error: The model has reached its context window limit."}'
    perl -e 'setpgrp(0,0); exec @ARGV' /bin/sh -c 'while :; do :; done' &
    echo "$!" > "$SW_PIDS/busy-$$"
    sleep 60 ;;
  usage-busy)
    perl -e 'setpgrp(0,0); exec @ARGV' /bin/sh -c 'while :; do :; done' &
    echo "$!" > "$SW_PIDS/busy-$$"
    echo '{"type":"assistant","message":{"content":[{"type":"text","text":"API Error: 503 [429]: {\\"type\\":\\"rate_limit_error\\",\\"code\\":\\"1308\\",\\"message\\":\\"Usage limit reached for 5 hour.\\"}"}]}}'
    sleep 60 ;;
  prose)
    echo '{"type":"assistant","message":{"content":[{"type":"text","text":"Note: when the model has reached its context window limit the runner relays."}]}}'
    printf '%s\\n' '{"type":"result","subtype":"success","is_error":false,"result":"done"}' ;;
  good)
    printf '%s\\n' '{"type":"result","subtype":"success","is_error":false,"result":"done"}' ;;
  retryable-error)
    echo '{"type":"result","is_error":true,"result":"429 overloaded: retry later"}'
    sleep 60 ;;
  chatty|chatty-second)
    while :; do
      echo '{"type":"stream_event","event":{"type":"content_block_delta"}}'
      sleep 0.3
    done ;;
esac
`, { mode: 0o755 });
stripInheritedEnv();
process.env.HOME = home;
process.env.SANTACLAUDE_ROOT = root;
process.env.SW_PIDS = pids;
process.env.PATH = `${bin}:${process.env.PATH}`;

const DIST = path.join(__dirname, '..', 'mods/claude-mod', 'dist');
const { SupervisorBridge } = require(path.join(DIST, 'supervisor', 'supervisorBridge.js'));
const { DAGPipelineRunner } = require(path.join(DIST, 'supervisor', 'dagRunner.js'));
const ledger = path.join(home, '.santawork', 'model-attempts.jsonl');
const badge = model => ({ provider: 'a', model, effort: 'low', backend: '9router' });
const llm = (model, extras = {}) => ({ id: 'one', title: 'one', type: 'llm_worker', prompt: 'do it', scope: [],
  dependsOn: [], status: 'pending', liveLog: [], modelBadge: badge(model), ...extras });
const pipeline = task => ({ pipelineId: `pipe_stall_${Math.random().toString(36).slice(2)}`, name: 'watchdog',
  status: 'idle', mode: 'fast', activeModelPool: [], roundRobinIndex: 0, tasks: [task] });
const skills = { resolveSkills: async () => ({ shortlist: [] }), exportSkill: async () => null,
  proposeTaskSkill: async () => null };
const runner = () => { const b = new SupervisorBridge(); b.sendMacNotification = () => {};
  return new DAGPipelineRunner(b, 4, { mintRunToken: async () => null }, undefined, skills); };
const entries = p => fs.existsSync(ledger) ? fs.readFileSync(ledger, 'utf8').split('\n').filter(Boolean)
  .map(JSON.parse).filter(e => e.pipeline_id === p.pipelineId && e.task_id === 'one') : [];
const git = (cwd, ...args) => execFileSync('git', ['-c', 'user.email=t@t', '-c', 'user.name=t', ...args],
  { cwd, encoding: 'utf8' }).trim();
const repo = () => { const dir = tmp('stall-repo-'); git(dir, 'init', '-q');
  git(dir, 'commit', '-q', '--allow-empty', '-m', 'one'); return dir; };
const alive = pid => { try { process.kill(pid, 0); return true; } catch { return false; } };
const recorded = prefix => fs.readdirSync(pids).filter(f => f.startsWith(prefix))
  .map(f => Number(fs.readFileSync(path.join(pids, f), 'utf8').trim()));
const cleanup = () => {
  for (const pid of recorded('busy-')) { try { process.kill(pid, 'SIGKILL'); } catch {} }
  for (const pid of recorded('root-')) { try { process.kill(-pid, 'SIGKILL'); } catch {}
    try { process.kill(pid, 'SIGKILL'); } catch {} }
};
const within = (promise, ms) => new Promise((resolve, reject) => {
  const timer = setTimeout(() => reject(new Error(`pipeline did not settle within ${ms}ms`)), ms);
  promise.then(value => { clearTimeout(timer); resolve(value); }, err => { clearTimeout(timer); reject(err); });
});
const waitFor = async (condition, ms) => {
  const until = Date.now() + ms;
  while (!condition() && Date.now() < until) await new Promise(resolve => setTimeout(resolve, 50));
  return condition();
};

test('idle worker kills an own-group CPU-busy tool child and records a stalled attempt', { timeout: 20000 }, async () => {
  const p = pipeline(llm('idle-busy', { idleTimeoutMinutes: 0.05, allowProviders: ['a'] }));
  // A pin with only this model in the eligible pool must not relay to good.
  const b = runner();
  b.bridge.router.failover = () => null;
  const pending = b.executePipeline(p, repo());
  try {
    assert.strictEqual(await within(pending, 12000), false);
    assert.strictEqual(p.tasks[0].status, 'failed');
    assert.strictEqual(p.tasks[0].exitCode, 124);
    assert.ok(await waitFor(() => recorded('busy-').length > 0, 1000), 'stub started the busy tool');
    assert.ok(await waitFor(() => recorded('busy-').every(pid => !alive(pid)), 2000), 'busy tool is dead');
    const log = fs.readFileSync(path.join(home, '.santawork', 'runs', p.pipelineId, 'one.log'), 'utf8');
    assert.match(log, /watchdog kill: stalled: no stream-json event/);
    assert.match(log, /=== stalled/);
    assert.match(p.tasks[0].liveLog.join('\n'), /watchdog kill:/);
    const lines = entries(p);
    assert.strictEqual(lines.length, 1);
    assert.strictEqual(lines[0].outcome, 'stalled');
    assert.match(lines[0].reason, /no stream-json event/);
  } finally { cleanup(); await within(pending, 4000).catch(() => {}); }
});

test('watchdog kills the worker group when ps is unavailable', { timeout: 20000 }, async () => {
  const psBin = tmp('stall-ps-');
  fs.writeFileSync(path.join(psBin, 'ps'), '#!/bin/sh\nexit 1\n', { mode: 0o755 });
  const originalPath = process.env.PATH;
  const rootsBefore = new Set(recorded('root-'));
  const p = pipeline(llm('ps-unavailable', { idleTimeoutMinutes: 0.05, allowProviders: ['a'] }));
  const b = runner();
  b.bridge.router.pool = () => [badge('ps-unavailable')];
  b.bridge.router.failover = () => null;
  let pending;
  try {
    process.env.PATH = `${psBin}:${originalPath}`;
    pending = b.executePipeline(p, repo());
    assert.strictEqual(await within(pending, 12000), false);
    assert.strictEqual(p.tasks[0].status, 'failed');
    assert.strictEqual(p.tasks[0].exitCode, 124);
    const rootPid = recorded('root-').find(pid => !rootsBefore.has(pid));
    assert.ok(rootPid, 'stub recorded the worker root pid');
    assert.ok(await waitFor(() => !alive(rootPid), 2000), 'worker root is dead');
    const log = fs.readFileSync(path.join(home, '.santawork', 'runs', p.pipelineId, 'one.log'), 'utf8');
    assert.match(log, /=== watchdog kill: stalled:.*signalled pgid \d+ \(ps unavailable: group fallback\) ===/);
  } finally {
    process.env.PATH = originalPath;
    cleanup();
    if (pending) await within(pending, 4000).catch(() => {});
  }
});

test('context-limit error ends the attempt immediately, reaps tool group, and relays to good', { timeout: 20000 }, async () => {
  const p = pipeline(llm('ctxlimit', { idleTimeoutMinutes: 5 }));
  const b = runner();
  b.bridge.router.failover = (_mode, current) => current.model === 'ctxlimit' ? badge('good') : null;
  const pending = b.executePipeline(p, repo());
  try {
    assert.strictEqual(await within(pending, 12000), true);
    assert.strictEqual(p.tasks[0].status, 'completed');
    assert.ok(await waitFor(() => recorded('busy-').length > 0, 1000), 'stub started the busy tool');
    assert.ok(await waitFor(() => recorded('busy-').every(pid => !alive(pid)), 2000), 'busy tool is dead');
    const lines = entries(p);
    assert.strictEqual(lines.length, 2);
    assert.deepStrictEqual(lines.map(e => [e.attempt, e.model, e.outcome]),
      [[1, 'ctxlimit', 'exit'], [2, 'good', 'ok']]);
    assert.match(lines[0].reason, /context window/);
    assert.strictEqual(lines[0].relay_to, 'a/good');
    assert.match(p.tasks[0].liveLog.join('\n'), /watchdog kill: api_error:/);
  } finally { cleanup(); await within(pending, 4000).catch(() => {}); }
});

test('usage-limit API error kills an own-group child, benches once, and relays', { timeout: 20000 }, async () => {
  const busyBefore = new Set(recorded('busy-'));
  const p = pipeline(llm('usage-busy', { idleTimeoutMinutes: 5 }));
  const b = runner();
  b.bridge.router.failover = (_mode, current) => current.model === 'usage-busy' ? badge('good') : null;
  const pending = b.executePipeline(p, repo());
  try {
    assert.strictEqual(await within(pending, 12000), true);
    assert.strictEqual(p.tasks[0].status, 'completed');
    const busy = recorded('busy-').filter(pid => !busyBefore.has(pid));
    assert.strictEqual(busy.length, 1, 'stub started an own-group busy child');
    assert.ok(await waitFor(() => busy.every(pid => !alive(pid)), 2000), 'busy child is dead');
    const cooldown = b.bridge.router.cooldowns.active()['a/usage-busy'];
    assert.ok(cooldown && cooldown.until > Date.now() / 1000, 'limited model is benched');
    assert.strictEqual(cooldown.pipeline_id, p.pipelineId);
    assert.strictEqual(cooldown.task_id, 'one');
    assert.match(cooldown.reason, /Usage limit reached/);
    assert.ok(!b.bridge.router.pool('normal').some(model => model.model === 'usage-busy'), 'benched from normal pool');
    const lines = entries(p);
    assert.deepStrictEqual(lines.map(e => [e.model, e.outcome]), [['usage-busy', 'exit'], ['good', 'ok']]);
    assert.match(lines[0].reason, /api_error:.*Usage limit reached/);
    assert.strictEqual(lines[0].relay_to, 'a/good');
    const log = p.tasks[0].liveLog.join('\n');
    assert.match(log, /watchdog kill: api_error:/);
    assert.strictEqual((log.match(/⏸ \[Usage Limit\]/g) || []).length, 1, 'bench only once');
  } finally { cleanup(); await within(pending, 4000).catch(() => {}); }
});

test('assistant prose about a context limit completes without a watchdog kill or relay', { timeout: 20000 }, async () => {
  const p = pipeline(llm('prose', { idleTimeoutMinutes: 5 }));
  const b = runner();
  b.bridge.router.pool = () => [badge('prose'), badge('good')];
  assert.strictEqual(await within(b.executePipeline(p, repo()), 12000), true);
  assert.strictEqual(p.tasks[0].status, 'completed');
  const lines = entries(p);
  assert.strictEqual(lines.length, 1);
  assert.strictEqual(lines[0].attempt, 1);
  assert.strictEqual(lines[0].model, 'prose');
  assert.strictEqual(lines[0].outcome, 'ok');
  const log = fs.readFileSync(path.join(home, '.santawork', 'runs', p.pipelineId, 'one.log'), 'utf8');
  assert.doesNotMatch(log, /watchdog kill/);
});

test('max duration caps the whole task even with a constant event stream, without relay', { timeout: 20000 }, async () => {
  const p = pipeline(llm('chatty', { maxDurationMinutes: 0.05, idleTimeoutMinutes: 5 }));
  const b = runner();
  b.bridge.router.failover = (_mode, current) => current.model === 'chatty' ? badge('chatty-second') : null;
  const pending = b.executePipeline(p, repo());
  try {
    assert.strictEqual(await within(pending, 12000), false);
    assert.strictEqual(p.tasks[0].status, 'failed');
    assert.strictEqual(p.tasks[0].exitCode, 124);
    const lines = entries(p);
    assert.strictEqual(lines.length, 1, 'spent task budget must not relay');
    assert.strictEqual(lines[0].outcome, 'stalled');
    assert.match(lines[0].reason, /max_duration/);
    assert.match(p.tasks[0].liveLog.join('\n'), /watchdog kill: max_duration:/);
  } finally { cleanup(); await within(pending, 4000).catch(() => {}); }
});

test('non-terminal error result gets the 10s exit grace and remains non-zero', { timeout: 19000 }, async () => {
  const p = pipeline(llm('retryable-error', { idleTimeoutMinutes: 0.05 }));
  const b = runner();
  b.bridge.router.failover = () => null;
  const pending = b.executePipeline(p, repo());
  try {
    assert.strictEqual(await within(pending, 16000), false);
    assert.strictEqual(p.tasks[0].status, 'failed');
    assert.strictEqual(p.tasks[0].exitCode, 1);
    assert.match(p.tasks[0].liveLog.join('\n'), /did not exit after its final answer/);
    assert.doesNotMatch(p.tasks[0].liveLog.join('\n'), /watchdog kill: api_error/);
    assert.deepStrictEqual(entries(p).map(e => e.outcome), ['exit']);
  } finally { cleanup(); await within(pending, 4000).catch(() => {}); }
});

test('error result without a terminal API pattern is still a failed turn', { timeout: 20000 }, () => {
  const stream = new (require(path.join(DIST, 'supervisor', 'workerOutput.js')).StreamJsonLog)();
  stream.feed('{"type":"result","is_error":true,"result":"temporary upstream failure"}\n');
  assert.strictEqual(stream.verdict.ok, false);
  assert.strictEqual(stream.terminalError, undefined);
  assert.strictEqual(stream.completedLines, 1);
});

test('spec rejects invalid task watchdog and turn-cap fields', { timeout: 20000 }, async () => {
  for (const [field, values] of [['idleTimeoutMinutes', [0, 'abc']], ['maxDurationMinutes', [-1, 'abc']]]) for (const value of values) {
    const spec = path.join(tmp('stall-spec-'), 'spec.json');
    fs.writeFileSync(spec, JSON.stringify({ tasks: [{ id: 'bad', type: 'llm_worker', prompt: 'x', [field]: value }] }));
    const output = await new Promise((resolve, reject) => {
      const child = spawn(process.execPath, ['-e', `const { SantaClaudeMod } = require(${JSON.stringify(path.join(DIST, 'index.js'))}); new SantaClaudeMod().handleSlashCommand('santa', ['run', ${JSON.stringify(spec)}]).then(console.log);`],
        { cwd: tmp('stall-cli-'), env: cleanEnv({ HOME: home, SANTACLAUDE_ROOT: root, PATH: process.env.PATH }), stdio: ['ignore', 'pipe', 'pipe'] });
      let text = '';
      child.stdout.on('data', data => { text += data; });
      child.stderr.on('data', data => { text += data; });
      child.on('error', reject);
      child.on('close', () => resolve(text));
    });
    assert.match(output, new RegExp(`spec task "bad" has invalid ${field}`), `${field}=${JSON.stringify(value)}: ${output}`);
  }
  for (const value of [0, -1, 1.5, '25']) {
    const spec = path.join(tmp('turn-cap-spec-'), 'spec.json');
    fs.writeFileSync(spec, JSON.stringify({ tasks: [{ id: 'bad', type: 'llm_worker', prompt: 'x', maxTurns: value }] }));
    const output = await new Promise((resolve, reject) => {
      const child = spawn(process.execPath, ['-e', `const { SantaClaudeMod } = require(${JSON.stringify(path.join(DIST, 'index.js'))}); new SantaClaudeMod().handleSlashCommand('santa', ['run', ${JSON.stringify(spec)}]).then(console.log);`],
        { cwd: tmp('turn-cap-cli-'), env: cleanEnv({ HOME: home, SANTACLAUDE_ROOT: root, PATH: process.env.PATH }), stdio: ['ignore', 'pipe', 'pipe'] });
      let text = '';
      child.stdout.on('data', data => { text += data; });
      child.stderr.on('data', data => { text += data; });
      child.on('error', reject);
      child.on('close', () => resolve(text));
    });
    assert.match(output, /spec task "bad" has invalid maxTurns/, `maxTurns=${JSON.stringify(value)}: ${output}`);
  }
});

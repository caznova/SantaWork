// Regression: a claude worker that exits 0 without a result event (cut stream or plain text) must fail
// the attempt and relay, not complete. Real runner loads from mods/claude-mod/dist; tool-only results still count.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { execFileSync } = require('child_process');
const { stripInheritedEnv } = require('./helpers/env');

const tmp = prefix => fs.mkdtempSync(path.join(os.tmpdir(), prefix));
const home = tmp('no-result-home-'), root = tmp('no-result-root-'), bin = tmp('no-result-bin-');
fs.mkdirSync(path.join(root, 'config'));
fs.writeFileSync(path.join(bin, 'maki'), `#!/bin/sh
m=""; prev=""; for a in "$@"; do [ "$prev" = "--model" ] && m="\${a#9router/}"; m="\${m#a/}"; prev="$a"; done
case "$m" in
  cut)
    echo '{"type":"system","subtype":"init","session_id":"s1","model":"cut"}'
    echo '{"type":"assistant","message":{"content":[{"type":"text","text":"Partial answer"}]}}'
    exit 0 ;;
  plain)
    echo 'PONG'
    exit 0 ;;
  toolonly)
    echo '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Bash","input":{"command":"ls"}}]}}'
    echo '{"type":"result","subtype":"success","is_error":false,"usage":{"output_tokens":7}}'
    exit 0 ;;
  good)
    echo '{"type":"assistant","message":{"content":[{"type":"text","text":"PONG"}]}}'
    echo '{"type":"result","subtype":"success","is_error":false,"result":"PONG","usage":{"output_tokens":2}}'
    exit 0 ;;
esac
`, { mode: 0o755 });
stripInheritedEnv();
process.env.HOME = home;
process.env.SANTACLAUDE_ROOT = root;
process.env.PATH = `${bin}:${process.env.PATH}`;

const DIST = path.join(__dirname, '..', 'mods/claude-mod', 'dist');
const { SupervisorBridge } = require(path.join(DIST, 'supervisor', 'supervisorBridge.js'));
const { DAGPipelineRunner } = require(path.join(DIST, 'supervisor', 'dagRunner.js'));
const { StreamJsonLog } = require(path.join(DIST, 'supervisor', 'workerOutput.js'));
const ledger = path.join(home, '.santawork', 'model-attempts.jsonl');
const task = model => ({ id: 'one', title: 'one', type: 'llm_worker', prompt: 'Reply with exactly: PONG', scope: [],
  dependsOn: [], status: 'pending', liveLog: [], modelBadge: { provider: 'a', model, effort: 'low', backend: '9router' } });
const pipeline = t => ({ pipelineId: `pipe_no_result_${Math.random().toString(36).slice(2)}`, name: 'no-result',
  status: 'idle', mode: 'fast', activeModelPool: [], roundRobinIndex: 0, tasks: [t] });
const skills = { resolveSkills: async () => ({ shortlist: [] }), exportSkill: async () => null, proposeTaskSkill: async () => null };
const runner = model => {
  const rotation = [model, 'good'].map(model => ({ provider: 'a', model, weight: 1 }));
  fs.writeFileSync(path.join(root, 'config', 'santawork.json'), JSON.stringify({
    mode_routes: { fast: { rotation } }, shared_pool: { rotation }, engine_policy: { step_timeout_seconds: 60 },
  }));
  const b = new SupervisorBridge(); b.sendMacNotification = () => {};
  return new DAGPipelineRunner(b, 4, { mintRunToken: async () => null }, undefined, skills);
};
const entries = p => fs.existsSync(ledger) ? fs.readFileSync(ledger, 'utf8').split('\n').filter(Boolean)
  .map(JSON.parse).filter(e => e.pipeline_id === p.pipelineId) : [];
const git = (cwd, ...a) => execFileSync('git', ['-c', 'user.email=t@t', '-c', 'user.name=t', ...a], { cwd, encoding: 'utf8' });
const repo = () => { const d = tmp('no-result-repo-'); git(d, 'init', '-q'); git(d, 'commit', '-q', '--allow-empty', '-m', 'one'); return d; };

for (const model of ['cut', 'plain']) test(`${model}: no result event fails the attempt and relays`, { timeout: 20000 }, async () => {
  const p = pipeline(task(model));
  assert.strictEqual(await runner(model).executePipeline(p, repo()), true);
  assert.strictEqual(p.tasks[0].status, 'completed');
  const lines = entries(p);
  assert.deepStrictEqual(lines.map(e => [e.model, e.outcome]), [[model, 'exit'], ['good', 'ok']]);
  assert.match(lines[0].reason, /without a result event/);
  assert.strictEqual(lines[0].relay_to, 'a/good');
  assert.match(p.tasks[0].liveLog.join('\n'), new RegExp(`Relay Failover\\] ${model} exited 1 → handing off to good`));
});

test('no result event with no relay left fails the task', { timeout: 20000 }, async () => {
  const p = pipeline(task('cut'));
  const b = runner('cut');
  b.bridge.router.failover = () => null;
  assert.strictEqual(await b.executePipeline(p, repo()), false);
  assert.strictEqual(p.tasks[0].status, 'failed');
  assert.notStrictEqual(p.tasks[0].exitCode, 0);
  const lines = entries(p);
  assert.deepStrictEqual(lines.map(e => e.outcome), ['exit']);
  assert.match(lines[0].reason, /without a result event/);
});

test('tool-only success result without a string result still completes', { timeout: 20000 }, async () => {
  const p = pipeline(task('toolonly'));
  const b = runner('toolonly');
  b.bridge.router.failover = () => null;
  assert.strictEqual(await b.executePipeline(p, repo()), true);
  assert.strictEqual(p.tasks[0].status, 'completed');
  assert.deepStrictEqual(entries(p).map(e => e.outcome), ['ok']);
});

test('StreamJsonLog: resultEvent distinguishes success from assistant-only output', () => {
  const s = new StreamJsonLog();
  s.feed('{"type":"assistant","message":{"content":[{"type":"text","text":"PONG"}]}}\n');
  assert.strictEqual(s.resultEvent, false);
  s.feed('{"type":"result","subtype":"success","is_error":false,"result":"PONG","usage":{"output_tokens":2}}\n');
  assert.strictEqual(s.resultEvent, true);
  assert.strictEqual(s.verdict, undefined);
});

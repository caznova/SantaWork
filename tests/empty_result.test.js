// Regression: a claude worker that exits 0 with an empty result and zero output tokens (gpt-6-astra[1m] via
// 9router, 2026-10-19) must fail the attempt and relay, not complete. Real runner loads from mods/claude-mod/dist.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { execFileSync } = require('child_process');
const { stripInheritedEnv } = require('./helpers/env');

const tmp = prefix => fs.mkdtempSync(path.join(os.tmpdir(), prefix));
const home = tmp('empty-home-'), root = tmp('empty-root-'), bin = tmp('empty-bin-');
fs.mkdirSync(path.join(root, 'config'));
const rotation = ['astra-empty', 'good'].map(model => ({ provider: 'a', model, weight: 1 }));
fs.writeFileSync(path.join(root, 'config', 'santawork.json'), JSON.stringify({
  mode_routes: { fast: { rotation } }, shared_pool: { rotation }, engine_policy: { step_timeout_seconds: 60 },
}));
fs.writeFileSync(path.join(bin, 'maki'), `#!/bin/sh
m=""; prev=""; for a in "$@"; do [ "$prev" = "--model" ] && m="\${a#9router/}"; m="\${m#a/}"; prev="$a"; done
case "$m" in
  astra-empty)
    echo '[claude-code:unrecognized_model] model "astra-empty" is not a known Claude model' >&2
    echo '{"type":"system","subtype":"init","session_id":"s1","model":"astra-empty"}'
    echo '{"type":"result","subtype":"success","is_error":false,"result":"","usage":{"input_tokens":12,"output_tokens":0}}'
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
const task = () => ({ id: 'one', title: 'one', type: 'llm_worker', prompt: 'Reply with exactly: PONG', scope: [],
  dependsOn: [], status: 'pending', liveLog: [], modelBadge: { provider: 'a', model: 'astra-empty', effort: 'low', backend: '9router' } });
const pipeline = t => ({ pipelineId: `pipe_empty_${Math.random().toString(36).slice(2)}`, name: 'empty',
  status: 'idle', mode: 'fast', activeModelPool: [], roundRobinIndex: 0, tasks: [t] });
const skills = { resolveSkills: async () => ({ shortlist: [] }), exportSkill: async () => null, proposeTaskSkill: async () => null };
const runner = () => { const b = new SupervisorBridge(); b.sendMacNotification = () => {};
  return new DAGPipelineRunner(b, 4, { mintRunToken: async () => null }, undefined, skills); };
const entries = p => fs.existsSync(ledger) ? fs.readFileSync(ledger, 'utf8').split('\n').filter(Boolean)
  .map(JSON.parse).filter(e => e.pipeline_id === p.pipelineId) : [];
const git = (cwd, ...a) => execFileSync('git', ['-c', 'user.email=t@t', '-c', 'user.name=t', ...a], { cwd, encoding: 'utf8' });
const repo = () => { const d = tmp('empty-repo-'); git(d, 'init', '-q'); git(d, 'commit', '-q', '--allow-empty', '-m', 'one'); return d; };

test('empty result with zero output tokens fails the attempt and relays to the next model', { timeout: 20000 }, async () => {
  const p = pipeline(task());
  assert.strictEqual(await runner().executePipeline(p, repo()), true);
  assert.strictEqual(p.tasks[0].status, 'completed');
  const lines = entries(p);
  assert.deepStrictEqual(lines.map(e => [e.model, e.outcome]), [['astra-empty', 'exit'], ['good', 'ok']]);
  assert.match(lines[0].reason, /empty result/);
  assert.strictEqual(lines[0].relay_to, 'a/good');
  assert.match(p.tasks[0].liveLog.join('\n'), /Relay Failover\] astra-empty exited 1 → handing off to good/);
});

test('empty result with no relay left fails the task', { timeout: 20000 }, async () => {
  const p = pipeline(task());
  const b = runner();
  b.bridge.router.failover = () => null;
  assert.strictEqual(await b.executePipeline(p, repo()), false);
  assert.strictEqual(p.tasks[0].status, 'failed');
  assert.notStrictEqual(p.tasks[0].exitCode, 0);
  const lines = entries(p);
  assert.deepStrictEqual(lines.map(e => e.outcome), ['exit']);
  assert.match(lines[0].reason, /empty result/);
});

test('StreamJsonLog: empty result verdicts', () => {
  const run = (...evs) => { const s = new StreamJsonLog(); s.feed(evs.map(e => JSON.stringify(e)).join('\n') + '\n'); return s; };
  const res = (extra = {}) => ({ type: 'result', subtype: 'success', is_error: false, result: '', ...extra });
  assert.strictEqual(run(res({ usage: { output_tokens: 0 } })).verdict.ok, false);
  assert.match(run(res({ usage: { output_tokens: 0 } })).verdict.reason, /^empty result/);
  assert.strictEqual(run(res()).verdict.ok, false);
  assert.strictEqual(run(res({ result: '  ', usage: { output_tokens: 5 } })).verdict, undefined);
  const tool = { type: 'assistant', message: { content: [{ type: 'tool_use', name: 'Bash', input: { command: 'ls' } }] } };
  assert.strictEqual(run(tool, res()).verdict, undefined);
  const pong = run(res({ result: 'PONG' }));
  assert.strictEqual(pong.verdict, undefined);
  assert.strictEqual(pong.finalAnswer, 'PONG');
  const err = run({ type: 'result', is_error: true, result: 'boom' });
  assert.deepStrictEqual([err.verdict.ok, err.verdict.reason], [false, 'boom']);
});

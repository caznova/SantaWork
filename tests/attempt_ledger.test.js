// Permanent append-only attempt ledger (~/.santawork/model-attempts.jsonl, real code via mods/claude-mod/dist,
// `claude` is a stub on PATH): pool stats were impossible — pipeline state keeps only the FINAL model per task,
// live_log is trimmed, relays leave no record. Every settled attempt must append exactly one line matching the
// reader contract (another worker builds the dashboard reader against it), a task cancelled upstream writes
// nothing, and an unwritable ledger warns once without ever failing the task.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { execFileSync } = require('child_process');
const { stripInheritedEnv } = require('./helpers/env');

const tmp = p => fs.mkdtempSync(path.join(os.tmpdir(), p));
const home = tmp('ledger-home-');
const root = tmp('ledger-root-');
const bin = tmp('ledger-bin-');
fs.mkdirSync(path.join(root, 'config'));
const rot = ['bad', 'good'].map(model => ({ provider: 'a', model, weight: 1 }));
fs.writeFileSync(path.join(root, 'config', 'santawork.json'), JSON.stringify({
  mode_routes: { fast: { rotation: rot } }, shared_pool: { rotation: rot },
  engine_policy: { step_timeout_seconds: 60 },
}));
// stub CLI: argv is `--print --model <m> ...` (same shape as tests/task_output_log.test.js);
// nomarker exits 0 with a full report that merely lacks "JOB DONE": exit 0 completes the task.
// When LEDGER_CALLS is set, every invocation (worker or any confirmation spawn) appends one
// newline-flattened line (the -p prompt itself contains newlines).
fs.writeFileSync(path.join(bin, 'maki'), `#!/bin/sh
m=""; prev=""; for a in "$@"; do [ "$prev" = "--model" ] && m="\${a#9router/}"; m="\${m#a/}"; prev="$a"; done
[ -n "$LEDGER_CALLS" ] && { printf '%s' "$m $*" | tr '\\n' ' '; printf '\\n'; } >> "$LEDGER_CALLS"
case "$m" in
  bad)      echo 'upstream exploded' >&2; exit 1 ;;
  nomarker) echo '{"type":"result","subtype":"success","is_error":false,"result":"Stopped: port busy, see report"}'; exit 0 ;;
  *)        echo '{"type":"stream_event",{"type":"content_block_delta"}}'
            echo '{"type":"assistant","message":{"content":[{"type":"text","text":"done by '"$m"'"},{"type":"tool_use","name":"Bash","input":{"command":"ls"}}]}}'
            echo '{"type":"result","subtype":"success","is_error":false,"result":"done\\\\n**JOB DONE**"}'; exit 0 ;;
esac
`, { mode: 0o755 });
stripInheritedEnv();
process.env.HOME = home;
process.env.SANTACLAUDE_ROOT = root;
process.env.PATH = `${bin}:${process.env.PATH}`;

const DIST = path.join(__dirname, '..', 'mods/claude-mod', 'dist', 'supervisor');
const { SupervisorBridge } = require(path.join(DIST, 'supervisorBridge.js'));
const { DAGPipelineRunner } = require(path.join(DIST, 'dagRunner.js'));

const LEDGER = path.join(home, '.santawork', 'model-attempts.jsonl');
// the exact key set and order of the contract (schema v1)
const KEYS = ['v', 'ts_start', 'ts_end', 'duration_ms', 'pipeline_id', 'pipeline', 'task_id', 'cwd',
  'attempt', 'pool', 'pick', 'provider', 'model', 'effort', 'effort_source', 'outcome', 'exit_code', 'reason', 'relay_to'];
const PICKS = ['weighted', 'pinned', 'relay', 'cli_cap'];
const OUTCOMES = ['ok', 'exit', 'stalled', 'auth'];

const badge = model => ({ provider: 'a', model, effort: 'low', backend: '9router' });
// no model → the first attempt is drawn by router.next(...) (pick 'weighted'); a model pins it (pick 'pinned')
const llm = (id, model, dependsOn = []) => ({ id, title: id, type: 'llm_worker', prompt: 'do it', scope: [],
  dependsOn, status: 'pending', liveLog: [], ...(model ? { modelBadge: badge(model) } : {}) });
const script = (id, command) => ({ id, title: id, type: 'script_only', command, scope: [], dependsOn: [],
  status: 'pending', liveLog: [] });
const pipeline = tasks => ({ pipelineId: `pipe_ledger_${Math.random().toString(36).slice(2)}`, name: 'ledger',
  status: 'idle', mode: 'fast', activeModelPool: [], roundRobinIndex: 0, tasks });
const skills = { resolveSkills: async () => ({ shortlist: [] }), exportSkill: async () => null,
  proposeTaskSkill: async () => null };
const runner = () => { const b = new SupervisorBridge(); b.sendMacNotification = () => {}; return new DAGPipelineRunner(b, 4, { mintRunToken: async () => null }, undefined, skills); };
const git = (cwd, ...a) => execFileSync('git', ['-c', 'user.email=t@t', '-c', 'user.name=t', ...a], { cwd, encoding: 'utf8' }).trim();
const repo = () => { const d = fs.realpathSync(tmp('ledger-repo-')); git(d, 'init', '-q'); git(d, 'commit', '-q', '--allow-empty', '-m', 'one'); return d; };

/** The whole ledger: every line must parse as JSON and carry exactly the contract keys and types. */
const readLedger = () => {
  if (!fs.existsSync(LEDGER)) return [];
  return fs.readFileSync(LEDGER, 'utf8').split('\n').filter(Boolean).map((line, i) => {
    assert.ok(line.length < 4096, `line ${i} is ${line.length} bytes — contract is well under 4 KB`);
    let entry;
    try { entry = JSON.parse(line); } catch (e) { assert.fail(`line ${i} is not JSON: ${line}`); }
    assert.deepStrictEqual(Object.keys(entry), KEYS, `line ${i} keys must be exactly the contract keys`);
    assert.strictEqual(entry.v, 1, `line ${i} v`);
    assert.strictEqual(typeof entry.ts_start, 'number'); assert.ok(entry.ts_start > 1.7e9);
    assert.strictEqual(typeof entry.ts_end, 'number'); assert.ok(entry.ts_end >= entry.ts_start);
    assert.ok(Number.isInteger(entry.duration_ms) && entry.duration_ms >= 0, `line ${i} duration_ms`);
    assert.strictEqual(typeof entry.pipeline_id, 'string'); assert.ok(entry.pipeline_id);
    assert.strictEqual(typeof entry.pipeline, 'string');
    assert.strictEqual(typeof entry.task_id, 'string'); assert.ok(entry.task_id);
    assert.ok(entry.cwd === null || typeof entry.cwd === 'string');
    assert.ok(Number.isInteger(entry.attempt) && entry.attempt >= 1, `line ${i} attempt`);
    assert.ok(['fast', 'normal', 'pinned'].includes(entry.pool), `line ${i} pool: ${entry.pool}`);
    assert.ok(PICKS.includes(entry.pick), `line ${i} pick: ${entry.pick}`);
    assert.strictEqual(typeof entry.provider, 'string'); assert.ok(entry.provider);
    assert.strictEqual(typeof entry.model, 'string'); assert.ok(entry.model);
    assert.ok(entry.effort === null || typeof entry.effort === 'string');
    assert.ok(entry.effort_source === null || typeof entry.effort_source === 'string');
    assert.ok(OUTCOMES.includes(entry.outcome), `line ${i} outcome: ${entry.outcome}`);
    assert.ok(entry.exit_code === null || Number.isInteger(entry.exit_code), `line ${i} exit_code`);
    assert.ok(entry.reason === null || (typeof entry.reason === 'string' && entry.reason.length <= 300),
              `line ${i} reason: ${JSON.stringify(entry.reason)}`);
    assert.ok(entry.relay_to === null || typeof entry.relay_to === 'string');
    return entry;
  });
};
const forTask = (p, taskId) => readLedger().filter(l => l.pipeline_id === p.pipelineId && l.task_id === taskId);

test('relay bad→good: attempt 1 weighted/exit with relay_to, attempt 2 relay/ok', async () => {
  const p = pipeline([llm('relayme')]); // no pin: attempt 1 must come from router.next(...)
  const dir = repo();
  assert.strictEqual(await runner().executePipeline(p, dir), true);
  assert.ok(fs.existsSync(LEDGER), `the ledger exists at ${LEDGER}`);
  const lines = forTask(p, 'relayme');
  assert.strictEqual(lines.length, 2, `expected 2 ledger lines, got ${lines.length}`);
  const [a1, a2] = lines;
  assert.strictEqual(a1.attempt, 1);
  assert.strictEqual(a1.pick, 'weighted');
  assert.strictEqual(a1.outcome, 'exit');
  assert.strictEqual(a1.exit_code, 1);
  assert.strictEqual(a1.relay_to, 'a/good');
  assert.strictEqual(a1.provider, 'a');
  assert.strictEqual(a1.model, 'bad');
  assert.strictEqual(a1.pool, 'fast');
  assert.strictEqual(a1.effort, 'low');
  assert.strictEqual(a1.effort_source, 'fast pool');
  assert.strictEqual(a1.pipeline, p.name);
  assert.strictEqual(a1.cwd, dir, 'cwd is the pipeline cwd (the repo the run launched from)');
  assert.match(a1.reason, /exited 1/, `reason carries the why: ${a1.reason}`);
  assert.match(a1.reason, /upstream exploded/, `reason carries the last error line: ${a1.reason}`);
  assert.strictEqual(a2.attempt, 2);
  assert.strictEqual(a2.pick, 'relay');
  assert.strictEqual(a2.outcome, 'ok');
  assert.strictEqual(a2.exit_code, 0);
  assert.strictEqual(a2.relay_to, null, 'the successful last attempt hands off to nobody');
  assert.strictEqual(a2.model, 'good');
  assert.strictEqual(a2.reason, null);
  assert.ok(a2.ts_end >= a1.ts_end, 'lines settle in order');
});

test('a pinned task records pick=pinned on its first attempt', async () => {
  const p = pipeline([llm('pinnedme', 'good')]);
  assert.strictEqual(await runner().executePipeline(p, repo()), true);
  const lines = forTask(p, 'pinnedme');
  assert.strictEqual(lines.length, 1, `expected 1 ledger line, got ${lines.length}`);
  assert.strictEqual(lines[0].attempt, 1);
  assert.strictEqual(lines[0].pick, 'pinned');
  assert.strictEqual(lines[0].outcome, 'ok');
  assert.strictEqual(lines[0].model, 'good');
});

// Regression (owner decision 2026-10-17): a worker that exits 0 completes its task. The report content is
// the boss's to judge; the runner must not re-interrogate the worker or fail an honest partial report.
test('exit 0 without JOB DONE completes the task: ledger ok, no confirmation spawned', async () => {
  const callsFile = path.join(tmp('ledger-calls-'), 'invocations');
  process.env.LEDGER_CALLS = callsFile;
  try {
    const p = pipeline([llm('nomark', 'nomarker')]); // exits 0, final answer has no marker
    assert.strictEqual(await runner().executePipeline(p, repo()), true,
      'a successful exit completes the task even when the report has no marker');
    assert.strictEqual(p.tasks[0].status, 'completed');
    assert.strictEqual(p.tasks[0].exitCode, 0);
    const lines = forTask(p, 'nomark');
    assert.strictEqual(lines.length, 1, `expected 1 ledger line, got ${lines.length}`);
    assert.strictEqual(lines[0].outcome, 'ok');
    assert.strictEqual(lines[0].pick, 'pinned');
    assert.strictEqual(lines[0].exit_code, 0);
    assert.strictEqual(lines[0].reason, null);
    assert.strictEqual(lines[0].relay_to, null);
    const invocations = fs.readFileSync(callsFile, 'utf8').trim().split('\n').filter(Boolean);
    assert.strictEqual(invocations.length, 1,
      `expected only the worker spawn, got ${invocations.length}: ${invocations.join(' | ')}`);
    assert.ok(!invocations[0].includes('--resume'), 'no confirmation resume may be spawned');
    assert.ok(!invocations[0].includes('SantaClaude Completion Judge'), 'no judge may be spawned');
  } finally {
    delete process.env.LEDGER_CALLS;
  }
});

test('a task cancelled by an upstream failure writes no line', async () => {
  const p = pipeline([
    script('root', 'exit 1'),            // script tasks have no model attempts → no line either
    llm('dep', undefined, ['root']),     // never runs: its dependency failed
    llm('solo'),                         // independent: proves this pipeline did write lines
  ]);
  assert.strictEqual(await runner().executePipeline(p, repo()), false);
  assert.strictEqual(p.tasks.find(t => t.id === 'dep').status, 'failed');
  assert.match(p.tasks.find(t => t.id === 'dep').liveLog.join('\n'), /Cancelled: upstream root failed \(.+\)/);
  const lines = readLedger().filter(l => l.pipeline_id === p.pipelineId);
  assert.deepStrictEqual(lines.filter(l => l.task_id === 'dep'), [],
    'the cancelled task never started an attempt → nothing to record');
  assert.deepStrictEqual(lines.filter(l => l.task_id === 'root'), []);
  assert.ok(lines.some(l => l.task_id === 'solo' && l.outcome === 'ok'),
    'the independent task recorded its settled attempts');
});

test('an unwritable ledger path warns exactly once and the task still completes', async () => {
  const r = runner(); // bridge/router/slots bind to the working HOME before it is broken
  const h2 = tmp('ledger-home2-');
  fs.writeFileSync(path.join(h2, '.santawork'), 'not a directory'); // the state dir is now a FILE
  const saved = process.env.HOME;
  process.env.HOME = h2;
  try {
    const p = pipeline([llm('blocked')]);
    assert.strictEqual(await r.executePipeline(p, repo()), true, 'a ledger failure must never fail the task');
    assert.strictEqual(p.tasks[0].status, 'completed');
    const warns = p.tasks[0].liveLog.filter(l => l.startsWith('⚠️ attempt ledger:'));
    assert.strictEqual(warns.length, 1,
      `expected exactly one ledger warning (warn once per process), got ${warns.length}: ${warns.join(' | ')}`);
    assert.ok(!fs.existsSync(path.join(h2, '.santawork', 'model-attempts.jsonl')), 'nothing was written');
  } finally {
    process.env.HOME = saved;
    fs.rmSync(h2, { recursive: true, force: true });
  }
});

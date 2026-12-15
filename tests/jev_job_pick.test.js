// Pinned job category by TypeSafe Jev (mode_routes.pinned.jev = true), through the real dist
// jevJobPick + dagRunner, with a STUB helper injected at SANTA_JEV_HELPER. No test here reaches
// TypeSafe: the stub is the whole transport, and it records the exact JSON the runner put on its stdin.
const { test: retainedTest, retainFixture } = require('./helpers/retained_fixture');
let activeTest;
function test(name, body) {
  return retainedTest(name, t => {
    activeTest = t;
    for (const dir of [home, root, bin, ran]) retainFixture(t, dir, home);
    return body(t);
  });
}
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { execFileSync, spawnSync } = require('child_process');
const { cleanEnv } = require('./helpers/env');

const DIST = path.join(__dirname, '..', 'mods/claude-mod', 'dist');
const { pickJobWithJev, JEV_TIMEOUT_MS, helperScript } = require(path.join(DIST, 'supervisor', 'jevJobPick.js'));

const tmp = p => fs.mkdtempSync(path.join(os.tmpdir(), p));
const home = tmp('jev-home-');
const root = tmp('jev-root-');
const bin = tmp('jev-bin-');
const ran = tmp('jev-ran-');
const calls = path.join(ran, 'jev-calls.jsonl');   // every stdin payload the stub saw
const runs = path.join(ran, 'runs');
const configPath = path.join(root, 'config', 'santaclaude.json');
const OPUS = 'claude-opus-5-5-high';
const ARGON = 'gemini-4-argon-high';
const ASTRA = 'gpt-6-astra[1m]';
fs.mkdirSync(path.join(root, 'config'));

const cards = [
  {
    title: 'Root Cause',
    description: 'Investigate and isolate defects',
    names: [
      { name: 'rca', description: 'Find the root cause' },
      { name: 'bisect' }, // falls back to card.description
    ],
    models: [{ provider: 'agy', model: 'claude-opus-5-5' }, { provider: 'agy', model: 'gemini-4-argon' }],
  },
  {
    title: 'Code Review',
    names: [{ name: 'review', description: 'Code review of a diff' }],
    models: [{ provider: 'a', model: ASTRA }],
  },
  {
    names: [{ name: 'general' }], // falls back to name itself when neither name.description nor card.description is set
    models: [{ provider: 'agy', model: 'gemini-4-argon' }],
  },
];
const expectedOptions = {
  rca: 'Find the root cause',
  bisect: 'Investigate and isolate defects',
  review: 'Code review of a diff',
  general: 'general',
};

function writeConfig({ jev, defaultJob = 'general', customCards = cards } = {}) {
  fs.writeFileSync(configPath, JSON.stringify({
    mode_routes: {
      enabled: ['fast', 'normal', 'pinned'],
      fast: { rotation: [{ provider: 'agy', model: 'fast-m' }] },
      pinned: { jev: !!jev, default_job: defaultJob, cards: customCards },
    },
    shared_pool: { rotation: [{ provider: 'muse', model: 'normal-m', weight: 1 }] },
    engine_policy: { step_timeout_seconds: 60 },
  }));
  const t = new Date(Date.now() + 5000);
  fs.utimesSync(configPath, t, t);
}

// the stub helper: the injection point SANTA_JEV_HELPER names. Records stdin, answers by JEV_STUB_*.
fs.writeFileSync(path.join(bin, 'jev-stub'), `#!/usr/bin/env node
const startedNs = process.hrtime.bigint().toString();
const fs = require('fs');
const trace = event => {
  if (process.env.JEV_STUB_TRACE) fs.appendFileSync(process.env.JEV_STUB_TRACE, JSON.stringify({
    event, ns: process.hrtime.bigint().toString(), startedNs, pid: process.pid, mode: process.env.JEV_STUB_MODE || 'ok',
  }) + '\\n');
};
trace('stub-start');
const write = process.stdout.write.bind(process.stdout);
process.stdout.write = (...args) => { trace('stub-write'); return write(...args); };
process.on('exit', () => trace('stub-exit'));
// Deliberate latency injection, not synchronization: model a descheduled interpreter.
// The parent still uses the real spawn, stdout, close and watchdog path.
if (process.env.JEV_STUB_STARTUP_DELAY_MS) Atomics.wait(
  new Int32Array(new SharedArrayBuffer(4)), 0, 0, Number(process.env.JEV_STUB_STARTUP_DELAY_MS));
let raw = '';
process.stdin.on('data', c => raw += c);
process.stdin.on('end', () => {
  fs.appendFileSync(process.env.JEV_STUB_LOG, raw + '\\n');
  const mode = process.env.JEV_STUB_MODE || 'ok';
  const nrErr = process.env.JEV_STUB_NR_ERROR || undefined;
  const route = process.env.JEV_STUB_ROUTE || '9router';
  if (mode === 'error') {
    process.stdout.write(JSON.stringify({ error: 'http_503', ...(nrErr ? { ninerouter_error: nrErr } : {}) }) + '\\n');
    return;
  }
  if (mode === 'hang') { setInterval(() => {}, 1000); return; }
  if (mode === 'malformed') { process.stdout.write('not json at all\\n'); return; }
  if (mode === 'outside') { process.stdout.write(JSON.stringify({ job: 'deploy', probability: 1, ms: 5, route }) + '\\n'); return; }
  const p = JSON.parse(raw);
  const pick = process.env.JEV_STUB_JOB || 'none';
  const job = pick === 'none' ? null : pick;
  const prob = process.env.JEV_STUB_PROB === 'null' ? null : (job ? 0.91 : 0.4);
  process.stdout.write(JSON.stringify({
    job,
    probability: prob,
    ms: 324,
    route,
    ...(nrErr ? { ninerouter_error: nrErr } : {}),
  }) + '\\n');
});
`, { mode: 0o755 });
// the worker stubs: "<task id> <model>" per launch
fs.writeFileSync(path.join(bin, 'agy'), `#!/bin/sh
if [ "$1" = "models" ]; then
  printf '%s\\n' claude-opus-5-5-low claude-opus-5-5-medium claude-opus-5-5-high gemini-4-argon-low gemini-4-argon-medium gemini-4-argon-high fast-m-low
  exit 0
fi
echo "$SANTA_TASK_ID $7" >> "${runs}"
case "$SANTA_TASK_ID" in
  relay-*) if [ ! -f "${runs}.relay-once" ]; then : > "${runs}.relay-once"; exit 1; fi ;;
esac
printf '%s\\n' '{"event":"result","result":{"status":"SUCCESS","response":"ok\\n**JOB DONE**"}}'
`, { mode: 0o755 });
fs.writeFileSync(path.join(bin, 'claude'), `#!/bin/sh
echo "$SANTA_TASK_ID $3" >> "${runs}"
printf '%s\\n' '{"type":"result","subtype":"success","is_error":false,"result":"ok\\n**JOB DONE**"}'
`, { mode: 0o755 });

const git = (cwd, ...a) => execFileSync('git', ['-c', 'user.email=t@t', '-c', 'user.name=t', ...a], { cwd, encoding: 'utf8' }).trim();
function run(spec, jevEnv = {}, cfgOpts = { jev: true }) {
  writeConfig(cfgOpts);
  const r = tmp('jev-repo-');
  retainFixture(activeTest, r, home);
  git(r, 'init', '-q'); git(r, 'commit', '-q', '--allow-empty', '-m', 'one');
  fs.writeFileSync(path.join(r, 'spec.json'), JSON.stringify(spec));
  fs.rmSync(runs, { force: true });
  fs.rmSync(calls, { force: true });
  fs.rmSync(`${runs}.relay-once`, { force: true });
  fs.rmSync(path.join(home, '.santaclaude', 'pinned-recent-failures.json'), { force: true });
  fs.rmSync(path.join(home, '.santaclaude', 'pipelines'), { recursive: true, force: true });
  const envMap = cleanEnv({
    HOME: home, SANTACLAUDE_ROOT: root, PATH: `${bin}:${process.env.PATH}`,
    SANTA_STUDIO_HOST: '127.0.0.1', SANTA_WORKER_MEMORY_PORT: '1', SANTA_SKILL_RESOLVER_PORT: '1',
    SANTA_JEV_HELPER: path.join(bin, 'jev-stub'), JEV_STUB_LOG: calls,
    JEV_STUB_JOB: 'review', ...jevEnv,
  });
  if (jevEnv.SANTA_JEV_HELPER === null) delete envMap.SANTA_JEV_HELPER;
  const out = spawnSync(process.execPath, [path.join(DIST, 'index.js'), 'run', 'spec.json', '--foreground'], {
    cwd: r, encoding: 'utf8', timeout: 60000,
    env: envMap,
  });
  let lines = [];
  try { lines = fs.readFileSync(runs, 'utf8').trim().split('\n').filter(Boolean); } catch {}
  const seen = fs.existsSync(calls) ? fs.readFileSync(calls, 'utf8').trim().split('\n').filter(Boolean).map(JSON.parse) : [];
  const folder = path.join(home, '.santaclaude', 'pipelines');
  const snaps = fs.existsSync(folder) ? fs.readdirSync(folder).filter(f => f.endsWith('.json')).map(f => path.join(folder, f)) : [];
  const logs = snaps.length ? Object.fromEntries(JSON.parse(fs.readFileSync(snaps[0], 'utf8')).tasks.map(t => [t.id, (t.live_log || []).join('\n')])) : {};
  return { out: out.stdout + out.stderr, lines, seen, logs };
}
const task = (id, extra = {}) => ({ id, type: 'llm_worker', title: `title-of-${id}`, prompt: 'do it', effort: 'high', ...extra });

// ---------------------------------------------------------------- pickJobWithJev unit contract
// NOTE: every case here points SANTA_JEV_HELPER at the stub. The default `/usr/bin/python3 jev_job_pick.py`
// path would look a real key up and could reach TypeSafe — no test may take it.

async function assertUnitContract(t, startupDelayMs = 0) {
  const stub = path.join(bin, 'jev-stub');
  // Optional fixture-only telemetry: delegate unchanged to the real spawn and picker.
  if (process.env.JEV_STUB_TRACE) {
    const cp = require('child_process');
    const spawn = cp.spawn;
    t.mock.method(cp, 'spawn', (command, args, options) => {
      const ns = process.hrtime.bigint().toString();
      const child = spawn(command, args, options);
      const trace = (event, at = process.hrtime.bigint().toString(), extra = {}) => fs.appendFileSync(
        process.env.JEV_STUB_TRACE, JSON.stringify({ event, ns: at, pid: child.pid, mode: options.env.JEV_STUB_MODE, ...extra }) + '\n');
      trace('spawn', ns);
      child.stdout.once('data', () => trace('first-stdout'));
      child.once('exit', (code, signal) => trace('exit', undefined, { code, signal }));
      child.once('close', (code, signal) => trace('close', undefined, { code, signal }));
      return child;
    });
  }
  const base = { SANTA_JEV_HELPER: stub, JEV_STUB_LOG: path.join(tmp('jev-log-'), 'l'),
    JEV_STUB_STARTUP_DELAY_MS: String(startupDelayMs || process.env.JEV_STUB_STARTUP_DELAY_MS || 0) };
  // These cases assert classification, NOT response latency. Leave scheduling headroom
  // for a spawned interpreter; the hang case below separately pins the 300ms watchdog.
  const classificationDeadlineMs = 30000;
  const withMode = (mode, extra = {}) => {
    const values = { ...base, JEV_STUB_MODE: mode, ...extra };
    const previous = Object.fromEntries(Object.keys(values).map(k => [k, process.env[k]]));
    for (const [k, v] of Object.entries(values)) process.env[k] = v;
    let restored = false;
    const restore = () => {
      if (restored) return;
      restored = true;
      for (const [k, v] of Object.entries(previous)) {
        if (v === undefined) delete process.env[k]; else process.env[k] = v;
      }
    };
    t.after(restore); // An assertion failure must not change subsequent helpers' behavior.
    return restore;
  };
  let restore = withMode('hang');
  let r = await pickJobWithJev('s', { rca: 'x' }, { timeoutMs: 300 });
  assert.strictEqual(r.error, 'timeout');
  assert.strictEqual(r.job, null);
  assert.ok(r.ms >= 250, `ms=${r.ms}`);
  restore();

  restore = withMode('malformed');
  r = await pickJobWithJev('s', { rca: 'x' }, { timeoutMs: classificationDeadlineMs });
  assert.strictEqual(r.error, 'malformed_helper_output');
  restore();

  restore = withMode('outside');
  r = await pickJobWithJev('s', { rca: 'x' }, { timeoutMs: classificationDeadlineMs });
  assert.strictEqual(r.error, 'choice_outside_options');
  restore();

  restore = withMode('error');
  r = await pickJobWithJev('s', { rca: 'x' }, { timeoutMs: classificationDeadlineMs });
  assert.deepStrictEqual(r.error, 'http_503');
  restore();

  // a job answer inside the options is accepted (9router route)
  restore = withMode('ok', { JEV_STUB_JOB: 'rca' });
  r = await pickJobWithJev('s', { rca: 'x', review: 'y' }, { timeoutMs: classificationDeadlineMs });
  assert.deepStrictEqual(r, { job: 'rca', probability: 0.91, ms: 324, route: '9router' });
  restore();

  // null probability is preserved as null (not coerced to 0), and typesafe fallback carries ninerouterError
  restore = withMode('ok', { JEV_STUB_JOB: 'rca', JEV_STUB_PROB: 'null', JEV_STUB_ROUTE: 'typesafe', JEV_STUB_NR_ERROR: 'http_503' });
  r = await pickJobWithJev('s', { rca: 'x', review: 'y' }, { timeoutMs: classificationDeadlineMs });
  assert.deepStrictEqual(r, { job: 'rca', probability: null, ms: 324, route: 'typesafe', ninerouterError: 'http_503' });
  restore();
}

test('pickJobWithJev: timeout, malformed output and an answer outside the options all come back as errors', t => assertUnitContract(t));
test('pickJobWithJev: classification survives slow helper startup while the hang still times out', t => assertUnitContract(t, 2100));

test('helperScript() points at the script that ships inside the plugin', () => {
  // dist/supervisor/jevJobPick.js → <plugin root>/scripts/jev_job_pick.py
  assert.strictEqual(helperScript(), path.resolve(DIST, '..', 'scripts', 'jev_job_pick.py'));
  assert.ok(fs.existsSync(helperScript()), 'the helper must ship beside dist/ in the plugin');
});

// ---------------------------------------------------------------- through the real runner

test('jev on: Jev picks a name even when the task asked for a different one, and that card runs', () => {
  // the task hints rca; the stub answers review → Code Review card's list (gpt-6-astra[1m]) must run
  const { out, lines, seen, logs } = run({ tasks: [task('crit', { job: 'rca' })] }, { JEV_STUB_JOB: 'review' });
  assert.match(out, /all tasks passed/);
  assert.deepStrictEqual(lines, [`crit ${ASTRA}`]);
  assert.strictEqual(seen.length, 1);
  assert.match(logs.crit, /jev → review \(card: Code Review, p=0\.91, 324 ms, via 9router\)/);
  assert.match(logs.crit, /pool: pinned, job review \(card Code Review\)/);
  // and the attempt ledger record carries both the human line and structured fields
  const ledger = fs.readFileSync(path.join(home, '.santaclaude', 'model-attempts.jsonl'), 'utf8').trim().split('\n').map(JSON.parse);
  const rec = ledger.filter(e => e.task_id === 'crit').pop();
  assert.strictEqual(rec.jev, 'jev → review (card: Code Review, p=0.91, 324 ms, via 9router)');
  assert.strictEqual(rec.jev_name, 'review');
  assert.strictEqual(rec.jev_card, 'Code Review');
  assert.strictEqual(rec.jev_p, 0.91);
  assert.strictEqual(rec.jev_ms, 324);
  assert.strictEqual(rec.jev_fallback, undefined);
  assert.strictEqual(rec.pool, 'pinned');
});

test('jev on: the egress is exactly the title, the first 500 prompt chars and the job options with description fallback', () => {
  const marker = 'XYZZY-NEVER-SENT-XYZZY';
  const prompt = 'A'.repeat(500) + marker + 'B'.repeat(400);
  const { out, seen } = run({ tasks: [task('crit', { job: 'rca', prompt, title: 'Fix the ledger' })] }, { JEV_STUB_JOB: 'review' });
  assert.match(out, /all tasks passed/);
  assert.strictEqual(seen.length, 1);
  const p = seen[0];
  assert.deepStrictEqual(Object.keys(p).sort(), ['options', 'state_text', 'timeout_s']);
  assert.deepStrictEqual(p.options, expectedOptions);
  assert.ok(typeof p.timeout_s === 'number' && p.timeout_s > 0);
  const state = p.state_text;
  assert.match(state, /task title: Fix the ledger/);
  assert.match(state, /task prompt \(first 500 characters\): A{500}/);
  assert.match(state, /suggested job: rca/);
  assert.ok(!state.includes(marker), 'characters past 500 must not leave the host');
  assert.ok(!state.includes('B'.repeat(50)));
  // none of the runner's richer context may be in it: no memory block, handoff note, skill prompt or preamble
  for (const banned of ['Relay Handoff', 'SantaClaude Active Skill', 'approved memories', 'Worker Preamble', 'git status']) {
    assert.ok(!state.includes(banned), `${banned} leaked into the Jev state text`);
  }
  assert.strictEqual(JSON.stringify(p).includes('sk-'), false);
});

test('jev on with committed example seed names: helper receives all 30 names and picking an alias uses its card', () => {
  const repoCfg = JSON.parse(fs.readFileSync(path.join(__dirname, '..', 'config', 'santaclaude-example.json'), 'utf8'));
  const seedCards = structuredClone(repoCfg.mode_routes.pinned.cards);
  const debugCard = seedCards.find(card => card.title === 'critical-debug');
  debugCard.models = [
    { provider: 'agy', model: 'gemini-4-argon' },
    ...debugCard.models.filter(model => model.provider !== 'agy'),
  ];
  const { out, lines, seen, logs } = run(
    { tasks: [task('seed-task')] },
    { JEV_STUB_JOB: 'flaky-test' },
    { jev: true, defaultJob: 'general', customCards: seedCards }
  );
  assert.match(out, /all tasks passed/);
  assert.strictEqual(seen.length, 1);
  const optKeys = Object.keys(seen[0].options);
  assert.strictEqual(optKeys.length, 30, `expected 30 seed names, got ${optKeys.length}`);
  assert.match(seen[0].options['coding'], /\S/);
  assert.match(seen[0].options['boss-work'], /\S/);
  assert.strictEqual(seen[0].options['flaky-test'], 'A test that passes and fails intermittently; find the nondeterminism.');
  assert.strictEqual(seen[0].options['regression'], 'Something that used to work broke after a change; bisect and fix with a regression test.');
  // flaky-test draws from the critical-debug card, not another job's models.
  assert.strictEqual(lines.length, 1);
  assert.ok(debugCard.models.some(m => lines[0] === `seed-task ${m.model}${m.provider === 'agy' ? '-high' : ''}`));
  assert.match(logs['seed-task'], /jev → flaky-test \(card: critical-debug, p=0\.91, 324 ms, via 9router\)/);
  assert.match(logs['seed-task'], /pool: pinned, job flaky-test \(card critical-debug\)/);
});

test('jev on with >254 names: refuses to call Jev and falls back with reason too_many_names', () => {
  const manyNames = Array.from({ length: 255 }, (_, i) => ({ name: `job-${i}`, description: `desc ${i}` }));
  const bigCards = [{ title: 'Huge Card', names: manyNames, models: [{ provider: 'agy', model: 'claude-opus-5-5' }] }];
  const { out, lines, seen, logs } = run(
    { tasks: [task('big', { job: 'job-0' })] },
    { JEV_STUB_JOB: 'job-1' },
    { jev: true, defaultJob: 'job-0', customCards: bigCards }
  );
  assert.match(out, /all tasks passed/);
  assert.strictEqual(seen.length, 0, 'Jev must NOT be called when total names > 254');
  assert.deepStrictEqual(lines, [`big ${OPUS}`]);
  assert.match(logs.big, /jev unavailable \(too_many_names\) -> job job-0/);
  const ledger = fs.readFileSync(path.join(home, '.santaclaude', 'model-attempts.jsonl'), 'utf8').trim().split('\n').map(JSON.parse);
  const rec = ledger.filter(e => e.task_id === 'big').pop();
  assert.strictEqual(rec.jev_fallback, 'too_many_names');
  assert.strictEqual(rec.jev, 'jev unavailable (too_many_names) -> job job-0');
});

test('jev on: a "none" answer falls back to the task job, and to default_job when there is no hint', () => {
  const hinted = run({ tasks: [task('crit', { job: 'rca' })] }, { JEV_STUB_JOB: 'none' });
  assert.match(hinted.out, /all tasks passed/);
  assert.strictEqual(hinted.lines.length, 1);
  assert.ok([`crit ${OPUS}`, `crit ${ARGON}`].includes(hinted.lines[0])); // rca, not review
  assert.match(hinted.logs.crit, /jev → rca \(card: Root Cause, p=0\.40, 324 ms, via 9router, jev chose none -> suggested job\)/);
  const unhinted = run({ tasks: [task('crit')] }, { JEV_STUB_JOB: 'none' });
  assert.match(unhinted.out, /all tasks passed/);
  assert.deepStrictEqual(unhinted.lines, [`crit ${ARGON}`]);  // default_job = general
  assert.match(unhinted.logs.crit, /jev → general \(card: general, p=0\.40, 324 ms, via 9router, jev chose none -> default_job\)/);
});

test('jev on: a helper error or timeout falls back and says so in the live log', () => {
  const failed = run({ tasks: [task('crit', { job: 'rca' })] }, { JEV_STUB_MODE: 'error' });
  assert.match(failed.out, /all tasks passed/);
  assert.strictEqual(failed.lines.length, 1);
  assert.ok([`crit ${OPUS}`, `crit ${ARGON}`].includes(failed.lines[0]));
  assert.match(failed.logs.crit, /jev unavailable \(http_503\) -> job rca/);
  const hung = run({ tasks: [task('crit', { job: 'rca' })] }, { JEV_STUB_MODE: 'hang' });
  assert.match(hung.out, /all tasks passed/);
  assert.strictEqual(hung.lines.length, 1);
  assert.ok([`crit ${OPUS}`, `crit ${ARGON}`].includes(hung.lines[0]));
  assert.match(hung.logs.crit, /jev unavailable \(timeout\) -> job rca/);
  // and the task is never failed or stalled by Jev alone
  assert.match(failed.out, /COMPLETED/);
});

test('jev on: 9router primary route, 9router failure -> TypeSafe fallback, both failing, outside options, and zero key leakage', () => {
  // Run the REAL python helper (mods/claude-mod/scripts/jev_job_pick.py) with an injected fake jev_choice.py
  // (no network, fake keys) to verify the full 9router -> TypeSafe fallback chain through the runner.
  const nrKey = 'sk-9router-secret-test-key-never-log';
  const tsKey = 'sk-typesafe-secret-test-key-never-log';
  const fakeJev = path.join(tmp('jev-fake-'), 'jev_choice.py');
  fs.writeFileSync(fakeJev, `
import os
SYSTEM_CA_FILE = "/nonexistent"
class JevUnavailable(Exception):
    pass
class _Pick:
    def __init__(self, choice, p):
        self.choice, self.probability = choice, p
def lookup_ninerouter():
    return "http://127.0.0.1:20128/v1/systemone", "${nrKey}"
def lookup_key():
    return "${tsKey}"
class JevChoiceSelector:
    def __init__(self, key, *, endpoint="https://api.typesafe.ai/v1/systemone", model="jev-latest", **kw):
        assert key in ("${nrKey}", "${tsKey}")
        self.endpoint = endpoint
        self.model = model
    def choose(self, state, qid, instructions, options, none_option):
        scenario = os.environ.get("FAKE_SCENARIO", "nr_ok")
        is_nr = "127.0.0.1:20128" in self.endpoint
        if scenario == "nr_ok":
            assert is_nr and self.model == "oc/jev-1.13-free"
            return _Pick("review", 0.93)
        if scenario == "nr_null_prob":
            assert is_nr
            return _Pick("review", None)
        if scenario == "nr_fail_ts_ok":
            if is_nr:
                raise JevUnavailable("http_503")
            assert self.model == "jev-latest"
            return _Pick("review", 0.88)
        if scenario == "outside_then_fail":
            if is_nr:
                raise JevUnavailable("choice_outside_options")
            raise JevUnavailable("choice_outside_options")
        if scenario == "both_fail":
            raise JevUnavailable("http_503" if is_nr else "http_502")
        raise JevUnavailable("unexpected_scenario")
`);
  const checkNoKeys = (res) => {
    const ledgerRaw = fs.existsSync(path.join(home, '.santaclaude', 'model-attempts.jsonl'))
      ? fs.readFileSync(path.join(home, '.santaclaude', 'model-attempts.jsonl'), 'utf8') : '';
    const combined = `${res.out}\n${Object.values(res.logs).join('\n')}\n${ledgerRaw}`;
    assert.strictEqual(combined.includes(nrKey), false, '9router key leaked');
    assert.strictEqual(combined.includes(tsKey), false, 'TypeSafe key leaked');
  };

  // 1. 9router succeeds
  let res = run(
    { tasks: [task('nr-ok', { job: 'rca' })] },
    { SANTA_JEV_HELPER: null, SANTA_JEV_CHOICE_PY: fakeJev, FAKE_SCENARIO: 'nr_ok' }
  );
  assert.match(res.out, /all tasks passed/);
  assert.deepStrictEqual(res.lines, [`nr-ok ${ASTRA}`]);
  assert.match(res.logs['nr-ok'], /jev → review \(card: Code Review, p=0\.93, \d+ ms, via 9router\)/);
  assert.doesNotMatch(res.logs['nr-ok'], /jev via 9router failed/);
  checkNoKeys(res);

  // 2. 9router succeeds with null probability -> logs p=?
  res = run(
    { tasks: [task('nr-nullp', { job: 'rca' })] },
    { SANTA_JEV_HELPER: null, SANTA_JEV_CHOICE_PY: fakeJev, FAKE_SCENARIO: 'nr_null_prob' }
  );
  assert.match(res.out, /all tasks passed/);
  assert.match(res.logs['nr-nullp'], /jev → review \(card: Code Review, p=\?, \d+ ms, via 9router\)/);
  checkNoKeys(res);

  // 3. 9router fails (http_503) -> TypeSafe succeeds
  res = run(
    { tasks: [task('nr-fallback', { job: 'rca' })] },
    { SANTA_JEV_HELPER: null, SANTA_JEV_CHOICE_PY: fakeJev, FAKE_SCENARIO: 'nr_fail_ts_ok' }
  );
  assert.match(res.out, /all tasks passed/);
  assert.deepStrictEqual(res.lines, [`nr-fallback ${ASTRA}`]);
  assert.match(res.logs['nr-fallback'], /jev via 9router failed \(http_503\) -> typesafe/);
  assert.match(res.logs['nr-fallback'], /jev → review \(card: Code Review, p=0\.88, \d+ ms, via typesafe\)/);
  checkNoKeys(res);

  // 4. Both fail -> runner falls back to task job (review)
  res = run(
    { tasks: [task('both-fail', { job: 'review' })] },
    { SANTA_JEV_HELPER: null, SANTA_JEV_CHOICE_PY: fakeJev, FAKE_SCENARIO: 'both_fail' }
  );
  assert.match(res.out, /all tasks passed/);
  assert.deepStrictEqual(res.lines, [`both-fail ${ASTRA}`]);
  assert.match(res.logs['both-fail'], /jev via 9router failed \(http_503\) -> typesafe/);
  assert.match(res.logs['both-fail'], /jev unavailable \(http_502\) -> job review/);
  checkNoKeys(res);

  // 5. Answer outside options -> treated as failure and falls back
  res = run(
    { tasks: [task('outside-fail', { job: 'review' })] },
    { SANTA_JEV_HELPER: null, SANTA_JEV_CHOICE_PY: fakeJev, FAKE_SCENARIO: 'outside_then_fail' }
  );
  assert.match(res.out, /all tasks passed/);
  assert.deepStrictEqual(res.lines, [`outside-fail ${ASTRA}`]);
  assert.match(res.logs['outside-fail'], /jev via 9router failed \(choice_outside_options\) -> typesafe/);
  assert.match(res.logs['outside-fail'], /jev unavailable \(choice_outside_options\) -> job review/);
  checkNoKeys(res);
});

test('jev on: the job is chosen ONCE per task and relays reuse it', () => {
  // the task hints `general`, Jev answers `bisect` (an alias on Root Cause card); `relay-x` fails on Root Cause's
  // first draw, so the relay must take the OTHER model — without asking Jev again
  const { out, lines, seen, logs } = run({ tasks: [task('relay-x', { job: 'general' })] }, { JEV_STUB_JOB: 'bisect' });
  assert.match(out, /all tasks passed/);
  assert.deepStrictEqual([...lines].sort(), [`relay-x ${OPUS}`, `relay-x ${ARGON}`]);
  assert.strictEqual(seen.length, 1, 'Jev must be asked once per task, not per attempt');
  assert.ok(logs['relay-x'].includes(`handing off to ${lines[1].split(' ')[1].replace(/-high$/, '')}`));
  // Jev's card choice sticks through the relay.
  assert.match(logs['relay-x'], /attempt 2\/2 → agy\/(claude-opus-5-5|gemini-4-argon) \(effort: high \(spec\), pool: pinned, job bisect \(card Root Cause\) — task job general\)/);
});

test('jev off: the helper is never spawned and the task/spec job chain decides', () => {
  writeConfig({ jev: false });
  const r = tmp('jev-repo-');
  retainFixture(activeTest, r, home);
  git(r, 'init', '-q'); git(r, 'commit', '-q', '--allow-empty', '-m', 'one');
  fs.writeFileSync(path.join(r, 'spec.json'), JSON.stringify({ tasks: [task('crit', { job: 'review' })] }));
  fs.rmSync(runs, { force: true });
  fs.rmSync(calls, { force: true });
  const out = spawnSync(process.execPath, [path.join(DIST, 'index.js'), 'run', 'spec.json', '--foreground'], {
    cwd: r, encoding: 'utf8', timeout: 60000,
    env: cleanEnv({
      HOME: home, SANTACLAUDE_ROOT: root, PATH: `${bin}:${process.env.PATH}`,
      SANTA_STUDIO_HOST: '127.0.0.1', SANTA_WORKER_MEMORY_PORT: '1', SANTA_SKILL_RESOLVER_PORT: '1',
      SANTA_JEV_HELPER: path.join(bin, 'jev-stub'), JEV_STUB_LOG: calls, JEV_STUB_JOB: 'rca',
    }),
  });
  assert.match(out.stdout + out.stderr, /all tasks passed/);
  assert.ok(!fs.existsSync(calls), 'jev off must not spawn the helper at all');
  assert.deepStrictEqual(fs.readFileSync(runs, 'utf8').trim().split('\n'), [`crit ${ASTRA}`]);
});

test('jev on with no job anywhere: the pick-time check fails the task with the grouped category list', () => {
  // the launch check is skipped while Jev is on (Jev is supposed to supply the job), so a "none" answer
  // with no hint and no default_job is decided at pick time — and it must fail loudly, not guess
  writeConfig({ jev: true, defaultJob: null });
  const r = tmp('jev-repo-');
  retainFixture(activeTest, r, home);
  git(r, 'init', '-q'); git(r, 'commit', '-q', '--allow-empty', '-m', 'one');
  fs.writeFileSync(path.join(r, 'spec.json'), JSON.stringify({ tasks: [task('crit')] }));
  fs.rmSync(runs, { force: true });
  fs.rmSync(calls, { force: true });
  const out = spawnSync(process.execPath, [path.join(DIST, 'index.js'), 'run', 'spec.json', '--foreground'], {
    cwd: r, encoding: 'utf8', timeout: 60000,
    env: cleanEnv({
      HOME: home, SANTACLAUDE_ROOT: root, PATH: `${bin}:${process.env.PATH}`,
      SANTA_STUDIO_HOST: '127.0.0.1', SANTA_WORKER_MEMORY_PORT: '1', SANTA_SKILL_RESOLVER_PORT: '1',
      SANTA_JEV_HELPER: path.join(bin, 'jev-stub'), JEV_STUB_LOG: calls, JEV_STUB_JOB: 'none',
    }),
  });
  const text = out.stdout + out.stderr;
  assert.match(text, /pinned pool needs a job for task crit/);
  assert.match(text, /Root Cause: rca, bisect; Code Review: review; general: general/);
  assert.match(text, /some tasks failed/);
  assert.ok(!fs.existsSync(runs), 'nothing may run without a job');
  assert.ok(fs.existsSync(calls), 'Jev was still asked first');
});

void JEV_TIMEOUT_MS;


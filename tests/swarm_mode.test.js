// Which pool a swarm task draws from, through the real dist router + `run` command + dagRunner.
//
// The REQUEST is fixed at launch: task "mode" (a task "job" implies pinned) > --mode > spec "mode" >
// a task other tasks depend on asks for fast > none.
// The POOL follows the operator's ticks (mode_routes.enabled) at EVERY pick — a requested pool that is enabled is
// used, a disabled one is remapped to the highest-priority enabled pool (pinned > normal > fast) and the
// attempt log says so; no request → the highest-priority enabled pool.
//
// The fast pool holds only agy "fast-m", the normal pool only muse "normal-m" and the pinned jobs only
// agy "claude-opus-5-5-high" / "gemini-4-argon-high", so the stub that ran (and the --model it received)
// says which pool was used.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { execFileSync, spawnSync } = require('child_process');
const { cleanEnv } = require('./helpers/env');

const DIST = path.join(__dirname, '..', 'mods/claude-mod', 'dist');
const { assignModes, jobModeConflict, modeFromArgs, parseMode, poolLabel, resolvePool } =
  require(path.join(DIST, 'supervisor', 'swarmMode.js'));

const tmp = p => fs.mkdtempSync(path.join(os.tmpdir(), p));
const home = tmp('sm-home-');
const root = tmp('sm-root-');
const bin = tmp('sm-bin-');
const ran = tmp('sm-ran-');
const configPath = path.join(root, 'config', 'santaclaude.json');
const FAST_M = 'fast-m-low';
const OPUS_MED = 'claude-opus-5-5-medium';
const ARGON_MED = 'gemini-4-argon-medium';
const OPUS_HIGH = 'claude-opus-5-5-high';
const ARGON_HIGH = 'gemini-4-argon-high';
fs.mkdirSync(path.join(root, 'config'));

const cards = [
  {
    title: 'Root Cause',
    description: 'Investigate and isolate defects',
    names: [
      { name: 'rca', description: 'Find the root cause' },
      { name: 'bisect', description: 'Bisect a regression' },
    ],
    models: [{ provider: 'agy', model: 'claude-opus-5-5' }, { provider: 'agy', model: 'gemini-4-argon' }],
  },
  {
    title: 'General',
    names: [{ name: 'general', description: 'Anything else' }],
    models: [{ provider: 'agy', model: 'gemini-4-argon' }],
  },
];
/** The ticks decide everything; write them (and the pools) before each run. */
function writeConfig(enabled, extra = {}) {
  fs.writeFileSync(configPath, JSON.stringify({
    mode_routes: {
      enabled,
      fast: {
        rotation: extra.fastRotation || [{ provider: 'agy', model: 'fast-m' }],
        ...(extra.fastEffort ? { effort: extra.fastEffort } : {}),
        ...(extra.fastExtra || {}),
      },
      pinned: { default_job: 'general', cards: extra.cards || cards, ...(extra.pinnedExtra || {}) },
    },
    engine_policy: { step_timeout_seconds: 60 },
  }));
  const t = new Date(Date.now() + 5000);
  fs.utimesSync(configPath, t, t);  // a mid-run rewrite must look newer than the one the runner loaded
}
writeConfig(['fast', 'pinned']);

// each stub records "<task id> <model>" (SANTA_TASK_ID is set by the runner) and reports success;
// `relay-*` fails its first attempt regardless of the random draw; `fail-*` always fails
const agyStub = `#!/bin/sh
if [ "$1" = "models" ]; then
  printf '%s\\n' fast-m-low fast-m-medium fast-m-high claude-opus-5-5-low claude-opus-5-5-medium claude-opus-5-5-high gemini-4-argon-low gemini-4-argon-medium gemini-4-argon-high
  exit 0
fi
echo "$SANTA_TASK_ID $7" >> "${ran}/runs"
case "$SANTA_TASK_ID" in
  relay-*) if [ ! -f "${ran}/relay-once" ]; then : > "${ran}/relay-once"; exit 1; fi ;;
  fail-*) exit 1 ;;
esac
printf '%s\\n' '{"event":"result","result":{"status":"SUCCESS","response":"ok\\n**JOB DONE**"}}'
`;
fs.writeFileSync(path.join(bin, 'agy'), agyStub, { mode: 0o755 });
fs.writeFileSync(path.join(bin, 'muse'), `#!/bin/sh
echo "$SANTA_TASK_ID $4" >> "${ran}/runs"
echo "$SANTA_TASK_ID $*" >> "${ran}/muse-argv"
case "$SANTA_TASK_ID" in
  fail-*) exit 1 ;;
esac
printf '%s\\n' '{"payload_type":"run.terminal.completed","payload":{"terminal":"completed","text":"ok\\n**JOB DONE**"}}'
`, { mode: 0o755 });
fs.writeFileSync(path.join(bin, 'claude'), '#!/bin/sh\necho "claude spawned" >&2\nexit 1\n', { mode: 0o755 });

const git = (cwd, ...a) => execFileSync('git', ['-c', 'user.email=t@t', '-c', 'user.name=t', ...a], { cwd, encoding: 'utf8' }).trim();
const recentFile = path.join(home, '.santaclaude', 'pinned-recent-failures.json');
const run = (spec, ...flags) => {
  const extraEnv = (flags.length && typeof flags[flags.length - 1] === 'object' && !Array.isArray(flags[flags.length - 1]))
    ? flags.pop()
    : {};
  const { preserveRecentFailures = false, ...workerEnv } = extraEnv;
  if (!preserveRecentFailures) fs.rmSync(recentFile, { force: true });
  fs.rmSync(path.join(ran, 'relay-once'), { force: true });
  const r = tmp('sm-repo-');
  git(r, 'init', '-q'); git(r, 'commit', '-q', '--allow-empty', '-m', 'one');
  fs.writeFileSync(path.join(r, 'spec.json'), JSON.stringify(spec));
  fs.rmSync(path.join(ran, 'runs'), { force: true });
  fs.rmSync(path.join(ran, 'muse-argv'), { force: true });
  fs.rmSync(path.join(home, '.santaclaude', 'pipelines'), { recursive: true, force: true });
  // --foreground: these tests assert the blocking contract (final dashboard + stub side effects), not the launch receipt
  const out = spawnSync(process.execPath, [path.join(DIST, 'index.js'), 'run', 'spec.json', '--foreground', ...flags], {
    cwd: r, encoding: 'utf8', timeout: 60000,
    env: cleanEnv({ HOME: home, SANTACLAUDE_ROOT: root, PATH: `${bin}:${process.env.PATH}`,
           SANTA_STUDIO_HOST: '127.0.0.1', SANTA_WORKER_MEMORY_PORT: '1', SANTA_SKILL_RESOLVER_PORT: '1', ...workerEnv }),
  });
  let lines = [];
  try { lines = fs.readFileSync(path.join(ran, 'runs'), 'utf8').trim().split('\n').filter(Boolean); } catch {}
  const runs = Object.fromEntries(lines.map(l => l.split(' ')));
  // live log per task from the pipeline state file the runner wrote
  const folder = path.join(home, '.santaclaude', 'pipelines');
  const snaps = fs.existsSync(folder) ? fs.readdirSync(folder).filter(f => f.endsWith('.json')).map(f => path.join(folder, f)) : [];
  const logs = snaps.length ? Object.fromEntries(JSON.parse(fs.readFileSync(snaps[0], 'utf8')).tasks.map(t => [t.id, (t.live_log || []).join('\n')])) : {};
  return { out: out.stdout + out.stderr, runs, lines, logs };
};
const task = (id, dependsOn = [], extra = {}) => ({ id, type: 'llm_worker', prompt: 'do it', dependsOn, ...extra });

// ---------------------------------------------------------------- resolvePool: the pure rule

test('resolvePool: pinned is always enabled; fast is used when enabled and remapped to pinned when disabled', () => {
  assert.deepStrictEqual(resolvePool('fast', ['fast', 'pinned']), { pool: 'fast' });
  assert.deepStrictEqual(resolvePool('pinned', ['fast', 'pinned']), { pool: 'pinned' });
  assert.deepStrictEqual(resolvePool('fast', ['pinned']), { pool: 'pinned', remap: 'requested fast, fast disabled' });
  assert.deepStrictEqual(resolvePool('pinned', ['pinned']), { pool: 'pinned' });
  // nothing requested → pinned (highest-priority enabled pool)
  assert.deepStrictEqual(resolvePool(null, ['fast', 'pinned']), { pool: 'pinned' });
  assert.deepStrictEqual(resolvePool(undefined, ['fast', 'pinned']), { pool: 'pinned' });
  assert.deepStrictEqual(resolvePool(null, ['pinned']), { pool: 'pinned' });
  // pinned is always forced on even if omitted from enabled
  assert.deepStrictEqual(resolvePool(null, ['fast']), { pool: 'pinned' });
  assert.deepStrictEqual(resolvePool('pinned', ['fast']), { pool: 'pinned' });
  assert.deepStrictEqual(resolvePool(null, []), { pool: 'pinned' });
  assert.deepStrictEqual(resolvePool('fast', []), { pool: 'fast' });
  assert.deepStrictEqual(poolLabel(resolvePool('fast', ['pinned'])), 'pinned (requested fast, fast disabled)');
  assert.deepStrictEqual(poolLabel(resolvePool('fast', ['fast', 'pinned'])), 'fast');
});

test('resolvePool units: job implies a pinned request; job + mode fast is a launch error', () => {
  const t = { id: 'j', dependsOn: [], job: 'rca' };
  assignModes([t], undefined, ['fast', 'pinned']);
  assert.deepStrictEqual([t.requestedMode, t.mode, t.modeReason], ['pinned', 'pinned', 'task job rca']);
  assert.match(jobModeConflict('j', 'rca', 'fast'), /task j: "job": "rca"/);
  assert.strictEqual(jobModeConflict('j', 'rca', 'pinned'), null);
  assert.strictEqual(jobModeConflict('j', undefined, 'fast'), null);
});

// ---------------------------------------------------------------- the default ticks (fast + pinned)

test('default ticks: unmarked tasks default to pinned even when downstream tasks depend on them', () => {
  writeConfig(['fast', 'pinned']);
  const { out, runs } = run({ name: 'dag', tasks: [task('a'), task('b', ['a']), task('c', ['a', 'b']), task('solo')] });
  assert.match(out, /all tasks passed/);
  assert.deepStrictEqual(runs, { a: ARGON_MED, b: ARGON_MED, c: ARGON_MED, solo: ARGON_MED });
  assert.match(out, /Pool: pinned, job general \(default\)/);
  assert.ok(!/Pool: fast \(blocks/.test(out), 'upstream tasks must not be auto-demoted to fast');
});

test('--mode fast / --mode=pinned apply to every task; a task "mode" still wins', () => {
  writeConfig(['fast', 'pinned']);
  assert.deepStrictEqual(run({ tasks: [task('a'), task('b', ['a'])] }, '--mode', 'fast').runs, { a: FAST_M, b: FAST_M });
  assert.deepStrictEqual(run({ tasks: [task('a'), task('b', ['a'])] }, '--mode=pinned').runs, { a: ARGON_MED, b: ARGON_MED });
  assert.deepStrictEqual(run({ tasks: [task('a', [], { mode: 'fast' }), task('b')] }, '--mode', 'pinned').runs, { a: FAST_M, b: ARGON_MED });
});

test('spec "mode" applies when no --mode is given; --mode overrides it', () => {
  writeConfig(['fast', 'pinned']);
  assert.deepStrictEqual(run({ mode: 'fast', tasks: [task('a')] }).runs, { a: FAST_M });
  assert.deepStrictEqual(run({ mode: 'fast', tasks: [task('a')] }, '--mode', 'pinned').runs, { a: ARGON_MED });
});

// ---------------------------------------------------------------- the ticks

test('ticks: with fast + pinned on, each request lands on its own pool and an unmarked task goes to pinned', () => {
  writeConfig(['fast', 'pinned']);
  const { out, runs } = run({ tasks: [
    task('fastish', [], { mode: 'fast' }),
    task('crit', [], { job: 'rca', effort: 'high' }),
    task('blocker'),
    task('waits', ['blocker']),
  ] });
  assert.match(out, /all tasks passed/);
  assert.ok([OPUS_HIGH, ARGON_HIGH].includes(runs.crit));
  assert.deepStrictEqual(runs, { fastish: FAST_M, crit: runs.crit, blocker: ARGON_MED, waits: ARGON_MED });
  assert.match(out, /Pool: pinned, job general \(default\)/);
  assert.match(out, /Pool: fast \(task mode in spec\)/);
  assert.match(out, /Pool: pinned, job rca \(task job rca\)/);
  assert.ok(!/requested .* disabled/.test(out), 'nothing was remapped');
});

test('ticks: pinned-only (fast off) puts every request in pinned and logs the remap', () => {
  writeConfig(['pinned']);
  const { out, runs, logs } = run({ tasks: [
    task('asked-fast', [], { mode: 'fast' }),
    task('blocker'),
    task('waits', ['blocker']),
  ] }, '--mode', 'fast');
  assert.match(out, /all tasks passed/);
  assert.deepStrictEqual(runs, { 'asked-fast': ARGON_MED, blocker: ARGON_MED, waits: ARGON_MED });
  assert.match(logs['asked-fast'], /pool: pinned \(requested fast, fast disabled\)/);
  assert.match(logs.waits, /pool: pinned \(requested fast, fast disabled\)/);
});

test('ticks read live: fast flipped off mid-task remaps the relay onto pinned, not the running attempt', () => {
  writeConfig(['fast', 'pinned']);
  const ticksOff = JSON.stringify({
    mode_routes: {
      enabled: ['pinned'],
      fast: { rotation: [{ provider: 'agy', model: 'fast-m' }] },
      pinned: { default_job: 'general', cards },
    },
    engine_policy: { step_timeout_seconds: 60 },
  });
  fs.writeFileSync(path.join(bin, 'agy'), `#!/bin/sh
if [ "$1" = "models" ]; then
  printf '%s\\n' fast-m-low claude-opus-5-5-medium gemini-4-argon-medium
  exit 0
fi
echo "$SANTA_TASK_ID $7" >> "${ran}/runs"
if [ "$SANTA_TASK_ID" = "flip" ] && [ "$7" = "fast-m-low" ]; then
  printf '%s' '${ticksOff}' > "${configPath}"
  touch -t 203001010000 "${configPath}"
  exit 1
fi
case "$SANTA_TASK_ID" in
  fail-*) exit 1 ;;
esac
printf '%s\\n' '{"event":"result","result":{"status":"SUCCESS","response":"ok\\n**JOB DONE**"}}'
`, { mode: 0o755 });
  try {
    const { out, lines, logs } = run({ tasks: [task('flip', [], { mode: 'fast' })] });
    assert.match(out, /all tasks passed/);
    assert.deepStrictEqual(lines, [`flip ${FAST_M}`, `flip ${ARGON_MED}`]);
    assert.match(logs.flip, /pool: fast → pinned \(requested fast, fast disabled\) for the relay \(ticks changed\)/);
  } finally {
    writeConfig(['fast', 'pinned']);
    fs.writeFileSync(path.join(bin, 'agy'), agyStub, { mode: 0o755 });
  }
});

// ---------------------------------------------------------------- pinned job cards

test('pinned: task job beats spec job, spec job beats default_job, two names in one card share the list, and relays stay in the card', () => {
  writeConfig(['fast', 'normal', 'pinned']);
  const picked = run({ job: 'general', effort: 'high', tasks: [task('a', [], { job: 'rca' }), task('b')] }).runs;
  assert.ok([OPUS_HIGH, ARGON_HIGH].includes(picked.a));
  assert.deepStrictEqual(picked, { a: picked.a, b: ARGON_HIGH });
  // alias name 'bisect' resolves to the same Root Cause card as 'rca'
  assert.ok([OPUS_HIGH, ARGON_HIGH].includes(run({ job: 'bisect', effort: 'high', tasks: [task('a')] }).runs.a));
  assert.deepStrictEqual(run({ effort: 'high', tasks: [task('a')] }).runs, { a: ARGON_HIGH });   // default_job = general
  // A relay on alias 'bisect' stays on Root Cause's card and never repeats the first draw.
  const { out, lines, logs } = run({ effort: 'high', tasks: [task('relay-me', [], { job: 'bisect' })] });
  assert.match(out, /all tasks passed/);
  assert.deepStrictEqual([...lines].sort(), [`relay-me ${OPUS_HIGH}`, `relay-me ${ARGON_HIGH}`]);
  assert.ok(logs['relay-me'].includes(`handing off to ${lines[1].split(' ')[1].replace(/-high$/, '')}`));
  assert.match(logs['relay-me'], /pool: pinned, job bisect \(card Root Cause\)/);
});

test('pinned: a non-benched failure is avoided in the next independent pipeline', () => {
  writeConfig(['pinned']);
  const cooldownFile = path.join(home, '.santaclaude', 'model-cooldowns.json');
  fs.rmSync(cooldownFile, { force: true });
  const first = run({ effort: 'high', tasks: [task('relay-first', [], { job: 'rca' })] });
  assert.match(first.out, /all tasks passed/);
  assert.deepStrictEqual([...first.lines].sort(), [`relay-first ${OPUS_HIGH}`, `relay-first ${ARGON_HIGH}`]);
  const failed = first.lines[0].split(' ')[1].replace(/-high$/, '');
  const succeeded = first.lines[1].split(' ')[1];
  assert.deepStrictEqual(Object.keys(JSON.parse(fs.readFileSync(recentFile, 'utf8')).models), [`agy/${failed}`]);
  assert.ok(!fs.existsSync(cooldownFile), 'exit 1 must not bench the model');
  const second = run({ effort: 'high', tasks: [task('next-pipeline', [], { job: 'rca' })] }, { preserveRecentFailures: true });
  assert.match(second.out, /all tasks passed/);
  assert.deepStrictEqual(second.lines, [`next-pipeline ${succeeded}`]);
  assert.ok(!fs.existsSync(cooldownFile), 'soft avoidance must not write cooldowns');
});

test('pinned: an exhausted card fails the task and never borrows another pool or card', () => {
  writeConfig(['pinned']);
  const { out, lines } = run({ effort: 'high', tasks: [task('fail-both', [], { job: 'rca' })] });
  assert.match(out, /some tasks failed/);
  assert.deepStrictEqual([...lines].sort(), [`fail-both ${OPUS_HIGH}`, `fail-both ${ARGON_HIGH}`]);   // both entries ran, then it gave up
  assert.match(out, /no untried model left in pinned job rca \(card Root Cause\)/);
  assert.ok(!/normal-m|fast-m/.test(lines.join('\n')));
});

test('pinned: a card with zero models fails fast with job and card title', () => {
  writeConfig(['pinned'], {
    cards: [
      { title: 'Empty Card', names: [{ name: 'empty-job' }], models: [] },
      ...cards,
    ],
  });
  const { out, runs } = run({ tasks: [task('a', [], { job: 'empty-job' })] });
  assert.match(out, /No eligible model in pinned pool \(job empty-job, card Empty Card\)/);
  assert.deepStrictEqual(runs, {});
});

test('pinned: an unknown job fails at launch and lists names grouped by card', () => {
  writeConfig(['fast', 'normal', 'pinned']);
  const bad = run({ tasks: [task('a', [], { job: 'nope' })] });
  assert.match(bad.out, /task a: unknown job "nope" — categories: Root Cause: rca, bisect; General: general/);
  assert.deepStrictEqual(bad.runs, {});
  const badSpec = run({ job: 'nope', tasks: [task('a')] });
  assert.match(badSpec.out, /spec: unknown job "nope" — categories: Root Cause: rca, bisect; General: general/);
  assert.deepStrictEqual(badSpec.runs, {});
});

test('pinned: duplicate job name across cards keeps first card for non-dup tasks, but a spec naming the duplicate fails at launch', () => {
  writeConfig(['fast', 'normal', 'pinned'], {
    cards: [
      { title: 'First Card', names: [{ name: 'dup' }, { name: 'safe' }], models: [{ provider: 'agy', model: 'claude-opus-5-5' }] },
      { title: 'Second Card', names: [{ name: 'dup' }], models: [{ provider: 'agy', model: 'gemini-4-argon' }] },
    ],
    pinnedExtra: { default_job: 'safe' },
  });
  // Naming the duplicate in task or spec fails at launch
  const badTask = run({ tasks: [task('a', [], { job: 'dup' })] });
  assert.match(badTask.out, /task a: job "dup" is duplicated across multiple pinned cards/);
  assert.deepStrictEqual(badTask.runs, {});
  const badSpec = run({ job: 'dup', tasks: [task('a')] });
  assert.match(badSpec.out, /spec: job "dup" is duplicated across multiple pinned cards/);
  assert.deepStrictEqual(badSpec.runs, {});
  // A task not naming the duplicate still runs without crashing the swarm
  const ok = run({ effort: 'high', tasks: [task('a', [], { job: 'safe' })] });
  assert.match(ok.out, /all tasks passed/);
  assert.deepStrictEqual(ok.runs, { a: OPUS_HIGH });
});

test('pinned: a task with no job and no default_job fails fast at launch (and legacy jobs map still loads)', () => {
  fs.writeFileSync(configPath, JSON.stringify({
    mode_routes: { enabled: ['pinned'], pinned: { jobs: { rca: [{ provider: 'agy', model: 'claude-opus-5-5-high', effort: 'high' }] } } },
    shared_pool: { rotation: [{ provider: 'muse', model: 'normal-m', weight: 1 }] },
    engine_policy: { step_timeout_seconds: 60 },
  }));
  const { out, runs } = run({ tasks: [task('a')] });
  assert.match(out, /task a runs in the pinned pool but has no job/);
  assert.match(out, /rca: rca/);
  assert.deepStrictEqual(runs, {});
});

test('a task "job" with mode fast is a launch error, not a silent pinned', () => {
  writeConfig(['fast', 'pinned']);
  const { out, runs } = run({ tasks: [task('a', [], { job: 'rca', mode: 'fast' })] });
  assert.match(out, /task a: "job": "rca" picks a pinned job category, but the task's mode is fast/);
  assert.deepStrictEqual(runs, {});
});

test('a bad mode (including removed normal) is an error and nothing runs', () => {
  writeConfig(['fast', 'pinned']);
  for (const [spec, flags, msg] of [[{ tasks: [task('a')] }, ['--mode', 'normal'], /--mode: mode must be fast or pinned, got "normal"/],
                                    [{ tasks: [task('a')] }, ['--mode', 'turbo'], /--mode: mode must be fast or pinned, got "turbo"/],
                                    [{ tasks: [task('a')] }, ['--mode=turbo'], /--mode: mode must be fast or pinned, got "turbo"/],
                                    [{ mode: 'quick', tasks: [task('a')] }, [], /spec: mode must be fast or pinned/],
                                    [{ tasks: [task('a', [], { mode: 'normal' })] }, [], /task a: mode must be fast or pinned/],
                                    [{ tasks: [task('a', [], { mode: 'turbo' })] }, [], /task a: mode must be fast or pinned, got "turbo"/],
                                    [{ tasks: [task('a')] }, ['--mode'], /--mode needs fast or pinned/]]) {
    const { out, runs } = run(spec, ...flags);
    assert.match(out, msg);
    assert.deepStrictEqual(runs, {});
  }
});

// ---------------------------------------------------------------- launch effort & agy variant check

test('effort rules: fast uses mode_routes.fast.effort (default low, ignoring spec effort with warning), pinned uses spec effort or defaults to medium with log', () => {
  writeConfig(['fast', 'pinned'], {
    fastEffort: 'medium',
  });
  const { out, runs, logs } = run({
    tasks: [
      task('t-fast', [], { mode: 'fast', effort: 'high' }),
      task('t-pin-explicit', [], { job: 'rca', effort: 'high' }),
      task('t-pin-default', [], { job: 'general' }),
    ],
  });
  assert.match(out, /all tasks passed/);
  assert.ok([OPUS_HIGH, ARGON_HIGH].includes(runs['t-pin-explicit']));
  assert.deepStrictEqual(runs, {
    't-fast': 'fast-m-medium',
    't-pin-explicit': runs['t-pin-explicit'],
    't-pin-default': ARGON_MED,
  });
  // fast ignores spec effort and uses mode_routes.fast.effort (medium)
  assert.match(logs['t-fast'], /spec effort high ignored: fast pool effort is medium \(set in dashboard\)/);
  assert.match(logs['t-fast'], /→ agy\/fast-m \(effort: medium \(fast pool\), pool: fast/);
  // pinned uses spec effort when given, or defaults to medium with a log line
  assert.match(logs['t-pin-explicit'], /→ agy\/(claude-opus-5-5|gemini-4-argon) \(effort: high \(spec\), pool: pinned, job rca \(card Root Cause\)/);
  assert.match(logs['t-pin-default'], /pinned task without effort -> medium/);
  assert.match(logs['t-pin-default'], /→ agy\/gemini-4-argon \(effort: medium \(pinned default\), pool: pinned, job general \(card General\)/);

  // Check attempt ledger records effort + effort_source
  const ledger = fs.readFileSync(path.join(home, '.santaclaude', 'model-attempts.jsonl'), 'utf8').trim().split('\n').map(JSON.parse);
  const byTask = Object.fromEntries(ledger.map(e => [e.task_id, e]));
  assert.strictEqual(byTask['t-fast'].effort, 'medium');
  assert.strictEqual(byTask['t-fast'].effort_source, 'fast pool');
  assert.strictEqual(byTask['t-pin-explicit'].effort, 'high');
  assert.strictEqual(byTask['t-pin-explicit'].effort_source, 'spec');
  assert.strictEqual(byTask['t-pin-default'].effort, 'medium');
  assert.strictEqual(byTask['t-pin-default'].effort_source, 'pinned default');

  // Verify muse in fast pool receives --reasoning-effort <mode_routes.fast.effort>
  writeConfig(['fast', 'pinned'], {
    fastEffort: 'high',
    fastRotation: [{ provider: 'muse', model: 'fast-muse' }],
  });
  const museRun = run({ tasks: [task('t-muse', [], { mode: 'fast' })] });
  assert.match(museRun.out, /all tasks passed/);
  assert.match(fs.readFileSync(path.join(ran, 'muse-argv'), 'utf8'), /--model fast-muse --reasoning-effort high/);
});

test('effort rules: invalid pinned effort fails at launch', () => {
  writeConfig(['fast', 'normal', 'pinned']);
  const badTask = run({ tasks: [task('a', [], { job: 'rca', effort: 'max' })] });
  assert.match(badTask.out, /task a: invalid pinned effort "max" — expected low, medium or high/);
  assert.deepStrictEqual(badTask.runs, {});
  const badSpec = run({ mode: 'pinned', job: 'rca', effort: 'xhigh', tasks: [task('a')] });
  assert.match(badSpec.out, /task a: invalid pinned effort "xhigh" — expected low, medium or high/);
  assert.deepStrictEqual(badSpec.runs, {});
});

test('missing agy variant: when agy models lacks <base>-<e>, that entry fails and relays within the card', () => {
  writeConfig(['fast', 'normal', 'pinned']);
  // Listing lacks claude-opus-5-5-high (only has medium) and has gemini-4-argon-high:
  // Runner must NOT run claude-opus-5-5-medium; it must fail claude-opus-5-5 and relay to gemini-4-argon-high.
  fs.mkdirSync(path.dirname(recentFile), { recursive: true });
  fs.writeFileSync(recentFile, JSON.stringify({ v: 1, models: { 'agy/gemini-4-argon': Date.now() } }));
  const { out, lines, logs } = run(
    { tasks: [task('crit', [], { job: 'rca', effort: 'high' })] },
    { SANTA_AGY_MODELS: 'claude-opus-5-5-medium,gemini-4-argon-high', preserveRecentFailures: true }
  );
  assert.match(out, /all tasks passed/);
  assert.deepStrictEqual(lines, [`crit ${ARGON_HIGH}`]);
  assert.match(logs.crit, /agy has no claude-opus-5-5-high; skipping to the next model/);
  assert.match(logs.crit, /handing off to gemini-4-argon/);
  assert.match(logs.crit, /attempt 2\/2 → agy\/gemini-4-argon \(effort: high \(spec\), pool: pinned, job rca \(card Root Cause\)/);
});

test('santa pool CLI output: shows fast/pinned effort headers, default boss, base entries, card blocks, and warnings', () => {
  writeConfig(['fast', 'pinned'], {
    fastEffort: 'high',
    fastRotation: [{ provider: 'agy', model: 'gemini-4-argon' }],
    cards: [
      { title: 'Root Cause', names: [{ name: 'rca' }, { name: 'bisect' }], models: [{ provider: 'agy', model: 'claude-opus-5-5' }] },
      { title: 'No Names Card', names: [], models: [{ provider: 'agy', model: 'gemini-4-argon' }] },
      { title: 'No Models Card', names: [{ name: 'empty' }], models: [] },
    ],
    pinnedExtra: { default_job: 'rca', default_boss: 'Root Cause' },
  });
  fs.writeFileSync(recentFile, JSON.stringify({ v: 1, models: { 'agy/claude-opus-5-5': Date.now() } }));
  const poolOut = spawnSync(process.execPath, [path.join(DIST, 'index.js'), 'pool'], {
    encoding: 'utf8',
    env: cleanEnv({
      HOME: home,
      SANTACLAUDE_ROOT: root,
      PATH: `${bin}:${process.env.PATH}`,
      SANTA_AGY_MODELS: 'claude-opus-5-5-high,gemini-4-argon-medium', // lacks gemini-4-argon-high!
    }),
  });
  const txt = poolOut.stdout + poolOut.stderr;
  assert.match(txt, /fast  \(round-robin, effort high \(set in dashboard\)\):/);
  assert.match(txt, /1\. \[agy\/gemini-4-argon\] effort=high/);
  assert.doesNotMatch(txt, /^normal \(/m);
  assert.match(txt, /pinned \(random per card, skips recently failed\):/);
  assert.match(txt, /effort: per task \(spec\), default medium/);
  assert.match(txt, /jev: off/);
  assert.match(txt, /default job: rca/);
  assert.match(txt, /default boss: Root Cause/);
  assert.match(txt, /▸ Root Cause \[default boss\]/);
  assert.match(txt, /names: rca \(default\), bisect/);
  assert.match(txt, /1\. \[agy\/claude-opus-5-5\]  ⏳ recent-fail/);
  assert.doesNotMatch(txt, /\[agy\/gemini-4-argon\].*recent-fail/);
  const rotate = spawnSync(process.execPath, [path.join(DIST, 'index.js'), 'rotate', 'pinned'], {
    encoding: 'utf8', env: cleanEnv({ HOME: home, SANTACLAUDE_ROOT: root, PATH: `${bin}:${process.env.PATH}` }),
  });
  assert.ok(rotate.stdout.includes('🔄 pinned pool: nothing to rotate — each card draws randomly (skipping recently failed models)'));
  assert.match(txt, /pinned card "No Names Card" has no job names \(unreachable\)/);
  assert.match(txt, /pinned card "No Models Card" has no models/);
  assert.match(txt, /fast pool entry agy\/gemini-4-argon: agy has no gemini-4-argon-high/);
});

// ---------------------------------------------------------------- swarmMode units

test('swarmMode units', () => {
  assert.deepStrictEqual(modeFromArgs(['spec.json', '--parallel', '2']), {});
  assert.deepStrictEqual(modeFromArgs(['--mode=FAST']), { mode: 'fast' });
  assert.deepStrictEqual(modeFromArgs(['--mode', 'Pinned']), { mode: 'pinned' });
  assert.deepStrictEqual(parseMode('pinned', 'x'), { mode: 'pinned' });
  assert.deepStrictEqual(parseMode(undefined, 'x'), {});
  const ts = [{ id: 'x', dependsOn: [] }, { id: 'y', dependsOn: ['x'] }];
  assignModes(ts, { mode: 'pinned', source: '--mode' }, ['fast', 'pinned']);
  assert.deepStrictEqual(ts.map(t => [t.mode, t.modeReason]), [['pinned', '--mode'], ['pinned', '--mode']]);
  const dag = [{ id: 'x', dependsOn: [] }, { id: 'y', dependsOn: ['x'] }, { id: 'z', dependsOn: ['x', 'y'] }, { id: 'w', dependsOn: [] }];
  assignModes(dag, undefined, ['fast', 'pinned']);
  assert.deepStrictEqual(dag.map(t => [t.requestedMode, t.mode, t.modeReason]),
                         [[null, 'pinned', 'default'], [null, 'pinned', 'default'], [null, 'pinned', 'default'], [null, 'pinned', 'default']]);
  const dag2 = [{ id: 'x', dependsOn: [] }, { id: 'y', dependsOn: ['x'] }, { id: 'z', dependsOn: ['x', 'y'] }, { id: 'w', dependsOn: [] }];
  assignModes(dag2, undefined, ['pinned']);
  assert.deepStrictEqual(dag2.map(t => [t.requestedMode, t.mode]), [[null, 'pinned'], [null, 'pinned'], [null, 'pinned'], [null, 'pinned']]);
});


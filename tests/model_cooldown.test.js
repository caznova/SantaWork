// Provider usage/quota limit cooldowns (~/.santawork/model-cooldowns.json, real code via mods/claude-mod/dist,
// `claude` is a stub on PATH). When a worker hits a multi-hour provider quota/usage limit, bench that model
// from every pool across all runner processes until its reset time (+60s grace) or default cooldown.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { execFileSync } = require('child_process');
const { stripInheritedEnv } = require('./helpers/env');

const tmp = p => fs.mkdtempSync(path.join(os.tmpdir(), p));
const home = tmp('cd-home-');
const root = tmp('cd-root-');
const bin = tmp('cd-bin-');
const argsLog = path.join(tmp('cd-args-'), 'invocations.jsonl');
fs.mkdirSync(path.join(root, 'config'));
const rot = [
  { provider: 'a', model: 'limited', weight: 90 },
  { provider: 'a', model: 'good', weight: 10 },
];
fs.writeFileSync(path.join(root, 'config', 'santawork.json'), JSON.stringify({
  mode_routes: { fast: { rotation: rot } },
  shared_pool: { rotation: rot },
  engine_policy: { step_timeout_seconds: 60 },
}));

const REAL_API_ERROR_TEXT = 'API Error: 503 [glm/glm-5.3-flash] [429]: {"type":"error","error":{"type":"rate_limit_error","code":"1308","message":"[1308][Usage limit reached for 5 hour. Your limit will reset at 2026-10-17 17:39:28][2026101717234354697c7080d744d8]"},"request_id":"…"} (reset after 2m 8s). This is a server-side issue, usually temporary — try again in a moment. If it persists, check your inference gateway (127.0.0.1:20128).';

// For test (c), build a reset timestamp 2 hours in the future from wall-clock now so `until` always uses the parsed local reset timestamp + 60s.
const pad2 = n => String(n).padStart(2, '0');
const futureResetDate = new Date(Date.now() + 2 * 3600_000);
futureResetDate.setMilliseconds(0);
const futureResetStr = `${futureResetDate.getFullYear()}-${pad2(futureResetDate.getMonth() + 1)}-${pad2(futureResetDate.getDate())} ${pad2(futureResetDate.getHours())}:${pad2(futureResetDate.getMinutes())}:${pad2(futureResetDate.getSeconds())}`;
const E2E_API_ERROR_TEXT = REAL_API_ERROR_TEXT.replace('2026-10-17 17:39:28', futureResetStr);

// Stub CLI: records every invocation's task ($SANTA_TASK_ID) and first 3 argv tokens ($1 $2 $3);
// `limited` prints the real API Error as an assistant stream-json text block and exits 1; `good` succeeds with JOB DONE.
const assistantLimitLine = JSON.stringify({
  type: 'assistant',
  message: { content: [{ type: 'text', text: E2E_API_ERROR_TEXT }] },
});
fs.writeFileSync(path.join(bin, 'maki'), `#!/bin/sh
m=""; prev=""; for a in "$@"; do [ "$prev" = "--model" ] && m="\${a#9router/}"; m="\${m#a/}"; prev="$a"; done
printf '{"task":"%s","flag1":"%s","flag2":"%s","model":"%s"}\\n' "$SANTA_TASK_ID" "$1" "$2" "$m" >> "${argsLog}"
case "$m" in
  limited)
    cat << 'EOF'
${assistantLimitLine}
EOF
    exit 1 ;;
  *)
    echo '{"type":"assistant","message":{"content":[{"type":"text","text":"done by '"$m"'"}]}}'
    echo '{"type":"result","subtype":"success","is_error":false,"result":"done\\\\n**JOB DONE**"}'
    exit 0 ;;
esac
`, { mode: 0o755 });

stripInheritedEnv();
process.env.HOME = home;
process.env.SANTACLAUDE_ROOT = root;
process.env.PATH = `${bin}:${process.env.PATH}`;

const DIST = path.join(__dirname, '..', 'mods/claude-mod', 'dist', 'supervisor');
const { detectUsageLimit, ModelCooldowns } = require(path.join(DIST, 'modelCooldown.js'));
const { ModelRouter } = require(path.join(DIST, 'modelRouter.js'));
const { SupervisorBridge } = require(path.join(DIST, 'supervisorBridge.js'));
const { DAGPipelineRunner } = require(path.join(DIST, 'dagRunner.js'));

const COOLDOWNS_FILE = path.join(home, '.santawork', 'model-cooldowns.json');
const LEDGER_FILE = path.join(home, '.santawork', 'model-attempts.jsonl');

test('(a) detectUsageLimit parses real 1308 usage limit reset in local time + 60s grace and ignores transient 429', () => {
  // Fixed now: 2026-10-17 16:22:00 local time (roughly 1h17m before 17:39:28 local)
  const fixedNow = new Date(2026, 9, 17, 16, 22, 0).getTime();
  const expectedUntil = new Date(2026, 9, 17, 17, 39, 28).getTime() + 60_000;

  const hit = detectUsageLimit(['some preamble line', REAL_API_ERROR_TEXT], fixedNow);
  assert.ok(hit, 'expected detectUsageLimit to match the real API error line');
  assert.strictEqual(hit.until, expectedUntil, 'until should be local 2026-10-17 17:39:28 + 60s');
  assert.ok(hit.reason.includes('Usage limit reached'), `reason should contain Usage limit reached: ${hit.reason}`);
  assert.ok(hit.reason.length <= 200, `reason must be <= 200 chars, got ${hit.reason.length}`);

  // Bare 429 / overloaded / transient rate limit retry notice -> null
  assert.strictEqual(detectUsageLimit([
    'API Error: 529 {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}',
    'HTTP 429 Too Many Requests: rate limit exceeded, retrying in 2s (reset after 2m 8s)',
    '[429] transient rate_limit_error without 1308 or quota message',
  ], fixedNow), null);

  // 'reset at' in the past -> now + 30 min default
  const pastNow = new Date(2026, 9, 17, 18, 0, 0).getTime();
  const pastHit = detectUsageLimit([REAL_API_ERROR_TEXT], pastNow);
  assert.ok(pastHit);
  assert.strictEqual(pastHit.until, pastNow + 30 * 60_000, 'past reset timestamp falls back to now + 30 min');

  // 'reset at' 9h ahead -> now + 30 min default (> 6h ahead cap)
  const farEarlyNow = new Date(2026, 9, 17, 8, 0, 0).getTime(); // 17:39:28 is 9h39m ahead
  const farHit = detectUsageLimit([REAL_API_ERROR_TEXT], farEarlyNow);
  assert.ok(farHit);
  assert.strictEqual(farHit.until, farEarlyNow + 30 * 60_000, '> 6h ahead reset timestamp falls back to now + 30 min');

  // Quota / credit balance variants without timestamp -> now + 30 min default
  const quotaHit = detectUsageLimit(['Error: You exceeded your current quota, please check your plan and billing details.'], fixedNow);
  assert.ok(quotaHit);
  assert.strictEqual(quotaHit.until, fixedNow + 30 * 60_000);
  const creditHit = detectUsageLimit(['Your credit balance is too low to access the API.'], fixedNow);
  assert.ok(creditHit);
  assert.strictEqual(creditHit.until, fixedNow + 30 * 60_000);
});

test('(b) ModelRouter with X,Y,Z: benching X excludes it from both pools, next() & failover(), expires after until, falls back when all benched, tolerates corrupt file', () => {
  const dir = tmp('cd-router-');
  const cfgPath = path.join(dir, 'santawork.json');
  const poolCfg = [
    { provider: 'a', model: 'X', weight: 80 },
    { provider: 'a', model: 'Y', weight: 10 },
    { provider: 'a', model: 'Z', weight: 10 },
  ];
  fs.writeFileSync(cfgPath, JSON.stringify({
    mode_routes: {
      fast: { rotation: poolCfg },
      pinned: { default_job: 'general', cards: [{ title: 'general', names: [{ name: 'general' }], models: poolCfg }] },
    },
  }));

  const r = new ModelRouter(cfgPath, dir);
  const badgeX = { provider: 'a', model: 'X', effort: 'low', backend: '9router' };
  const badgeY = { provider: 'a', model: 'Y', effort: 'low', backend: '9router' };
  const badgeZ = { provider: 'a', model: 'Z', effort: 'low', backend: '9router' };

  const now = Date.now();
  r.cooldowns.bench(badgeX, now + 600_000, 'Usage limit reached for 5 hour', { pipelineId: 'pipe_1', taskId: 't1' });

  // Both fast and pinned pools exclude X. fast is plain round-robin and ignores any weight key.
  assert.deepStrictEqual(r.pool('fast').map(m => m.model), ['Y', 'Z']);
  assert.deepStrictEqual(r.pool('pinned', 'general').map(m => m.model), ['Y', 'Z']);
  assert.deepStrictEqual(r.weights('fast'), [1, 1, 1]);

  // next() never returns X over 20 turns
  for (let i = 0; i < 20; i++) {
    const pick = r.next('fast', 's1');
    assert.ok(pick && pick.model !== 'X', `turn ${i} picked ${pick?.model}`);
    assert.strictEqual(r.lastPickUsedBenched, false);
  }

  // failover from Z skips X and lands on Y
  const fo = r.failover('fast', badgeZ, new Set(['Z']));
  assert.ok(fo);
  assert.strictEqual(fo.model, 'Y');

  // After `until` passes (write until in the past or pass future now to active/isBenched), X is back
  const cdFile = path.join(dir, 'model-cooldowns.json');
  const raw = JSON.parse(fs.readFileSync(cdFile, 'utf8'));
  assert.strictEqual(raw.v, 1);
  assert.ok(raw.models['a/X']);
  raw.models['a/X'].until = (now - 10_000) / 1000;
  fs.writeFileSync(cdFile, JSON.stringify(raw));
  const futureTime = new Date(Date.now() + 5000);
  fs.utimesSync(cdFile, futureTime, futureTime);

  assert.deepStrictEqual(r.pool('fast').map(m => m.model), ['X', 'Y', 'Z']);

  // Bench every model -> next() still returns something and fallback flag is set
  r.cooldowns.bench(badgeX, now + 600_000, 'limit X');
  r.cooldowns.bench(badgeY, now + 600_000, 'limit Y');
  r.cooldowns.bench(badgeZ, now + 600_000, 'limit Z');
  const fallbackPick = r.next('fast', 's2');
  assert.ok(fallbackPick, 'next() must return a model even when every model is benched');
  assert.strictEqual(r.lastPickUsedBenched, true, 'lastPickUsedBenched must be true when falling back to benched pool');
  assert.strictEqual(r.pool('fast').length, 3, 'pool(mode) falls back to full list when all are benched');

  // Corrupt cooldown file = no cooldowns (never throw)
  fs.writeFileSync(cdFile, '{not valid json');
  const futureTime2 = new Date(Date.now() + 10_000);
  fs.utimesSync(cdFile, futureTime2, futureTime2);
  assert.deepStrictEqual(r.cooldowns.active(), {});
  assert.deepStrictEqual(r.pool('fast').map(m => m.model), ['X', 'Y', 'Z']);
  const cleanPick = r.next('fast', 's3');
  assert.ok(cleanPick);
  assert.strictEqual(r.lastPickUsedBenched, false);
});

test('(c) end-to-end DAGPipelineRunner: task 1 hits usage limit on `limited`, benches it, relays to `good`, and task 2 starts directly on `good`', async () => {
  const git = (cwd, ...a) => execFileSync('git', ['-c', 'user.email=t@t', '-c', 'user.name=t', ...a], { cwd, encoding: 'utf8' }).trim();
  const repoDir = fs.realpathSync(tmp('cd-repo-'));
  git(repoDir, 'init', '-q');
  git(repoDir, 'commit', '-q', '--allow-empty', '-m', 'init');

  const skills = { resolveSkills: async () => ({ shortlist: [] }), exportSkill: async () => null, proposeTaskSkill: async () => null };
  const b = new SupervisorBridge();
  b.sendMacNotification = () => {};
  const r = new DAGPipelineRunner(b, 1, { mintRunToken: async () => null }, undefined, skills);

  const llm = id => ({ id, title: id, type: 'llm_worker', prompt: `work on ${id}`, scope: [], dependsOn: [], status: 'pending', liveLog: [] });
  const p = {
    pipelineId: `pipe_cd_${Math.random().toString(36).slice(2, 10)}`,
    name: 'cooldown-e2e',
    status: 'idle',
    mode: 'fast',
    activeModelPool: [],
    roundRobinIndex: 0,
    tasks: [llm('task1'), llm('task2')],
  };

  assert.strictEqual(await r.executePipeline(p, repoDir), true);
  assert.strictEqual(p.tasks[0].status, 'completed');
  assert.strictEqual(p.tasks[1].status, 'completed');

  // Verify ~/.santawork/model-cooldowns.json contract
  assert.ok(fs.existsSync(COOLDOWNS_FILE), 'model-cooldowns.json must exist');
  const cdRaw = fs.readFileSync(COOLDOWNS_FILE, 'utf8');
  const cdData = JSON.parse(cdRaw);
  assert.strictEqual(cdData.v, 1);
  const entry = cdData.models['a/limited'];
  assert.ok(entry, 'a/limited must be benched in model-cooldowns.json');
  const expectedUntilSec = (futureResetDate.getTime() + 60_000) / 1000;
  assert.ok(Math.abs(entry.until - expectedUntilSec) < 2, `until (${entry.until}) should match parsed reset + 60s (${expectedUntilSec})`);
  assert.strictEqual(entry.pipeline_id, p.pipelineId);
  assert.strictEqual(entry.task_id, 'task1');
  assert.ok(entry.reason.length <= 200 && entry.reason.includes('Usage limit reached'));

  // Verify `santa pool` output from this temp HOME with one benched model
  const { SantaClaudeMod } = require(path.join(__dirname, '..', 'mods/claude-mod', 'dist', 'index.js'));
  const poolOut = await new SantaClaudeMod().handleSlashCommand('santa', ['pool']);
  assert.match(poolOut, /\[a\/good\] effort=low\s+◀ next/);
  assert.match(poolOut, /\[a\/limited\] effort=low\s+⏸ cooldown until \d{2}:\d{2} \(/);
  if (process.env.PRINT_COOLDOWN_REPORT === '1') {
    console.log('COOLDOWN_JSON=' + cdRaw);
    console.log('POOL_OUT=\n' + poolOut);
  }

  // Verify task 1 liveLog has the ⏸ [Usage Limit] line
  const t1Log = p.tasks[0].liveLog.join('\n');
  assert.match(t1Log, /⏸ \[Usage Limit\] a\/limited benched from all pools until \d{4}-\d{2}-\d{2}T/);

  // Verify stub invocations & attempt ledger: task 1 tried limited then good; task 2's FIRST attempt was good (NOT limited)
  const calls = fs.readFileSync(argsLog, 'utf8').trim().split('\n').map(l => JSON.parse(l));
  const t1Calls = calls.filter(c => c.task === 'task1');
  const t2Calls = calls.filter(c => c.task === 'task2');
  assert.deepStrictEqual(t1Calls.map(c => c.model), ['limited', 'good']);
  assert.deepStrictEqual(t2Calls.map(c => c.model), ['good'], 'task 2 first attempt must skip benched `limited` and run `good`');

  const ledger = fs.readFileSync(LEDGER_FILE, 'utf8').trim().split('\n').map(l => JSON.parse(l))
    .filter(l => l.pipeline_id === p.pipelineId);
  const t2Ledger = ledger.filter(l => l.task_id === 'task2');
  assert.strictEqual(t2Ledger.length, 1);
  assert.strictEqual(t2Ledger[0].attempt, 1);
  assert.strictEqual(t2Ledger[0].model, 'good');
  assert.strictEqual(t2Ledger[0].outcome, 'ok');
});

test('(d) detectUsageLimit parses agy relative quota resets and ignores transient RESOURCE_EXHAUSTED', () => {
  const now = 1_797_000_000_000;
  const resetMs = (4 * 3600 + 27 * 60 + 18) * 1000;
  const quota = '[ERR] error: Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 4h27m18s. (response may be truncated)';
  const structured = '[ERR] AGY_ERROR: {"short_error":"RESOURCE_EXHAUSTED (code 429): Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 4h27m18s.","status":"RESOURCE_EXHAUSTED","error_code":429,"code_kind":"http","retryable":true,"error_id":"4b37b356-210d-431b-9c22-36824f50de1b-191"}';
  for (const line of [quota, structured]) {
    const hit = detectUsageLimit([line], now);
    assert.ok(hit, `expected quota line to match: ${line}`);
    assert.strictEqual(hit.until, now + resetMs + 60_000);
    assert.ok(!hit.reason.startsWith('[ERR]'));
  }
  assert.strictEqual(detectUsageLimit([
    'RESOURCE_EXHAUSTED (code 429): Resource has been exhausted (e.g. check quota).',
  ], now), null);
  const tooFar = detectUsageLimit([
    '[ERR] error: Individual quota reached. Resets in 7h0m0s.',
  ], now);
  assert.ok(tooFar);
  assert.strictEqual(tooFar.until, now + 30 * 60_000);
  for (const [duration, milliseconds] of [['45m', 45 * 60_000], ['12s', 12_000]]) {
    const hit = detectUsageLimit([`Individual quota reached. Resets in ${duration}.`], now);
    assert.ok(hit);
    assert.strictEqual(hit.until, now + milliseconds + 60_000);
  }
});

test('(e) agy cooldown benches base and every effort sibling; other providers remain exact-key', () => {
  const dir = tmp('cd-agy-state-');
  const cooldowns = new ModelCooldowns(dir);
  const now = Date.now();
  cooldowns.bench({ provider: 'agy', model: 'claude-opus-5-5-high' }, now + 600_000, 'quota', { now });
  for (const model of ['claude-opus-5-5-high', 'claude-opus-5-5-medium', 'claude-opus-5-5-low', 'claude-opus-5-5']) {
    assert.strictEqual(cooldowns.isBenched({ provider: 'agy', model }, now), true, `${model} should be benched`);
  }
  assert.strictEqual(cooldowns.isBenched({ provider: 'agy', model: 'gemini-4-argon-low' }, now), false);
  assert.strictEqual(cooldowns.isBenched({ provider: 'a', model: 'claude-opus-5-5-medium' }, now), false);
  const raw = JSON.parse(fs.readFileSync(path.join(dir, 'model-cooldowns.json'), 'utf8'));
  for (const model of ['claude-opus-5-5-high', 'claude-opus-5-5-medium', 'claude-opus-5-5-low', 'claude-opus-5-5-xhigh', 'claude-opus-5-5-max', 'claude-opus-5-5-minimal', 'claude-opus-5-5']) {
    assert.deepStrictEqual(raw.models[`agy/${model}`], raw.models['agy/claude-opus-5-5-high']);
  }

  cooldowns.bench({ provider: 'agy', model: 'claude-opus-5-5-low' }, now + 300_000, 'second quota', { now: now + 1_000 });
  const merged = JSON.parse(fs.readFileSync(path.join(dir, 'model-cooldowns.json'), 'utf8'));
  const mergedEntry = merged.models['agy/claude-opus-5-5'];
  assert.strictEqual(mergedEntry.until, (now + 600_000) / 1000);
  assert.strictEqual(mergedEntry.since, now / 1000);
  for (const model of ['claude-opus-5-5-high', 'claude-opus-5-5-medium', 'claude-opus-5-5-low']) {
    assert.deepStrictEqual(merged.models[`agy/${model}`], mergedEntry);
  }

  const other = new ModelCooldowns(tmp('cd-other-state-'));
  other.bench({ provider: 'a', model: 'claude-opus-5-5-high' }, now + 600_000, 'quota', { now });
  const otherFile = path.join(other['stateDir'], 'model-cooldowns.json');
  const otherRaw = JSON.parse(fs.readFileSync(otherFile, 'utf8'));
  assert.deepStrictEqual(Object.keys(otherRaw.models), ['a/claude-opus-5-5-high']);
});

test('(e2) agy release clears base and all effort siblings while other providers stay exact-key', () => {
  const dir = tmp('cd-agy-release-');
  const cooldowns = new ModelCooldowns(dir);
  const now = Date.now();
  cooldowns.bench({ provider: 'agy', model: 'claude-opus-5-5-high' }, now + 600_000, 'quota', { now });
  cooldowns.bench({ provider: 'agy', model: 'gemini-4-argon-low' }, now + 600_000, 'quota', { now });
  cooldowns.release('agy/claude-opus-5-5-medium', now);
  for (const model of ['claude-opus-5-5', 'claude-opus-5-5-minimal', 'claude-opus-5-5-low', 'claude-opus-5-5-medium', 'claude-opus-5-5-high', 'claude-opus-5-5-xhigh', 'claude-opus-5-5-max']) {
    assert.strictEqual(cooldowns.isBenched({ provider: 'agy', model }, now), false, `${model} should be released`);
  }
  assert.strictEqual(cooldowns.isBenched({ provider: 'agy', model: 'gemini-4-argon-low' }, now), true);

  const other = new ModelCooldowns(tmp('cd-exact-release-'));
  other.bench({ provider: 'a', model: 'claude-opus-5-5-high' }, now + 600_000, 'quota', { now });
  other.bench({ provider: 'a', model: 'claude-opus-5-5-medium' }, now + 600_000, 'quota', { now });
  other.release('a/claude-opus-5-5-high', now);
  assert.strictEqual(other.isBenched('a/claude-opus-5-5-high', now), false);
  assert.strictEqual(other.isBenched('a/claude-opus-5-5-medium', now), true);
});

test('(f) agy quota stderr benches base pool entry and task 2 skips every opus effort', async () => {
  const testHome = tmp('cd-agy-home-');
  const testRoot = tmp('cd-agy-root-');
  const testBin = tmp('cd-agy-bin-');
  const callLog = path.join(tmp('cd-agy-calls-'), 'calls.log');
  const agyRotation = [
    { provider: 'agy', model: 'claude-opus-5-5' },
    { provider: 'agy', model: 'gemini-4-argon' },
    { provider: 'a', model: 'good' },
  ];
  fs.mkdirSync(path.join(testRoot, 'config'), { recursive: true });
  fs.writeFileSync(path.join(testRoot, 'config', 'santawork.json'), JSON.stringify({
    mode_routes: { enabled: ['fast', 'pinned'], fast: { rotation: agyRotation } },
    engine_policy: { step_timeout_seconds: 60 },
  }));
  fs.writeFileSync(path.join(testBin, 'agy'), `#!/bin/sh
if [ "$1" = "models" ]; then
  printf '%s\\n' claude-opus-5-5-low claude-opus-5-5-medium claude-opus-5-5-high gemini-4-argon-low gemini-4-argon-medium gemini-4-argon-high
  exit 0
fi
m=''
while [ "$#" -gt 0 ]; do
  if [ "$1" = '--model' ]; then m="$2"; break; fi
  shift
done
printf '%s:agy:%s\\n' "$SANTA_TASK_ID" "$m" >> "${callLog}"
case "$m" in
  claude-opus-5-5-*)
    printf '%s\\n' '[ERR] error: Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 4h27m18s. (response may be truncated)' >&2
    printf '%s\\n' '[ERR] AGY_ERROR: {"short_error":"RESOURCE_EXHAUSTED (code 429): Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 4h27m18s.","status":"RESOURCE_EXHAUSTED","error_code":429,"code_kind":"http","retryable":true,"error_id":"4b37b356-210d-431b-9c22-36824f50de1b-191"}' >&2
    exit 3 ;;
esac
printf '%s\\n' '{"event":"init","conversation_id":"test","init":{"model":"'"$m"'"}}'
printf '%s\\n' '{"event":"result","result":{"status":"SUCCESS","response":"done"}}'
exit 0
`, { mode: 0o755 });
  fs.writeFileSync(path.join(testBin, 'maki'), `#!/bin/sh
m=""; prev=""; for a in "$@"; do [ "$prev" = "--model" ] && m="\${a#9router/}"; m="\${m#a/}"; prev="$a"; done
printf '%s:a:%s\\n' "$SANTA_TASK_ID" "$m" >> "${callLog}"
printf '%s\\n' '{"type":"assistant","message":{"content":[{"type":"text","text":"done"}]}}'
printf '%s\\n' '{"type":"result","subtype":"success","is_error":false,"result":"done"}'
exit 0
`, { mode: 0o755 });

  const oldHome = process.env.HOME;
  const oldRoot = process.env.SANTACLAUDE_ROOT;
  const oldPath = process.env.PATH;
  process.env.HOME = testHome;
  process.env.SANTACLAUDE_ROOT = testRoot;
  process.env.PATH = `${testBin}:${oldPath}`;
  try {
    const git = (cwd, ...a) => execFileSync('git', ['-c', 'user.email=t@t', '-c', 'user.name=t', ...a], { cwd, encoding: 'utf8' }).trim();
    const repoDir = fs.realpathSync(tmp('cd-agy-repo-'));
    git(repoDir, 'init', '-q');
    git(repoDir, 'commit', '-q', '--allow-empty', '-m', 'init');
    const skills = { resolveSkills: async () => ({ shortlist: [] }), exportSkill: async () => null, proposeTaskSkill: async () => null };
    const bridge = new SupervisorBridge();
    bridge.sendMacNotification = () => {};
    const runner = new DAGPipelineRunner(bridge, 1, { mintRunToken: async () => null }, undefined, skills);
    const llm = id => ({ id, title: id, type: 'llm_worker', prompt: `work on ${id}`, scope: [], dependsOn: [], status: 'pending', liveLog: [] });
    const p = { pipelineId: `pipe_agy_${Math.random().toString(36).slice(2, 10)}`, name: 'agy-cooldown-e2e', status: 'idle', mode: 'fast', activeModelPool: [], roundRobinIndex: 0, tasks: [llm('task1'), llm('task2')] };
    const startedAt = Date.now();

    assert.strictEqual(await runner.executePipeline(p, repoDir), true);
    assert.strictEqual(p.tasks[0].status, 'completed');
    assert.strictEqual(p.tasks[1].status, 'completed');
    const cooldownFile = path.join(testHome, '.santawork', 'model-cooldowns.json');
    const cooldownData = JSON.parse(fs.readFileSync(cooldownFile, 'utf8'));
    const calls = fs.readFileSync(callLog, 'utf8').trim().split('\n');
    const launched = calls.find(c => c.startsWith('task1:agy:claude-opus-5-5-'))?.split(':')[2];
    assert.ok(launched, `task 1 must launch an opus effort variant: ${calls}`);
    for (const model of ['claude-opus-5-5', launched]) {
      const entry = cooldownData.models[`agy/${model}`];
      assert.ok(entry, `agy/${model} should be in the shared cooldown file`);
      const resetMs = (4 * 3600 + 27 * 60 + 18) * 1000 + 60_000;
      assert.ok(entry.until * 1000 >= startedAt + resetMs && entry.until * 1000 <= Date.now() + resetMs,
        `unexpected until for agy/${model}: ${entry.until}`);
    }
    assert.ok(!Object.keys(cooldownData.models).some(k => k.startsWith('agy/gemini-4-argon')), 'gemini must not be benched');
    assert.ok(calls.some(c => c.endsWith('agy:gemini-4-argon-low')), `gemini must remain available: ${calls}`);
    assert.ok(calls.some(c => c.startsWith('task2:')), `task 2 must launch a worker: ${calls}`);
    assert.ok(!calls.some(c => c.startsWith('task2:agy:claude-opus-5-5')), `task 2 launched a benched opus: ${calls}`);
  } finally {
    process.env.HOME = oldHome;
    process.env.SANTACLAUDE_ROOT = oldRoot;
    process.env.PATH = oldPath;
  }
});

test('(g) base agy pool entries stay excluded for variant and base attempt badges', () => {
  const dir = tmp('cd-agy-router-');
  const cfgPath = path.join(dir, 'santawork.json');
  const rotation = [
    { provider: 'agy', model: 'claude-opus-5-5' },
    { provider: 'agy', model: 'gemini-4-argon' },
    { provider: 'a', model: 'good' },
  ];
  fs.writeFileSync(cfgPath, JSON.stringify({
    mode_routes: {
      enabled: ['fast', 'pinned'],
      fast: { rotation },
      pinned: { default_job: 'general', cards: [{ title: 'general', names: [{ name: 'general' }], models: rotation }] },
    },
  }));
  const router = new ModelRouter(cfgPath, dir);
  const expected = ['gemini-4-argon', 'good'];
  for (const model of ['claude-opus-5-5-high', 'claude-opus-5-5']) {
    router.cooldowns.bench({ provider: 'agy', model }, Date.now() + 600_000, 'quota');
    for (const [mode, job] of [['fast', undefined], ['pinned', 'general']]) {
      assert.deepStrictEqual(router.pool(mode, job).map(m => m.model), expected, `${mode} after benching ${model}`);
      const failover = router.failover(mode, { provider: 'a', model: 'good' }, new Set(['good']), undefined, job);
      assert.ok(failover, `${mode} should relay to gemini`);
      assert.strictEqual(failover.model, 'gemini-4-argon', `${mode} must not relay to opus`);
    }
  }
});

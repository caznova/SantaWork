// engine_policy.cli_concurrency caps workers per CLI across every swarm on the machine (mods/claude-mod/dist, real
// dagRunner + CliSlots; `agy` / `muse` are stubs on PATH that record how many of their kind run at once):
//  - pinned tasks over the cap wait for a slot instead of running anyway
//  - a pool pick whose CLI is full moves on to a model of another CLI; with nothing else left, it waits
//  - the cap holds across runners (= separate /santa run processes share ~/.santaclaude/slots)
//  - a slot left by a dead process is reclaimed, a live one is not
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { execFileSync, spawn, spawnSync } = require('child_process');
const { stripInheritedEnv } = require('./helpers/env');

const tmp = p => fs.mkdtempSync(path.join(os.tmpdir(), p));
const home = tmp('cs-home-');
const root = tmp('cs-root-');
const bin = tmp('cs-bin-');
const runDir = tmp('cs-run-');
fs.mkdirSync(path.join(root, 'config'));
const cfgPath = path.join(root, 'config', 'santaclaude.json');
const writeConfig = (rotation, limits) => fs.writeFileSync(cfgPath, JSON.stringify({
  mode_routes: { fast: { rotation } }, shared_pool: { rotation },
  engine_policy: { step_timeout_seconds: 60, cli_concurrency: limits },
}));
writeConfig([{ provider: 'agy', model: 'gem-a', weight: 1 }], { agy: 1, muse: 1 });

// each stub marks itself running, records how many of its CLI are running at that moment, works ~0.6s, unmarks
const stub = (cli, modelArg, okEvents) => fs.writeFileSync(path.join(bin, cli), `#!/bin/sh
if [ "$1" = "models" ]; then printf 'gem-a-low\\ngem-a-medium\\n'; exit 0; fi
m="${modelArg}"; mkdir -p "${runDir}/${cli}"; touch "${runDir}/${cli}/$$"
ls "${runDir}/${cli}" | wc -l | tr -d ' ' >> "${runDir}/${cli}.counts"
echo "$m" >> "${runDir}/${cli}.models"
sleep 0.6
rm -f "${runDir}/${cli}/$$"
${okEvents}
exit 0
`, { mode: 0o755 });
stub('agy', '$7', `printf '%s\\n' '{"event":"result","result":{"status":"SUCCESS","response":"ok\\n**JOB DONE**"}}'`);
stub('muse', '$4', `printf '%s\\n' '{"payload_type":"run.terminal.completed","payload":{"terminal":"completed","text":"ok\\n**JOB DONE**"}}'`);
fs.writeFileSync(path.join(bin, 'claude'), '#!/bin/sh\necho "claude spawned" >&2\nexit 1\n', { mode: 0o755 });

stripInheritedEnv();
process.env.HOME = home;
process.env.SANTACLAUDE_ROOT = root;
process.env.PATH = `${bin}:${process.env.PATH}`;

const DIST = path.join(__dirname, '..', 'mods/claude-mod', 'dist', 'supervisor');
const { SupervisorBridge } = require(path.join(DIST, 'supervisorBridge.js'));
const { DAGPipelineRunner } = require(path.join(DIST, 'dagRunner.js'));
const { CliSlots } = require(path.join(DIST, 'cliSlots.js'));
const SLOTS = path.join(home, '.santaclaude', 'slots');

const llm = (id, provider, model) => ({ id, title: id, type: 'llm_worker', prompt: 'do it', scope: [], dependsOn: [], status: 'pending',
                                        liveLog: [], ...(model ? { modelBadge: { provider, model, effort: 'low', backend: '9router' } } : {}) });
const pipeline = tasks => ({ pipelineId: `pipe_cs_${Math.random().toString(36).slice(2)}`, name: 't', status: 'idle', mode: 'fast', activeModelPool: [], roundRobinIndex: 0, tasks });
const skills = { resolveSkills: async () => ({ shortlist: [] }), exportSkill: async () => null,
  proposeTaskSkill: async () => { throw Error('no task skill should be proposed'); } };
const runner = () => {
  const b = new SupervisorBridge(); b.sendMacNotification = () => {};
  return new DAGPipelineRunner(b, 8, { mintRunToken: async () => null }, undefined, skills);
};
const git = (cwd, ...a) => execFileSync('git', ['-c', 'user.email=t@t', '-c', 'user.name=t', ...a], { cwd, encoding: 'utf8' }).trim();
const repo = () => { const d = tmp('cs-repo-'); git(d, 'init', '-q'); git(d, 'commit', '-q', '--allow-empty', '-m', 'one'); return d; };
const counts = cli => { try { return fs.readFileSync(path.join(runDir, `${cli}.counts`), 'utf8').trim().split('\n').map(Number); } catch { return []; } };
const models = cli => { try { return fs.readFileSync(path.join(runDir, `${cli}.models`), 'utf8').trim().split('\n'); } catch { return []; } };
const reset = () => { for (const f of fs.readdirSync(runDir)) fs.rmSync(path.join(runDir, f), { recursive: true, force: true });
                      fs.rmSync(SLOTS, { recursive: true, force: true }); };
const deadPid = () => { const c = spawnSync('true'); return c.pid; };

test('pinned agy tasks over the cap wait their turn: never more than cli_concurrency.agy at once, all complete', async () => {
  reset();
  writeConfig([{ provider: 'agy', model: 'gem-a', weight: 1 }], { agy: 1 });
  const p = pipeline([llm('a1', 'agy', 'gem-a'), llm('a2', 'agy', 'gem-a'), llm('a3', 'agy', 'gem-a')]);
  assert.strictEqual(await runner().executePipeline(p, repo()), true);
  assert.deepStrictEqual(counts('agy'), [1, 1, 1]);
  assert.ok(p.tasks.some(t => t.liveLog.some(l => /⏳ waiting for a agy slot \(1\/1 busy\)/.test(l))));
  assert.ok(p.tasks.every(t => t.modelBadge.provider === 'agy'), 'a pinned task must not be moved to another CLI');
  assert.deepStrictEqual(fs.readdirSync(path.join(SLOTS, 'agy')), [], 'every slot released');
});

test('the cap holds across runners (separate /santa run processes share the slots)', async () => {
  reset();
  writeConfig([{ provider: 'muse', model: 'spark', weight: 1 }], { muse: 2 });
  const r = repo();
  const ok = await Promise.all([1, 2, 3].map(i => runner().executePipeline(pipeline([llm(`m${i}a`, 'muse', 'spark'), llm(`m${i}b`, 'muse', 'spark')]), r)));
  assert.deepStrictEqual(ok, [true, true, true]);
  assert.strictEqual(counts('muse').length, 6);
  assert.ok(Math.max(...counts('muse')) <= 2, `max concurrent muse ${Math.max(...counts('muse'))}`);
});

test('a pool pick whose CLI is full goes to a model of another CLI instead of waiting', async () => {
  reset();
  writeConfig([{ provider: 'agy', model: 'gem-a', weight: 1 }, { provider: 'muse', model: 'spark', weight: 1 }], { agy: 1 });
  const hold = new CliSlots(() => ({ agy: 1 }), SLOTS).tryAcquire('agy'); // someone else's swarm holds the only agy slot
  assert.ok(hold);
  const p = pipeline([llm('u1'), llm('u2')]);
  try { assert.strictEqual(await runner().executePipeline(p, repo()), true); } finally { hold(); }
  assert.deepStrictEqual(models('agy'), [], 'agy must not run while its slot is held');
  assert.deepStrictEqual(models('muse'), ['spark', 'spark']);
  assert.ok(p.tasks.some(t => t.liveLog.some(l => /agy at its limit \(1\) → gem-a skipped for spark/.test(l))));
});

test('with every remaining CLI full, a pool pick waits and runs once a slot frees', async () => {
  reset();
  writeConfig([{ provider: 'agy', model: 'gem-a', weight: 1 }], { agy: 1 });
  const hold = new CliSlots(() => ({ agy: 1 }), SLOTS).tryAcquire('agy');
  const p = pipeline([llm('w1')]);
  setTimeout(() => hold(), 1500);
  const t0 = Date.now();
  assert.strictEqual(await runner().executePipeline(p, repo()), true);
  assert.ok(Date.now() - t0 >= 1500, 'it ran before the slot was released');
  assert.ok(p.tasks[0].liveLog.some(l => /waiting for a agy slot/.test(l)));
});

test('slots: a lock of a dead process is reclaimed, a live holder is not, unlimited CLIs never block', () => {
  reset();
  const s = new CliSlots(() => ({ agy: 1 }), SLOTS);
  fs.mkdirSync(path.join(SLOTS, 'agy'), { recursive: true });
  fs.writeFileSync(path.join(SLOTS, 'agy', '0.lock'), String(deadPid()));
  const rel = s.tryAcquire('agy');
  assert.ok(rel, 'stale lock of a dead pid must be reclaimed');
  assert.strictEqual(fs.readFileSync(path.join(SLOTS, 'agy', '0.lock'), 'utf8'), String(process.pid));
  assert.strictEqual(s.tryAcquire('agy'), null, 'a live holder keeps its slot');
  rel();
  assert.ok(s.tryAcquire('agy'));
  assert.strictEqual(s.limitFor('muse'), Infinity);
  assert.ok(s.tryAcquire('muse') && s.tryAcquire('muse') && s.tryAcquire('muse'));
});

test('slots: a reused pid does not pin a slot forever — a lock without a recent heartbeat is reclaimed', () => {
  reset();
  const s = new CliSlots(() => ({ agy: 1 }), SLOTS);
  const lock = path.join(SLOTS, 'agy', '0.lock');
  fs.mkdirSync(path.dirname(lock), { recursive: true });
  fs.writeFileSync(lock, String(process.ppid)); // alive, but not a SantaClaude runner any more
  assert.strictEqual(s.tryAcquire('agy'), null, 'a fresh lock of a live pid is respected');
  const old = new Date(Date.now() - 2 * 60 * 1000);
  fs.utimesSync(lock, old, old);
  const rel = s.tryAcquire('agy');
  assert.ok(rel, 'a live pid whose lock stopped beating must not hold the slot');
  assert.strictEqual(fs.readFileSync(lock, 'utf8'), String(process.pid));
  rel();
});

test('slots: another process holding the lock is respected, its slot frees when it exits', async () => {
  reset();
  const s = new CliSlots(() => ({ muse: 1 }), SLOTS);
  const holder = spawn(process.execPath, ['-e', `
    const { CliSlots } = require(${JSON.stringify(path.join(DIST, 'cliSlots.js'))});
    new CliSlots(() => ({ muse: 1 }), ${JSON.stringify(SLOTS)}).tryAcquire('muse'); console.log('held');
    setTimeout(() => {}, 1000);`], { stdio: ['ignore', 'pipe', 'inherit'] });
  await new Promise(r => holder.stdout.once('data', r));
  assert.strictEqual(s.tryAcquire('muse'), null);
  await new Promise(r => holder.once('exit', r));
  assert.ok(s.tryAcquire('muse'), 'its exit hook released the slot');
});

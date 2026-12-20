// P1 Swarm Worker execution guards: default wall cap, expectedArtifacts verification gate, and
// uniqueWorktreeOnCollision. Real runner/bridge from mods/claude-mod/dist; only the model CLI is stubbed.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const { stripInheritedEnv } = require('./helpers/env');

const DIST = path.join(__dirname, '..', 'mods/claude-mod', 'dist');
const { SupervisorBridge } = require(path.join(DIST, 'supervisor', 'supervisorBridge.js'));
const { DAGPipelineRunner, DEFAULT_MAX_DURATION_MINUTES, resolveDefaultMaxDurationMinutes,
        effectiveMaxDurationMinutes } = require(path.join(DIST, 'supervisor', 'dagRunner.js'));

stripInheritedEnv();
const tmp = prefix => fs.mkdtempSync(path.join(os.tmpdir(), prefix));
const home = tmp('cap-home-'), root = tmp('cap-root-'), bin = tmp('cap-bin-');
const capture = path.join(tmp('cap-capture-'), 'prompts');
fs.mkdirSync(path.join(root, 'config'), { recursive: true });
fs.mkdirSync(capture, { recursive: true });
const rotation = ['writer-good', 'writer-empty', 'writer-forget', 'writer-whitespace', 'writer-first', 'writer-second', 'sleeper', 'sleeper-soft']
  .map(model => ({ provider: 'a', model, weight: 1 }));
fs.writeFileSync(path.join(root, 'config', 'santawork.json'), JSON.stringify({
  mode_routes: { fast: { rotation } }, shared_pool: { rotation }, engine_policy: { step_timeout_seconds: 60 },
}));
fs.writeFileSync(path.join(bin, 'maki'), `#!/bin/sh
m=""; prev=""; for a in "$@"; do [ "$prev" = "--model" ] && m="\${a#9router/}"; m="\${m#a/}"; prev="$a"; done
prompt=\$(cat)
printf '%s' "\$prompt" > "${capture}/\$m.json"
case "\$m" in
  writer-good)
    mkdir -p reports
    printf 'full review body' > review.md
    printf 'deep report' > reports/deep.md
    printf '%s\\n' '{"type":"result","subtype":"success","is_error":false,"result":"done"}' ;;
  writer-empty)
    printf '' > review.md
    printf '%s\\n' '{"type":"result","subtype":"success","is_error":false,"result":"wrote an empty file"}' ;;
  writer-whitespace)
    printf '   \\n\\t  ' > review.md
    printf '%s\\n' '{"type":"result","subtype":"success","is_error":false,"result":"done"}' ;;
  writer-first)
    printf 'first deliverable' > review.md
    printf '%s\\n' '{"type":"result","subtype":"success","is_error":false,"result":"done"}' ;;
  writer-second)
    mkdir -p reports
    printf 'second deliverable' > reports/deep.md
    printf '%s\\n' '{"type":"result","subtype":"success","is_error":false,"result":"done"}' ;;
  writer-forget)
    printf '%s\\n' '{"type":"result","subtype":"success","is_error":false,"result":"claiming done without artifacts"}' ;;
  sleeper)
    i=0
    while [ $i -lt 400 ]; do
      printf '%s\\n' "{\\"type\\":\\"assistant\\",\\"message\\":{\\"content\\":[{\\"type\\":\\"text\\",\\"text\\":\\"streaming tick \$i with unique commentary\\"}]}}"
      i=$((i+1)); sleep 0.25
    done
    sleep 60 ;;
  sleeper-soft)
    i=0
    while [ $i -lt 26 ]; do
      printf '%s\\n' "{\\"type\\":\\"assistant\\",\\"message\\":{\\"content\\":[{\\"type\\":\\"text\\",\\"text\\":\\"progress tick \$i with varying details\\"}]}}"
      i=$((i+1)); sleep 0.25
    done
    printf '%s\\n' '{"type":"result","subtype":"success","is_error":false,"result":"done"}' ;;
esac
`, { mode: 0o755 });
process.env.HOME = home;
process.env.SANTACLAUDE_ROOT = root;
process.env.PATH = `${bin}:${process.env.PATH}`;

const ledger = path.join(home, '.santawork', 'model-attempts.jsonl');
const badge = model => ({ provider: 'a', model, effort: 'low', backend: '9router' });
const llm = (model, extras = {}) => ({ id: 'one', title: 'one', type: 'llm_worker', prompt: 'Write the review file.', scope: [],
  dependsOn: [], status: 'pending', liveLog: [], modelBadge: badge(model), ...extras });
const pipeline = task => ({ pipelineId: `pipe_cap_${Math.random().toString(36).slice(2)}`, name: 'guards',
  status: 'idle', mode: 'fast', activeModelPool: [], roundRobinIndex: 0, tasks: [task] });
const skills = { resolveSkills: async () => ({ shortlist: [] }), exportSkill: async () => null, proposeTaskSkill: async () => null };
const runner = (failover) => { const b = new SupervisorBridge(); b.sendMacNotification = () => {};
  if (failover) b.router.failover = failover;
  return new DAGPipelineRunner(b, 4, { mintRunToken: async () => null }, undefined, skills); };
const entries = p => fs.existsSync(ledger) ? fs.readFileSync(ledger, 'utf8').split('\n').filter(Boolean)
  .map(JSON.parse).filter(e => e.pipeline_id === p.pipelineId) : [];
const git = (cwd, ...a) => execFileSync('git', ['-c', 'user.email=t@t', '-c', 'user.name=t', ...a], { cwd, encoding: 'utf8' });
const repo = () => { const d = tmp('cap-repo-'); git(d, 'init', '-q'); git(d, 'commit', '-q', '--allow-empty', '-m', 'one'); return d; };
const capturedPrompt = model => fs.readFileSync(path.join(capture, `${model}.json`), 'utf8');

test('DEFAULT_MAX_DURATION_MINUTES is 45 and resolution prefers env, then config, then the constant', () => {
  assert.equal(DEFAULT_MAX_DURATION_MINUTES, 45);
  assert.equal(resolveDefaultMaxDurationMinutes(undefined, {}), 45);
  assert.equal(resolveDefaultMaxDurationMinutes(undefined, { SANTA_DEFAULT_MAX_DURATION_MIN: '30' }), 30);
  assert.equal(resolveDefaultMaxDurationMinutes(undefined, { SANTA_DEFAULT_MAX_DURATION_MIN: '0' }), 0,
    'env 0 explicitly disables the default cap');
  assert.equal(resolveDefaultMaxDurationMinutes(undefined, { SANTA_DEFAULT_MAX_DURATION_MIN: '-5' }), 45,
    'negative values are invalid and fall through');
  assert.equal(resolveDefaultMaxDurationMinutes(undefined, { SANTA_DEFAULT_MAX_DURATION_MIN: 'abc' }), 45);
  const cfg = path.join(tmp('cap-cfg-'), 'c.json');
  fs.writeFileSync(cfg, JSON.stringify({ engine_policy: { max_task_duration_minutes: 90 } }));
  assert.equal(resolveDefaultMaxDurationMinutes(cfg, {}), 90, 'config wins over the constant');
  assert.equal(resolveDefaultMaxDurationMinutes(cfg, { SANTA_DEFAULT_MAX_DURATION_MIN: '30' }), 30, 'env wins over config');
  fs.writeFileSync(cfg, JSON.stringify({ engine_policy: { max_task_duration_minutes: 0 } }));
  assert.equal(resolveDefaultMaxDurationMinutes(cfg, {}), 0, 'config 0 disables the default cap');
  fs.writeFileSync(cfg, '{ broken');
  assert.equal(resolveDefaultMaxDurationMinutes(cfg, {}), 45, 'unreadable config falls back to the constant');
});

test('effectiveMaxDurationMinutes: 0/null disables, positive numbers win, undefined takes the default', () => {
  assert.equal(effectiveMaxDurationMinutes({ maxDurationMinutes: 0 }, 45), undefined);
  assert.equal(effectiveMaxDurationMinutes({ maxDurationMinutes: null }, 45), undefined);
  assert.equal(effectiveMaxDurationMinutes({ maxDurationMinutes: 2 }, 45), 2);
  assert.equal(effectiveMaxDurationMinutes({ maxDurationMinutes: undefined }, 45), 45);
  assert.equal(effectiveMaxDurationMinutes({ maxDurationMinutes: undefined }, undefined), undefined);
  assert.equal(effectiveMaxDurationMinutes({ maxDurationMinutes: undefined }, 0), undefined,
    'a default cap of 0 means unlimited');
});

test('CLI spec accepts 0/null wall caps and rejects invalid watchdog values before dispatch', async t => {
  const { SantaClaudeMod } = require(path.join(DIST, 'index.js'));
  const launched = [];
  t.mock.method(DAGPipelineRunner.prototype, 'executePipeline', async p => {
    launched.push(p);
    p.status = 'completed';
    p.tasks.forEach(task => { task.status = 'completed'; });
    return true;
  });
  const dir = tmp('cap-spec-');
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const spec = path.join(dir, 'spec.json');
  const run = async (field, literal) => {
    launched.length = 0;
    // Raw JSON numeric overflow tests non-finite numbers without JSON.stringify converting them to null.
    fs.writeFileSync(spec, `{"mode":"fast","tasks":[{"id":"cap","type":"llm_worker","prompt":"x","${field}":${literal}}]}`);
    return new SantaClaudeMod().handleSlashCommand('santa', ['run', spec, '--foreground']);
  };
  for (const value of [0, null, 0.5]) {
    const out = await run('maxDurationMinutes', JSON.stringify(value));
    assert.equal(launched.length, 1, out);
    assert.equal(launched[0].tasks[0].maxDurationMinutes, value);
    assert.equal(effectiveMaxDurationMinutes(launched[0].tasks[0], 45), value || undefined);
  }
  for (const field of ['maxDurationMinutes', 'idleTimeoutMinutes']) {
    const invalid = ['-1', '1e999', '-1e999', '"abc"', '"0"', 'true', 'false', '{}', '[]'];
    if (field === 'idleTimeoutMinutes') invalid.push('0', 'null');
    for (const literal of invalid) {
      const out = await run(field, literal);
      assert.match(out, new RegExp(`🎅 spec task "cap" has invalid ${field}`), literal);
      assert.equal(launched.length, 0, `${field}=${literal} must not launch`);
    }
  }
  // NaN is not a JSON value and must fail at the parser rather than disabling the cap.
  assert.match(await run('maxDurationMinutes', 'NaN'), /cannot read spec/);
  assert.equal(launched.length, 0);
});

test('default wall cap kills a streaming worker that declared no budget (and is disclosed)', { timeout: 30000 }, async () => {
  process.env.SANTA_DEFAULT_MAX_DURATION_MIN = '0.03'; // 1.8s — well below the ~6.5s natural runtime
  try {
    const p = pipeline(llm('sleeper'));
    assert.strictEqual(await runner(() => null).executePipeline(p, repo()), false);
    assert.strictEqual(p.tasks[0].status, 'failed');
    assert.strictEqual(p.tasks[0].exitCode, 124);
    const lines = entries(p);
    assert.strictEqual(lines.length, 1, 'a spent task budget must not relay');
    assert.strictEqual(lines[0].outcome, 'stalled');
    assert.match(lines[0].reason, /max_duration: 0\.03m exceeded/);
    const log = p.tasks[0].liveLog.join('\n');
    assert.match(log, /⏱ default wall cap: 0\.03m/);
    assert.match(log, /watchdog kill: max_duration: 0\.03m exceeded/);
    assert.match(capturedPrompt('sleeper'), /Hard time budget:/);
  } finally { delete process.env.SANTA_DEFAULT_MAX_DURATION_MIN; }
});

test('an explicit maxDurationMinutes beats the default cap and is announced to the worker', { timeout: 30000 }, async () => {
  process.env.SANTA_DEFAULT_MAX_DURATION_MIN = '0.03'; // would kill at ~1.8s if the default leaked in
  try {
    const p = pipeline(llm('sleeper-soft', { maxDurationMinutes: 5 }));
    assert.strictEqual(await runner(() => null).executePipeline(p, repo()), true);
    assert.strictEqual(p.tasks[0].status, 'completed', p.tasks[0].liveLog.join('\n'));
    const prompt = capturedPrompt('sleeper-soft');
    const m = prompt.match(/Hard time budget: this task is killed at \S+ \(([\d.]+) min left\)/);
    assert.ok(m, 'the explicit budget note reaches the worker');
    assert.ok(Number(m[1]) > 4.9 && Number(m[1]) <= 5, `budget minutes ${m[1]} must reflect the explicit 5m cap`);
    assert.doesNotMatch(p.tasks[0].liveLog.join('\n'), /default wall cap/);
    assert.doesNotMatch(p.tasks[0].liveLog.join('\n'), /watchdog kill/);
  } finally { delete process.env.SANTA_DEFAULT_MAX_DURATION_MIN; }
});

test('maxDurationMinutes: 0 explicitly disables the wall cap', { timeout: 30000 }, async () => {
  process.env.SANTA_DEFAULT_MAX_DURATION_MIN = '0.03';
  try {
    const p = pipeline(llm('sleeper-soft', { maxDurationMinutes: 0 }));
    assert.strictEqual(await runner(() => null).executePipeline(p, repo()), true);
    assert.strictEqual(p.tasks[0].status, 'completed', p.tasks[0].liveLog.join('\n'));
    const log = p.tasks[0].liveLog.join('\n');
    assert.match(log, /⏱ wall cap disabled \(maxDurationMinutes: 0\)/);
    assert.doesNotMatch(log, /default wall cap/);
    assert.doesNotMatch(log, /watchdog kill/);
    assert.doesNotMatch(capturedPrompt('sleeper-soft'), /Hard time budget:/, '0 means unlimited: no budget note');
  } finally { delete process.env.SANTA_DEFAULT_MAX_DURATION_MIN; }
});

test('expectedArtifacts pass when the worker writes every declared non-empty file', { timeout: 30000 }, async () => {
  const p = pipeline(llm('writer-good', { expectedArtifacts: ['review.md', 'reports/deep.md'] }));
  assert.strictEqual(await runner(() => null).executePipeline(p, repo()), true);
  assert.strictEqual(p.tasks[0].status, 'completed');
  assert.doesNotMatch(p.tasks[0].liveLog.join('\n'), /missing_artifacts/);
});

test('a worker that exits 0 without the declared artifacts is gated, relayed, and the relay succeeds', { timeout: 30000 }, async () => {
  const p = pipeline(llm('writer-forget', { expectedArtifacts: ['review.md'] }));
  const result = await runner((_mode, current) => current.model === 'writer-forget' ? badge('writer-good') : null)
    .executePipeline(p, repo());
  assert.strictEqual(result, true);
  assert.strictEqual(p.tasks[0].status, 'completed');
  const lines = entries(p);
  assert.deepStrictEqual(lines.map(e => [e.model, e.outcome]), [['writer-forget', 'exit'], ['writer-good', 'ok']]);
  assert.match(lines[0].reason, /^missing_artifacts: review\.md/);
  assert.strictEqual(lines[0].exit_code, 1);
  assert.strictEqual(lines[0].relay_to, 'a/writer-good');
  const log = p.tasks[0].liveLog.join('\n');
  assert.match(log, /🚫 missing_artifacts: review\.md — worker exited 0 without writing them \(expected non-empty, changed files\)/);
  assert.match(log, /🔄 \[Relay Failover\] writer-forget missing_artifacts: review\.md → handing off to writer-good/);
  // The relay handoff notes which artifacts are still missing and what to produce.
  const relayPrompt = capturedPrompt('writer-good');
  assert.match(relayPrompt, /missing_artifacts: review\.md/);
  assert.match(relayPrompt, /Expected artifacts \(each must exist in this worktree with non-whitespace content when you finish; a file that already existed must be updated by you, not left unchanged\): review\.md/);
});

test('a 0-byte artifact counts as missing; with no relay left the task fails', { timeout: 30000 }, async () => {
  const p = pipeline(llm('writer-empty', { expectedArtifacts: ['review.md'] }));
  assert.strictEqual(await runner(() => null).executePipeline(p, repo()), false);
  assert.strictEqual(p.tasks[0].status, 'failed');
  assert.strictEqual(p.tasks[0].exitCode, 1);
  const lines = entries(p);
  assert.strictEqual(lines.length, 1);
  assert.match(lines[0].reason, /^missing_artifacts: review\.md/);
  assert.match(p.tasks[0].liveLog.join('\n'), /no untried model left/);
});

test('whitespace-only artifacts fail the gate', { timeout: 30000 }, async () => {
  const p = pipeline(llm('writer-whitespace', { expectedArtifacts: ['review.md'] }));
  assert.equal(await runner(() => null).executePipeline(p, repo()), false);
  assert.match(entries(p)[0].reason, /^missing_artifacts: review\.md/);
});

test('untouched pre-existing committed artifact triggers relay until it is updated', { timeout: 30000 }, async () => {
  const dir = repo();
  fs.writeFileSync(path.join(dir, 'review.md'), 'old review');
  git(dir, 'add', 'review.md'); git(dir, 'commit', '-qm', 'prior review');
  const p = pipeline(llm('writer-forget', { expectedArtifacts: ['review.md'] }));
  assert.equal(await runner((_mode, current) => current.model === 'writer-forget' ? badge('writer-good') : null)
    .executePipeline(p, dir), true);
  assert.deepEqual(entries(p).map(e => [e.model, e.outcome]), [['writer-forget', 'exit'], ['writer-good', 'ok']]);
  assert.match(entries(p)[0].reason, /^missing_artifacts: review\.md/);
});

test('artifact baseline persists across relay attempts writing separate deliverables', { timeout: 30000 }, async () => {
  const dir = repo();
  fs.writeFileSync(path.join(dir, 'review.md'), 'prior review');
  git(dir, 'add', 'review.md'); git(dir, 'commit', '-qm', 'prior review');
  const p = pipeline(llm('writer-first', { expectedArtifacts: ['review.md', 'reports/deep.md'] }));
  assert.equal(await runner((_mode, current) => current.model === 'writer-first' ? badge('writer-second') : null)
    .executePipeline(p, dir), true);
  assert.deepEqual(entries(p).map(e => [e.model, e.outcome]), [['writer-first', 'exit'], ['writer-second', 'ok']]);
  assert.equal(entries(p)[0].reason, 'missing_artifacts: reports/deep.md');
});

test('artifact content checks scan large files and detect changes even with identical metadata', async t => {
  const dir = tmp('cap-content-');
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const r = runner(() => null), file = path.join(dir, 'artifact');
  const absent = await r.snapshotArtifact(dir, 'artifact');
  assert.deepEqual(absent, { exists: false, size: 0, mtimeMs: 0 });
  assert.equal(await r.artifactPresent(dir, 'artifact', absent, false), false);
  fs.mkdirSync(file);
  assert.equal(await r.artifactPresent(dir, 'artifact', absent, false), false, 'directories are not artifacts');
  fs.rmdirSync(file);
  // A multibyte whitespace character straddles the 64KB chunk boundary.
  const whitespace = ' '.repeat(65535) + '\u2003' + '\t\n'.repeat(65536);
  fs.writeFileSync(file, whitespace);
  assert.equal(await r.artifactPresent(dir, file, absent, false), false, 'large UTF-8 whitespace is empty');
  fs.appendFileSync(file, 'deliverable');
  assert.equal(await r.artifactPresent(dir, file, absent, false), true, 'content beyond the first chunk counts');
  fs.writeFileSync(file, 'old body');
  const stamp = new Date('2024-01-01T00:00:00Z');
  fs.utimesSync(file, stamp, stamp);
  const baseline = await r.snapshotArtifact(dir, 'artifact');
  assert.match(baseline.sha256, /^[a-f0-9]{64}$/);
  assert.equal(await r.artifactPresent(dir, 'artifact', baseline, false), false, 'unchanged file is stale');
  assert.equal(await r.artifactPresent(dir, 'artifact', baseline, true), true, 'reuse allows unchanged content');
  fs.writeFileSync(file, 'new body');
  fs.utimesSync(file, stamp, stamp);
  assert.equal(fs.statSync(file).size, baseline.size);
  assert.equal(fs.statSync(file).mtimeMs, baseline.mtimeMs);
  assert.equal(await r.artifactPresent(dir, 'artifact', baseline, false), true, 'SHA-256 detects a same-size, same-mtime edit');
  fs.writeFileSync(file, 'old body');
  fs.utimesSync(file, stamp, new Date(stamp.getTime() + 1000));
  assert.equal(await r.artifactPresent(dir, 'artifact', baseline, false), true, 'mtime-only changes count');
  fs.writeFileSync(file, '   \n\t  ');
  assert.equal(await r.artifactPresent(dir, 'artifact', baseline, true), false, 'reuse never exempts whitespace');
});

test('continueWorktree on a newly created worktree does not exempt stale committed artifacts', { timeout: 30000 }, async () => {
  const dir = repo();
  fs.writeFileSync(path.join(dir, 'review.md'), 'old review');
  git(dir, 'add', 'review.md'); git(dir, 'commit', '-qm', 'prior review');
  const p = pipeline(llm('writer-forget', { continueWorktree: true, expectedArtifacts: ['review.md'] }));
  assert.equal(await runner(() => null).executePipeline(p, dir), false);
  assert.match(entries(p)[0].reason, /^missing_artifacts: review\.md/);
});

test('continueWorktree accepts an unchanged artifact from the earlier run', { timeout: 30000 }, async t => {
  const dir = gitRepo(t), bridge = new SupervisorBridge();
  const worktree = await bridge.createInstantWorktree('one', dir);
  fs.writeFileSync(path.join(worktree, 'review.md'), 'earlier deliverable');
  const p = pipeline(llm('writer-forget', { continueWorktree: true, expectedArtifacts: ['review.md'] }));
  assert.equal(await runner(() => null).executePipeline(p, dir), true, p.tasks[0].liveLog.join('\n'));
  assert.equal(p.tasks[0].worktreeDir, worktree);
  assert.deepEqual(entries(p).map(e => e.outcome), ['ok']);
});

test('without expectedArtifacts a forgetful worker still completes (gate is opt-in)', { timeout: 30000 }, async () => {
  const p = pipeline(llm('writer-forget'));
  assert.strictEqual(await runner(() => null).executePipeline(p, repo()), true);
  assert.strictEqual(p.tasks[0].status, 'completed');
});

// --- Safe worktree reuse: uniqueWorktreeOnCollision preserves unmerged work ---

const gitRepo = t => {
  const d = fs.realpathSync(tmp('cap-wt-repo-'));
  git(d, 'init', '-q', '-b', 'main');
  fs.writeFileSync(path.join(d, 'base.txt'), 'committed\n');
  git(d, 'add', 'base.txt'); git(d, 'commit', '-q', '-m', 'base');
  t.after(() => fs.rmSync(d, { recursive: true, force: true }));
  return d;
};

test('uniqueWorktreeOnCollision: the bridge allocates a unique sibling and preserves unmerged work', { timeout: 30000 }, async t => {
  const repoDir = gitRepo(t);
  const bridge = new SupervisorBridge();
  const canonical = path.join(repoDir, '.worktrees', 'task_coll');
  const first = await bridge.createInstantWorktree('coll', repoDir);
  assert.equal(first, canonical);
  fs.writeFileSync(path.join(first, 'unsaved.txt'), 'do not remove');
  // The unmerged-work protection stays on by default.
  await assert.rejects(() => bridge.createInstantWorktree('coll', repoDir), /still holds unmerged work/);
  assert.equal(fs.readFileSync(path.join(first, 'unsaved.txt'), 'utf8'), 'do not remove');
  let seen;
  const sibling = await bridge.createInstantWorktree('coll', repoDir, {
    uniqueOnWork: true,
    onUniqueSibling: (original, allocated) => { seen = [original, allocated]; },
  });
  try {
    assert.notEqual(sibling, canonical);
    assert.match(sibling, /\.worktrees[/\\]task_coll_[0-9a-z]{6}$/);
    assert.deepEqual(seen, [canonical, sibling]);
    assert.equal(fs.readFileSync(path.join(first, 'unsaved.txt'), 'utf8'), 'do not remove', 'old worktree untouched');
    assert.equal(git(sibling, 'rev-parse', '--show-toplevel').trim(), sibling, 'sibling is a real worktree');
    assert.equal(fs.existsSync(path.join(sibling, 'unsaved.txt')), false, 'sibling starts clean at the repo HEAD');
  } finally {
    await bridge.removeWorktree(sibling, repoDir).catch(() => {});
    await bridge.removeWorktree(first, repoDir).catch(() => {});
  }
});

test('uniqueWorktreeOnCollision: the runner preserves the old worktree and completes in a clean sibling', { timeout: 30000 }, async t => {
  const repoDir = gitRepo(t);
  const bridge = new SupervisorBridge();
  const old = await bridge.createInstantWorktree('uq', repoDir);
  fs.writeFileSync(path.join(old, 'precious.txt'), 'kept from an earlier run');
  const runner2 = new DAGPipelineRunner(bridge, 2, { mintRunToken: async () => null });
  const task = { id: 'uq', title: 'collision', type: 'script_only',
    command: 'echo done', scope: [], dependsOn: [], status: 'pending',
    liveLog: [], uniqueWorktreeOnCollision: true };
  const p = { pipelineId: `pipe_uq_${Math.random().toString(36).slice(2)}`, name: 'collision', status: 'idle',
    mode: 'fast', activeModelPool: [], roundRobinIndex: 0, tasks: [task] };
  try {
    assert.strictEqual(await runner2.executePipeline(p, repoDir), true);
    assert.strictEqual(task.status, 'completed');
    assert.notEqual(task.worktreeDir, old);
    assert.match(task.worktreeDir, /\.worktrees[/\\]task_uq_[0-9a-z]{6}$/);
    assert.match(task.liveLog.join('\n'), /worktree collision: .* holds unmerged work .* preserved untouched/);
    assert.match(task.liveLog.join('\n'), /done/);
    assert.equal(fs.readFileSync(path.join(old, 'precious.txt'), 'utf8'), 'kept from an earlier run');
    assert.equal(fs.existsSync(task.worktreeDir), false, 'the clean sibling is released after completion');
  } finally {
    await bridge.removeWorktree(old, repoDir).catch(() => {});
  }
});

test('without uniqueWorktreeOnCollision a colliding task still fails (protection unchanged)', { timeout: 30000 }, async t => {
  const repoDir = gitRepo(t);
  const bridge = new SupervisorBridge();
  const old = await bridge.createInstantWorktree('prot', repoDir);
  fs.writeFileSync(path.join(old, 'precious.txt'), 'kept');
  try {
    const runner2 = new DAGPipelineRunner(bridge, 2, { mintRunToken: async () => null });
    const task = { id: 'prot', title: 'protected', type: 'script_only', command: 'echo WRONG', scope: [],
      dependsOn: [], status: 'pending', liveLog: [] };
    const p = { pipelineId: `pipe_prot_${Math.random().toString(36).slice(2)}`, name: 'protected', status: 'idle',
      mode: 'fast', activeModelPool: [], roundRobinIndex: 0, tasks: [task] };
    assert.strictEqual(await runner2.executePipeline(p, repoDir), false);
    assert.strictEqual(task.status, 'failed');
    assert.match(task.liveLog.join('\n'), /still holds unmerged work/);
    assert.equal(fs.readFileSync(path.join(old, 'precious.txt'), 'utf8'), 'kept');
  } finally {
    await bridge.removeWorktree(old, repoDir).catch(() => {});
  }
});

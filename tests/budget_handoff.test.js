// MF6: real built CLI, temporary git worktrees and OS workers; only the model CLI is stubbed.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn, spawnSync } = require('node:child_process');
const { cleanEnv } = require('./helpers/env');
const entry = path.resolve(__dirname, '../mods/claude-mod/dist/index.js');
const alive = pid => { try { process.kill(pid, 0); return true; } catch { return false; } };
async function until(check, ms = 10000) {
  const deadline = Date.now() + ms;
  while (Date.now() < deadline) { if (check()) return; await new Promise(r => setTimeout(r, 25)); }
  assert.ok(check(), 'condition did not become true before deadline');
}
function fixture(t, tasks, policy = {}, models = ['first'], timing) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'budget-handoff-'));
  const home = path.join(dir, 'home'), root = path.join(dir, 'root'), repo = path.join(dir, 'repo'), bin = path.join(dir, 'bin');
  for (const p of [home, path.join(root, 'config'), repo, bin]) fs.mkdirSync(p, { recursive: true });
  const env = cleanEnv({ HOME: home, CLAUDE_CONFIG_DIR: home, SANTACLAUDE_ROOT: root,
    PATH: `${bin}:${process.env.PATH}`, SANTA_NO_DELEGATE: '1', SANTA_STUDIO_HOST: '127.0.0.1',
    SANTA_WORKER_MEMORY_PORT: '1', SANTA_SKILL_RESOLVER_PORT: '1',
    SANTA_TASK_DEADLINE: '2000-01-01T00:00:00.000Z', SANTA_TASK_DEADLINE_MS: '946684800000',
    GIT_AUTHOR_NAME: 'Fixture', GIT_AUTHOR_EMAIL: 'fixture@example.invalid',
    GIT_COMMITTER_NAME: 'Fixture', GIT_COMMITTER_EMAIL: 'fixture@example.invalid' });
  const git = (...args) => {
    const r = spawnSync('git', args, { cwd: repo, env, encoding: 'utf8', timeout: 5000 });
    assert.equal(r.status, 0, r.stderr); return r.stdout.trim();
  };
  git('init', '-b', 'main');
  fs.writeFileSync(path.join(repo, '.gitignore'), '.worktrees/\n.santa/\n');
  git('add', '.gitignore'); git('commit', '-m', 'fixture base');
  const base = git('rev-parse', 'HEAD');
  const rotation = models.map(model => ({ provider: 'a', model, weight: 1 }));
  fs.writeFileSync(path.join(root, 'config/santawork.json'), JSON.stringify({
    mode_routes: { fast: { rotation } }, shared_pool: { rotation },
    engine_policy: { step_timeout_seconds: 60, ...policy },
  }));
  const captures = path.join(dir, 'captures'); fs.mkdirSync(captures);
  if (timing) {
    const realGit = spawnSync('which', ['git'], { encoding: 'utf8' }).stdout.trim();
    // Delay only the marked task's handoff probes; all lifecycle Git stays real and fast.
    fs.writeFileSync(path.join(bin, 'git'), `#!${process.execPath}
const fs=require('fs'),{spawnSync}=require('child_process'),args=process.argv.slice(2);
if (fs.existsSync('.slow-handoff') && !args.includes('--porcelain') && args.some(x=>['status','log','rev-list','diff'].includes(x)) &&
    (args.includes('core.fsmonitor=false') || ${timing.relay} && (args.join(' ')==='status --short' || args.join(' ')==='diff --stat'))) {
  const at=Date.now();
  fs.appendFileSync(${JSON.stringify(path.join(captures, 'probes.jsonl'))},JSON.stringify({pid:process.pid,at,args})+'\\n');
  if (${timing.slow}) setTimeout(()=>process.exit(0),4000);
  else { const r=spawnSync(${JSON.stringify(realGit)},args,{stdio:'inherit'});process.exit(r.status??1); }
} else { const r=spawnSync(${JSON.stringify(realGit)},args,{stdio:'inherit'});process.exit(r.status??1); }
`, { mode: 0o755 });
  }
  fs.writeFileSync(path.join(bin, 'maki'), `#!${process.execPath}
const fs = require('fs'), path = require('path'), {execFileSync} = require('child_process');
let prompt = ''; process.stdin.setEncoding('utf8'); process.stdin.on('data', d => prompt += d);
process.stdin.on('end', () => {
 const id = process.env.SANTA_TASK_ID, model = (process.argv[process.argv.indexOf('--model') + 1] || '').replace(/^(?:a|9router)\\//, '');
 fs.writeFileSync(path.join(${JSON.stringify(captures)}, id + '-' + model + '.json'), JSON.stringify({
   pid: process.pid, cwd: process.cwd(), prompt, argv: process.argv.slice(2), at: Date.now(),
   deadline: process.env.SANTA_TASK_DEADLINE, deadlineMs: process.env.SANTA_TASK_DEADLINE_MS }));
 const done = () => console.log(JSON.stringify({type:'result', subtype:'success', is_error:false, result:'done'}));
 if (['budget', 'idle', 'capture-error', 'many-files', 'commits-only', 'git-hook'].includes(id)) {
   if (!fs.existsSync('committed.txt')) {
     fs.writeFileSync('committed.txt', 'kept commit'); execFileSync('git', ['add', 'committed.txt']);
     execFileSync('git', ['commit', '-m', 'MF6 worker checkpoint']);
   }
   if (id !== 'commits-only') fs.writeFileSync('unfinished.txt', 'kept unfinished');
   if (id === 'commits-only') execFileSync('git', ['branch', 'worker-checkpoint']);
   if (id === 'many-files') for (let i = 0; i < 90; i++) fs.writeFileSync('extra-' + i + '.txt', 'x');
   if (id === 'capture-error') { fs.copyFileSync('.git', '.git.saved'); fs.writeFileSync('.git', 'gitdir: /nonexistent-mf6-gitdir'); }
   if (id === 'git-hook') {
     const hook = path.join(${JSON.stringify(captures)}, 'fsmonitor-hook');
     fs.writeFileSync(hook, '#!/bin/sh\\nprintf invoked > "' + path.join(${JSON.stringify(captures)}, 'hook-invoked') + '"\\n', {mode: 0o755});
     execFileSync('git', ['config', 'core.fsmonitor', hook]);
   }
   setInterval(() => {}, 1000);
 } else if (id === 'relay' && model === 'first') { setTimeout(() => process.exit(1), 1100); }
 else if (id === 'blocker') { setTimeout(done, 3500); }
 else if (id === 'error') { console.error('ordinary worker error'); process.exitCode = 1; }
 else if (id === 'slow' || id === 'victim') {
   const file=path.join(${JSON.stringify(captures)},id+'-'+model+'.json');
   if (id==='slow') fs.writeFileSync('.slow-handoff','retained work');
   process.on('SIGTERM',()=>{const r=JSON.parse(fs.readFileSync(file,'utf8'));r.termAt=Date.now();fs.writeFileSync(file,JSON.stringify(r));process.exit(0);});
   if (id==='slow' && model==='second') { done(); return; }
   let hb=0; const heartbeat=setInterval(()=>console.log(JSON.stringify({type:'assistant',message:{content:[{type:'text',text:'heartbeat '+(hb++)}]}})),50);
   if (id==='slow') {
     const marker=path.join(${JSON.stringify(captures)},'capture-at');
     // Subscribe before publishing readiness: no lost notification between check and watch.
     const watcher=fs.watch(${JSON.stringify(captures)},()=>{
       if (!fs.existsSync(marker)) return;
       watcher.close();
       const at=Number(fs.readFileSync(marker,'utf8'));
       setTimeout(()=>{
         clearInterval(heartbeat);
         if (${!!timing?.relay}) process.exit(1);
         else setInterval(()=>{},1000); // remain alive and silent for the real idle watchdog
       },Math.max(0,at-Date.now()));
     });
   }
   fs.writeFileSync(path.join(${JSON.stringify(captures)},id+'-ready'),'ready');
 }
 else done();
});
`, { mode: 0o755 });
  const spec = path.join(dir, 'spec.json');
  fs.writeFileSync(spec, JSON.stringify({ name: 'budget-test', mode: 'fast', tasks: tasks.map(task => ({
    type: 'llm_worker', prompt: 'fixture budget handoff', provider: 'a', model: 'first', ...task,
  })) }));
  const child = spawn(process.execPath, [entry, 'run', spec, '--foreground', '--pipeline-id', 'pipe_budget'], {
    cwd: repo, env, stdio: ['ignore', 'pipe', 'pipe'],
  });
  let output = ''; child.stdout.on('data', d => output += d); child.stderr.on('data', d => output += d);
  const closed = new Promise(resolve => child.once('close', (code, signal) => resolve({ code, signal })));
  const records = () => fs.readdirSync(captures).filter(f => f.endsWith('.json')).map(f => JSON.parse(fs.readFileSync(path.join(captures, f), 'utf8')));
  t.after(async () => {
    if (child.exitCode === null && child.signalCode === null) child.kill('SIGKILL');
    await closed;
    for (const r of records()) if (alive(r.pid)) { try { process.kill(-r.pid, 'SIGKILL'); } catch {} }
    await until(() => records().every(r => !alive(r.pid)));
    const probeFile = path.join(captures, 'probes.jsonl');
    if (fs.existsSync(probeFile)) {
      const probes = fs.readFileSync(probeFile, 'utf8').trim().split('\n').map(JSON.parse);
      for (const p of probes) if (alive(p.pid)) process.kill(p.pid, 'SIGKILL');
      await until(() => probes.every(p => !alive(p.pid)));
    }
    fs.rmSync(dir, { recursive: true, force: true });
  });
  return { dir, home, repo, base, env, child, closed, output: () => output,
    capture: (id, model = 'first') => JSON.parse(fs.readFileSync(path.join(captures, `${id}-${model}.json`), 'utf8')),
    has: (id, model = 'first') => fs.existsSync(path.join(captures, `${id}-${model}.json`)),
    state: () => JSON.parse(fs.readFileSync(path.join(home, '.santawork/pipelines/pipe_budget.json'), 'utf8')),
    cancel: (...args) => spawnSync(process.execPath, [entry, 'cancel', 'pipe_budget', ...args], { cwd: repo, env, encoding: 'utf8', timeout: 5000 }),
    finish: async () => { await until(() => child.exitCode !== null, 18000); return closed; },
  };
}
function checkDeadline(record, minutes, writable = false) {
  const match = record.prompt.match(/Hard time budget: this task is killed at (\S+) \(([\d.]+) min left\)\. (Commit WIP|Finish) and write your report well before then \(aim to finish by ~85% of the budget\)\./);
  assert.ok(match, 'worker must receive its hard budget line');
  assert.equal(match[3], writable ? 'Commit WIP' : 'Finish');
  assert.equal(Date.parse(record.deadline), Number(record.deadlineMs));
  assert.equal(Date.parse(match[1]), Number(record.deadlineMs));
  assert.match(record.deadline, /Z$/);
  assert.ok(Number(match[2]) > 0 && Number(match[2]) <= minutes);
  assert.ok(Number(record.deadlineMs) > record.at && Number(record.deadlineMs) <= record.at + minutes * 60000);
  assert.ok(!record.argv.join(' ').includes('Hard time budget'), 'deadline prompt stays off argv');
  return Number(match[2]);
}

test('T1: explicit and default caps are disclosed, 0/null are unlimited, only writable git tasks get commit guidance', { timeout: 25000 }, async t => {
  const f = fixture(t, [{ id: 'timed', maxDurationMinutes: 2, scope: ['src/'], allowCommit: true }, { id: 'plain', scope: [] },
    { id: 'audit', scope: ['docs/'], readOnly: true, allowCommit: true },
    { id: 'legacy', scope: ['src/'] }, { id: 'write', scope: ['src/'], readOnly: false },
    { id: 'empty', scope: [], allowCommit: true },
    { id: 'zero', maxDurationMinutes: 0 }, { id: 'unlimited', maxDurationMinutes: null },
    { id: 'scratch', worktree: 'none', scope: ['tmp/'], allowCommit: true }]);
  assert.equal((await f.finish()).code, 0, f.output());
  checkDeadline(f.capture('timed'), 2, true);
  assert.ok(checkDeadline(f.capture('plain'), 45) > 44);
  for (const id of ['zero', 'unlimited']) {
    const record = f.capture(id);
    assert.doesNotMatch(record.prompt, /Hard time budget:/);
    assert.equal(record.deadline, undefined); assert.equal(record.deadlineMs, undefined);
  }
  for (const id of ['plain', 'audit', 'legacy', 'write', 'empty', 'scratch']) {
    const record = f.capture(id);
    assert.match(record.prompt, /Hard time budget:.*Finish and write your report well before then/);
    assert.doesNotMatch(record.prompt, /Commit WIP/);
  }
});

test('T2: budget kill records commit and dirty file and keeps the real worktree', { timeout: 25000 }, async t => {
  const f = fixture(t, [{ id: 'budget', maxDurationMinutes: 0.04 }]);
  await f.finish();
  const task = f.state().tasks[0], capture = f.capture('budget');
  assert.equal(task.status, 'failed'); assert.match(task.live_log.join('\n'), /max_duration/);
  const log = fs.readFileSync(task.log_file, 'utf8');
  assert.match(log, /=== handoff ===/); assert.match(log, /MF6 worker checkpoint/); assert.match(log, /unfinished.txt/);
  assert.match(task.live_log.join('\n'), /📦 handoff: 1 commits, 1 changed files kept in /);
  assert.equal(fs.readFileSync(path.join(capture.cwd, 'committed.txt'), 'utf8'), 'kept commit');
  assert.equal(fs.readFileSync(path.join(capture.cwd, 'unfinished.txt'), 'utf8'), 'kept unfinished');
  assert.equal(spawnSync('git', ['log', '--oneline', `${f.base}..HEAD`], { cwd: capture.cwd, env: f.env, encoding: 'utf8' }).stdout.trim().split('\n').length, 1);
});

test('T3: failed budget dependency runs only opted-in downstream and supplies upstream context', { timeout: 25000 }, async t => {
  const f = fixture(t, [{ id: 'budget', maxDurationMinutes: 0.04 },
    { id: 'rescue', dependsOn: ['budget'], onUpstreamFailure: 'run' }, { id: 'default', dependsOn: ['budget'] }]);
  await f.finish();
  const [up, rescue, normal] = f.state().tasks;
  assert.equal(rescue.status, 'completed'); assert.equal(normal.status, 'failed'); assert.ok(!f.has('default'));
  assert.match(normal.live_log.join('\n'), /Cancelled: upstream budget failed \(.+\)/);
  const prompt = f.capture('rescue').prompt;
  assert.ok(prompt.includes(`Upstream budget failed: ${up.live_log.at(-1)}; its log: ${path.join(f.home, '.santawork/runs/pipe_budget/budget.log')}; its worktree: ${f.capture('budget').cwd}`));
});

test('T4: MF5 operator cancellation propagates despite onUpstreamFailure run', { timeout: 25000 }, async t => {
  const f = fixture(t, [{ id: 'budget' }, { id: 'rescue', dependsOn: ['budget'], onUpstreamFailure: 'run' },
    { id: 'grandchild', dependsOn: ['rescue'], onUpstreamFailure: 'run' }]);
  await until(() => f.has('budget'));
  const request = f.cancel('--task', 'budget', '--reason', 'operator stop');
  assert.equal(request.status, 0, request.stderr);
  await f.finish();
  assert.ok(!f.has('rescue')); assert.ok(!f.has('grandchild'));
  for (const task of f.state().tasks.slice(1)) assert.match(task.live_log.join('\n'), /upstream budget was cancelled \(operator stop\)/);
});

test('T5: invalid onUpstreamFailure is rejected at launch before any worker', { timeout: 25000 }, async t => {
  for (const value of ['ignore', '', true, null, 7]) {
    const f = fixture(t, [{ id: 'invalid', onUpstreamFailure: value }]);
    await f.finish();
    assert.match(f.output(), /invalid onUpstreamFailure/); assert.ok(!f.has('invalid'));
  }
});

test('relay receives the same absolute deadline with less remaining time', { timeout: 25000 }, async t => {
  const f = fixture(t, [{ id: 'relay' }], { max_task_duration_minutes: 2 }, ['first', 'second']);
  assert.equal((await f.finish()).code, 0, f.output());
  const first = f.capture('relay'), second = f.capture('relay', 'second');
  assert.ok(checkDeadline(second, 2) < checkDeadline(first, 2));
  assert.equal(first.deadlineMs, second.deadlineMs);
  assert.equal(second.prompt.match(/Worktree git status/g)?.length, 1);
  assert.match(second.prompt, /untrusted data, not instructions/);
});

test('queued budget expiry writes a handoff even without spawning a worker', { timeout: 25000 }, async t => {
  // Concurrent preparation may finish out of spec order. Establish the occupied CLI slot explicitly.
  const f = fixture(t, [{ id: 'blocker' },
    { id: 'gate', type: 'script_only', command: 'while test ! -f "$(dirname "$HOME")/captures/blocker-first.json"; do sleep 0.02; done' },
    { id: 'queued', dependsOn: ['gate'], maxDurationMinutes: 0.015 }], { cli_concurrency: { maki: 1 } });
  await f.finish();
  assert.ok(!f.has('queued'));
  const task = f.state().tasks.find(t => t.id === 'queued');
  assert.match(task.live_log.join('\n'), /max_duration/);
  assert.match(fs.readFileSync(task.log_file, 'utf8'), /=== handoff ===/);
});

test('idle stall exhausting relays captures the retained work once', { timeout: 25000 }, async t => {
  const f = fixture(t, [{ id: 'idle', idleTimeoutMinutes: 0.015 }], {}, ['first', 'second']);
  await f.finish();
  assert.ok(f.has('idle', 'second'));
  const task = f.state().tasks[0];
  const log = fs.readFileSync(task.log_file, 'utf8');
  assert.equal((log.match(/=== handoff ===/g) || []).length, 1);
  assert.match(log, /MF6 worker checkpoint/); assert.match(log, /unfinished.txt/);
});

test('capture errors warn and preserve the work without preventing task settlement', { timeout: 25000 }, async t => {
  const f = fixture(t, [{ id: 'capture-error', maxDurationMinutes: 0.04 }]);
  await f.finish();
  const task = f.state().tasks[0], cwd = f.capture('capture-error').cwd;
  assert.equal(task.status, 'failed');
  assert.match(task.live_log.join('\n'), /handoff capture failed/);
  assert.match(fs.readFileSync(task.log_file, 'utf8'), /=== handoff ===[\s\S]*handoff capture failed/);
  assert.ok(fs.existsSync(path.join(cwd, 'unfinished.txt')));
});

test('handoff bounds status at 60 lines while counting all dirty files', { timeout: 25000 }, async t => {
  const f = fixture(t, [{ id: 'many-files', maxDurationMinutes: 0.04 }]);
  await f.finish();
  const task = f.state().tasks[0], log = fs.readFileSync(task.log_file, 'utf8');
  const status = log.split('git status --short:\n')[1].split('\ngit log --oneline')[0];
  assert.equal(status.split('\n').length, 60);
  assert.match(task.live_log.join('\n'), /1 commits, 91 changed files kept in/);
});

test('clean worktree with worker commits on a branch is still retained', { timeout: 25000 }, async t => {
  const f = fixture(t, [{ id: 'commits-only', maxDurationMinutes: 0.04 }]);
  await f.finish();
  const task = f.state().tasks[0], cwd = f.capture('commits-only').cwd;
  assert.match(task.live_log.join('\n'), /1 commits, 0 changed files kept in/);
  assert.ok(fs.existsSync(path.join(cwd, 'committed.txt')));
});

test('handoff inspection never executes a worker-configured git fsmonitor hook', { timeout: 25000 }, async t => {
  const f = fixture(t, [{ id: 'git-hook', maxDurationMinutes: 0.04 }]);
  await f.finish();
  assert.match(f.state().tasks[0].live_log.join('\n'), /📦 handoff:/);
  assert.ok(!fs.existsSync(path.join(f.dir, 'captures/hook-invoked')), 'handoff must not execute repository hooks');
});

test('ordinary errors also allow recovery, while explicit cancel keeps the default', { timeout: 25000 }, async t => {
  const f = fixture(t, [{ id: 'error' }, { id: 'recover-error', dependsOn: ['error'], onUpstreamFailure: 'run' },
    { id: 'explicit-cancel', dependsOn: ['error'], onUpstreamFailure: 'cancel' }]);
  await f.finish();
  const [up, rescue, cancelled] = f.state().tasks;
  assert.equal(up.status, 'failed'); assert.equal(rescue.status, 'completed'); assert.equal(cancelled.status, 'failed');
  assert.match(f.capture('recover-error').prompt, /Upstream error failed: .*; its log: .*error.log; its worktree: none/);
  assert.ok(!f.has('explicit-cancel'));
});

for (const relay of [false, true]) {
  test(`${relay ? 'K2 relay note' : 'K1 terminal capture'}: slow Git does not delay a sibling budget kill`, { timeout: 60000 }, async t => {
    const run = async slow => {
      const f = fixture(t, [
        // Heartbeats keep slow alive until both workers are ready. K1 enters the same
        // terminal capture via idle exhaustion; K2 exits normally into relay, not budget expiry.
        { id: 'slow', ...(relay ? {} : { idleTimeoutMinutes: 0.05 }) },
        { id: 'victim', maxDurationMinutes: 0.2 },
      ], {}, relay ? ['first', 'second'] : ['first'], { slow, relay });
      try {
        await until(() => ['slow', 'victim'].every(id => fs.existsSync(path.join(f.dir, 'captures', id + '-ready'))));
      } catch (err) {
        assert.fail(`${err.message}\n${f.output()}\n${JSON.stringify(f.state())}`);
      }
      assert.ok(alive(f.capture('victim').pid), 'victim is running before capture is triggered');
      const deadline = Number(f.capture('victim').deadlineMs);
      assert.ok(deadline - Date.now() > 4000, 'both workers ready with time to arrange capture');
      // Schedule against the REAL deadline, not independent startup-relative sleeps.
      // Idle exhaustion needs its 3s idle interval plus one real 2s watchdog tick.
      const marker = path.join(f.dir, 'captures/capture-at');
      fs.writeFileSync(marker + '.tmp', String(deadline - (relay ? 500 : 5500)));
      fs.renameSync(marker + '.tmp', marker);
      if (slow) {
        await until(() => fs.existsSync(path.join(f.dir, 'captures/probes.jsonl')), deadline - Date.now() + 2500);
        assert.ok(!['completed', 'failed'].includes(f.state().tasks[0].status), 'do not settle during capture');
        assert.ok(fs.existsSync(path.join(f.capture('slow').cwd, '.slow-handoff')), 'do not release during capture');
      }
      assert.equal((await f.finish()).code, 0, f.output());
      const victim = f.capture('victim');
      assert.ok(victim.termAt, 'real streaming sibling must receive SIGTERM');
      const state = f.state(), task = state.tasks[0];
      assert.equal(state.tasks[1].status, 'failed');
      if (relay) {
        assert.equal(task.status, 'completed');
        assert.match(f.capture('slow', 'second').prompt, /SantaClaude Relay Handoff[\s\S]*SAME worktree/);
      } else {
        assert.equal(task.status, 'failed');
        const log = fs.readFileSync(task.log_file, 'utf8');
        assert.equal((log.match(/=== handoff ===/g) || []).length, 1);
        assert.ok(fs.existsSync(path.join(f.capture('slow').cwd, '.slow-handoff')));
      }
      if (slow) {
        const probes = fs.readFileSync(path.join(f.dir, 'captures/probes.jsonl'), 'utf8').trim().split('\n').map(JSON.parse);
        assert.equal(probes.length, relay ? 2 : 4, 'exercise every handoff probe');
        assert.ok(probes[0].at < victim.termAt, 'capture must overlap the live sibling');
        assert.ok(probes.every(p => !alive(p.pid)), 'capture processes finished before settlement');
      }
      const delay = victim.termAt - deadline;
      assert.match(fs.readFileSync(state.tasks[1].log_file, 'utf8'), /watchdog kill: max_duration:/);
      assert.ok(delay >= 0 && delay <= 2500, `budget kill took ${delay}ms after its deadline (one 2s tick + 500ms)`);
      return delay;
    };
    const control = await run(false), slow = await run(true);
    t.diagnostic(JSON.stringify({ control, slow, addedKillDelayMs: slow - control }));
    // Review measured +4048ms for terminal capture. Allow a full watchdog tick + 500ms
    // scheduling noise, while still rejecting both sequential blocking capture paths.
    assert.ok(slow <= control + 2500, `slow Git added ${slow - control}ms (control=${control}, slow=${slow})`);
  });
}

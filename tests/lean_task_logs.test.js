// SF5: built CLI, real Git/worktrees and OS processes; only worker CLIs are stubbed.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawnSync } = require('node:child_process');
const { cleanEnv } = require('./helpers/env');
const entry = process.env.SF5_TEST_ENTRY || path.resolve(__dirname, '../mods/claude-mod/dist/index.js');
const privateToken = 'SF5_PRIVATE_PROMPT_9d97cce6';
const partial = JSON.stringify({ type: 'stream_event', event: { type: 'content_block_delta', delta: { type: 'text_delta', text: 'partial' } } });
const normal = ['plain output', ' {"type":"system","subtype":"init","session_id":"sf5"}  \r',
  JSON.stringify({ type: 'assistant', message: { content: [{ type: 'text', text: 'สวัสดี' }] } }),
  '{malformed stream_event', JSON.stringify({ type: 'other', text: 'stream_event' })];
function fixture(t, tasks = [{ id: 'ok' }], policy = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'lean-logs-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const home = path.join(dir, 'home'), root = path.join(dir, 'root'), repo = path.join(dir, 'repo'), bin = path.join(dir, 'bin');
  for (const p of [home, path.join(root, 'config'), repo, bin]) fs.mkdirSync(p, { recursive: true });
  const env = cleanEnv({ HOME: home, CLAUDE_CONFIG_DIR: home, SANTACLAUDE_ROOT: root,
    PATH: `${bin}:${process.env.PATH}`, SANTA_NO_DELEGATE: '1', SANTA_STUDIO_HOST: '127.0.0.1',
    SANTA_WORKER_MEMORY_PORT: '1', SANTA_SKILL_RESOLVER_PORT: '1',
    GIT_AUTHOR_NAME: 'Fixture', GIT_AUTHOR_EMAIL: 'fixture@example.invalid',
    GIT_COMMITTER_NAME: 'Fixture', GIT_COMMITTER_EMAIL: 'fixture@example.invalid' });
  const git = (...args) => {
    const r = spawnSync('git', args, { cwd: repo, env, encoding: 'utf8', timeout: 5000 });
    assert.equal(r.status, 0, r.stderr);
  };
  git('init', '-b', 'main');
  fs.writeFileSync(path.join(repo, '.gitignore'), '.worktrees/\n.santa/\n');
  git('add', '.gitignore'); git('commit', '-m', 'fixture');
  const rotation = ['first', 'second'].map(model => ({ provider: 'a', model, weight: 1 }));
  fs.writeFileSync(path.join(root, 'config/santawork.json'), JSON.stringify({
    mode_routes: { fast: { rotation } }, shared_pool: { rotation },
    engine_policy: { step_timeout_seconds: 60, ...policy },
  }));
  fs.writeFileSync(path.join(bin, 'maki'), `#!${process.execPath}
const fs = require('fs');
process.stdin.resume(); process.stdin.on('end', () => {
 const id = process.env.SANTA_TASK_ID, model = (process.argv[process.argv.indexOf('--model') + 1] || '').replace(/^(?:a|9router)\\//, '');
 fs.appendFileSync(${JSON.stringify(path.join(dir, 'spawns'))}, JSON.stringify({id,model,pid:process.pid,at:Date.now()})+'\\n');
 if (!process.argv.includes('--include-partial-messages')) throw Error('partials flag missing');
 const partial = ${JSON.stringify(partial)};
 const done = () => console.log(JSON.stringify({type:'result',subtype:'success',is_error:false,result:id==='long'?'x'.repeat(5000):'PONG'}));
 if (id === 'budget') { fs.writeFileSync('kept.txt','unfinished'); setInterval(()=>console.log(partial),100); }
 else if (id === 'idle') { const timer=setInterval(()=>console.log(partial),100); setTimeout(()=>{clearInterval(timer);done();},4500); }
 else if (id === 'fail' || id === 'relay' && model === 'first') { console.error('ordinary failure'); console.log(JSON.stringify({type:'result',is_error:true,result:'failed result text'})); process.exitCode=3; }
 else {
   console.error('stderr preserved');
   const text = [partial, ...${JSON.stringify(normal)}, partial, JSON.stringify({type:'result',is_error:false,result:id==='long'?'x'.repeat(5000):'PONG'}), partial].join('\\n');
   // Split NDJSON and UTF-8 across OS writes, including a final partial without a newline.
   const bytes=Buffer.from(text); let i=0;
   const send=()=>{if(i>=bytes.length)return; process.stdout.write(bytes.subarray(i,i+7)); i+=7; setImmediate(send);}; send();
 }
});
`, { mode: 0o755 });
  const spec = path.join(dir, 'spec.json');
  fs.writeFileSync(spec, JSON.stringify({ name: 'lean logs', mode: 'fast', tasks: tasks.map(task => ({
    type: 'llm_worker', title: `Title ${task.id}`, prompt: privateToken, provider: 'a', model: 'first', ...task,
  })) }));
  const stateFile = path.join(home, '.santawork/pipelines/pipe_lean.json');
  const cli = (...args) => spawnSync(process.execPath, [entry, ...args], { cwd: repo, env, encoding: 'utf8', timeout: 30000 });
  return { dir, home, root, repo, env, cli,
    run: () => { const r = cli('run', spec, '--foreground', '--pipeline-id', 'pipe_lean'); assert.equal(r.error, undefined); return r; },
    state: () => JSON.parse(fs.readFileSync(stateFile, 'utf8')),
  };
}

test('T1: partial lines never persist; all other stdout, stderr, headers and footers survive', t => {
  const f = fixture(t); const r = f.run(); assert.equal(r.status, 0, r.stderr + r.stdout);
  const log = fs.readFileSync(f.state().tasks[0].log_file, 'utf8');
  assert.ok(!log.includes(partial), 'stream_event partials must not be persisted');
  for (const line of normal) assert.ok(log.includes(line + '\n'), `missing verbatim line ${line}`);
  assert.match(log, /\[ERR\] stderr preserved/);
  assert.match(log, /=== .* attempt 1 a\/first ===/); assert.match(log, /=== exit 0/);
  assert.match(log, /"result":"PONG"/);
});

test('T1: partial-only activity lasts beyond idle timeout without a kill', t => {
  const f = fixture(t, [{ id: 'idle', idleTimeoutMinutes: 0.015 }]);
  const r = f.run(); assert.equal(r.status, 0, r.stderr + r.stdout);
  const task = f.state().tasks[0], log = fs.readFileSync(task.log_file, 'utf8');
  assert.equal(task.status, 'completed'); assert.ok(task.duration_ms >= 4500);
  assert.doesNotMatch(log, /watchdog kill/);
  assert.ok(!log.includes(partial), 'live partials must not be persisted');
});

function seedRuns(f) {
  const runs = path.join(f.home, '.santawork/runs'), states = path.join(f.home, '.santawork/pipelines');
  fs.mkdirSync(runs, { recursive: true }); fs.mkdirSync(states, { recursive: true });
  const old = new Date(Date.now() - 31 * 86400000), withinMonth = new Date(Date.now() - 29 * 86400000), recent = new Date();
  for (const id of ['old', 'new', 'within_month', 'live', 'source', 'dead', 'unknown', 'malformed']) {
    const dir = path.join(runs, id), log = path.join(runs, id + '.log');
    fs.mkdirSync(dir); fs.writeFileSync(path.join(dir, 'task.log'), 'keep or prune'); fs.writeFileSync(log, 'runner');
    const stamp = id === 'new' ? recent : id === 'within_month' ? withinMonth : old;
    fs.utimesSync(dir, stamp, stamp);
    fs.utimesSync(log, stamp, stamp);
  }
  const dead = spawnSync(process.execPath, ['-e', 'process.exit(0)']).pid;
  for (const [id, doc] of Object.entries({
    live: { status: 'completed', runner_pid: process.pid },
    child: { status: 'completed', runner_pid: dead, resumedFrom: 'source' },
    dead: { status: 'running', runner_pid: dead },
    unknown: { status: 'running' },
  })) fs.writeFileSync(path.join(states, id + '.json'), JSON.stringify({ pipelineId: id, ...doc }));
  fs.writeFileSync(path.join(states, 'malformed.json'), '{broken');
  // Even a finished state older than the pipeline TTL must protect its still-alive runner.
  fs.utimesSync(path.join(states, 'live.json'), old, old);
  const outside = path.join(f.dir, 'outside'); fs.mkdirSync(outside); fs.writeFileSync(path.join(outside, 'precious'), 'untouched');
  fs.symlinkSync(outside, path.join(runs, 'outside-link'));
  fs.symlinkSync(outside, path.join(runs, 'old', 'nested-link'));
  fs.utimesSync(path.join(runs, 'old'), old, old);
  return { runs, outside };
}

test('T3: prune only old unprotected runs; never follow outside symlinks', t => {
  const f = fixture(t), { runs, outside } = seedRuns(f);
  f.run();
  for (const id of ['old', 'dead']) for (const suffix of ['', '.log'])
    assert.ok(!fs.existsSync(path.join(runs, id + suffix)), `${id + suffix} must be pruned`);
  for (const id of ['new', 'within_month', 'live', 'source', 'unknown', 'malformed']) for (const suffix of ['', '.log'])
    assert.ok(fs.existsSync(path.join(runs, id + suffix)), `${id + suffix} must be retained`);
  assert.equal(fs.readFileSync(path.join(outside, 'precious'), 'utf8'), 'untouched');
  assert.ok(fs.lstatSync(path.join(runs, 'outside-link')).isSymbolicLink());
});

test('T3: symlinked runs root cannot redirect pruning outside HOME', t => {
  const f = fixture(t), outside = path.join(f.dir, 'outside-root');
  fs.mkdirSync(path.join(outside, 'old'), { recursive: true });
  fs.writeFileSync(path.join(outside, 'old/task.log'), 'untouched');
  const old = new Date(Date.now() - 31 * 86400000); fs.utimesSync(path.join(outside, 'old'), old, old);
  fs.mkdirSync(path.join(f.home, '.santawork'), { recursive: true });
  fs.symlinkSync(outside, path.join(f.home, '.santawork/runs'));
  f.run(); assert.equal(fs.readFileSync(path.join(outside, 'old/task.log'), 'utf8'), 'untouched');
});

test('T2: inline-task title does not copy the private prompt into its summary', t => {
  const f = fixture(t);
  const run = f.cli('run', '--task', privateToken, '--mode', 'fast', '--foreground', '--pipeline-id', 'pipe_lean');
  assert.equal(run.status, 0, run.stderr);
  const file = f.state().tasks[0].log_file.replace(/\.log$/, '.summary.json');
  const raw = fs.readFileSync(file, 'utf8');
  assert.ok(!raw.includes(privateToken), 'inline title must not leak prompt');
});

test('T3: engine policy overrides the 30-day default', t => {
  const f = fixture(t, [{ id: 'ok' }], { runs_retention_days: 60 }), { runs } = seedRuns(f);
  f.run(); assert.ok(fs.existsSync(path.join(runs, 'old'))); assert.ok(fs.existsSync(path.join(runs, 'old.log')));
});

test('T3: pipeline_retention_days overrides the 30-day pipeline default', t => {
  const f = fixture(t, [{ id: 'ok' }], { pipeline_retention_days: 7 });
  const states = path.join(f.home, '.santawork/pipelines');
  fs.mkdirSync(states, { recursive: true });
  for (const days of [6, 8]) {
    const file = path.join(states, `pipe_${days}.json`), stamp = new Date(Date.now() - days * 86400000);
    fs.writeFileSync(file, JSON.stringify({ status: 'completed' }));
    fs.utimesSync(file, stamp, stamp);
  }
  const r = f.run(); assert.equal(r.status, 0, r.stderr);
  assert.ok(fs.existsSync(path.join(states, 'pipe_6.json')));
  assert.ok(!fs.existsSync(path.join(states, 'pipe_8.json')));
});

test('T3: pruning is bounded and simultaneous starts leave no lock behind', async t => {
  const f = fixture(t), { runs } = seedRuns(f);
  for (let i = 0; i < 5100; i++) fs.writeFileSync(path.join(runs, `new-${i}.log`), '');
  const modulePath = path.join(path.dirname(entry), 'supervisor/pipelineState.js');
  const script = `const {pruneRunFiles}=require(${JSON.stringify(modulePath)}); Promise.all([pruneRunFiles(),pruneRunFiles()]).catch(()=>process.exitCode=1);`;
  const r = spawnSync(process.execPath, ['-e', script], { env: f.env, encoding: 'utf8', timeout: 10000 });
  assert.equal(r.status, 0, r.stderr); assert.match(r.stderr, /maintenance budget exhausted/);
  assert.ok(!fs.existsSync(path.join(runs, '.prune-lock')));
});

test('T4: pruning is async and not awaited before dispatch (built call site)', () => {
  const built = fs.readFileSync(entry, 'utf8');
  assert.match(built, /void .*pruneRunFiles\)?\(/, 'runner must launch pruning without awaiting it');
  const state = require(path.join(path.dirname(entry), 'supervisor/pipelineState.js'));
  assert.equal(state.pruneRunFiles?.constructor.name, 'AsyncFunction');
  assert.equal((built.match(/void .*pruneRunFiles\)?\(/g) || []).length, 1, 'only one runner-start invocation');
});

for (const id of ['ok', 'fail', 'relay', 'budget', 'long']) {
  test(`T2: private atomic summary for ${id}`, t => {
    const f = fixture(t, [{ id, ...(id === 'budget' ? { maxDurationMinutes: 0.02 } : {}) }]);
    f.run();
    const task = f.state().tasks[0], file = task.log_file.replace(/\.log$/, '.summary.json');
    assert.ok(fs.existsSync(file), 'task settlement must write a summary');
    const raw = fs.readFileSync(file, 'utf8'), summary = JSON.parse(raw);
    assert.equal(fs.statSync(file).mode & 0o777, 0o600);
    assert.ok(!raw.includes(privateToken)); assert.ok(!Object.hasOwn(summary, 'prompt'));
    assert.equal(summary.taskId, id); assert.equal(summary.title, `Title ${id}`);
    assert.equal(summary.status, ['fail', 'budget'].includes(id) ? 'failed' : 'completed');
    assert.equal(summary.logPath, task.log_file);
    assert.ok(summary.startedAt > 0 && summary.endedAt >= summary.startedAt);
    assert.equal(summary.durationMs, summary.endedAt - summary.startedAt);
    assert.equal(summary.attempts.length, ['relay', 'fail'].includes(id) ? 2 : 1);
    for (const [i, attempt] of summary.attempts.entries()) {
      assert.equal(attempt.provider, 'a'); assert.equal(attempt.model, i ? 'second' : 'first');
      assert.equal(attempt.pool, 'fast'); assert.ok(attempt.durationMs >= 0);
      assert.ok(Object.hasOwn(attempt, 'reason'));
    }
    const last = summary.attempts.at(-1);
    assert.equal(last.outcome, id === 'budget' ? 'stalled' : id === 'fail' ? 'exit' : 'ok');
    assert.equal(last.exitCode, id === 'budget' ? 124 : id === 'fail' ? 3 : 0);
    assert.ok(summary.reason); assert.ok(summary.liveLog.length <= 10);
    assert.equal(summary.worktree.path, task.worktree);
    assert.equal(summary.worktree.kept, fs.existsSync(task.worktree));
    if (id === 'budget') { assert.match(summary.reason, /max_duration/); assert.match(summary.handoff, /📦 handoff:/); }
    else assert.equal(summary.finalResult, id === 'fail' ? 'failed result text' : id === 'long' ? 'x'.repeat(4000) : 'PONG');
    assert.equal(fs.readdirSync(path.dirname(file)).filter(n => n.endsWith('.tmp')).length, 0);
    const wait = f.cli('wait', 'pipe_lean', '--timeout', '1');
    assert.ok(wait.stdout.includes(file), 'wait points at summary');
    const status = f.cli('status'); assert.ok(status.stdout.includes(file), 'status points at summary');
  });
}

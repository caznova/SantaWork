// MF3: real built CLI, git worktrees, state files and processes; only the worker CLI is stubbed.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFileSync, spawn, spawnSync } = require('node:child_process');
const { cleanEnv } = require('./helpers/env');
const entry = path.resolve(__dirname, '../mods/claude-mod/dist/index.js');
const git = (cwd, ...args) => execFileSync('git', ['-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', ...args],
  { cwd, encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] }).trim();

function fixture(t) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'pipeline-resume-')));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const repo = path.join(dir, 'repo'), home = path.join(dir, 'home'), bin = path.join(dir, 'bin');
  for (const p of [repo, home, bin, path.join(dir, 'config')]) fs.mkdirSync(p);
  git(repo, 'init', '-q');
  git(repo, 'commit', '-q', '--allow-empty', '-m', 'initial');
  const rotation = [{ provider: 'a', model: 'stub', weight: 1 }];
  fs.writeFileSync(path.join(dir, 'config/santaclaude.json'), JSON.stringify({
    mode_routes: { fast: { rotation } }, shared_pool: { rotation }, engine_policy: { step_timeout_seconds: 10 },
  }));
  fs.writeFileSync(path.join(bin, 'claude'), `#!${process.execPath}
const fs = require('node:fs'), path = require('node:path'), cp = require('node:child_process');
const id = process.env.SANTA_TASK_ID, home = process.env.HOME;
const prompt = fs.readFileSync(0, 'utf8');
const record = { cwd: process.cwd(), prompt, argv: process.argv.slice(2),
  head: cp.execFileSync('git', ['rev-parse', 'HEAD'], {encoding:'utf8'}).trim(),
  branch: cp.spawnSync('git', ['symbolic-ref', '--short', '-q', 'HEAD'], {encoding:'utf8'}).stdout.trim(),
  dirty: fs.readFileSync('unfinished.txt', 'utf8') };
fs.writeFileSync(path.join(home, id + '.capture.json'), JSON.stringify(record));
fs.appendFileSync(path.join(home, 'order'), id + '\\n');
console.log(JSON.stringify({type:'result', subtype:'success', is_error:false, result:'done'}));
`, { mode: 0o755 });
  const env = cleanEnv({ HOME: home, XDG_DATA_HOME: home, CLAUDE_CONFIG_DIR: home,
    SANTACLAUDE_ROOT: dir, SANTA_NO_DELEGATE: '1', PATH: `${bin}:${process.env.PATH}`,
    SANTA_STUDIO_HOST: '127.0.0.1', SANTA_WORKER_MEMORY_PORT: '1', SANTA_SKILL_RESOLVER_PORT: '1',
    CLAUDE_SESSION_ID: '', SANTA_PARENT_SESSION: '' });
  const spec = path.join(dir, 'spec.json');
  const cli = (...args) => {
    const r = spawnSync(process.execPath, [entry, ...args], { cwd: repo, env, encoding: 'utf8', timeout: 30000 });
    assert.ifError(r.error);
    assert.equal(r.signal, null, r.stderr);
    return r.stdout + r.stderr;
  };
  const setSpec = tasks => fs.writeFileSync(spec, JSON.stringify({ name: 'resume-test', mode: 'fast', tasks }));
  const stateDir = path.join(home, '.santaclaude/pipelines');
  const states = () => fs.existsSync(stateDir) ? fs.readdirSync(stateDir).filter(n => n.endsWith('.json'))
    .map(n => JSON.parse(fs.readFileSync(path.join(stateDir, n)))) : [];
  const run = (...args) => cli('run', spec, '--foreground', ...args);
  const leftover = id => {
    const worktree = path.join(repo, '.worktrees', `task_${id}`);
    git(repo, 'worktree', 'add', '-q', '-b', `earlier-${id}`, worktree);
    fs.writeFileSync(path.join(worktree, 'committed.txt'), 'earlier output');
    git(worktree, 'add', 'committed.txt'); git(worktree, 'commit', '-q', '-m', `earlier-${id}-commit`);
    const head = git(worktree, 'rev-parse', 'HEAD');
    fs.writeFileSync(path.join(worktree, 'unfinished.txt'), 'keep this uncommitted work');
    return { worktree, head };
  };
  const previous = (tasks, pid) => {
    fs.mkdirSync(stateDir, { recursive: true });
    const runner_pid = pid ?? spawnSync(process.execPath, ['-e', ''], { env }).pid;
    fs.writeFileSync(path.join(stateDir, 'pipe_previous.json'), JSON.stringify({ pipelineId: 'pipe_previous',
      name: 'previous', cwd: repo, status: 'failed', runner_pid, tasks, updated_at: Date.now() }));
  };
  return { dir, repo, home, spec, env, cli, setSpec, states, run, leftover, previous };
}
// Keep exit codes and await any accidentally accepted detached launch, including on RED.
async function launchAt(f, cwd, ...args) {
  const r = spawnSync(process.execPath, [entry, 'run', ...args],
    { cwd, env: f.env, encoding: 'utf8', timeout: 30000 });
  assert.ifError(r.error);
  assert.equal(r.signal, null);
  r.text = r.stdout + r.stderr;
  const id = r.text.match(/\[(pipe_[a-z0-9]+)\]/)?.[1];
  const pid = Number(r.text.match(/Runner:\s+pid (\d+)/)?.[1]);
  if (pid) {
    f.cli('wait', id, '--interval', '50', '--timeout', '20');
    const end = Date.now() + 10000;
    while (true) {
      try { process.kill(pid, 0); }
      catch (e) { if (e.code === 'ESRCH') break; throw e; }
      assert.ok(Date.now() < end, `owned runner ${pid} did not exit`);
      await new Promise(resolve => setTimeout(resolve, 20));
    }
  }
  r.state = f.states().find(s => s.pipelineId === id);
  return r;
}

const worker = (id, extra = {}) => ({ id, type: 'llm_worker', provider: 'a', model: 'stub', prompt: 'fresh private prompt', ...extra });
const script = (id, command = 'true', extra = {}) => ({ id, type: 'script_only', command, ...extra });

test('R1 cross-repository resume refuses before launch; source subdirectory resumes in place', async t => {
  const f = fixture(t);
  f.setSpec([script('a', 'echo once >> "$HOME/order"; echo output > output; git add output; git -c user.name=Test -c user.email=test@example.invalid commit -qm output'),
    script('b', 'echo old > unfinished.txt; exit 1', { dependsOn: ['a'] })]);
  const first = await launchAt(f, f.repo, f.spec);
  assert.equal(first.state.status, 'failed', first.text);
  const b = path.join(f.repo, '.worktrees/task_b'), a = path.join(f.repo, '.worktrees/task_a');
  const inode = fs.statSync(b).ino, head = git(a, 'rev-parse', 'HEAD');
  const wrong = path.join(f.dir, 'wrong'); fs.mkdirSync(wrong);
  git(wrong, 'init', '-q'); git(wrong, 'commit', '-q', '--allow-empty', '-m', 'other repo');
  f.setSpec([script('a', 'echo BAD >> "$HOME/order"'),
    script('b', 'echo ran >> "$HOME/resumed"; echo resumed >> unfinished.txt', { dependsOn: ['a'] })]);
  const before = f.states().map(s => s.pipelineId).sort();
  const denied = await launchAt(f, wrong, f.spec, '--resume', first.state.pipelineId);
  assert.notEqual(denied.status, 0, denied.text);
  assert.match(denied.text, /resume must be started from the source repository/i);
  assert.ok(denied.text.includes(f.repo) && denied.text.includes(wrong), denied.text);
  assert.deepEqual(f.states().map(s => s.pipelineId).sort(), before);
  assert.ok(!fs.existsSync(path.join(f.home, 'resumed')));
  assert.ok(!fs.existsSync(path.join(wrong, '.worktrees')));
  assert.equal(fs.readFileSync(path.join(b, 'unfinished.txt'), 'utf8'), 'old\n');
  assert.equal(fs.statSync(b).ino, inode);
  assert.equal(git(a, 'rev-parse', 'HEAD'), head);
  const sub = path.join(f.repo, 'sub'); fs.mkdirSync(sub);
  const resumed = await launchAt(f, sub, f.spec, '--resume', first.state.pipelineId);
  assert.equal(resumed.status, 0, resumed.text);
  assert.equal(resumed.state.status, 'completed');
  assert.equal(first.state.repositoryRoot, fs.realpathSync(f.repo));
  assert.equal(resumed.state.repositoryRoot, first.state.repositoryRoot);
  assert.equal(fs.readFileSync(path.join(f.home, 'order'), 'utf8'), 'once\n');
  assert.equal(fs.readFileSync(path.join(b, 'unfinished.txt'), 'utf8'), 'old\nresumed\n');
  assert.equal(fs.statSync(b).ino, inode);
  assert.equal(git(a, 'rev-parse', 'HEAD'), head);
});

test('R1 legacy cwd is canonicalized and missing source repository refuses closed', async t => {
  const f = fixture(t), sub = path.join(f.repo, 'sub'); fs.mkdirSync(sub);
  f.previous([{ id: 'a', status: 'completed' }]);
  f.setSpec([script('a', 'echo BAD > "$HOME/launched"')]);
  const file = path.join(f.home, '.santaclaude/pipelines/pipe_previous.json');
  const previous = JSON.parse(fs.readFileSync(file));
  const wrong = path.join(f.dir, 'wrong'); fs.mkdirSync(wrong);
  git(wrong, 'init', '-q'); git(wrong, 'commit', '-q', '--allow-empty', '-m', 'other');
  for (const cwd of [sub, path.join(f.dir, 'missing'), undefined]) {
    fs.writeFileSync(file, JSON.stringify({ ...previous, cwd }));
    const denied = await launchAt(f, wrong, f.spec, '--resume', 'pipe_previous');
    assert.notEqual(denied.status, 0, denied.text);
    assert.match(denied.text, /source repository/i);
    assert.equal(f.states().length, 1);
    assert.ok(!fs.existsSync(path.join(f.home, 'launched')));
  }
  fs.writeFileSync(file, JSON.stringify({ ...previous, cwd: sub }));
  const accepted = await launchAt(f, sub, f.spec, '--resume', 'pipe_previous');
  assert.equal(accepted.state.status, 'completed', accepted.text);
  assert.ok(!fs.existsSync(path.join(f.home, 'launched')));
});

test('R2 inline-origin pipeline cannot resume through a synthesized spec', async t => {
  const f = fixture(t);
  // The worker stub fails on the missing unfinished.txt, yielding a real failed inline source.
  const first = await launchAt(f, f.repo, '--task', 'intentional inline failure', '--mode', 'fast');
  assert.equal(first.state.status, 'failed', first.text);
  f.setSpec([script(first.state.tasks[0].id, 'echo BAD > "$HOME/launched"')]);
  const denied = await launchAt(f, f.repo, f.spec, '--resume', first.state.pipelineId);
  assert.notEqual(denied.status, 0, denied.text);
  assert.match(denied.text, /cannot resume.*inline-origin/i);
  assert.equal(first.state.launchOrigin, 'inline');
  assert.equal(f.states().length, 1);
  assert.ok(!fs.existsSync(path.join(f.home, 'launched')));
});

test('R3 oversized continuation status degrades visibly without failing the task', t => {
  const f = fixture(t), old = f.leftover('b');
  // Over the planned 16 KiB metadata limit, but below git ownership checks' default buffer.
  for (let i = 0; i < 3000; i++) fs.writeFileSync(path.join(old.worktree, `pending-${i}-${'x'.repeat(48)}`), 'pending');
  assert.ok(Buffer.byteLength(git(old.worktree, 'status', '--short')) > 16 * 1024);
  f.setSpec([worker('b', { continueWorktree: true })]);
  const output = f.run();
  assert.equal(f.states()[0].status, 'completed', output);
  const capture = JSON.parse(fs.readFileSync(path.join(f.home, 'b.capture.json')));
  assert.match(capture.prompt, /git status unavailable:.*(buffer|ENOBUFS|maxBuffer)/i);
  assert.match(output, /continuation metadata.*git status unavailable/i);
  assert.equal(capture.head, old.head);
  assert.equal(capture.dirty, 'keep this uncommitted work');
  assert.equal(fs.readFileSync(path.join(f.home, 'order'), 'utf8'), 'b\n');
});

test('T1 explicit continuation keeps HEAD, branch and dirty file and prepends a private handoff', t => {
  const f = fixture(t), old = f.leftover('b');
  f.setSpec([worker('b', { continueWorktree: true })]);
  const output = f.run();
  assert.equal(f.states()[0].status, 'completed', output);
  const capture = JSON.parse(fs.readFileSync(path.join(f.home, 'b.capture.json')));
  assert.equal(capture.cwd, old.worktree);
  assert.equal(capture.head, old.head);
  assert.equal(capture.branch, 'earlier-b');
  assert.equal(capture.dirty, 'keep this uncommitted work');
  assert.match(capture.prompt, /^Continuing earlier work in this worktree:/);
  assert.match(capture.prompt, /earlier-b-commit/);
  assert.match(capture.prompt, /\?\? unfinished.txt/);
  assert.match(capture.prompt, /fresh private prompt/);
  assert.ok(!capture.argv.join(' ').includes('fresh private prompt'));
  assert.ok(!capture.argv.join(' ').includes('earlier-b-commit'));
  assert.ok(!JSON.stringify(f.states()).includes('fresh private prompt'));
});

test('T2 without opt-in the refusal preserves work and suggests both continuation options', t => {
  const f = fixture(t), old = f.leftover('b');
  f.setSpec([worker('b')]);
  const output = f.run();
  assert.equal(f.states()[0].status, 'failed', output);
  assert.match(output, /still holds unmerged work from an earlier run — merge or remove it, then rerun/);
  assert.match(output, /continueWorktree/);
  assert.match(output, /--resume/);
  assert.equal(git(old.worktree, 'rev-parse', 'HEAD'), old.head);
  assert.equal(fs.readFileSync(path.join(old.worktree, 'unfinished.txt'), 'utf8'), 'keep this uncommitted work');
  assert.ok(!fs.existsSync(path.join(f.home, 'b.capture.json')));
});

test('T3 resume skips completed a, continues b, then runs c and exposes ancestry', t => {
  const f = fixture(t), old = f.leftover('b');
  f.previous([{ id: 'a', status: 'completed', live_log: ['done'] },
    { id: 'b', status: 'failed', live_log: ['old detail', 'Aborted: old runner stopped'] },
    { id: 'c', status: 'failed', live_log: ['upstream failed'] }]);
  const oldLog = path.join(f.home, '.santaclaude/runs/pipe_previous/b.log');
  fs.mkdirSync(path.dirname(oldLog), { recursive: true }); fs.writeFileSync(oldLog, 'DO_NOT_INLINE_OLD_LOG');
  f.setSpec([script('a', 'echo BAD >> "$HOME/order"'), worker('b', { dependsOn: ['a'], continueWorktree: false }),
    script('c', 'echo c >> "$HOME/order"', { dependsOn: ['b'] })]);
  const receipt = f.cli('run', f.spec, '--resume', 'pipe_previous');
  const id = receipt.match(/\[(pipe_[a-z0-9]+)\]/)?.[1];
  assert.ok(id, receipt);
  const waited = f.cli('wait', id, '--interval', '50', '--timeout', '20');
  const state = f.states().find(s => s.pipelineId === id);
  assert.equal(state.status, 'completed', waited);
  assert.equal(state.resumedFrom, 'pipe_previous');
  assert.notEqual(id, 'pipe_previous');
  assert.match(receipt, /Resumed from: pipe_previous/);
  assert.match(f.cli('status'), /Resumed from: pipe_previous/);
  assert.deepEqual(state.tasks.map(t => t.status), ['completed', 'completed', 'completed']);
  assert.deepEqual(state.tasks[0].live_log, ['✅ completed in pipe_previous']);
  assert.equal(fs.readFileSync(path.join(f.home, 'order'), 'utf8'), 'b\nc\n');
  const capture = JSON.parse(fs.readFileSync(path.join(f.home, 'b.capture.json')));
  assert.equal(capture.head, old.head);
  assert.match(capture.prompt, /^Continuing earlier work in this worktree:/);
  assert.match(capture.prompt, /failed.*Aborted: old runner stopped/);
  assert.ok(capture.prompt.includes(oldLog));
  assert.ok(!capture.prompt.includes('DO_NOT_INLINE_OLD_LOG'));
  assert.match(capture.prompt, /fresh private prompt/);
});

test('T4 resume refuses a live previous runner before launching tasks', async t => {
  const f = fixture(t);
  const child = spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)'], { stdio: 'ignore' });
  const closed = new Promise(resolve => child.once('close', resolve));
  try {
    f.previous([{ id: 'a', status: 'completed' }], child.pid);
    f.setSpec([script('a')]);
    assert.match(f.run('--resume', 'pipe_previous'), /runner.*still alive/i);
    assert.equal(f.states().length, 1);
  } finally { child.kill('SIGTERM'); await closed; }
});

test('T4 resume refuses missing previous state', t => {
  const f = fixture(t); f.setSpec([script('a')]);
  assert.match(f.run('--resume', 'pipe_missing'), /cannot resume.*pipe_missing.*(missing|ENOENT)/i);
  assert.equal(f.states().length, 0);
});

test('T4 resume requires exactly the previous task ids', t => {
  const f = fixture(t); f.previous([{ id: 'a', status: 'completed' }, { id: 'b', status: 'failed' }]);
  f.setSpec([script('a'), script('c')]);
  assert.match(f.run('--resume', 'pipe_previous'), /task ids.*match/i);
  assert.equal(f.states().length, 1);
});

test('T4 resume rejects inline task even with a valid previous state', t => {
  const f = fixture(t); f.previous([{ id: 'a', status: 'completed' }]);
  assert.match(f.cli('run', '--task', 'inline', '--resume', 'pipe_previous', '--foreground'), /--resume.*--task/);
  assert.equal(f.states().length, 1);
});

test('T5 continueWorktree must be boolean at launch', t => {
  const f = fixture(t);
  for (const value of ['true', 1, null, [], {}]) {
    f.setSpec([script('a', 'true', { continueWorktree: value })]);
    assert.match(f.run(), /invalid continueWorktree.*boolean/);
    assert.equal(f.states().length, 0);
  }
});

for (const kind of ['empty directory', 'nonempty directory', 'unrelated git repo']) {
  test(`continuation refuses a foreign ${kind} without changing it`, t => {
    const f = fixture(t), dir = path.join(f.repo, '.worktrees/task_b');
    fs.mkdirSync(dir, { recursive: true });
    if (kind !== 'empty directory') fs.writeFileSync(path.join(dir, 'keep'), 'untouched');
    if (kind === 'unrelated git repo') {
      git(dir, 'init', '-q'); git(dir, 'add', 'keep'); git(dir, 'commit', '-q', '-m', 'foreign');
    }
    f.setSpec([script('b', 'echo BAD > keep', { continueWorktree: true })]);
    assert.match(f.run(), /exists and is not a git worktree/);
    assert.equal(f.states()[0].status, 'failed');
    if (kind !== 'empty directory') assert.equal(fs.readFileSync(path.join(dir, 'keep'), 'utf8'), 'untouched');
    else assert.deepEqual(fs.readdirSync(dir), []);
  });
}

test('continuation reuses a clean branch as-is even after main advances', t => {
  const f = fixture(t), old = f.leftover('b');
  git(old.worktree, 'add', 'unfinished.txt'); git(old.worktree, 'commit', '-q', '-m', 'finish earlier work');
  const head = git(old.worktree, 'rev-parse', 'HEAD');
  git(f.repo, 'commit', '-q', '--allow-empty', '-m', 'advance main');
  f.setSpec([worker('b', { continueWorktree: true })]);
  assert.match(f.run(), /all tasks passed/);
  const capture = JSON.parse(fs.readFileSync(path.join(f.home, 'b.capture.json')));
  assert.equal(capture.head, head);
  assert.equal(capture.branch, 'earlier-b');
  assert.match(capture.prompt, /^Continuing earlier work in this worktree:/);
});

test('continuation retains an unreachable detached commit', t => {
  const f = fixture(t), old = f.leftover('b');
  git(old.worktree, 'checkout', '--detach'); git(f.repo, 'branch', '-D', 'earlier-b');
  f.setSpec([worker('b', { continueWorktree: true })]);
  assert.match(f.run(), /all tasks passed/);
  const capture = JSON.parse(fs.readFileSync(path.join(f.home, 'b.capture.json')));
  assert.equal(capture.head, old.head); assert.equal(capture.branch, '');
  assert.equal(capture.dirty, 'keep this uncommitted work');
  assert.match(capture.prompt, /earlier-b-commit/);
});

test('continuation creates absent worktrees normally and scripts get the same reuse', t => {
  const f = fixture(t);
  f.setSpec([script('b', 'echo started > unfinished.txt; pwd >> "$HOME/order"', { continueWorktree: true })]);
  assert.match(f.run(), /all tasks passed/);
  const dir = path.join(f.repo, '.worktrees/task_b');
  const inode = fs.statSync(dir).ino;
  f.setSpec([script('b', 'test -f unfinished.txt && echo continued >> unfinished.txt', { continueWorktree: true })]);
  assert.match(f.run(), /all tasks passed/);
  assert.equal(fs.statSync(dir).ino, inode);
  assert.equal(fs.readFileSync(path.join(dir, 'unfinished.txt'), 'utf8'), 'started\ncontinued\n');
});

test('handoff is bounded to 60 lines and 15 commits with a long previous outcome', t => {
  const f = fixture(t), old = f.leftover('b');
  for (let i = 0; i < 18; i++) git(old.worktree, 'commit', '-q', '--allow-empty', '-m', `round-${i}`);
  for (let i = 0; i < 90; i++) fs.writeFileSync(path.join(old.worktree, `untracked-${i}`), 'pending');
  f.previous([{ id: 'b', status: 'failed', live_log: ['x'.repeat(10000)] }]);
  f.setSpec([worker('b')]);
  assert.match(f.run('--resume', 'pipe_previous'), /all tasks passed/);
  const capture = JSON.parse(fs.readFileSync(path.join(f.home, 'b.capture.json')));
  const note = capture.prompt.split('\n\nfresh private prompt')[0];
  assert.ok(note.split('\n').length <= 60, note);
  assert.ok(note.length < 10000);
  assert.equal((note.match(/\bround-\d+/g) || []).length, 15);
  assert.doesNotMatch(note, /untracked-/);
  assert.equal(capture.prompt.match(/Worktree git status/g)?.length, 1);
  assert.equal(capture.prompt.match(/^\?\? /gm)?.length, 30);
  assert.match(capture.prompt, /remaining worktree metadata omitted/);
  assert.match(note, /Previous outcome: failed/);
  assert.match(note, /Previous task log: .*pipe_previous\/b.log/);
});

test('detached resume can consume an existing previous state older than the pruning TTL', t => {
  const f = fixture(t); f.previous([{ id: 'a', status: 'completed' }]);
  const previous = path.join(f.home, '.santaclaude/pipelines/pipe_previous.json');
  const old = new Date(Date.now() - 25 * 3600_000); fs.utimesSync(previous, old, old);
  f.setSpec([script('a', 'echo BAD >> "$HOME/order"')]);
  const receipt = f.cli('run', f.spec, '--resume', 'pipe_previous');
  const id = receipt.match(/\[(pipe_[a-z0-9]+)\]/)?.[1];
  assert.ok(id, receipt);
  const waited = f.cli('wait', id, '--interval', '50', '--timeout', '5');
  assert.equal(f.states().find(s => s.pipelineId === id).status, 'completed', waited);
  assert.ok(!fs.existsSync(path.join(f.home, 'order')));
});

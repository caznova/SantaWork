// A pipeline launched below the checkout root (or from a linked worktree) must create tasks in the main repo.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFileSync, spawnSync } = require('node:child_process');
const { cleanEnv } = require('./helpers/env');

const DIST = path.join(__dirname, '..', 'mods/claude-mod', 'dist');
const { SupervisorBridge } = require(path.join(DIST, 'supervisor', 'supervisorBridge.js'));
const { DAGPipelineRunner } = require(path.join(DIST, 'supervisor', 'dagRunner.js'));
const git = (cwd, ...args) => execFileSync('git', ['-c', 'user.name=test', '-c', 'user.email=test@example.invalid', ...args], { cwd, encoding: 'utf8' }).trim();

function fixture(t) {
  const root = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'swarm-root-')));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  git(root, 'init', '-q');
  git(root, 'commit', '-q', '--allow-empty', '-m', 'initial');
  const nested = path.join(root, 'nested');
  fs.mkdirSync(nested);
  const linked = path.join(root, '.worktrees', 'launch');
  git(root, 'worktree', 'add', '-q', '--detach', linked, 'HEAD');
  const linkedNested = path.join(linked, 'nested');
  fs.mkdirSync(linkedNested);
  return { root, nested, linkedNested };
}

for (const from of ['nested', 'linkedNested']) {
  test(`createInstantWorktree from ${from} uses the main repo root`, async t => {
    const dirs = fixture(t);
    const bridge = new SupervisorBridge();
    const expected = path.join(dirs.root, '.worktrees', `task_bridge_${from}`);
    const actual = await bridge.createInstantWorktree(`bridge_${from}`, dirs[from]);
    assert.equal(actual, expected);
    assert.equal(git(actual, 'rev-parse', '--show-toplevel'), expected);
    await bridge.removeWorktree(actual, dirs[from]);
  });

  test(`createInstantWorktree from ${from} reuses only clean task paths`, async t => {
    const dirs = fixture(t);
    const bridge = new SupervisorBridge();
    const expected = path.join(dirs.root, '.worktrees', `task_reuse_${from}`);
    assert.equal(await bridge.createInstantWorktree(`reuse_${from}`, dirs[from]), expected);
    assert.equal(await bridge.createInstantWorktree(`reuse_${from}`, dirs[from]), expected);
    fs.writeFileSync(path.join(expected, 'unsaved.txt'), 'do not remove');
    await assert.rejects(() => bridge.createInstantWorktree(`reuse_${from}`, dirs[from]), /still holds unmerged work/);
    assert.equal(fs.readFileSync(path.join(expected, 'unsaved.txt'), 'utf8'), 'do not remove');
  });

  test(`DAG runner from ${from} assigns workers the main repo task worktree`, async t => {
    const dirs = fixture(t);
    const bridge = new SupervisorBridge();
    bridge.sendMacNotification = () => {};
    const runner = new DAGPipelineRunner(bridge);
    const task = { id: `runner_${from}`, title: 'test', type: 'script_only', command: 'pwd',
      scope: [], dependsOn: [], status: 'pending', liveLog: [] };
    const pipeline = { pipelineId: `root_${from}`, name: 'test', status: 'idle', mode: 'normal',
      activeModelPool: [], roundRobinIndex: 0, tasks: [task] };
    const expected = path.join(dirs.root, '.worktrees', `task_runner_${from}`);
    assert.equal(await runner.executePipeline(pipeline, dirs[from]), true);
    assert.equal(task.worktreeDir, expected);
    assert.ok(task.liveLog.join('').includes(expected), 'script ran in the task worktree');
    assert.equal(fs.existsSync(expected), false, 'clean task worktree was released');
  });
}

test('a non-git directory still runs workers in that directory without creating a worktree', async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'swarm-nongit-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const bridge = new SupervisorBridge();
  bridge.sendMacNotification = () => {};
  const task = { id: 'nongit', title: 'test', type: 'script_only', command: 'pwd',
    scope: [], dependsOn: [], status: 'pending', liveLog: [] };
  const pipeline = { pipelineId: 'nongit', name: 'test', status: 'idle', mode: 'normal',
    activeModelPool: [], roundRobinIndex: 0, tasks: [task] };
  assert.equal(await new DAGPipelineRunner(bridge).executePipeline(pipeline, dir), true);
  assert.equal(task.worktreeDir, dir);
  assert.match(task.liveLog.join(''), /Not a git repository/);
  assert.equal(fs.existsSync(path.join(dir, '.worktrees')), false);
});

for (const from of ['nested', 'linkedNested']) {
  test(`CLI run from ${from} persists the main repo cwd and task worktree`, t => {
    const dirs = fixture(t);
    const home = fs.mkdtempSync(path.join(os.tmpdir(), 'swarm-root-home-'));
    t.after(() => fs.rmSync(home, { recursive: true, force: true }));
    const configRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'swarm-root-config-'));
    t.after(() => fs.rmSync(configRoot, { recursive: true, force: true }));
    fs.mkdirSync(path.join(configRoot, 'config'));
    fs.writeFileSync(path.join(configRoot, 'config', 'santaclaude.json'), JSON.stringify({
      shared_pool: { rotation: [{ provider: 'muse', model: 'test', weight: 1 }] },
    }));
    const spec = path.join(dirs.root, 'spec.json');
    fs.writeFileSync(spec, JSON.stringify({ tasks: [
      { id: 'cli', type: 'script_only', command: 'pwd' },
      { id: 'blocked', type: 'script_only', command: 'true', dependsOn: ['missing'] },
    ] }));
    // --foreground: these tests assert the blocking contract (final dashboard + final state file), not the launch receipt
    const result = spawnSync(process.execPath, [path.join(DIST, 'index.js'), 'run', spec, '--foreground'], {
      cwd: dirs[from], encoding: 'utf8', timeout: 30000,
      env: cleanEnv({ HOME: home, SANTACLAUDE_ROOT: configRoot, SANTA_NO_DELEGATE: '1' }),
    });
    assert.equal(result.status, 0, result.stderr);
    assert.match(result.stdout, /some tasks failed/, result.stdout);
    const files = fs.readdirSync(path.join(home, '.santaclaude', 'pipelines'));
    assert.equal(files.length, 1);
    const state = JSON.parse(fs.readFileSync(path.join(home, '.santaclaude', 'pipelines', files[0]), 'utf8'));
    assert.equal(state.cwd, dirs.root);
    assert.equal(state.tasks[0].worktree, path.join(dirs.root, '.worktrees', 'task_cli'));
    assert.equal(state.tasks[1].worktree, dirs.root, 'unstarted tasks fall back to the main repo root');
  });
}

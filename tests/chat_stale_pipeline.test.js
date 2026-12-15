// RCA coverage: a stale other-project pipeline is not a fresh chat's dispatch input.
// Both paths passed before this test was added; do not mistake a state-file listing for a launch.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawnSync } = require('node:child_process');
const { cleanEnv } = require('./helpers/env');

const INDEX = path.join(__dirname, '..', 'mods/claude-mod', 'dist', 'index.js');

test('fresh DemoApp prompt and foreground run ignore another project’s stale pipeline', t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'chat-stale-pipeline-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const home = path.join(dir, 'home');
  const cwd = path.join(home, 'projects', 'DemoApp');
  const root = path.join(dir, 'santa-config');
  const states = path.join(home, '.santaclaude', 'pipelines');
  for (const p of [cwd, states, path.join(root, 'config')]) fs.mkdirSync(p, { recursive: true });
  fs.writeFileSync(path.join(root, 'config', 'santaclaude.json'), JSON.stringify({
    shared_pool: { rotation: [{ provider: 'muse', model: 'fixture-only', weight: 1 }] },
  }));
  const env = cleanEnv({ HOME: home, SANTACLAUDE_ROOT: root, SANTA_STUDIO_HOST: '127.0.0.1',
    SANTA_WORKER_MEMORY_PORT: '1', SANTA_SKILL_RESOLVER_PORT: '1', SANTA_DASHBOARD_PORT: '1',
    SANTA_NO_DELEGATE: '1', CLAUDE_CODE_SESSION_ID: 'fresh-demoapp-session',
    GIT_CONFIG_GLOBAL: os.devNull, GIT_CONFIG_NOSYSTEM: '1' });
  const git = spawnSync('git', ['init', '-q', cwd], { env, encoding: 'utf8' });
  assert.equal(git.status, 0, git.stderr);
  const seed = spawnSync('git', ['-C', cwd, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
    '-c', 'commit.gpgsign=false', 'commit', '--allow-empty', '-qm', 'fixture'], { env, encoding: 'utf8' });
  assert.equal(seed.status, 0, seed.stderr);
  const stale = { pipelineId: 'pipe_stale_other_project', name: 'chat-attachments', status: 'running',
    cwd: path.join(home, 'projects', 'SantaClaude'), session_id: 'old-santa-session', runner_pid: process.pid,
    updated_at: Date.now() - 11 * 86400000,
    tasks: [{ id: 'old-task', title: 'prior chat-attachments work', status: 'running', type: 'llm_worker' }] };
  const staleFile = path.join(states, `${stale.pipelineId}.json`);
  const pointer = path.join(home, '.santaclaude', 'active_pipeline.json');
  const original = JSON.stringify(stale);
  for (const p of [staleFile, pointer]) {
    fs.writeFileSync(p, original);
    fs.utimesSync(p, new Date(stale.updated_at), new Date(stale.updated_at));
  }
  // A live fixture PID makes even the conservative stale-file pruner retain this recoverable record.
  const mtime = fs.statSync(staleFile).mtimeMs;
  const cli = (args, input) => {
    const r = spawnSync(process.execPath, [INDEX, ...args], { cwd, env, input, encoding: 'utf8', timeout: 20000 });
    assert.equal(r.status, 0, `${r.error || ''}\n${r.stdout}\n${r.stderr}`);
    assert.doesNotMatch(r.stdout, /pipe_stale_other_project|chat-attachments|old-santa-session/);
    return r.stdout;
  };
  cli(['prompt-submit'], JSON.stringify({ cwd, session_id: 'fresh-demoapp-session',
    prompt: 'Create a new docs-only DemoApp test inventory; do not reuse any previous work.' }));
  assert.equal(fs.readFileSync(pointer, 'utf8'), original, 'prompt hook never rewrites the global mirror');
  const spec = path.join(dir, 'demoapp.json');
  const output = path.join(cwd, '.worktrees', 'task_demoapp-docs', 'inventory.txt');
  fs.writeFileSync(spec, JSON.stringify({ name: 'new-demoapp-docs', tasks: [{ id: 'demoapp-docs', type: 'script_only',
    command: 'printf "fresh DemoApp task\\n" > inventory.txt' }] }));
  assert.match(cli(['run', spec, '--foreground']), /all tasks passed/);
  const docs = fs.readdirSync(states).filter(f => f !== `${stale.pipelineId}.json`)
    .map(f => JSON.parse(fs.readFileSync(path.join(states, f), 'utf8')));
  assert.equal(docs.length, 1, 'fresh run creates exactly one new pipeline');
  assert.equal(docs[0].cwd, fs.realpathSync(cwd));
  assert.equal(docs[0].session_id, 'fresh-demoapp-session');
  assert.equal(docs[0].status, 'completed');
  assert.deepEqual(docs[0].tasks.map(task => task.id), ['demoapp-docs']);
  assert.equal(fs.readFileSync(output, 'utf8'), 'fresh DemoApp task\n');
  assert.equal(fs.readFileSync(staleFile, 'utf8'), original, 'other project state remains recoverable');
  assert.equal(fs.statSync(staleFile).mtimeMs, mtime);
});

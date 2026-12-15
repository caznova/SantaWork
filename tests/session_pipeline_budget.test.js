// MF-SF46-1: count the entire block emitted by the real built session-start CLI.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawnSync } = require('node:child_process');
const { cleanEnv } = require('./helpers/env');
const dist = process.env.SF46_DIST_DIR || path.resolve(__dirname, '../mods/claude-mod/dist');
const root = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'sf46-budget-')));
const home = path.join(root, 'home'), repo = path.join(root, 'repo');
const states = path.join(home, '.santaclaude/pipelines');
fs.mkdirSync(path.join(repo, '.git'), { recursive: true });
const env = cleanEnv({ HOME: home, CLAUDE_CONFIG_DIR: path.join(home, '.claude'),
  SANTACLAUDE_ROOT: root, SANTA_NO_DELEGATE: '1', SANTA_STUDIO_HOST: '127.0.0.1',
  SANTA_DASHBOARD_PORT: '1', SANTA_WORKER_MEMORY_PORT: '1', SANTA_SKILL_RESOLVER_PORT: '1' });
function fixture(running, finished) {
  fs.rmSync(states, { recursive: true, force: true });
  fs.mkdirSync(states, { recursive: true });
  for (const [status, count] of [['running', running], ['failed', finished]]) {
    for (let i = 0; i < count; i++) {
      const id = `${status}${i}`;
      fs.writeFileSync(path.join(states, `${id}.json`), JSON.stringify({ pipelineId: id, name: id,
        status, repositoryRoot: repo, cwd: repo, runner_pid: process.pid,
        // Finished rows are newer, so priority must not be accidental timestamp ordering.
        updated_at: 1000000 + (status === 'failed' ? 10000 : 0) + i, tasks: [{ id: 'work', status }] }));
    }
  }
}
function report() {
  const r = spawnSync(process.execPath, [path.join(dist, 'index.js'), 'session-start'], {
    cwd: repo, env, input: JSON.stringify({ cwd: repo }), encoding: 'utf8', timeout: 10000,
  });
  assert.ifError(r.error);
  assert.equal(r.status, 0, r.stderr);
  const start = r.stdout.indexOf('--- [SantaClaude Pipeline follow-up] ---');
  return start < 0 ? [] : r.stdout.slice(start).trimEnd().split('\n');
}
function check(lines, running, finished) {
  const entries = lines.filter(line => line.includes(', wait '));
  console.log(`BUDGET running=${running} finished=${finished} entries=${entries.length} block_lines=${lines.length}`);
  assert.ok(lines.length <= 10, `whole block has ${lines.length} lines (maximum 10)`);
  const expected = [
    ...Array.from({ length: running }, (_, i) => `running${running - i - 1}`),
    ...Array.from({ length: finished }, (_, i) => `failed${finished - i - 1}`),
  ];
  assert.deepEqual(entries.map(line => line.match(/, wait (\S+)$/)[1]), expected.slice(0, entries.length),
    'running first, then unreported finished newest first, each with its wait command');
  assert.equal(entries.length, Math.min(8, expected.length));
  const omitted = expected.length - entries.length;
  if (omitted) assert.match(lines.at(-1), new RegExp(`\\b${omitted} pipelines omitted; run status --all$`));
  else assert.doesNotMatch(lines.join('\n'), /omitted|status --all/);
  assert.equal(fs.readdirSync(states).filter(name => name.endsWith('.reported')).length, 0);
}

test('MF-SF46-1: ten failed plus ten running fit the whole CLI block budget', () => {
  fixture(10, 10);
  check(report(), 10, 10);
});

test('MF-SF46-1: 2000 terminal states fit the whole CLI block budget', () => {
  fixture(0, 2000);
  check(report(), 0, 2000);
});

test('MF-SF46-1: under/exact/over budget mixes preserve priority and exact omission counts', () => {
  for (const [running, finished] of [[0, 0], [0, 1], [1, 0], [2, 3], [2, 6], [2, 7], [8, 1], [9, 0]]) {
    fixture(running, finished);
    check(report(), running, finished);
  }
});

test.after(() => fs.rmSync(root, { recursive: true, force: true }));

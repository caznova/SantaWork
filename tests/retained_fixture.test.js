const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs'), os = require('node:os'), path = require('node:path');
const { spawnSync } = require('node:child_process');
const { cleanEnv } = require('./helpers/env');

for (const mode of ['success', 'shared-success', 'failure', 'async-failure', 'timeout', 'cancel', 'keep', 'shared-keep']) test(`fixture retention: ${mode}`, t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'retention-check-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const fixture = path.join(dir, 'fixture'), home = path.join(fixture, 'home');
  fs.mkdirSync(path.join(home, '.santaclaude/pipelines'), { recursive: true });
  const log = path.join(home, 'task.log');
  const fails = ['failure', 'async-failure', 'timeout', 'cancel'].includes(mode);
  const keep = mode.endsWith('keep'), shared = mode.startsWith('shared-');
  fs.writeFileSync(log, 'retained task log\n');
  fs.writeFileSync(path.join(home, '.santaclaude/pipelines/pipe_check.json'), JSON.stringify({
    status: fails ? 'failed' : 'completed', tasks: [{ id: 'fixture-task', status: fails ? 'failed' : 'completed', log_file: log }],
  }));
  const childFile = path.join(dir, 'check.cjs');
  fs.writeFileSync(childFile, `const { test, retainFixture } = require(${JSON.stringify(require.resolve('./helpers/retained_fixture'))});
    const controller = new AbortController();
    test('child', { timeout: 200, signal: controller.signal }, ${['async-failure', 'timeout', 'cancel'].includes(mode) ? 'async' : ''} t => {
      const cleanup = retainFixture(t, ${JSON.stringify(fixture)});
      ${shared ? '// Shared Jev-style fixture: deliberately no per-test teardown.' : 't.after(cleanup);'}
      ${mode === 'failure' ? "throw new Error('original assertion');" : ''}
      ${mode === 'async-failure' ? "await Promise.resolve(); throw new Error('original assertion');" : ''}
      ${['timeout', 'cancel'].includes(mode) ? `const handle = setInterval(() => {}, 1000);
        t.after(() => clearInterval(handle));
        ${mode === 'cancel' ? 'controller.abort();' : ''}
        await new Promise(() => {});` : ''}
    });`);
  const env = cleanEnv({ HOME: dir, ...(keep ? { SANTA_TEST_KEEP: '1' } : {}) });
  delete env.NODE_TEST_CONTEXT;
  const result = spawnSync(process.execPath, ['--test', childFile], {
    env, encoding: 'utf8', timeout: 10000,
  });
  const output = result.stdout + result.stderr;
  assert.equal(result.error, undefined, output);
  assert.equal(result.status, fails ? 1 : 0, output);
  assert.equal(fs.existsSync(fixture), shared || fails || keep);
  const snapshots = fs.existsSync(fixture) ? fs.readdirSync(fixture).filter(name => name.startsWith('retained-')) : [];
  if (fails || keep) {
    for (const text of ['Retained fixture:', fixture, 'Pipeline state', 'fixture-task', 'retained task log']) assert.ok(output.includes(text), text);
    assert.equal(snapshots.length, 1, output);
    const evidence = fs.readFileSync(path.join(fixture, snapshots[0]), 'utf8');
    assert.ok(evidence.includes('retained task log'), evidence);
    if (mode.includes('failure')) assert.ok(output.includes('original assertion'), output);
    if (mode === 'timeout') assert.ok(output.includes('test timed out after 200ms'), output);
    if (mode === 'cancel') assert.ok(output.includes('AbortError: This operation was aborted'), output);
  } else {
    // Checking a shared directory catches writes that a success teardown would hide.
    assert.deepEqual(snapshots, [], output);
    assert.ok(!output.includes('Retained fixture:'), output);
    assert.ok(!output.includes('retained task log'), output);
  }
});

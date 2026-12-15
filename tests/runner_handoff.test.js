const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { randomUUID } = require('node:crypto');
const { spawnSync } = require('node:child_process');
const { fixture, launch, cleanup, until, alive, entry } = require('./helpers/runner_handoff');

for (const [label, action, blockMs, reason] of [
  ['A child SIGTERM before consumption', 'term', 0, /runner exited before reading its input.*SIGTERM/],
  ['B child exceeds handoff timeout', '', 3500, /runner did not read its input within 1\.5s/],
]) {
  test(label, { timeout: 30000 }, async () => {
    const f = fixture(action, blockMs), l = launch(f);
    try {
      const result = await l.closed;
      assert.doesNotMatch(result.output, /Swarm launched in the background/, 'must not issue a success receipt');
      assert.match(result.output, reason);
      assert.match(result.output, /Log:.*\.log/);
      assert.deepEqual(f.files(), [], 'launcher must remove unconsumed handoff');
      const state = f.states()[0];
      assert.equal(state.status, 'failed');
      assert.match(JSON.stringify(state.tasks), reason);
      await until(() => fs.existsSync(f.ready), 'child preload did not start');
      const { pid } = JSON.parse(fs.readFileSync(f.ready));
      await until(() => !alive(pid), 'child did not exit after waking');
      assert.equal(fs.existsSync(f.worker), false, 'worker must never run');
      if (blockMs) {
        assert.notEqual(Number(fs.readFileSync(f.exit, 'utf8')), 0, 'missing handoff must exit nonzero');
        assert.match(fs.readFileSync(path.join(f.home, '.santaclaude/runs', `${state.pipelineId}.log`), 'utf8'), /runner input unavailable/);
        assert.equal(f.states()[0].status, 'failed');
      }
    } finally { await cleanup(f, l); }
  });
}

test('C launcher SIGTERM during consumption wait removes handoff synchronously', { timeout: 30000 }, async () => {
  const f = fixture('', 3500), l = launch(f);
  try {
    await until(() => fs.existsSync(f.ready), 'child preload did not start');
    const { pid } = JSON.parse(fs.readFileSync(f.ready));
    l.child.kill('SIGTERM');
    await l.closed;
    assert.deepEqual(f.files(), [], 'launcher signal must remove handoff before exit');
    await until(() => !alive(pid), 'child did not exit after waking');
    assert.notEqual(Number(fs.readFileSync(f.exit, 'utf8')), 0);
    assert.equal(fs.existsSync(f.worker), false);
    const state = f.states()[0];
    assert.equal(state.status, 'failed');
    assert.match(JSON.stringify(state.tasks), /runner input unavailable/);
    assert.match(fs.readFileSync(path.join(f.home, '.santaclaude/runs', `${state.pipelineId}.log`), 'utf8'), /runner input unavailable/);
  } finally { await cleanup(f, l); }
});

test('D receipt PID SIGTERM leaves no private input in five launches', { timeout: 30000 }, async () => {
  // Same launch/receipt/signal sequence as the independent review, no preload or startup delay.
  const f = fixture();
  delete f.env.NODE_OPTIONS;
  let leaks = 0;
  try {
    for (let i = 0; i < 5; i++) {
      const prompt = `Private launch-shutdown fixture ${randomUUID()}`;
      const r = spawnSync(process.execPath, [entry, 'run', '--task', prompt, '--mode', 'fast'],
        { cwd: f.dir, env: f.env, encoding: 'utf8', timeout: 15000 });
      assert.equal(r.status, 0, r.stderr);
      const pid = Number(r.stdout.match(/Runner:\s+pid (\d+)/)?.[1]);
      assert.ok(pid, r.stdout);
      try { process.kill(pid, 'SIGTERM'); } catch (e) { if (e.code !== 'ESRCH') throw e; }
      await until(() => !alive(pid), 'receipt runner did not exit');
      const remaining = f.files();
      if (remaining.length) leaks++;
      console.log(`receipt iteration=${i + 1} handoffs=${remaining.length}`);
      for (const name of remaining) fs.unlinkSync(path.join(f.inputDir, name));
    }
    assert.equal(leaks, 0, `private handoff leaks=${leaks}/5`);
  } finally { await cleanup(f); }
});

test('E runner startup sweeps only exact UUID regular handoffs older than ten minutes', { timeout: 30000 }, async () => {
  const f = fixture();
  fs.mkdirSync(f.inputDir, { recursive: true });
  const old = `${randomUUID()}.json`, recent = `${randomUUID()}.json`, link = `${randomUUID()}.json`;
  const keep = [recent, 'unrelated.json', `${'a'.repeat(36)}.json`, `${randomUUID()}.txt`];
  const age = (name, minutes) => fs.utimesSync(path.join(f.inputDir, name), new Date(Date.now() - minutes * 60000), new Date(Date.now() - minutes * 60000));
  for (const name of [old, ...keep]) { fs.writeFileSync(path.join(f.inputDir, name), '{}'); age(name, name === recent ? 9 : 11); }
  fs.symlinkSync(path.join(f.inputDir, 'unrelated.json'), path.join(f.inputDir, link));
  const directory = `${randomUUID()}.json`; fs.mkdirSync(path.join(f.inputDir, directory)); age(directory, 11);
  const spec = path.join(f.dir, 'spec.json');
  fs.writeFileSync(spec, JSON.stringify({ tasks: [{ id: 'script', type: 'script_only', command: 'true' }] }));
  const l = launch(f, [spec, '--foreground', '--mode', 'fast']);
  try {
    const r = await l.closed;
    assert.equal(r.code, 0, r.output);
    assert.equal(fs.existsSync(path.join(f.inputDir, old)), false, 'stale handoff remains');
    assert.deepEqual(f.files().sort(), [...keep, link, directory].sort());
    assert.ok(fs.lstatSync(path.join(f.inputDir, link)).isSymbolicLink());
    assert.match(r.output, /removed 1 stale runner input file\(s\)/);
    assert.equal(fs.existsSync(f.ready), false, 'spec-file run must not use a handoff');
  } finally { await cleanup(f, l); }
});

test('writeRunnerInput removes a partial file after write failure', () => {
  const f = fixture();
  const modulePath = path.resolve(__dirname, '../mods/claude-mod/dist/supervisor/runnerInput.js');
  try {
    const r = spawnSync(process.execPath, ['-e', `
      const fs = require('fs'), assert = require('assert/strict');
      const original = fs.writeFileSync;
      fs.writeFileSync = (file, data, options) => {
        original(file, 'partial', options);
        throw Object.assign(new Error('fixture disk full'), {code:'ENOSPC'});
      };
      const {writeRunnerInput} = require(${JSON.stringify(modulePath)});
      assert.throws(() => writeRunnerInput({args:[],tasks:[]}), /fixture disk full/);
      assert.deepEqual(fs.readdirSync(${JSON.stringify(f.inputDir)}), [], 'partial input survives failed write');
    `], { cwd: f.dir, env: f.env, encoding: 'utf8' });
    assert.equal(r.status, 0, r.stderr);
  } finally { fs.rmSync(f.dir, { recursive: true, force: true }); }
});

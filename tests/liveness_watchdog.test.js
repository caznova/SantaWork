// Regressions in how the swarm decides a worker is hung (mods/claude-mod/dist, real watchdog against real processes):
//  - CPU burned while output was quiet was ignored until the deadline; only the last 2s sample counted, so a worker
//    that had just finished a build was killed `timeout` after its last OUTPUT instead of its last ACTIVITY
//  - a subprocess finishing (tool call done) made the tree's CPU total go down, which never counted as activity
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');
const { spawn } = require('child_process');

const { ProcessLivenessWatchdog, DEFAULT_IDLE_TIMEOUT_SECONDS } = require(path.join(__dirname, '..', 'mods/claude-mod', 'dist', 'supervisor', 'livenessWatchdog.js'));

const wait = ms => new Promise(r => setTimeout(r, ms));

test('default idle timeout and engine policy are capped at 20 minutes', () => {
  assert.strictEqual(DEFAULT_IDLE_TIMEOUT_SECONDS, 1200);
  const configPath = path.join(__dirname, '..', 'config', 'santaclaude-example.json');
  const config = JSON.parse(fs.readFileSync(configPath, 'utf8'));
  assert.ok(config.engine_policy.step_timeout_seconds <= 1200);
});
const run = (cmd, args) => {
  const c = spawn(cmd, args, { stdio: 'ignore', detached: true });
  return { pid: c.pid, kill: () => { try { process.kill(-c.pid, 'SIGKILL'); } catch {} } };
};

test('stall timer runs from the last CPU burst, not from the last output', async () => {
  // busy for 1.5s, then silent and idle; no output at all
  const w = run(process.execPath, ['-e', 'const t=Date.now(); while (Date.now()-t<1500); setTimeout(()=>{}, 60000)']);
  try {
    const dog = new ProcessLivenessWatchdog(w.pid, 3);
    await wait(2000);
    assert.strictEqual(dog.checkLiveness().stalled, false);
    await wait(2000); // 4s since output, ~2s since the burst was seen
    const mid = dog.checkLiveness();
    assert.strictEqual(mid.stalled, false, `killed too early: ${mid.reason}`);
    await wait(2500);
    const end = dog.checkLiveness();
    assert.strictEqual(end.stalled, true, `idle process never declared hung: ${end.reason}`);
  } finally { w.kill(); }
});

test('a subprocess finishing counts as activity even though tree CPU goes down', async () => {
  const w = run('/bin/sh', ['-c', 'sleep 2.5; sleep 60; true']);
  try {
    const dog = new ProcessLivenessWatchdog(w.pid, 3);
    await wait(2000);
    assert.strictEqual(dog.checkLiveness().stalled, false);
    await wait(2000); // first sleep exited at 2.5s
    const s = dog.checkLiveness();
    assert.strictEqual(s.stalled, false, `killed despite subprocess change: ${s.reason}`);
    assert.match(s.reason, /tree changed/);
  } finally { w.kill(); }
});

test('a silent busy process is never declared hung', async () => {
  const w = run(process.execPath, ['-e', 'for(;;);']);
  try {
    const dog = new ProcessLivenessWatchdog(w.pid, 2);
    for (let i = 0; i < 3; i++) {
      await wait(1500);
      const s = dog.checkLiveness();
      assert.strictEqual(s.stalled, false, s.reason);
      assert.match(s.reason, /CPU active/);
    }
  } finally { w.kill(); }
});

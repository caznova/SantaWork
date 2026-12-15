const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { fixture, launch, cleanup, until, alive } = require('./helpers/runner_handoff');

// Exercise real launcher/runner processes; preloads control only boundary scheduling.
function signalFixture(signal, consumed, unlinkError = false, signalAt = 'unlink') {
  const f = fixture();
  f.env.SANTA_RUNNER_HANDOFF_TIMEOUT_MS = '10000';
  const woke = path.join(f.dir, 'woke');
  fs.writeFileSync(path.join(f.dir, 'bin/claude'), `#!${process.execPath}
const fs = require('node:fs');
fs.readFileSync(0);
fs.appendFileSync(${JSON.stringify(f.worker)}, process.pid + '\\n');
console.log(JSON.stringify({type:'result',subtype:'success',is_error:false,result:'PONG'}));
`, { mode: 0o755 });
  fs.writeFileSync(path.join(f.dir, 'preload.cjs'), `
if (!process.argv.includes('--runner-input') && ${JSON.stringify(signalAt)} === 'ack-poll') {
  const fs = require('node:fs');
  const exists = fs.existsSync;
  let sent = false;
  fs.existsSync = function(file) {
    const result = exists.apply(this, arguments);
    if (!sent && !result && String(file).startsWith(${JSON.stringify(f.inputDir + path.sep)})) {
      sent = true;
      // Queue a real OS signal before the ACK observation returns to production code.
      process.kill(process.pid, ${JSON.stringify(signal)});
      console.error('ACK_PROBE signal sent before ACK poll returned');
    }
    return result;
  };
}
if (!process.argv.includes('--runner-input') && ${JSON.stringify(signalAt)} === 'receipt') {
  const write = process.stdout.write;
  process.stdout.write = function(chunk) {
    const result = write.apply(this, arguments);
    if (String(chunk).includes('Swarm launched in the background')) {
      // Keep the launcher alive across signal dispatch, without a timing delay.
      setImmediate(() => {
        process.kill(process.pid, ${JSON.stringify(signal)});
        setImmediate(() => setImmediate(() => {}));
      });
    }
    return result;
  };
}
if (process.argv.includes('--runner-input')) {
  const fs = require('node:fs');
  const input = process.argv[process.argv.indexOf('--runner-input') + 1];
  process.on('exit', code => fs.writeFileSync(${JSON.stringify(f.exit)}, String(code)));
  if (${consumed} && ${JSON.stringify(signalAt)} === 'unlink') {
    const unlink = fs.unlinkSync;
    fs.unlinkSync = function(file) {
      const result = unlink.apply(this, arguments);
      if (file === input) {
        process.kill(process.ppid, ${JSON.stringify(signal)});
        Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 400);
      }
      return result;
    };
  }
  if (${unlinkError}) { fs.unlinkSync(input); fs.mkdirSync(input); }
  fs.writeFileSync(${JSON.stringify(f.ready)}, JSON.stringify({pid:process.pid,input}));
  if (!${consumed}) {
    Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 3500);
    fs.writeFileSync(${JSON.stringify(woke)}, 'awake');
  }
}
`);
  return { ...f, woke };
}

for (const [label, signal, consumed, code, unlinkError = false, signalAt = 'unlink'] of [
  ['T1 ack-TERM', 'SIGTERM', true, 0],
  ['T2 ack-INT', 'SIGINT', true, 0],
  ['T3 pre-consumption TERM', 'SIGTERM', false, 143],
  ['T4 pre-consumption INT', 'SIGINT', false, 130],
  ['T5 pre-consumption HUP', 'SIGHUP', false, 129],
  ['T6 signal unlink error', 'SIGTERM', false, 143, true],
  ['T7 ACK poll races queued INT', 'SIGINT', true, 0, false, 'ack-poll'],
  ['T8 receipt precedes INT', 'SIGINT', true, 0, false, 'receipt'],
  ['T9 ACK poll races queued TERM', 'SIGTERM', true, 0, false, 'ack-poll'],
  ['T10 ACK poll races queued HUP', 'SIGHUP', true, 0, false, 'ack-poll'],
]) {
  test(label, { timeout: 30000 }, async () => {
    const f = signalFixture(signal, consumed, unlinkError, signalAt), l = launch(f);
    let stdout = '';
    l.child.stdout.on('data', data => { stdout += data; });
    try {
      await until(() => fs.existsSync(f.ready), 'runner preload did not start');
      const { pid } = JSON.parse(fs.readFileSync(f.ready));
      if (!consumed) assert.equal(l.child.kill(signal), true);
      const result = await l.closed;
      const initial = f.states()[0];
      const wokeAtExit = fs.existsSync(f.woke);
      const remaining = f.files();
      // Always await the parsed, owned runner before assertions (including baseline RED).
      await until(() => !alive(pid), 'owned runner did not exit');
      const final = f.states()[0];
      const workerCount = fs.existsSync(f.worker) ? fs.readFileSync(f.worker, 'utf8').trim().split('\n').length : 0;
      console.log(`${label}: launcher=${result.code} output=${JSON.stringify(result.output.trim())} stateAtExit=${initial.status} final=${final.status} workers=${workerCount} childExit=${fs.readFileSync(f.exit, 'utf8')} handoffs=${remaining.length}`);
      assert.equal(result.code, code, 'launcher exit must reflect consumption, not just signal');
      assert.equal(result.signal, null);
      if (signalAt === 'ack-poll') assert.match(result.output, /ACK_PROBE signal sent before ACK poll returned/);
      const log = path.join(f.home, '.santaclaude/runs', `${initial.pipelineId}.log`);
      if (consumed) {
        assert.match(stdout, /Swarm launched in the background/);
        assert.ok(stdout.includes(`[${initial.pipelineId}]`));
        assert.ok(stdout.includes(`wait ${initial.pipelineId}`));
        const warning = `⚠️ launcher received ${signal} after the runner took its input — the pipeline IS running; stop it with node "${path.resolve(__dirname, '../mods/claude-mod/dist/index.js')}" cancel ${initial.pipelineId} --reason "..."`;
        assert.ok(stdout.trim().endsWith(warning), stdout);
        assert.doesNotMatch(result.output, /launch failed/);
        assert.equal(final.status, 'completed');
        assert.equal(workerCount, 1);
        assert.equal(Number(fs.readFileSync(f.exit, 'utf8')), 0);
      } else {
        assert.match(stdout, new RegExp(`launch failed:.*${signal}`));
        assert.ok(stdout.includes(`Log: ${log}`));
        assert.doesNotMatch(result.output, /Swarm launched in the background/);
        assert.equal(wokeAtExit, false, 'inspect persisted failure before the child wakes');
        assert.equal(initial.status, 'failed');
        assert.match(JSON.stringify(initial.tasks), new RegExp(signal));
        // unlink(directory) reports EPERM on macOS and EISDIR on Linux.
        if (unlinkError) assert.match(stdout, /input cleanup failed \((?:EPERM|EISDIR)\)/);
        else assert.match(stdout, /before the runner read its input/);
        assert.equal(final.status, 'failed');
        assert.match(JSON.stringify(final.tasks), new RegExp(signal), 'late child retains signal reason');
        assert.notEqual(Number(fs.readFileSync(f.exit, 'utf8')), 0);
        assert.match(fs.readFileSync(log, 'utf8'), /runner input unavailable/);
        assert.equal(workerCount, 0);
      }
      if (!unlinkError) assert.deepEqual(remaining, [], 'no handoff at launcher exit');
      if (!unlinkError) assert.deepEqual(f.files(), [], 'no handoff after runner exit');
    } finally { await cleanup(f, l); }
  });
}

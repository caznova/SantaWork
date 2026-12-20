// Real built CLI + runner + router, isolated HOME/config; only the worker CLI is a stub.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawnSync, execFileSync } = require('child_process');
const { cleanEnv } = require('./helpers/env');
const CLI = process.env.SF7_TEST_CLI || path.resolve(__dirname, '../mods/claude-mod/dist/index.js');
const CODEX = 'API Error: 400 [400]: {"detail":"The \'gpt-6.1-sol\' model requires a newer version of Codex. Please upgrade to the latest app or CLI and try again."}';
const SELECTED = "There's an issue with the selected model (openai/gpt-6-astra). It may not exist or you may not have access to it. Run --model to pick a different model.";

function fixture(t, line, { policy = {}, success = false, signal = false, stall = false, cancel = false, provider = 'a', taskExtra = {}, workerCode } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'sf7-model-'));
  const home = path.join(dir, 'home'), root = path.join(dir, 'root'), repo = path.join(dir, 'repo'), bin = path.join(dir, 'bin');
  for (const p of [home, path.join(root, 'config'), repo, bin]) fs.mkdirSync(p, { recursive: true });
  const calls = path.join(dir, 'calls.jsonl');
  const rotation = ['m1', 'm2'].map(model => ({ provider, model }));
  fs.writeFileSync(path.join(root, 'config/santawork.json'), JSON.stringify({
    mode_routes: { enabled: ['fast'], fast: { rotation } },
    shared_pool: { rotation }, engine_policy: { step_timeout_seconds: 60, ...policy },
  }));
  const env = cleanEnv({ HOME: home, XDG_CONFIG_HOME: path.join(home, '.config'), CLAUDE_CONFIG_DIR: path.join(home, '.claude'),
    SANTACLAUDE_ROOT: root, SANTA_NO_DELEGATE: '1', PATH: `${bin}:${process.env.PATH}`,
    SANTA_STUDIO_HOST: '127.0.0.1', SANTA_WORKER_MEMORY_PORT: '1', SANTA_SKILL_RESOLVER_PORT: '1' });
  const git = (...args) => execFileSync('git', ['-c', 'user.name=Test', '-c', 'user.email=test@localhost', ...args], { cwd: repo, env, stdio: 'pipe' });
  git('init', '-q'); git('commit', '-q', '--allow-empty', '-m', 'fixture');
  fs.writeFileSync(path.join(bin, provider === 'agy' ? 'agy' : 'maki'), `#!${process.execPath}
const fs = require('fs');
if (process.argv[2] === 'models') { console.log('m1-low\\nm2-low'); process.exit(0); }
const model = (process.argv[process.argv.indexOf('--model') + 1] || '').replace(/^(?:a|9router)\\//, '');
fs.appendFileSync(${JSON.stringify(calls)}, JSON.stringify({model, task:process.env.SANTA_TASK_ID}) + '\\n');
if (model === 'm1' || model === 'm1-low') {
  ${workerCode ?? `console.error(${JSON.stringify(line)});`}
  ${cancel ? `require('child_process').execFileSync(process.execPath, [${JSON.stringify(CLI)}, 'cancel', process.env.SANTA_PIPELINE_ID, '--task', process.env.SANTA_TASK_ID, '--reason', 'test operator cancel'], {stdio:'pipe'}); setInterval(() => {}, 1000);` : ''}
  ${signal ? "process.kill(process.pid, 'SIGTERM');" : stall ? 'setInterval(() => {}, 1000);' : success ? '' : 'process.exit(1);'}
}
if (!(model.startsWith('m1') && ${stall || cancel})) console.log(JSON.stringify(${provider === 'agy' ? "{event:'result',result:{status:'SUCCESS',response:'PONG\\n**JOB DONE**'}}" : "{type:'result',subtype:'success',is_error:false,result:'PONG\\n**JOB DONE**'}"}));
`, { mode: 0o755 });
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const cooldownFile = path.join(home, '.santawork/model-cooldowns.json');
  return {
    cooldownFile,
    recentFailures: () => {
      const file = path.join(home, '.santawork/pinned-recent-failures.json');
      return fs.existsSync(file) ? JSON.parse(fs.readFileSync(file, 'utf8')).models : {};
    },
    models: () => fs.existsSync(cooldownFile) ? JSON.parse(fs.readFileSync(cooldownFile, 'utf8')).models : {},
    run(id = 'first') {
      const spec = path.join(repo, 'spec.json');
      fs.writeFileSync(spec, JSON.stringify({ tasks: [{ id, type: 'llm_worker', prompt: 'Reply PONG', mode: 'fast', effort: 'low', ...taskExtra }] }));
      const result = spawnSync(process.execPath, [CLI, 'run', spec, '--foreground'], { cwd: repo, env, encoding: 'utf8', timeout: 45000 });
      assert.ifError(result.error);
      const snapshots = fs.readdirSync(path.join(home, '.santawork/pipelines')).map(f => JSON.parse(fs.readFileSync(path.join(home, '.santawork/pipelines', f), 'utf8')));
      const task = snapshots.flatMap(p => p.tasks || []).find(task => task.id === id);
      return { status: result.status, output: result.stdout + result.stderr, log: task.live_log.join('\n'),
        calls: fs.readFileSync(calls, 'utf8').trim().split('\n').map(JSON.parse).filter(c => c.task === id).map(c => c.model) };
    },
  };
}

for (const [name, line] of [['T1 Codex version 400', CODEX], ['T2 selected model', SELECTED]]) {
  test(`${name}: bench m1, relay m2, independent second pipeline skips m1`, t => {
    const f = fixture(t, line), before = Date.now();
    const first = f.run();
    assert.equal(first.status, 0, first.output);
    assert.deepEqual(first.calls, ['m1', 'm2']);
    assert.match(first.log, /⏸ \[Model Error\] a\/m1 benched from all pools until \d{4}-\d{2}-\d{2}T/);
    const entry = f.models()['a/m1'];
    assert.ok(entry);
    assert.match(entry.reason, /^model error: /);
    assert.ok(entry.reason.length <= 200);
    assert.ok(entry.until * 1000 >= before + 30 * 60000 && entry.until * 1000 <= Date.now() + 30 * 60000);
    const second = f.run('second');
    assert.equal(second.status, 0, second.output);
    assert.deepEqual(second.calls, ['m2']);
  });
}

test('T3 success telemetry and transient failures never bench; usage retains its own rule', t => {
  const success = fixture(t, '[claude-code:unrecognized_model] {"model":"m1"}', { success: true });
  assert.deepEqual(success.run().calls, ['m1']);
  assert.deepEqual(success.models(), {});
  for (const line of ['API Error: 503 Service unavailable', 'Error: ECONNRESET', 'Error: timeout',
    '[claude-code:unrecognized_model] {"model":"m1"}', `HTTP 503: ${SELECTED}`, `503 Service unavailable: ${SELECTED}`, `Error: 502: ${SELECTED}`,
    `ECONNRESET: ${CODEX}`, `fetch failed: ${SELECTED}`, `network connection failed: ${SELECTED}`, `timeout: ${SELECTED}`]) {
    const f = fixture(t, line);
    assert.deepEqual(f.run().calls, ['m1', 'm2']);
    assert.deepEqual(f.models(), {}, line);
  }
  const usage = fixture(t, 'Usage limit reached for 5 hour');
  const result = usage.run();
  assert.match(result.log, /⏸ \[Usage Limit\]/);
  assert.doesNotMatch(result.log, /\[Model Error\]/);
  assert.ok(usage.models()['a/m1']);
});

test('T3 gates: success, auth, signal, idle stall and max_duration with a deterministic line do not bench', t => {
  for (const options of [{ success: true }, { signal: true }, { cancel: true, stall: true },
    { stall: true, taskExtra: { idleTimeoutMinutes: 0.01 } },
    { stall: true, taskExtra: { maxDurationMinutes: 0.01 } }]) {
    const f = fixture(t, CODEX, options), result = f.run();
    assert.deepEqual(f.models(), {}, JSON.stringify(options));
    assert.doesNotMatch(result.log, /\[Model Error\]/);
    assert.equal(result.calls[0], 'm1', 'the real worker must run before the exclusion is tested');
    if (options.taskExtra?.idleTimeoutMinutes) assert.match(result.log, /stalled|watchdog/i);
    if (options.taskExtra?.maxDurationMinutes) assert.match(result.log, /max_duration/);
    if (options.cancel) assert.match(result.log, /test operator cancel/);
    if (options.success) assert.equal(result.status, 0);
    if (options.success || options.cancel || options.taskExtra?.maxDurationMinutes) {
      assert.deepEqual(f.recentFailures(), {}, 'success/cancel/max_duration must not record a recent failure');
    }
    if (options.taskExtra?.idleTimeoutMinutes) assert.ok(f.recentFailures()['a/m1'], 'idle stall is a recent failure');
  }
  const auth = fixture(t, `Invalid API key: ${CODEX}`), result = auth.run();
  assert.deepEqual(result.calls, ['m1'], 'auth must keep the deadClis rule');
  assert.deepEqual(auth.models(), {});
});

test('T4 custom substring / anchored regex, invalid entries warn and are ignored', t => {
  for (const pattern of ['tenant disabled this model', '^.*tenant disabled this model\\.$']) {
    const f = fixture(t, 'TENANT disabled this model.', { policy: {
      model_error_patterns: ['^[$', '', 42, pattern], model_error_cooldown_minutes: 7,
    } });
    const before = Date.now(), result = f.run();
    assert.match(result.log, /\[Model Error\]/);
    assert.match(result.log + result.output, /invalid.*model_error_patterns/i);
    assert.ok(f.models()['a/m1'].until * 1000 >= before + 7 * 60000);
    assert.ok(f.models()['a/m1'].until * 1000 <= Date.now() + 7 * 60000);
    assert.deepEqual(f.run('second').calls, ['m2']);
  }
});

test('model errors bench only the exact agy model, unlike quota sibling expansion', t => {
  const f = fixture(t, CODEX, { provider: 'agy' }), result = f.run();
  assert.equal(result.status, 0, result.output);
  assert.deepEqual(result.calls, ['m1-low', 'm2-low']);
  assert.deepEqual(Object.keys(f.models()), ['agy/m1']);
  assert.deepEqual(f.run('second').calls, ['m2-low']);
});

const eventCode = event => `console.log(${JSON.stringify(JSON.stringify(event))});`;
const assistant = content => ({ type: 'assistant', message: { content } });
const unrelated = "console.error('Local fixture validation failed: expected 2 rows, got 1');";

for (const [name, sample] of [['Codex', CODEX], ['selected', SELECTED]]) {
  const text = { type: 'text', text: sample };
  for (const [channel, workerCode] of [
    ['assistant prose', eventCode(assistant([text]))],
    ['tool input', eventCode(assistant([{ type: 'tool_use', name: 'Write', input: { content: sample } }]))],
    ['user/tool result', eventCode({ type: 'user', message: { content: [{ type: 'tool_result', content: sample, is_error: true }] } })],
    ['stdout prose', `console.log(${JSON.stringify(sample)});`],
    ['successful result', eventCode({ type: 'result', subtype: 'success', is_error: false, result: sample })],
  ]) {
    test(`R2 negative ${channel} ${name}: unrelated exit must not bench or skip m1`, t => {
      const f = fixture(t, '', { workerCode: workerCode + unrelated });
      const first = f.run(), second = f.run('second');
      assert.equal(first.status, 0, first.output);
      assert.equal(second.status, 0, second.output);
      assert.deepEqual(first.calls, ['m1', 'm2']);
      assert.deepEqual(second.calls, ['m1', 'm2'], 'second pipeline must retry the healthy model');
      assert.deepEqual(f.models(), {});
      assert.doesNotMatch(first.log + second.log, /\[Model Error\]/);
    });
  }
  for (const [channel, workerCode] of [
    ['stderr', `console.error(${JSON.stringify(sample)});`],
    ['result error', eventCode({ type: 'result', subtype: 'error_during_execution', is_error: true, result: sample })],
    ['result subtype error', eventCode({ type: 'result', subtype: 'error_during_execution', errors: [sample] })],
    ['explicit API assistant', eventCode({ ...assistant([text]), is_api_error_message: true })],
    ['API error event', eventCode({ type: 'error', error: { type: 'invalid_request_error', message: sample } })],
    ['system API error', eventCode({ type: 'system', subtype: 'api_error', error: { message: sample } })],
  ]) {
    test(`R2 positive ${channel} ${name}: real diagnostics bench only m1 for 30 minutes`, t => {
      const f = fixture(t, '', { workerCode }), before = Date.now();
      const first = f.run(), second = f.run('second');
      assert.equal(first.status, 0, first.output);
      assert.equal(second.status, 0, second.output);
      assert.deepEqual(first.calls, ['m1', 'm2']);
      assert.deepEqual(second.calls, ['m2']);
      assert.deepEqual(Object.keys(f.models()), ['a/m1']);
      const entry = f.models()['a/m1'];
      assert.ok(entry.until * 1000 >= before + 30 * 60000 && entry.until * 1000 <= Date.now() + 30 * 60000);
      assert.ok(Math.abs(entry.until - entry.since - 1800) < 1);
      assert.match(entry.reason, /^model error:/);
      assert.match(first.log, /⏸ \[Model Error\] a\/m1 benched from all pools until/);
    });
  }
}

for (const marker of ['API Error: 429 Too Many Requests', 'HTTP 429', 'Too Many Requests', 'rate_limit', 'rate_limit_error',
  'overloaded', 'overloaded_error', 'Service Unavailable']) {
  test(`R2 transient ${marker} with a deterministic sample never benches`, t => {
    const f = fixture(t, `${marker}: ${SELECTED}`), first = f.run(), second = f.run('second');
    assert.equal(first.status, 0, first.output);
    assert.equal(second.status, 0, second.output);
    assert.deepEqual(second.calls, ['m1', 'm2']);
    assert.deepEqual(f.models(), {});
    assert.doesNotMatch(first.log + second.log, /\[Model Error\]/);
  });
}

test('R2 transient markers in structured diagnostics veto model errors', t => {
  for (const event of [
    { type: 'result', is_error: true, result: `${SELECTED}\nHTTP 429` },
    { type: 'error', error: { type: 'overloaded_error', message: CODEX } },
    { type: 'system', subtype: 'api_error', error: { message: SELECTED }, status: 429 },
    { ...assistant([{ type: 'text', text: CODEX }]), is_api_error_message: true, error: 'rate_limit_error' },
  ]) {
    const f = fixture(t, '', { workerCode: eventCode(event) });
    assert.deepEqual(f.run().calls, ['m1', 'm2']);
    assert.deepEqual(f.run('second').calls, ['m1', 'm2']);
    assert.deepEqual(f.models(), {});
  }
});

test('R2 stderr chunks form complete diagnostics including the transient suffix', t => {
  const f = fixture(t, '', { success: true, workerCode:
    `process.stderr.write(${JSON.stringify(SELECTED)}); setTimeout(() => { process.stderr.write(' HTTP 429'); process.exit(1); }, 30);` });
  assert.deepEqual(f.run().calls, ['m1', 'm2']);
  assert.deepEqual(f.run('second').calls, ['m1', 'm2']);
  assert.deepEqual(f.models(), {});
});

test('R2 a previous successful attempt cannot donate diagnostics to a failed one', t => {
  const f = fixture(t, '', { success: true, workerCode:
    `if(process.env.SANTA_TASK_ID==='first') console.error(${JSON.stringify(CODEX)}); else { ${unrelated} process.exit(1); }` });
  assert.deepEqual(f.run().calls, ['m1']);
  const second = f.run('second');
  assert.deepEqual(second.calls, ['m1', 'm2']);
  assert.deepEqual(f.models(), {});
  assert.doesNotMatch(second.log, /\[Model Error\]/);
});

test('R2 1308 quota retains usage-limit precedence even with a model error sample', t => {
  const f = fixture(t, `API Error: 429 {"error":{"type":"rate_limit_error","code":"1308","message":"Usage limit reached"}} ${SELECTED}`);
  const first = f.run();
  assert.match(first.log, /⏸ \[Usage Limit\]/);
  assert.doesNotMatch(first.log, /\[Model Error\]/);
  assert.deepEqual(Object.keys(f.models()), ['a/m1']);
  assert.deepEqual(f.run('second').calls, ['m2']);
});

test('R2 unrecognized_model telemetry with a sample never benches on failure', t => {
  const f = fixture(t, `[claude-code:unrecognized_model] ${CODEX}`), first = f.run();
  assert.deepEqual(first.calls, ['m1', 'm2']);
  assert.deepEqual(f.run('second').calls, ['m1', 'm2']);
  assert.deepEqual(f.models(), {});
  assert.doesNotMatch(first.log, /\[Model Error\]/);
});

test('T5 all candidates benched: still run a benched model and explain in liveLog', t => {
  const f = fixture(t, 'PONG', { success: true });
  fs.mkdirSync(path.dirname(f.cooldownFile), { recursive: true });
  const entry = { until: Date.now() / 1000 + 1800, since: Date.now() / 1000, reason: 'model error: fixture', pipeline_id: null, task_id: null };
  fs.writeFileSync(f.cooldownFile, JSON.stringify({ v: 1, models: { 'a/m1': entry, 'a/m2': entry } }));
  const result = f.run();
  assert.equal(result.status, 0, result.output);
  assert.deepEqual(result.calls, ['m1']);
  assert.match(result.log, /all .*benched.*(?:using|trying).*benched/i);
});

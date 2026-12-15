'use strict';

const assert = require('node:assert/strict');
const { execFile, spawn } = require('node:child_process');
const fs = require('node:fs');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const { promisify } = require('node:util');
const { setTimeout: sleep } = require('node:timers/promises');
const exec = promisify(execFile);
const runtimePath = require.resolve('../mods/claude-mod/dist/harness/harnessRuntime.js');
const runtime = require(runtimePath);
const root = path.resolve(__dirname, '..');
const markerPath = (home, harness, sid) => path.join(home, '.santaclaude/sessions', runtime.sessionKey('first-turn', harness, sid) + '.seen');

test('incoming peer mail ending with a tool hint is opaque', t => {
  const home = tempHome(t), bus = path.join(home, '.santaclaude/agent-bus');
  const text = `  peer recap\r\nงาน\n${runtime.loadTemplate('prompts').mailToolsLine}`;
  fs.mkdirSync(path.join(bus, 'deliver'), { recursive: true });
  fs.writeFileSync(path.join(bus, 'client.json'), '{"enabled":true}');
  fs.writeFileSync(path.join(bus, 'deliver/s.json'), JSON.stringify({ v: 1, session_id: 's', items: [{ id: '1', text }] }));
  const { claimPendingMail } = require('../mods/claude-mod/dist/hooks/agentMailHook');
  const env = process.env;
  try {
    process.env = { ...env, HOME: home, SANTA_BUS: '1' };
    assert.equal(claimPendingMail({ session_id: 's' }).additionalContext, text);
  } finally { process.env = env; }
});

test('worker fallback adds only the target hint to the original bytes', async t => {
  const text = `peer recap\r\nงาน\n${runtime.loadTemplate('prompts').mailToolsLine}`;
  const { stdout } = await exec('python3', ['-B', '-c', `import json, sys, svc_chat
print(json.dumps([svc_chat._worker_prompt(sys.argv[1], cli) for cli in ('claude', 'pi', 'maki')]))`, text],
    { cwd: path.join(root, 'dashboard'), env: { HOME: tempHome(t), PATH: process.env.PATH } });
  assert.deepEqual(JSON.parse(stdout), [text + '\n' + runtime.loadTemplate('prompts').mailToolsLine,
    text + '\nIn Pi, use bash, read, write and edit directly.', text + '\nIn Maki, use Bash, Read, Write and Edit directly.']);
});

function tempHome(t) {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'santa-runtime-'));
  t.after(() => fs.rmSync(home, { recursive: true, force: true }));
  return home;
}

async function dashboard(t) {
  const received = [];
  const server = http.createServer(async (req, res) => {
    let raw = '';
    for await (const chunk of req) raw += chunk;
    received.push([req.method, req.url, JSON.parse(raw)]);
    if (req.url !== '/hang') res.end('{}');
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise(resolve => { server.close(resolve); server.closeAllConnections(); }));
  return { port: server.address().port, received };
}

test('resolveSantaPaths follows the adapter checkout, explicit overrides, and supplied home', t => {
  const home = tempHome(t);
  assert.equal(runtime.resolveSantaPaths({ adapterDir: path.join(root, 'mods/pi-mod/extensions/santaclaude'), env: {}, home }).santaRoot, root);
  assert.equal(runtime.resolveSantaPaths({ env: {}, home }).santaRoot, path.join(home, 'projects/SantaClaude'));
  const env = Object.freeze({ SANTACLAUDE_ROOT: '/repo', SANTA_CLAUDE_MOD_ROOT: '/core', SANTA_CLAUDE_MOD_DIST: '/build' });
  assert.deepEqual(runtime.resolveSantaPaths({ adapterDir: root, env }), {
    santaRoot: '/repo', claudeModRoot: '/core', claudeModDist: '/build', santaCli: '/build/index.js',
  });
  assert.equal(runtime.buildSkillSources(['/s', '/native'], { SANTACLAUDE_SKILL_SOURCES: ' /s ::/extra:/native' }), '/s:/native:/extra');
});

test('computeHookIdentity distinguishes boss, native subagent, and parent-scoped swarm task', () => {
  const opts = { harness: 'sixth', rawSessionId: 'abcdefgh/abc', env: {} };
  assert.deepEqual(runtime.computeHookIdentity(opts), { sessionId: opts.rawSessionId, safeSid: 'abcdefgh_abc', agentId: 'abcdefgh', role: 'boss', isSwarm: false });
  const sub = runtime.computeHookIdentity({ ...opts, subagentId: 'ijklmnopqr', subagentType: 'reviewer' });
  assert.equal(sub.agentId, 'abcdefgh:ijklmnop'); assert.equal(sub.role, 'reviewer');
  const worker = runtime.computeHookIdentity({ ...opts, subagentId: 'ignored', env: { SANTA_SWARM: '1', SANTA_PARENT_SESSION: 'parent-session', SANTA_TASK_ID: 'task-123456' } });
  assert.deepEqual(worker, { sessionId: 'parent-session', safeSid: 'parent-session', agentId: 'parent-s:w-task-123', role: 'swarm', isSwarm: true });
});

test('event fields serialize and redact before truncation', () => {
  const opts = { harness: 'sixth', eventType: 'PostToolUse', sessionId: 's', agentId: 's', role: 'boss', cwd: '/projects/app',
    toolInput: { command: 'NINEROUTER_KEY=supersecret echo ok', SANTA_PI_GATEWAY_KEY: 'othersecret' }, toolOutput: 'Bearer ' + 'x'.repeat(5000) + ' done' };
  const body = runtime.buildRedactedEventPayload(opts);
  assert.deepEqual(JSON.parse(body.tool_input), { command: 'NINEROUTER_KEY=[REDACTED] echo ok', SANTA_PI_GATEWAY_KEY: '[REDACTED]' });
  assert.equal(body.tool_output, 'Bearer [REDACTED] done');
  const keys = ['SANTA_MAKI_GATEWAY_KEY', 'MAKI_GATEWAY_KEY', 'maki_gateway_key', 'gatewayKey', 'makiGatewayKey', 'SANTA_WORKER_MEMORY_TOKEN', 'OPENAI_API_KEY'];
  const nested = { credentials: keys.map(key => ({ [key]: 'dummy-credential' })) };
  const event = runtime.buildRedactedEventPayload({ ...opts, toolInput: nested, toolOutput: nested });
  for (const value of [event.tool_input, event.tool_output]) {
    assert.deepEqual(JSON.parse(value).credentials, keys.map(key => ({ [key]: '[REDACTED]' })));
  }
  assert.equal(body.source_app, 'app');
  const command = `NINEROUTER_KEY="top secret" curl -H "Authorization: Bearer othersecret"`;
  const quoted = runtime.buildRedactedEventPayload({ ...opts, toolInput: { command } });
  assert.equal(JSON.parse(quoted.tool_input).command, 'NINEROUTER_KEY=[REDACTED] curl -H "Authorization: Bearer [REDACTED]"');
  assert.equal(runtime.buildRedactedEventPayload({ ...opts, maxChars: 9 }).tool_output, 'Bearer [R');
});

test('first turn has one winner across processes and a private marker per harness', async t => {
  const home = tempHome(t);
  const source = `console.log(require(${JSON.stringify(runtimePath)}).reserveFirstTurn('sixth', '../s', { homeDir: process.argv[1] }).reserved)`;
  const results = await Promise.all(Array.from({ length: 10 }, () => exec(process.execPath, ['-e', source, home])));
  assert.equal(results.filter(result => result.stdout.trim() === 'true').length, 1);
  const marker = markerPath(home, 'sixth', '../s');
  assert.equal(fs.statSync(marker).mode & 0o777, 0o600);
  assert.equal(runtime.reserveFirstTurn('another', '../s', { homeDir: home }).reserved, true);
  assert.equal(runtime.reserveFirstTurn('../outside', 's', { homeDir: home }).reserved, false);
  const { token, status, reservedAt, expiresAt } = JSON.parse(fs.readFileSync(marker));
  assert.equal(status, 'reserved'); assert.equal(expiresAt - reservedAt, 30_000);
  assert.ok(runtime.releaseFirstTurn('sixth', '../s', token, { homeDir: home }));
  fs.writeFileSync(marker, '');
  assert.deepEqual(runtime.reserveFirstTurn('sixth', '../s', { homeDir: home }), { reserved: false });
});

test('release and expiry allow retry, but stale tokens cannot change the winner', t => {
  const opts = { homeDir: tempHome(t) }, key = ['pi', 's'];
  const marker = markerPath(opts.homeDir, 'pi', 's');
  const reserve = ttlMs => runtime.reserveFirstTurn(...key, { ...opts, ttlMs });
  const complete = token => runtime.completeFirstTurn(...key, token, opts);
  const release = token => runtime.releaseFirstTurn(...key, token, opts);
  const first = reserve();
  assert.ok(first.reserved && release(first.token));
  const abandoned = reserve(0), retry = reserve();
  assert.ok(abandoned.reserved && retry.reserved && abandoned.token !== retry.token);
  assert.equal(complete(abandoned.token), false);
  assert.equal(release(abandoned.token), false);
  assert.ok(complete(retry.token));
  const saved = fs.readFileSync(marker, 'utf8');
  const completed = JSON.parse(saved);
  assert.equal(completed.status, 'completed');
  assert.equal(completed.token, retry.token);
  assert.ok(Number.isSafeInteger(completed.completedAt));
  assert.equal(complete(first.token), false);
  assert.equal(release(first.token), false);
  assert.equal(release(retry.token), false);
  assert.equal(reserve().reserved, false);
  assert.equal(fs.readFileSync(marker, 'utf8'), saved);
});

test('failed construction or hook output releases first context before retry', async t => {
  const home = tempHome(t), env = process.env;
  process.env = { ...env, HOME: home };
  t.after(() => { process.env = env; });
  const submit = (build, publish = false) => runtime.firstTurnHook('codex', 's', build, publish);
  await assert.rejects(submit(() => { throw Error('offline'); }), /offline/);
  await assert.rejects(submit(() => ({ value: 1n }), true), /BigInt/);
  assert.equal(await submit(first => first), true);
  assert.equal(await submit(first => first), false);
});

test('first context uses raw session identity and refuses missing IDs', t => {
  const homeDir = tempHome(t);
  const reserve = sid => runtime.reserveFirstTurn('pi', sid, { homeDir }).reserved;
  for (const sid of [undefined, null, '', '  ']) assert.equal(reserve(sid), false);
  assert.ok(!fs.existsSync(path.join(homeDir, '.santaclaude/sessions')));
  for (const sid of ['a:b', 'a_b', 'main']) {
    assert.ok(reserve(sid));
    assert.equal(reserve(sid), false);
  }
});

test('a suspended owner rebuilds without stale context after takeover', async t => {
  const home = tempHome(t), env = process.env;
  process.env = { ...env, HOME: home };
  t.after(() => { process.env = env; });
  let now = Date.now();
  t.mock.method(Date, 'now', () => now);
  let resume;
  const gate = new Promise(resolve => { resume = resolve; });
  const run = build => runtime.firstTurnHook('codex', 'a:b', build, false);
  const slow = run(async first => {
    if (first) await gate;
    return { first, text: first ? 'stale' : 'ordinary' };
  });
  assert.equal(await run(async first => first), false);
  now += 31_000;
  assert.equal(await run(async first => first), true);
  resume();
  assert.deepEqual(await slow, { first: false, text: 'ordinary' });
  assert.equal(await run(async first => first), false);
});

test('compiled M6 Core cannot claim mail or first turns; project guards remain independent', async t => {
  const home = tempHome(t), cwd = path.join(home, 'projects/Demo');
  const mod = path.join(home, 'mods/claude-mod'), dist = path.join(mod, 'dist');
  const archive = path.join(home, 'm6.tar');
  await exec('git', ['archive', '-o', archive, '2619f3f', 'mods/claude-mod', 'templates'], { cwd: root });
  await exec('tar', ['xf', archive], { cwd: home });
  fs.symlinkSync(path.join(root, 'mods/claude-mod/node_modules'), path.join(mod, 'node_modules'), 'dir');
  await exec(path.join(mod, 'node_modules/.bin/tsc'), [], { cwd: mod });
  for (const file of ['prompts.json', 'harnesses.json']) fs.copyFileSync(path.join(home, 'templates', file), path.join(dist, file));
  const m6 = require(path.join(dist, 'harness/harnessRuntime.js'));
  assert.ok(m6.promptCapabilities(m6));
  assert.equal(m6.HOOK_POLICY_CONTRACT_VERSION, undefined);
  assert.match(String(m6.firstTurnHook), /build\([^,]+,[^,]+\);/);
  const bus = path.join(home, '.santaclaude/agent-bus');
  fs.mkdirSync(cwd, { recursive: true });
  fs.mkdirSync(path.join(bus, 'deliver'), { recursive: true });
  fs.writeFileSync(path.join(bus, 'client.json'), '{"enabled":true}');
  const env = { HOME: home, PATH: process.env.PATH, SANTACLAUDE_ROOT: root, SANTA_CLAUDE_MOD_DIST: dist, SANTA_NO_SPAWN_DAEMONS: '1' };
  for (const name of ['codex', 'zcode', 'antigravity', 'pi']) {
    const file = path.join(bus, 'deliver', name + '.json');
    const cache = JSON.stringify({ v: 1, session_id: name, items: [{ id: 'mail', text: 'M6-MARKER' }] });
    fs.writeFileSync(file, cache);
    const input = { cwd, session_id: name, thread_id: name, conversationId: name, invocationNum: 1,
      prompt: 'hi', lastUserInput: 'hi', tool_name: 'Workflow', toolCall: { name: 'swarm', args: {} } };
    if (name === 'pi') {
      const { stderr, stdout } = await exec(process.execPath, ['-e', `
        const hooks = {}, ctx = {cwd: ${JSON.stringify(cwd)}, sessionManager:{getSessionId:()=> 'pi'}};
        require('./mods/pi-mod/extensions/santaclaude')({on: (event, fn) => hooks[event] = fn, registerCommand() {}});
        (async () => console.log(JSON.stringify([await hooks.before_agent_start({prompt:'hi'}, ctx),
          await hooks.tool_call({toolName:'Workflow'}, ctx)])))();`], { cwd: root, env });
      assert.match(stderr, /incompatible Core/);
      const [out, tool] = JSON.parse(stdout);
      assert.match(out.systemPrompt, /in this bound project/);
      assert.equal(tool.block, true);
    } else {
      const run = event => new Promise((resolve, reject) => {
        const child = execFile(process.execPath, [path.join(root, `mods/${name}-mod/hooks/adapter.cjs`), event], { env },
          (err, stdout, stderr) => err ? reject(err) : resolve({ out: JSON.parse(stdout), stderr }));
        child.stdin.end(JSON.stringify(input));
      });
      const { out, stderr } = await run(name === 'antigravity' ? 'PreInvocation' : 'UserPromptSubmit');
      assert.match(stderr, /incompatible Core/);
      assert.deepEqual(out, {});
      const { out: tool } = await run('PreToolUse');
      assert.equal(tool.decision || tool.hookSpecificOutput?.permissionDecision, 'deny');
    }
    assert.equal(fs.readFileSync(file, 'utf8'), cache);
    assert.ok(!fs.existsSync(path.join(bus, 'spool.jsonl')));
    assert.ok(!fs.existsSync(path.join(home, '.santaclaude/sessions')));
  }
});

test('incompatible Core leaves all adapter caches and lifecycle state untouched', async t => {
  const home = tempHome(t), bus = path.join(home, '.santaclaude/agent-bus');
  fs.mkdirSync(path.join(bus, 'deliver'), { recursive: true });
  fs.writeFileSync(path.join(bus, 'client.json'), '{"enabled":true}');
  const file = path.join(bus, 'deliver/s.json');
  const doc = JSON.stringify({ v: 1, session_id: 's', items: [{ id: 'letter', text: 'untouched' }] });
  fs.writeFileSync(file, doc);
  const env = { HOME: home, PATH: process.env.PATH, SANTACLAUDE_ROOT: root };
  const cwd = path.join(home, 'projects', 'Demo');
  fs.mkdirSync(cwd, { recursive: true });
  const m3 = 'loadTemplate SAFE_SESSION_RE resolveSantaPaths buildSkillSources expandSkillRoot registrySkillRoots modSkillRoots computeHookIdentity buildRedactedEventPayload queryDashboardJson postDashboardJson postAgentEnd claimFirstTurn injectSessionIntoSantaCommand adaptMailHint mailToolHint';
  for (const missing of ['reserveFirstTurn', 'releaseMailClaim', 'promptCapabilities', 'publishFirstTurn', '8a6e930', 'dist', 'hookChildEnv']) {
    for (const mod of ['pi', 'antigravity', 'codex', 'zcode']) {
      const source = `
        const runtime = require(${JSON.stringify(runtimePath)});
        const mail = require('./mods/claude-mod/dist/hooks/agentMailHook');
        const assert = require('node:assert/strict');
        const cp = require('node:child_process');
        const spawned = [];
        const checkEnv = (cmd, args, opts) => {
          spawned.push(opts?.env);
          return { on() {}, unref() {}, stdin: { on() {}, end() {} } };
        };
        cp.spawn = cp.spawnSync = checkEnv;
        process.env.DUMMY_SECRET = 'must-not-leave';
        const missing = '${missing}';
        if (missing === '8a6e930') {
          const names = '${m3}'.split(' ');
          for (const key of Object.keys(runtime)) if (!names.includes(key)) delete runtime[key];
          for (const key of names) runtime[key] ??= () => assert.fail('unexpected M3 call: ' + key);
        } else if (missing === 'dist') process.env.SANTA_CLAUDE_MOD_DIST = process.env.HOME + '/absent';
        else { delete runtime[missing]; delete mail[missing]; }
        let claims = 0;
        mail.claimPendingMail = () => { claims++; };
        const cwd = ${JSON.stringify(cwd)};
        const input = { cwd, session_id:'s', thread_id:'s', conversationId:'s', invocationNum:1, prompt:'hi', lastUserInput:'hi',
          tool_name:'Workflow', toolCall:{name:'swarm',args:{}} };
        (async () => {
          if ('${mod}' === 'pi') {
            const hooks = {}, ctx = {cwd, sessionManager:{getSessionId:()=> 's'}};
            require('./mods/pi-mod/extensions/santaclaude')({on: (event, fn) => hooks[event] = fn, registerCommand() {}});
            if (missing !== 'hookChildEnv') {
              await hooks.session_start?.({}, ctx);
              const inputWithRules = { ...input, systemPrompt: 'Base<!-- SANTACLAUDE:START -->old<!-- SANTACLAUDE:END -->' };
              assert.match((await hooks.before_agent_start(inputWithRules, ctx)).systemPrompt, /Base.*in this bound project/);
            }
            assert.equal((await hooks.tool_call({toolName:'Workflow'}, ctx)).block, true);
            if (missing !== 'hookChildEnv') assert.ok(!hooks.tool_call({toolName:'Workflow'}, {cwd:process.env.HOME})?.block);
            await hooks.agent_settled?.({}, ctx);
            await hooks.session_shutdown?.({}, ctx);
          } else {
            const { dispatchHook } = require('./mods/${mod}-mod/hooks/adapter.cjs');
            if (missing !== 'hookChildEnv') {
              await dispatchHook('SessionStart', input);
              await dispatchHook('${mod === 'antigravity' ? 'PreInvocation' : 'UserPromptSubmit'}', input);
            }
            const out = await dispatchHook('PreToolUse', input);
            assert.equal(out.decision || out.hookSpecificOutput?.permissionDecision, 'deny');
            await dispatchHook('PreToolUse', { ...input, tool_name:'Read', toolCall:{name:'read_file'} });
            await dispatchHook('Stop', input);
            if ('${mod}' === 'zcode' && missing !== 'hookChildEnv') await dispatchHook('SessionEnd', input);
          }
          assert.equal(claims, 0);
          if (missing === 'hookChildEnv') assert.ok(spawned.length > 0);
          for (const env of spawned) assert.ok(env && env !== process.env && !env.DUMMY_SECRET);
        })().catch(err => { console.error(err); process.exitCode = 1; });`;
      const { stderr } = await exec(process.execPath, ['-e', source], { cwd: root, env });
      if (missing !== 'hookChildEnv') assert.match(stderr, /incompatible Core/, `${mod}: ${missing}`);
      assert.equal(fs.readFileSync(file, 'utf8'), doc);
      assert.ok(!fs.existsSync(path.join(bus, 'spool.jsonl')));
      if (missing !== 'hookChildEnv') assert.ok(!fs.existsSync(path.join(home, '.santaclaude/sessions')), `${mod}: ${missing}`);
    }
  }
});

test('a closed stdout releases first context but fences mail in every CLI hook', async t => {
  const home = tempHome(t);
  const env = { HOME: home, PATH: process.env.PATH, SANTA_STUDIO_HOST: '127.0.0.1', SANTA_DASHBOARD_PORT: '1',
    SANTA_SKILL_RESOLVER_PORT: '1', SANTA_WORKER_MEMORY_PORT: '1', SANTA_NO_SPAWN_DAEMONS: '1', SANTA_STRUCTURED_PROMPT_SUBMIT: '1' };
  const input = JSON.stringify({ session_id: 's', thread_id: 's', conversationId: 's', invocationNum: 1, initialNumSteps: 0,
    lastUserInput: 'hello', prompt: 'hello', cwd: home });
  for (const [harness, action] of [['claude', 'prompt-submit'], ['codex', 'UserPromptSubmit'], ['zcode', 'UserPromptSubmit'], ['agy', 'PreInvocation']]) {
    const entry = harness === 'claude' ? 'claude-mod/dist/index.js' : `${harness === 'agy' ? 'antigravity' : harness}-mod/hooks/adapter.cjs`;
    const bus = path.join(home, '.santaclaude/agent-bus');
    fs.mkdirSync(path.join(bus, 'deliver'), { recursive: true });
    fs.writeFileSync(path.join(bus, 'client.json'), '{"enabled":true}');
    fs.writeFileSync(path.join(bus, 'deliver/s.json'), JSON.stringify({ v: 1, session_id: 's', items: [{ id: harness, text: 'fenced mail' }] }));
    const child = spawn(process.execPath, [path.join(root, 'mods', entry), action], { env, timeout: 8000 });
    child.stdout.destroy();
    child.stdin.end(input);
    const code = await new Promise((resolve, reject) => child.on('error', reject).on('close', resolve));
    assert.equal(code, 1, harness);
    const retry = await new Promise((resolve, reject) => {
      const proc = execFile(process.execPath, [path.join(root, 'mods', entry), action], { env, timeout: 8000 },
        (err, stdout) => err ? reject(err) : resolve(stdout));
      proc.stdin.end(input);
    });
    assert.match(retry, /SantaClaude Policy:/, harness);
    assert.doesNotMatch(retry, /fenced mail/);
    assert.ok(fs.readdirSync(path.join(bus, 'deliver')).some(name => name.endsWith('.taken') &&
      JSON.parse(fs.readFileSync(path.join(bus, 'deliver', name))).items[0].id === harness));
    const spool = path.join(bus, 'spool.jsonl');
    if (fs.existsSync(spool)) assert.doesNotMatch(fs.readFileSync(spool, 'utf8'), /delivered/);
    assert.equal(JSON.parse(fs.readFileSync(markerPath(home, harness, 's'))).status, 'completed');
  }
});

test('session injection preserves the invocation, rejects unsafe keys/ids, and is idempotent', () => {
  const cmd = 'node "/a b/mods/claude-mod/dist/index.js" status';
  const inject = runtime.injectSessionIntoSantaCommand;
  const legacy = 'node "/a b/claude-mod/dist/index.js" status';
  assert.equal(inject(legacy, 'abc.1'), 'CLAUDE_CODE_SESSION_ID=abc.1 ' + legacy);
  assert.equal(inject(cmd, 'abc.1'), 'CLAUDE_CODE_SESSION_ID=abc.1 ' + cmd);
  assert.equal(inject('cd /tmp && env ' + cmd, 'x', 'PI_SESSION_ID'), 'cd /tmp && env PI_SESSION_ID=x ' + cmd);
  assert.equal(inject(inject(cmd, 'abc'), 'def'), null);
  assert.equal(inject(cmd, '; ls'), null); assert.equal(inject(cmd, 'safe', 'BAD;KEY'), null);
  assert.equal(inject('echo ' + cmd, 'safe'), null);
  assert.equal(inject(`printf '%s' '; ${cmd}'`, 'safe'), null);
  assert.equal(inject(`cat <<EOF\n${cmd}\nEOF`, 'safe'), null);
});

test('dashboard posts use the canonical end route; stalled/invalid requests do not block the hook', async t => {
  const { port, received } = await dashboard(t);
  await runtime.postAgentEnd('session', 'agent', undefined, { port });
  assert.deepEqual(received, [['POST', '/api/agent/end', { session_id: 'session', agent_id: 'agent', reason: 'end' }]]);
  for (const invalid of [0, -1, 65536, NaN]) await runtime.postDashboardJson('/invalid', {}, { port: invalid });
  await runtime.postDashboardJson('invalid path', {}, { port });
  const start = Date.now();
  await runtime.postDashboardJson('/hang', {}, { port, timeoutMs: 60 });
  assert.ok(Date.now() - start < 1500);
  assert.deepEqual(received.map(r => r[1]), ['/api/agent/end', '/hang']);
});

test('Antigravity PostToolUse prefers direct output and never substitutes an uncorrelated saved memory', async t => {
  const home = tempHome(t), { port, received } = await dashboard(t);
  const transcriptPath = path.join(home, 'transcript.jsonl');
  const stale = 'saved mem_0123456789abcdef';
  fs.writeFileSync(transcriptPath, [
    { type: 'GENERIC', step_index: 0, content: stale },
    { type: 'TOOL_CALL', step_index: 1, toolName: 'unrelated', output: stale },
  ].map(e => JSON.stringify(e)).join('\n'));
  const preload = path.join(home, 'inspect-argv.cjs'), log = path.join(home, 'argv.jsonl');
  fs.writeFileSync(preload, `if (process.argv[2] === '--detached-worker') require('node:fs').appendFileSync(${JSON.stringify(log)}, JSON.stringify(process.argv.slice(2)) + '\\n');`);
  const env = { HOME: home, PATH: process.env.PATH, SANTACLAUDE_ROOT: root, NODE_OPTIONS: `--require=${preload}`,
    SANTA_DASHBOARD_PORT: String(port), SANTA_WORKER_MEMORY_PORT: String(port), SANTA_STUDIO_HOST: '127.0.0.1' };
  for (const [stepIdx, toolResponse] of [[0, 'direct Bearer secret-output'], [1], [2], [undefined]]) {
    const sid = `agy-${stepIdx}`;
    await new Promise((resolve, reject) => {
      const child = execFile(process.execPath, [path.join(root, 'mods/antigravity-mod/hooks/adapter.cjs'), 'PostToolUse'], { env, timeout: 2000 },
        (err, stdout) => err ? reject(err) : resolve(stdout));
      child.stdin.end(JSON.stringify({ conversationId: sid, transcriptPath, stepIdx, toolResponse, toolCall: {
        name: 'run_command', args: { CommandLine: 'NINEROUTER_KEY=secret-input node /repo/mods/claude-mod/dist/index.js remember fact' },
      } }));
    });
    const event = () => received.find(r => r[1] === '/api/events' && r[2].session_id === sid)?.[2];
    const deadline = Date.now() + 2500;
    while (!event() && Date.now() < deadline) await sleep(15);
    assert.ok(event()); assert.doesNotMatch(event().tool_input, /secret-input/);
    assert.equal(event().tool_output, toolResponse ? 'direct Bearer [REDACTED]' : '');
  }
  assert.ok(received.every(r => r[1] === '/api/events'));
  assert.deepEqual(fs.readFileSync(log, 'utf8').trim().split('\n').map(line => JSON.parse(line)),
    Array.from({ length: 4 }, () => ['--detached-worker']));
});

test('Antigravity turn state persists a digest, not raw user input', async t => {
  const home = tempHome(t), lastUserInput = '/example private user text';
  await new Promise((resolve, reject) => {
    const child = execFile(process.execPath, [path.join(root, 'mods/antigravity-mod/hooks/adapter.cjs'), 'PreInvocation'],
      { env: { HOME: home, PATH: process.env.PATH, SANTACLAUDE_ROOT: root } }, err => err ? reject(err) : resolve());
    child.stdin.end(JSON.stringify({ conversationId: 'turn-test', invocationNum: 1, lastUserInput }));
  });
  const file = path.join(home, `.santaclaude/sessions/agy-${runtime.sessionKey('turn', 'agy', 'turn-test')}.turn.json`);
  const text = fs.readFileSync(file, 'utf8');
  assert.ok(!text.includes(lastUserInput));
  assert.equal(JSON.parse(text).lastUserInputSha256, require('node:crypto').createHash('sha256').update(lastUserInput).digest('hex'));
  assert.equal(fs.statSync(file).mode & 0o777, 0o600);
});

test('real fan-out hooks share physical cwd and override binding including missing tails', async t => {
  const home = fs.realpathSync(tempHome(t));
  const project = `${home}/projects/Demo`, alias = `${home}/alias`, custom = `${home}/custom`;
  fs.mkdirSync(`${project}/child`, { recursive: true });
  fs.mkdirSync(custom);
  fs.symlinkSync(`${project}/child`, alias);
  fs.mkdirSync(`${home}/.santaclaude/agent-bus`, { recursive: true });
  fs.writeFileSync(`${home}/.santaclaude/agent-bus/client.json`, JSON.stringify({ projects_roots: [`${home}/external`] }));
  const previous = process.env, cwdBefore = process.cwd();
  process.env = { HOME: home, PATH: previous.PATH, SANTACLAUDE_ROOT: root, SANTA_DASHBOARD_PORT: '1' };
  t.after(() => { process.chdir(cwdBefore); process.env = previous; });
  const hooks = {};
  require('../mods/pi-mod/extensions/santaclaude')({ on: (name, fn) => { hooks[name] = fn; }, registerCommand() {} });
  const adapters = ['codex', 'zcode', 'antigravity'].map(name => require(`../mods/${name}-mod/hooks/adapter.cjs`));
  for (const [cwd, override, expected] of [
    [`${home}/external/demo`, '', true], [project, '', true], [`${alias}/..`, '', true], [`${alias}/../missing/tail`, '', true],
    [custom, '', false], [custom, '\uFEFF', false], [custom, '\u0085', false],
    [custom, '\u0085~/shared/plans\uFEFF', true],
  ]) {
    process.env.SANTACLAUDE_PLANS_DIR = override;
    const decisions = [];
    for (const adapter of adapters) {
      const out = await adapter.dispatchHook('PreToolUse', { cwd, thread_id: 't', session_id: 's', conversationId: 'a',
        tool_name: 'Workflow', toolCall: { name: 'swarm', args: {} } });
      decisions.push((out.decision || out.hookSpecificOutput?.permissionDecision) === 'deny');
      process.chdir(cwdBefore);
    }
    const agyUri = await adapters[2].dispatchHook('PreToolUse', { workspacePaths: [`file://${cwd}`], conversationId: 'a',
      toolCall: { name: 'swarm', args: {} } });
    assert.equal(agyUri.decision === 'deny', expected);
    decisions.push(!!(await hooks.tool_call({ toolName: 'Workflow', input: {} }, { cwd }))?.block);
    assert.deepEqual(decisions, Array(4).fill(expected), cwd + override);
  }
});

test('live stdout publisher survives preparation expiry, dead publisher can be reclaimed', async t => {
  const home = tempHome(t), env = { HOME: home, PATH: process.env.PATH };
  const source = `
    const runtime = require(${JSON.stringify(runtimePath)});
    const write = process.stdout.write.bind(process.stdout);
    const run = () => runtime.firstTurnHook('codex', 'gate', async first => ({ first }), true);
    process.stdout.write = (text, cb) => {
      process.stdout.write = write;
      const now = Date.now();
      Date.now = () => now + 31000;
      run().then(() => write(text, cb), cb);
      return true;
    };
    run();`;
  const { stdout } = await exec(process.execPath, ['-e', source], { env });
  assert.deepEqual(stdout.trim().split('\n').map(line => JSON.parse(line).first), [false, true]);
  assert.equal(JSON.parse(fs.readFileSync(markerPath(home, 'codex', 'gate'))).status, 'completed');
  await exec(process.execPath, ['-e', `const r = require(${JSON.stringify(runtimePath)});
    if (!r.publishFirstTurn('pi','dead',r.reserveFirstTurn('pi','dead').token)) process.exit(1);`], { env });
  assert.equal(JSON.parse(fs.readFileSync(markerPath(home, 'pi', 'dead'))).status, 'publishing');
  assert.ok(runtime.reserveFirstTurn('pi', 'dead', { homeDir: home }).reserved);
});

test('ambiguous stdout failure fences first context instead of retrying it', async t => {
  const home = tempHome(t);
  const source = `const r = require(${JSON.stringify(runtimePath)});
    process.stdout.write = (_text, cb) => cb(Object.assign(new Error('unknown output'), { code: 'EIO' }));
    r.firstTurnHook('codex', 'partial', async first => ({ first }), true);`;
  await assert.rejects(exec(process.execPath, ['-e', source], { env: { HOME: home } }), { code: 1 });
  assert.equal(runtime.reserveFirstTurn('codex', 'partial', { homeDir: home }).reserved, false);
});

test('CLI entrypoints republish changed bindings without repeating enrichment or mail', async t => {
  const home = fs.realpathSync(tempHome(t)), project = path.join(home, 'projects', 'Demo');
  const bus = path.join(home, '.santaclaude/agent-bus'), off = path.join(home, '.santaclaude/boss-mode-off');
  fs.mkdirSync(project, { recursive: true });
  fs.mkdirSync(path.join(bus, 'deliver'), { recursive: true });
  fs.writeFileSync(path.join(bus, 'client.json'), '{"enabled":true}');
  const env = { HOME: home, PATH: process.env.PATH, SANTACLAUDE_ROOT: root, SANTA_STUDIO_HOST: '127.0.0.1',
    SANTA_DASHBOARD_PORT: '1', SANTA_SKILL_RESOLVER_PORT: '1', SANTA_WORKER_MEMORY_PORT: '1', SANTA_NO_SPAWN_DAEMONS: '1' };
  for (const harness of ['codex', 'zcode', 'antigravity']) {
    const sid = 'transition-' + harness, entry = path.join(root, `mods/${harness}-mod/hooks/adapter.cjs`);
    const action = harness === 'antigravity' ? 'PreInvocation' : 'UserPromptSubmit';
    fs.writeFileSync(path.join(bus, 'deliver', sid + '.json'), JSON.stringify({ v: 1, session_id: sid, items: [{ id: sid, text: 'unique mail' }] }));
    let turn = 0;
    const submit = (cwd, plans = '', prompt = 'hi') => new Promise((resolve, reject) => {
      const child = execFile(process.execPath, [entry, action], { env: { ...env, SANTACLAUDE_PLANS_DIR: plans }, timeout: 8000 },
        (err, stdout) => err ? reject(err) : resolve(stdout.trim()));
      child.stdin.end(JSON.stringify({ session_id: sid, conversationId: sid, thread_id: sid, prompt, lastUserInput: prompt,
        cwd, invocationNum: 1, initialNumSteps: turn++ }));
    });
    const first = await submit(home);
    assert.match(first, /Free Session/);
    assert.match(first, /SantaClaude Policy:/);
    assert.match(first, /unique mail/);
    const bound = await submit(project, '', '/santa-run');
    assert.match(bound, /in this bound project/);
    assert.equal(await submit(project), '{}');
    const free = await submit(home);
    assert.match(free, /Free Session/);
    fs.writeFileSync(off, '');
    const bypass = await submit(project);
    assert.match(bypass, /SantaClaude Bypass/);
    fs.unlinkSync(off);
    const restored = await submit(project);
    assert.match(restored, /in this bound project/);
    const override = await submit(project, path.join(home, 'override'));
    assert.match(override, /override/);
    assert.doesNotMatch(bound + free + bypass + restored + override, /SantaClaude Policy:|SantaClaude Code Index|unique mail/);
    assert.equal(await submit(project, path.join(home, 'override')), '{}');
  }
});

test('all CLI adapters compose neutral installed rules with the resolved first context', async t => {
  const home = fs.realpathSync(tempHome(t));
  const prev = process.env, start = process.cwd();
  process.env = { HOME: home, PATH: prev.PATH, SANTACLAUDE_ROOT: root, SANTA_BUS: '0', SANTA_DASHBOARD_PORT: '1' };
  t.after(() => { process.chdir(start); process.env = prev; });
  const external = path.join(home, 'extra'), project = path.join(external, 'Demo');
  fs.mkdirSync(project, { recursive: true });
  fs.mkdirSync(path.join(home, '.santaclaude/agent-bus'), { recursive: true });
  fs.writeFileSync(path.join(home, '.santaclaude/agent-bus/client.json'), JSON.stringify({ projects_root: external }));
  const { resolveBossContext, loadHarnesses } = require('../scripts/render-harness.cjs');
  const { SantaClaudeMod } = require('../mods/claude-mod/dist/index.js');
  t.mock.method(SantaClaudeMod.prototype, 'buildPromptContext', async () => ({ text: 'fixture enrichment' }));
  t.mock.method(runtime, 'queryDashboardJson', async () => null);
  const off = path.join(home, '.santaclaude/boss-mode-off');
  for (const harness of ['agy', 'zcode', 'codex']) {
    const mod = path.join(root, 'mods', `${harness === 'agy' ? 'antigravity' : harness}-mod`);
    const rules = fs.readFileSync(path.join(mod, loadHarnesses().harnesses[harness].rulesRelPath), 'utf8');
    const adapter = require(path.join(mod, 'hooks/adapter.cjs'));
    for (const mode of ['free', 'bypass', 'no_project', 'checker', 'project']) {
      const sid = harness + mode, cwd = mode === 'free' ? home : project;
      process.env.SANTA_ROLE = mode === 'checker' ? 'checker' : 'boss';
      process.env.SANTA_DASHBOARD_CHAT = process.env.SANTA_NO_PROJECT = mode === 'no_project' ? '1' : '0';
      if (mode === 'bypass') fs.writeFileSync(off, ''); else fs.rmSync(off, { force: true });
      const expected = resolveBossContext({ harness, cwd });
      assert.equal(expected.mode, mode);
      const out = await adapter.dispatchHook(harness === 'agy' ? 'PreInvocation' : 'UserPromptSubmit', {
        session_id: sid, conversationId: sid, prompt: 'hi', lastUserInput: 'hi', invocationNum: 1, initialNumSteps: 0, cwd });
      const text = out.hookSpecificOutput?.additionalContext || out.injectSteps?.[0].systemMessage.systemMessage;
      assert.ok(text?.includes('fixture enrichment'), harness + mode);
      assert.ok(text.includes(expected.text));
      if (mode !== 'project') assert.doesNotMatch(rules + text, /in this bound project|Auto-dispatch|Swarm flow/);
      else assert.equal((rules + text).split('in this bound project').length, 2);
      if (mode === 'project') {
        const changed = await adapter.dispatchHook(harness === 'agy' ? 'PreInvocation' : 'UserPromptSubmit', {
          session_id: sid, conversationId: sid, prompt: 'next', lastUserInput: 'next', invocationNum: 1, initialNumSteps: 1, cwd: home });
        const block = changed.hookSpecificOutput?.additionalContext || changed.injectSteps?.[0].systemMessage.systemMessage;
        assert.equal(block, resolveBossContext({ harness, cwd: home }).text);
      }
    }
  }
});

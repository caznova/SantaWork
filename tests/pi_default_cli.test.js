const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const http = require('node:http');
const { execFile, execFileSync } = require('node:child_process');
const execAsync = require('node:util').promisify(execFile);
const { pathToFileURL } = require('node:url');
const { stripInheritedEnv } = require('./helpers/env');

stripInheritedEnv();
const home = fs.mkdtempSync(path.join(os.tmpdir(), 'pi-default-cli-'));
process.env.HOME = home;
delete process.env.CLAUDE_CONFIG_DIR;
test.after(() => fs.rmSync(home, { recursive: true, force: true }));
const dist = path.join(__dirname, '../mods/claude-mod/dist');
const from = name => require(path.join(dist, name));
const { SupervisorBridge } = from('supervisor/supervisorBridge');
const { DAGPipelineRunner } = from('supervisor/dagRunner');
const { PROVIDERS } = from('supervisor/taskProviders');
const { cliFor, backendFor, preparePiAgentDir, resolvePiBinary, hasPiBinary, resolveEffectiveDefaultCli } = from('supervisor/cliBackends');
const badge = model => ({ model, provider: 'a', effort: 'low', backend: '9router' });

test('local state resolves auto language and mesh master without admitting reserved or disabled providers', () => {
  const { findCustomProvider, responseLanguage, meshMasterServicesHost } = from('supervisor/ninerouterEnv');
  const fixture = path.join(home, 'state-fixture');
  const state = path.join(fixture, '.santawork');
  const env = { SANTAWORK_ROOT: fixture, SANTAWORK_CONFIG: path.join(fixture, 'missing.json') };
  assert.equal(responseLanguage(env, fixture), 'English');
  json(path.join(state, 'config.json'), { response_language: ' Auto ' });
  json(path.join(state, 'mesh.json'), { role: 'peer', master_url: 'https://master.example.test:19898' });
  json(path.join(fixture, 'config/santawork.json'), { custom_providers: ['codex', 'disabled', 'enabled'].map(id => ({
    id, enabled: id !== 'disabled', base_url: 'https://provider.example.test',
  })) });
  assert.equal(responseLanguage(env, fixture), 'auto');
  assert.equal(meshMasterServicesHost({}, fixture), 'master.example.test');
  assert.equal(findCustomProvider('codex', { SANTAWORK_ROOT: fixture }, fixture), null);
  assert.equal(findCustomProvider('disabled', { SANTAWORK_ROOT: fixture }, fixture), null);
  assert.equal(findCustomProvider('enabled', { SANTAWORK_ROOT: fixture }, fixture).id, 'enabled');
});
const json = (file, value) => {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, JSON.stringify(value));
};
const read = file => JSON.parse(fs.readFileSync(file, 'utf8'));
const extensionFile = path.join(dist, 'supervisor/piWorkerExtension.js');

test('origin harness detection honors overrides and falls back to the native session', () => {
  const { detectHarness, parentSessionId } = from('memory/memoryContext');
  for (const [key, harness] of Object.entries({ ANTIGRAVITY_CONVERSATION_ID: 'agy', CODEX_THREAD_ID: 'codex',
    CODEX_SESSION_ID: 'codex', PI_SESSION_ID: 'pi', ZCODE_SESSION_ID: 'zcode' })) {
    assert.equal(detectHarness({ [key]: 'sid', SANTA_HARNESS: 'invalid' }), harness);
    assert.equal(parentSessionId({ [key]: 'sid' }), 'sid');
  }
  for (const harness of ['agy', 'claude', 'codex', 'pi', 'zcode']) {
    assert.equal(detectHarness({ SANTA_HARNESS: harness, CODEX_THREAD_ID: 'sid' }), harness);
  }
  assert.equal(detectHarness({}), 'claude');
});

test('default_cli is live, local to gateway models, and safe on a host without pi', () => {
  assert.deepEqual(PROVIDERS, ['a', 'agy', 'muse', 'claude', 'codex']);
  const bridge = Object.create(SupervisorBridge.prototype);
  bridge.configPath = path.join(home, 'policy.json');
  for (const [policy, expected] of [[{}, 'maki'], [{ default_cli: 'pi' }, 'pi'], [{ default_cli: 'maki' }, 'maki'], [{ default_cli: 'other' }, 'maki']]) {
    json(bridge.configPath, { engine_policy: policy });
    assert.equal(bridge.defaultCli(), expected);
  }
  assert.equal(cliFor(badge('example')), 'maki');
  for (const provider of PROVIDERS) assert.equal(backendFor({ provider }, 'pi').cli, provider === 'a' ? 'pi' : provider);
  const env = { HOME: path.join(home, 'resolver'), PATH: '' };
  const makiBin = path.join(env.HOME, '.local/bin/maki');
  fs.mkdirSync(path.dirname(makiBin), { recursive: true }); fs.writeFileSync(makiBin, '#!/bin/sh\n', { mode: 0o700 });
  assert.deepEqual(resolveEffectiveDefaultCli('pi', env), { cli: 'maki', fallbackWarning:
    '⚠️ default_cli is pi, but pi binary is not installed on this host; falling back to maki' });
  const rotation = [badge('cc/claude-opus-5-5'), badge('other')];
  json(bridge.configPath, { engine_policy: { default_cli: 'pi' }, shared_pool: { rotation },
    mode_routes: { fast: { rotation }, pinned: { jobs: { review: rotation } } } });
  const { ModelRouter } = from('supervisor/modelRouter');
  const router = new ModelRouter(bridge.configPath, env.HOME, { env });
  assert.equal(router.effectiveDefaultCliMode(), 'maki');
  for (const mode of ['fast', 'pinned']) {
    assert.deepEqual(router.pool(mode, 'review').map(m => m.model), ['cc/claude-opus-5-5', 'other']);
  }
  assert.equal(router.cliUsable('cc/claude-opus-5-5', 'a', 'pi'), true);
  assert.equal(router.cliUsable('cc/claude-opus-5-5', 'a', 'maki'), true);
  const bin = path.join(env.HOME, '.local/bin/pi');
  fs.writeFileSync(bin, '#!/bin/sh\n', { mode: 0o700 });
  assert.equal(resolvePiBinary(env), bin);
  assert.deepEqual(resolveEffectiveDefaultCli('pi', env), { cli: 'pi' });
});

test('private per-attempt Pi configuration selects the native protocol and never persists the gateway key', () => {
  const secret = 'test-only-gateway-credential';
  const root = path.join(home, 'preparation');
  json(path.join(root, '.claude/settings.json'), { env: { ANTHROPIC_BASE_URL: 'http://settings.test/v1/', ANTHROPIC_AUTH_TOKEN: secret } });
  const config = path.join(root, 'scoped.json'); const mcp = { mcpServers: { one: { command: 'one' } } };
  json(config, mcp);
  const dirs = new Set();
  for (const [model, api, base, context] of [['gpt-6.2-astra[1m]', 'openai-responses', '/v1', 1000000], ['glm-5.3-flash', 'anthropic-messages', '', 200000]]) {
    const scoped = !base;
    const { agentDir, gatewayKey } = preparePiAgentDir(badge(model), { home: root, env: { NINEROUTER_URL: 'http://wrong.test' }, mcpConfigPath: scoped ? config : undefined });
    assert.equal(path.dirname(agentDir), path.join(root, '.santawork/pi-workers')); dirs.add(agentDir);
    const file = path.join(agentDir, 'models.json'); const provider = read(file).providers['a'];
    assert.equal(gatewayKey, secret); assert.ok(!fs.readFileSync(file, 'utf8').includes(secret));
    assert.equal(provider.apiKey, '$SANTA_PI_GATEWAY_KEY'); assert.equal(provider.api, api);
    assert.equal(provider.baseUrl, `http://settings.test${base}`); assert.equal(provider.models[0].id, model);
    assert.equal(provider.models[0].contextWindow, context);
    for (const [p, mode] of [[agentDir, 0o700], [file, 0o600]]) assert.equal(fs.statSync(p).mode & 0o777, mode);
    const mcpFile = path.join(agentDir, 'mcp.json'); assert.equal(fs.existsSync(mcpFile), scoped);
    if (scoped) { assert.deepEqual(read(mcpFile), mcp); assert.equal(fs.statSync(mcpFile).mode & 0o777, 0o600); }
  }
  assert.equal(dirs.size, 2);
});

test('Pi harness maps skill tool names to native tools', () => {
  const { toolNoteForHarness } = from('skills/toolMapping');
  const note = toolNoteForHarness('run_command Read write_file MultiEdit Glob spawn_agent', 'pi');
  for (const target of ['bash', 'read', 'write', 'edit', 'grep/find']) assert.ok(note.includes('→ `' + target + '`'));
  assert.ok(!note.includes('subagent'), 'blocked fan-out tool subagent must not be mapped in Pi skills');
  assert.equal(toolNoteForHarness('Readonly', 'pi'), '');
});

// Run before the runner fixture installs its mock Pi on PATH.
test('real Pi connects to scoped stdio MCP only when explicitly enabled', { skip: !hasPiBinary() }, async t => {
  const dir = fs.mkdtempSync(path.join(home, 'stdio-'));
  const marker = path.join(dir, 'events');
  const server = path.join(dir, 'server.cjs');
  fs.writeFileSync(server, `
const log = method => require('node:fs').appendFileSync(${JSON.stringify(marker)}, method + '\\n');
log('spawn');
require('node:readline').createInterface({input: process.stdin}).on('line', line => {
  const {id, method, params} = JSON.parse(line);
  log(method);
  if (id === undefined) return;
  const result = method === 'initialize' ? {protocolVersion: params.protocolVersion, capabilities: {tools: {}}, serverInfo: {name: 'fixture', version: '1'}} : {tools: []};
  console.log(JSON.stringify({jsonrpc: '2.0', id, result}));
});`);
  const agent = path.join(dir, 'agent');
  json(path.join(agent, 'mcp.json'), { mcpServers: { fixture: { command: process.execPath, args: [server], exposure: 'direct' } } });
  // A local completion lets Pi finish a real turn, including discovery of direct MCP tools.
  const gateway = http.createServer((req, res) => {
    req.resume();
    res.writeHead(200, { 'content-type': 'text/event-stream' });
    res.end('data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n');
  });
  await new Promise((resolve, reject) => gateway.once('error', reject).listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise(resolve => gateway.close(resolve)));
  json(path.join(agent, 'models.json'), { providers: { fixture: { baseUrl: `http://127.0.0.1:${gateway.address().port}/v1`,
    api: 'openai-completions', apiKey: 'dummy', models: [{ id: 'local' }] } } });
  for (const scoped of [false, true]) {
    const run = execAsync(resolvePiBinary(), ['--offline', '--mode', 'json', '--print', '--no-session', '--no-approve', '--no-context-files', '--no-skills', '--no-extensions',
      ...(scoped ? ['-e', 'builtin:mcp'] : ['--no-mcp']), '--model', 'fixture/local', 'Reply ok'], { cwd: dir, timeout: 20000,
      env: { PATH: process.env.PATH, HOME: dir, PI_CODING_AGENT_DIR: agent } });
    run.child.stdin.end();
    await run;
    if (scoped) assert.match(fs.readFileSync(marker, 'utf8'), /^initialize$/m);
    else assert.equal(fs.existsSync(marker), false);
  }
});

test('real runner injects approved memory, worker policy, staged skills, index and scoped MCP into each Pi relay', async () => {
  const repo = path.join(home, 'pi-fixture'); fs.mkdirSync(repo);
  const git = (...args) => execFileSync('git', args, { cwd: repo, stdio: 'pipe' });
  git('init', '-q'); git('-c', 'user.email=test@localhost', '-c', 'user.name=fixture', 'commit', '-qm', 'fixture base', '--allow-empty');
  const allowed = { type: 'stdio', command: 'allowed' };
  json(path.join(repo, '.mcp.json'), { mcpServers: { allowed, excluded: { command: 'excluded' } } });
  json(path.join(home, '.santawork/code-index/pi-fixture.json'), { project_id: 'pi-fixture', worktree_id: 'remote', server_url: 'http://index.test' });
  process.env.SANTA_CODE_INDEX_TOKEN = 'test-index-token';
  json(path.join(home, '.claude/settings.json'), { enabledMcpjsonServers: ['allowed', 'excluded'], env: { ANTHROPIC_AUTH_TOKEN: 'fixture-secret' } });
  const captures = path.join(home, 'attempts.jsonl');
  // A regression must fail locally, not launch a real paid worker from the developer's PATH.
  const bins = path.join(home, 'fixture-bin'); fs.mkdirSync(bins);
  for (const name of ['claude', 'agy', 'muse', 'pi']) fs.writeFileSync(path.join(bins, name), '#!/bin/sh\nexit 99\n', { mode: 0o700 });
  process.env.PATH = bins + path.delimiter + process.env.PATH;
  const pi = path.join(home, 'mock-pi'); process.env.SANTA_PI_BIN = pi;
  fs.writeFileSync(pi, `#!${process.execPath}\n` + String.raw`
const fs = require('node:fs'), path = require('node:path');
const args = process.argv.slice(2), env = process.env, dir = env.PI_CODING_AGENT_DIR;
const mcp = path.join(dir, 'mcp.json'), skill = args[args.indexOf('--skill') + 1];
const stdin = fs.readFileSync(0, 'utf8');
const record = { args, stdin, dir, mcp: fs.existsSync(mcp) ? JSON.parse(fs.readFileSync(mcp)) : null,
  model: env.SANTA_PI_MODEL, badge: env.SANTA_PI_MODEL_BADGE, turns: env.SANTA_PI_MAX_TURNS, gateway: env.SANTA_PI_GATEWAY_KEY === 'fixture-secret',
  index: ['URL','PROJECT','WORKTREE','TOKEN'].map(k => env['SANTA_CODE_INDEX_' + k]),
  staged: fs.readFileSync(path.join(skill, 'manual/SKILL.md'), 'utf8') };
fs.appendFileSync(${JSON.stringify(captures)}, JSON.stringify(record) + '\n');
const emit = ev => console.log(JSON.stringify(ev)), fail = env.SANTA_PI_MODEL === 'glm-first';
emit({type:'session', id:'pi-session'});
emit({type:'message_update', assistantMessageEvent:{type:'text_delta', delta:'transient-delta'}});
emit({type:'message_update', assistantMessageEvent:{type:'thinking_delta', delta:'transient-thought'}});
emit({type:'message_update', assistantMessageEvent:{type:'thinking_end', content:'finished reasoning block'}});
emit({type:'tool_execution_start',toolName:'read'});
emit({type:'tool_execution_end',toolName:'read',result:{content:[{type:'text',text:'tool result'}]}});
emit({type:'message_end',message:{role:'assistant',stopReason:fail?'error':'stop',errorMessage:fail?'upstream disconnected':undefined,content:[{type:'text',text:fail?'partial':'finished'}]}});
emit({type:'agent_settled',aborted:false});
`, { mode: 0o700 });
  const models = ['glm-first','glm-second'].map(badge);
  const bridge = {
    configPath: path.join(home, 'runner-policy.json'), defaultCli: SupervisorBridge.prototype.defaultCli,
    cliConcurrency: () => ({}), stepTimeoutSeconds: 30,
    router: { pool: () => models, next: () => models[0], customProvider: () => null,
      failover: (_mode, _current, tried) => models.find(m => !tried.has(m.model)) },
    mainRepositoryRoot: () => repo, createInstantWorktree: () => repo, releaseWorktree() {}, sendMacNotification() {},
  };
  json(bridge.configPath, { engine_policy: { default_cli: 'pi' } });
  const memory = { mintRunToken: async () => 'run_fixture.secret', recall: async () => ({ results: Array.from({ length: 20 }, (_, i) =>
    ({ id: `m${i}`, text: i ? `background ${i}` : 'Approved fixture memory', scope: 'shared', score: i ? .8 + i / 4000 : .83 })) }) };
  const skills = { resolveSkills: async () => ({ shortlist: [] }), exportSkill: async () => ({
    skill_md: '---\nname: manual\ndescription: Staged fixture\n---\nActual skill body.\n', companion_files: [] }) };
  let globalSync = 0;
  for (const scoped of [true, false]) {
    // The bridge fixture reuses one checkout; give the second pipeline a fresh staging area.
    if (!scoped) fs.rmSync(path.join(repo, '.santa/skills/manual'), { recursive: true });
    const task = { id: 'one', title: 'fixture', type: 'llm_worker', prompt: 'Inspect fixture', skills: ['manual'],
      mcpServers: scoped ? ['allowed'] : [], maxTurns: 7, scope: [], dependsOn: [], status: 'pending', liveLog: [] };
    const pipeline = { pipelineId: `pipe_pi_${scoped}`, name: 'pi', mode: 'fast', status: 'idle', activeModelPool: [], roundRobinIndex: 0, tasks: [task] };
    const runner = new DAGPipelineRunner(bridge, 1, memory, undefined, skills, async () => { globalSync++; return { line: 'unexpected' }; });
    assert.equal(await runner.executePipeline(pipeline, repo), true, task.liveLog.join('\n'));
    const attempts = fs.readFileSync(captures, 'utf8').trim().split('\n').map(x => JSON.parse(x)); fs.unlinkSync(captures);
    assert.deepEqual(attempts.map(a => a.model), models.map(m => m.model)); assert.notEqual(attempts[0].dir, attempts[1].dir);
    assert.deepEqual(attempts.map(a => a.badge), models.map(m => `${m.provider}/${m.model}`));
    const { pipelineSnapshot } = from('supervisor/pipelineState');
    pipeline.launchHarness = 'codex';
    task.jevMeta = { jev_name: 'fixture' };
    const snap = pipelineSnapshot(pipeline, { cwd: repo, sessionId: 'parent' });
    assert.equal(snap.launch_harness, 'codex');
    assert.equal(pipelineSnapshot(pipeline, { cwd: repo, sessionId: 'parent', harness: 'agy' }).launch_harness, 'agy');
    assert.equal(snap.tasks[0].cli, 'pi'); assert.equal(snap.tasks[0].effort, task.modelBadge.effort);
    assert.deepEqual(snap.tasks[0].jev_meta, task.jevMeta);
    assert.deepEqual(snap.tasks[0].attempts.map(a => [a.model, a.cli]), models.map(m => [m.model, 'pi']));
    assert.match(attempts[1].stdin, /SantaClaude Relay Handoff/); assert.match(task.liveLog.join('\n'), /Relay Failover.*glm-second/);
    for (const a of attempts) {
      assert.match(a.stdin, /SantaClaude Memory: approved[\s\S]*Approved fixture memory/);
      assert.match(a.stdin, /SantaClaude Worker Context[\s\S]*fixture base[\s\S]*memory is read-only/);
      assert.match(a.stdin, /SantaClaude Task Skills[\s\S]*manual: Staged fixture/); assert.match(a.staged, /Actual skill body/);
      assert.deepEqual(a.args.slice(a.args.indexOf('--no-skills'), a.args.indexOf('--no-skills') + 3), ['--no-skills', '--skill', path.join(repo, '.santa/skills')]);
      assert.match(a.stdin, /\[SantaClaude Code Index: pi-fixture\] ---\nCLI: /); assert.deepEqual(a.index, ['http://index.test','pi-fixture','remote','test-index-token']);
      assert.ok(a.args.includes('--no-approve'), 'ignore project-local Pi MCP config');
      assert.equal(a.args.includes('--no-mcp'), !scoped); assert.deepEqual(a.mcp, scoped ? { mcpServers: { allowed } } : null);
      assert.ok(a.args.includes('--no-extensions'));
      assert.deepEqual(a.args.filter((_, i) => a.args[i - 1] === '-e'), scoped ? ['builtin:mcp', extensionFile] : [extensionFile]); assert.equal(a.gateway, true); assert.equal(a.turns, '7');
      assert.equal(fs.existsSync(a.dir), false); assert.ok(!a.args.some(arg => arg.includes('Inspect fixture')));
    }
    const log = fs.readFileSync(path.join(home, '.santawork/runs', pipeline.pipelineId, 'one.log'), 'utf8');
    assert.doesNotMatch(log, /"type":"(?:thinking_delta|text_delta)"/);
    assert.match(log, /"type":"thinking_end","content":"finished reasoning block"/);
    for (const type of ['session','message_end','tool_execution_start','tool_execution_end','agent_settled']) assert.ok(log.includes(`"type":"${type}"`));
  }
  assert.equal(globalSync, 0);
});

test('Pi extension imports as a factory, posts tool events, attests the matching bash command and blocks excess turns', { timeout: 5000 }, async t => {
  const posts = []; let received;
  const both = new Promise(resolve => { received = resolve; });
  const server = http.createServer(async (req, res) => {
    let raw = ''; for await (const chunk of req) raw += chunk;
    posts.push({ path: req.url, body: JSON.parse(raw) }); res.writeHead(200); res.end('{}');
    if (posts.length >= 2) received();
  });
  await new Promise((resolve, reject) => server.once('error', reject).listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise(resolve => server.close(resolve)));
  Object.assign(process.env, { SANTA_DASHBOARD_PORT: String(server.address().port), SANTA_PARENT_SESSION: 'parent-1',
    SANTA_TASK_ID: 'worker-1', SANTA_PI_MODEL: 'glm-test', SANTA_PI_MODEL_BADGE: 'a/glm-test', SANTA_PI_MAX_TURNS: '1' });
  const attested = []; const { SantaServicesBridge } = from('services/bridgeClient');
  t.mock.method(SantaServicesBridge.prototype, 'attest', async (att, ms) => { attested.push({ att, ms }); });
  const { default: install } = await import(pathToFileURL(extensionFile).href);
  const handlers = {}; install({ on: (name, fn) => { handlers[name] = fn; } });
  await handlers.turn_start({});
  const event = { toolName: 'bash', toolCallId: 'id-1', input: { command: 'node "/x/dist/index.js" remember --kind fact "gateway restarts via kickstart"' } };
  assert.ok(!(await handlers.tool_call(event))?.block);
  await handlers.tool_execution_end({ toolName: 'bash', toolCallId: 'id-1', result: { content: [{ type: 'text', text: '🧠 saved mem_0123456789abcdef → santaclaude (approved)' }] } });
  await both;
  assert.deepEqual(posts.map(p => p.body.event_type).sort(), ['PostToolUse','PreToolUse']);
  for (const { path: route, body } of posts) {
    assert.equal(route, '/api/events'); assert.equal(body.role, 'swarm'); assert.equal(body.session_id, 'parent-1');
    assert.equal(body.agent_id, 'parent-1:w-worker'); assert.equal(body.model, 'a/glm-test'); assert.equal(body.worker_cli, 'pi'); assert.equal(body.tool_name, 'bash');
  }
  assert.deepEqual(JSON.parse(posts.find(p => p.body.event_type === 'PreToolUse').body.tool_input), event.input);
  assert.equal(attested.length, 1); assert.equal(attested[0].ms, 1200); assert.equal(attested[0].att.actor_kind, 'swarm');
  assert.equal(attested[0].att.session_id, 'parent-1'); assert.equal(attested[0].att.agent_id, posts[0].body.agent_id);
  await handlers.turn_start({}); assert.deepEqual(await handlers.tool_call(event), { block: true, reason: 'maxTurns reached' });
});

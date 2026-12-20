'use strict';

// Exercise the installed package and the real compiled Core; only service endpoints are fixtures.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const http = require('node:http');
const readline = require('node:readline');
const { spawn, execFileSync } = require('node:child_process');
const { setTimeout: sleep } = require('node:timers/promises');
const mod = path.resolve(__dirname, '..'), root = path.resolve(mod, '../..');
const { PURPOSES, renderBossSystemPrompt } = require(path.join(root, 'scripts/render-harness.cjs'));
const names = Object.keys(PURPOSES).map(cmd => `santa-${cmd}`).sort();
const read = file => fs.readFileSync(file, 'utf8');
const write = fs.writeFileSync;
const markerPath = (home, sid) => path.join(home, '.santawork/sessions',
  require('../../claude-mod/dist/harness/harnessRuntime').sessionKey('first-turn', 'pi', sid) + '.seen');
const mkdir = dir => fs.mkdirSync(dir, { recursive: true });
const fixture = t => {
  const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'santa-pi-')));
  t.after(() => fs.rmSync(home, { recursive: true, force: true }));
  const agent = path.join(home, 'custom pi'), cwd = path.join(home, 'projects', 'Sample');
  const bin = path.join(home, 'bin'); mkdir(bin); mkdir(agent); mkdir(cwd);
  // The real status CLI opens a browser when no pipeline is running.
  write(path.join(bin, 'open'), '#!/bin/sh\nexit 0\n', { mode: 0o755 });
  write(path.join(bin, 'osascript'), '#!/bin/sh\ntouch "$HOME/osascript-called"\n', { mode: 0o755 });
  const env = { HOME: home, PATH: bin + path.delimiter + process.env.PATH, PI_CODING_AGENT_DIR: agent,
    SHELL: '/bin/bash', PI_SKIP_VERSION_CHECK: '1',
    SANTA_NO_SPAWN_DAEMONS: '1', SANTA_WORKER_MEMORY_TOKEN: 'fixture-token' };
  const install = () => execFileSync(path.join(mod, 'scripts/install-plugin.sh'), { env, cwd, stdio: 'pipe' });
  return { home, cwd, agent, env, install };
};
function configureCore(env) {
  const core = [root, process.env.SANTACLAUDE_ROOT, path.resolve(root, '../..')]
    .find(p => p && fs.existsSync(path.join(p, 'mods/claude-mod/dist/index.js')));
  assert.ok(core, 'Build mods/claude-mod or point SANTACLAUDE_ROOT at a built checkout');
  Object.assign(env, { SANTACLAUDE_ROOT: root, SANTA_CLAUDE_MOD_ROOT: path.join(core, 'mods/claude-mod'),
    SANTA_CLAUDE_MOD_DIST: path.join(core, 'mods/claude-mod/dist') });
  return path.join(env.SANTA_CLAUDE_MOD_DIST, 'index.js');
}
async function until(what, check, timeout = 10000) {
  const end = Date.now() + timeout;
  do { const value = check(); if (value) return value; await sleep(25); } while (Date.now() < end);
  assert.fail(`Timed out: ${what}`);
}
async function services(t, env, completion) {
  const calls = [];
  const srv = http.createServer(async (req, res) => {
    try {
      let raw = ''; for await (const part of req) raw += part;
      const body = raw ? JSON.parse(raw) : {};
      calls.push({ url: req.url, method: req.method, body, headers: req.headers });
      let reply;
      switch (req.url) {
        case '/api/status': reply = { status: 'ok' }; break;
        case '/api/session/register': reply = { n: 7, ok: true }; break;
        case '/api/events': case '/api/central/worker-memory/v1/knowledge/attestations': reply = { ok: true }; break;
        case '/api/central/worker-memory/v1/santa/recall': reply = { results: [] }; break;
        case '/api/central/skill-resolver/rpc': reply = ({ inventory_get: { skills: [] }, learn_skill: { status: 'ok' },
          resolve: { shortlist: [{ id: 'fixture', score: 0.95, selector: 'jev_choice' }] },
          export: { skill_id: 'fixture', skill_md: '# Fixture resolver context', companion_files: [] } })[body.action] || {}; break;
        case '/v1/chat/completions': if (completion) return completion(body, res); break;
      }
      res.writeHead(reply ? 200 : 404, { 'Content-Type': 'application/json' }); res.end(JSON.stringify(reply || {}));
    } catch (err) { res.writeHead(500); res.end(String(err)); }
  });
  await new Promise((ok, fail) => srv.once('error', fail).listen(0, '127.0.0.1', ok));
  t.after(() => new Promise(ok => { srv.close(ok); srv.closeAllConnections(); }));
  const port = String(srv.address().port);
  Object.assign(env, { SANTAWORK_PORT: port });
  return { calls, url: `http://127.0.0.1:${port}/v1` };
}

test('package, rendered rules and all fourteen skills have no drift', () => {
  execFileSync(process.execPath, ['scripts/render-harness.cjs', '--harness', 'pi', '--out', 'mods/pi-mod', '--check'], { cwd: root });
  const pkg = JSON.parse(read(path.join(mod, 'package.json')));
  assert.equal(pkg.name, 'santaclaude'); assert.equal(pkg.version, '1.3.51'); assert.equal(pkg.private, true);
  assert.deepEqual(pkg.keywords, ['pi-package']); assert.deepEqual(pkg.pi, {
    extensions: ['./extensions/santaclaude/index.js'], skills: ['./skills'], changelogPath: '' });
  assert.equal(names.length, 14); assert.deepEqual(fs.readdirSync(path.join(mod, 'skills')).sort(), names);
  for (const name of names) assert.match(read(path.join(mod, 'skills', name, 'SKILL.md')), new RegExp(`^---\\nname: ${name}\\ndescription: .+`, 'm'));
  assert.equal(read(path.join(mod, 'assets/logo.svg')), read(path.join(root, 'mods/codex-mod/assets/logo.svg')));
});

test('installer preserves settings and surrounding rules, links resources idempotently and refuses collisions', t => {
  const { agent, install } = fixture(t), rules = path.join(agent, 'AGENTS.md'), settings = path.join(agent, 'settings.json');
  const old = '{ "defaultModel": "mine", "defaultProvider": "keep", "enabledModels": ["x"], "other": {} }\r\n';
  const prefix = 'user rules  \r\n\r\n', suffix = '\r\n\r\nผู้ใช้  ';
  write(settings, old); write(rules, prefix + '<!-- SANTACLAUDE:START -->\nobsolete\n<!-- SANTACLAUDE:END -->' + suffix);
  install(); const first = read(rules); install(); assert.equal(read(rules), first); assert.equal(read(settings), old);
  assert.ok(first.startsWith(prefix + '<!-- SANTACLAUDE:START -->')); assert.ok(first.endsWith('<!-- SANTACLAUDE:END -->' + suffix));
  assert.ok(first.includes(read(path.join(mod, 'AGENTS.md')).trimEnd())); assert.ok(!first.includes('obsolete'));
  for (const rel of ['extensions/santaclaude', ...names.map(n => 'skills/' + n)]) {
    const dst = path.join(agent, rel); assert.ok(fs.lstatSync(dst).isSymbolicLink());
    assert.equal(fs.realpathSync(dst), fs.realpathSync(path.join(mod, rel)));
  }
  for (const rel of ['extensions/santaclaude', 'skills/santa-remember']) {
    const dst = path.join(agent, rel); fs.unlinkSync(dst); mkdir(dst); write(path.join(dst, 'mine'), 'keep');
    assert.throws(install); assert.equal(read(path.join(dst, 'mine')), 'keep'); fs.rmSync(dst, { recursive: true }); install();
  }
});

test('Boss lifecycle, command dispatch, attestation, prompt enrichment, fan-out guard and Stop spool', async t => {
  const { home, agent, cwd, env } = fixture(t), cli = configureCore(env);
  const { calls } = await services(t, env);
  const oldEnv = process.env, oldCwd = process.cwd(); process.env = env; process.chdir(cwd);
  t.after(() => { process.chdir(oldCwd); process.env = oldEnv; });
  const bus = path.join(home, '.santawork/agent-bus'); mkdir(path.join(bus, 'deliver'));
  write(path.join(bus, 'client.json'), '{"enabled":true}');
  const spool = () => read(path.join(bus, 'spool.jsonl')).trim().split('\n').map(JSON.parse);
  const factory = require('../extensions/santaclaude/index.js');
  const hooks = new Map(), commands = new Map(), messages = [], statuses = [];
  const pi = { on: (name, cb) => hooks.set(name, cb), registerCommand: (name, def) => commands.set(name, def),
    sendUserMessage: (...args) => messages.push(args), getSessionName: () => 'Fixture session' };
  process.env.SANTA_SWARM = '1'; factory(pi); assert.deepEqual([...hooks.keys()], ['tool_call', 'before_agent_start']); assert.equal(commands.size, 0);
  assert.deepEqual(hooks.get('before_agent_start')({systemPrompt: 'Base<!-- SANTACLAUDE:START -->old policy<!-- SANTACLAUDE:END -->'}), {systemPrompt: 'Base'});
  delete process.env.SANTA_SWARM; factory(pi); assert.deepEqual([...commands.keys()].sort(), names);
  const sid = 'pi-test-123', ctx = { cwd, hasUI: true, ui: { setStatus: (...args) => statuses.push(args) },
    model: { provider: 'test', id: 'fixture' }, isIdle: () => true,
    sessionManager: { getSessionId: () => sid, getSessionFile: () => path.join(home, 'session.jsonl') } };
  const emit = (name, data = {}, context = ctx) => hooks.get(name)(data, context);
  await emit('session_start'); assert.equal(process.env.PI_SESSION_ID, sid); assert.equal(process.env.CLAUDE_CODE_SESSION_ID, sid);
  assert.deepEqual(calls.find(r => r.url === '/api/session/register')?.body, { harness: 'pi', session_id: sid, title: 'Fixture session', renew: false });
  assert.deepEqual(statuses, [['santaclaude', '🎅 SantaClaude #7']]);
  // Registry roots (santa.profile.json) come first; the PI_CODING_AGENT_DIR override stays registered.
  const skillSources = process.env.SANTACLAUDE_SKILL_SOURCES.split(path.delimiter);
  assert.ok(skillSources.includes(path.join(agent, 'skills')), 'PI_CODING_AGENT_DIR override stays registered');
  assert.equal(skillSources[0], path.join(home, '.pi/agent/skills'));
  for (const name of names) assert.equal(commands.get(name).description, PURPOSES[name.slice(6)]);
  await commands.get('santa-status').handler('', ctx);
  assert.deepEqual(messages.pop(), ['/skill:santa-status', { expandPromptTemplates: true }]);
  await commands.get('santa-remember').handler('first fact', { ...ctx, isIdle: () => false });
  assert.deepEqual(messages.pop(), ['/skill:santa-remember first fact', { expandPromptTemplates: true, deliverAs: 'followUp' }]);
  assert.deepEqual(await emit('input', { text: '/skill:santa-remember first fact', source: 'extension' }), { action: 'continue' });
  assert.deepEqual(await emit('input', { text: '/skill:santa-remember second fact', source: 'interactive' }), { action: 'continue' });
  const attest = () => calls.filter(r => ['/api/central/worker-memory/v1/knowledge/attestations'].includes(r.url));
  const sha = require(path.join(env.SANTA_CLAUDE_MOD_DIST, 'memory/attest.js')).textSha;
  assert.deepEqual(attest().map(r => [r.body.kind, r.body.actor_kind, r.body.session_id, r.body.text_sha, r.headers.authorization]),
    ['first fact', 'second fact'].map(text => ['human_typed', 'boss_human', sid, sha(text), 'Bearer fixture-token']));
  const boss = '[SantaClaude Smart Boss Mode]', prompt = 'Find deployment instructions for the fixture project';
  await emit('before_agent_start', { prompt: '/santa-status', systemPrompt: 'Base ' + boss, turnId: 'status' });
  await emit('agent_settled', { turnId: 'status' });
  assert.equal(fs.existsSync(markerPath(home, sid)), false);
  const marker = markerPath(home, sid);
  const proto = require(cli).SantaClaudeMod.prototype;
  const delivery = path.join(bus, 'deliver', sid + '.json');
  const mail = JSON.stringify({ v: 1, session_id: sid, items: [{ id: 'retry', text: 'retry mail' }] });
  write(delivery, mail);
  const build = t.mock.method(proto, 'buildPromptContext', async () => { throw Error('offline'); });
  assert.equal((await emit('before_agent_start', { prompt, turnId: 'offline' })).message, undefined);
  await emit('agent_settled', { turnId: 'offline' });
  assert.equal(read(delivery), mail);
  assert.ok(!fs.existsSync(marker));
  build.mock.restore();
  const dropped = await emit('before_agent_start', { prompt });
  assert.match(dropped.message.content, /SantaClaude Policy:/);
  assert.match(dropped.message.content, /retry mail/);
  assert.equal(JSON.parse(read(marker)).status, 'publishing');
  await emit('session_shutdown');
  assert.equal(read(delivery), mail);
  assert.ok(!fs.existsSync(marker));
  const recap = `  Mail from fixture\r\nงาน\n${require('../../../templates/prompts.json').mailToolsLine}`;
  write(path.join(bus, 'deliver', sid + '.json'), JSON.stringify({ v: 1, session_id: sid, items: [{ id: 'm1', text: recap }] }));
  const turn = await emit('before_agent_start', { prompt, systemPrompt: 'Base ' + boss });
  assert.equal(turn.message.customType, 'santaclaude-context'); assert.equal(turn.message.display, false);
  assert.ok(turn.systemPrompt === undefined || turn.systemPrompt === 'Base ' + boss);
  const plans = path.join(home, 'work/sample-work/plans');
  assert.ok(turn.message.content.includes(`[SantaClaude Project Paths: plans_dir=${plans}; santa_cli=${cli}]`));
  assert.ok(turn.message.content.startsWith(recap + '\n\n'));
  assert.match(turn.message.content, /Fixture resolver context/);
  assert.match(turn.message.content, /SantaClaude Policy:/);
  assert.equal(JSON.parse(read(marker)).status, 'publishing');
  assert.ok(!spool().some(r => r.type === 'delivered'));
  await emit('message_start', { message: turn.message });
  assert.equal(spool().filter(r => r.type === 'delivered').length, 1);
  assert.equal(JSON.parse(read(marker)).status, 'completed');
  assert.ok(fs.statSync(plans).isDirectory()); assert.ok(fs.existsSync(markerPath(home, sid)));
  assert.ok(spool().some(r => r.hook_event_name === 'UserPromptSubmit' && r.session_id === sid));
  const second = await emit('before_agent_start', { prompt, systemPrompt: 'Base' });
  assert.ok(second.systemPrompt.startsWith('Base')); assert.ok(second.systemPrompt.includes(boss)); assert.doesNotMatch(second.message.content, /SantaClaude Project Paths/);
  const event = { toolName: 'bash', toolCallId: 'tool-1', input: { command: `node "${cli}" remember "fact"` } };
  await emit('tool_call', event); assert.equal(event.input.command, `CLAUDE_CODE_SESSION_ID=${sid} node "${cli}" remember "fact"`);
  const mem = 'mem_0123456789abcdef'; await emit('tool_execution_end', { toolName: 'bash', toolCallId: event.toolCallId,
    result: { content: [{ type: 'text', text: `saved ${mem} (approved) Bearer dummy-secret` }] } });
  await until('remember CLI attestation', () => attest().some(r => r.body.kind === 'hook_attested' && r.body.actor_kind === 'boss_model' && r.body.session_id === sid && r.body.mem_id === mem));
  const post = await until('redacted post telemetry', () => calls.find(r => r.url === '/api/events' && r.body.event_type === 'PostToolUse'));
  assert.match(post.body.tool_output, /saved mem_/); assert.doesNotMatch(post.body.tool_output, /dummy-secret/);
  const free = await emit('before_agent_start', { prompt: '/santa-status', systemPrompt: 'Base' }, { ...ctx, cwd: home });
  assert.match(free.systemPrompt, /SantaClaude Free Session/);
  assert.doesNotMatch(free.systemPrompt, /Swarm flow|in this bound project/);
  const fanout = { toolName: 'subagent', toolCallId: 'sub', input: {} };
  assert.equal((await emit('tool_call', fanout)).block, true); assert.notEqual((await emit('tool_call', fanout, { ...ctx, cwd: home }))?.block, true);
  write(path.join(home, '.santawork/boss-mode-off'), ''); assert.notEqual((await emit('tool_call', fanout))?.block, true);
  await emit('agent_settled'); await until('v2 Stop event', () => spool().some(r => r.hook_event_name === 'Stop' && r.session_id === sid && r.santa?.v === 2));
  assert.ok(!fs.existsSync(path.join(home, 'osascript-called')), 'agent_settled must not invoke osascript');
});

test('overlapping Pi publications settle only their own first context and mail', async t => {
  const { home, cwd, env } = fixture(t), cli = configureCore(env);
  const previous = process.env;
  process.env = env;
  t.after(() => { process.env = previous; });
  const hooks = {}, sid = 'overlap', ctx = { cwd, sessionManager: { getSessionId: () => sid } };
  const bus = path.join(home, '.santawork/agent-bus'), dir = path.join(bus, 'deliver');
  mkdir(dir);
  write(path.join(bus, 'client.json'), '{"enabled":true}');
  const deliver = id => write(path.join(dir, sid + '.json'), JSON.stringify({ v: 1, session_id: sid, items: [{ id, text: id }] }));
  const marker = () => JSON.parse(read(markerPath(home, sid)));
  const build = t.mock.method(require(cli).SantaClaudeMod.prototype, 'buildPromptContext', async (_, { firstTurn }) => ({ text: firstTurn ? 'FIRST' : 'NEXT' }));
  require('../extensions/santaclaude')({ on: (name, fn) => { hooks[name] = fn; }, registerCommand() {} });
  const start = async turnId => (await hooks.before_agent_start({ prompt: 'hello', systemPrompt: 'Base', turnId }, ctx)).message;
  const settle = event => {
    env.SANTA_DASHBOARD_CHAT = '1';
    hooks.agent_settled(event, ctx);
    delete env.SANTA_DASHBOARD_CHAT;
  };
  deliver('mail-A');
  const a = await start();
  const [file] = fs.readdirSync(dir);
  assert.match(a.content, /mail-A.*FIRST/s);
  deliver('mail-B');
  const b = await start();
  assert.match(b.content, /mail-B.*NEXT/s);
  hooks.message_start({ message: b }, ctx);
  settle({ aborted: false });
  settle({ aborted: true });
  settle({ publication: b.details.publication });
  assert.equal(marker().status, 'publishing');
  assert.equal(marker().token, a.details.publication);
  assert.ok(fs.existsSync(path.join(dir, file)));
  assert.ok(!fs.existsSync(path.join(dir, sid + '.json')));
  assert.equal((await start()).content, 'NEXT');
  const delivered = () => read(path.join(bus, 'spool.jsonl')).trim().split('\n').map(JSON.parse).filter(x => x.type === 'delivered');
  assert.equal(delivered().length, 1);
  assert.notEqual(delivered()[0].file, file);
  hooks.message_start({ message: a }, ctx);
  hooks.session_shutdown({}, ctx);
  assert.equal(marker().status, 'completed');
  assert.equal(delivered()[1].file, file);
  deliver('mail-D');
  const d = await start('D');
  settle({ turnId: 'E', aborted: true });
  settle({ turnId: 'E', publication: d.details.publication, aborted: true });
  assert.ok(!fs.existsSync(path.join(dir, sid + '.json')));
  settle({ turnId: 'D', aborted: true });
  assert.equal((await start('retry')).content, d.content);
  hooks.session_shutdown({}, ctx);
  assert.ok(fs.existsSync(path.join(dir, sid + '.json')));
  const truncated = await start('truncated');
  hooks.message_start({ message: { ...truncated, content: 'partial' } }, ctx);
  settle({ turnId: 'truncated', aborted: true });
  hooks.session_shutdown({}, ctx);
  assert.ok(!fs.existsSync(path.join(dir, sid + '.json')));
  assert.equal(delivered().length, 2);
  let finish;
  deliver('mail-slow');
  build.mock.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
  const slow = start('slow');
  hooks.session_shutdown({}, ctx);
  finish({ text: 'late' });
  assert.equal(await slow, undefined);
  assert.ok(fs.existsSync(path.join(dir, sid + '.json')));
});

test('anonymous Pi abort cannot release managed mail across started or claimless turns', async t => {
  const { home, cwd, env } = fixture(t), cli = configureCore(env);
  const previous = process.env;
  process.env = env;
  t.after(() => { process.env = previous; });
  const hooks = {}, bus = path.join(home, '.santawork/agent-bus'), dir = path.join(bus, 'deliver');
  mkdir(dir);
  write(path.join(bus, 'client.json'), '{"enabled":true}');
  t.mock.method(require(cli).SantaClaudeMod.prototype, 'buildPromptContext', async (_, { firstTurn }) => ({ text: firstTurn ? 'FIRST' : 'NEXT' }));
  require('../extensions/santaclaude')({ on: (name, fn) => { hooks[name] = fn; }, registerCommand() {} });
  const single = { cwd, sessionManager: { getSessionId: () => 'single' } };
  const first = async () => (await hooks.before_agent_start({ prompt: 'hello' }, single)).message;
  const cancelled = await first();
  assert.match(cancelled.content, /FIRST/);
  env.SANTA_DASHBOARD_CHAT = '1';
  hooks.agent_settled({ aborted: true }, single);
  delete env.SANTA_DASHBOARD_CHAT;
  const retry = await first();
  assert.match(retry.content, /FIRST/);
  hooks.message_start({ message: cancelled }, single);
  assert.equal(JSON.parse(read(markerPath(home, 'single'))).token, retry.details.publication);
  hooks.message_start({ message: retry }, single);
  hooks.session_shutdown({}, single);
  for (const before of [true, false]) for (const started of [true, false]) {
    const sid = `race-${before}-${started}`, ctx = { cwd, sessionManager: { getSessionId: () => sid } };
    const deliver = text => write(path.join(dir, sid + '.json'), JSON.stringify({ v: 1, managed: true, session_id: sid, items: [{ id: text, text }] }));
    const start = async prompt => (await hooks.before_agent_start({ prompt }, ctx))?.message;
    const other = async () => {
      if (started) deliver('mail-B');
      const b = await start('/santa-run');
      if (started) hooks.message_start({ message: b }, ctx);
      else assert.equal(b, undefined);
    };
    if (before) await other();
    deliver('mail-A');
    const a = await start('A');
    assert.match(a.content, /mail-A.*FIRST/s);
    const file = fs.readdirSync(dir).find(f => f.startsWith(sid + '.') && read(path.join(dir, f)).includes('mail-A'));
    if (!before) await other();
    env.SANTA_DASHBOARD_CHAT = '1';
    hooks.agent_settled({ aborted: true }, ctx);
    delete env.SANTA_DASHBOARD_CHAT;
    assert.ok(fs.existsSync(path.join(dir, file)));
    assert.equal((await start('C')).content, 'NEXT');
    hooks.message_start({ message: a }, ctx);
    hooks.message_start({ message: a }, ctx);
    hooks.session_shutdown({}, ctx);
    assert.equal(JSON.parse(read(markerPath(home, sid))).status, 'completed');
    assert.equal(read(path.join(bus, 'spool.jsonl')).trim().split('\n').map(JSON.parse).filter(r => r.file === file).length, 1);
  }
  // Completed claimless anonymous overlap must drain cleanly so a subsequent independent turn can cancel & retry.
  const freshSid = 'drained-cohort', freshCtx = { cwd, sessionManager: { getSessionId: () => freshSid } };
  assert.equal((await hooks.before_agent_start({ prompt: '/santa-run' }, freshCtx))?.message, undefined);
  assert.equal((await hooks.before_agent_start({ prompt: '/santa-status' }, freshCtx))?.message, undefined);
  env.SANTA_DASHBOARD_CHAT = '1';
  hooks.agent_settled({}, freshCtx);
  hooks.agent_settled({}, freshCtx);
  delete env.SANTA_DASHBOARD_CHAT;
  write(path.join(dir, freshSid + '.json'), JSON.stringify({ v: 1, managed: true, session_id: freshSid, items: [{ id: 'fresh-mail', text: 'fresh-mail' }] }));
  const firstMsg = (await hooks.before_agent_start({ prompt: 'work' }, freshCtx))?.message;
  assert.match(firstMsg.content, /fresh-mail.*FIRST/s);
  env.SANTA_DASHBOARD_CHAT = '1';
  hooks.agent_settled({ aborted: true }, freshCtx);
  delete env.SANTA_DASHBOARD_CHAT;
  assert.ok(fs.readdirSync(dir).some(f => f.startsWith(freshSid + '.') && f.endsWith('.released')));
  const retriedMsg = (await hooks.before_agent_start({ prompt: 'work again' }, freshCtx))?.message;
  assert.match(retriedMsg.content, /FIRST/);
  hooks.message_start({ message: retriedMsg }, freshCtx);
  hooks.session_shutdown({}, freshCtx);
});

test('Dashboard Chat attaches once and keeps Boss features without duplicating dashboard work', async t => {
  const { home, cwd, env } = fixture(t), cli = configureCore(env);
  const { calls } = await services(t, env);
  delete env.SANTA_NO_SPAWN_DAEMONS;
  env.SANTA_DASHBOARD_CHAT = '1';
  const oldEnv = process.env, oldCwd = process.cwd(); process.env = env; process.chdir(cwd);
  t.after(() => { process.chdir(oldCwd); process.env = oldEnv; });

  const events = new (require('node:events').EventEmitter)();
  const factory = require('../extensions/santaclaude/index.js');
  function attach() {
    const hooks = new Map(), commands = [];
    factory({ events, on: (name, cb) => hooks.set(name, cb), registerCommand: name => commands.push(name) });
    return { hooks, commands };
  }
  const { hooks, commands } = attach(), duplicate = attach();
  assert.deepEqual(commands.sort(), names);
  assert.equal(duplicate.hooks.size, 0); assert.equal(duplicate.commands.length, 0);

  const sid = 'pi-dashboard-test', ctx = { cwd, hasUI: true, ui: { setStatus: () => assert.fail('unexpected footer') },
    sessionManager: { getSessionId: () => sid } };
  const emit = (name, data = {}) => hooks.get(name)(data, ctx);
  await emit('session_start');
  assert.deepEqual(calls.map(r => r.url), ['/api/session/register']);
  assert.equal(calls[0].body.session_id, sid);
  assert.equal(env.PI_SESSION_ID, sid); assert.equal(env.CLAUDE_CODE_SESSION_ID, sid);
  assert.ok(env.SANTACLAUDE_SKILL_SOURCES.split(path.delimiter).includes(path.join(env.PI_CODING_AGENT_DIR, 'skills')));

  const bus = path.join(home, '.santawork/agent-bus'), spool = path.join(bus, 'spool.jsonl');
  mkdir(path.join(bus, 'deliver')); write(path.join(bus, 'client.json'), '{"enabled":true}');
  const delivery = path.join(bus, 'deliver', sid + '.json');
  const mail = JSON.stringify({ v: 1, session_id: sid, items: [{ id: 'm1', text: 'Dashboard mail' }] });
  write(delivery, mail);
  const checker = renderBossSystemPrompt('pi', { role: 'checker', channel: 'dashboard', cwd });
  assert.equal(await emit('before_agent_start', { prompt: 'Verify this result', systemPrompt: checker }), undefined);
  assert.equal(fs.existsSync(path.join(home, 'work/sample-work/plans')), false);
  const marker = markerPath(home, sid);
  const recap = `  peer recap\r\nงาน\n${require('../../../templates/prompts.json').mailToolsLine}`;
  const fallback = recap + '\nIn Pi, use bash, read, write and edit directly.';
  const start = () => emit('before_agent_start', { prompt: fallback,
    systemPrompt: `Base [SantaClaude Smart Boss Mode] ${path.join(home, 'work/sample-work/plans')}` });
  const [abandoned, parallel] = await Promise.all([start(), start()]);
  assert.match(abandoned.message.content, /SantaClaude Policy:/);
  assert.doesNotMatch(parallel.message.content, /SantaClaude Policy:/);
  await emit('agent_settled', { aborted: true, publication: abandoned.message.details.publication });
  assert.ok(!fs.existsSync(marker));
  const proto = require(cli).SantaClaudeMod.prototype;
  let resume;
  const slow = t.mock.method(proto, 'buildPromptContext', () => new Promise(resolve => { resume = resolve; }));
  const suspended = start();
  slow.mock.restore();
  write(marker, JSON.stringify({ ...JSON.parse(read(marker)), expiresAt: Date.now() - 1 }));
  const stale = await start();
  resume({ text: 'expired context' });
  assert.equal((await suspended).message, undefined);
  const now = Date.now();
  const clock = t.mock.method(Date, 'now', () => now + 31_000);
  const replacement = await start();
  clock.mock.restore();
  assert.doesNotMatch(replacement.message.content, /SantaClaude Policy:/);
  assert.match(stale.message.content, /SantaClaude Policy:/);
  await emit('message_start', { message: { ...stale.message, content: 'truncated' } });
  await emit('message_start', { message: replacement.message });
  assert.equal(JSON.parse(read(marker)).status, 'publishing');
  const turn = stale;
  assert.ok(calls.some(r => r.url === '/api/central/skill-resolver/rpc' && r.body.payload?.query === fallback));
  assert.equal(turn.systemPrompt, undefined);
  assert.doesNotMatch(turn.message.content, /SantaClaude Project Paths/);
  assert.ok(fs.statSync(path.join(home, 'work/sample-work/plans')).isDirectory());
  assert.match(turn.message.content, /Fixture resolver context/); assert.doesNotMatch(turn.message.content, /Dashboard mail/);
  assert.equal(read(delivery), mail); assert.equal(fs.existsSync(spool), false);
  await emit('message_start', { message: turn.message });
  assert.equal(JSON.parse(read(marker)).status, 'completed');

  const command = `node "${cli}" remember "fact"`, bash = { toolName: 'bash', toolCallId: 'bash-1', input: { command } };
  await emit('tool_call', bash);
  assert.equal(bash.input.command, `CLAUDE_CODE_SESSION_ID=${sid} ${command}`);
  assert.equal((await emit('tool_call', { toolName: 'subagent', input: {} })).block, true);
  const mem = 'mem_0123456789abcdef';
  await emit('tool_execution_end', { toolName: 'bash', toolCallId: bash.toolCallId,
    result: { content: [{ type: 'text', text: `saved ${mem} (approved) Bearer dummy-secret` }] } });
  const event = type => calls.find(r => r.url === '/api/events' && r.body.event_type === type && r.body.tool_name === 'bash' && r.body.session_id === sid)?.body;
  const pre = await until('dashboard bash pre event', () => event('PreToolUse'));
  assert.equal(JSON.parse(pre.tool_input).command, bash.input.command);
  const post = await until('dashboard bash post event', () => event('PostToolUse'));
  assert.ok(post.tool_output.includes(mem)); assert.doesNotMatch(post.tool_output, /dummy-secret/);
  await until('dashboard bash attestation', () => calls.some(r => ['/api/central/worker-memory/v1/knowledge/attestations'].includes(r.url) &&
    r.body.kind === 'hook_attested' && r.body.actor_kind === 'boss_model' && r.body.session_id === sid && r.body.mem_id === mem));

  // Reject a detached writer synchronously rather than racing its spool append.
  t.mock.method(require('node:child_process').ChildProcess.prototype, 'spawn', () => assert.fail('unexpected settled subprocess'));
  await emit('agent_settled'); assert.equal(fs.existsSync(spool), false);
});

test('Pi RPC: discovers installed commands, receives footer status, executes a real bash turn and publishes events', {
  skip: require('node:child_process').spawnSync('which', ['pi']).status !== 0 && 'pi binary not on PATH',
}, async t => {
  const { home, cwd, agent, env, install } = fixture(t), cli = configureCore(env);
  const command = `node "${cli}" status`;
  const { calls, url } = await services(t, env, (body, res) => {
    const done = body.messages.some(m => m.role === 'tool');
    const delta = done ? { role: 'assistant', content: 'Done.' } : { role: 'assistant', tool_calls: [{ index: 0,
      type: 'function', id: 'call_status', function: { name: 'bash', arguments: JSON.stringify({ command }) } }] };
    const chunk = (delta, finish_reason) => `data: ${JSON.stringify({ id: 'chatcmpl-fixture', object: 'chat.completion.chunk',
      created: 1, model: 'fixture', choices: [{ index: 0, delta, finish_reason }] })}\n\n`;
    res.writeHead(200, { 'Content-Type': 'text/event-stream' });
    res.end(chunk(delta, null) + chunk({}, done ? 'stop' : 'tool_calls') + 'data: [DONE]\n\n');
  });
  install(); write(path.join(agent, 'models.json'), JSON.stringify({ providers: { localfixture: { baseUrl: url, api: 'openai-completions',
    apiKey: 'mock-key', models: [{ id: 'fixture', name: 'Test fixture', reasoning: false, input: ['text'], contextWindow: 65536, maxTokens: 256 }] } } }));
  const child = spawn('pi', ['--mode', 'rpc', '--no-session', '--offline', '--provider', 'localfixture', '--model', 'fixture'], { cwd, env, stdio: ['pipe', 'pipe', 'pipe'] });
  const closed = new Promise(resolve => child.once('close', resolve));
  t.after(async () => { if (child.exitCode === null && !child.signalCode) child.kill('SIGKILL'); await closed; });
  let failure, stderr = ''; const records = [];
  child.once('error', err => { failure = err; }); child.stderr.on('data', s => { stderr += s; });
  child.stdin.on('error', err => { failure = err; });
  readline.createInterface({ input: child.stdout, crlfDelay: Infinity }).on('line', line => {
    try { records.push(JSON.parse(line)); } catch { failure = Error(`Invalid RPC stdout: ${line}`); }
  });
  const wait = async (label, predicate) => {
    try { return await until(label, () => { if (failure) throw failure; if (child.exitCode !== null) throw Error(`Pi exited ${child.exitCode}`); return records.find(predicate); }, 20000); }
    catch (err) { throw new Error(`${err.message}\nRPC events: ${records.map(r => r.type)}\n${stderr}`, { cause: err }); }
  };
  const send = obj => child.stdin.write(JSON.stringify(obj) + '\n');
  send({ id: '1', type: 'get_commands' }); const response = await wait('get_commands', r => r.type === 'response' && r.id === '1');
  assert.ok(response.success, response.error);
  for (const name of names) for (const [id, source] of [[name, 'extension'], ['skill:' + name, 'skill']]) {
    assert.ok(response.data.commands.some(c => c.name === id && c.source === source), `Missing ${source} ${id}`);
  }
  await wait('Pi RPC-compatible status', r => r.type === 'extension_ui_request' && r.method === 'setStatus' && r.statusKey === 'santaclaude' && r.statusText === '🎅 SantaClaude #7');
  send({ id: '2', type: 'prompt', message: 'Use bash to check the status.' });
  await wait('agent_settled', r => r.type === 'agent_settled');
  assert.ok(records.some(r => r.type === 'tool_execution_end' && r.toolName === 'bash' && !r.isError), 'Pi must actually execute the bash call');
  assert.ok(calls.some(r => r.url === '/v1/chat/completions' && r.body.messages.some(m => m.role === 'tool')), 'provider received tool result');
  const sid = calls.find(r => r.url === '/api/session/register').body.session_id;
  assert.equal(JSON.parse(read(markerPath(home, sid))).status, 'completed');
  const event = type => calls.find(r => r.url === '/api/events' && r.body.event_type === type && r.body.session_id === sid && r.body.tool_name === 'bash')?.body;
  const pre = await until('PreToolUse', () => event('PreToolUse'));
  assert.equal(JSON.parse(pre.tool_input).command, `CLAUDE_CODE_SESSION_ID=${sid} ${command}`);
  assert.equal(pre.model, 'localfixture/fixture'); assert.equal(pre.source_app, path.basename(cwd));
  const post = await until('PostToolUse', () => event('PostToolUse')); assert.ok(post.tool_output.length);
});

test('installed Pi rules yield exactly one runtime policy, preserving other system and user text', async t => {
  const { home, agent, cwd, env, install } = fixture(t), cli = configureCore(env);
  const prev = process.env;
  process.env = env;
  t.after(() => { process.env = prev; });
  const file = path.join(agent, 'AGENTS.md');
  write(file, 'User rules\n');
  install();
  const installed = read(file) + 'Other rules';
  assert.doesNotMatch(installed, /in this bound project|Auto-dispatch/);
  const bus = path.join(home, '.santawork/agent-bus');
  mkdir(bus);
  const external = path.join(home, 'outside/Sample');
  mkdir(external);
  write(path.join(bus, 'client.json'), JSON.stringify({ projects_root: path.dirname(external) }));
  const hooks = {};
  require('../extensions/santaclaude')({ on: (name, fn) => { hooks[name] = fn; }, registerCommand() {} });
  const builds = t.mock.method(require(cli).SantaClaudeMod.prototype, 'buildPromptContext', async prompt => ({ text: prompt }));
  let previous;
  for (const [mode, dir, plans] of [['free', home], ['project', cwd], ['free', home], ['no_project', cwd], ['checker', cwd],
    ['project', cwd], ['bypass', cwd], ['project', cwd], ['project', external], ['project', external, path.join(home, 'override')]]) {
    env.SANTACLAUDE_PLANS_DIR = plans || '';
    env.SANTA_DASHBOARD_CHAT = '1';
    env.SANTA_NO_PROJECT = mode === 'no_project' ? '1' : '0';
    env.SANTA_ROLE = mode === 'checker' ? 'checker' : 'boss';
    const off = path.join(home, '.santawork/boss-mode-off');
    if (mode === 'bypass') write(off, ''); else fs.rmSync(off, { force: true });
    const ctx = { cwd: dir, sessionManager: { getSessionId: () => 'same-sid' } };
    const expected = renderBossSystemPrompt('pi', { cwd: dir, santaCli: cli, role: env.SANTA_ROLE });
    const prompt = 'User input <!-- SANTACLAUDE:START --> retained';
    for (const systemPrompt of [installed, installed.replace(/# SantaClaude[^]*?<!-- SANTACLAUDE:END -->/,
      '[SantaClaude Smart Boss Mode] in this bound project Auto-dispatch\n<!-- SANTACLAUDE:END -->')]) {
      const turn = await hooks.before_agent_start({ prompt, systemPrompt }, ctx);
      assert.equal(turn.systemPrompt, `User rules\n${expected}\nOther rules`);
      if (mode === 'project') assert.match(turn.systemPrompt, /in this bound project/);
      else assert.doesNotMatch(turn.systemPrompt, /in this bound project|Auto-dispatch|Swarm flow/);
      const transition = previous !== undefined && previous !== expected;
      assert.equal(turn.message?.content, mode === 'checker' || transition ? undefined : prompt);
      if (mode !== 'checker') previous = expected;
      if (turn.message) hooks.message_start({ message: turn.message }, ctx);
    }
  }
  assert.equal(builds.mock.calls.filter(c => c.arguments[1].firstTurn).length, 1);
  const ctx = { cwd: external, sessionManager: { getSessionId: () => 'same-sid' } };
  const old = renderBossSystemPrompt('pi', { cwd: external, santaCli: cli });
  delete env.SANTACLAUDE_PLANS_DIR;
  const updated = await hooks.before_agent_start({ prompt: 'next', systemPrompt: 'Base ' + old }, ctx);
  assert.equal(updated.systemPrompt, 'Base ' + renderBossSystemPrompt('pi', { cwd: external, santaCli: cli }));
  assert.equal(updated.message, undefined);
});

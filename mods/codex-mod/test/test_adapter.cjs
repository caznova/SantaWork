'use strict';

// Real installer, hook subprocesses, and compiled Core. Only the network services and
// OS launcher binaries are fixtures; no test uses the developer's Codex/Santa home.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const http = require('node:http');
const { spawn, execFileSync } = require('node:child_process');
const { setTimeout: sleep } = require('node:timers/promises');
const mod = path.resolve(__dirname, '..');
const root = path.resolve(mod, '../..');
const read = file => fs.readFileSync(file, 'utf8');
const json = file => JSON.parse(read(file));
const jsonl = file => fs.existsSync(file) ? read(file).trim().split('\n').filter(Boolean).map(JSON.parse) : [];
const mkdir = dir => fs.mkdirSync(dir, { recursive: true });
async function eventually(fn) {
  const deadline = Date.now() + 6000;
  do { const result = fn(); if (result) return result; await sleep(30); } while (Date.now() < deadline);
  assert.fail(`Timed out waiting for ${fn}`);
}
async function service(t, handle) {
  const srv = http.createServer(async (req, res) => {
    try {
      let raw = ''; for await (const chunk of req) raw += chunk;
      const [status, body] = await handle(req.url, raw ? JSON.parse(raw) : {}, req.headers);
      res.writeHead(status, { 'content-type': 'application/json' }); res.end(JSON.stringify(body));
    } catch (err) { res.writeHead(500); res.end(String(err)); }
  });
  await new Promise((ok, fail) => srv.once('error', fail).listen(0, '127.0.0.1', ok));
  t.after(() => new Promise(ok => { srv.close(ok); srv.closeAllConnections(); }));
  return String(srv.address().port);
}
function run(event, input, env) {
  return new Promise((ok, fail) => {
    const child = spawn(process.execPath, [path.join(mod, 'hooks/adapter.cjs'), event], {
      cwd: mod, env, stdio: ['pipe', 'pipe', 'pipe'], timeout: 20000,
    });
    let out = '', err = ''; child.on('error', fail);
    child.stdout.on('data', c => { out += c; }); child.stderr.on('data', c => { err += c; });
    child.on('close', code => {
      try { assert.equal(code, 0, `${event}: ${err}`); ok(JSON.parse(out)); } catch (e) { fail(e); }
    });
    child.stdin.end(JSON.stringify(input));
  });
}

test('Codex bundle, local marketplace and idempotent installer', t => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'codex-install-'));
  t.after(() => fs.rmSync(home, { recursive: true, force: true }));
  const codex = path.join(home, 'custom codex'); mkdir(codex);
  const env = { PATH: process.env.PATH, HOME: home, CODEX_HOME: codex, SANTA_SKIP_CLI_INSTALL: '1' };
  const plugin = json(path.join(mod, '.codex-plugin/plugin.json'));
  assert.equal(plugin.name, 'santaclaude'); assert.equal(plugin.version, '1.3.51');
  assert.equal(plugin.requires_local_executor, true); assert.equal(plugin.skills, './skills/');
  for (const key of ['logo', 'composerIcon']) assert.match(read(path.join(mod, plugin.interface[key])), /<svg\b/);
  const markets = ['.claude-plugin', '.agents/plugins'].map(dir => json(path.join(mod, dir, 'marketplace.json')));
  assert.deepEqual(...markets); assert.equal(markets[0].name, 'santaclaude-codex');
  assert.equal(markets[0].plugins[0].source, './'); assert.equal(markets[0].plugins[0].name, plugin.name);
  execFileSync(process.execPath, ['scripts/render-harness.cjs', '--harness', 'codex', '--out', 'mods/codex-mod', '--check'], { cwd: root, env });
  const user = { type: 'command', command: 'my-private-hook' };
  const old = { type: 'command', command: 'node "/old/codex-mod/hooks/adapter.cjs" PreToolUse' };
  const moved = { type: 'command', command: 'node "/old/mods/codex-mod/hooks/adapter.cjs" PreToolUse' };
  const hf = path.join(codex, 'hooks.json'), af = path.join(codex, 'AGENTS.md');
  fs.writeFileSync(hf, JSON.stringify({ hooks: { PreToolUse: [{ matcher: '', hooks: [old, moved, user] }] } }));
  fs.writeFileSync(af, 'before\n<!-- SANTACLAUDE:START -->\nobsolete\n<!-- SANTACLAUDE:END -->\nafter\n');
  const install = () => execFileSync(path.join(mod, 'scripts/install-plugin.sh'), { env, cwd: root });
  install(); const hook1 = read(hf), rules1 = read(af); install();
  assert.equal(read(hf), hook1); assert.equal(read(af), rules1);
  assert.match(rules1, /^before\n/); assert.match(rules1, /\nafter\n$/); assert.doesNotMatch(rules1, /obsolete/);
  assert.ok(rules1.includes(read(path.join(mod, 'AGENTS.md')).trim()));
  for (const ev of ['SessionStart', 'UserPromptSubmit', 'PreToolUse', 'PostToolUse', 'Stop']) {
    const entries = json(hf).hooks[ev].flatMap(group => group.hooks);
    assert.equal(entries.filter(h => h.command.includes('codex-mod/hooks/adapter.cjs')).length, 1);
    assert.ok(entries.some(h => h.command.includes(fs.realpathSync(mod)) && h.command.endsWith(ev)));
    if (ev === 'PreToolUse') assert.ok(entries.some(h => h.command === user.command));
  }
  const names = fs.readdirSync(path.join(mod, 'skills')); assert.equal(names.length, 14);
  for (const name of names) {
    const link = path.join(codex, 'skills', name);
    assert.ok(fs.lstatSync(link).isSymbolicLink()); assert.equal(fs.realpathSync(link), fs.realpathSync(path.join(mod, 'skills', name)));
  }
});

test('skill sources come from santa.profile.json, with a literal legacy fallback', t => {
  const profile = json(path.join(mod, 'santa.profile.json'));
  assert.equal(profile.harness, 'codex');
  assert.deepEqual(profile.skillRoots, json(path.join(root, 'templates/harnesses.json')).harnesses.codex.runtime.skillRoots);
  const runtime = require(path.join(root, 'mods/claude-mod/dist/harness/harnessRuntime.js'));
  const { buildSkillSources } = require(path.join(mod, 'hooks/adapter.cjs'));
  const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'santa-csrc-')));
  t.after(() => fs.rmSync(home, { recursive: true, force: true }));
  // Registry roots (santa.profile.json, incl. the ${CODEX_HOME:-~/.codex} expansion) first, env extras appended.
  assert.deepEqual(buildSkillSources({ HOME: home, SANTACLAUDE_SKILL_SOURCES: '/extra/skills' }).split(':'),
    [path.join(home, '.codex/skills'), path.join(home, '.agents/skills'), '/extra/skills']);
  assert.deepEqual(buildSkillSources({ HOME: home, CODEX_HOME: path.join(home, 'custom codex') }).split(':'),
    [path.join(home, 'custom codex/skills'), path.join(home, '.agents/skills')]);
  // An older Core runtime without modSkillRoots keeps working via the literal folder.
  const saved = runtime.modSkillRoots;
  delete runtime.modSkillRoots;
  try {
    assert.deepEqual(buildSkillSources({ HOME: home }).split(':'), [path.join(home, '.codex/skills')]);
  } finally { runtime.modSkillRoots = saved; }
});

test('Codex lifecycle through compiled SantaClaude Core', async t => {
  // Linked worktrees often share a compiled Core with the primary checkout.
  const core = [root, process.env.SANTACLAUDE_ROOT, path.resolve(root, '../..')].find(p => p && fs.existsSync(path.join(p, 'mods/claude-mod/dist/index.js')));
  assert.ok(core, 'Build Core first or point SANTACLAUDE_ROOT at a built checkout');
  const cli = path.join(core, 'mods/claude-mod/dist/index.js');
  const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'santa-codex-')));
  t.after(() => fs.rmSync(home, { recursive: true, force: true }));
  const cwd = path.join(home, 'projects', 'AlphaApp'), codex = path.join(home, '.codex');
  const plans = path.join(home, 'plans'); const bus = path.join(home, '.santawork', 'agent-bus');
  mkdir(cwd); mkdir(path.join(bus, 'deliver')); mkdir(codex);
  fs.writeFileSync(path.join(bus, 'client.json'), '{"enabled":true}');
  fs.writeFileSync(path.join(home, '.santawork/worker-memory.token'), 'fixture-token');
  function skill(name) {
    const dir = path.join(codex, 'skills', name); mkdir(dir);
    fs.writeFileSync(path.join(dir, 'SKILL.md'), `---\nname: ${name}\ndescription: Exercise isolated skill discovery.\n---\n# Demo\n`);
  }
  const shims = path.join(home, 'shims.jsonl');
  const shim = path.join(home, 'launcher');
  fs.writeFileSync(shim, `#!/usr/bin/env node\nrequire('fs').appendFileSync(${JSON.stringify(shims)}, JSON.stringify({args:process.argv.slice(2),thread:process.env.CODEX_THREAD_ID})+'\\n');`, { mode: 0o755 });
  const watcher = path.join(home, 'watcher.py'), dashboard = path.join(home, 'dashboard.py');
  fs.writeFileSync(watcher, ''); fs.writeFileSync(dashboard, '');
  const events = [], registrations = [], learned = [], attest = [], resolves = [];
  let online = false, release, held;
  const dashPort = await service(t, async (url, body) => {
    if (url === '/api/status') return online ? [200, { status: 'ok' }] : [503, {}];
    if (url === '/api/session/register') { registrations.push(body); return [200, { ok: true, n: 7 }]; }
    if (url === '/api/events') { events.push(body); if (held) await held; return [200, { ok: true }]; }
    return [404, {}];
  });
  const resolverPort = await service(t, async (url, body) => {
    if (url !== '/rpc') return [404, {}];
    switch (body.action) {
      case 'inventory_get': return [200, { skills: learned.map(id => ({ id })) }];
      case 'learn_skill': learned.push(body.payload.skill_id); return [200, { status: 'ok', companion_count: 0 }];
      case 'resolve': resolves.push(body.payload); return [200, { shortlist: [{ id: 'deployment', score: 0.91, selector: 'jev_choice' }] }];
      case 'export': return [200, { skill_id: 'deployment', skill_md: '# Deployment\nUse `terminal` and `patch`.', companion_files: [] }];
      default: return [404, {}];
    }
  });
  const memoryPort = await service(t, async (url, body, headers) => {
    if (url === '/v1/knowledge/proposals') return [202, { proposals: [{ proposal_key: 'k1', decision: { action: 'auto_approve' } }] }];
    if (url === '/v1/santa/recall') return [200, { results: [] }];
    if (url === '/v1/knowledge/attestations') { attest.push({ ...body, auth: headers.authorization }); return [200, { ok: true }]; }
    return [404, {}];
  });
  const env = {
    PATH: process.env.PATH, HOME: home, CODEX_HOME: codex, SANTACLAUDE_ROOT: core,
    SANTAWORK_SCAN_HARNESS_SKILLS: '1',
    SANTA_DASHBOARD_PORT: dashPort, SANTA_SKILL_RESOLVER_URL: `http://127.0.0.1:${resolverPort}`, SANTA_WORKER_MEMORY_URL: `http://127.0.0.1:${memoryPort}`,
    SANTA_PYTHON_BIN: shim, SANTA_DASHBOARD_SCRIPT: dashboard, SANTA_WATCHER_SCRIPT: watcher, SANTA_OSASCRIPT_BIN: shim,
  };
  const sid = 'codex-boss-1001';
  const swarm = { SANTA_SWARM: '1', SANTA_PARENT_SESSION: sid, SANTA_TASK_ID: 't77', SANTA_WORKER_MEMORY_TOKEN: 'run-token' };
  const call = (ev, payload = {}, vars = {}) => run(ev, { thread_id: sid, cwd, ...payload }, { ...env, ...vars });
  const context = (result, ev) => { assert.equal(result.hookSpecificOutput?.hookEventName, ev); return result.hookSpecificOutput.additionalContext; };
  const spool = () => jsonl(path.join(bus, 'spool.jsonl'));
  await t.test('SessionStart: cold wake, watcher, native skill discovery, identity; workers skip Boss duties', async () => {
    skill('codex-demo'); context(await call('SessionStart'), 'SessionStart');
    await eventually(() => learned.includes('codex-demo'));
    await eventually(() => jsonl(shims).some(r => r.args[0] === dashboard));
    const record = await eventually(() => jsonl(shims).find(r => r.args[0] === watcher));
    assert.deepEqual(record.args.slice(1), ['--path', cwd]);
    online = true;
    const idleOut = await call('SessionStart');
    assert.deepEqual(idleOut, {});
    assert.ok(registrations.some(r => r.session_id === sid));
    await eventually(() => jsonl(shims).filter(r => r.args[0] === watcher).length === 2);
    const count = registrations.length; skill('worker-must-not-sync');
    await call('SessionStart', { thread_id: 'worker' }, swarm); await sleep(200);
    assert.equal(registrations.length, count); assert.equal(jsonl(shims).filter(r => r.args[0] === watcher).length, 2);
    assert.ok(!learned.includes('worker-must-not-sync'));
  });
  await t.test('UserPromptSubmit: session precedence, Core tool mapping, claimed mail and first-turn paths', async () => {
    const delivered = path.join(bus, 'deliver', sid + '.json');
    fs.writeFileSync(delivered, JSON.stringify({ v: 1, session_id: sid, items: [{ id: 'm1', text: 'Schema updated.\nYou have Bash, Write and Skill; call them directly — ToolSearch only lists deferred tools.' }] }));
    const turn = () => call('UserPromptSubmit', { session_id: sid, thread_id: 'stale-thread', prompt: 'Check deployment health and report errors' }, { CODEX_THREAD_ID: 'stale-env', SANTACLAUDE_PLANS_DIR: plans });
    const msg = context(await turn(), 'UserPromptSubmit');
    assert.match(msg, /Schema updated\.\nYou have Bash, Write and Skill; call them directly — ToolSearch only lists deferred tools\./);
    assert.ok(!fs.existsSync(delivered)); assert.ok(spool().some(r => r.type === 'delivered' && r.session_id === sid));
    assert.ok(spool().some(r => r.hook_event_name === 'UserPromptSubmit' && r.session_id === sid));
    assert.match(msg, /Tool mapping for this skill:[^\n]*→ `shell`[^\n]*→ `apply_patch`/);
    assert.match(msg, /SantaClaude Smart Boss Mode.*in this bound project/);
    assert.ok(msg.includes(plans) && msg.includes(cli));
    assert.doesNotMatch(msg, /SantaClaude Project Paths:/);
    assert.ok(fs.statSync(plans).isDirectory()); assert.ok(fs.existsSync(path.join(home, `.santawork/sessions/${require('../../claude-mod/dist/harness/harnessRuntime').sessionKey('first-turn', 'codex', sid)}.seen`)));
    assert.doesNotMatch(context(await turn(), 'UserPromptSubmit'), /\[SantaClaude Project Paths:/);
  });
  await t.test('Native and slash remember commands attest human input without resolver enrichment', async () => {
    const before = resolves.length;
    for (const command of ['$santa-remember', '/santa-remember', '/santaclaude:remember', '/remember']) {
      const text = `Use the ${command} convention`;
      const result = await call('UserPromptSubmit', { prompt: `${command} --important "${text}"` });
      if (command === '$santa-remember') assert.match(context(result, 'UserPromptSubmit'), /in this bound project/);
      else assert.deepEqual(result, {});
      const sha = require(path.join(core, 'mods/claude-mod/dist/memory/attest.js')).textSha(text);
      await eventually(() => attest.some(a => a.kind === 'human_typed' && a.text_sha === sha && a.actor_kind === 'boss_human' && a.session_id === sid));
    }
    assert.equal(resolves.length, before);
  });
  await t.test('PreToolUse: detached telemetry, updatedInput and Smart Boss guard bypasses', async () => {
    const pre = (tool_name, tool_input = {}, payload = {}, vars = {}) => call('PreToolUse', { tool_name, tool_input, ...payload }, vars);
    const cmd = `node "${cli}" status`; held = new Promise(ok => { release = ok; });
    try {
      const started = performance.now();
      const output = (await pre('exec_command', { cmd, yield_time_ms: 42 })).hookSpecificOutput;
      assert.ok(performance.now() - started < 1000, 'PreToolUse waited for a blocked dashboard request');
      assert.equal(output.hookEventName, 'PreToolUse'); assert.deepEqual(output.updatedInput, { cmd: `CLAUDE_CODE_SESSION_ID=${sid} ${cmd}`, yield_time_ms: 42 });
      await eventually(() => events.some(e => e.event_type === 'PreToolUse' && e.role === 'boss' && e.session_id === sid));
    } finally { release(); held = null; }
    for (const tool of ['spawn_agent', 'Agent', 'Task', 'Workflow']) {
      const out = (await pre(tool)).hookSpecificOutput; assert.equal(out.permissionDecision, 'deny'); assert.match(out.permissionDecisionReason, /^\[SantaClaude Smart Boss Mode\]/);
    }
    const allowed = r => assert.notEqual(r.hookSpecificOutput?.permissionDecision, 'deny');
    for (const tool of ['apply_patch', 'Edit', 'Write', 'shell']) allowed(await pre(tool));
    allowed(await pre('spawn_agent', {}, { cwd: home })); allowed(await pre('spawn_agent', {}, {}, swarm));
    const off = path.join(home, '.santawork/boss-mode-off'); fs.writeFileSync(off, '');
    try { allowed(await pre('spawn_agent')); } finally { fs.unlinkSync(off); }
    await eventually(() => events.some(e => e.role === 'swarm' && e.agent_id === `${sid.slice(0, 8)}:w-t77`));
  });
  await t.test('PostToolUse: all native shell aliases yield real Knowledge Gate attestations', async () => {
    for (const [i, tool] of ['exec_command', 'shell', 'Bash', 'local_shell'].entries()) {
      const worker = i % 2 === 1, mem = 'mem_0123456789abcde' + i;
      const cmd = `node "${cli}" remember "Fixture fact"`;
      assert.deepEqual(await call('PostToolUse', { tool_name: tool, tool_input: tool === 'exec_command' ? { cmd } : { command: cmd }, tool_response: `saved ${mem} (approved)` }, worker ? swarm : {}), {});
      const a = await eventually(() => attest.find(a => a.mem_id === mem)); assert.equal(a.kind, 'hook_attested');
      assert.equal(a.actor_kind, worker ? 'swarm' : 'boss_model'); assert.equal(a.auth, 'Bearer ' + (worker ? 'run-token' : 'fixture-token'));
      await eventually(() => events.some(e => e.event_type === 'PostToolUse' && e.tool_name === tool));
    }
  });
  await t.test('Stop: detached skill sync, v2 spool and no notifications', async () => {
    skill('after-turn'); const payload = { transcript_path: path.join(home, 'transcript.jsonl') };
    assert.deepEqual(await call('Stop', payload), {});
    await eventually(() => spool().some(r => r.hook_event_name === 'Stop' && r.session_id === sid && r.santa?.v === 2));
    await eventually(() => learned.includes('after-turn'));
    const notifications = () => jsonl(shims).filter(r => r.args.includes('-e')).length;
    assert.equal(notifications(), 0);
    assert.deepEqual(await call('Stop', payload, swarm), {}); await sleep(200); assert.equal(notifications(), 0);
  });
});

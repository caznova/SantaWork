const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const { cleanEnv, stripInheritedEnv } = require('./helpers/env');

const { claudeMcpServers, syncMcpServers } = require('../mods/claude-mod/dist/supervisor/mcpSync.js');
const { DAGPipelineRunner } = require('../mods/claude-mod/dist/supervisor/dagRunner.js');
const { SupervisorBridge } = require('../mods/claude-mod/dist/supervisor/supervisorBridge.js');
const temp = prefix => fs.mkdtempSync(path.join(os.tmpdir(), prefix));
const write = (file, value) => { fs.mkdirSync(path.dirname(file), { recursive: true }); fs.writeFileSync(file, typeof value === 'string' ? value : JSON.stringify(value)); };
const json = file => JSON.parse(fs.readFileSync(file, 'utf8'));
const git = (cwd, ...args) => execFileSync('git', ['-c', 'user.email=t@t', '-c', 'user.name=t', ...args], { cwd, encoding: 'utf8' }).trim();
const fixture = () => {
  const home = temp('mcp-home-'), root = temp('mcp-repo-'), bin = temp('mcp-bin-');
  git(root, 'init', '-q'); git(root, 'commit', '-q', '--allow-empty', '-m', 'base');
  for (const name of ['npx', 'node']) { write(path.join(bin, name), '#!/bin/sh\n'); fs.chmodSync(path.join(bin, name), 0o755); }
  const env = cleanEnv({ HOME: home, XDG_CONFIG_HOME: path.join(home, 'xdg'), CLAUDE_CONFIG_DIR: path.join(home, 'claude-config'), PATH: `${bin}:${process.env.PATH}` });
  const claude = path.join(env.CLAUDE_CONFIG_DIR, '.claude.json');
  const agy = path.join(home, '.gemini', 'config', 'mcp_config.json');
  const muse = path.join(env.XDG_CONFIG_HOME, 'muse', 'settings.json');
  const state = path.join(home, '.santaclaude', 'mcp-sync.json');
  return { home, root, bin, env, claude, agy, muse, state, sync: (target) => syncMcpServers(root, target, { env }) };
};

test('Claude resolves user, main-worktree local, approved project and enabled plugin servers', () => {
  const f = fixture();
  const linked = path.join(f.root, '.worktrees', 'task_linked');
  git(f.root, 'worktree', 'add', '-q', '-b', 'linked', linked);
  const plugin = temp('mcp-plugin-');
  const disabled = temp('mcp-disabled-plugin-');
  write(path.join(plugin, '.mcp.json'), { mcpServers: { plugin: { command: 'plugin-command' } } });
  write(path.join(disabled, '.claude-plugin', 'plugin.json'), { mcpServers: { disabledPlugin: { command: 'never' } } });
  write(path.join(f.home, '.claude', 'settings.json'), { enabledPlugins: { 'on@market': true, 'off@market': false } });
  write(path.join(f.home, '.claude', 'plugins', 'installed_plugins.json'), { plugins: {
    'on@market': [{ installPath: plugin }], 'off@market': [{ installPath: disabled }],
  } });
  write(f.claude, { mcpServers: { user: { command: 'user-command' }, off: { command: 'off', enabled: false } }, projects: {
    [f.root]: { mcpServers: { local: { command: 'local-command' }, muted: { command: 'muted' } },
      enabledMcpjsonServers: ['approved'], disabledMcpServers: ['muted'] },
  } });
  write(path.join(f.root, '.mcp.json'), { mcpServers: { approved: { command: 'yes' }, unapproved: { command: 'no' } } });
  assert.deepEqual(Object.keys(claudeMcpServers(linked, { env: f.env })).sort(), ['approved', 'local', 'plugin', 'user']);
});

test('agy JSONC and Muse settings preserve user entries; translate stdio and remote without leaking values', async () => {
  const f = fixture();
  f.env.SECRET_TOKEN = 'private-value-987';
  write(f.claude, { mcpServers: {
    node: { command: 'node', args: ['--token=${SECRET_TOKEN}', '${NOT_SET:-fallback}'], env: { TOKEN: '${SECRET_TOKEN}' } },
    remote: { type: 'http', url: 'https://example.test/mcp', headers: { Authorization: 'Bearer ${SECRET_TOKEN}' } },
    urlSecret: { type: 'http', url: 'https://example.test/mcp?token=${SECRET_TOKEN}', headers: { Authorization: 'Bearer ${SECRET_TOKEN}' } },
    collision: { command: 'would-overwrite' },
    sse: { type: 'sse', url: 'https://example.test/sse' },
    oauth: { type: 'http', url: 'https://example.test', oauth: {} },
    helper: { type: 'http', url: 'https://example.test', headersHelper: 'helper' },
    missing: { command: '${ABSENT_TOKEN}' },
  } });
  write(f.agy, '{ // preserve custom entries\n "other": 7, "mcpServers": {"collision": {"command":"mine"}, "user": {"url":"https://user.test"},},\n}\n');
  write(f.muse, { schema_version: 7, provider: 'test', runtime_capabilities: { shell: true }, mcp_servers: {
    collision: { type: 'stdio', command: 'mine' }, user: { type: 'stdio', command: 'user-command' },
  } });
  const agy = await f.sync('agy'), muse = await f.sync('muse');
  assert.deepEqual(json(f.agy).mcpServers.node, { command: 'node', args: ['--token=private-value-987', 'fallback'], env: { TOKEN: 'private-value-987' } });
  const remote = json(f.agy).mcpServers.remote;
  assert.equal(remote.command, path.join(f.bin, 'npx'));
  assert.deepEqual(remote.args, ['-y', 'mcp-remote@0.14.3', 'https://example.test/mcp', '--transport', 'http-only', '--header', 'Authorization:${SANTA_MCP_H_0}']);
  assert.deepEqual(remote.env, { SANTA_MCP_H_0: 'Bearer private-value-987', PATH: f.env.PATH });
  assert.equal(json(f.agy).mcpServers.urlSecret, undefined);
  assert.equal(json(f.agy).mcpServers.collision.command, 'mine');
  assert.equal(json(f.agy).mcpServers.user.url, 'https://user.test');
  assert.equal(json(f.agy).other, 7);
  assert.deepEqual(json(f.muse).mcpServers.node, { type: 'stdio', command: 'node', args: ['--token=private-value-987', 'fallback'], env: { TOKEN: 'private-value-987' }, mode: 'optional' });
  assert.deepEqual(json(f.muse).mcpServers.remote, { type: 'streamable-http', url: 'https://example.test/mcp', headers: { Authorization: 'Bearer private-value-987' }, mode: 'optional' });
  assert.equal(json(f.muse).mcpServers.urlSecret.url, 'https://example.test/mcp?token=private-value-987');
  assert.equal(json(f.muse).mcpServers.collision.command, 'mine');
  assert.equal(json(f.muse).mcpServers.user.command, 'user-command');
  assert.deepEqual(json(f.muse).runtime_capabilities, { shell: true });
  assert.equal('mcp_servers' in json(f.muse), false);
  for (const result of [agy, muse]) {
    assert.match(result.line, /collision: user-defined or edited/);
    assert.match(result.line, /sse: unsupported sse/);
    assert.match(result.line, /oauth: oauth/);
    assert.match(result.line, /helper: headersHelper/);
    assert.match(result.line, /missing: unresolved variable/);
    assert.doesNotMatch(result.line, /private-value-987|Bearer|example\.test/);
  }
  assert.match(agy.line, /remote via mcp-remote/);
  assert.match(agy.line, /urlSecret: URL variable unsafe in bridge args/);
  const before = [[f.agy, fs.readFileSync(f.agy, 'utf8'), fs.statSync(f.agy).mtimeMs], [f.muse, fs.readFileSync(f.muse, 'utf8'), fs.statSync(f.muse).mtimeMs]];
  await f.sync('agy'); await f.sync('muse');
  for (const [file, contents, mtime] of before) { assert.equal(fs.readFileSync(file, 'utf8'), contents); assert.equal(fs.statSync(file).mtimeMs, mtime); }
  write(f.claude, { mcpServers: {} });
  await f.sync('agy'); await f.sync('muse');
  assert.equal(json(f.agy).mcpServers.node, undefined);
  assert.equal(json(f.muse).mcpServers.node, undefined);
  assert.equal(json(f.muse).mcpServers.collision.command, 'mine');
  assert.equal(json(f.agy).mcpServers.user.url, 'https://user.test');
});

test('agy bridges header-auth HTTP without secrets in args or summary; plain HTTP stays native', async () => {
  const f = fixture();
  f.env.SECRET = 'santa-probe-token';
  write(f.claude, { mcpServers: {
    auth: { type: 'streamable-http', url: 'https://example.test/mcp', headers: { Authorization: 'Bearer ${SECRET}', 'X-Other': '${SECRET}' } },
    plain: { type: 'http', url: 'https://example.test/plain' },
    missing: { type: 'http', url: 'https://example.test/missing', headers: { Authorization: 'Bearer ${ABSENT}' } },
  } });
  const agy = await f.sync('agy'), muse = await f.sync('muse');
  const config = json(f.agy).mcpServers;
  assert.deepEqual(config.auth.args, ['-y', 'mcp-remote@0.14.3', 'https://example.test/mcp', '--transport', 'http-only', '--header', 'Authorization:${SANTA_MCP_H_0}', '--header', 'X-Other:${SANTA_MCP_H_1}']);
  assert.equal(config.auth.command, path.join(f.bin, 'npx'));
  assert.deepEqual(config.auth.env, { SANTA_MCP_H_0: 'Bearer santa-probe-token', SANTA_MCP_H_1: 'santa-probe-token', PATH: f.env.PATH });
  assert.equal(json(f.state).agy.auth, require('node:crypto').createHash('sha256').update(JSON.stringify(config.auth)).digest('hex'));
  assert.doesNotMatch(JSON.stringify(config.auth.args), /santa-probe-token|Bearer/);
  assert.deepEqual(config.plain, { url: 'https://example.test/plain' });
  assert.equal(config.missing, undefined);
  assert.deepEqual(json(f.muse).mcpServers.auth, { type: 'streamable-http', url: 'https://example.test/mcp', headers: { Authorization: 'Bearer santa-probe-token', 'X-Other': 'santa-probe-token' }, mode: 'optional' });
  assert.match(agy.line, /auth via mcp-remote, plain/);
  assert.match(agy.line, /missing: unresolved variable/);
  assert.doesNotMatch(agy.line + muse.line, /santa-probe-token|Bearer|example\.test/);
  const before = fs.readFileSync(f.agy, 'utf8'), mtime = fs.statSync(f.agy).mtimeMs;
  const again = await f.sync('agy');
  assert.deepEqual(again.synced, []);
  assert.equal(fs.readFileSync(f.agy, 'utf8'), before);
  assert.equal(fs.statSync(f.agy).mtimeMs, mtime);
  write(f.claude, { mcpServers: {} });
  const removed = await f.sync('agy');
  assert.deepEqual(removed.removed.sort(), ['auth', 'plain']);
  assert.deepEqual(json(f.agy).mcpServers, {});
});

test('sync adopts exact existing entries, forgets vanished state, and later removes adopted entries', async () => {
  const f = fixture();
  const servers = {
    'web-search-prime': { type: 'http', url: 'https://api.z.ai/api/mcp/web_search_prime', headers: { Authorization: 'Bearer test-token' } },
    'web-reader': { type: 'http', url: 'https://api.z.ai/api/mcp/web_reader', headers: { Authorization: 'Bearer test-token' } },
  };
  const translated = Object.fromEntries(Object.entries(servers).map(([name, entry]) => [name, {
    type: 'streamable-http', url: entry.url, headers: entry.headers, mode: 'optional',
  }]));
  const hash = value => require('node:crypto').createHash('sha256').update(JSON.stringify(value)).digest('hex');
  write(f.claude, { mcpServers: servers });
  write(f.muse, { schema_version: 1, mcpServers: {
    ...translated, user_server: { type: 'stdio', command: 'keep-me' },
  } });
  write(f.state, { muse: { santa_probe: hash({ type: 'stdio', command: 'gone' }) } });

  const adopted = await f.sync('muse');
  assert.deepEqual(json(f.state).muse, Object.fromEntries(Object.entries(translated).map(([name, value]) => [name, hash(value)])));
  assert.equal(json(f.muse).mcpServers.santa_probe, undefined);
  assert.deepEqual(json(f.muse).mcpServers.user_server, { type: 'stdio', command: 'keep-me' });
  assert.deepEqual(adopted.removed, []);
  assert.match(adopted.line, /2 adopted \(web-search-prime, web-reader\)/);

  write(f.claude, { mcpServers: { ...servers, user_server: { command: 'source-collision' } } });
  const collision = await f.sync('muse');
  assert.match(collision.line, /user_server: user-defined or edited/);
  assert.equal(json(f.muse).mcpServers.user_server.command, 'keep-me');
  assert.equal('user_server' in json(f.state).muse, false);

  write(f.claude, { mcpServers: { 'web-reader': servers['web-reader'] } });
  const removed = await f.sync('muse');
  assert.deepEqual(removed.removed, ['web-search-prime']);
  assert.equal(json(f.muse).mcpServers['web-search-prime'], undefined);
  assert.ok(json(f.muse).mcpServers['web-reader']);
  assert.deepEqual(json(f.muse).mcpServers.user_server, { type: 'stdio', command: 'keep-me' });
});

test('sync tightens secret-bearing target configs and state to 0600', async () => {
  const f = fixture();
  write(f.claude, { mcpServers: { auth: { type: 'http', url: 'https://example.test/mcp', headers: { Authorization: 'Bearer test-token' } } } });
  for (const [target, file, config] of [
    ['agy', f.agy, { mcpServers: {} }],
    ['muse', f.muse, { schema_version: 1, mcpServers: {} }],
  ]) {
    write(file, config); fs.chmodSync(file, 0o644);
    await f.sync(target);
    assert.equal(fs.statSync(file).mode & 0o777, 0o600, `${target} target mode`);
  }
  assert.equal(fs.statSync(f.state).mode & 0o777, 0o600, 'sync state mode');
});

test('sync tightens a loose adopt-only muse target and unwritten state to 0600 without rewriting them', async () => {
  const f = fixture();
  const entry = { type: 'http', url: 'https://example.test/mcp', headers: { Authorization: 'Bearer test-token' } };
  write(f.claude, { mcpServers: { probe: entry } });
  write(f.muse, { schema_version: 1, mcpServers: { probe: { type: 'streamable-http', url: entry.url, headers: entry.headers, mode: 'optional' } } });
  fs.chmodSync(f.muse, 0o644);
  const before = fs.readFileSync(f.muse, 'utf8');
  const adopted = await f.sync('muse');
  assert.match(adopted.line, /1 adopted \(probe\)/);
  assert.equal(fs.readFileSync(f.muse, 'utf8'), before, 'adopt-only target content must be byte-identical');
  assert.equal(fs.statSync(f.muse).mode & 0o777, 0o600, 'adopt-only target must end 0600');
  assert.match(adopted.line, /mode tightened to 0600/);
  fs.chmodSync(f.state, 0o644);
  await f.sync('muse');
  assert.equal(fs.statSync(f.state).mode & 0o777, 0o600, 'unwritten state must end 0600');
});

test('agy preserves a user-defined bridge-name collision and sorts header environment slots', async () => {
  const f = fixture();
  write(f.agy, { mcpServers: { auth: { command: 'user-command' } } });
  write(f.claude, { mcpServers: { auth: { type: 'http', url: 'https://example.test/mcp', headers: { 'Z-Last': 'last', Authorization: 'Bearer token' } } } });
  const result = await f.sync('agy');
  assert.match(result.line, /auth: user-defined or edited/);
  assert.deepEqual(json(f.agy).mcpServers.auth, { command: 'user-command' });
  assert.deepEqual(result.synced, []);
  write(f.agy, { mcpServers: {} });
  const added = await f.sync('agy');
  assert.match(added.line, /auth via mcp-remote/);
  assert.deepEqual(json(f.agy).mcpServers.auth.args.slice(-4), ['--header', 'Authorization:${SANTA_MCP_H_0}', '--header', 'Z-Last:${SANTA_MCP_H_1}']);
});

test('agy skips header-auth HTTP with a visible reason when npx is absent', async () => {
  const f = fixture();
  f.env.PATH = f.bin;
  fs.unlinkSync(path.join(f.bin, 'npx'));
  write(f.claude, { mcpServers: { auth: { type: 'http', url: 'https://example.test/mcp', headers: { Authorization: 'Bearer token' } } } });
  const agy = await f.sync('agy');
  assert.equal(fs.existsSync(f.agy), false);
  assert.match(agy.line, /auth: mcp-remote bridge needs npx/);
});

test('user-edited managed entry survives removal and corrupt target is never overwritten', async () => {
  const f = fixture(); write(f.claude, { mcpServers: { node: { command: 'node' } } });
  await f.sync('agy');
  const config = json(f.agy); config.mcpServers.node.command = 'edited'; write(f.agy, config);
  write(f.claude, { mcpServers: {} });
  const result = await f.sync('agy');
  assert.match(result.line, /node: user-edited stale entry/);
  assert.equal(json(f.agy).mcpServers.node.command, 'edited');
  const corrupt = '{broken'; write(f.muse, corrupt);
  await assert.rejects(f.sync('muse'), SyntaxError);
  assert.equal(fs.readFileSync(f.muse, 'utf8'), corrupt);
});

test('DAG workers see MCP config before agy/muse spawn, relay syncs muse, Claude-only never touches either target', async () => {
  const f = fixture(), bin = temp('mcp-bin-'), trace = temp('mcp-trace-');
  write(f.claude, { mcpServers: { probe: { command: 'node', args: ['probe.js'] } } });
  const script = (cli, file, event) => `#!/bin/sh\nnode -e 'const fs=require("fs");const c=JSON.parse(fs.readFileSync(process.argv[1])); if(c.mcpServers.probe.command!=="node") process.exit(10)' '${file}' || exit 10\nprintf 'ok' > '${trace}/${cli}'\nprintf '%s\\n' '${event}'\n`;
  write(path.join(bin, 'agy'), script('agy', f.agy, '{"event":"result","result":{"status":"ERROR"}}'));
  write(path.join(bin, 'muse'), script('muse', f.muse, '{"payload_type":"run.terminal.completed","payload":{"terminal":"completed","text":"ok\\n**JOB DONE**"}}'));
  write(path.join(bin, 'claude'), '#!/bin/sh\nprintf \'%s\\n\' \'{"type":"result","subtype":"success","result":"ok\\n**JOB DONE**"}\'\n');
  for (const cli of ['agy', 'muse', 'claude']) fs.chmodSync(path.join(bin, cli), 0o755);
  const prior = { HOME: process.env.HOME, XDG_CONFIG_HOME: process.env.XDG_CONFIG_HOME, CLAUDE_CONFIG_DIR: process.env.CLAUDE_CONFIG_DIR, PATH: process.env.PATH };
  stripInheritedEnv();
  Object.assign(process.env, f.env, { PATH: `${bin}:${process.env.PATH}` });
  try {
    const make = (provider, model) => ({ id: 'one', title: 'one', type: 'llm_worker', prompt: 'do it', scope: [], dependsOn: [], status: 'pending', liveLog: [], modelBadge: { provider, model, effort: 'low', backend: '9router' } });
    const run = async task => {
      const bridge = new SupervisorBridge(); bridge.sendMacNotification = () => {};
      bridge.defaultCli = () => 'claude';
      bridge.router.pool = () => [{ provider: 'agy', model: 'first' }, { provider: 'muse', model: 'second' }];
      bridge.router.failover = () => task.modelBadge.provider === 'agy' ? { provider: 'muse', model: 'second', effort: 'low', backend: '9router' } : null;
      const pipeline = { pipelineId: `mcp_${Math.random()}`, name: 'mcp', mode: 'fast', tasks: [task] };
      const skills = { resolveSkills: async () => ({ shortlist: [] }), exportSkill: async () => null,
        proposeTaskSkill: async () => { throw Error('no task skill should be proposed'); } };
      return [await new DAGPipelineRunner(bridge, 1, { mintRunToken: async () => null }, undefined, skills).executePipeline(pipeline, f.root), task];
    };
    const [claudeDone, claude] = await run(make('claude', 'claude-test'));
    assert.equal(claudeDone, true);
    assert.equal(fs.existsSync(f.agy), false); assert.equal(fs.existsSync(f.muse), false);
    const [done, task] = await run(make('agy', 'first'));
    assert.equal(done, true, task.liveLog.join('\n'));
    assert.equal(fs.readFileSync(path.join(trace, 'agy'), 'utf8'), 'ok');
    assert.equal(fs.readFileSync(path.join(trace, 'muse'), 'utf8'), 'ok');
    assert.match(task.liveLog.join('\n'), /MCP → agy: 1 synced/);
    assert.match(task.liveLog.join('\n'), /MCP → muse: 1 synced/);
  } finally {
    for (const [key, value] of Object.entries(prior)) { if (value === undefined) delete process.env[key]; else process.env[key] = value; }
  }
});

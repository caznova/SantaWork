// Regression: swarm workers inherited Claude Desktop's ANTHROPIC_BASE_URL=https://api.anthropic.com + host token,
// which overrode the user's settings.json gateway → every worker died with "Not logged in". (mods/claude-mod/dist, real code)
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { daemonEnv, swarmEnv, workerBaseEnv } = require('../mods/claude-mod/dist/memory/memoryContext.js');

const settings = obj => { const f = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'we-')), 'settings.json'); fs.writeFileSync(f, JSON.stringify(obj)); return f; };
const desktopEnv = { HOME: '/x', ANTHROPIC_BASE_URL: 'https://api.anthropic.com', ANTHROPIC_AUTH_TOKEN: 'host-token', PATH: '/bin' };

test('drops inherited gateway vars when settings.json defines its own base URL', () => {
  const env = workerBaseEnv(desktopEnv, settings({ env: { ANTHROPIC_BASE_URL: 'http://router:20128' } }));
  assert.strictEqual(env.ANTHROPIC_BASE_URL, undefined);
  assert.strictEqual(env.ANTHROPIC_AUTH_TOKEN, undefined);
  assert.strictEqual(env.PATH, '/bin');
});

test('keeps inherited vars when settings.json has no gateway (plain Anthropic login)', () => {
  const env = workerBaseEnv(desktopEnv, settings({ env: {} }));
  assert.strictEqual(env.ANTHROPIC_BASE_URL, 'https://api.anthropic.com');
});

test('missing settings.json never authorizes a host token', () => {
  assert.strictEqual(workerBaseEnv(desktopEnv, '/nonexistent/settings.json').ANTHROPIC_AUTH_TOKEN, undefined);
});

// Regression: a swarm worker's SessionStart could start the dashboard/supervisor with the worker's swarm env, and
// the long-lived dashboard then ran every skill-sync click as that worker (a permanent silent no-op).
test('daemons started from a swarm worker do not inherit its swarm identity', () => {
  const workerEnv = { HOME: '/x', PATH: '/bin', SANTA_STUDIO_HOST: 'h', ...swarmEnv('/tmp', 'pipe_1'), SANTA_TASK_ID: 't1', SANTA_WORKER_POLICY_INJECTED: '1' };
  assert.strictEqual(workerEnv.SANTA_SWARM, '1');
  const env = daemonEnv({ ...workerEnv, SANTA_DASHBOARD_CHAT: '1', SANTA_CHAT_SID: 'boss' });
  assert.deepStrictEqual(Object.keys(env).filter(k => k.startsWith('SANTA_')), ['SANTA_STUDIO_HOST']);
  assert.strictEqual(env.PATH, '/bin');
});

test('command workers inherit no host capabilities and redact split output before persistence', async t => {
  const { SupervisorBridge } = require('../mods/claude-mod/dist/supervisor/supervisorBridge');
  const { taskLogPath } = require('../mods/claude-mod/dist/supervisor/pipelineState');
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'worker-env-'));
  const previous = process.env;
  const keys = ['NINEROUTER_KEY', 'SANTA_PI_GATEWAY_KEY', 'SANTA_MAKI_GATEWAY_KEY', 'MAKI_GATEWAY_KEY',
    'SANTA_WORKER_MEMORY_TOKEN', 'OPENAI_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'SANTA_CODE_INDEX_TOKEN',
    'SANTA_CHAT_SID', 'SANTA_DASHBOARD_CHAT'];
  process.env = { HOME: home, PATH: previous.PATH, ...Object.fromEntries(keys.map(k => [k, 'dummy-private'])) };
  t.after(() => { process.env = previous; fs.rmSync(home, { recursive: true, force: true }); });
  process.env.SANTA_DASHBOARD_CHAT = '1';
  const { workerLaunch } = require('../mods/claude-mod/dist/supervisor/dagRunner');
  const { env } = workerLaunch({ id: 'probe', prompt: 'probe' }, 'pipe', home,
    { provider: 'cc', model: 'cc/claude-haiku-5-5' }, '', '', null, 'run', { home });
  assert.equal(env.SANTA_SWARM, '1');
  assert.equal(env.SANTA_ROLE, 'worker');
  assert.ok(!('SANTA_CHAT_SID' in env) && !('SANTA_DASHBOARD_CHAT' in env));
  const command = `${keys.map(key => `test -z "$${key}" || exit 9`).join('; ')};
    printf 'NINEROUTER_'; printf 'Bearer dummy-' >&2; sleep 0.05;
    printf 'KEY="dummy-split value"\n'; printf 'hidden' >&2`;
  const task = { type: 'script_only', command, id: 'script', liveLog: [] };
  const bridge = Object.create(SupervisorBridge.prototype);
  bridge.defaultTimeoutSeconds = 30;
  assert.equal(await bridge.executeScriptTask(task, home, {}, { pipelineId: 'pipe_boundary' }), 0);
  for (const output of [task.liveLog.join('\n'), fs.readFileSync(taskLogPath('pipe_boundary', task.id), 'utf8')]) {
    assert.doesNotMatch(output, /dummy-|split value|hidden/);
    assert.match(output, /NINEROUTER_KEY=\[REDACTED\]/);
    assert.match(output, /Bearer \[REDACTED\]/);
  }
});

test('stream decoding and dependency handoff redact before splitting, escaping or truncation', () => {
  const { WorkerDecoder } = require('../mods/claude-mod/dist/supervisor/workerSecrets');
  const { DAGPipelineRunner } = require('../mods/claude-mod/dist/supervisor/dagRunner');
  const secret = `NINEROUTER_KEY="dummy secret" MAKI_GATEWAY_KEY='dummy two'`;
  const decoder = new WorkerDecoder({ SANTA_PI_GATEWAY_KEY: 'raw-value' });
  const event = JSON.stringify({ type: 'result', result: secret, nested: { gatewayKey: 'dummy three' }, extra: 'raw-value' });
  const safe = [...Buffer.from(event)].map(b => decoder.write(Buffer.from([b]))).join('') + decoder.end();
  assert.doesNotMatch(safe, /dummy|raw-value/);
  assert.equal(JSON.parse(safe).nested.gatewayKey, '[REDACTED]');
  const bounded = new WorkerDecoder({}, 16);
  assert.equal(bounded.write(Buffer.from('NINEROUTER_KEY=dummy')), '');
  assert.equal(bounded.write(Buffer.from('tail\nsafe\n')), '[oversized record omitted]\nsafe\n');
  const note = DAGPipelineRunner.prototype.upstreamNote({ dependsOn: ['done'] }, {
    pipelineId: 'pipe_boundary', tasks: [{ id: 'done', status: 'completed', finalResult: secret }],
  });
  assert.match(note, /NINEROUTER_KEY=\[REDACTED\] MAKI_GATEWAY_KEY=\[REDACTED\]/);
  assert.doesNotMatch(note, /dummy/);
});

test('only worker attestation can forward a scoped memory capability to a hook helper', () => {
  const { hookChildEnv } = require('../mods/claude-mod/dist/harness/harnessRuntime');
  const boss = { SANTA_WORKER_MEMORY_TOKEN: 'boss', SANTA_MAKI_GATEWAY_KEY: 'gateway', OPENAI_API_KEY: 'api' };
  assert.deepStrictEqual(hookChildEnv(boss, true), {});
  const worker = { ...boss, SANTA_SWARM: '1', SANTA_WORKER_MEMORY_TOKEN: 'run' };
  assert.deepStrictEqual(hookChildEnv(worker), { SANTA_SWARM: '1' });
  assert.deepStrictEqual(hookChildEnv(worker, true), { SANTA_SWARM: '1', SANTA_WORKER_MEMORY_TOKEN: 'run' });
});

test('actual Maki Lua event fields omit credentials before clipping', t => {
  const { spawnSync } = require('node:child_process');
  const lua = ['lua', 'luajit'].find(bin => spawnSync(bin, ['-v']).status === 0);
  if (!lua) return t.skip('Lua interpreter not installed');
  const plugin = path.resolve(__dirname, '../mods/claude-mod/src/supervisor/makiWorkerPlugin.lua');
  const script = String.raw`
local slots, events, bodies = {}, {}, {}
maki = {
  uv = {os_getenv = function() return nil end},
  api = {create_autocmd = function(k,v) events[k] = v.callback end, set_slot = function(k,v) slots[k] = v end},
  json = {encode = function(v)
    if v.event_type then return v end
    local k, s = next(v)
    return '{"' .. k .. '":"' .. s:gsub('"', '\\"') .. '"}'
  end},
  async = {spawn = function(fn) fn() end},
  net = {request = function(_, opts) bodies[#bodies+1] = opts.body end},
}
local plugin = dofile(arg[1])
local function prev() end
for _, k in ipairs({'MAKI_GATEWAY_KEY', 'maki_gateway_key', 'NINEROUTER_API_KEY', 'gatewayKey', 'authorization', 'accessToken', 'SANTA_MAKI_GATEWAY_KEY'}) do
  events.ToolStart({data={tool='read', input={[k]='dummy value'}}})
  assert(bodies[#bodies].tool_input == '[REDACTED]', k)
end
for _, s in ipairs({'NINEROUTER_KEY="dummy value"', "NINEROUTER_API_KEY='dummy value'", 'MAKI_GATEWAY_KEY=dummy',
    'Bearer dummy', 'Authorization: Basic dummy', '{"nested":{"gatewayKey":"dummy"}}',
    string.rep('a', 3960) .. ' SANTA_MAKI_GATEWAY_KEY="dummy' .. string.rep('x', 4100) .. '"'}) do
  slots['tool.bash.output'](prev, {text=s}, {input={command=s}})
  local event = bodies[#bodies]
  assert(event.tool_input == '[REDACTED]' and event.tool_output == '[REDACTED]')
end
assert(#bodies == 14 and plugin.redact_secrets('safe') == 'safe')`;
  const result = spawnSync(lua, ['-', plugin], { input: script, encoding: 'utf8' });
  assert.strictEqual(result.status, 0, result.stderr);
});

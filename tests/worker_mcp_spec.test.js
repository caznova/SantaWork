// Spec validation for the task-level MCP opt-in ("mcpServers": ["name", ...]) through the real /santa run parser
// (mods/claude-mod/dist/index.js). Only the pipeline runner is stubbed: DAGPipelineRunner.prototype.executePipeline
// records the built pipeline and returns, so no worker, worktree or detached runner is ever started — not even
// on old code that wrongly accepts a bad spec (--foreground keeps the launch in-process and hits the stub).
//
// Old behaviour (pre-fix): runFromSpec never looked at t.mcpServers. A non-array / bad / duplicate value was
// accepted and launched, and a valid one was dropped from the built task (its tasks map copies named fields only).
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { stripInheritedEnv } = require('./helpers/env');

const tmp = p => fs.mkdtempSync(path.join(os.tmpdir(), p));
const home = tmp('ms-home-');
const root = tmp('ms-root-');
fs.mkdirSync(path.join(root, 'config'));
const rot = [{ provider: 'a', model: 'stub', weight: 1 }];
fs.writeFileSync(path.join(root, 'config', 'santaclaude.json'), JSON.stringify({
  mode_routes: {
    fast: { rotation: rot },
    pinned: { default_job: 'general', cards: [{ title: 'general', names: [{ name: 'general' }], models: rot }] },
  },
  engine_policy: { step_timeout_seconds: 60 },
}));
stripInheritedEnv();
process.env.HOME = home;
process.env.SANTACLAUDE_ROOT = root;
process.env.CLAUDE_CONFIG_DIR = tmp('ms-claudecfg-'); // never the real ~/.claude.json
process.env.SANTA_STUDIO_HOST = '127.0.0.1';          // any accidental service call fails fast and locally
process.env.SANTA_WORKER_MEMORY_PORT = '1';
process.env.SANTA_SKILL_RESOLVER_PORT = '1';

const DIST = path.join(__dirname, '..', 'mods/claude-mod', 'dist');
const { DAGPipelineRunner } = require(path.join(DIST, 'supervisor', 'dagRunner.js'));
const { SantaClaudeMod } = require(path.join(DIST, 'index.js'));

const launched = [];
DAGPipelineRunner.prototype.executePipeline = async function (pipeline) {
  launched.push(pipeline);
  pipeline.status = 'completed';
  for (const t of pipeline.tasks) t.status = 'completed';
  return true;
};

const runSpec = async tasks => {
  const spec = path.join(tmp('ms-spec-'), 'spec.json');
  fs.writeFileSync(spec, JSON.stringify({ name: 'mcp-spec', tasks }));
  launched.length = 0;
  return new SantaClaudeMod().handleSlashCommand('santa', ['run', spec, '--foreground']);
};
const task = mcpServers => ({ id: 'bad', type: 'llm_worker', prompt: 'x', ...(mcpServers === undefined ? {} : { mcpServers }) });
// a rejection names the task and the field, and nothing was launched
const assertRejected = (out, label) => {
  assert.strictEqual(launched.length, 0, `${label}: the spec must be rejected before any pipeline is launched`);
  assert.match(out, /spec task "bad" has invalid mcpServers/, `${label}: rejection must name the task and field`);
};

test('spec rejects a non-array mcpServers before dispatch', async () => {
  for (const value of ['alpha', { alpha: true }, 1, true, null]) {
    assertRejected(await runSpec([task(value)]), `mcpServers=${JSON.stringify(value)}`);
  }
});

test('spec rejects non-string or empty MCP server names before dispatch', async () => {
  for (const value of [[42], [null], [''], [{}], [['alpha']], ['alpha', 7], ['bad/name'], ['bad name'], ['bad\nname']]) {
    assertRejected(await runSpec([task(value)]), `mcpServers=${JSON.stringify(value)}`);
  }
});

test('spec rejects duplicate MCP server names before dispatch', async () => {
  assertRejected(await runSpec([task(['alpha', 'beta', 'alpha'])]), 'duplicate alpha');
});

test('a valid mcpServers list is copied into the built pipeline task; absent stays absent', async () => {
  const out = await runSpec([
    { id: 'with', type: 'llm_worker', prompt: 'x', mcpServers: ['alpha', 'beta'] },
    { id: 'empty', type: 'llm_worker', prompt: 'x', mcpServers: [] },
    { id: 'without', type: 'llm_worker', prompt: 'x' },
  ]);
  assert.strictEqual(launched.length, 1, `a valid spec must launch exactly once: ${out.split('\n')[0]}`);
  const byId = Object.fromEntries(launched[0].tasks.map(t => [t.id, t]));
  // OLD CODE FAILS HERE: the built task had no mcpServers field at all
  assert.deepStrictEqual(byId.with.mcpServers, ['alpha', 'beta']);
  assert.deepStrictEqual(byId.empty.mcpServers, []);
  assert.strictEqual(byId.without.mcpServers, undefined);
});

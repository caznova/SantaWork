// M3a: SantaWork model pools + backend harness (config/*, supervisor/cliBackends, supervisor/modelRouter).
//  (a) santawork config: only agy/muse/claude in fast, only the general pinned card, no custom providers
//  (b) parseDefaultSwarmCli only allows pi|maki (never claude)
//  (c) cliFor: native providers keep their CLI; custom providers take the default (pi|maki)
//  (d) BACKENDS.claude isolates Claude Subscription auth; the subscription model catalog
//  (e) preparePiAgentDir/prepareMakiAgentDir: custom-provider configs (zero '9router'), per-provider
//      proxy gateway routing, and no secrets written to disk
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');

const cb = require('../mods/claude-mod/dist/supervisor/cliBackends.js');
const { santaConfigPath, hasSantaConfig } = require('../mods/claude-mod/dist/supervisor/configBootstrap.js');
const { ScratchDirectory } = require('../mods/claude-mod/dist/supervisor/scratchDirectory.js');
const { ModelRouter } = require('../mods/claude-mod/dist/supervisor/modelRouter.js');

const tmp = p => fs.mkdtempSync(path.join(os.tmpdir(), p));

function allText(dir) {
  return fs.readdirSync(dir, { withFileTypes: true }).flatMap(e => {
    const p = path.join(dir, e.name);
    return e.isSymbolicLink() ? [] : e.isDirectory() ? allText(p) : [fs.readFileSync(p, 'utf8')];
  }).join('\n');
}

test('(a) pools: only agy/muse/claude fast rotation, only the general pinned card, maki default', () => {
  for (const name of ['santawork-default.json', 'santawork-example.json']) {
    const cfg = JSON.parse(fs.readFileSync(path.join(__dirname, '..', 'config', name), 'utf8'));
    assert.equal(cfg.project_name, 'SantaWork', name);
    assert.deepEqual(cfg.custom_providers, [], name);
    assert.deepEqual(cfg.mode_routes.enabled, ['fast', 'pinned'], name);
    assert.deepEqual(cfg.mode_routes.fast.rotation.map(m => m.provider), ['agy', 'claude', 'muse'], name);
    assert.equal(cfg.mode_routes.fast.effort, 'medium', name);
    assert.equal(cfg.mode_routes.pinned.jev, false, name);
    assert.equal(cfg.mode_routes.pinned.default_job, 'general', name);
    assert.equal(cfg.mode_routes.pinned.default_boss, 'general', name);
    assert.deepEqual(cfg.mode_routes.pinned.cards.map(c => c.title), ['general'], name);
    assert.deepEqual(cfg.mode_routes.pinned.cards[0].models.map(m => m.provider), ['agy', 'claude', 'claude', 'muse'], name);
    assert.deepEqual(cfg.engine_policy.cli_concurrency, { agy: 4, muse: 4, claude: 4 }, name);
    assert.equal(cfg.engine_policy.default_cli, 'maki', name);
  }
  const root = path.join(__dirname, '..');
  assert.equal(santaConfigPath(root), path.join(root, 'config/santawork.json'));
  assert.equal(hasSantaConfig(root), true);
  const router = new ModelRouter(path.join(__dirname, '..', 'config', 'santawork-default.json'), tmp('sw-state-'));
  assert.equal(router.pinnedConfig().defaultJob, 'general');
  assert.equal(router.pinnedConfig().cards.length, 1);
  assert.ok(router.pool('fast').every(m => ['agy', 'claude', 'muse'].includes(m.provider)));
  assert.deepEqual(router.customProviders(), []);
  assert.equal(router.customProvider('openrouter'), null);
});

test('scratch creates missing SantaWork state without creating storage inside a checkout', async t => {
  const home = fs.realpathSync(tmp('sw-scratch-'));
  t.after(() => fs.rmSync(home, { recursive: true, force: true }));
  const repo = path.join(home, 'repo');
  fs.mkdirSync(repo);
  const previous = process.env.SANTAWORK_HOME;
  try {
    const nested = path.join(repo, 'state');
    process.env.SANTAWORK_HOME = nested;
    await assert.rejects(ScratchDirectory.create(home, 'pipeline', 'task', repo), /inside repository/);
    assert.ok(!fs.existsSync(nested));
    const state = path.join(home, 'isolated', 'state');
    process.env.SANTAWORK_HOME = state;
    const scratch = await ScratchDirectory.create(home, 'pipeline', 'task', repo);
    assert.equal(await scratch.verify(), path.join(state, 'scratch', 'pipeline', 'task'));
  } finally {
    if (previous === undefined) delete process.env.SANTAWORK_HOME;
    else process.env.SANTAWORK_HOME = previous;
  }
});

test('(b) parseDefaultSwarmCli only allows pi|maki (never claude)', () => {
  assert.equal(cb.parseDefaultSwarmCli('pi'), 'pi');
  assert.equal(cb.parseDefaultSwarmCli('maki'), 'maki');
  for (const v of ['claude', 'MAKI', 'Pi', undefined, null, 42, {}, '']) {
    assert.equal(cb.parseDefaultSwarmCli(v), 'maki', String(v));
  }
});

test('(c) cliFor: native CLIs stay native, custom providers take the default CLI', () => {
  assert.equal(cb.cliFor({ provider: 'claude' }), 'claude');
  assert.equal(cb.cliFor({ provider: 'agy' }), 'agy');
  assert.equal(cb.cliFor({ provider: 'muse' }), 'muse');
  assert.equal(cb.cliFor({ provider: 'openrouter' }, 'pi'), 'pi');
  assert.equal(cb.cliFor({ provider: 'openrouter' }, 'maki'), 'maki');
  assert.equal(cb.backendFor({ provider: 'claude' }).cli, 'claude');
  assert.equal(cb.backendFor({ provider: 'openrouter' }, 'pi').cli, 'pi');
});

test('(d) BACKENDS.claude: subscription auth isolation + model catalog', () => {
  const badge = { provider: 'claude', model: 'sonnet', effort: 'medium' };
  const backend = cb.backendFor(badge);
  assert.equal(backend.cli, 'claude');
  const env = backend.env(badge);
  assert.equal(env.ANTHROPIC_BASE_URL, '');
  assert.equal(env.ANTHROPIC_AUTH_TOKEN, '');
  assert.equal(env.ANTHROPIC_API_KEY, '');
  assert.equal(env.ANTHROPIC_MODEL, 'sonnet');
  const args = backend.args(badge, 'p', '/w');
  const settings = JSON.parse(args[args.indexOf('--settings') + 1]);
  assert.deepEqual(settings.env, { ANTHROPIC_BASE_URL: '', ANTHROPIC_AUTH_TOKEN: '', ANTHROPIC_API_KEY: '' });
  assert.ok(backend.loginHint.includes('claude login'));
  assert.deepEqual(cb.getClaudeSubscriptionModels({}),
    ['claude-opus-5-5', 'claude-sonnet-5-5', 'claude-fable-5-2', 'opus', 'sonnet', 'fable', 'haiku']);
  assert.deepEqual([...cb.CLAUDE_SUBSCRIPTION_MODELS], cb.getClaudeSubscriptionModels({}));
  assert.deepEqual(cb.getClaudeSubscriptionModels({ SANTAWORK_CLAUDE_MODELS: 'opus, sonnet-mini' }), ['opus', 'sonnet-mini']);
});

test('(e) prepare* custom providers: <id> slug, proxy gateway, no secrets on disk, zero 9router', () => {
  const home = tmp('sw-home-');
  const env = { HOME: home, SANTAWORK_HOME: path.join(home, '.santawork'), SANTAWORK_SERVER_URL: 'http://127.0.0.1:19898' };
  fs.mkdirSync(env.SANTAWORK_HOME, { recursive: true, mode: 0o700 });
  fs.writeFileSync(path.join(env.SANTAWORK_HOME, 'provider-secrets.json'),
    JSON.stringify({ providers: { openrouter: { api_key: 'sk-or-SECRET', proxy_auth: 'user:pass' } }, gateway_token: 'gw-SECRET' }),
    { mode: 0o600 });

  const badge = { provider: 'openrouter', model: 'gpt-5', effort: 'medium', backend: 'custom' };
  const proxied = { id: 'openrouter', name: 'OpenRouter', api_format: 'openai-completions', base_url: 'https://openrouter.example/api',
    proxy: { enabled: true, url: 'http://127.0.0.1:19898/proxy/openrouter' } };

  const pi = cb.preparePiAgentDir(badge, { home, env, customProvider: proxied });
  const providers = JSON.parse(fs.readFileSync(path.join(pi.agentDir, 'models.json'), 'utf8')).providers;
  assert.deepEqual(Object.keys(providers), ['openrouter']);
  assert.equal(providers.openrouter.baseUrl, 'http://127.0.0.1:19898/api/provider-gateway/openrouter');
  assert.equal(providers.openrouter.api, 'openai-completions');
  assert.equal(pi.gatewayKey, 'gw-SECRET');
  const piText = allText(pi.agentDir);
  assert.ok(!piText.includes('9router'), 'pi config has zero 9router');
  assert.ok(!piText.includes('gw-SECRET') && !piText.includes('sk-or-SECRET'), 'no secrets on disk');

  const maki = cb.prepareMakiAgentDir(badge, { home, env, customProvider: proxied });
  const initLua = fs.readFileSync(path.join(maki.configHome, 'maki', 'init.lua'), 'utf8');
  assert.ok(initLua.includes('slug = "openrouter"'), 'maki slug is the provider id');
  assert.ok(initLua.includes('codec = "openai-chat"'), 'openai-completions maps to openai-chat');
  const toml = fs.readFileSync(path.join(maki.configHome, 'maki', 'providers.toml'), 'utf8');
  assert.ok(toml.includes('[openrouter]') && toml.includes('/api/provider-gateway/openrouter'));
  assert.equal(maki.gatewayKey, 'gw-SECRET');
  const makiText = allText(maki.rootDir);
  assert.ok(!makiText.includes('9router'), 'maki config has zero 9router');
  assert.ok(!makiText.includes('gw-SECRET') && !makiText.includes('sk-or-SECRET'), 'no secrets on disk');

  // no proxy: provider.base_url directly with its api_key (still memory-only)
  const direct = { id: 'openrouter', api_format: 'anthropic-messages', base_url: 'https://openrouter.example/api' };
  const pi2 = cb.preparePiAgentDir(badge, { home, env, customProvider: direct });
  const providers2 = JSON.parse(fs.readFileSync(path.join(pi2.agentDir, 'models.json'), 'utf8')).providers;
  assert.equal(providers2.openrouter.baseUrl, 'https://openrouter.example/api');
  assert.equal(providers2.openrouter.api, 'anthropic-messages');
  assert.equal(pi2.gatewayKey, 'sk-or-SECRET');
  assert.ok(!allText(pi2.agentDir).includes('sk-or-SECRET'));

  // api_format auto-detection when omitted (gpt-* → openai-responses)
  const pi3 = cb.preparePiAgentDir(badge, { home, env, customProvider: { id: 'openrouter', base_url: 'https://openrouter.example/api' } });
  const providers3 = JSON.parse(fs.readFileSync(path.join(pi3.agentDir, 'models.json'), 'utf8')).providers;
  assert.equal(providers3.openrouter.api, 'openai-responses');
});

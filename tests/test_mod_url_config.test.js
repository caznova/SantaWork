'use strict';

// Milestone M2: per-mod SantaWork connection config.
// Covers: (a) checked-in configs valid, (b) precedence default < mod < user < env in both
// resolvers (CJS scripts/mod_config.cjs and compiled appConfig), (c) mod-config CLI writes
// 0600 config and reads it back, (d) SantaServicesBridge routes central services through
// the resolved server URL with X-SantaWork-Token.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const http = require('node:http');
const { execFileSync, spawnSync } = require('node:child_process');

const root = path.resolve(__dirname, '..');
const modConfig = require(path.join(root, 'scripts/mod_config.cjs'));
const { resolveModConnection: resolveAppConfig, normalizeServerUrl } = require(path.join(root, 'mods/claude-mod/dist/services/appConfig.js'));
const { codeIndexCall, codeIndexTarget } = require(path.join(root, 'mods/claude-mod/dist/services/codeIndex.js'));
const { SantaServicesBridge } = require(path.join(root, 'mods/claude-mod/dist/services/bridgeClient.js'));

const MODS = ['claude-mod', 'antigravity-mod', 'codex-mod', 'pi-mod', 'zcode-mod'];
const ENV_KEYS = ['SANTAWORK_SERVER_URL', 'SANTAWORK_URL', 'SANTAWORK_PORT', 'SANTA_DASHBOARD_PORT', 'SANTAWORK_AUTH_TOKEN'];

function tmpHome() {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'santawork-modcfg-'));
}
function writeJson(file, obj) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, JSON.stringify(obj, null, 2) + '\n');
}

test('checked-in santawork.config.json valid in all five mods', () => {
  for (const mod of MODS) {
    const file = path.join(root, 'mods', mod, 'santawork.config.json');
    const config = JSON.parse(fs.readFileSync(file, 'utf8'));
    assert.equal(config.mod, mod, file);
    assert.equal(normalizeServerUrl(config.server_url), 'http://127.0.0.1:19898', file);
    assert.equal(typeof config.auth_token, 'string', file);
    assert.equal(config.enabled, true, file);
    assert.ok(modConfig.MOD_NAMES.includes(mod));
    assert.deepEqual(resolveAppConfig({ modName: mod, modDir: path.join(root, 'mods', mod), env: {}, home: tmpHome() }).serverUrl,
      'http://127.0.0.1:19898', file);
  }
});

for (const [name, resolve] of [['scripts/mod_config.cjs', modConfig.resolveModConnection], ['appConfig', resolveAppConfig]]) {
  test(`precedence default < checked-in < user < env (${name})`, () => {
    const home = tmpHome();
    const modDir = path.join(root, 'mods', 'codex-mod');
    const opts = { modName: 'codex-mod', modDir, home };

    // (d) default
    let conn = resolve({ ...opts, modDir: '', env: {} });
    assert.equal(conn.serverUrl, 'http://127.0.0.1:19898');
    assert.equal(conn.source, 'default');

    // (c) checked-in beats default
    const fakeModDir = fs.mkdtempSync(path.join(os.tmpdir(), 'santawork-moddir-'));
    writeJson(path.join(fakeModDir, 'santawork.config.json'), { mod: 'codex-mod', server_url: 'http://127.0.0.1:19111', auth_token: '', enabled: true });
    conn = resolve({ ...opts, modDir: fakeModDir, env: {} });
    assert.equal(conn.serverUrl, 'http://127.0.0.1:19111');
    assert.equal(conn.source, 'mod');

    // (b) user file beats checked-in
    writeJson(path.join(home, '.santawork', 'mods', 'codex-mod.json'), { mod: 'codex-mod', server_url: 'http://127.0.0.1:19222', auth_token: 'utok', enabled: true });
    conn = resolve({ ...opts, modDir: fakeModDir, env: {} });
    assert.equal(conn.serverUrl, 'http://127.0.0.1:19222');
    assert.equal(conn.authToken, 'utok');
    assert.equal(conn.source, 'user');

    const state = path.join(home, 'isolated-state');
    writeJson(path.join(state, 'mod-config.json'), { server_url: 'http://127.0.0.1:19333' });
    conn = resolve({ ...opts, modDir: fakeModDir, env: { SANTAWORK_HOME: state } });
    assert.equal(conn.serverUrl, 'http://127.0.0.1:19333');
    assert.equal(conn.source, 'shared');

    // (a) env beats user, URL normalized
    conn = resolve({ ...opts, modDir: fakeModDir, env: { SANTAWORK_SERVER_URL: 'https://remote.example:8443/', SANTAWORK_AUTH_TOKEN: 'etok' } });
    assert.equal(conn.serverUrl, 'https://remote.example:8443');
    assert.equal(conn.authToken, 'etok');
    assert.equal(conn.source, 'env');

    fs.rmSync(fakeModDir, { recursive: true, force: true });
    fs.rmSync(home, { recursive: true, force: true });
  });
}

test('normalizeServerUrl accepts http(s) only and strips trailing slash', () => {
  assert.equal(normalizeServerUrl('http://127.0.0.1:19898/'), 'http://127.0.0.1:19898');
  assert.equal(normalizeServerUrl('https://a.example//'), 'https://a.example');
  assert.equal(normalizeServerUrl('ftp://a.example'), null);
  assert.equal(normalizeServerUrl('not a url'), null);
  assert.equal(normalizeServerUrl(undefined), null);
});

test('mod-config CLI writes 0600 config and reads back JSON', () => {
  const home = tmpHome();
  const cli = path.join(root, 'mods/claude-mod/dist/index.js');
  const state = path.join(home, 'isolated-state');
  const env = { ...process.env, HOME: home, SANTAWORK_HOME: state };
  for (const key of ENV_KEYS) delete env[key];

  const set = spawnSync(process.execPath, [cli, 'mod-config', '--mod', 'zcode-mod', '--url', 'http://127.0.0.1:19333', '--token', 'cli-tok', '--json'],
    { env, encoding: 'utf8' });
  assert.equal(set.status, 0, set.stderr);

  const file = path.join(state, 'mods', 'zcode-mod.json');
  assert.equal(fs.statSync(file).mode & 0o777, 0o600);
  const written = JSON.parse(fs.readFileSync(file, 'utf8'));
  assert.equal(written.mod, 'zcode-mod');
  assert.equal(written.server_url, 'http://127.0.0.1:19333');
  assert.equal(written.auth_token, 'cli-tok');

  const get = spawnSync(process.execPath, [cli, 'mod-config', '--mod', 'zcode-mod', '--json'], { env, encoding: 'utf8' });
  assert.equal(get.status, 0, get.stderr);
  const row = JSON.parse(get.stdout).mods[0];
  assert.equal(row.mod, 'zcode-mod');
  assert.equal(row.serverUrl, 'http://127.0.0.1:19333');
  assert.equal(row.authToken, 'cli-tok');
  assert.equal(row.source, 'user');

  fs.rmSync(home, { recursive: true, force: true });
});

test('Code Index reads only the selected SantaWork state directory', t => {
  const home = tmpHome();
  t.after(() => fs.rmSync(home, { recursive: true, force: true }));
  const state = path.join(home, 'isolated-state');
  const cwd = path.join(home, 'projects', 'isolation');
  fs.mkdirSync(cwd, { recursive: true });
  execFileSync('git', ['init', '-q'], { cwd });
  const { projectIdFor } = require('../mods/claude-mod/dist/memory/memoryContext.js');
  const id = projectIdFor(cwd);
  assert.ok(id);
  const file = path.join('code-index', `${id}.json`);
  const registration = { server_url: 'http://127.0.0.1:19444', project_id: id, worktree_id: 'main' };
  writeJson(path.join(home, '.santaclaude', file), registration);
  const env = { HOME: home, SANTAWORK_HOME: state, SANTAWORK_SERVER_URL: 'http://127.0.0.1:19898' };
  assert.equal(codeIndexTarget(cwd, home, env)?.serverUrl, `${env.SANTAWORK_SERVER_URL}/api/central/code-index`);
  writeJson(path.join(state, file), registration);
  writeJson(path.join(state, 'code-index/host.json'), { worktree_id: 'local' });
  assert.deepEqual(codeIndexTarget(cwd, home, env), { serverUrl: registration.server_url, projectId: id, worktreeId: 'local' });
});

test('SantaServicesBridge routes central services via resolved server URL with X-SantaWork-Token', async () => {
  const seen = [];
  const mock = http.createServer((req, res) => {
    let raw = '';
    req.on('data', c => { raw += c; });
    req.on('end', () => {
      seen.push({ url: req.url, headers: req.headers, body: raw ? JSON.parse(raw) : null });
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ ok: true, shortlist: [], results: [], result: { content: [{ type: 'text', text: 'ok' }] } }));
    });
  });
  await new Promise(resolve => mock.listen(0, '127.0.0.1', resolve));
  const port = mock.address().port;

  for (const key of ENV_KEYS) delete process.env[key];
  const previousHost = process.env.SANTA_STUDIO_HOST;
  process.env.SANTA_STUDIO_HOST = 'unused.invalid';
  process.env.SANTAWORK_SERVER_URL = `http://127.0.0.1:${port}`;
  process.env.SANTAWORK_AUTH_TOKEN = 'bridge-tok';
  try {
    const bridge = new SantaServicesBridge();
    await bridge.queryCodeIndex('proj', 'query');
    await bridge.resolveSkills('q', 1);
    await bridge.searchMemory('global', 'q');
    const index = await codeIndexCall(`${process.env.SANTAWORK_SERVER_URL}/api/central/code-index`, '', 'list_projects', {});
    assert.deepEqual(index, { ok: true, text: 'ok' });

    const paths = seen.map(r => r.url);
    assert.ok(paths.some(p => p.startsWith('/api/central/code-index/')), paths.join(','));
    assert.ok(paths.some(p => p.startsWith('/api/central/skill-resolver/')), paths.join(','));
    assert.ok(paths.some(p => p.startsWith('/api/central/worker-memory/')), paths.join(','));
    for (const r of seen) assert.equal(r.headers['x-santawork-token'], 'bridge-tok', r.url);
  } finally {
    if (previousHost === undefined) delete process.env.SANTA_STUDIO_HOST;
    else process.env.SANTA_STUDIO_HOST = previousHost;
    delete process.env.SANTAWORK_SERVER_URL;
    delete process.env.SANTAWORK_AUTH_TOKEN;
    await new Promise(resolve => mock.close(resolve));
  }
});

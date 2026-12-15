// Resolver parity tests: real TypeScript output is compared with the unchanged Python Jev lookup.
// All credentials are inert fixtures; assertions compare presence and length only.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawnSync } = require('node:child_process');
const { cleanEnv } = require('./helpers/env');

const ROOT = path.resolve(__dirname, '..');
const DIST = path.join(ROOT, 'mods/claude-mod', 'dist');
const HELPER = path.join(ROOT, 'mods/claude-mod', 'scripts', 'jev_job_pick.py');
const { resolveNinerouterEnv } = require(path.join(DIST, 'supervisor', 'ninerouterEnv.js'));
const DEFAULT_URL = 'http://127.0.0.1:20128';
const tmp = prefix => fs.mkdtempSync(path.join(os.tmpdir(), prefix));

function withEnv(env, fn) {
  const original = {};
  for (const key of ['HOME', 'ANTHROPIC_BASE_URL', 'ANTHROPIC_AUTH_TOKEN', 'SANTA_NINEROUTER_SECURITY']) {
    original[key] = process.env[key];
    if (env[key] === undefined) delete process.env[key];
    else process.env[key] = env[key];
  }
  return Promise.resolve().then(fn).finally(() => {
    for (const [key, value] of Object.entries(original)) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
  });
}

function writeSettings(home, env) {
  const folder = path.join(home, '.claude');
  fs.mkdirSync(folder, { recursive: true });
  fs.writeFileSync(path.join(folder, 'settings.json'), JSON.stringify({ env }));
}

function pythonResult(env) {
  const result = spawnSync('/usr/bin/python3', ['-I', HELPER, '--print-env'], {
    env: cleanEnv(env), encoding: 'utf8', timeout: 30000,
  });
  assert.strictEqual(result.status, 0, result.stderr);
  return JSON.parse(result.stdout.trim());
}

function resultShape(result) {
  return 'env' in result
    ? { url: result.env.NINEROUTER_URL, keyPresent: true, keyLength: result.env.NINEROUTER_KEY.length }
    : { url: DEFAULT_URL, keyPresent: false, keyLength: 0 };
}

test('TypeScript resolver matches Python lookup source order without exposing fixture keys', async () => {
  const security = path.join(tmp('nr-security-'), 'security');
  fs.writeFileSync(security, '#!/bin/sh\nprintf %s fixture-keychain-value\n');
  fs.chmodSync(security, 0o755);

  const cases = [
    { name: 'settings base and token', settings: { ANTHROPIC_BASE_URL: 'http://settings.example/v1/', ANTHROPIC_AUTH_TOKEN: 'settings-token' } },
    { name: 'settings base then keychain', settings: { ANTHROPIC_BASE_URL: 'http://settings.example/' } },
    { name: 'inherited environment', settings: {}, inherited: { ANTHROPIC_BASE_URL: 'http://inherited.example/v1/', ANTHROPIC_AUTH_TOKEN: 'inherited-token' } },
    { name: 'Anthropic environment ignored', settings: {}, inherited: { ANTHROPIC_BASE_URL: 'https://api.anthropic.com/', ANTHROPIC_AUTH_TOKEN: 'desktop-token' } },
  ];

  for (const fixture of cases) {
    const home = tmp('nr-home-');
    writeSettings(home, fixture.settings);
    const env = { HOME: home, SANTA_NINEROUTER_SECURITY: security, ...(fixture.inherited || {}) };
    const py = pythonResult(env);
    const ts = await withEnv(env, () => resolveNinerouterEnv());
    assert.strictEqual(py.ok, true, fixture.name);
    assert.deepStrictEqual(resultShape(ts), {
      url: py.url,
      keyPresent: true,
      keyLength: py.key.length,
    }, fixture.name);
  }

  const unavailable = path.join(tmp('nr-security-unavailable-'), 'security');
  fs.writeFileSync(unavailable, '#!/bin/sh\nexit 1\n');
  fs.chmodSync(unavailable, 0o755);
  const home = tmp('nr-home-empty-');
  writeSettings(home, {});
  const env = { HOME: home, SANTA_NINEROUTER_SECURITY: unavailable };
  const py = pythonResult(env);
  const ts = await withEnv(env, () => resolveNinerouterEnv());
  assert.strictEqual(py.ok, false);
  assert.deepStrictEqual(resultShape(ts), { url: DEFAULT_URL, keyPresent: false, keyLength: 0 });
  assert.match(ts.error, /key unavailable \(settings\/env\/keychain\)/);
});

test('settings credentials resolve without starting the Keychain child process', async () => {
  const home = tmp('nr-settings-only-');
  const invoked = path.join(tmp('nr-security-probe-'), 'invoked');
  const security = path.join(path.dirname(invoked), 'security');
  fs.writeFileSync(security, `#!/bin/sh\ntouch "${invoked}"\nprintf %s should-not-be-read\n`);
  fs.chmodSync(security, 0o755);
  writeSettings(home, { ANTHROPIC_BASE_URL: 'http://settings.example', ANTHROPIC_AUTH_TOKEN: 'settings-token' });

  const result = await withEnv({ HOME: home, SANTA_NINEROUTER_SECURITY: security }, () => resolveNinerouterEnv());
  assert.strictEqual('env' in result, true);
  assert.strictEqual(result.env.NINEROUTER_KEY.length, 'settings-token'.length);
  assert.strictEqual(fs.existsSync(invoked), false, 'settings credentials must not start any Keychain child');
});

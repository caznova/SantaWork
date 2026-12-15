// Regression: a session started on plugin 1.3.4 kept CLAUDE_PLUGIN_ROOT pinned there after the 1.3.9 update,
// so `/santaclaude:run` launched workers with pre-workerBaseEnv code → "Not logged in". (mods/claude-mod/dist, real code)
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { newerInstalledEntry } = require('../mods/claude-mod/dist/supervisor/pluginRoot.js');

function fakeHome(installed, versions) {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'pr-'));
  const cache = path.join(home, '.claude', 'plugins', 'cache', 'santaclaude', 'santaclaude');
  for (const v of versions) {
    fs.mkdirSync(path.join(cache, v, 'dist'), { recursive: true });
    fs.writeFileSync(path.join(cache, v, 'dist', 'index.js'), '');
  }
  fs.writeFileSync(path.join(home, '.claude', 'plugins', 'installed_plugins.json'), JSON.stringify({
    version: 2, plugins: { 'santaclaude@santaclaude': [{ scope: 'user', installPath: path.join(cache, installed), version: installed }] },
  }));
  return { home, dist: v => path.join(cache, v, 'dist') };
}

test('stale cache copy delegates to the installed version', () => {
  const { home, dist } = fakeHome('1.3.9', ['1.3.4', '1.3.9']);
  assert.strictEqual(newerInstalledEntry(dist('1.3.4'), home), path.join(dist('1.3.9'), 'index.js'));
});

test('installed copy runs itself', () => {
  const { home, dist } = fakeHome('1.3.9', ['1.3.4', '1.3.9']);
  assert.strictEqual(newerInstalledEntry(dist('1.3.9'), home), null);
});

test('dev checkout (not in plugin cache) runs itself', () => {
  const { home } = fakeHome('1.3.9', ['1.3.9']);
  assert.strictEqual(newerInstalledEntry(path.join(__dirname, '..', 'mods/claude-mod', 'dist'), home), null);
});

test('missing manifest runs itself', () => {
  assert.strictEqual(newerInstalledEntry('/x/dist', fs.mkdtempSync(path.join(os.tmpdir(), 'pr-'))), null);
});

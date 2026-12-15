const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { bootstrapConfig } = require('../mods/claude-mod/dist/supervisor/configBootstrap');
const { ModelRouter } = require('../mods/claude-mod/dist/supervisor/modelRouter');
const { resolveSantaRoot } = require('../mods/claude-mod/dist/index');

test('router bootstraps missing live config without overwriting existing config', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'santa-bootstrap-'));
  try {
    const config = path.join(root, 'config');
    fs.mkdirSync(config);
    const live = path.join(config, 'santaclaude.json');
    const template = '{"mode_routes":{"fast":{"rotation":[]}}}';
    fs.writeFileSync(path.join(config, 'santaclaude-example.json'), template);
    new ModelRouter(live, path.join(root, 'state'));
    assert.equal(fs.readFileSync(live, 'utf8'), template);
    fs.writeFileSync(live, '{"mode_routes":{},"local":true}');
    bootstrapConfig(live);
    assert.equal(fs.readFileSync(live, 'utf8'), '{"mode_routes":{},"local":true}');
  } finally { fs.rmSync(root, { recursive: true, force: true }); }
});

test('resolveSantaRoot accepts a root containing only the template', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'santa-root-'));
  const old = process.env.SANTACLAUDE_ROOT;
  try {
    fs.mkdirSync(path.join(root, 'config'));
    fs.writeFileSync(path.join(root, 'config', 'santaclaude-example.json'), '{}');
    process.env.SANTACLAUDE_ROOT = root;
    assert.equal(resolveSantaRoot(), root);
    assert.equal(fs.existsSync(path.join(root, 'config', 'santaclaude.json')), false);
  } finally {
    if (old === undefined) delete process.env.SANTACLAUDE_ROOT;
    else process.env.SANTACLAUDE_ROOT = old;
    fs.rmSync(root, { recursive: true, force: true });
  }
});
